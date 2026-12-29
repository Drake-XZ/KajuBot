"""Bind extracted assertions to their source, without treating a speaker as every event's subject."""

from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher


def sender_ref(row: dict) -> str:
    """Stable within this chat. Never expose the account number as a model-facing identifier."""
    if not row.get("sender_id"):
        return ""
    key = "\0".join(str(row[k]) for k in ("platform", "chat_id", "sender_id"))
    return "u_" + hashlib.blake2s(key.encode(), digest_size=8).hexdigest()


def _supports(text: str, fact: str, name: str, *, literal: bool) -> bool:
    """A topic match alone is insufficient. Require a self-report with matching details."""
    if re.search(r'[?？吗“「『"]|听说|据说|转发|引用', text):
        return False
    if re.search(r"[他她你]|我(?:的)?(?:朋友|同学|同事|家人)", text + fact):
        return False
    claim = fact.removeprefix(name).removeprefix("我").strip(" ，。:：")
    if not claim or bool(re.search(r"[不没无未]", claim)) != bool(re.search(r"[不没无未]", text)):
        return False
    if "我" not in text and not (name and text.startswith(name)):
        return literal and claim == text.strip(" ，。:：")
    if claim in text:
        return True
    # Do not infer an object from a shared verb ("选了海豚" and "选了海豹").
    matches = [m for m in SequenceMatcher(None, claim, text, autojunk=False).get_matching_blocks() if m.size >= 2]
    return (
        len(matches) >= 2 and matches[-1].a + matches[-1].size == len(claim)
        and max(m.size for m in matches) >= 3 and sum(m.size for m in matches) * 2 >= len(claim)
    )


def source_for(
    rows: list[dict], who: str, *, fact: str = "", quote: str = "", legacy: bool = False,
) -> dict | None:
    """Find one unambiguous source per assertion. Never bridge different speakers."""
    if not who:
        return None
    candidates = []
    for row in rows:
        refs = {row["sender_id"], row["sender_name"], sender_ref(row)}
        if legacy:
            refs.add(str(row["id"]))
            if row["scope"].startswith("private_") and row["chat_id"] == "p" + row["sender_id"]:
                refs.add(row["chat_id"])
        if who in refs:
            candidates.append(row)
    if len({r["sender_id"] for r in candidates}) != 1:
        return None
    sender = candidates[0]["sender_id"]
    if not sender or any(r["role"] != "user" for r in candidates):
        return None
    if quote:
        candidates = [r for r in candidates if quote in r["content"]]
    if not fact:
        return candidates[0] if len(candidates) == 1 else None

    others = {r["sender_name"] for r in rows if r["sender_id"] != sender and r["sender_name"]}
    if any(name in fact for name in others):
        return None
    candidates = [r for r in candidates if not any(name in r["content"] for name in others)]
    parts = [fact] if legacy else re.split(r"[,，。;；\n]+", fact.strip(" ,，。;；\n"))
    ids = set()
    for part in parts:
        hits = [r for r in candidates if _supports(r["content"], part, r["sender_name"], literal=bool(ids))]
        if len(hits) != 1:
            return None
        ids.add(hits[0]["id"])
    block = [r for r in rows if min(ids) <= r["id"] <= max(ids)]
    if any(r["sender_id"] != sender or r["role"] != "user" for r in block):
        return None
    return {**block[-1], "msg_ids": sorted(ids)}


def evidence_for(row: dict, quote: str = "") -> list[dict]:
    item = {"msg_ids": row.get("msg_ids", [row["id"]]), "sender_id": row["sender_id"], "sender_name": row["sender_name"]}
    if quote:
        item["quote"] = quote[:200]
    return [item]
