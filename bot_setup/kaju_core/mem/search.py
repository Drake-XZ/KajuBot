"""Privacy-first hybrid retrieval (SQL WHERE scope filter -> exact float16 + FTS5 -> RRF -> rerank)."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from .repos import UnifiedMemoryStore
from .schema import tokenize_fts, unpack_f16

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

ACTIVE_RETRIEVAL_STATUSES = ("active", "faded")


@dataclass(frozen=True)
class QueryContext:
    """Strict access-control context evaluated in SQL BEFORE any scoring."""

    chat_id: str
    is_private: bool = False
    is_owner: bool = False
    include_groups_for_owner: bool = False
    allow_quarantined: bool = False

    def memory_scope_sql(self) -> tuple[str, list[Any]]:
        """Return (where_clause, params) enforcing hard privacy boundaries at SQL level."""
        clauses: list[str] = []
        params: list[Any] = []
        if not self.is_private:
            # Group chat: ONLY this exact group + public. NEVER private_owner, private_other, other groups, or quarantined.
            clauses.append("((privacy_scope = 'group' AND chat_id = ?) OR privacy_scope = 'public')")
            params.append(self.chat_id)
        elif self.is_owner:
            # Owner private chat: own private chat + public (+ group summaries when explicitly enabled).
            # NEVER private_other!
            if self.include_groups_for_owner:
                clauses.append(
                    "((privacy_scope = 'private_owner' AND chat_id = ?) OR privacy_scope IN ('group', 'public'))"
                )
            else:
                clauses.append("((privacy_scope = 'private_owner' AND chat_id = ?) OR privacy_scope = 'public')")
            params.append(self.chat_id)
            if self.allow_quarantined:
                clauses[-1] = f"({clauses[-1]} OR privacy_scope = 'quarantined')"
        else:
            # Non-owner private chat: ONLY this exact private_other chat + public. NEVER owner or group!
            clauses.append("((privacy_scope = 'private_other' AND chat_id = ?) OR privacy_scope = 'public')")
            params.append(self.chat_id)

        statuses = list(ACTIVE_RETRIEVAL_STATUSES)
        if self.allow_quarantined and self.is_owner:
            statuses.append("quarantined")
        placeholders = ",".join("?" for _ in statuses)
        clauses.append(f"status IN ({placeholders})")
        params.extend(statuses)
        return " AND ".join(clauses), params


def _fts_query(query: str, max_terms: int = 16) -> str:
    tokens = list(dict.fromkeys(tokenize_fts(query).split()))[:max_terms]
    if not tokens:
        return ""
    escaped = [f'"{t.replace(chr(34), "")}"' for t in tokens if t.replace('"', "").strip()]
    return " OR ".join(escaped)


def _cosine_batch(query_vec: list[float], rows: list[tuple[str, bytes, int]]) -> dict[str, float]:
    """Compute exact cosine similarity against float16 normalized vectors."""
    if not query_vec or not rows:
        return {}
    if np is not None:
        q = np.asarray(query_vec, dtype=np.float32)
        qn = float(np.linalg.norm(q))
        if qn <= 0 or not math.isfinite(qn):
            return {}
        q = q / qn
        qdim = int(q.shape[0])
        ids: list[str] = []
        mats = []
        for oid, blob, dim in rows:
            if dim == qdim and len(blob) >= dim * 2:
                ids.append(oid)
                mats.append(np.frombuffer(blob, dtype="<f2", count=dim).astype(np.float32))
        if not mats:
            return {}
        mat = np.vstack(mats)
        dots = mat @ q
        return {oid: float(score) for oid, score in zip(ids, dots)}
    qnorm = math.hypot(*query_vec)
    if qnorm <= 0:
        return {}
    q = [float(x) / qnorm for x in query_vec]
    out: dict[str, float] = {}
    for oid, blob, dim in rows:
        if dim != len(q):
            continue
        vec = unpack_f16(blob, dim)
        out[oid] = sum(a * b for a, b in zip(q, vec))
    return out


class HybridRetriever:
    """Privacy-first hybrid retrieval (SQL filter -> float16 cosine + FTS5 -> RRF -> rerank)."""

    def __init__(self, store: UnifiedMemoryStore, embed_service=None):
        self.store = store
        self.embed = embed_service

    async def search_memories(
        self,
        query: str,
        ctx: QueryContext,
        *,
        top_k: int = 8,
        recall_limit: int = 30,
        kinds: tuple[str, ...] | None = None,
        include_subjective: bool = True,
        query_vec: list[float] | None = None,
        use_rerank: bool = True,
        turn: Any = None,
    ) -> dict[str, Any]:
        """Search memories strictly within `ctx`. Zero hits return empty list (never fallback)."""
        t0 = time.perf_counter()
        where_sql, params = ctx.memory_scope_sql()
        if kinds:
            ph = ",".join("?" for _ in kinds)
            where_sql += f" AND kind IN ({ph})"
            params.extend(kinds)
        if not include_subjective:
            where_sql += " AND is_subjective = 0"

        with self.store.db.readonly() as conn:
            eligible_rows = conn.execute(
                f"""
                SELECT id, kind, content, summary, chat_id, owner_qq, privacy_scope,
                       is_subjective, importance, retention, uses, emotion, status,
                       event_ts, created_at
                FROM memories
                WHERE {where_sql}
                """,
                params,
            ).fetchall()

        if not eligible_rows:
            return {
                "hits": [],
                "degraded_rerank": False,
                "eligible_count": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        eligible = {str(r["id"]): dict(r) for r in eligible_rows}
        eligible_ids = list(eligible.keys())

        # 1. Lexical recall via FTS5 strictly intersected with SQL-filtered eligible_ids
        fts_ranks: dict[str, int] = {}
        fts_q = _fts_query(query)
        if fts_q:
            with self.store.db.readonly() as conn:
                try:
                    fts_rows = conn.execute(
                        """
                        SELECT owner_id, bm25(search_fts) AS rank_score
                        FROM search_fts
                        WHERE owner_type = 'memory' AND search_fts MATCH ?
                        ORDER BY rank_score ASC
                        LIMIT ?
                        """,
                        (fts_q, recall_limit * 4),
                    ).fetchall()
                except Exception:  # noqa: BLE001
                    fts_rows = []
            rank_i = 1
            for r in fts_rows:
                oid = str(r["owner_id"])
                if oid in eligible:
                    fts_ranks[oid] = rank_i
                    rank_i += 1
                    if rank_i > recall_limit:
                        break

        # 2. Vector recall strictly over eligible_ids
        vec_scores: dict[str, float] = {}
        vec_ranks: dict[str, int] = {}
        qvec = query_vec
        if qvec is None and self.embed is not None and query.strip():
            try:
                qvec = await self.embed.embed_turn(turn, query, normalize=True)
            except Exception:  # noqa: BLE001
                qvec = None
        if qvec:
            with self.store.db.readonly() as conn:
                vec_rows = []
                # Chunk SQL IN clause safely under SQLite variable limit
                for off in range(0, len(eligible_ids), 400):
                    chunk = eligible_ids[off : off + 400]
                    ph = ",".join("?" for _ in chunk)
                    vec_rows.extend(
                        conn.execute(
                            f"SELECT owner_id, vec, dim FROM vectors WHERE owner_type = 'memory' AND owner_id IN ({ph})",
                            chunk,
                        ).fetchall()
                    )
            vec_scores = _cosine_batch(qvec, [(str(r["owner_id"]), r["vec"], int(r["dim"])) for r in vec_rows])
            for rank_i, (oid, _sc) in enumerate(
                sorted(vec_scores.items(), key=lambda kv: (-kv[1], kv[0]))[:recall_limit], start=1
            ):
                vec_ranks[oid] = rank_i

        # 3. RRF Fusion + bounded importance/retention tie-breaker (zero hits if neither matched!)
        cand_ids = set(fts_ranks) | set(vec_ranks)
        if not cand_ids:
            return {
                "hits": [],
                "degraded_rerank": False,
                "eligible_count": len(eligible),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        rrf_scored: list[tuple[float, str]] = []
        for oid in cand_ids:
            row = eligible[oid]
            rrf = 0.0
            if oid in vec_ranks:
                rrf += 1.0 / (60.0 + vec_ranks[oid])
            if oid in fts_ranks:
                rrf += 1.0 / (60.0 + fts_ranks[oid])
            # Small bounded boost (<= 15% of top RRF) for importance & retention so relevance always leads
            boost = 0.0012 * min(3, int(row.get("importance", 1))) + 0.0008 * min(1.0, float(row.get("retention", 1.0)))
            rrf_scored.append((rrf + boost, oid))
        rrf_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        top_cands = rrf_scored[:recall_limit]

        # 4. Local cross-encoder rerank via infinity-emb (bge-reranker-v2-m3), graceful degradation on error
        degraded = False
        final_pairs: list[tuple[str, float, float | None]] = []
        if use_rerank and self.embed is not None and len(top_cands) > 1:
            docs = [eligible[oid]["content"] for _, oid in top_cands]
            ranking = await self.embed.rerank(query, docs, top_n=min(top_k, len(docs)))
            degraded = bool(getattr(ranking, "degraded", False))
            if not degraded and ranking:
                for idx, rscore in ranking:
                    rrf_val, oid = top_cands[idx]
                    final_pairs.append((oid, rrf_val, float(rscore)))
            else:
                final_pairs = [(oid, rrf_val, None) for rrf_val, oid in top_cands[:top_k]]
        else:
            final_pairs = [(oid, rrf_val, None) for rrf_val, oid in top_cands[:top_k]]

        hits = []
        for oid, rrf_val, rscore in final_pairs:
            item = dict(eligible[oid])
            item["is_subjective"] = bool(item.get("is_subjective"))
            item["rrf_score"] = round(rrf_val, 6)
            item["vec_score"] = round(vec_scores[oid], 4) if oid in vec_scores else None
            item["fts_rank"] = fts_ranks.get(oid)
            item["rerank_score"] = round(rscore, 4) if rscore is not None else None
            hits.append(item)

        return {
            "hits": hits,
            "degraded_rerank": degraded,
            "eligible_count": len(eligible),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    async def search_knowledge(
        self,
        query: str,
        ctx: QueryContext,
        *,
        top_k: int = 6,
        query_vec: list[float] | None = None,
        turn: Any = None,
    ) -> list[dict]:
        """Search knowledge cards obeying privacy scope intersection."""
        if not ctx.is_private:
            scope_sql = "privacy_scope IN ('public', 'group')"
        elif ctx.is_owner:
            scope_sql = "privacy_scope IN ('public', 'group', 'private_owner')"
        else:
            scope_sql = "privacy_scope IN ('public', 'private_other')"

        with self.store.db.readonly() as conn:
            rows = conn.execute(
                f"SELECT * FROM knowledge_cards WHERE status = 'active' AND {scope_sql}"
            ).fetchall()
        if not rows:
            return []
        eligible = {str(r["id"]): self.store.knowledge._card_row(r) for r in rows}
        # Extra chat_id guard for non-public cards
        if not ctx.is_private or not ctx.is_owner:
            filtered = {}
            for cid, card in eligible.items():
                if card["privacy_scope"] == "public":
                    filtered[cid] = card
                elif ctx.chat_id in card["source_chats"]:
                    filtered[cid] = card
            eligible = filtered
        if not eligible:
            return []

        fts_ranks: dict[str, int] = {}
        fts_q = _fts_query(query)
        if fts_q:
            with self.store.db.readonly() as conn:
                try:
                    fts_rows = conn.execute(
                        "SELECT owner_id, bm25(search_fts) AS r FROM search_fts WHERE owner_type = 'knowledge' AND search_fts MATCH ? ORDER BY r ASC LIMIT 60",
                        (fts_q,),
                    ).fetchall()
                except Exception:  # noqa: BLE001
                    fts_rows = []
            idx = 1
            for r in fts_rows:
                oid = str(r["owner_id"])
                if oid in eligible:
                    fts_ranks[oid] = idx
                    idx += 1

        vec_scores: dict[str, float] = {}
        vec_ranks: dict[str, int] = {}
        qvec = query_vec
        if qvec is None and self.embed is not None and query.strip():
            try:
                qvec = await self.embed.embed_turn(turn, query, normalize=True)
            except Exception:  # noqa: BLE001
                qvec = None
        if qvec:
            ids = list(eligible.keys())
            with self.store.db.readonly() as conn:
                vrows = []
                for off in range(0, len(ids), 400):
                    chunk = ids[off : off + 400]
                    ph = ",".join("?" for _ in chunk)
                    vrows.extend(
                        conn.execute(
                            f"SELECT owner_id, vec, dim FROM vectors WHERE owner_type = 'knowledge' AND owner_id IN ({ph})",
                            chunk,
                        ).fetchall()
                    )
            vec_scores = _cosine_batch(qvec, [(str(r["owner_id"]), r["vec"], int(r["dim"])) for r in vrows])
            for rk, (oid, sc) in enumerate(sorted(vec_scores.items(), key=lambda kv: (-kv[1], kv[0]))[:30], start=1):
                if sc >= 0.35:
                    vec_ranks[oid] = rk

        cands = set(fts_ranks) | set(vec_ranks)
        scored = []
        now = time.time()
        for oid in cands:
            card = eligible[oid]
            rrf = (1.0 / (60.0 + vec_ranks[oid]) if oid in vec_ranks else 0.0) + (
                1.0 / (60.0 + fts_ranks[oid]) if oid in fts_ranks else 0.0
            )
            ret = self.store.knowledge.retention_of(card, now)
            scored.append((rrf + 0.001 * ret, oid))
        scored.sort(key=lambda p: (-p[0], p[1]))
        out = []
        for sc, oid in scored[:top_k]:
            item = dict(eligible[oid])
            item["score"] = round(sc, 6)
            item["vec_score"] = round(vec_scores[oid], 4) if oid in vec_scores else None
            out.append(item)
        return out


async def index_missing_vectors(
    store: UnifiedMemoryStore,
    embed_service,
    *,
    owner_types: tuple[str, ...] = ("memory", "knowledge", "self_fact"),
    batch_size: int = 16,
) -> dict[str, int]:
    """Batch-embed active items missing or stale in `vectors` table."""
    from .schema import text_sha1

    model_name = getattr(embed_service, "model", "BAAI/bge-m3")
    counts: dict[str, int] = {}
    for otype in owner_types:
        if otype == "memory":
            sql = "SELECT id, content, summary FROM memories WHERE status IN ('active', 'faded')"
            rows = [(str(r["id"]), f"{r['summary']}\n{r['content']}".strip() if r["summary"] else str(r["content"]))
                    for r in store.db._conn.execute(sql).fetchall()]
        elif otype == "knowledge":
            sql = "SELECT id, name, aliases_json, what, facts_json FROM knowledge_cards WHERE status = 'active'"
            rows = [(str(r["id"]), f"{r['name']} {r['what']} {r['facts_json']}"[:800])
                    for r in store.db._conn.execute(sql).fetchall()]
        elif otype == "self_fact":
            sql = "SELECT id, fact FROM self_facts WHERE status = 'active'"
            rows = [(str(r["id"]), str(r["fact"])) for r in store.db._conn.execute(sql).fetchall()]
        elif otype == "relation":
            sql = "SELECT id, subject, predicate, object FROM relations WHERE status = 'active'"
            rows = [(str(r["id"]), f"{r['subject']} {r['predicate']} {r['object']}")
                    for r in store.db._conn.execute(sql).fetchall()]
        else:
            continue

        with store.db.readonly() as conn:
            existing = {
                str(r["owner_id"]): (str(r["model"]), str(r["text_hash"]))
                for r in conn.execute("SELECT owner_id, model, text_hash FROM vectors WHERE owner_type = ?", (otype,))
            }
        todo = [(oid, txt) for oid, txt in rows if txt.strip() and existing.get(oid) != (model_name, text_sha1(txt))]
        done = 0
        for off in range(0, len(todo), batch_size):
            batch = todo[off : off + batch_size]
            vecs = await embed_service.embed_many([t for _, t in batch], timeout=30.0)
            for (oid, txt), vec in zip(batch, vecs):
                store.index.upsert_vector(otype, oid, vec, model=model_name, text=txt)
                done += 1
        counts[otype] = done
    return counts
