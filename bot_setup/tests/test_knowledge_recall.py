"""Offline coverage of the shared automatic and tool-based knowledge lookup."""

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kaju_core import parts  # noqa: E402
from kaju_core.learn import book  # noqa: E402
from kaju_core.learn.mind import LearnMind  # noqa: E402
from kaju_core.mem import UnifiedMemoryStore  # noqa: E402
from kaju_core.mem.search import HybridRetriever, QueryContext  # noqa: E402


class KnowledgeRecall(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = UnifiedMemoryStore(Path(tmp.name) / "test.db")
        self.addCleanup(self.store.close)
        self.ret = HybridRetriever(self.store)
        self.ctx = QueryContext("p1", is_owner=True, is_private=True)
        bridge = SimpleNamespace(query_context=lambda e: self.ctx, memory_store=self.store, retriever=self.ret)
        self.enterContext(patch.object(parts, "get", return_value=bridge))
        self.mind = LearnMind.__new__(LearnMind)
        self.mind.config = {k: {"enable": False} for k in ("reading", "jargon", "lessons", "embed")}
        self.mind._vec = {}
        self.mind._state = {"book": book.new_book()}
        self.mind.log = Mock()
        self.event = SimpleNamespace(get_platform_name=lambda: "qq", get_sender_id=lambda: "1",
                                     get_group_id=lambda: "", get_extra=lambda key: None, set_extra=Mock())

    async def auto(self, text):
        self.event.get_message_str = lambda: text
        req = SimpleNamespace(system_prompt="")
        await self.mind.inject(self.event, req)
        return req.system_prompt

    def put(self, cid, name, scope="public", sources=(), **kwargs):
        self.store.knowledge.upsert_card(card_id=cid, name=name, privacy_scope=scope,
                                         source_chats=list(sources), **kwargs)

    def local(self, cid, name, sources):
        self.mind.book["cards"][cid] = dict(id=cid, name=name, kind="知识", what="例子",
                                            srcs=sources, t0=time.time(), t1=time.time())

    async def test_database_only_and_dedup(self):
        self.put("c1", "浮云，散尽", "private_owner", ["p1"], facts=["说明甲"])
        self.assertIn("说明甲", await self.auto("浮云 散尽！"))
        self.assertIn("说明甲", await self.mind.recall_knowledge(self.event, "浮云,散尽"))
        self.assertIn("浮云，散尽", await self.mind.recall_knowledge(self.event))
        self.assertEqual(self.mind.book["cards"], {})
        self.local("c2", "浮云散尽", [{"chat": "p1"}])
        self.assertEqual((await self.auto("浮云，散尽")).count("浮云"), 1)
        self.assertEqual((await self.mind.recall_knowledge(self.event)).count("浮云"), 1)

    async def test_sources_checked_before_scoring(self):
        self.put("g", "星河一号", "group", ["g1"])
        self.put("p", "星河二号", "private_other", ["p2"])
        self.put("q", "星河三号", "private_owner", ["p1"])
        self.put("m", "星河四号", "public", ["p1", "g1"])
        self.put("x", "星河五号", "private_owner", [])
        self.put("v", "星河六号", "public", [], status="merged")
        self.put("b", "星河七号", "group", ["other:g1"])
        for ctx, cid in [(self.ctx, "q"), (QueryContext("g1"), "g"),
                         (QueryContext("p2", is_private=True), "p"),
                         (QueryContext("other:g1", platform="other"), "b")]:
            rows = await self.ret.search_knowledge("星河", ctx, partial=True)
            self.assertEqual([r["id"] for r in rows], [cid])
        self.assertFalse(await self.ret.search_knowledge("星河", QueryContext("g2")))
        self.assertNotIn("星河一号", await self.auto("星河一号"))
        self.assertNotIn("星河四号", await self.mind.recall_knowledge(self.event))

    async def test_local_permissions_and_public_web(self):
        self.local("deleted", "隐藏条目", [])
        self.put("deleted", "隐藏条目", status="deleted")
        self.local("restricted", "私有条目", [])
        self.put("restricted", "私有条目", "private_other", ["p2"])
        self.local("local", "保密条目", [{"chat": "g1"}])
        self.local("mixed", "混合条目", [{"chat": "p1"}, {"chat": "p2"}])
        self.local("public", "黄沙，漫天", [{"how": "上网查到的", "chat": "p2", "who": "姓名"}])
        self.mind.book["digests"] = [{"aha": ["其他私聊"]}]
        self.mind.book["wonders"] = [{"about": "local", "q": "其他私聊"}]
        for out in [await self.auto("黄沙漫天，保密条目，混合条目，隐藏条目"),
                    await self.mind.recall_knowledge(self.event), await self.mind.recall_knowledge(self.event, "黄沙漫")]:
            self.assertIn("黄沙，漫天", out)
            self.assertNotRegex(out, "保密条目|混合条目|隐藏条目|私有条目|姓名|其他私聊")

    async def test_one_query_vector_and_word_boundary(self):
        self.put("v", "晨风", what="初日")
        self.store.index.upsert_vector("knowledge", "v", [1., 0.], model="test", text="晨风")
        self.local("doc", "山林", [])
        self.mind._embed = AsyncMock(return_value=[[1., 0.]])
        self.ret.embed = Mock()
        self.assertIn("晨风", await self.auto("天气放晴"))
        self.mind._embed.assert_awaited_once()
        self.ret.embed.embed_turn.assert_not_called()
        self.assertFalse(book.mentioned({"name": "ABC"}, "XABCY"))
        self.assertTrue(book.mentioned({"name": "ABC"}, "ＡＢＣ！"))

    async def test_facts_and_newer_scoped_card_survive_final_selection(self):
        self.local("old", "北方港口", [{"chat": "p1"}])
        self.mind.book["cards"]["old"].update(used=20, t1=time.time() - 10)
        self.put("new", "北方港口", "private_owner", ["p1"], facts=["初冬降雪的海滨码头"])
        for query in ("北方港口", "海滨码头"):
            self.assertIn("初冬降雪", await self.auto(query))
            self.assertIn("初冬降雪", await self.mind.recall_knowledge(self.event, query))

    async def test_source_rollover_and_missing_bridge(self):
        self.local("c", "轻风细雨", [{"chat": "p1"}])
        card = self.mind.book["cards"]["c"]
        with patch.object(parts, "get", return_value=None):
            self.event.get_platform_name = lambda: "other"
            self.assertNotIn("轻风细雨", await self.auto("轻风细雨"))
        for i in range(book.MAX_SRCS):
            book.touch(card, {"chat": "p2"}, time.time() + i * 3601, "")
        self.assertNotIn("c", book.for_chat(self.mind.book, "p2", set())["cards"])


if __name__ == "__main__":
    unittest.main()
