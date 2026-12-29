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


_CLAUSES = re.compile(r"[,，。;；\n]+")
_INDIRECT = re.compile(
    r'[?？吗“「『"]|听说|据说|转发|引用|如果|假如|要是|假设|打算|计划|准备|想要|可能|好像|也许|'
    r'我[^,，。;；\n]{0,8}(?:看见|看到|听见|听到|听.{1,4}说|发现|觉得|以为|猜|问|帮|替|让)|'
    r'[他她你]|我(?:的)?(?:朋友|同学|同事|家人|爸|妈|哥|姐|弟|妹|室友|老师)'
)
_NEGATED = re.compile(r"不|没|并非|从未")
_QUALIFIED = re.compile(r"以前|曾经|过去|临时|暂时|原来")


def _matches(text: str, claim: str) -> bool:
    if bool(_NEGATED.search(claim)) != bool(_NEGATED.search(text)):
        return False
    if claim in text:
        return True
    # Do not infer an object from a shared verb ("选了海豚" and "选了海豹").
    matches = [m for m in SequenceMatcher(None, claim, text, autojunk=False).get_matching_blocks() if m.size >= 2]
    return (
        len(matches) >= 2 and matches[-1].a + matches[-1].size == len(claim)
        and max(m.size for m in matches) >= 3 and sum(m.size for m in matches) * 2 >= len(claim)
    )


def _supports(text: str, fact: str, name: str, *, literal: bool) -> bool:
    """Negation is clause-local. A reported actor is not necessarily the sender."""
    claim = fact.removeprefix(name).removeprefix("我").strip(" ，。:：")
    if not claim or _INDIRECT.search(text) or _INDIRECT.search(fact):
        return False
    anchored = False
    for clause in _CLAUSES.split(text.strip()):
        clause = clause.strip()
        if not clause:
            continue
        if _QUALIFIED.search(clause) and not _QUALIFIED.search(claim):
            continue
        own = clause.startswith(("我", "本人")) or bool(name and clause.startswith(name))
        if own or (anchored and clause.startswith(("现在", "目前", "改成", "搬到", "已经", "还", "而是"))):
            if _matches(clause, claim):
                return True
        if literal and clause == claim:
            return True
        anchored = own
    # An expressed opinion about a topic is not evidence of having performed an action.
    return "我" in text and claim.startswith("关注") and _matches(text, claim)


def source_for(
    rows: list[dict], who: str, *, fact: str = "", quote: str = "", task: str = "", legacy: bool = False,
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
    if len({(r["platform"], r["chat_id"], r["scope"], r["sender_id"]) for r in candidates}) != 1:
        return None
    sender = candidates[0]["sender_id"]
    if not sender or any(r["role"] != "user" for r in candidates):
        return None
    if quote:
        candidates = [r for r in candidates if quote in r["content"]]
    others = {r["sender_name"] for r in rows if r["sender_id"] != sender and r["sender_name"]}
    if task:
        candidates = [
            r for r in candidates
            if not re.search(r"[?？吗]|听说|据说|我记得|[他她]要|我(?:的)?(?:朋友|同学|同事|室友|老师)", r["content"])
            and not any(name in r["content"] or name in task for name in others)
            and SequenceMatcher(None, task, r["content"], autojunk=False).find_longest_match().size >= 2
        ]
    if not fact:
        return candidates[0] if len(candidates) == 1 else None

    if any(name in fact for name in others):
        return None
    candidates = [r for r in candidates if not any(name in r["content"] for name in others)]
    parts = [fact] if legacy else _CLAUSES.split(fact.strip(" ,，。;；\n"))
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
