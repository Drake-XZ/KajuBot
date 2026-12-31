"""Privacy-first hybrid retrieval (SQL WHERE scope filter -> exact float16 + FTS5 -> RRF -> rerank)."""

from __future__ import annotations

import heapq
import json
import math
import time
from dataclasses import dataclass
from typing import Any

from ..infra.keys import normalize_key, normalize_platform as normalize_platform, qualified_chat
from . import facts
from .repos import UnifiedMemoryStore
from .schema import tokenize_fts, unpack_f16

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

ACTIVE_RETRIEVAL_STATUSES = ("active", "faded")


def _display_name(speaker: str | None) -> str | None:
    return speaker and "".join(c for c in speaker if c.isprintable() and c not in "<>[]")[:40]


@dataclass(frozen=True)
class QueryContext:
    """Strict access-control context evaluated in SQL BEFORE any scoring."""

    chat_id: str
    is_private: bool = False
    is_owner: bool = False
    include_groups_for_owner: bool = False
    allow_quarantined: bool = False
    platform: str = "qq"

    @property
    def scope(self) -> str:
        if not self.is_private:
            return "group"
        return "private_owner" if self.is_owner else "private_other"

    def memory_scope_sql(self, as_of: float | None = None) -> tuple[str, list[Any]]:
        """Return (where_clause, params) enforcing hard privacy boundaries at SQL level."""
        visible = ["(privacy_scope = ? AND chat_id = ?)", "privacy_scope = 'public'"]
        params: list[Any] = [self.platform, self.scope, self.chat_id]
        statuses = list(ACTIVE_RETRIEVAL_STATUSES)
        if self.is_private and self.is_owner:
            if self.include_groups_for_owner:
                visible.append("privacy_scope = 'group'")
            if self.allow_quarantined:
                visible.append("privacy_scope = 'quarantined'")
                statuses.append("quarantined")
        clauses = ["platform = ?", "(" + " OR ".join(visible) + ")",
                   "NOT EXISTS (SELECT 1 FROM tombstones t WHERE t.target_type='memory' AND t.target_id=memories.id)"]
        placeholders = ",".join("?" for _ in statuses)
        valid = f"(status IN ({placeholders}) AND superseded_by='')"
        params.extend(statuses)
        if as_of is not None:
            # Only confirmed state transitions have a validity interval. Mistakes never return.
            valid = f"""({valid} OR (status='superseded' AND superseded_by<>'' AND kind='person_fact'
                        AND json_extract(meta_json, '$.valid_until') > ?))"""
            params.append(as_of)
            valid += " AND event_ts <= ?"
            params.append(as_of)
        clauses.extend([valid, """CASE WHEN json_valid(meta_json) THEN
                        COALESCE(json_extract(meta_json,'$.expires_at'), 1e30)>?
                        AND NOT COALESCE(json_extract(meta_json,'$.retired'),0) ELSE 0 END"""])
        params.append(time.time() if as_of is None else as_of)
        return " AND ".join(clauses), params


def _fts_query(query: str, max_terms: int = 16) -> str:
    tokens = list(dict.fromkeys(t for t in tokenize_fts(query).split() if len(t) > 1))[:max_terms]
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
        blobs = []
        for oid, blob, dim in rows:
            if dim == qdim and len(blob) >= dim * 2:
                ids.append(oid)
                blobs.append(blob[:dim * 2])
        if not blobs:
            return {}
        mat = np.frombuffer(b"".join(blobs), dtype="<f2").reshape(len(ids), qdim).astype(np.float32)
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


def _vector_scores(query_vec, cursor) -> dict[str, float]:
    """Bound the number of float16 blobs and decoded float32 vectors resident at once."""
    scores = {}
    while rows := cursor.fetchmany(400):
        scores.update(_cosine_batch(query_vec, [(r["owner_id"], r["vec"], r["dim"]) for r in rows]))
    return scores


class HybridRetriever:
    """Privacy-first hybrid retrieval (SQL filter -> float16 cosine + FTS5 -> RRF -> rerank)."""

    def __init__(self, store: UnifiedMemoryStore, embed_service=None):
        self.store = store
        self.embed = embed_service

    def previous_topic(self, ctx: QueryContext, sender: str, before: float, raw_id: int = 0, *,
                       followup: bool = False) -> str:
        """Only the immediately preceding exchange, never another speaker's thread."""
        with self.store.db.readonly() as conn:
            rows = conn.execute(
                """SELECT role, sender_id, content FROM raw_messages
                   WHERE platform=? AND chat_id=? AND scope=? AND ts BETWEEN ? AND ?
                   AND id<>? ORDER BY ts DESC, id DESC LIMIT 2""",
                (ctx.platform, ctx.chat_id, ctx.scope, before - 480, before, raw_id),
            ).fetchall()
        if (len(rows) != 2 or rows[0]["role"] != "assistant"
                or rows[1]["role"] != "user" or not sender or rows[1]["sender_id"] != sender):
            return ""
        from ..memory.review import content_words

        last = rows[1]["content"][:160]
        field, subject, topic = facts.question_topic(last)
        if field:
            return subject[-24:] + topic
        terms = content_words(last)
        common = terms & content_words(rows[0]["content"][:200])
        # 短句没被助手复述时，只有纯追问可以接回同一人的原句。
        fallback = last if followup and 4 <= len(last) <= 40 and terms and not last.startswith("/") else ""
        return max((w for w in common if len(w) >= 3), key=lambda w: (len(w), w), default=fallback)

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
        as_of: float | None = None,
    ) -> dict[str, Any]:
        """Search memories strictly within `ctx`. Zero hits return empty list (never fallback)."""
        t0 = time.perf_counter()
        now = time.time()
        if as_of is None:
            as_of = facts.query_time(query, now)
        where_sql, params = ctx.memory_scope_sql(as_of)
        field, subject, _ = facts.question_topic(query)
        sender = str(turn.get_sender_id()) if hasattr(turn, "get_sender_id") else ""
        if kinds:
            ph = ",".join("?" for _ in kinds)
            where_sql += f" AND kind IN ({ph})"
            params.extend(kinds)
        if not include_subjective:
            where_sql += " AND is_subjective = 0"

        # Resolve the privacy boundary and attribution before ranking. Only a field
        # question needs all person facts. Load full text and metadata for contenders below.
        eligible = {}
        attributes = {}
        with self.store.db.readonly() as conn:
            rows = conn.execute(
                f"""
                SELECT id, kind, owner_qq, status,
                       CASE WHEN owner_qq <> '' AND json_valid(evidence_json)
                            AND json_extract(evidence_json, '$[0].sender_id') = owner_qq
                            THEN json_extract(evidence_json, '$[0].sender_name') END AS speaker,
                       CASE WHEN kind='person_fact' THEN source_ref END AS origin,
                       CASE WHEN kind='person_fact' AND (? OR status='superseded') THEN content END AS claim
                FROM memories
                WHERE {where_sql}
                """,
                (bool(field), *params),
            )
            for row in rows:
                speaker = row["speaker"]
                if not speaker and (row["origin"] or "").startswith("batch_extract:"):
                    continue
                attr = facts.attribute(row["claim"], speaker or "")[0] if row["claim"] is not None else None
                if row["status"] == "superseded" and attr != field:
                    continue
                eligible[row["id"]] = speaker
                if field:
                    attributes[row["id"]] = (attr, row["owner_qq"], row["kind"])

        direct = set()
        if field:
            named = {attributes[oid][1] for oid, raw in eligible.items()
                     if (name := _display_name(raw)) and subject.endswith(name)}
            if not named and sender and subject.endswith("我"):
                named = {sender}
            private_self = ctx.is_private and (not subject or subject.endswith("我")) and not sender
            direct = {oid for oid, (attr, owner, _) in attributes.items() if attr == field and _display_name(eligible[oid])
                      and (private_self or (len(named) == 1 and owner in named))}
            if direct:
                eligible = {oid: eligible[oid] for oid in direct}
            elif named:
                eligible = {oid: eligible[oid] for oid, (_, owner, kind) in attributes.items()
                            if len(named) == 1 and kind == "keepsake" and owner in named}
            elif subject:
                eligible = {oid: name for oid, name in eligible.items() if attributes[oid][0] != field}

        if not eligible:
            return {
                "hits": [],
                "degraded_rerank": False,
                "eligible_count": 0,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        eligible_ids = json.dumps(list(eligible))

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
                          AND owner_id IN (SELECT value FROM json_each(?))
                        ORDER BY rank_score ASC
                        LIMIT ?
                        """,
                        (fts_q, eligible_ids, recall_limit),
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
                vec_scores = _vector_scores(qvec, conn.execute(
                    """SELECT owner_id, vec, dim FROM vectors WHERE owner_type='memory'
                       AND owner_id IN (SELECT value FROM json_each(?))""", (eligible_ids,)
                ))
            for rank_i, (oid, _sc) in enumerate(
                heapq.nsmallest(recall_limit, vec_scores.items(), key=lambda kv: (-kv[1], kv[0])), start=1
            ):
                vec_ranks[oid] = rank_i

        # The speaker's name isn't necessarily present in the indexed claim.
        folded = query.casefold()
        for oid, raw in eligible.items():
            name = _display_name(raw)
            if oid in direct or (name and len(name) >= 2 and name.casefold() in folded):
                fts_ranks.setdefault(oid, 1)

        # 3. RRF Fusion + bounded importance/retention tie-breaker (zero hits if neither matched!)
        cand_ids = set(fts_ranks) | set(vec_ranks)
        if not cand_ids:
            return {
                "hits": [],
                "degraded_rerank": False,
                "eligible_count": len(eligible),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
            }

        candidates = {}
        with self.store.db.readonly() as conn:
            rows = conn.execute(
                f"""SELECT id, kind, content, summary, chat_id, owner_qq, privacy_scope,
                           source_ref, is_subjective, importance, retention, uses, last_used, emotion, status,
                           json_extract(meta_json,'$.last_seen') AS last_seen,
                           json_extract(meta_json,'$.kind') AS duration, event_ts, created_at
                    FROM memories WHERE id IN (SELECT value FROM json_each(?)) AND {where_sql}""",
                (json.dumps(list(cand_ids)), *params),
            )
            for r in rows:
                item = dict(r)
                raw = eligible[r["id"]]
                speaker = item["speaker"] = _display_name(raw)
                if item["kind"] == "person_fact":
                    item["field"] = attributes[r["id"]][0] if field else facts.attribute(item["content"], raw or "")[0]
                if speaker and not item["content"].startswith(speaker):
                    item["content"] = f"{speaker}：{item['content']}"
                candidates[r["id"]] = item

        rrf_scored: list[tuple[float, str]] = []
        for oid, row in candidates.items():
            rrf = 0.0
            if oid in vec_ranks:
                rrf += 1.0 / (60.0 + vec_ranks[oid])
            if oid in fts_ranks:
                rrf += 1.0 / (60.0 + fts_ranks[oid])
            row["retention"] = facts.strength(row, now if as_of is None else as_of)
            prior = 0.06 * min(3, max(0, row["importance"])) / 3 + 0.09 * row["retention"]
            row["prior"] = prior
            rrf_scored.append((rrf * (1 + prior), oid))
        rrf_scored.sort(key=lambda pair: (-pair[0], pair[1]))
        top_cands = rrf_scored[:recall_limit]

        # 4. Local cross-encoder rerank via infinity-emb (bge-reranker-v2-m3), graceful degradation on error
        degraded = False
        reranked = {}
        if use_rerank and self.embed is not None and len(top_cands) > 1:
            docs = [candidates[oid]["content"] for _, oid in top_cands]
            try:
                ranking = await self.embed.rerank(query, docs, top_n=len(docs))
                degraded = bool(getattr(ranking, "degraded", False))
                if not degraded:
                    reranked = dict(ranking)
            except Exception:  # Provider errors must not discard scoped lexical or cosine matches.
                degraded = True

        ranked = []
        key = normalize_key(query)
        for i, (rrf_val, oid) in enumerate(top_cands):
            rscore = reranked.get(i)
            item = candidates[oid]
            body = normalize_key(item["content"])
            exact = len(key) >= 2 and key in body
            if rscore is not None:
                relevant = rscore >= 0.20
            else:
                relevant = vec_scores.get(oid, 0) >= 0.55 or (oid in fts_ranks and oid not in vec_scores)
            if not (exact or relevant or oid in direct):
                continue
            semantic = rscore if rscore is not None else vec_scores.get(oid, 0.0)
            item["score"] = 0.72 * semantic + 0.08 * min(rrf_val * 30, 1) + item.pop("prior") + 0.05 * exact
            item["is_subjective"] = bool(item.get("is_subjective"))
            item["rrf_score"] = round(rrf_val, 6)
            item["vec_score"] = round(vec_scores[oid], 4) if oid in vec_scores else None
            item["fts_rank"] = fts_ranks.get(oid)
            item["rerank_score"] = round(rscore, 4) if rscore is not None else None
            ranked.append((item, body))

        # A concurrent correction can land while the local model is scoring.
        valid = self._verified(ranked, where_sql, params)
        ranked.sort(key=lambda pair: (pair[0]["score"], pair[0]["event_ts"]), reverse=True)
        hits = []
        seen = set()
        for item, body in ranked:
            identity = (item["owner_qq"], body)
            if item["id"] in valid and identity not in seen and len(hits) < top_k:
                seen.add(identity)
                hits.append(item)

        return {
            "hits": hits,
            "degraded_rerank": degraded,
            "eligible_count": len(eligible),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    def _verified(self, ranked, where_sql, params) -> set[str]:
        """Recheck current visibility and verify the actual speakers for backed claims."""
        if not ranked:
            return set()
        ids = json.dumps([item["id"] for item, _ in ranked])
        with self.store.db.readonly() as conn:
            rows = conn.execute(f"""
                SELECT id FROM memories WHERE id IN (SELECT value FROM json_each(?)) AND {where_sql}
                AND NOT (kind IN ('person_fact','keepsake') AND json_type(evidence_json,'$[0].sender_id') IS NOT NULL
                  AND (owner_qq<>json_extract(evidence_json,'$[0].sender_id')
                   OR COALESCE(json_array_length(evidence_json,'$[0].msg_ids'),0)=0
                   OR NOT EXISTS (SELECT 1 FROM raw_messages AS speaker
                        WHERE speaker.id=json_extract(evidence_json,'$[0].msg_ids[#-1]')
                          AND speaker.sender_name=json_extract(evidence_json,'$[0].sender_name'))
                   OR EXISTS (SELECT 1 FROM json_each(evidence_json,'$[0].msg_ids') AS ref
                       LEFT JOIN raw_messages AS r ON r.id=ref.value AND r.platform=memories.platform
                         AND r.scope=memories.privacy_scope AND r.chat_id=memories.chat_id
                         AND r.role='user' AND r.sender_id=memories.owner_qq
                       WHERE r.id IS NULL)))
                """, (ids, *params))
            return {row[0] for row in rows}

    async def search_knowledge(
        self,
        query: str,
        ctx: QueryContext,
        *,
        top_k: int = 6,
        query_vec: list[float] | None = None,
        turn: Any = None,
        docs_text: str = "",
        partial: bool = False,
        local_ids: tuple[str, ...] = (),
        blocked_ids: set[str] | None = None,
    ) -> list[dict]:
        """Source chats are platform-qualified. Mixed legacy cards cannot be split safely."""
        from ..learn.cards import mentioned

        chat = qualified_chat(ctx.platform, ctx.chat_id)
        scope_sql = """
            status = 'active' AND merged_into = '' AND CASE WHEN json_valid(source_chats_json)
            THEN json_type(source_chats_json) = 'array' AND (
                (privacy_scope = 'public' AND json_array_length(source_chats_json) = 0)
                OR (privacy_scope IN ('public', ?) AND json_array_length(source_chats_json) = 1
                    AND json_extract(source_chats_json, '$[0]') = ?)
            ) ELSE 0 END
        """
        params = (ctx.scope, chat)
        with self.store.db.readonly() as conn:
            if blocked_ids is not None:
                # A stale book.json copy may not override a deletion or a stricter database scope.
                blocked_ids.update(r[0] for r in conn.execute(
                    f"SELECT id FROM knowledge_cards WHERE NOT COALESCE(({scope_sql}), 0)", params
                ))
            if local_ids:
                scope_sql += " AND id NOT IN (SELECT value FROM json_each(?))"
                params += (json.dumps(local_ids),)
            rows = conn.execute(
                f"SELECT * FROM knowledge_cards WHERE {scope_sql} ORDER BY created_at DESC", params
            ).fetchall()
        if not query.strip() and not docs_text:
            return [self.store.knowledge._card_row(r) for r in rows[:top_k]]
        eligible = {str(r["id"]): self.store.knowledge._card_row(r) for r in rows}
        if not eligible:
            return []

        exact = {cid for cid, card in eligible.items() if mentioned(card, query, partial=partial)
                 or (docs_text and mentioned(card, docs_text))}
        fts_ranks: dict[str, int] = {}
        fts_q = _fts_query(query)
        if fts_q:
            with self.store.db.readonly() as conn:
                try:
                    fts_rows = conn.execute(
                        f"""SELECT owner_id, bm25(search_fts) AS r FROM search_fts
                            WHERE owner_type = 'knowledge' AND search_fts MATCH ?
                            AND owner_id IN (SELECT id FROM knowledge_cards WHERE {scope_sql})
                            ORDER BY r ASC LIMIT 60""",
                        (fts_q, *params),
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
            with self.store.db.readonly() as conn:
                vec_scores = _vector_scores(qvec, conn.execute(
                    f"""SELECT owner_id, vec, dim FROM vectors WHERE owner_type = 'knowledge'
                        AND owner_id IN (SELECT id FROM knowledge_cards WHERE {scope_sql})
                        AND owner_id IN (SELECT value FROM json_each(?))""", (*params, json.dumps(list(eligible)))
                ))
            for rk, (oid, sc) in enumerate(heapq.nsmallest(30, vec_scores.items(), key=lambda kv: (-kv[1], kv[0])), start=1):
                if sc >= 0.35:
                    vec_ranks[oid] = rk

        cands = exact | set(fts_ranks) | set(vec_ranks)
        scored = []
        now = time.time()
        for oid in cands:
            card = eligible[oid]
            rrf = (1.0 / (60.0 + vec_ranks[oid]) if oid in vec_ranks else 0.0) + (
                1.0 / (60.0 + fts_ranks[oid]) if oid in fts_ranks else 0.0
            )
            ret = self.store.knowledge.retention_of(card, now)
            scored.append((int(oid in exact) + rrf + 0.001 * ret, oid))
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
