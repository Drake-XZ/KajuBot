"""每项工作一格模型（kaju_core/slots.py，2026-11-18）：格子空着用主模型；填了按顺序；learner / fast 空着用 utils；
AstrBody.slot_model / _fallbacks 先用格子里的、最后接主模型。"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "stubs"), str(HERE.parent)]

from kaju_core import slots  # noqa: E402


class Slots(unittest.TestCase):
    def test_table(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "model_slots.json")
            self.assertEqual(slots.providers("utils", p), [])  # 没有文件 = 用主模型
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"slots": {"utils": ["a", "b"], "fast": [], "memory": ["m"]}}, f)
            self.assertEqual(slots.providers("utils", p), ["a", "b"])
            self.assertEqual(slots.providers("fast", p), ["a", "b"])  # 空着回退 utils
            self.assertEqual(slots.providers("learner", p), ["a", "b"])
            self.assertEqual(slots.providers("memory", p), ["m"])
            self.assertEqual(slots.providers("emoji", p), [])


class AstrBodySlots(unittest.TestCase):
    def test_slot_model_and_fallbacks(self):
        import kaju_astr
        provs = {"main", "back", "a", "b"}
        ctx = SimpleNamespace(
            get_provider_by_id=lambda x: object() if x in provs else None,
            get_config=lambda: {"agent_runner": {"config": {"model": {"provider_id": "main", "fallback_provider_ids": ["back"]}}}},
        )
        body = kaju_astr.AstrBody(ctx)

        async def model_id(model="", who=""):
            return model or "main"
        body.model_id = model_id
        real = slots.table
        try:
            slots.table = lambda path="": {}
            self.assertEqual(asyncio.run(body.slot_model("utils")), "main")  # 格子空着：主模型，和原来一样
            self.assertEqual(body._fallbacks("main"), ["back"])
            slots.table = lambda path="": {"utils": ["gone", "a", "b"]}
            self.assertEqual(asyncio.run(body.slot_model("utils")), "a")  # 不在的跳过
            self.assertEqual(asyncio.run(body.slot_model("utils", "b")), "b")  # 插件自己填了就用它
            self.assertEqual(slots.providers("diary"), ["gone", "a", "b"])
            self.assertEqual(body._fallbacks("a"), [])
            self.assertEqual(body._fallbacks("b"), [])
            self.assertEqual(body._fallbacks("main"), ["back"])
            self.assertEqual(body._fallbacks("other"), [])
        finally:
            slots.table = real

    def test_task_route_uses_fresh_candidates_and_falls_back(self):
        from kaju_astr import AstrBody
        from unittest.mock import patch

        calls = []

        async def generate(chat_provider_id, **kw):
            calls.append(chat_provider_id)
            if chat_provider_id == "fast":
                return SimpleNamespace(role="err", completion_text="upstream unavailable")
            return SimpleNamespace(role="assistant", completion_text="ok")

        body = AstrBody(SimpleNamespace(llm_generate=generate))
        orders = []

        def rank(ids, timeout, want):
            orders.append((ids, timeout))
            return list(reversed(ids))

        body.find = lambda attr: SimpleNamespace(task_model_order=rank)
        with patch.object(slots, "providers", side_effect=[["backup", "fast"], ["fresh"]]):
            self.assertEqual(asyncio.run(body.generate_slot("guard", "test", "", 1)), "ok")
            self.assertEqual(asyncio.run(body.generate_slot("guard", "test", "", 1)), "ok")
        self.assertEqual(calls, ["fast", "backup", "fresh"])
        self.assertEqual(orders, [(["backup", "fast"], 1), (["fresh"], 1)])

    def test_task_route_validates_output_and_notes_short_timeouts(self):
        from kaju_astr import AstrBody
        from unittest.mock import patch

        noted = []

        async def generate(chat_provider_id, **kw):
            if chat_provider_id == "slow":
                await asyncio.sleep(0.3)
                return SimpleNamespace(role="assistant", completion_text='{"bad": false}')
            if chat_provider_id == "prose":
                return SimpleNamespace(role="assistant", completion_text="你的改写很自然！")
            return SimpleNamespace(role="assistant", completion_text='{"bad": false}')

        body = AstrBody(SimpleNamespace(llm_generate=generate))
        helper = SimpleNamespace(
            task_model_order=lambda ids, timeout, want: list(ids),
            note_task_result=lambda pid, ok, secs, why="", timeout_cancel=False, big=False: noted.append(
                (pid, ok, why, timeout_cancel)
            ),
        )
        body.find = lambda attr: helper if hasattr(helper, attr) else None
        with patch.object(slots, "providers", return_value=["slow", "prose", "good"]):
            out = asyncio.run(
                body.generate_slot("guard", "test", "", 0.4, validate=lambda s: s.startswith("{"))
            )
        self.assertEqual(out, '{"bad": false}')
        self.assertEqual([(p, ok, tc) for p, ok, _, tc in noted], [("slow", False, True), ("prose", False, False), ("good", True, False)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
