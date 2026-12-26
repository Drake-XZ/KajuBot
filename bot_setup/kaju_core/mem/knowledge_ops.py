"""Knowledge card usage attribution (plan + semantic similarity) and reversible merge queue."""

from __future__ import annotations

import math
from difflib import SequenceMatcher

from .repos import UnifiedMemoryStore


def _cos(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    num = sum(x * y for x, y in zip(a, b))
    da = math.hypot(*a)
    db = math.hypot(*b)
    return num / (da * db) if da and db else 0.0


def attribute_knowledge_usage(
    store: UnifiedMemoryStore,
    *,
    reply_text: str,
    offered_cards: list[dict],
    plan: dict | None = None,
    reply_vec: list[float] | None = None,
    card_vecs: dict[str, list[float]] | None = None,
    sim_threshold: float = 0.58,
    now: float | None = None,
) -> list[str]:
    """Credit offered knowledge cards via Brain plan citation, name/alias mention, or semantic similarity."""
    if not offered_cards:
        return []
    reply_low = (reply_text or "").lower()
    plan_blob = ""
    if isinstance(plan, dict):
        parts = []
        for k in ("要表达的", "用到知识", "knowledge", "facts"):
            v = plan.get(k)
            if isinstance(v, list):
                parts.extend(str(x) for x in v)
            elif isinstance(v, str):
                parts.append(v)
        plan_blob = " ".join(parts).lower()

    credited: list[str] = []
    for card in offered_cards:
        cid = str(card.get("id") or "")
        if not cid:
            continue
        names = [str(card.get("name") or "").strip(), *(str(a).strip() for a in (card.get("aliases") or []))]
        names = [n for n in names if len(n) >= 2]
        hit = False
        if plan_blob and any(n.lower() in plan_blob for n in names):
            hit = True
        elif reply_low and any(n.lower() in reply_low for n in names):
            hit = True
        elif reply_vec and card_vecs and cid in card_vecs:
            if _cos(reply_vec, card_vecs[cid]) >= sim_threshold:
                hit = True
        if hit and store.knowledge.credit_use(cid, now=now):
            credited.append(cid)
    return credited


def _name_similarity(a: dict, b: dict) -> float:
    names_a = [a["name"].lower(), *(x.lower() for x in a["aliases"])]
    names_b = [b["name"].lower(), *(x.lower() for x in b["aliases"])]
    best = 0.0
    for na in names_a:
        for nb in names_b:
            if not na or not nb:
                continue
            if na == nb:
                return 1.0
            best = max(best, SequenceMatcher(None, na, nb).ratio())
    return best


def run_merge_pass(
    store: UnifiedMemoryStore,
    *,
    card_vecs: dict[str, list[float]] | None = None,
    auto_threshold: float = 0.90,
    queue_threshold: float = 0.78,
    now: float | None = None,
) -> dict[str, list[int]]:
    """Auto-merge high-confidence duplicates (with undo snapshot) and enqueue borderline candidates."""
    with store.db.readonly() as conn:
        rows = conn.execute("SELECT * FROM knowledge_cards WHERE status = 'active' ORDER BY uses DESC, created_at ASC").fetchall()
    cards = [store.knowledge._card_row(r) for r in rows]
    merged_ids: set[str] = set()
    auto_merged: list[int] = []
    queued: list[int] = []

    for i, dst in enumerate(cards):
        if dst["id"] in merged_ids:
            continue
        for src in cards[i + 1 :]:
            if src["id"] in merged_ids:
                continue
            nsim = _name_similarity(dst, src)
            vsim = (
                _cos(card_vecs[dst["id"]], card_vecs[src["id"]])
                if card_vecs and dst["id"] in card_vecs and src["id"] in card_vecs
                else 0.0
            )
            conf = max(nsim, 0.55 * nsim + 0.45 * vsim) if vsim else nsim
            if conf >= auto_threshold:
                mid = store.knowledge.merge_cards(
                    src["id"], dst["id"],
                    confidence=round(conf, 4),
                    reason=f"name_sim={nsim:.2f}, vec_sim={vsim:.2f}",
                    auto=True,
                    now=now,
                )
                merged_ids.add(src["id"])
                auto_merged.append(mid)
            elif conf >= queue_threshold:
                qid = store.knowledge.enqueue_merge(
                    src["id"], dst["id"],
                    confidence=round(conf, 4),
                    reason=f"candidate name_sim={nsim:.2f}, vec_sim={vsim:.2f}",
                    now=now,
                )
                queued.append(qid)
    return {"auto_merged": auto_merged, "queued": queued}


def format_merge_queue(store: UnifiedMemoryStore, limit: int = 15) -> str:
    """Format actionable output for `/佳树学到的 合并队列`."""
    rows = store.knowledge.list_merge_queue()[:limit]
    if not rows:
        return "合并队列目前是空的"
    lines = ["知识合并队列（可确认/撤销）："]
    for r in rows:
        src = store.knowledge.get_card(r["source_id"])
        dst = store.knowledge.get_card(r["target_id"])
        sname = src["name"] if src else r["source_id"]
        dname = dst["name"] if dst else r["target_id"]
        lines.append(f"· #{r['id']} [{r['status']}] {sname} -> {dname}（置信度 {r['confidence']:.2f}，{r['reason']}）")
    return "\n".join(lines)
