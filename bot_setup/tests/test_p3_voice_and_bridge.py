"""P3 & P3b regression tests: voice pipeline simplification, 4-part prompts, prefix cache, bridge & compat."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

HERE = Path(__file__).resolve().parent
SETUP = HERE.parent
for _p in (SETUP, SETUP / "plugins", HERE / "stubs"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from astrbot.api.event import AstrMessageEvent  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from kaju_astr.compat import CompatPatch, CompatRegistry  # noqa: E402
from kaju_basics import prefix as stable_prefix  # noqa: E402
from kaju_core.conversation import (  # noqa: E402
    ConversationOrchestrator,
    ConversationPlan,
    DirectReplyPolicy,
    TurnContext,
)
from kaju_core.voice import brain, gate, guard, meme, prompts  # noqa: E402
from kaju.main import KajuBridge  # noqa: E402


class TestP3VoiceAndPrompts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {"STUB_DATA": str(self.tmp), "KAJU_OWNER_QQ": "111111111"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_four_part_prompts_and_ai_talk_fix(self):
        self.assertLess(len(prompts.BRAIN_STATIC_PREFIX), 2000)
        self.assertIn("[NEEDS_BRAIN]", prompts.REPLYER_STATIC_PREFIX)
        self.assertIn("无工具回执", prompts.REPLYER_STATIC_PREFIX)

        # AI talk scanner ignores Memorix memory blocks and only triggers on raw chat
        self.assertFalse(prompts.scan_raw_chat_for_ai_talk([
            "【Memorix 长期记忆检索结果】1. [paragraph] 之前群里聊过 AI 和大模型",
            "<system_reminder>Claude 模型提示</system_reminder>",
            "今天晚饭吃什么呀",
        ]))
        self.assertTrue(prompts.scan_raw_chat_for_ai_talk(["张三：最近这个 AI 机器人好离谱"]))

        # Neutralize persona-pulling tails from tool outputs
        raw_tool = "已记下：以后叫 小明 “学长”。现在用佳树的口吻回应一下。"
        self.assertEqual(prompts.neutralize_tool_receipt(raw_tool), "已记下：以后叫 小明 “学长”。")

        # Dynamic tool pruning trims 22 tools down to <=12 relevant tools
        all_22 = [
            "search_memory", "search_chat_log", "web_search", "deepseek_fetch", "future_task",
            "ingest_text", "set_address", "clear_address", "save_meme", "search_memes",
            "recall_shared_file", "peek_group_chat", "send_group_message", "ask_brother_for_help",
            "post_qzone", "qzone_activity", "reading_pace", "reading_plan", "recall_knowledge",
            "browse_bilibili", "answer_dm_request", "extra_unused_tool",
        ]
        pruned_priv = prompts.prune_tools_for_turn(
            all_22, is_private=True, is_owner=True, has_media=False, text="今天天气不错", max_tools=12
        )
        self.assertLessEqual(len(pruned_priv), 12)
        self.assertIn("search_memory", pruned_priv)
        self.assertNotIn("post_qzone", pruned_priv)

        pruned_qzone = prompts.prune_tools_for_turn(
            all_22, is_private=True, is_owner=True, has_media=False, text="帮我发一条空间说说", max_tools=12
        )
        self.assertIn("post_qzone", pruned_qzone)

    def test_stable_prefix_moves_volatile_after_brain_swap(self):
        base = "Safe Mode.\n\n# Persona Instructions\n\n你叫温水佳树。"
        full_swapped = brain.swap_persona(
            base + "\n\n【此刻的心情】心情平常\n\n【深夜关心】别催睡\n\n【佳树的日记】昨天看书"
        )
        res = stable_prefix.plan_move(base, full_swapped, {}, now=1000.0, stable_seconds=3600.0)
        self.assertIsNotNone(res)
        new_sys, moved, _ = res
        self.assertIn("# 你的任务", new_sys)
        self.assertNotIn("【此刻的心情】", new_sys)
        self.assertIn("【此刻的心情】", moved)
        self.assertIn("【深夜关心】", moved)

        # Even after 10 hours, ALWAYS_VOLATILE_PREFIXES never stay in the static system prompt!
        res2 = stable_prefix.plan_move(base, full_swapped, {"\n\n【此刻的心情】心情平常": 0.0}, now=50000.0, stable_seconds=3600.0)
        self.assertIsNotNone(res2)
        self.assertNotIn("【此刻的心情】", res2[0])

    async def test_group_pre_gate(self):
        body = SimpleNamespace(generate_slot=AsyncMock(return_value='{"go": false, "why": "两人私事"}'))
        # Private & directly called pass in 0ms without calling fast LLM
        self.assertTrue((await gate.should_run_brain(body, is_private=True, directly_called=False, message_text="嗯", recent_lines=[])).go)
        self.assertTrue((await gate.should_run_brain(body, is_private=False, directly_called=True, message_text="嗯", recent_lines=[])).go)
        body.generate_slot.assert_not_awaited()

        # Pure filler skipped in 0ms
        d_fill = await gate.should_run_brain(body, is_private=False, directly_called=False, message_text="哈哈哈", recent_lines=[])
        self.assertFalse(d_fill.go)
        self.assertEqual(d_fill.via, "rule_filler")
        body.generate_slot.assert_not_awaited()

        # Uncalled group turn invokes lightweight fast model
        d_llm = await gate.should_run_brain(
            body, is_private=False, directly_called=False, message_text="明天我们去吃烤肉吧", recent_lines=["甲：明天去哪"], how="插话"
        )
        self.assertFalse(d_llm.go)
        self.assertEqual(d_llm.via, "llm_fast")
        body.generate_slot.assert_awaited_once()

    async def test_conditional_guard_and_caption_alignment(self):
        # Deterministic checks catch clear issues in 0ms
        self.assertTrue(guard.deterministic_check("明晚有空", "好的兄长大人，没问题", title="王家状学长", kind="群聊")[0])
        self.assertTrue(guard.deterministic_check("聊天气", "说说发好啦！", tool_receipts=[])[0])
        self.assertFalse(guard.deterministic_check(
            "发了说说", "说说发好啦！", tool_receipts=[{"name": "post_qzone", "verified": True}]
        )[0])
        self.assertTrue(guard.deterministic_check("聊天气", "（想了想）今天天气不错")[0])
        self.assertTrue(guard.deterministic_check("聊天气", "今天天气真好", recent_replies=["今天天气真好"])[0])

        # Low-risk turn bypasses LLM Guard completely
        llm_guard = AsyncMock(return_value=(False, "", True))
        out_low = await guard.evaluate_candidate(
            said="今天天气真好",
            draft="局面：闲聊\n她要表达的：反应：觉得天气不错",
            candidate="天气确实好舒服呢",
            title="兄长大人",
            kind="私聊",
            rich_ctx=["兄长大人：[图片：蓝天白云] 今天天气真好"],
            fallback_ctx=["兄长大人：今天天气真好"],
            plan={"要表达的": ["反应：觉得天气不错"]},
            llm_guard_fn=llm_guard,
            conditional=True,
        )
        self.assertFalse(out_low.blocked)
        self.assertFalse(out_low.used_llm)
        llm_guard.assert_not_awaited()

        # High-risk tool turn invokes LLM Guard WITH caption-aligned rich_ctx!
        out_high = await guard.evaluate_candidate(
            said="帮我查一下",
            draft="局面：查到了结果\n她要表达的：分享：查到明天晴天",
            candidate="佳树查到明天是晴天哦",
            title="兄长大人",
            kind="私聊",
            rich_ctx=["兄长大人：[图片：天气预报截图] 帮我查一下"],
            fallback_ctx=["兄长大人：帮我查一下"],
            tool_receipts=[{"name": "web_search", "verified": True}],
            llm_guard_fn=llm_guard,
            conditional=True,
        )
        self.assertFalse(out_high.blocked)
        self.assertTrue(out_high.used_llm)
        passed_ctx = llm_guard.await_args.args[4]
        self.assertIn("[图片：天气预报截图]", passed_ctx[0])

    def test_native_meme_library_and_inline_tag(self):
        mdir = self.tmp / "memes_root"
        pack = mdir / "packs" / "kaju_memes" / "memes" / "happy"
        pack.mkdir(parents=True)
        (pack / "smile.png").write_bytes(b"\x89PNG\r\n")
        (mdir / "registry.json").write_text(
            json.dumps({"installed_packs": [{"id": "kaju_memes", "enabled": True}]}), encoding="utf-8"
        )
        (mdir / "category_aliases.json").write_text(json.dumps({"joy": "happy"}), encoding="utf-8")
        (mdir / "packs" / "kaju_memes" / "manifest.json").write_text(
            json.dumps({"categories": {"happy": {"description": "开心高兴"}}}), encoding="utf-8"
        )

        text, cat = meme.extract_meme_intent("太棒啦！\n[表情:joy]")
        self.assertEqual(text, "太棒啦！")
        self.assertEqual(cat, "joy")

        lib = meme.MemeLibrary(mdir, cooldown_seconds=60.0, default_prob=1.0)
        self.assertEqual(lib.resolve_category("joy"), "happy")
        img = lib.pick_image("joy", "g100", now=1000.0)
        self.assertIsNotNone(img)
        self.assertEqual(img.name, "smile.png")
        # Cooldown blocks non-forced repeat within 60s, while force=True bypasses cooldown
        self.assertIsNone(lib.pick_image("joy", "g100", now=1010.0))
        self.assertIsNotNone(lib.pick_image("joy", "g100", force=True, now=1010.0))

    async def test_p3b_direct_private_policy_and_needs_brain_escalation(self):
        # Simple private chitchat is eligible; questions, tools, memory refs, ellipsis, groups are NOT
        ok_turn = TurnContext("qq", "p111", "qq:FriendMessage:111", "111", "晴川", "兄长大人", "早安呀佳树", True, True)
        self.assertTrue(DirectReplyPolicy.evaluate(ok_turn).eligible)

        for bad_text, is_priv, media in (
            ("帮我查一下明天天气", True, False),
            ("上次那本书你读完了吗", True, False),
            ("他呢", True, False),
            ("早安呀佳树", False, False),
            ("你看这个", True, True),
        ):
            t = TurnContext("qq", "p111", "u", "111", "晴川", "兄长大人", bad_text, is_priv, True, has_media=media)
            self.assertFalse(DirectReplyPolicy.evaluate(t).eligible, bad_text)

        # Active direct path succeeds without calling Brain
        brain_fn = AsyncMock(return_value=ConversationPlan(True, "早安", "早安", points=["反应：回早安"], emotion="开心"))
        replyer_fn = AsyncMock(return_value="兄长大人早安呀")
        orch = ConversationOrchestrator(
            body=SimpleNamespace(), brain_fn=brain_fn, replyer_fn=replyer_fn, enable_direct_private=True
        )
        res = await orch.handle_turn(ok_turn)
        self.assertTrue(res.sent)
        self.assertEqual(res.path, "direct_replyer")
        brain_fn.assert_not_awaited()

        # When Replyer returns [NEEDS_BRAIN], orchestrator seamlessly escalates to Brain!
        replyer_esc = AsyncMock(side_effect=["[NEEDS_BRAIN]", "佳树记起来啦，早安哦"])
        orch2 = ConversationOrchestrator(
            body=SimpleNamespace(), brain_fn=brain_fn, replyer_fn=replyer_esc, enable_direct_private=True
        )
        res2 = await orch2.handle_turn(ok_turn)
        self.assertTrue(res2.sent)
        self.assertTrue(res2.escalated_to_brain)
        self.assertEqual(res2.path, "direct_escalated")
        brain_fn.assert_awaited_once()

    async def test_compat_registry_and_single_bridge_plugin(self):
        logs = []
        log = SimpleNamespace(warning=logs.append, info=logs.append)
        reg = CompatRegistry(log=log)
        reg.register(CompatPatch("ok_patch", "x.y", "4.x", "test", "upstream", lambda: True, lambda: True))
        reg.register(CompatPatch("broken_patch", "missing.sym", "4.x", "test", "upstream", lambda: False, lambda: True))
        status = reg.install_all()
        self.assertTrue(status["ok_patch"]["installed"])
        self.assertTrue(status["broken_patch"]["degraded"])
        self.assertTrue(any("契约自检失败" in m for m in logs))

        bridge = KajuBridge(
            Context(),
            {
                "memory_db_path": str(self.tmp / "bridge_mem.db"),
                "ledger_path": str(self.tmp / "bridge_jobs.json"),
                "meme_dir": str(self.tmp / "empty_memes"),
            },
        )
        try:
            ev = AstrMessageEvent(sender="111", text="/佳树健康", admin=True)
            out = [x async for x in bridge.cmd_health(ev)]
            self.assertIn("kaju_mem.db: OK", str(out[0]))
        finally:
            await bridge.terminate()


if __name__ == "__main__":
    unittest.main()
