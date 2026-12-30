"""Offline regression tests for speaker binding, retained rows and audited repairs."""

import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kaju_core.mem import UnifiedMemoryStore
from kaju_core.mem.attribution import sender_ref, source_for
from kaju_core.mem.extractor import BatchExtractor, _format_segment
from kaju_core.mem.search import HybridRetriever, QueryContext
from tools.repair_attribution import repair


class AttributionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = UnifiedMemoryStore(":memory:")
        self.addCleanup(self.store.close)
        self.body = SimpleNamespace(generate_slot=AsyncMock())
        self.batch = BatchExtractor(self.store, self.body)

    def add(self, uid, name, text, *, chat="g1", role="user", platform="qq"):
        return self.store.raw.append(
            chat_id=chat, platform=platform, scope="group", ts=120, sender_id=uid,
            sender_name=name, role=role, content=text,
        )

    def test_ids_are_scoped_and_cannot_be_inferred_from_a_line_number_or_ambiguous_name(self):
        row = self.add("a", "甲", "我选了蓝鲸")
        self.add("b", "甲", "我选了海豚")
        self.add("a", "小甲", "我喜欢看书")
        self.add("a", "甲", "我选了蓝鲸", chat="g2")
        rows = self.store.raw.since_id(0)
        data = [json.loads(s) for s in _format_segment(rows).splitlines()]
        handle = data[0]["sender_id"]
        self.assertEqual(data[0]["msg_id"], row)
        self.assertNotEqual(handle, "a")
        self.assertEqual(handle, data[2]["sender_id"])
        self.assertNotEqual(handle, data[3]["sender_id"])
        self.assertIsNone(source_for(rows[:3], str(row), fact="选了蓝鲸"))
        self.assertIsNone(source_for(rows[:3], "甲", fact="选了蓝鲸"))
        self.assertEqual(source_for(rows[:3], handle, fact="选了蓝鲸")["id"], row)
        self.assertIsNone(source_for(rows[:3], handle, fact="选了海豚"))

    async def test_only_self_reports_with_support_become_person_facts(self):
        mid = self.add("a", "甲", "我选了蓝鲸")
        self.add("b", "乙", "我听说甲选了蓝鲸")
        self.add("c", "丙", "我没选蓝鲸")
        self.add("d", "丁", "我选了蓝鲸吗？")
        self.add("e", "戊", "我选了蓝鲸", role="assistant")
        self.add("f", "己", "朋友选了蓝鲸")
        self.add("g", "庚", "我爱看书")
        rows = self.store.raw.since_id(0)
        facts = [{"who": sender_ref(r), "fact": "选了蓝鲸"} for r in rows]
        facts.extend([{"who": "乙", "fact": "甲选了蓝鲸"}, {"who": "u_none", "fact": "选了蓝鲸"}])
        self.body.generate_slot.return_value = json.dumps({"person_facts": facts})
        stats = await self.batch.run_once()
        self.assertEqual(stats["memories"], 1)
        with self.store.db.readonly() as conn:
            record = conn.execute("SELECT owner_qq, evidence_json FROM memories").fetchone()
        self.assertEqual(record["owner_qq"], "a")
        self.assertEqual(json.loads(record["evidence_json"]), [{"msg_ids": [mid], "sender_id": "a", "sender_name": "甲"}])

    def test_one_speaker_can_supply_several_clauses_but_other_speakers_cannot_fill_gaps(self):
        a = self.add("a", "甲", "我选了蓝鲸")
        b = self.add("a", "甲", "还选了海豚。")
        self.add("b", "乙", "我选了海豹")
        self.add("a", "甲", "我又选了海狮")
        rows = self.store.raw.since_id(0)
        source = source_for(rows, "甲", fact="甲选了蓝鲸，还选了海豚")
        self.assertEqual(source["msg_ids"], [a, b])
        self.assertIsNone(source_for(rows, "甲", fact="甲选了蓝鲸，选了海豹"))
        self.assertIsNone(source_for(rows, "甲", fact="甲选了蓝鲸，又选了海狮"))

    async def test_sparse_or_unreadable_segments_survive_another_conversations_progress(self):
        self.add("a", "甲", "一")
        self.add("b", "乙", "二", chat="g2")
        self.add("b", "乙", "三", chat="g2")
        self.add("c", "丙", "四", platform="other")
        self.add("c", "丙", "五", platform="other")
        result = json.dumps({"summary": "摘要", "importance": 2})
        self.body.generate_slot.side_effect = [result, "", result, result]
        self.assertEqual((await self.batch.run_once())["processed"], 2)
        last_id, cursor = self.store.ops.get_watermark("batch_extract")
        self.assertEqual((last_id, cursor["pending_ids"]), (5, [1, 4, 5]))
        self.assertEqual(cursor["retries"]["5"]["attempts"], 1)
        self.add("a", "甲", "六")
        self.assertEqual((await self.batch.run_once())["processed"], 4)
        self.assertEqual(self.store.ops.get_watermark("batch_extract"), (6, {"pending_ids": []}))
        self.assertEqual((await self.batch.run_once())["processed"], 0)
        self.assertEqual(self.store.memories.count_by_status(), {"active": 3})

    async def test_same_name_does_not_merge_across_chats(self):
        for chat in ("g1", "g2"):
            self.add("a", "甲", "片名", chat=chat)
            self.add("b", "乙", "内容", chat=chat)
        self.body.generate_slot.side_effect = [
            json.dumps({"knowledge_items": [{"name": "蓝鲸", "facts": [fact]}]}) for fact in ("甲", "乙")
        ]
        self.assertEqual((await self.batch.run_once())["knowledge"], 2)
        rows = self.store.db._conn.execute("SELECT source_chats_json, facts_json FROM knowledge_cards")
        self.assertEqual({json.loads(k)[0]: json.loads(v) for k, v in rows}, {"g1": ["甲"], "g2": ["乙"]})

    def old(self, mid, who, text, ids):
        self.store.memories.upsert(
            mem_id=mid, kind="person_fact", chat_id="g1", privacy_scope="group",
            content=text, owner_qq=who, source_ref="batch_extract:g1", evidence=[{"msg_ids": ids}],
        )

    def test_repairs_keep_audit_and_leave_inconclusive_cases_alone(self):
        ids = [self.add("a", "甲", "我选了蓝鲸"), self.add("bot", "助手", "丙选了白鲸", role="assistant")]
        self.old("valid", str(ids[0]), "选了蓝鲸", ids)
        self.old("assistant", "丙", "选了白鲸", ids)
        self.old("ambiguous", "其他", "喜欢白鲸", ids)
        self.old("cross", "甲", "选了蓝鲸", [self.add("a", "甲", "我选了蓝鲸", chat="g2")])
        self.store.index.upsert_vector("memory", "valid", [0.0, 1.0], model="m", text="选了蓝鲸")
        self.assertEqual(repair(self.store), {"verified": 1, "skipped": 3})
        self.assertEqual(repair(self.store), {"verified": 0, "skipped": 3})
        get = self.store.memories.get
        new_id = get("valid")["superseded_by"]
        self.assertEqual(get(new_id)["owner_qq"], "a")
        self.assertEqual(get(new_id)["evidence"][0]["msg_ids"], [ids[0]])
        self.assertEqual(get("assistant")["status"], "active")
        self.assertEqual(get("ambiguous")["status"], "active")
        self.assertEqual(get("cross")["status"], "active")
        with self.store.db.readonly() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM memory_corrections").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT owner_id FROM vectors").fetchone()[0], new_id)

    def test_topic_carry_requires_same_speaker_and_recent_exchange(self):
        self.add("a", "小甲", "ABC 是什么")
        self.add("bot", "助手", "ABC 是一个会议", role="assistant")
        self.add("c", "小丙", "无关", platform="other")
        current = self.add("a", "小甲", "谁说的")
        topic = HybridRetriever(self.store).previous_topic
        ctx = QueryContext("g1")
        self.assertEqual(topic(ctx, "a", 130, current), "abc")
        self.assertFalse(topic(ctx, "c", 130, current))
        self.assertFalse(topic(ctx, "a", 700, current))
        self.assertFalse(topic(QueryContext("g2"), "a", 130, current))

    async def test_scope_before_ranking_and_preserve_verified_speaker(self):
        ctx = QueryContext("g1")
        for i in range(5):
            self.store.memories.upsert(kind="summary", chat_id="g1", platform="other",
                                       privacy_scope="group", content="蓝鲸" + str(i))
        self.old("candidate", "小甲", "选了蓝鲸", [self.add("uid", "小甲", "我选了蓝鲸")])
        self.old("unsupported", "小甲", "蓝鲸", [])
        repair(self.store)
        search = HybridRetriever(self.store).search_memories
        for q in ("小甲", "蓝鲸"):
            hits = (await search(q, ctx, recall_limit=1))["hits"]
            self.assertEqual([h["content"] for h in hits], ["小甲：选了蓝鲸"])
        self.store.memories.upsert(kind="summary", chat_id="g1", privacy_scope="group", content="选了海豚")
        embed = SimpleNamespace(rerank=AsyncMock(return_value=[(0, 0.02), (1, 0.01)]))
        self.assertFalse((await HybridRetriever(self.store, embed).search_memories("选了海狮", ctx, query_vec=[]))["hits"])

    def test_failed_audit_rolls_back_replacement_and_index(self):
        self.old("old", "甲", "选了蓝鲸", [self.add("a", "甲", "我选了蓝鲸")])
        with self.store.db.transaction() as conn:
            conn.execute("""CREATE TRIGGER block BEFORE INSERT ON memory_corrections
                            BEGIN SELECT RAISE(ABORT, 'audit failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            repair(self.store)
        self.assertEqual(self.store.memories.count_by_status(), {"active": 1})
        self.assertEqual(self.store.memories.get("old")["status"], "active")
        with self.store.db.readonly() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT owner_id FROM search_fts")], ["old"])


if __name__ == "__main__":
    unittest.main()
