"""离线验证重想的只读查询、冻结快照和排队消息去重。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "stubs"), str(HERE.parent / "plugins"), str(HERE.parent)]
os.environ["STUB_DATA"] = tempfile.mkdtemp()

from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context
from kaju_style.main import KajuStyle
from kaju_core.voice.replan_verify import message_id, verification_intent
from kaju_core.life.chat_search import SearchResult
from smart_chime_in.main import SmartChimeIn

PLAN = {"回不回": "回", "局面": "群里在讨论开会", "要表达的": ["回答：周五开会"]}


class Intent(unittest.TestCase):
    def test_requests(self):
        for text in ("谁说的", "查一下记录", "翻翻聊天记录", "你再想想是谁说的", "哪天说的"):
            intent = verification_intent([{"x": text, "i": "a"}], PLAN)
            self.assertEqual((intent.kind, intent.query, intent.message_ids, intent.speaker, intent.required),
                             ("chat", "周五开会", ("a",), "", True))
        self.assertIsNone(verification_intent([{"x": "哪天开会"}], PLAN))
        self.assertEqual(verification_intent([{"x": "额度是谁说的"}], PLAN).query, "额度")
        owned = verification_intent([{"x": "查一下小王的聊天记录，周五开会"}], PLAN)
        self.assertEqual((owned.speaker, owned.query), ("小王", "周五开会"))
        self.assertIsNone(verification_intent([{"x": "这件事谁说了算"}], PLAN))
        row = {"x": "谁说的", "q": {"x": "取消会议"}, "u": "22"}
        self.assertEqual(verification_intent([row], PLAN).query, "取消会议")
        self.assertEqual(message_id(row), message_id(dict(row)))
        self.assertNotEqual(message_id(row), message_id(dict(row, u="23")))


class Replan(unittest.IsolatedAsyncioTestCase):
    def make(self, rows, **cfg):
        style = KajuStyle(Context(), {"rewrite": {"enable": True, **cfg}})
        event = AstrMessageEvent(group="123456789", text="开会时间")
        event.set_extra("_ks_brain_req", SimpleNamespace(prompt="开会时间", contexts=[], system_prompt=""))
        style._arrived_since = lambda ev: rows
        style.body.model_id = AsyncMock(return_value="main")
        style.body.generate = AsyncMock(return_value=json.dumps(PLAN, ensure_ascii=False))
        self.search = AsyncMock(return_value=SearchResult("hit", "命中原文", 1))
        life = SimpleNamespace(search_chat_log_for=self.search)
        style.body.find = lambda key: life if key == "search_chat_log_for" else None
        return style, event

    async def test_direct_chime_lookup_and_frozen_snapshot(self):
        rows = [{"i": "a", "u": "7", "x": "佳树，查一下记录，小王说过周末聚餐吗"}]
        style, event = self.make(rows)
        event.set_extra("_chime_in", True)
        event.set_extra("_ks_how", "插话")

        async def during(*args, **kwargs):
            self.arrival = time.time()
            rows.append({"i": "b", "u": "7", "x": "核实期间的新消息"})
            rows[0]["x"] = "已被改动"
            return SearchResult("hit", "命中原文", 1)

        self.search.side_effect = during
        await style._replan(event, PLAN)
        self.search.assert_awaited_once_with("g123456789", "周末聚餐", speaker="小王")
        self.assertIsNone(event.get_extra("_ks_chime_updates"))
        style.body.generate.assert_awaited_once()
        prompt = style.body.generate.await_args.args[1]
        self.assertIn("命中原文", prompt)
        self.assertNotIn("核实期间的新消息", prompt)
        self.assertNotIn("已被改动", str(event.get_extra("_ks_replan_ctx")))
        coverage = event.get_extra("_ks_replan_coverage")
        self.assertEqual(coverage["processed_ids"], ["a"])
        self.assertEqual(coverage["verified_ids"], ["a"])
        self.assertLessEqual(coverage["watermark"], self.arrival)
        self.assertEqual(event.get_extra("_ks_replan_covered")[0], coverage["watermark"])
        plugin = SmartChimeIn(Context())
        st = plugin._groups[event.unified_msg_origin]
        plugin._note_replan_covered(st, event)
        self.assertEqual(st.seen_until, coverage["watermark"])
        self.assertFalse(plugin._covered(st, ["b"], False))

    async def test_overflow_and_queued_wakes(self):
        rows = [{"i": str(i), "u": "7", "x": "消息" + str(i)} for i in range(10)]
        style, event = self.make(rows)
        await style._replan(event, PLAN)
        self.search.assert_not_awaited()
        coverage = event.get_extra("_ks_replan_coverage")
        self.assertEqual(coverage["pending_ids"], ["0", "1"])
        self.assertEqual(coverage["processed_ids"], [str(i) for i in range(2, 10)])
        self.assertIsNone(event.get_extra("_ks_replan_covered"))
        plugin = SmartChimeIn(Context(), {"wake_hold": False, "wake_notes": False})
        st = plugin._groups[event.unified_msg_origin]
        plugin._note_replan_covered(st, event)
        self.assertEqual(st.seen_until, 0)
        self.assertFalse(plugin._covered(st, ["0", "9"], True))
        for ident, dropped in (("0", False), ("9", True), ("10", False)):
            ev = AstrMessageEvent(group="123456789", sender="7", text="消息" + ident)
            ev.set_extra("_kaju_log_ref", ("day", ident))
            ev.is_at_or_wake_command = True
            await plugin._hold_until_done(ev, st, "7")
            await plugin.wake_catch_up(ev, SimpleNamespace())
            self.assertEqual(ev.is_stopped(), dropped)

    async def test_directed_verification_before_last_eight(self):
        rows = [{"i": str(i), "u": "7", "x": f"消息{i}"} for i in range(10)]
        rows[0]["x"] = "佳树，你再想想是谁说的"
        style, event = self.make(rows)
        event.set_extra("_chime_in", True)
        event.set_extra("_ks_how", "插话")
        await style._replan(event, PLAN)
        self.search.assert_awaited_once_with("g123456789", "周五开会", speaker="")
        coverage = event.get_extra("_ks_replan_coverage")
        self.assertEqual(coverage["verified_ids"], ["0"])
        self.assertEqual(coverage["pending_ids"], ["1", "2"])
        self.assertEqual(len(event.get_extra("_ks_replan_ctx")), 8)
        self.assertIsNone(event.get_extra("_ks_chime_updates"))
        self.assertIsNone(event.get_extra("_ks_replan_covered"))

    async def test_bad_plan_never_confirms_coverage(self):
        style, event = self.make([{"i": "a", "x": "谁说的", "u": "7"}])
        style.body.generate.return_value = "{}"
        await style._replan(event, PLAN)
        self.assertEqual(event.get_extra("_ks_replan_coverage")["pending_ids"], ["a"])
        self.assertIsNone(event.get_extra("_ks_replan_covered"))

    async def test_failure_leaves_hole(self):
        rows = [{"i": "a", "x": "谁说的", "u": "7"}, {"i": "b", "x": "别的话", "u": "7"}]
        style, event = self.make(rows)
        self.search.side_effect = TimeoutError
        await style._replan(event, PLAN)
        self.search.assert_awaited_once()
        coverage = event.get_extra("_ks_replan_coverage")
        self.assertEqual(coverage["pending_ids"], ["a"])
        self.assertEqual(coverage["processed_ids"], ["b"])
        self.assertFalse(coverage["verified_ids"])
        self.assertIsNone(event.get_extra("_ks_replan_covered"))
        self.assertIn('"status": "error"', style.body.generate.await_args.args[1])

    async def test_different_questions_share_one_budget(self):
        rows = [{"i": "a", "x": "谁说的“改期”", "u": "7"}, {"i": "b", "x": "谁说的“取消”", "u": "8"}]
        style, event = self.make(rows)
        await style._replan(event, PLAN)
        self.search.assert_awaited_once()
        coverage = event.get_extra("_ks_replan_coverage")
        self.assertEqual(coverage["pending_ids"], ["a"])
        self.assertEqual(coverage["verified_ids"], ["b"])

    async def test_switches_and_legacy(self):
        for key in ("replan_verify", "replan_chat_lookup"):
            style, event = self.make([{"x": "翻翻聊天记录", "u": "7"}], **{key: False})
            await style._replan(event, PLAN)
            self.search.assert_not_awaited()
            self.assertNotIn("chat_verification", style.body.generate.await_args.args[1])
        plugin = SmartChimeIn(Context(), {"replan_message_coverage": False})
        st = plugin._groups[event.unified_msg_origin]
        event.set_extra("_ks_replan_covered", (123., {event.get_sender_id()}))
        plugin._note_replan_covered(st, event)
        self.assertEqual(st.seen_until, 123.)
        self.assertFalse(st.replan_ids)


if __name__ == "__main__":
    unittest.main()
