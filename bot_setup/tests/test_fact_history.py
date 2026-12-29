"""Temporal and attribution regressions. No production data or model provider."""
import datetime as dt
import json
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kaju_core.infra.clock import get_tz
from kaju_core.mem import UnifiedMemoryStore, facts
from kaju_core.mem.attribution import sender_ref, source_for
from kaju_core.mem.extractor import BatchExtractor
from kaju_core.mem.search import HybridRetriever, QueryContext


class FactHistory(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = UnifiedMemoryStore(":memory:")
        self.addCleanup(self.store.close)
        self.body = SimpleNamespace(generate_slot=AsyncMock())
        self.extract = BatchExtractor(self.store, self.body)
        self.ctx = QueryContext("pu", is_private=True)
        self.ret = HybridRetriever(self.store)
        self.now = int(time.time())

    def put(self, text, day=0, who="u", chat=None):
        ctx = chat or self.ctx
        mid = self.store.raw.append(
            chat_id=ctx.chat_id, platform=ctx.platform, scope=ctx.scope,
            sender_id=who, sender_name="小" + who, content=text, ts=self.now - day * 86400,
        )
        return self.store.raw.by_ids([mid])[0]

    async def say(self, text, claim, day=0, who="u", chat=None):
        row = self.put(text, day, who, chat)
        facts = [{"who": sender_ref(row), "fact": claim}] if claim else []
        self.body.generate_slot.return_value = json.dumps({"person_facts": facts})
        await self.extract.run_once(min_segment_messages=1)
        return row["id"]

    def facts(self, status="active"):
        rows = self.store.db._conn.execute(
            "SELECT id FROM memories WHERE kind='person_fact' AND status=? ORDER BY event_ts", (status,))
        return [self.store.memories.get(r[0]) for r in rows]

    async def hits(self, query, **kw):
        return [r["content"] for r in (await self.ret.search_memories(query, self.ctx, **kw))["hits"]]

    async def test_move_and_reaffirmation(self):
        a = await self.say("我现在住在杭州", "现在住在杭州", 190)
        b = await self.say("我住在杭州", "住在杭州", 189)
        self.assertEqual(len(self.facts()), 1)
        self.assertEqual(self.facts()[0]["evidence"][0]["msg_ids"], [a, b])
        await self.say("我不住杭州了，现在住在苏州", "现在住在苏州", 1)
        self.assertEqual(len(self.facts()), 1)
        new = self.facts()[0]
        self.assertEqual(new["event_ts"], self.now - 86400)
        self.assertEqual(self.facts("superseded")[0]["superseded_by"], new["id"])
        self.assertEqual(await self.hits("我现在住在哪个城市？"), ["小u：现在住在苏州"])
        self.assertEqual(await self.hits("我半年前住在哪个城市？"), ["小u：现在住在杭州"])
        self.assertFalse(await self.hits("我一年前住在哪个城市？"))
        self.assertFalse(await self.hits("苏州", as_of=self.now - 300 * 86400))

    async def test_correction_is_not_a_life_change(self):
        await self.say("我的生日是五月二日", "生日是五月二日", 60)
        await self.say("我之前说错了，我的生日是五月三日", "生日是五月三日", 2)
        self.assertEqual(len(self.facts()), 1)
        self.assertEqual(len(self.facts("superseded")), 1)
        self.assertNotIn("五月二日", str(await self.hits("一个月前我的生日是哪天")))
        self.assertIn("五月三日", str(await self.hits("我的生日是哪天")))
        self.assertEqual(self.store.db._conn.execute("SELECT count(*) FROM memory_corrections").fetchone()[0], 1)

    async def test_ending_a_state_does_not_invent_a_replacement(self):
        await self.say("我住在杭州", "住在杭州", 40)
        await self.say("我不住在青岛", "不住在青岛", 25)
        self.assertEqual(await self.hits("我住在哪里"), ["小u：住在杭州"])
        await self.say("我已经不住在杭州了", "不住在杭州了", 10)
        self.assertEqual(await self.hits("我住在哪里"), ["小u：不住在杭州了"])
        self.assertEqual(await self.hits("我二十天前住在哪里"), ["小u：住在杭州"])
        await self.say("我住在苏州", "住在苏州", 2)
        self.assertEqual(await self.hits("我住在哪里"), ["小u：住在苏州"])
        self.assertEqual(await self.hits("我五天前住在哪里"), ["小u：不住在杭州了"])

    async def test_ambiguity_and_preferences(self):
        await self.say("我喜欢蓝莓", "喜欢蓝莓", 3)
        await self.say("我喜欢草莓", "喜欢草莓", 2)
        await self.say("我现在不喜欢蓝莓了", "现在不喜欢蓝莓了", 1)
        self.assertEqual({m["content"] for m in self.facts()}, {"喜欢草莓", "现在不喜欢蓝莓了"})
        await self.say("我的生日是五月二日", "生日是五月二日", 6)
        await self.say("我的生日是五月三日", "生日是五月三日", 4)
        self.assertFalse(await self.hits("我的生日是哪天"))
        self.assertEqual(len(self.facts("disputed")), 2)
        await self.say("我说错了，我的生日是五月二日", "生日是五月二日", 1)
        self.assertEqual(len(self.facts("disputed")), 0)
        self.assertEqual(len(await self.hits("我的生日是哪天")), 1)

    async def test_only_the_subject_and_the_right_chat(self):
        group = QueryContext("g1")
        await self.say("我住在杭州", "住在杭州", 20)
        await self.say("我住在杭州", "住在杭州", 19, "u", group)
        await self.say("我住在青岛", "住在青岛", 18, "v", group)
        await self.say("我现在住在苏州", "现在住在苏州", 1, "u", group)
        self.assertEqual(len(self.facts()), 3)
        self.assertEqual(await self.hits("我住在哪里"), ["小u：住在杭州"])
        turn = SimpleNamespace(get_sender_id=lambda: "v")
        found = await self.ret.search_memories("我现在住在哪里", group, turn=turn)
        self.assertEqual([r["content"] for r in found["hits"]], ["小v：住在青岛"])
        self.assertFalse((await self.ret.search_memories("我十天前住在哪里", QueryContext("g2")))["hits"])

    def test_reported_actor_and_clause_polarity(self):
        for text, fact in [("我看见小乙昨天提交了论文", "昨天提交了论文"),
                           ("我妈说她住在杭州", "住在杭州"), ("我觉得他喜欢足球", "喜欢足球"),
                           ("如果我住在杭州", "住在杭州"), ("我没住在杭州", "住在杭州"),
                           ("听说我住在杭州", "住在杭州"), ("我打算住在杭州", "住在杭州")]:
            row = self.put(text)
            self.assertIsNone(source_for([row], "u", fact=fact), text)
        row = self.put("我不住杭州了，现在住在苏州")
        self.assertTrue(source_for([row], "u", fact="住在苏州"))
        self.assertIsNone(source_for([row], "u", fact="住杭州"))

    async def test_expiration_and_degraded_recall(self):
        for mid, days in [("old", -1), ("valid", 1)]:
            self.store.memories.upsert(mem_id=mid, kind="keepsake", privacy_scope=self.ctx.scope,
                                       chat_id=self.ctx.chat_id, content="交电费" + mid,
                                       meta={"expires_at": self.now + 86400 * days})
        self.assertEqual(await self.hits("交电费"), ["交电费valid"])

    def test_dates_come_from_the_message(self):
        when = dt.datetime(2026, 12, 28, 12, tzinfo=get_tz()).timestamp()
        for text, proposed, expected in [
            ("明年年底准备换电脑", "2026-12-31", "2027-12-31"),
            ("元旦回家", "2024-01-01", "2027-01-01"),
            ("二号出来吃饭", "2025-01-02", "2027-01-02"),
            ("12月31日到", "2024-12-31", "2026-12-31"),
            ("下周一见", "", "2027-01-04"),
            ("到时候见", "2022-01-01", ""),
            ("明天出发", "", "2026-12-29"),
        ]:
            self.assertEqual(facts.due_date({"ts": when, "content": text}, proposed), expected, text)
        when = dt.datetime(2024, 3, 31, 12, tzinfo=get_tz()).timestamp()
        for question, day in [("一个月前住在哪？", "2024-02-29"), ("半年前呢？", "2023-09-30")]:
            target = dt.datetime.fromtimestamp(facts.query_time(question, when), get_tz())
            self.assertEqual(target.date().isoformat(), day)
        for text in ["我住院了", "我住在酒店", "我叫了一辆车"]:
            self.assertFalse(facts.attribute(text)[0])

    async def test_replay_and_delayed_single_message(self):
        row = self.put("我住在苏州", 1)
        self.body.generate_slot.return_value = json.dumps({"person_facts": [{"who": "u", "fact": "住在苏州"}]})
        self.assertEqual((await self.extract.run_once())["processed"], 0)
        self.assertEqual((await self.extract.run_once())["processed"], 1)
        mid = self.facts()[0]["id"]
        self.assertEqual(facts.record_fact(self.store, row, "住在苏州"), mid)
        self.store.memories.hard_delete("memory", mid, reason="removed")
        self.assertFalse(facts.record_fact(self.store, row, "住在苏州"))
        self.assertFalse(self.facts())

    def test_reminders_outlive_their_actual_due_day_and_keep_evidence_on_import(self):
        row = self.put("下下周一提醒我交电费")
        mid = facts.record_keepsake(self.store, row, "提醒交电费", quote=row["content"], importance=2)
        self.assertGreaterEqual(self.store.memories.get(mid)["meta"]["expires_at"], self.now + 7 * 86400)
        self.store.memories.upsert(mem_id=mid, kind="keepsake", chat_id=self.ctx.chat_id,
                                   privacy_scope=self.ctx.scope, content="提醒交电费")
        self.assertEqual(self.store.memories.get(mid)["evidence"][0]["msg_ids"], [row["id"]])

    async def test_time_and_topic_preserve_the_person_in_a_group(self):
        ctx = QueryContext("g1")
        for who, city in [("u", "杭州"), ("v", "青岛")]:
            await self.say("我住在" + city, "住在" + city, 10, who, ctx)
        turn = SimpleNamespace(get_sender_id=lambda: "u")
        self.put("我昨天住在哪儿？", chat=ctx)
        self.store.raw.append(chat_id="g1", platform="qq", scope="group", sender_id="bot", sender_name="助手",
                              role="assistant", content="杭州", ts=self.now)
        last = self.ret.previous_topic(ctx, "u", self.now)
        for q in ["我昨天住在哪儿？", last + " 那现在呢？", "小u住哪里？"]:
            res = await self.ret.search_memories(q, ctx, turn=turn)
            self.assertEqual([r["owner_qq"] for r in res["hits"]], ["u"], q)
        for q in ["这个游戏叫什么名字", "小丙住在哪里", "你住在哪个城市", "我想问下你住在哪"]:
            self.assertFalse((await self.ret.search_memories(q, ctx, turn=turn))["hits"], q)

    async def test_undated_change_is_not_guessed_or_confused_with_a_report(self):
        await self.say("我住在杭州", "住在杭州", 3)
        for t in ["我上个月看到小乙住在苏州", "我以前住在苏州", "我临时住在苏州", "我听朋友说小乙住在苏州"]:
            await self.say(t, "住在苏州", 2)
        self.assertEqual(await self.hits("我住在哪儿"), ["小u：住在杭州"])
        self.assertFalse(self.facts("disputed"))
        await self.say("我住在苏州", "住在苏州", 1)
        self.assertFalse(self.facts())
        self.assertEqual(len(self.facts("disputed")), 2)

    async def test_tampered_source_and_change_during_scoring(self):
        row = self.put("我住在苏州", 1, "v")
        self.store.memories.upsert(kind="person_fact", chat_id=self.ctx.chat_id, privacy_scope=self.ctx.scope,
                                   content="住在苏州", owner_qq="u", source_ref="batch_extract:pu",
                                   evidence=[{"sender_id": "u", "sender_name": "小u", "msg_ids": [row["id"]]}])
        self.assertFalse(await self.hits("我住在哪里"))
        repo = self.store.memories
        for key in ("a", "b"):
            repo.upsert(mem_id=key, kind="summary", content="周末聚会" + key,
                        chat_id=self.ctx.chat_id, privacy_scope=self.ctx.scope)

        async def stale(query, docs, top_n):
            repo.withdraw("a", reason="bad", actor="test", disputed=True)
            return [(i, 0.88) for i in range(len(docs))]

        self.ret.embed = SimpleNamespace(rerank=stale)
        self.assertEqual(await self.hits("周末聚会", query_vec=[]), ["周末聚会b"])
        self.store.index.upsert_vector("memory", "a", [1.0, 0.0], model="m", text="周末聚会a")
        self.assertEqual(self.store.index.vector_count(), 0)

    async def test_reported_plan_and_question_are_not_the_speakers_own_tasks(self):
        ctx = QueryContext("g1")
        items = []
        for who, text, task in [("u", "我记得小v周一开组会", "周一开组会"),
                                ("v", "明年年底吗", "明年年底办会员"),
                                ("w", "我明年年底准备办会员", "明年年底办会员")]:
            row = self.put(text, who=who, chat=ctx)
            items.append({"who": sender_ref(row), "what": task, "due_date": "2024-12-31"})
        self.body.generate_slot.return_value = json.dumps({"open_loops": items})
        await self.extract.run_once()
        expected = dt.datetime.fromtimestamp(self.now, get_tz()).year + 1
        tasks = self.store.db._conn.execute("SELECT person_id, due_date FROM open_loops").fetchall()
        self.assertEqual([tuple(r) for r in tasks], [("w", f"{expected}-12-31")])

    async def test_degraded_reranker_still_ranks_by_importance(self):
        for level in [0, 3]:
            self.store.memories.upsert(kind="summary", chat_id=self.ctx.chat_id, privacy_scope=self.ctx.scope,
                                       content=f"聚会计划{level}", event_ts=self.now, importance=level)
        self.ret.embed = SimpleNamespace(rerank=AsyncMock(side_effect=TimeoutError()))
        result = await self.ret.search_memories("聚会计划", self.ctx, query_vec=[])
        self.assertTrue(result["degraded_rerank"])
        self.assertEqual(result["hits"][0]["content"], "聚会计划3")

    async def test_stale_summary_cannot_restore_a_corrected_fact(self):
        await self.say("我住在杭州", "住在杭州", 200)
        await self.say("我现在住在苏州", "现在住在苏州", 2)
        self.store.memories.upsert(kind="summary", content="小u住在杭州",
                                   chat_id=self.ctx.chat_id, privacy_scope=self.ctx.scope)
        self.assertEqual(await self.hits("我现在住在哪里"), ["小u：现在住在苏州"])
        self.assertEqual(await self.hits("我现在还住在杭州吗"), ["小u：现在住在苏州"])
        await self.say("我喜欢蓝莓", "喜欢蓝莓", 200)
        await self.say("我现在不喜欢蓝莓了", "现在不喜欢蓝莓了", 2)
        self.assertEqual(await self.hits("我半年前喜欢蓝莓吗"), ["小u：喜欢蓝莓"])

    async def test_reranking_uses_time_even_if_model_slightly_prefers_old(self):
        for name, day in [("旧", 160), ("新", 1)]:
            self.store.memories.upsert(kind="summary", chat_id=self.ctx.chat_id, privacy_scope=self.ctx.scope,
                                       importance=1, content="周末方案" + name, event_ts=self.now - 86400 * day)
        async def rank(query, docs, top_n):
            return sorted([(i, 0.82 if "旧" in doc else 0.8) for i, doc in enumerate(docs)],
                          key=lambda pair: -pair[1])[:top_n]
        self.ret.embed = SimpleNamespace(rerank=rank)
        self.assertEqual(await self.hits("周末方案", top_k=1, query_vec=[]), ["周末方案新"])


if __name__ == "__main__":
    unittest.main()
