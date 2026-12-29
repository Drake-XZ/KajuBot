"""Audit legacy batch attributions. Dry runs apply the same operations to an in-memory snapshot."""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kaju_core.mem import UnifiedMemoryStore  # noqa: E402
from kaju_core.mem.attribution import evidence_for, source_for  # noqa: E402


def repair(store: UnifiedMemoryStore) -> dict[str, int]:
    counts = {"verified": 0, "skipped": 0}
    with store.db.transaction() as conn:
        records = conn.execute("""
            SELECT id FROM memories
            WHERE source_ref = 'batch_extract:' || chat_id AND kind IN ('person_fact','keepsake')
              AND status IN ('active','faded') AND superseded_by = '' AND is_subjective = 0
              AND privacy_scope != 'quarantined'
              AND NOT EXISTS (SELECT 1 FROM tombstones WHERE target_type='memory' AND target_id=memories.id)
        """).fetchall()
        for record in records:
            old = store.memories.get(record["id"])
            evidence = old["evidence"]
            if len(evidence) != 1 or not isinstance(evidence[0], dict) or "sender_id" in evidence[0]:
                continue
            ids = evidence[0].get("msg_ids")
            if not isinstance(ids, list) or not ids or not all(type(i) is int for i in ids):
                counts["skipped"] += 1
                continue
            rows = store.raw.by_ids(ids)
            scope = old["platform"], old["chat_id"], old["privacy_scope"]
            if len(rows) != len(ids) or any((r["platform"], r["chat_id"], r["scope"]) != scope for r in rows):
                counts["skipped"] += 1
                continue
            fact = old["content"] if old["kind"] == "person_fact" else ""
            quote = "" if fact else evidence[0].get("quote") or old["summary"]
            source = source_for(rows, old["owner_qq"], fact=fact, quote=quote, legacy=True) if fact or quote else None
            if source is None:
                counts["skipped"] += 1
                continue
            store.memories.supersede(
                old["id"], old["content"], actor="repair_attribution", reason="sender_binding_verified",
                owner_qq=source["sender_id"], status=old["status"], evidence=evidence_for(source, quote),
                evidence_msg_id=str(source["id"]), evidence_text=source["content"],
            )
            counts["verified"] += 1
        if not store.db.quick_check():
            raise RuntimeError("Database quick_check failed")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error("--db must point to an existing database")
    with closing(UnifiedMemoryStore(":memory:" if args.dry_run else args.db)) as store:
        if args.dry_run:
            with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                source.backup(store.db._conn)
        print(json.dumps({"dry_run": args.dry_run, **repair(store)}))


if __name__ == "__main__":
    main()
