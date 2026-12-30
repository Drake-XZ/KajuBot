"""Layer-isolated repositories for kaju_mem.db enforcing privacy, provenance, and tombstones."""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from typing import Any

from .schema import (
    MEMORY_STATUSES,
    PRIVACY_SCOPES,
    MemoryDB,
    pack_f16,
    text_sha1,
    tokenize_fts,
)

# Restrictive privacy precedence for derived content intersection (narrowest wins)
_SCOPE_RANK = {
    "quarantined": 0,
    "private_other": 1,
    "private_owner": 2,
    "group": 3,
    "public": 4,
}


def validate_scope(scope: str) -> str:
    if scope not in PRIVACY_SCOPES:
        raise ValueError(f"invalid privacy_scope: {scope!r}")
    return scope


def intersect_scopes(scopes: list[str]) -> str:
    """Compute privacy scope intersection across multiple sources (most restrictive wins)."""
    valid = [validate_scope(s) for s in scopes if s]
    if not valid:
        return "quarantined"
    unique = set(valid)
    if "quarantined" in unique:
        return "quarantined"
    if "private_other" in unique and len(unique - {"public"}) > 1:
        return "quarantined"
    if "private_owner" in unique and "group" in unique:
        return "private_owner"
    return min(valid, key=lambda s: _SCOPE_RANK[s])


def _jdump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _jload(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


class RawEventRepo:
    """Layer 1: Full raw messages, image/video captions, and tool receipts."""

    def __init__(self, db: MemoryDB):
        self.db = db

    def append(
        self,
        *,
        chat_id: str,
        scope: str,
        content: str,
        ts: float,
        platform: str = "qq",
        sender_id: str = "",
        sender_name: str = "",
        role: str = "user",
        captions: list[str] | None = None,
        tool_receipts: list[dict] | None = None,
        meta: dict | None = None,
        source_key: str | None = None,
    ) -> int:
        validate_scope(scope)
        now = time.time()
        with self.db.transaction() as conn:
            if source_key:
                existing = conn.execute(
                    "SELECT id FROM raw_messages WHERE source_key = ?", (source_key,)
                ).fetchone()
                if existing:
                    return int(existing["id"])
            cur = conn.execute(
                """
                INSERT INTO raw_messages(
                    source_key, platform, chat_id, scope, sender_id, sender_name,
                    role, content, captions_json, tool_receipts_json, meta_json, ts, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_key,
                    platform,
                    chat_id,
                    scope,
                    str(sender_id),
                    str(sender_name),
                    role,
                    content,
                    _jdump(captions or []),
                    _jdump(tool_receipts or []),
                    _jdump(meta or {}),
                    float(ts),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def since_id(self, last_id: int, limit: int = 500) -> list[dict]:
        with self.db.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM raw_messages WHERE id > ? ORDER BY id ASC LIMIT ?",
                (int(last_id), int(limit)),
            ).fetchall()
        return [self._row(r) for r in rows]

    def by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        with self.db.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM raw_messages WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
                (_jdump(ids),),
            ).fetchall()
        return [self._row(r) for r in rows]

    def captured_qq(self, chat: str, scope: str, messages: list[dict]) -> bool:
        mids = {r.get("mid") for r in messages}
        if not mids or not all(mids):
            return False
        keys = [f"in:qq:{chat}:{mid}" for mid in mids]
        with self.db.readonly() as conn:
            count = conn.execute("""
                SELECT COUNT(*) FROM raw_messages WHERE platform='qq' AND chat_id=? AND scope=? AND role='user'
                  AND source_key IN (SELECT value FROM json_each(?))""", (chat, scope, _jdump(keys))).fetchone()[0]
        return count == len(keys)

    def recent_chat(self, chat_id: str, limit: int = 50) -> list[dict]:
        with self.db.readonly() as conn:
            rows = conn.execute(
                "SELECT * FROM raw_messages WHERE chat_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
                (chat_id, int(limit)),
            ).fetchall()
        return [self._row(r) for r in reversed(rows)]

    def count(self) -> int:
        with self.db.readonly() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM raw_messages").fetchone()[0])

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["captions"] = _jload(d.pop("captions_json", "[]"), [])
        d["tool_receipts"] = _jload(d.pop("tool_receipts_json", "[]"), [])
        d["meta"] = _jload(d.pop("meta_json", "{}"), {})
        return d


class SearchIndexRepo:
    """Layer 6: Derived exact float16 vectors, FTS5 index, and scoped person profiles."""

    def __init__(self, db: MemoryDB):
        self.db = db

    def upsert_fts(
        self,
        owner_type: str,
        owner_id: str,
        text: str,
        *,
        chat_id: str = "",
        privacy_scope: str = "public",
        status: str = "active",
    ) -> None:
        validate_scope(privacy_scope)
        tokens = tokenize_fts(text)
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM search_fts WHERE owner_type = ? AND owner_id = ?",
                (owner_type, owner_id),
            )
            if status in ("active", "faded") and tokens:
                conn.execute(
                    """
                    INSERT INTO search_fts(
                        owner_type, owner_id, chat_id, privacy_scope, status, tokens, content_raw
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (owner_type, owner_id, chat_id, privacy_scope, status, tokens, text),
                )

    def delete_index(self, owner_type: str, owner_id: str) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "DELETE FROM search_fts WHERE owner_type = ? AND owner_id = ?",
                (owner_type, owner_id),
            )
            conn.execute(
                "DELETE FROM vectors WHERE owner_type = ? AND owner_id = ?",
                (owner_type, owner_id),
            )

    def upsert_vector(
        self,
        owner_type: str,
        owner_id: str,
        vector: list[float] | tuple[float, ...],
        *,
        model: str,
        text: str,
        now: float | None = None,
    ) -> None:
        blob, dim = pack_f16(vector)
        ts = time.time() if now is None else float(now)
        with self.db.transaction() as conn:
            # A correction can commit during asynchronous embedding.
            if owner_type in ("memory", "relation"):
                table = "memories" if owner_type == "memory" else "relations"
                if not conn.execute(f"SELECT 1 FROM {table} WHERE id=? AND status IN ('active','faded')"
                                    " AND superseded_by=''", (owner_id,)).fetchone():
                    return
            conn.execute(
                """
                INSERT INTO vectors(owner_type, owner_id, model, dim, dtype, vec, text_hash, updated_at)
                VALUES (?, ?, ?, ?, 'float16', ?, ?, ?)
                ON CONFLICT(owner_type, owner_id) DO UPDATE SET
                    model=excluded.model,
                    dim=excluded.dim,
                    dtype=excluded.dtype,
                    vec=excluded.vec,
                    text_hash=excluded.text_hash,
                    updated_at=excluded.updated_at
                """,
                (owner_type, owner_id, model, dim, blob, text_sha1(text), ts),
            )

    def upsert_profile(
        self,
        person_key: str,
        scope: str,
        profile_text: str,
        evidence_ids: list[str],
        *,
        now: float | None = None,
    ) -> None:
        if not scope or ":" not in scope and scope not in ("private_owner", "public"):
            raise ValueError(f"person_profile requires explicit scope, got {scope!r}")
        ts = time.time() if now is None else float(now)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO person_profiles(person_key, scope, profile_text, evidence_ids_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(person_key, scope) DO UPDATE SET
                    profile_text=excluded.profile_text,
                    evidence_ids_json=excluded.evidence_ids_json,
                    updated_at=excluded.updated_at
                """,
                (person_key, scope, profile_text, _jdump(evidence_ids), ts),
            )

    def get_profile(self, person_key: str, scope: str) -> dict | None:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT * FROM person_profiles WHERE person_key = ? AND scope = ?",
                (person_key, scope),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["evidence_ids"] = _jload(d.pop("evidence_ids_json", "[]"), [])
        return d

    def vector_count(self, owner_type: str | None = None) -> int:
        with self.db.readonly() as conn:
            if owner_type:
                return int(
                    conn.execute("SELECT COUNT(*) FROM vectors WHERE owner_type = ?", (owner_type,)).fetchone()[0]
                )
            return int(conn.execute("SELECT COUNT(*) FROM vectors").fetchone()[0])


class MemoryRepo:
    """Layer 2: Long-term memories, relations, correction chains, and tombstones."""

    def __init__(self, db: MemoryDB, index: SearchIndexRepo):
        self.db = db
        self.index = index

    def upsert(
        self,
        *,
        mem_id: str | None = None,
        kind: str,
        content: str,
        privacy_scope: str,
        chat_id: str = "",
        summary: str = "",
        platform: str = "qq",
        owner_qq: str = "",
        is_subjective: bool | None = None,
        importance: int = 1,
        retention: float = 1.0,
        uses: int = 0,
        last_used: float = 0.0,
        emotion: str = "",
        emotion_strength: float = 0.0,
        status: str = "active",
        superseded_by: str = "",
        source_ref: str = "",
        evidence: list | None = None,
        meta: dict | None = None,
        event_ts: float = 0.0,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> str:
        validate_scope(privacy_scope)
        if status not in MEMORY_STATUSES:
            raise ValueError(f"invalid memory status: {status!r}")
        if kind == "inner_voice" or content.lstrip().startswith("【佳树心里】"):
            subjective = 1
        else:
            subjective = 1 if is_subjective else 0
        if kind == "person_fact" and subjective:
            raise ValueError("subjective inner_voice cannot be stored as objective person_fact")
        if privacy_scope == "quarantined" and status == "active":
            status = "quarantined"
        if not chat_id and privacy_scope in ("group", "private_owner", "private_other"):
            privacy_scope = "quarantined"
            status = "quarantined"

        now = time.time()
        mid = mem_id or uuid.uuid4().hex[:16]
        c_ts = now if created_at is None else float(created_at)
        u_ts = now if updated_at is None else float(updated_at)
        e_ts = c_ts if not event_ts else float(event_ts)

        with self.db.transaction() as conn:
            # Replaying an import must not reactivate an old decision or strip verified sources.
            if conn.execute("""SELECT 1 FROM memories WHERE id=? AND (superseded_by<>''
                    OR status IN ('disputed','superseded','deleted','forgotten')
                    OR (? AND json_array_length(evidence_json)>0))""",
                    (mid, not evidence and status in ("active", "faded"))).fetchone():
                return mid
            tomb = conn.execute(
                "SELECT 1 FROM tombstones WHERE target_type = 'memory' AND target_id = ?",
                (mid,),
            ).fetchone()
            if tomb:
                status = "deleted"
            conn.execute(
                """
                INSERT INTO memories(
                    id, kind, content, summary, platform, chat_id, owner_qq,
                    privacy_scope, is_subjective, importance, retention, uses, last_used,
                    emotion, emotion_strength, status, superseded_by, source_ref,
                    evidence_json, meta_json, event_ts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    kind=excluded.kind,
                    content=excluded.content,
                    summary=excluded.summary,
                    platform=excluded.platform,
                    chat_id=excluded.chat_id,
                    owner_qq=excluded.owner_qq,
                    privacy_scope=excluded.privacy_scope,
                    is_subjective=excluded.is_subjective,
                    importance=excluded.importance,
                    retention=excluded.retention,
                    uses=excluded.uses,
                    last_used=excluded.last_used,
                    emotion=excluded.emotion,
                    emotion_strength=excluded.emotion_strength,
                    status=excluded.status,
                    superseded_by=excluded.superseded_by,
                    source_ref=excluded.source_ref,
                    evidence_json=excluded.evidence_json,
                    meta_json=excluded.meta_json,
                    event_ts=excluded.event_ts,
                    updated_at=excluded.updated_at
                """,
                (
                    mid, kind, content, summary, platform, chat_id, str(owner_qq),
                    privacy_scope, subjective, int(importance), float(retention), int(uses),
                    float(last_used), emotion, float(emotion_strength), status, superseded_by,
                    source_ref, _jdump(evidence or []), _jdump(meta or {}), e_ts, c_ts, u_ts,
                ),
            )
            fts_text = f"{summary}\n{content}".strip() if summary else content
            self.index.upsert_fts(
                "memory", mid, fts_text, chat_id=chat_id, privacy_scope=privacy_scope, status=status
            )
        return mid

    def upsert_relation(
        self,
        *,
        rel_id: str,
        memory_id: str,
        subject: str,
        predicate: str,
        obj: str,
        chat_id: str,
        privacy_scope: str,
        confidence: float = 0.8,
        status: str = "active",
        superseded_by: str = "",
        meta: dict | None = None,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> str:
        validate_scope(privacy_scope)
        now = time.time()
        c_ts = now if created_at is None else float(created_at)
        u_ts = now if updated_at is None else float(updated_at)
        with self.db.transaction() as conn:
            if memory_id:
                parent = conn.execute(
                    "SELECT chat_id, privacy_scope, status FROM memories WHERE id = ?",
                    (memory_id,),
                ).fetchone()
                if parent:
                    privacy_scope = intersect_scopes([privacy_scope, parent["privacy_scope"]])
                    if not chat_id:
                        chat_id = parent["chat_id"]
                    if parent["status"] not in ("active", "faded") and status == "active":
                        status = parent["status"]
            if privacy_scope == "quarantined" and status == "active":
                status = "quarantined"
            tomb = conn.execute(
                "SELECT 1 FROM tombstones WHERE target_type = 'relation' AND target_id = ?",
                (rel_id,),
            ).fetchone()
            if tomb:
                status = "deleted"
            conn.execute(
                """
                INSERT INTO relations(
                    id, memory_id, subject, predicate, object, chat_id, privacy_scope,
                    confidence, status, superseded_by, meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    memory_id=excluded.memory_id,
                    subject=excluded.subject,
                    predicate=excluded.predicate,
                    object=excluded.object,
                    chat_id=excluded.chat_id,
                    privacy_scope=excluded.privacy_scope,
                    confidence=excluded.confidence,
                    status=excluded.status,
                    superseded_by=excluded.superseded_by,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at
                """,
                (
                    rel_id, memory_id, subject, predicate, obj, chat_id, privacy_scope,
                    float(confidence), status, superseded_by, _jdump(meta or {}), c_ts, u_ts,
                ),
            )
            rel_text = f"{subject} {predicate} {obj}".strip()
            self.index.upsert_fts(
                "relation", rel_id, rel_text, chat_id=chat_id, privacy_scope=privacy_scope, status=status
            )
        return rel_id

    def get(self, mem_id: str) -> dict | None:
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
        return self._row(row) if row else None

    def promote_to_person_fact(self, source_mem_id: str, fact_content: str, *, actor: str = "system") -> str:
        """Promote an objective memory into a person_fact. Rejects subjective inner_voice memories."""
        src = self.get(source_mem_id)
        if src is None:
            raise KeyError(f"source memory not found: {source_mem_id}")
        if src["is_subjective"] or src["kind"] == "inner_voice":
            raise ValueError("cannot promote subjective inner_voice memory to objective person_fact")
        return self.upsert(
            kind="person_fact",
            content=fact_content,
            privacy_scope=src["privacy_scope"],
            chat_id=src["chat_id"],
            platform=src["platform"],
            owner_qq=src["owner_qq"],
            is_subjective=False,
            importance=max(2, int(src["importance"])),
            source_ref=f"promoted_from:{source_mem_id}",
            evidence=[{"source_memory_id": source_mem_id, "actor": actor}],
            event_ts=src["event_ts"],
        )

    def supersede(
        self,
        old_id: str,
        new_content: str,
        *,
        reason: str,
        evidence_text: str,
        evidence_msg_id: str = "",
        actor: str = "system",
        owner_qq: str | None = None,
        evidence: list | None = None,
        status: str = "active",
        event_ts: float | None = None,
        changed: bool = False,
        replacement_id: str = "",
        meta: dict | None = None,
    ) -> str:
        """Replace a memory via an audited supersession chain (never blind-delete without evidence)."""
        if not evidence_text or not evidence_text.strip():
            raise ValueError("supersede requires non-empty evidence_text")
        with self.db.transaction() as conn:
            old = self.get(old_id)
            if old is None:
                raise KeyError(f"memory not found: {old_id}")
            if old["superseded_by"] or old["status"] not in ("active", "faded", "disputed"):
                raise ValueError("cannot correct an inactive or already superseded memory")
            when = old["event_ts"] if event_ts is None else event_ts
            if changed and (when <= old["event_ts"] or old["status"] == "disputed"):
                raise ValueError("a real change requires a later effective time and a confirmed predecessor")
            if replacement_id:
                target = self.get(replacement_id)
                if (not target or replacement_id == old_id or target["status"] != "active"
                        or any(old[key] != target[key] for key in
                               ("platform", "chat_id", "privacy_scope", "owner_qq", "kind", "is_subjective"))
                        or target["content"] != new_content or (changed and target["event_ts"] != when)):
                    raise ValueError("invalid replacement target")
            unchanged = new_content == old["content"]
            new_id = replacement_id or self.upsert(
                kind=old["kind"],
                content=new_content,
                summary=old["summary"] if unchanged else "",
                platform=old["platform"],
                chat_id=old["chat_id"],
                owner_qq=old["owner_qq"] if owner_qq is None else owner_qq,
                privacy_scope=old["privacy_scope"],
                is_subjective=bool(old["is_subjective"]),
                importance=old["importance"],
                retention=max(0.8, float(old["retention"])),
                uses=0 if changed else old["uses"],
                last_used=0 if changed else old["last_used"],
                status=status,
                source_ref=f"supersedes:{old_id}",
                evidence=evidence or [{"msg_id": evidence_msg_id, "text": evidence_text[:300], "reason": reason}],
                meta={**(old["meta"] if meta is None else meta), "supersedes": old_id},
                event_ts=when,
            )
            now = time.time()
            conn.execute(
                """UPDATE memories SET status='superseded', superseded_by=?, updated_at=?,
                   meta_json=CASE WHEN ? THEN json_set(meta_json, '$.valid_until', ?) ELSE meta_json END
                   WHERE id=?""",
                (new_id, now, changed, when, old_id),
            )
            conn.execute(
                """
                UPDATE relations SET status = 'superseded', superseded_by = ?, updated_at = ?
                WHERE memory_id = ? AND status = 'active'
                """,
                (new_id, now, old_id),
            )
            conn.execute(
                """
                INSERT INTO memory_corrections(
                    target_type, target_id, replacement_id, action, reason,
                    evidence_text, evidence_msg_id, actor, created_at
                ) VALUES ('memory', ?, ?, 'supersede', ?, ?, ?, ?, ?)
                """,
                (old_id, new_id, reason, evidence_text[:500], evidence_msg_id, actor, now),
            )
            if unchanged and not replacement_id and status in ("active", "faded"):
                conn.execute(
                    "UPDATE vectors SET owner_id = ? WHERE owner_type = 'memory' AND owner_id = ?",
                    (new_id, old_id),
                )
            self.index.delete_index("memory", old_id)
            for row in conn.execute("SELECT id FROM relations WHERE memory_id = ?", (old_id,)):
                self.index.delete_index("relation", row["id"])
        return new_id

    def withdraw(self, mem_id: str, *, reason: str, actor: str, disputed: bool = False,
                 evidence_msg_id: str = "", evidence_text: str = "") -> bool:
        """Hide a claim and its dependent indexes in the same audited transaction."""
        now = time.time()
        status = "disputed" if disputed else "forgotten"
        with self.db.transaction() as conn:
            cur = conn.execute(
                """UPDATE memories SET status=?, retention=CASE WHEN ? THEN retention ELSE 0.05 END,
                   updated_at=? WHERE id=? AND status IN ('active','faded') AND superseded_by=''""",
                (status, disputed, now, mem_id),
            )
            if cur.rowcount == 0:
                return False
            conn.execute(
                """
                INSERT INTO memory_corrections(
                    target_type, target_id, action, reason, actor, created_at, evidence_msg_id, evidence_text
                ) VALUES ('memory', ?, ?, ?, ?, ?, ?, ?)
                """,
                (mem_id, "dispute" if disputed else "forget", reason, actor, now, evidence_msg_id, evidence_text[:500]),
            )
            self.index.delete_index("memory", mem_id)
            for r in conn.execute("SELECT id FROM relations WHERE memory_id=? AND status='active'", (mem_id,)):
                self.index.delete_index("relation", r["id"])
            conn.execute("UPDATE relations SET status=?, updated_at=? WHERE memory_id=? AND status='active'",
                         (status, now, mem_id))
        return True

    def forget(self, mem_id: str, *, reason: str = "decay", actor: str = "system") -> bool:
        return self.withdraw(mem_id, reason=reason, actor=actor)

    def hard_delete(self, target_type: str, target_id: str, *, reason: str, actor: str = "owner") -> dict:
        """Hard delete with durable tombstone and propagation to derived relations & profiles."""
        now = time.time()
        propagated: list[str] = []
        with self.db.transaction() as conn:
            if target_type == "memory":
                conn.execute(
                    "UPDATE memories SET status = 'deleted', updated_at = ? WHERE id = ?",
                    (now, target_id),
                )
                rels = [
                    r["id"]
                    for r in conn.execute("SELECT id FROM relations WHERE memory_id = ?", (target_id,)).fetchall()
                ]
                for rid in rels:
                    conn.execute(
                        "UPDATE relations SET status = 'deleted', updated_at = ? WHERE id = ?",
                        (now, rid),
                    )
                    propagated.append(f"relation:{rid}")
                # Propagate to person_profiles that cite target_id in evidence_ids_json
                for prof in conn.execute("SELECT person_key, scope, evidence_ids_json FROM person_profiles").fetchall():
                    eids = _jload(prof["evidence_ids_json"], [])
                    if target_id in eids:
                        conn.execute(
                            "DELETE FROM person_profiles WHERE person_key = ? AND scope = ?",
                            (prof["person_key"], prof["scope"]),
                        )
                        propagated.append(f"profile:{prof['person_key']}:{prof['scope']}")
            elif target_type == "relation":
                conn.execute(
                    "UPDATE relations SET status = 'deleted', updated_at = ? WHERE id = ?",
                    (now, target_id),
                )
            elif target_type == "knowledge":
                conn.execute(
                    "UPDATE knowledge_cards SET status = 'deleted', updated_at = ? WHERE id = ?",
                    (now, target_id),
                )
            elif target_type == "self_fact":
                conn.execute(
                    "UPDATE self_facts SET status = 'deleted', updated_at = ? WHERE id = ?",
                    (now, target_id),
                )
            conn.execute(
                """
                INSERT INTO tombstones(target_type, target_id, reason, actor, propagated_ids_json, deleted_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(target_type, target_id) DO UPDATE SET
                    reason=excluded.reason,
                    actor=excluded.actor,
                    propagated_ids_json=excluded.propagated_ids_json,
                    deleted_at=excluded.deleted_at
                """,
                (target_type, target_id, reason, actor, _jdump(propagated), now),
            )
            conn.execute(
                """
                INSERT INTO memory_corrections(target_type, target_id, action, reason, actor, created_at)
                VALUES (?, ?, 'hard_delete', ?, ?, ?)
                """,
                (target_type, target_id, reason, actor, now),
            )
        self.index.delete_index(target_type, target_id)
        for p in propagated:
            if p.startswith("relation:"):
                self.index.delete_index("relation", p.split(":", 1)[1])
        return {"target_type": target_type, "target_id": target_id, "propagated": propagated}

    def replay_tombstones(self) -> int:
        """Re-apply all persisted tombstones (safe after restoring from an older backup)."""
        with self.db.readonly() as conn:
            rows = conn.execute("SELECT target_type, target_id, reason, actor FROM tombstones").fetchall()
        for r in rows:
            self.hard_delete(r["target_type"], r["target_id"], reason=r["reason"], actor=r["actor"])
        return len(rows)

    def count_by_status(self) -> dict[str, int]:
        with self.db.readonly() as conn:
            rows = conn.execute("SELECT status, COUNT(*) as n FROM memories GROUP BY status").fetchall()
        return {str(r["status"]): int(r["n"]) for r in rows}

    @staticmethod
    def _row(r) -> dict:
        d = dict(r)
        d["is_subjective"] = bool(d.get("is_subjective"))
        d["evidence"] = _jload(d.pop("evidence_json", "[]"), [])
        d["meta"] = _jload(d.pop("meta_json", "{}"), {})
        return d


class KnowledgeRepo:
    """Layer 3: World knowledge cards, group jargon, behavior lessons, and reversible merge queue."""

    HALF_LIFE_BY_LEVEL = {0: 21.0, 1: 60.0, 2: 180.0, 3: 365.0}

    def __init__(self, db: MemoryDB, index: SearchIndexRepo):
        self.db = db
        self.index = index

    def upsert_card(
        self,
        *,
        card_id: str,
        name: str,
        aliases: list[str] | None = None,
        kind: str = "",
        what: str = "",
        facts: list[str] | None = None,
        unsure: list[str] | None = None,
        opinion: str = "",
        links: list | None = None,
        corrections: list | None = None,
        privacy_scope: str = "public",
        source_chats: list[str] | None = None,
        level: int = 0,
        uses: int = 0,
        last_used: float = 0.0,
        last_seen: float = 0.0,
        status: str = "active",
        merged_into: str = "",
        meta: dict | None = None,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> str:
        validate_scope(privacy_scope)
        now = time.time()
        c_ts = now if created_at is None else float(created_at)
        u_ts = now if updated_at is None else float(updated_at)
        lv = max(0, min(3, int(level)))
        hl = self.HALF_LIFE_BY_LEVEL[lv] * (2.0 ** min(int(uses), 4))
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO knowledge_cards(
                    id, name, aliases_json, kind, what, facts_json, unsure_json, opinion,
                    links_json, corrections_json, privacy_scope, source_chats_json,
                    level, uses, last_used, last_seen, half_life_days, status, merged_into,
                    meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    aliases_json=excluded.aliases_json,
                    kind=excluded.kind,
                    what=excluded.what,
                    facts_json=excluded.facts_json,
                    unsure_json=excluded.unsure_json,
                    opinion=excluded.opinion,
                    links_json=excluded.links_json,
                    corrections_json=excluded.corrections_json,
                    privacy_scope=excluded.privacy_scope,
                    source_chats_json=excluded.source_chats_json,
                    level=excluded.level,
                    uses=excluded.uses,
                    last_used=excluded.last_used,
                    last_seen=excluded.last_seen,
                    half_life_days=excluded.half_life_days,
                    status=excluded.status,
                    merged_into=excluded.merged_into,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at
                """,
                (
                    card_id, name, _jdump(aliases or []), kind, what,
                    _jdump(facts or []), _jdump(unsure or []), opinion,
                    _jdump(links or []), _jdump(corrections or []),
                    privacy_scope, _jdump(source_chats or []),
                    lv, int(uses), float(last_used), float(last_seen or c_ts),
                    hl, status, merged_into, _jdump(meta or {}), c_ts, u_ts,
                ),
            )
        text = " ".join(filter(None, [name, " ".join(aliases or []), what, " ".join(facts or [])]))
        self.index.upsert_fts(
            "knowledge", card_id, text, chat_id="", privacy_scope=privacy_scope, status=status
        )
        return card_id

    def get_card(self, card_id: str) -> dict | None:
        with self.db.readonly() as conn:
            r = conn.execute("SELECT * FROM knowledge_cards WHERE id = ?", (card_id,)).fetchone()
        return self._card_row(r) if r else None

    def retention_of(self, card: dict, now: float | None = None) -> float:
        """Long half-life decay for all cards (including level >= 2, no immortal cards)."""
        now = time.time() if now is None else float(now)
        created = float(card["created_at"]) if card.get("created_at") is not None else now
        anchor = max(float(card.get("last_used") or 0.0), float(card.get("last_seen") or 0.0), created)
        days = max(0.0, (now - anchor) / 86400.0)
        hl = max(1.0, float(card.get("half_life_days") or self.HALF_LIFE_BY_LEVEL.get(int(card.get("level", 0)), 30.0)))
        return math.pow(2.0, -days / hl)

    def credit_use(self, card_id: str, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        card = self.get_card(card_id)
        if not card or card["status"] != "active":
            return False
        uses = int(card["uses"]) + 1
        lv = min(3, max(int(card["level"]), 1 if uses >= 2 else 0, 2 if uses >= 5 else 0))
        hl = self.HALF_LIFE_BY_LEVEL[lv] * (2.0 ** min(uses, 4))
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE knowledge_cards SET uses = ?, level = ?, last_used = ?, half_life_days = ?, updated_at = ? WHERE id = ?",
                (uses, lv, now, hl, now, card_id),
            )
        return True

    def merge_cards(
        self,
        source_id: str,
        target_id: str,
        *,
        confidence: float,
        reason: str,
        auto: bool = False,
        now: float | None = None,
    ) -> int:
        """Merge source card into target card with full reversible snapshot in merge_queue."""
        now = time.time() if now is None else float(now)
        src = self.get_card(source_id)
        dst = self.get_card(target_id)
        if not src or not dst:
            raise KeyError(f"missing card for merge: {source_id} -> {target_id}")
        snapshot = {"source": src, "target": dst}
        status = "auto_merged" if auto else "approved"
        merged_aliases = list(dict.fromkeys([*dst["aliases"], src["name"], *src["aliases"]]))
        if dst["name"] in merged_aliases:
            merged_aliases.remove(dst["name"])
        merged_facts = list(dict.fromkeys([*dst["facts"], *src["facts"]]))
        merged_unsure = list(dict.fromkeys([*dst["unsure"], *src["unsure"]]))
        merged_scope = intersect_scopes([dst["privacy_scope"], src["privacy_scope"]])
        merged_chats = list(dict.fromkeys([*dst["source_chats"], *src["source_chats"]]))
        self.upsert_card(
            card_id=dst["id"],
            name=dst["name"],
            aliases=merged_aliases,
            kind=dst["kind"] or src["kind"],
            what=dst["what"] or src["what"],
            facts=merged_facts,
            unsure=merged_unsure,
            opinion=dst["opinion"] or src["opinion"],
            links=dst["links"] + src["links"],
            corrections=dst["corrections"] + src["corrections"],
            privacy_scope=merged_scope,
            source_chats=merged_chats,
            level=max(dst["level"], src["level"]),
            uses=dst["uses"] + src["uses"],
            last_used=max(dst["last_used"], src["last_used"]),
            last_seen=max(dst["last_seen"], src["last_seen"]),
            meta=dst["meta"],
            created_at=min(dst["created_at"], src["created_at"]),
            updated_at=now,
        )
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE knowledge_cards SET status = 'merged', merged_into = ?, updated_at = ? WHERE id = ?",
                (target_id, now, source_id),
            )
            cur = conn.execute(
                """
                INSERT INTO merge_queue(source_id, target_id, confidence, reason, status, snapshot_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (source_id, target_id, float(confidence), reason, status, _jdump(snapshot), now, now),
            )
            mid = int(cur.lastrowid)
        self.index.delete_index("knowledge", source_id)
        return mid

    def undo_merge(self, merge_id: int, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        with self.db.readonly() as conn:
            row = conn.execute("SELECT * FROM merge_queue WHERE id = ?", (int(merge_id),)).fetchone()
        if not row or row["status"] not in ("auto_merged", "approved"):
            return False
        snap = _jload(row["snapshot_json"], {})
        src, dst = snap.get("source"), snap.get("target")
        if not src or not dst:
            return False
        for card in (src, dst):
            self.upsert_card(
                card_id=card["id"],
                name=card["name"],
                aliases=card["aliases"],
                kind=card["kind"],
                what=card["what"],
                facts=card["facts"],
                unsure=card["unsure"],
                opinion=card["opinion"],
                links=card["links"],
                corrections=card["corrections"],
                privacy_scope=card["privacy_scope"],
                source_chats=card["source_chats"],
                level=card["level"],
                uses=card["uses"],
                last_used=card["last_used"],
                last_seen=card["last_seen"],
                status=card["status"],
                merged_into=card["merged_into"],
                meta=card["meta"],
                created_at=card["created_at"],
                updated_at=now,
            )
        with self.db.transaction() as conn:
            conn.execute("UPDATE merge_queue SET status = 'undone', updated_at = ? WHERE id = ?", (now, int(merge_id)))
        return True

    def enqueue_merge(self, source_id: str, target_id: str, *, confidence: float, reason: str, now: float | None = None) -> int:
        now = time.time() if now is None else float(now)
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO merge_queue(source_id, target_id, confidence, reason, status, snapshot_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', '{}', ?, ?)
                """,
                (source_id, target_id, float(confidence), reason, now, now),
            )
            return int(cur.lastrowid)

    def list_merge_queue(self, status: str | None = None) -> list[dict]:
        with self.db.readonly() as conn:
            if status:
                rows = conn.execute("SELECT * FROM merge_queue WHERE status = ? ORDER BY id DESC", (status,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM merge_queue ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]

    def upsert_jargon(self, *, term_id: str, chat_id: str, term: str, meaning: str,
                      examples: list | None = None, uses: int = 0, status: str = "active",
                      meta: dict | None = None, updated_at: float | None = None) -> None:
        ts = time.time() if updated_at is None else float(updated_at)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO jargon_terms(id, chat_id, term, meaning, examples_json, uses, status, meta_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    meaning=excluded.meaning, examples_json=excluded.examples_json,
                    uses=excluded.uses, status=excluded.status, meta_json=excluded.meta_json, updated_at=excluded.updated_at
                """,
                (term_id, chat_id, term, meaning, _jdump(examples or []), int(uses), status, _jdump(meta or {}), ts),
            )

    def upsert_lesson(self, *, lesson_id: str, situation: str, lesson: str, where_scope: str = "",
                      count: int = 1, strong: bool = False, status: str = "active",
                      evidence: list | None = None, meta: dict | None = None,
                      created_at: float | None = None, updated_at: float | None = None) -> None:
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO behavior_lessons(
                    id, situation, lesson, where_scope, count, strong, status,
                    evidence_json, meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    situation=excluded.situation, lesson=excluded.lesson, where_scope=excluded.where_scope,
                    count=excluded.count, strong=excluded.strong, status=excluded.status,
                    evidence_json=excluded.evidence_json, meta_json=excluded.meta_json, updated_at=excluded.updated_at
                """,
                (
                    lesson_id, situation, lesson, where_scope, int(count), 1 if strong else 0,
                    status, _jdump(evidence or []), _jdump(meta or {}),
                    now if created_at is None else float(created_at),
                    now if updated_at is None else float(updated_at),
                ),
            )

    @staticmethod
    def _card_row(r) -> dict:
        d = dict(r)
        for k in ("aliases", "facts", "unsure", "links", "corrections", "source_chats"):
            d[k] = _jload(d.pop(f"{k}_json", "[]"), [])
        d["meta"] = _jload(d.pop("meta_json", "{}"), {})
        return d


class LifeRepo:
    """Layer 4: Diaries, self-facts, person identities, and persona version snapshots."""

    def __init__(self, db: MemoryDB, index: SearchIndexRepo):
        self.db = db
        self.index = index

    def upsert_diary(self, *, period: str, period_key: str, full_text: str, public_text: str,
                     brief: str = "", label: str = "", todos: list | None = None, written_at: float | None = None) -> str:
        did = f"{period}:{period_key}"
        ts = time.time() if written_at is None else float(written_at)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO diary_entries(id, period, period_key, label, full_text, public_text, brief, todos_json, written_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    label=excluded.label, full_text=excluded.full_text, public_text=excluded.public_text,
                    brief=excluded.brief, todos_json=excluded.todos_json, written_at=excluded.written_at
                """,
                (did, period, period_key, label, full_text, public_text, brief, _jdump(todos or []), ts),
            )
        return did

    def upsert_self_fact(self, *, fact_id: str, origin: str, fact: str, kind: str = "",
                         count: int = 1, status: str = "active", evidence: dict | None = None,
                         updated_at: float | None = None) -> None:
        ts = time.time() if updated_at is None else float(updated_at)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO self_facts(id, origin, kind, fact, count, status, evidence_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    origin=excluded.origin, kind=excluded.kind, fact=excluded.fact,
                    count=excluded.count, status=excluded.status, evidence_json=excluded.evidence_json,
                    updated_at=excluded.updated_at
                """,
                (fact_id, origin, kind, fact, int(count), status, _jdump(evidence or {}), ts),
            )
        self.index.upsert_fts("self_fact", fact_id, fact, chat_id="", privacy_scope="public", status=status)

    def upsert_person(self, *, person_key: str, display_name: str = "", is_owner: bool = False,
                      accounts: dict | None = None, aliases: list | None = None, note: str = "",
                      meta: dict | None = None, updated_at: float | None = None) -> None:
        ts = time.time() if updated_at is None else float(updated_at)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO person_identities(person_key, display_name, is_owner, accounts_json, aliases_json, note, meta_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(person_key) DO UPDATE SET
                    display_name=excluded.display_name, is_owner=excluded.is_owner,
                    accounts_json=excluded.accounts_json, aliases_json=excluded.aliases_json,
                    note=excluded.note, meta_json=excluded.meta_json, updated_at=excluded.updated_at
                """,
                (person_key, display_name, 1 if is_owner else 0, _jdump(accounts or {}),
                 _jdump(aliases or []), note, _jdump(meta or {}), ts),
            )

    def upsert_persona_version(self, *, filename: str, content: str, updated_at: float | None = None) -> str:
        import hashlib
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        pid = f"{filename}:{sha[:12]}"
        ts = time.time() if updated_at is None else float(updated_at)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO persona_versions(id, filename, sha256, content, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pid, filename, sha, content, ts),
            )
        return pid


class OpsRepo:
    """Layer 5: Open loops, action jobs, and per-task watermarks."""

    def __init__(self, db: MemoryDB):
        self.db = db

    def record_loop(self, *, platform: str, chat: str, scope: str, person: str, name: str,
                    what: str, quote: str, due: str, importance: int, ts: float, meta: dict) -> str:
        """Both extractors share the same identity. Replays cannot reset a reminder or reopen it."""
        key = f"{platform}:{scope}:{chat}:{person}:{what}:{due}"
        lid = "lp_" + hashlib.sha1(key.encode()).hexdigest()[:14]
        with self.db.transaction() as conn:
            existing = conn.execute("""
                SELECT id FROM open_loops WHERE chat_id=? AND privacy_scope=? AND person_id=?
                  AND coalesce(json_extract(meta_json,'$.platform'),'qq')=?
                  AND (id=? OR (status='open' AND what=? AND (due_date=? OR due_date='' OR ?='')))
                LIMIT 1""", (chat, scope, person, platform, lid, what, due, due)).fetchone()
            if existing:
                return existing[0]
            return self.upsert_loop(
                loop_id=lid, chat_id=chat, privacy_scope=scope, person_id=person, person_name=name,
                what=what, quote=quote, due_date=due, importance=importance, created_at=ts,
                meta={**meta, "platform": platform},
            )

    def qq_loops(self, chat: str, scope: str, senders) -> list[dict]:
        """Scope by real chat and speaker before exposing any reminder to the legacy hooks."""
        with self.db.readonly() as conn:
            rows = conn.execute("""
                SELECT * FROM open_loops WHERE chat_id=? AND privacy_scope=?
                  AND person_id IN (SELECT value FROM json_each(?))
                  AND coalesce(json_extract(meta_json,'$.platform'),'qq')='qq'
                  AND (id GLOB 'loop:*' OR (id GLOB 'lp_*' AND status='open'))
                """, (chat, scope, _jdump(list(senders))))
            return [{**row, "meta": _jload(row["meta_json"], {})} for row in rows]

    def update_loop(self, item: dict, *, shown: bool = False) -> None:
        with self.db.transaction() as conn:
            if shown:
                conn.execute("""
                    UPDATE open_loops SET meta_json=json_set(meta_json,
                        '$.shown',coalesce(json_extract(meta_json,'$.shown'),0)+1,'$.last_shown',?)
                    WHERE id=? AND status='open'""", (item["last_shown"], item["_row_id"]))
                return
            fields = {k: item[k] for k in ("closed", "last_seen", "history") if k in item}
            conn.execute("""
                UPDATE open_loops SET status=?, result=?, due_date=?, updated_at=?, meta_json=json_patch(meta_json,?)
                WHERE id=? AND status='open'""",
                (item["status"], item.get("result", ""), item.get("date", ""), time.time(),
                 _jdump(fields), item["_row_id"]))

    def upsert_loop(
        self,
        *,
        loop_id: str,
        chat_id: str,
        privacy_scope: str,
        what: str,
        person_id: str = "",
        person_name: str = "",
        quote: str = "",
        due_date: str = "",
        importance: int = 1,
        status: str = "open",
        result: str = "",
        meta: dict | None = None,
        created_at: float | None = None,
        updated_at: float | None = None,
    ) -> str:
        validate_scope(privacy_scope)
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO open_loops(
                    id, chat_id, privacy_scope, person_id, person_name, what, quote,
                    due_date, importance, status, result, meta_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    chat_id=excluded.chat_id, privacy_scope=excluded.privacy_scope,
                    person_id=excluded.person_id, person_name=excluded.person_name,
                    what=excluded.what, quote=excluded.quote, due_date=excluded.due_date,
                    importance=excluded.importance, status=excluded.status, result=excluded.result,
                    meta_json=excluded.meta_json, updated_at=excluded.updated_at
                WHERE excluded.updated_at >= open_loops.updated_at
                  AND (open_loops.status='open' OR excluded.status<>'open')
                """,
                (
                    loop_id, chat_id, privacy_scope, str(person_id), person_name, what, quote,
                    due_date, int(importance), status, result, _jdump(meta or {}),
                    now if created_at is None else float(created_at),
                    now if updated_at is None else float(updated_at),
                ),
            )
        return loop_id

    def get_watermark(self, task_name: str) -> tuple[int, dict]:
        with self.db.readonly() as conn:
            row = conn.execute(
                "SELECT last_message_id, cursor_json FROM task_watermarks WHERE task_name = ?",
                (task_name,),
            ).fetchone()
        if not row:
            return 0, {}
        return int(row["last_message_id"]), _jload(row["cursor_json"], {})

    def set_watermark(self, task_name: str, last_message_id: int, cursor: dict | None = None) -> None:
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO task_watermarks(task_name, last_message_id, cursor_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(task_name) DO UPDATE SET
                    last_message_id=excluded.last_message_id,
                    cursor_json=excluded.cursor_json,
                    updated_at=excluded.updated_at
                """,
                (task_name, int(last_message_id), _jdump(cursor or {}), now),
            )


class UnifiedMemoryStore:
    """Facade exposing all 6 layer-isolated repositories over a single kaju_mem.db."""

    def __init__(self, path=None):
        self.db = MemoryDB(path)
        self.index = SearchIndexRepo(self.db)
        self.raw = RawEventRepo(self.db)
        self.memories = MemoryRepo(self.db, self.index)
        self.knowledge = KnowledgeRepo(self.db, self.index)
        self.life = LifeRepo(self.db, self.index)
        self.ops = OpsRepo(self.db)

    def close(self) -> None:
        self.db.close()
