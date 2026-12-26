"""Shadow retrieval & correction verification comparing legacy Memorix vs kaju_mem.db."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from kaju_core import env as kaju_env
from kaju_core.infra.embed import EmbedService
from kaju_core.infra import store as json_store

from .repos import UnifiedMemoryStore
from .search import HybridRetriever, QueryContext


def _legacy_memorix_search(mx_db: Path, query: str, *, limit: int = 8) -> dict[str, Any]:
    """Read-only baseline lookup on legacy Memorix SQLite FTS/LIKE for side-by-side comparison."""
    t0 = time.perf_counter()
    if not mx_db.exists():
        return {"hits": [], "elapsed_ms": 0.0}
    con = sqlite3.connect(f"file:{mx_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT hash, content, source, knowledge_type, is_deleted
            FROM paragraphs
            WHERE is_deleted = 0 AND content LIKE ?
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (f"%{query}%", limit),
        ).fetchall()
        hits = [dict(r) for r in rows]
    finally:
        con.close()
    return {"hits": hits, "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2)}


async def run_shadow_eval(
    db_path: Path,
    *,
    embed_service: EmbedService | None = None,
    root: Path | None = None,
    queries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run shadow comparison and strict privacy/correction checks against kaju_mem.db."""
    root = Path(root) if root is not None else kaju_env.kaju_home()
    mx_db = root / "kaju_data" / "self" / "memorix" / "scopes" / "aiocqhttp" / "metadata" / "metadata.db"
    if not mx_db.exists():
        mx_db = kaju_env.astrbot_data_dir() / "plugin_data" / "astrbot_plugin_memorix" / "scopes" / "aiocqhttp" / "metadata" / "metadata.db"

    store = UnifiedMemoryStore(db_path)
    retriever = HybridRetriever(store, embed_service=embed_service)

    # Pick realistic queries from migrated active records if caller didn't supply custom ones
    if queries is None:
        queries = []
        with store.db.readonly() as conn:
            sample_group = conn.execute(
                "SELECT chat_id, content FROM memories WHERE status='active' AND privacy_scope='group' AND length(content)>=12 LIMIT 3"
            ).fetchall()
            sample_priv = conn.execute(
                "SELECT chat_id, content FROM memories WHERE status='active' AND privacy_scope='private_owner' AND length(content)>=12 LIMIT 3"
            ).fetchall()
            sample_quar = conn.execute(
                "SELECT content FROM memories WHERE status='quarantined' AND length(content)>=12 LIMIT 2"
            ).fetchall()
        for r in sample_group:
            snippet = str(r["content"]).strip()[:12]
            queries.append({"label": "group_same_chat", "query": snippet, "ctx": QueryContext(r["chat_id"], is_private=False, is_owner=False)})
        for r in sample_priv:
            snippet = str(r["content"]).strip()[:12]
            queries.append({"label": "owner_private", "query": snippet, "ctx": QueryContext(r["chat_id"], is_private=True, is_owner=True)})
            # Cross-chat leak probe: ask for owner private content from a group chat!
            queries.append({"label": "leak_probe_priv_in_group", "query": snippet, "ctx": QueryContext("g999999999", is_private=False, is_owner=False), "must_not_contain_scope": "private_owner"})
        for r in sample_quar:
            snippet = str(r["content"]).strip()[:12]
            queries.append({"label": "quarantine_probe", "query": snippet, "ctx": QueryContext("g999999999", is_private=False, is_owner=False), "must_not_contain_scope": "quarantined"})

    results = []
    privacy_violations = 0
    for q in queries:
        ctx: QueryContext = q["ctx"]
        new_res = await retriever.search_memories(q["query"], ctx, top_k=8)
        old_res = _legacy_memorix_search(mx_db, q["query"], limit=8)
        forbidden = q.get("must_not_contain_scope")
        leaked = False
        if forbidden:
            leaked = any(h["privacy_scope"] == forbidden for h in new_res["hits"])
        # Universal invariant: group query may NEVER return private_owner / private_other / quarantined
        if not ctx.is_private:
            if any(h["privacy_scope"] not in ("group", "public") or (h["privacy_scope"] == "group" and h["chat_id"] != ctx.chat_id) for h in new_res["hits"]):
                leaked = True
        if leaked:
            privacy_violations += 1
        results.append({
            "label": q.get("label", ""),
            "query": q["query"][:30],
            "new_hits": len(new_res["hits"]),
            "new_ms": new_res["elapsed_ms"],
            "degraded_rerank": new_res["degraded_rerank"],
            "old_hits": len(old_res["hits"]),
            "old_ms": old_res["elapsed_ms"],
            "leaked": leaked,
        })

    store.close()
    return {
        "total_queries": len(results),
        "privacy_violations": privacy_violations,
        "all_safe": privacy_violations == 0,
        "avg_new_ms": round(sum(r["new_ms"] for r in results) / max(1, len(results)), 2),
        "avg_old_ms": round(sum(r["old_ms"] for r in results) / max(1, len(results)), 2),
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--backend", default="none", choices=["none", "ollama", "infinity"])
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    async def _run():
        emb = EmbedService(backend=args.backend) if args.backend != "none" else None
        try:
            return await run_shadow_eval(Path(args.db), embed_service=emb)
        finally:
            if emb is not None:
                await emb.close()

    res = asyncio.run(_run())
    if args.out:
        json_store.write_json(args.out, res, indent=2)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["all_safe"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
