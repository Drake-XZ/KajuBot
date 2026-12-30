"""P2 unified kaju_mem.db test suite (all 6 hard invariants, retrieval, batch extractor, migration)."""

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

HERE = Path(__file__).resolve().parent
SETUP = HERE.parent
if str(SETUP) not in sys.path:
    sys.path.insert(0, str(SETUP))

from kaju_core.infra.embed import Ranking  # noqa: E402
from kaju_core.mem import UnifiedMemoryStore, pack_f16, search, unpack_f16  # noqa: E402
from kaju_core.mem.extractor import BatchExtractor  # noqa: E402
from kaju_core.mem.knowledge_ops import attribute_knowledge_usage, format_merge_queue, run_merge_pass  # noqa: E402
from kaju_core.mem.migrate import migrate_all  # noqa: E402
from kaju_core.mem.repos import intersect_scopes  # noqa: E402
from kaju_core.mem.search import HybridRetriever, QueryContext, index_missing_vectors  # noqa: E402
from kaju_core.mem.shadow import run_shadow_eval  # noqa: E402


class _FakeEmbed:
    model = "BAAI/bge-m3"

    def __init__(self, *, rerank_fail=False):
        self.rerank_fail = rerank_fail
        self.rerank_calls = 0

    @staticmethod
    def _vec(text: str) -> list[float]:
        # Deterministic 4-dim semantic toy vector
        return [
            1.0 if ("蓝鲸" in text or "海洋" in text) else 0.05,
            1.0 if ("秘密" in text or "密码" in text) else 0.05,
            1.0 if ("饼干" in text or "甜点" in text) else 0.05,
            1.0 if ("陈千语" in text or "终末地" in text) else 0.05,
        ]

    async def embed_turn(self, turn, text, **kw):
        return self._vec(text)

    async def embed_many(self, texts, **kw):
        return [self._vec(t) for t in texts]

    async def rerank(self, query, documents, top_n=8, **kw):
        self.rerank_calls += 1
        if self.rerank_fail:
            r = Ranking((i, 0.0) for i in range(min(top_n, len(documents))))
            r.degraded = True
            return r
        scored = []
        for i, doc in enumerate(documents):
            score = 0.99 if query[:2] in doc else 0.1
            scored.append((i, score))
        scored.sort(key=lambda p: (-p[1], p[0]))
        return Ranking(scored[:top_n])


class TestP2UnifiedMemory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.store = UnifiedMemoryStore(self.tmp / "kaju_mem.db")
        self.addCleanup(self.store.close)

    def test_wal_and_f16_pack_unpack(self):
        self.assertTrue(self.store.db.quick_check())
        with self.store.db.readonly() as conn:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")
        blob, dim = pack_f16([3.0, 4.0, 0.0, 0.0])
        self.assertEqual(dim, 4)
        self.assertEqual(len(blob), 8)
        vec = unpack_f16(blob, dim)
        self.assertAlmostEqual(float(vec[0]), 0.6, places=2)
        self.assertAlmostEqual(float(vec[1]), 0.8, places=2)

    async def test_invariant1_and_3_privacy_first_zero_fallback(self):
        # Owner private secret, other private secret, group A, group B, quarantined (chat="")
        self.store.memories.upsert(
            mem_id="m_priv_owner", kind="summary", content="兄长大人私聊秘密：蓝鲸计划密码是9527",
            chat_id="p111", privacy_scope="private_owner", importance=3,
        )
        self.store.memories.upsert(
            mem_id="m_priv_other", kind="summary", content="路人甲私聊秘密：蓝鲸计划",
            chat_id="p222", privacy_scope="private_other", importance=2,
        )
        self.store.memories.upsert(
            mem_id="m_group_a", kind="summary", content="A群聊到蓝鲸很可爱",
            chat_id="g100", privacy_scope="group", importance=1,
        )
        self.store.memories.upsert(
            mem_id="m_group_b", kind="summary", content="B群聊到蓝鲸迁移",
            chat_id="g200", privacy_scope="group", importance=1,
        )
        self.store.memories.upsert(
            mem_id="m_quar", kind="summary", content="来源不明的蓝鲸旧段落",
            chat_id="", privacy_scope="group", importance=1,  # empty chat_id auto-quarantines!
        )
        self.assertEqual(self.store.memories.get("m_quar")["status"], "quarantined")
        self.assertEqual(self.store.memories.get("m_quar")["privacy_scope"], "quarantined")

        embed = _FakeEmbed()
        await index_missing_vectors(self.store, embed, owner_types=("memory",))
        ret = HybridRetriever(self.store, embed_service=embed)

        # Group g100 sees ONLY g100 (NEVER private_owner, private_other, g200, or quarantined)
        res_ga = await ret.search_memories("蓝鲸秘密", QueryContext("g100", is_private=False, is_owner=False))
        self.assertEqual([h["id"] for h in res_ga["hits"]], ["m_group_a"])

        # Empty group g999 gets ZERO hits — NEVER falls back to other chats!
        res_empty = await ret.search_memories("蓝鲸秘密", QueryContext("g999", is_private=False, is_owner=False))
        self.assertEqual(res_empty["hits"], [])
        self.assertEqual(res_empty["eligible_count"], 0)

        # Non-owner private p222 sees ONLY p222 (NEVER owner private or groups)
        res_p2 = await ret.search_memories("蓝鲸", QueryContext("p222", is_private=True, is_owner=False))
        self.assertEqual([h["id"] for h in res_p2["hits"]], ["m_priv_other"])

        # Owner private p111 NEVER sees other user's private_other (p222) or quarantined
        res_own = await ret.search_memories(
            "蓝鲸", QueryContext("p111", is_private=True, is_owner=True, include_groups_for_owner=True)
        )
        ids = {h["id"] for h in res_own["hits"]}
        self.assertIn("m_priv_owner", ids)
        self.assertNotIn("m_priv_other", ids)
        self.assertNotIn("m_quar", ids)

        # Scope intersection: narrowest privacy wins
        self.assertEqual(intersect_scopes(["public", "group", "private_owner"]), "private_owner")
        self.assertEqual(intersect_scopes(["private_owner", "private_other"]), "quarantined")

    def test_invariant2_subjective_inner_voice_isolation(self):
        mid = self.store.memories.upsert(
            mem_id="inner_1", kind="inner_voice", content="【佳树心里】今天我觉得大家有点冷淡。",
            chat_id="g100", privacy_scope="group",
        )
        rec = self.store.memories.get(mid)
        self.assertTrue(rec["is_subjective"])
        with self.assertRaises(ValueError):
            self.store.memories.promote_to_person_fact(mid, "大家很冷淡")
        with self.assertRaises(ValueError):
            self.store.memories.upsert(
                kind="person_fact", content="【佳树心里】不能写成客观事实",
                chat_id="g100", privacy_scope="group",
            )

    async def test_invariant4_correction_chain_forget_and_tombstone_replay(self):
        self.store.memories.upsert(
            mem_id="m_old", kind="summary", content="甲选了蓝鲸",
            chat_id="g100", privacy_scope="group",
        )
        self.store.memories.upsert_relation(
            rel_id="r_old", memory_id="m_old", subject="甲", predicate="选了", obj="蓝鲸",
            chat_id="g100", privacy_scope="group",
        )
        self.store.index.upsert_profile("user_a", "group:g100", "甲喜欢蓝鲸", ["m_old"])

        # Supersede requires evidence
        with self.assertRaises(ValueError):
            self.store.memories.supersede("m_old", "乙选了蓝鲸", reason="fix", evidence_text="")

        new_id = self.store.memories.supersede(
            "m_old", "乙选了蓝鲸", reason="说话人纠错", evidence_text="乙：我选蓝鲸", evidence_msg_id="51"
        )
        self.assertEqual(self.store.memories.get("m_old")["status"], "superseded")
        self.assertEqual(self.store.memories.get("m_old")["superseded_by"], new_id)
        self.assertEqual(self.store.memories.get(new_id)["status"], "active")

        ret = HybridRetriever(self.store)
        res = await ret.search_memories("蓝鲸", QueryContext("g100", is_private=False))
        self.assertEqual([h["id"] for h in res["hits"]], [new_id])

        # Soft-forget lowers retention and hides from retrieval without tombstoning
        self.assertTrue(self.store.memories.forget(new_id, reason="old"))
        self.assertEqual(self.store.memories.get(new_id)["status"], "forgotten")
        res2 = await ret.search_memories("蓝鲸", QueryContext("g100", is_private=False))
        self.assertEqual(res2["hits"], [])

        # Hard-delete writes tombstone & propagates to relations + person_profiles
        del_info = self.store.memories.hard_delete("memory", "m_old", reason="user_request")
        self.assertIn("relation:r_old", del_info["propagated"])
        self.assertIn("profile:user_a:group:g100", del_info["propagated"])
        self.assertIsNone(self.store.index.get_profile("user_a", "group:g100"))

        # Simulate backup restore re-inserting m_old -> tombstone blocks resurrection!
        self.store.memories.upsert(
            mem_id="m_old", kind="summary", content="复活尝试",
            chat_id="g100", privacy_scope="group", status="active",
        )
        self.assertEqual(self.store.memories.get("m_old")["status"], "deleted")
        self.assertGreaterEqual(self.store.memories.replay_tombstones(), 1)

    async def test_invariant5_single_pass_batch_extractor(self):
        self.store.raw.append(
            source_key="raw:1", chat_id="p111", scope="private_owner",
            sender_id="111", sender_name="兄长大人", content="以后周末记得提醒我交电费，终末地里的陈千语很可爱", ts=1000.0
        )
        self.store.raw.append(
            source_key="raw:2", chat_id="p111", scope="private_owner",
            sender_id="self", sender_name="佳树", content="好的兄长大人，佳树记下了", ts=1005.0
        )
        fake_resp = json.dumps({
            "summary": "兄长大人嘱咐周末提醒交电费，并提到终末地的陈千语",
            "importance": 2,
            "emotion": "开心",
            "emotion_strength": 0.6,
            "keepsakes": [{"who": "111", "name": "兄长大人", "memory": "周末提醒交电费", "quote": "周末记得提醒我交电费"}],
            "open_loops": [{"who": "111", "name": "兄长大人", "what": "周末交电费", "due_date": "2026-12-28"}],
            "person_facts": [{"who": "111", "fact": "兄长大人关注终末地角色陈千语"}],
            "knowledge_items": [{"name": "陈千语", "kind": "角色", "what": "终末地角色", "facts": ["小傻龙"]}],
        }, ensure_ascii=False)
        body = SimpleNamespace(generate_slot=AsyncMock(return_value=fake_resp))
        ext = BatchExtractor(self.store, body, owner_qq="111")
        st = await ext.run_once()
        self.assertEqual(st["processed"], 2)
        self.assertEqual(st["memories"], 2)
        self.assertEqual(st["keepsakes"], 1)
        self.assertEqual(st["loops"], 1)
        self.assertEqual(st["knowledge"], 1)
        # Watermark prevents re-processing
        st2 = await ext.run_once()
        self.assertEqual(st2["processed"], 0)
        # Knowledge learned in private_owner inherits private_owner scope (never leaks to group!)
        ret = HybridRetriever(self.store)
        self.assertEqual(await ret.search_knowledge("陈千语", QueryContext("g100", is_private=False)), [])
        own_k = await ret.search_knowledge("陈千语", QueryContext("p111", is_private=True, is_owner=True))
        self.assertEqual(len(own_k), 1)

    async def test_extraction_retries_only_failed_segments_and_backs_off(self):
        def add(chat):
            for i in range(2):
                self.store.raw.append(chat_id=chat, scope="group", content=f"测试{i}", ts=1000.0)

        add("g1")
        add("g2")
        add("g3")
        valid = json.dumps({"summary": "有效摘要", "importance": 2})
        invalid = json.dumps({"importance": "高"})
        model = AsyncMock(side_effect=[valid, invalid, TimeoutError(), invalid, valid, invalid, valid, valid])
        batch = BatchExtractor(self.store, SimpleNamespace(generate_slot=model))
        with patch("kaju_core.mem.extractor.time.time", return_value=2000):
            self.assertEqual((await batch.run_once())["processed"], 2)
            self.assertEqual(self.store.ops.get_watermark(batch.TASK_MAIN)[1]["pending_ids"], [3, 4, 5, 6])
            self.assertEqual((await batch.run_once())["processed"], 2)
            self.assertEqual((await batch.run_once())["processed"], 0)
            # Restart during cooldown. Another segment in the same chat must still make progress.
            add("g2")
            batch = BatchExtractor(self.store, batch.body)
            self.assertEqual((await batch.run_once())["processed"], 2)
            self.assertEqual((await batch.run_once())["processed"], 0)
            self.assertEqual(model.await_count, 7)
            self.assertEqual(self.store.ops.get_watermark(batch.TASK_MAIN)[1]["pending_ids"], [3, 4])
        self.assertEqual((await batch.run_once())["processed"], 2)
        self.assertEqual(self.store.ops.get_watermark(batch.TASK_MAIN), (8, {"pending_ids": []}))
        self.assertEqual(self.store.memories.count_by_status(), {"active": 4})

    async def test_malformed_nested_field_cannot_leave_a_partial_summary(self):
        self.store.raw.append(chat_id="g1", scope="group", content="测试", ts=1000)
        bad = json.dumps({"summary": "未确认", "importance": 2, "knowledge_items": [{"name": "甲", "facts": 5}]})
        batch = BatchExtractor(self.store, SimpleNamespace(generate_slot=AsyncMock(return_value=bad)))
        self.assertEqual((await batch.run_once(min_segment_messages=1))["processed"], 0)
        self.assertEqual(self.store.memories.count_by_status(), {})
        self.assertEqual(self.store.ops.get_watermark(batch.TASK_MAIN)[1]["pending_ids"], [1])

    async def test_cancelled_extraction_does_not_advance_the_cursor(self):
        self.store.raw.append(chat_id="g1", scope="group", content="测试", ts=1000)
        batch = BatchExtractor(self.store, SimpleNamespace(generate_slot=AsyncMock(side_effect=asyncio.CancelledError)))
        with self.assertRaises(asyncio.CancelledError):
            await batch.run_once(min_segment_messages=1)
        self.assertEqual(self.store.ops.get_watermark(batch.TASK_MAIN), (0, {}))

    def test_invariant6_knowledge_attribution_decay_and_reversible_merge(self):
        self.store.knowledge.upsert_card(
            card_id="c1", name="陈千语", aliases=["小傻龙"], kind="角色",
            what="终末地角色", facts=["可爱"], level=2, uses=0, created_at=0.0, last_seen=0.0,
        )
        self.store.knowledge.upsert_card(
            card_id="c2", name="陈千语", aliases=["千语"], kind="角色",
            what="明日方舟终末地角色", facts=["双马尾"], level=0, uses=0, created_at=10.0, last_seen=10.0,
        )
        # Level >= 2 card still decays with long half-life (not immortal!)
        c1 = self.store.knowledge.get_card("c1")
        self.assertLess(self.store.knowledge.retention_of(c1, now=365 * 86400), 0.3)

        # Attribution via plan citation + semantic similarity
        credited = attribute_knowledge_usage(
            self.store,
            reply_text="那个双马尾角色确实很有趣",
            offered_cards=[c1],
            plan={"要表达的": ["提一下陈千语的设定"]},
        )
        self.assertEqual(credited, ["c1"])
        self.assertEqual(self.store.knowledge.get_card("c1")["uses"], 1)

        # High-confidence auto-merge with undo snapshot
        res = run_merge_pass(self.store)
        self.assertEqual(len(res["auto_merged"]), 1)
        mid = res["auto_merged"][0]
        self.assertEqual(self.store.knowledge.get_card("c2")["status"], "merged")
        self.assertIn("双马尾", self.store.knowledge.get_card("c1")["facts"])
        self.assertIn("合并队列", format_merge_queue(self.store))

        # Undo restores both cards cleanly
        self.assertTrue(self.store.knowledge.undo_merge(mid))
        self.assertEqual(self.store.knowledge.get_card("c2")["status"], "active")
        self.assertNotIn("双马尾", self.store.knowledge.get_card("c1")["facts"])

    async def test_rerank_graceful_degradation(self):
        self.store.memories.upsert(mem_id="m1", kind="summary", content="佳树做了饼干", chat_id="g1", privacy_scope="group")
        self.store.memories.upsert(mem_id="m2", kind="summary", content="大家吃了甜点饼干", chat_id="g1", privacy_scope="group")
        embed = _FakeEmbed(rerank_fail=True)
        await index_missing_vectors(self.store, embed, owner_types=("memory",))
        ret = HybridRetriever(self.store, embed_service=embed)
        res = await ret.search_memories("饼干", QueryContext("g1", is_private=False))
        self.assertTrue(res["degraded_rerank"])
        self.assertEqual(len(res["hits"]), 2)

    async def test_partial_vector_index_preserves_lexical_matches_when_rerank_fails(self):
        for mid, content in [("a", "天文台下周开放参观"), ("b", "学习Python"), ("c", "天文台以前的开放时间")]:
            self.store.memories.upsert(mem_id=mid, kind="summary", content=content, chat_id="g1", privacy_scope="group")
            if mid != "a":
                self.store.index.upsert_vector("memory", mid, [0, 1], model="mock", text=content)
        embed = SimpleNamespace(rerank=AsyncMock(side_effect=RuntimeError("offline")))
        ret = HybridRetriever(self.store, embed)
        for rerank in (False, True):
            res = await ret.search_memories("天文台什么时候开放", QueryContext("g1"),
                                            query_vec=[1, 0], use_rerank=rerank)
            self.assertEqual([h["id"] for h in res["hits"]], ["a"])
            self.assertEqual(res["degraded_rerank"], rerank)
        self.assertEqual(embed.rerank.await_count, 1)

    async def test_vector_blocks_rank_globally_and_exclude_other_chats_before_scoring(self):
        with self.store.db.transaction():
            for i in range(403):
                mid = f"m{i:03}"
                text = f"备忘{i}"
                self.store.memories.upsert(mem_id=mid, kind="summary", content=text,
                                           chat_id="g2" if i == 402 else "g1", privacy_scope="group")
                self.store.index.upsert_vector("memory", mid, [1, 0] if i >= 400 else [0, 1], model="mock", text=text)
        ret = HybridRetriever(self.store)
        with patch.object(search, "_cosine_batch", wraps=search._cosine_batch) as score:
            result = await ret.search_memories("天文台", QueryContext("g1"), query_vec=[1, 0], recall_limit=1)
        self.assertGreater(score.call_count, 1)
        scored = [row[0] for call in score.call_args_list for row in call.args[1]]
        self.assertEqual(len(scored), 402)
        self.assertNotIn("m402", scored)
        self.assertEqual([hit["id"] for hit in result["hits"]], ["m400"])

    async def test_lossless_migration_on_fixture_tree(self):
        root = self.tmp / "fake_root"
        self_dir = root / "kaju_data" / "self"
        mx_dir = self_dir / "memorix" / "scopes" / "aiocqhttp" / "metadata"
        mx_dir.mkdir(parents=True)
        mx_db = mx_dir / "metadata.db"
        con = sqlite3.connect(str(mx_db))
        con.executescript("""
            CREATE TABLE paragraphs(hash TEXT PRIMARY KEY, content TEXT, created_at REAL, updated_at REAL,
                metadata TEXT, source TEXT, event_time REAL, event_time_start REAL, knowledge_type TEXT,
                access_count INT, is_deleted INT, deletion_reason TEXT);
            CREATE TABLE episodes(episode_id TEXT PRIMARY KEY, source TEXT, title TEXT, summary TEXT,
                event_time_start REAL, participants_json TEXT, keywords_json TEXT, evidence_ids_json TEXT,
                paragraph_count INT, created_at REAL, updated_at REAL);
            CREATE TABLE relations(hash TEXT PRIMARY KEY, subject TEXT, predicate TEXT, object TEXT,
                confidence REAL, created_at REAL, source_paragraph TEXT, is_permanent INT, is_inactive INT);
            CREATE TABLE deleted_relations(hash TEXT PRIMARY KEY, subject TEXT, predicate TEXT, object TEXT,
                confidence REAL, created_at REAL, source_paragraph TEXT, is_permanent INT, is_inactive INT);
            CREATE TABLE fact_claims(claim_id TEXT PRIMARY KEY, scope_type TEXT, scope_id TEXT, fact_key TEXT,
                value_text TEXT, status TEXT, confidence REAL, created_at REAL, updated_at REAL);
            CREATE TABLE memory_feedback_action_logs(id INT, target_hash TEXT, action_type TEXT,
                reason TEXT, before_json TEXT, created_at REAL);
            CREATE TABLE transcript_messages(message_id TEXT, session_id TEXT, position INT, role TEXT,
                content TEXT, metadata_json TEXT, created_at REAL);
        """)
        con.execute("INSERT INTO paragraphs VALUES('p_ok','群里聊蓝鲸',100,100,'{}','chat_summary:g100',100,100,'summary',1,0,'')")
        con.execute("INSERT INTO paragraphs VALUES('p_quar','未知来源段落',100,100,'{}','imported',100,100,'summary',0,0,'')")
        con.execute("INSERT INTO paragraphs VALUES('p_inner','【佳树心里】有点害羞',100,100,'{}','chat_summary:p111',100,100,'summary',0,0,'')")
        con.execute("INSERT INTO episodes VALUES('e1','chat_summary:g100','蓝鲸','讨论蓝鲸',100,'[]','[]','[]',1,100,100)")
        con.execute("INSERT INTO relations VALUES('r1','群友','喜欢','蓝鲸',0.9,100,'p_ok',0,0)")
        con.execute("INSERT INTO fact_claims VALUES('fc1','user','111','hobby','看书','uncertain',0.5,100,100)")
        con.execute("INSERT INTO memory_feedback_action_logs VALUES(1,'p_ok','skip','none','{}',100)")
        con.execute("INSERT INTO transcript_messages VALUES('m1','chat_summary:g100',1,'user','蓝鲸真大','{}',100)")
        con.commit()
        con.close()

        (self_dir / "people").mkdir(parents=True)
        (self_dir / "people" / "people.json").write_text(json.dumps({"owner": "111", "people": {"111": {"accounts": {"qq": "111"}, "note": "兄长"}}}), encoding="utf-8")
        (self_dir / "memory_weight").mkdir(parents=True)
        (self_dir / "memory_weight" / "state.json").write_text(json.dumps({
            "paras": {"p_ok": {"g": 2, "chat": "g100"}, "p_quar": {"g": 1, "chat": ""}},
            "keepsakes": [{"id": 1, "qq": "111", "chat": "p111", "memory": "早睡", "quote": "早点睡", "g": 3, "created": 100}],
            "loops": [{"id": 1, "qq": "111", "chat": "p111", "what": "等快递", "created": 100}],
            "shelf": [], "impressions": {},
        }), encoding="utf-8")
        (self_dir / "kaju_learn").mkdir(parents=True)
        (self_dir / "kaju_learn" / "book.json").write_text(json.dumps({"book": {"items": {"k1": {"name": "蓝鲸", "what": "海洋生物", "facts": ["很大"]}}}}), encoding="utf-8")
        (self_dir / "kaju_life").mkdir(parents=True)
        log = self_dir / "kaju_life" / "log"
        log.mkdir()
        (log / "2026-12-31.jsonl").write_text("\n".join(json.dumps(
            {"c": "p111", "u": "111", "x": "跨年", **row}
        ) for row in [{"t": "23:55"}, {"t": "00:10"}, {"t": "00:10", "ts": 42}]), encoding="utf-8")
        (self_dir / "kaju_life" / "index.json").write_text(json.dumps({"diary": {"2026-12-26": {"full": "私聊日记", "public": "公开日记", "brief": "开心"}}}), encoding="utf-8")
        (self_dir / "kaju_life" / "self_facts.json").write_text(json.dumps([{"fact": "佳树是初三女生", "kind": "身份"}]), encoding="utf-8")

        out_db = self.tmp / "migrated.db"
        with patch("kaju_core.env.astrbot_data_dir", return_value=root / "none"):
            rep = migrate_all(root=root, db_path=out_db)
        self.assertTrue(rep["reconciled"])
        self.assertEqual(rep["quarantined_paragraphs"], 1)
        mstore = UnifiedMemoryStore(out_db)
        self.addCleanup(mstore.close)
        self.assertEqual(mstore.memories.get("p_quar")["status"], "quarantined")
        self.assertTrue(mstore.memories.get("p_inner")["is_subjective"])
        self.assertEqual(mstore.memories.get("p_inner")["privacy_scope"], "private_owner")
        raw = [r for r in mstore.raw.since_id(0) if r["source_key"].startswith("life:")]
        self.assertEqual(raw[1]["ts"] - raw[0]["ts"], 15 * 60)
        self.assertEqual(raw[2]["ts"], 42)
        mstore.memories.forget("ks:1")
        mstore.ops.upsert_loop(loop_id="loop:1", chat_id="p111", person_id="111", what="等快递",
                               privacy_scope="private_owner", status="closed")
        mstore.close()
        with patch("kaju_core.env.astrbot_data_dir", return_value=root / "none"):
            migrate_all(root=root, db_path=out_db)
        mstore = UnifiedMemoryStore(out_db)
        self.addCleanup(mstore.close)
        self.assertEqual(mstore.memories.get("ks:1")["status"], "forgotten")
        self.assertEqual(mstore.db._conn.execute("SELECT status FROM open_loops WHERE id='loop:1'").fetchone()[0], "closed")
        mstore.close()

        # Shadow eval reports 0 privacy violations
        shadow = await run_shadow_eval(out_db, root=root)
        self.assertTrue(shadow["all_safe"])
        self.assertEqual(shadow["privacy_violations"], 0)


if __name__ == "__main__":
    unittest.main()
