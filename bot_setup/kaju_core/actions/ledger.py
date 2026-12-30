"""Persistent idempotent job ledger for follow_through background execution."""

from __future__ import annotations

import copy
import hashlib
import os
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from kaju_core.infra import store

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED_CLEAN = "failed_clean"
STATUS_UNCERTAIN_TIMEOUT = "uncertain_timeout"
STATUS_SUPERSEDED = "superseded"
STATUS_SKIPPED = "skipped"

VALID_STATUSES = frozenset({
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    STATUS_FAILED_CLEAN,
    STATUS_UNCERTAIN_TIMEOUT,
    STATUS_SUPERSEDED,
    STATUS_SKIPPED,
})
BLOCKING_STATUSES = frozenset({
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    STATUS_UNCERTAIN_TIMEOUT,
})

MAX_RECORDS = 200


def make_job_id(kind: str, chat: str, turn_or_reply: str, action_keys: Iterable[str]) -> str:
    """Build a deterministic 16-hex idempotency key for a follow_through job."""
    keys = ",".join(sorted({str(k).strip() for k in action_keys if str(k).strip()}))
    raw = f"{kind}|{chat}|{turn_or_reply}|{keys}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class FollowThroughLedger:
    """Atomic JSON-backed job ledger with idempotent claiming and crash reconciliation."""

    _owners: dict[Path, FollowThroughLedger] = {}
    _owners_lock = threading.Lock()

    @classmethod
    def for_process(cls, path: str | os.PathLike[str] | None) -> FollowThroughLedger:
        """Only the first executor for this path can recover jobs from a previous process."""
        if not path:
            return cls()
        key = Path(path).resolve()
        with cls._owners_lock:
            if key not in cls._owners:
                owner = cls(key)
                owner._recover_interrupted()
                cls._owners[key] = owner
            return cls._owners[key]

    def __init__(self, path: str | os.PathLike[str] | None = None, max_records: int = MAX_RECORDS):
        self.path = Path(path) if path else None
        self.max_records = max(1, int(max_records))
        self._lock = threading.Lock()
        self._jobs: list[dict] = []
        self._by_id: dict[str, dict] = {}
        self.reconciled: list[str] = []
        if self.path is None:
            return
        data = store.read_json(self.path, {"version": 1, "jobs": []})
        raw_jobs = data.get("jobs") if isinstance(data, dict) else []
        if not isinstance(raw_jobs, list):
            raw_jobs = []
        for item in raw_jobs:
            if not isinstance(item, dict) or not item.get("job_id"):
                continue
            jid = str(item["job_id"])
            self._by_id.pop(jid, None)
            self._by_id[jid] = item
        self._jobs = list(self._by_id.values())

    def _recover_interrupted(self) -> None:
        now = round(time.time(), 3)
        for rec in self._jobs:
            if rec.get("status") == STATUS_RUNNING:
                rec["status"] = STATUS_UNCERTAIN_TIMEOUT if rec.get("has_side_effect") else STATUS_FAILED_CLEAN
                rec["error"] = str(rec.get("error") or "interrupted_while_running")
                rec["updated_at"] = now
                self.reconciled.append(str(rec["job_id"]))
        if self.reconciled or len(self._jobs) > self.max_records:
            self._trim_locked()
            self._save_locked()

    def _save_locked(self) -> None:
        if self.path is None:
            return
        store.write_json(self.path, {"version": 1, "jobs": self._jobs}, indent=1)

    def _trim_locked(self) -> None:
        if len(self._jobs) > self.max_records:
            self._jobs = self._jobs[-self.max_records:]
            self._by_id = {str(x["job_id"]): x for x in self._jobs}

    def claim(
        self,
        job_id: str,
        *,
        kind: str,
        chat: str,
        umo: str = "",
        turn_id: str = "",
        actions: Iterable[str] = (),
        has_side_effect: bool = True,
        now: float | None = None,
    ) -> bool:
        """Atomically claim a job; returns False if already running/succeeded/uncertain_timeout."""
        now = time.time() if now is None else float(now)
        ts = round(now, 3)
        action_list = sorted({str(a) for a in actions if str(a)})
        with self._lock:
            existing = self._by_id.get(job_id)
            if existing is not None:
                if existing.get("status") in BLOCKING_STATUSES:
                    return False
                existing.update({
                    "kind": str(kind),
                    "chat": str(chat),
                    "umo": str(umo),
                    "turn_id": str(turn_id),
                    "actions": action_list,
                    "has_side_effect": bool(has_side_effect),
                    "status": STATUS_RUNNING,
                    "updated_at": ts,
                    "error": "",
                    "delivered": False,
                })
                self._jobs = [x for x in self._jobs if x.get("job_id") != job_id] + [existing]
            else:
                rec = {
                    "job_id": str(job_id),
                    "kind": str(kind),
                    "chat": str(chat),
                    "umo": str(umo),
                    "turn_id": str(turn_id),
                    "actions": action_list,
                    "has_side_effect": bool(has_side_effect),
                    "status": STATUS_RUNNING,
                    "receipts": [],
                    "created_at": ts,
                    "updated_at": ts,
                    "error": "",
                    "delivered": False,
                }
                self._jobs.append(rec)
                self._by_id[str(job_id)] = rec
            self._trim_locked()
            self._save_locked()
            return True

    def finish(
        self,
        job_id: str,
        status: str,
        *,
        receipts: list[dict] | None = None,
        error: str = "",
        delivered: bool | None = None,
        now: float | None = None,
    ) -> dict | None:
        """Transition a claimed job to a terminal or updated status and persist it."""
        if status not in VALID_STATUSES:
            raise ValueError(f"invalid ledger status: {status!r}")
        now = time.time() if now is None else float(now)
        with self._lock:
            rec = self._by_id.get(job_id)
            if rec is None:
                return None
            rec["status"] = status
            rec["updated_at"] = round(now, 3)
            if receipts is not None:
                rec["receipts"] = [
                    {
                        "name": str(r.get("name", "")),
                        "ok": bool(r.get("ok", False)),
                        "verified": bool(r.get("verified", False)),
                        "ts": float(r.get("ts", now)),
                    }
                    for r in receipts
                    if isinstance(r, dict)
                ]
            if error:
                rec["error"] = str(error)[:400]
            if delivered is not None:
                rec["delivered"] = bool(delivered)
            self._save_locked()
            return copy.deepcopy(rec)

    def get(self, job_id: str) -> dict | None:
        with self._lock:
            rec = self._by_id.get(job_id)
            return copy.deepcopy(rec) if rec is not None else None

    def recent(self, limit: int = 20) -> list[dict]:
        with self._lock:
            return copy.deepcopy(self._jobs[-max(0, int(limit)):])
