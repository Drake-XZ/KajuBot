"""P3b offline shadow evaluation of DirectReplyPolicy against real private chat history in kaju_mem.db."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "bot_setup"))

from kaju_core.conversation import DirectReplyPolicy, TurnContext  # noqa: E402
from kaju_core.infra import store as json_store  # noqa: E402
from kaju_core.mem import UnifiedMemoryStore  # noqa: E402

# Conservative audit heuristics catching turns that should NEVER skip Brain
_SUSPICIOUS_MISSED_TOOL = re.compile(r"查|搜|发说说|提醒|存|记住|改称呼|链接|http|视频|文件|群里", re.I)
_SUSPICIOUS_QUESTION = re.compile(r"[?？]|吗$|嘛$|呢$|怎么|为什么|为啥|谁|哪|多少")


def evaluate_private_history(db_path: Path, limit: int = 500) -> dict:
    store = UnifiedMemoryStore(db_path)
    try:
        with store.db.readonly() as conn:
            rows = conn.execute(
                """
                SELECT id, chat_id, sender_id, sender_name, content, captions_json
                FROM raw_messages
                WHERE scope = 'private_owner' AND role = 'user'
                ORDER BY ts DESC
                LIMIT ?
                """,
                (int(limit),),
            ).fetchall()
    finally:
        store.close()

    total = len(rows)
    eligible = 0
    blocked_reasons: dict[str, int] = {}
    suspicious_eligible: list[dict] = []
    eligible_samples: list[str] = []

    for r in rows:
        text = str(r["content"] or "").strip()
        has_media = bool(json.loads(r["captions_json"] or "[]")) or "[图片" in text or "[视频" in text or "[文件" in text
        turn = TurnContext(
            platform="qq",
            chat_id=str(r["chat_id"]),
            umo=f"aiocqhttp:FriendMessage:{r['sender_id']}",
            sender_id=str(r["sender_id"]),
            sender_name=str(r["sender_name"] or ""),
            sender_title="兄长大人",
            text=text,
            is_private=True,
            is_owner=True,
            has_media=has_media,
            has_quote="引用" in text,
        )
        dec = DirectReplyPolicy.evaluate(turn)
        if dec.eligible:
            eligible += 1
            if len(eligible_samples) < 12:
                eligible_samples.append(text[:40])
            if _SUSPICIOUS_MISSED_TOOL.search(text) or _SUSPICIOUS_QUESTION.search(text):
                suspicious_eligible.append({"id": r["id"], "text": text[:60]})
        else:
            blocked_reasons[dec.reason] = blocked_reasons.get(dec.reason, 0) + 1

    return {
        "total_private_user_turns": total,
        "eligible_count": eligible,
        "eligible_rate": round(eligible / max(1, total), 4),
        "suspicious_false_positives": len(suspicious_eligible),
        "suspicious_samples": suspicious_eligible[:10],
        "blocked_reasons": blocked_reasons,
        "safe_for_shadow_canary": len(suspicious_eligible) == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=str(ROOT / "kaju_data/self/kaju_mem/kaju_mem.db"))
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--out", default=str(ROOT / "kaju_data/cache/eval/p3b_shadow_eval.json"))
    args = parser.parse_args(argv)
    rep = evaluate_private_history(Path(args.db), limit=args.limit)
    if args.out:
        json_store.write_json(args.out, rep, indent=2)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["safe_for_shadow_canary"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
