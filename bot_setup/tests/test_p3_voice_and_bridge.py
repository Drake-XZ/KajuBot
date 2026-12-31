"""P3 & P3b regression tests: voice pipeline simplification, 4-part prompts, prefix cache, bridge & compat."""

import asyncio
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

HERE = Path(__file__).resolve().parent
SETUP = HERE.parent
for _p in (SETUP, SETUP / "plugins", HERE / "stubs"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from astrbot.api.event import AstrMessageEvent, MessageChain  # noqa: E402
from astrbot.api.message_components import Plain, Record, Reply  # noqa: E402
from astrbot.api.provider import LLMResponse, ProviderRequest  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from group_peek.main import GroupPeek  # noqa: E402
from kaju_astr import AstrBody  # noqa: E402
from kaju_astr.compat import CompatPatch, CompatRegistry  # noqa: E402
from kaju_basics import prefix as stable_prefix  # noqa: E402
from kaju_core import parts  # noqa: E402
from kaju_core.conversation import (  # noqa: E402
    ConversationOrchestrator,
    ConversationPlan,
    DirectReplyPolicy,
    TurnContext,
)
from kaju_core.heart.mind import HeartMind  # noqa: E402
from kaju_core.mem import UnifiedMemoryStore  # noqa: E402
from kaju_core.mem.extractor import BatchExtractor  # noqa: E402
from kaju_core.mem.migrate import _mark_imported_prefix  # noqa: E402
from kaju_core.memory.mind import MemoryMind  # noqa: E402
from kaju_core.voice import brain, gate, guard, meme, prompts  # noqa: E402
from kaju_core.voice.mind import StyleMind  # noqa: E402
from kaju.main import KajuBridge  # noqa: E402


class TestP3VoiceAndPrompts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {"STUB_DATA": str(self.tmp), "KAJU_DATA": "", "KAJU_OWNER_QQ": "111111111"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_brain_inner_quotes(self):
        other = {"中文键": ['合法"引号"', "下一项", {"键": "值"}]}
        valid = json.dumps(other, ensure_ascii=False)
        self.assertEqual(brain.loads_obj(valid), other)
        for suffix in "）)】》；：…— ！,。":
            with self.subTest(suffix=suffix):
                raw = '{"局面":"左右写着"爱你"' + suffix + '回应",' + valid[1:]
                expected = f"左右写着“爱你”{suffix}回应"
                self.assertEqual(brain.loads_obj(raw), {"局面": expected, **other})
                self.assertEqual(brain.parse(raw)["局面"], expected)
        raw = '{"局面":"说了"OK"！写着"hello world"","背景":["结尾是"爱你""]}'
        self.assertEqual(brain.loads_obj(raw), {"局面": "说了“OK”！写着“hello world”", "背景": ["结尾是“爱你”"]})
        self.assertEqual(brain.parse('{"局面":"结尾是"爱你""\n}')["局面"], "结尾是“爱你”")

    async def test_unrelated_group_speakers_do_not_displace_previous_topic(self):
        peek = object.__new__(GroupPeek)
        peek._tz = None
        msg = {"sender": {"nickname": "小乙"}, "user_id": 2, "time": 20,
               "message": [{"type": "text", "data": {"text": "周一开会"}}]}
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"messages": [msg]}))
        speakers = set()
        args = (bot, {"id": "1", "name": "同学"}, "3", 10, 1, 0)
        self.assertFalse(await peek._history(*args, focus="abc", speakers=speakers))
        self.assertEqual(speakers, {"小乙"})
        plan = {"要表达的": ["回答：小乙说周一开会"], "背景": ["记忆：小甲参加 ABC"]}
        result, excluded = guard.focus_plan(plan, "abc", speakers, "小甲提过 ABC。小乙有组会。")
        self.assertEqual(result["要表达的"], plan["背景"])
        self.assertEqual(excluded, speakers)
        for p in ["答应：我会问小乙", "纠正：小乙不是当事人"]:
            mixed = {**plan, "要表达的": [*plan["要表达的"], p]}
            self.assertEqual(guard.focus_plan(mixed, "abc", speakers, "小甲参加 ABC"), (mixed, set()))
        msg["message"][0]["data"]["text"] = "ABC 明天开会"
        self.assertIn("小乙", await peek._history(*args, focus="abc"))

    async def test_media_snapshot(self):
        mind = object.__new__(StyleMind)
        mind._rewrite_on = lambda event: True
        mind._titles = lambda event: ("兄长大人", "")
        mind._sec = lambda key: {}
        hit = {"d": "2026-12-27", "t": "12:00", "u": "111111111", "x": ""}
        mind._tz = None
        mind.body = SimpleNamespace(find=lambda key: SimpleNamespace(diary=SimpleNamespace(recent=lambda *args: [hit])))
        mind._ctx_end = lambda recs, event: (0, hit)
        req = ProviderRequest()
        req.extra_user_content_parts = [SimpleNamespace(text=t) for t in (
            r"[Image Attachment: original path D:\private\cat.png]",
            "<system_reminder>\n[Video: 旧视频]\n</system_reminder>",
            "【长期记忆】\n[Voice: 旧语音]",
            "[Image in this message: 表情包。一只白色小猫抱着爱心]",
        )]
        for text, expected in [("", "[图片：表情包。一只白色小猫抱着爱心]"), ("看这个", "看这个")]:
            event = AstrMessageEvent(text=text)
            await mind.rewrite_snapshot(event, req)
            self.assertEqual(event.get_extra("_ks_rw_ctx")[-1], "兄长大人：" + expected)
            self.assertIn(expected, event.get_extra("_ks_rw_replyer")[-1])
            self.assertEqual(event.get_extra("_ks_rw_example_source")["text"], expected)
        req.extra_user_content_parts = [SimpleNamespace(text=t) for t in (
            "[File: 笔记.txt] 全文：不应进入摘要", "[Voice: 早安]", "[Video: " + "猫" * 200 + "]",
        )]
        event = AstrMessageEvent(text="  ")
        await mind.rewrite_snapshot(event, req)
        summary = event.get_extra("_ks_rw_example_source")["text"]
        self.assertTrue(summary.startswith("[文件：笔记.txt] [语音：早安] [视频：猫"))
        self.assertTrue(summary.endswith("]"))
        self.assertEqual(len(summary), 160)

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

        # Also catch model-invented [sticker:...] / [meme:...] / [emoji:...] tags without leaving blank lines
        t_st, c_st = meme.extract_meme_intent("好呀兄长大人，佳树这就发\n[sticker:affection]\n这次佳树有好好看分类标签呢")
        self.assertEqual(t_st, "好呀兄长大人，佳树这就发\n这次佳树有好好看分类标签呢")
        self.assertEqual(c_st, "affection")

        from kaju_basics.outgoing import strip_meme_tags
        from kaju_core.voice import replyer as voice_replyer

        self.assertEqual(
            strip_meme_tags("好呀兄长大人\n[sticker:affection]\n这就发"),
            "好呀兄长大人\n这就发",
        )
        self.assertIn("系统会自动附带", voice_replyer.plan_text({"局面": "要图", "要表达的": ["答应"], "表情包": "affection"}))
        self.assertIn("自动附带", brain.reference({"局面": "要图", "要表达的": ["答应"], "表情包": "affection"}))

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

    async def test_offline_meme_suggestion_roundtrip_and_frequency(self):
        turn = TurnContext("qq", "p7", "qq:FriendMessage:7", "7", "甲", "甲", "晚安", True, False)
        image = self.tmp / "packs/demo/memes/goodnight/moon.png"
        image.parent.mkdir(parents=True)
        image.touch()
        lib = meme.MemeLibrary(self.tmp, default_prob=0, cooldown_seconds=0)
        for suggestion, explicit, probability, expected in (
            ("goodnight", "", 0, ""), ("goodnight", "", 1, "goodnight"),
            ("无", "", 1, ""), ("无", "goodnight", 0, "goodnight"),
        ):
            with self.subTest(suggestion=suggestion, explicit=explicit, probability=probability):
                lib.default_prob = probability
                plan = ConversationPlan.from_legacy_dict({"局面": "晚安", "要表达的": ["道晚安"],
                                                          "建议配图": suggestion, "表情包": explicit})
                legacy = plan.to_legacy_dict()
                self.assertEqual(legacy["建议配图"], suggestion)
                self.assertEqual(legacy.get("表情包", ""), explicit)
                orch = ConversationOrchestrator(body=SimpleNamespace(), brain_fn=AsyncMock(return_value=plan),
                                                replyer_fn=AsyncMock(return_value="好梦呀"), meme_lib=lib)
                result = await orch.handle_turn(turn)
                self.assertTrue(result.sent)
                self.assertEqual(result.meme_category, expected)
                self.assertEqual(result.meme_file, str(image) if expected else "")

    def _offline_bridge(self, filename="bridge.db"):
        bridge = KajuBridge(Context(), {
            "memory_db_path": str(self.tmp / filename),
            "meme_dir": str(self.tmp / "empty_memes"),
            "enable_background_extract": False,
        })
        self.addAsyncCleanup(bridge.terminate)
        bridge.container.retriever.embed = None
        return bridge

    async def test_segment_receipts_drive_raw_capture_and_recall_credit(self):
        bridge = self._offline_bridge()
        store = bridge.container.memory_store
        for i, (effects, delivered) in enumerate((
            ([None, None], ["orchard", "lantern"]),
            ([None, OSError()], ["orchard"]),
            ([None, asyncio.CancelledError()], ["orchard"]),
            ([OSError()], []),
            ([asyncio.CancelledError()], []),
        )):
            with self.subTest(case=i):
                event = AstrMessageEvent(sender="7", group="1", text="说了什么")
                event.message_obj.message_id = str(i)
                before = store.raw.count()
                await bridge.capture_incoming(event)
                replay = AstrMessageEvent(sender="7", group="1", text=event.message_str)
                replay.message_obj.message_id = event.message_obj.message_id
                await bridge.capture_incoming(replay)
                self.assertEqual(replay.get_extra("kaju_raw_id"), event.get_extra("kaju_raw_id"))
                await bridge.capture_reply(event, LLMResponse("draft"))
                self.assertEqual(store.raw.count(), before + 1)
                ids = {word: f"{i}:{word}" for word in ("orchard", "lantern")}
                for word, mid in ids.items():
                    store.memories.upsert(mem_id=mid, kind="summary", chat_id="g1",
                                          privacy_scope="group", content=word)
                event.set_extra("kaju_mem_hits", list(ids.values()))
                event.set_result(MessageChain(list(ids)))
                send = event.send = AsyncMock(side_effect=effects)
                await bridge.track_delivery(event)
                await bridge.track_delivery(event)
                for word, effect in zip(ids, effects):
                    segment = MessageChain([Plain(word)])
                    if effect is None:
                        await event.send(segment)
                    else:
                        with self.assertRaises(type(effect)):
                            await event.send(segment)
                await bridge.credit_recalled(event)
                await bridge.credit_recalled(event)
                self.assertIs(event.send, send)
                self.assertEqual(send.await_count, len(effects))
                self.assertEqual(event.get_extra("kaju_sent_text"), "\n".join(delivered))
                rows = store.raw.since_id(event.get_extra("kaju_raw_id"))
                expected = [("assistant", "\n".join(delivered))] if delivered else []
                self.assertEqual([(r["role"], r["content"]) for r in rows], expected)
                for word, mid in ids.items():
                    self.assertEqual(store.memories.get(mid)["uses"], int(word in delivered))

    async def test_cancelled_turn_does_not_capture_candidate(self):
        bridge = self._offline_bridge()
        store = bridge.container.memory_store
        for reason in ("stopped", "undone", "unsent"):
            event = AstrMessageEvent(text="问候")
            await bridge.capture_incoming(event)
            await bridge.capture_reply(event, LLMResponse("draft"))
            event.set_result(MessageChain(["unsent"]))
            if reason == "stopped":
                event.stop_event()
            elif reason == "undone":
                event.set_extra("_chime_undone", True)
            await bridge.track_delivery(event)
            await bridge.credit_recalled(event)
        self.assertEqual([r["role"] for r in store.raw.since_id(0)], ["user"] * 3)

    async def test_forwarded_replies_keep_only_own_unquoted_text(self):
        class Node(SimpleNamespace):
            pass

        bridge = self._offline_bridge()
        event = AstrMessageEvent(sender="7", group="1", text="问题")
        await bridge.capture_incoming(event)
        await bridge.capture_reply(event, LLMResponse("draft"))
        quote = Reply(sender_id="7")
        quote.text = "引用"
        chain = MessageChain([
            Node(uin="7", content=[Plain("他人的原话")]),
            Node(uin=event.get_self_id(), content=[quote, Plain("实际回复")]),
        ])
        await bridge.track_delivery(event)
        await event.send(chain)
        await bridge.credit_recalled(event)
        rows = bridge.container.memory_store.raw.since_id(0)
        self.assertEqual([r["content"] for r in rows], ["问题", "实际回复"])

    async def test_voice_caption_once_per_event_without_message_id(self):
        bridge = self._offline_bridge()
        for with_plain in (False, True):
            event = AstrMessageEvent(text="再说一次")
            await bridge.capture_incoming(event)
            await bridge.capture_incoming(event)
            voice = Record()
            voice.text = "明天见"
            await bridge.capture_reply(event, LLMResponse("draft"))
            await bridge.track_delivery(event)
            await event.send(MessageChain([voice]))
            if with_plain:
                await event.send(MessageChain([Plain(voice.text)]))
            await bridge.credit_recalled(event)
            await bridge.credit_recalled(event)
        rows = bridge.container.memory_store.raw.since_id(0)
        self.assertEqual([r["content"] for r in rows], ["再说一次", "明天见"] * 2)

    async def test_migration_skips_only_a_contiguous_imported_prefix(self):
        store = self._offline_bridge().container.memory_store
        task = BatchExtractor.TASK_MAIN
        for key in ("mx:old", "life:old", "in:qq:g1:current", "life:later"):
            store.raw.append(chat_id="g1", scope="group", content=key, ts=1, source_key=key)
        _mark_imported_prefix(store)
        boundary, _ = store.ops.get_watermark(task)
        self.assertEqual([r["content"] for r in store.raw.since_id(boundary)], ["in:qq:g1:current", "life:later"])
        cursor = {"pending_ids": [1]}
        store.ops.set_watermark(task, 0, cursor)
        _mark_imported_prefix(store)
        self.assertEqual(store.ops.get_watermark(task), (0, cursor))

    async def test_restart_preserves_live_messages_without_source_keys(self):
        with closing(UnifiedMemoryStore(self.tmp / "bridge.db")) as store:
            store.memories.upsert(mem_id="existing", kind="summary", chat_id="g1",
                                  privacy_scope="group", content="existing")
            for key in (None, "life:later"):
                store.raw.append(chat_id="g1", scope="group", content=key or "live", ts=1, source_key=key)
            _mark_imported_prefix(store)
        bridge = self._offline_bridge()
        store = bridge.container.memory_store
        self.assertEqual(store.ops.get_watermark(BatchExtractor.TASK_MAIN), (0, {}))
        with patch("kaju_core.mem.extractor.generate_slot", new=AsyncMock(return_value='{"importance":0}')) as slot:
            result = await bridge.run_maintenance_once()
        self.assertEqual(result["extracted"]["processed"], 2)
        self.assertIn('"live"', slot.await_args.args[2])

    async def test_extraction_error_does_not_prevent_vector_backfill(self):
        bridge = self._offline_bridge()
        store = bridge.container.memory_store
        store.memories.upsert(mem_id="orphan", kind="summary", chat_id="g1", privacy_scope="group", content="index me")
        embed = SimpleNamespace(model="stub", embed_many=AsyncMock(return_value=[[1.0, 0.0]]))
        bridge.container.retriever.embed = embed
        with (patch("kaju.main.BatchExtractor.run_once", side_effect=RuntimeError("offline")),
              patch.object(bridge.body.log, "warning")):
            result = await bridge.run_maintenance_once()
        self.assertEqual(result["extracted"], {"error": "RuntimeError"})
        self.assertEqual(result["indexed"]["memory"], 1)
        self.assertEqual(store.index.vector_count(), 1)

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

        bridge = self._offline_bridge()
        ev = AstrMessageEvent(sender="111111111", text="/佳树健康", admin=True)
        out = [x async for x in bridge.cmd_health(ev)]
        self.assertIn("kaju_mem.db: OK", str(out[0]))
        self.assertIn("旧版 memorix: 已退役", str(out[0]))

    async def test_automatic_recall_needs_support_but_explicit_search_keeps_evidence(self):
        bridge = self._offline_bridge()
        target = dict(id="old", kind="summary", chat_id="g1", content="同学去年买了 Studio 年卡",
                      event_ts=1, status="active", rerank_score=0.76)
        unrelated = dict(target, id="weak", kind="person_fact", content="同学喜欢壁球",
                         rerank_score=None, vec_score=0.56, owner_qq="7")
        search = AsyncMock(return_value={"hits": [target, unrelated], "degraded_rerank": True})
        with patch.object(bridge.container.retriever, "search_memories", search):
            for message, ids in (("Studio 今天修复了闪退", []), ("同学买的 Studio 年卡", ["old"])):
                ev = AstrMessageEvent(sender="7", group="1", text=message)
                req = ProviderRequest(system_prompt="static")
                await bridge.inject_memories(ev, req)
                self.assertEqual(ev.get_extra("kaju_mem_hits") or [], ids)
                self.assertEqual(len(req.extra_user_content_parts), len(ids))
                self.assertEqual(req.system_prompt, "static")
            # 新生成的摘要也可能引用刚才那次跑题，不能因时间新就直接拿来再讲。
            fresh = dict(target, event_ts=dt.datetime.now().timestamp(), rerank_score=0.49)
            self.assertEqual(bridge._automatic_hits("Studio 今天闪退", [fresh]), [])
            self.assertEqual(bridge._automatic_hits("Studio", [target]), [])
            meme = dict(target, content="有人教过接梗“西瓜西瓜，开门吧”")
            self.assertEqual(bridge._automatic_hits("西瓜西瓜！", [meme]), [meme])
            self.assertEqual(bridge._automatic_hits("Studio 年卡", [fresh]), [fresh])
            search.return_value = {"hits": [target]}
            ev = AstrMessageEvent(sender="7", group="1", text="还记得谁买过 Studio 吗")
            await bridge.inject_memories(ev, ProviderRequest())
            self.assertEqual(ev.get_extra("kaju_mem_hits"), ["old"])
            self.assertIn("年卡", await bridge.search_memory(ev, "Studio"))

    async def test_short_followup_uses_own_topic_even_if_not_echoed(self):
        bridge = self._offline_bridge()
        last = "西瓜西瓜，开门吧"
        store = bridge.container.memory_store
        for role, sender, text, ts in (("user", "7", last, 100), ("assistant", "bot", "然后呢", 101)):
            store.raw.append(chat_id="g1", platform="qq", scope="group", sender_id=sender,
                             sender_name=sender, role=role, content=text, ts=ts)
        ask = "之前在群聊里有别人教过你吗"
        search = AsyncMock(return_value={"hits": []})
        with patch.object(bridge.container.retriever, "search_memories", search):
            for sender, group, ts, text, follows in (
                ("7", "1", 120, ask, True), ("7", "1", 120, "谁教的？", True),
                ("8", "1", 120, ask, False), ("7", "2", 120, ask, False),
                ("7", "1", 700, ask, False), ("7", "1", 120, "谁教你滑板的", False),
            ):
                ev = AstrMessageEvent(sender=sender, group=group, text=text)
                ev.created_at = ts
                await bridge.inject_memories(ev, ProviderRequest(contexts=[{"role": "assistant", "content": "然后呢"}]))
                self.assertEqual(search.await_args.args[0], f"{last} {text}" if follows else text)

    async def test_retired_imports_do_not_reappear_through_legacy_hooks(self):
        bridge = self._offline_bridge()
        store = bridge.container.memory_store
        ev = AstrMessageEvent(sender="7", group="1", text="聚会")
        mind = object.__new__(MemoryMind)
        mind.config = {}
        mind._today = lambda _: dt.date.today()
        base = dict(qq="7", chat="g1", id="x", created=1, g=2, expires_at=None)
        mind._state = {"keepsakes": [dict(base, memory="旧记录"), dict(base, id="y", memory="新记录")],
                       "loops": [dict(base, what="聚会", status="open", kw=["聚会"])]}
        store.memories.upsert(mem_id="ks:x", kind="keepsake", chat_id="g1", owner_qq="7",
                              privacy_scope="group", content="旧记录")
        store.ops.upsert_loop(loop_id="loop:x", chat_id="g1", person_id="7", what="聚会",
                              privacy_scope="group", status="closed")
        store.memories.forget("ks:x")
        self.assertEqual([r["id"] for r in mind.keepsakes_for(ev)], ["y"])
        self.assertFalse(mind.loops_for(ev))
        self.assertFalse(mind.loops_for(AstrMessageEvent(sender="7", text="聚会")))

    async def test_kaju_bridge_live_memory_tools_isolation_and_heart_ingest(self):
        ctx = Context()
        db_path = self.tmp / "live_cutover.db"
        bridge = KajuBridge(
            ctx,
            {
                "memory_db_path": str(db_path),

                "meme_dir": str(self.tmp / "empty_memes"),
                "enable_background_extract": False,
            },
        )
        # Keep retrieval/ingest offline and deterministic without real HTTP calls
        bridge.container.retriever.embed = None
        try:
            owner_ev = AstrMessageEvent(sender="111111111", text="我最喜欢草莓奶油蛋糕")
            other_ev = AstrMessageEvent(sender="222222222", text="草莓奶油蛋糕")
            group_ev = AstrMessageEvent(sender="111111111", group="90001", text="草莓奶油蛋糕")

            # 1. ingest_text writes strictly to caller's scope & enforces subjective isolation
            await bridge.capture_incoming(owner_ev)
            rec = await bridge.ingest_text(owner_ev, "最喜欢草莓奶油蛋糕", kind="person_fact", importance=3)
            self.assertIn("private_owner", rec)
            self.assertIn("person_fact", rec)
            self.assertEqual(await bridge.ingest_text(owner_ev, "最喜欢草莓奶油蛋糕", kind="person_fact"), rec)
            other = await bridge.ingest_text(owner_ev, "别人喜欢曲奇", kind="person_fact")
            self.assertNotIn("person_fact", other)

            subj_rec = await bridge.ingest_text(owner_ev, "【佳树心里】今天很开心", kind="person_fact")
            self.assertIn("inner_voice", subj_rec)

            # 2. search_memory returns hit to owner private chat, NEVER leaks to group or other private chat!
            hit_owner = await bridge.search_memory(owner_ev, "草莓奶油蛋糕")
            self.assertIn("草莓奶油蛋糕", hit_owner)
            self.assertEqual(await bridge.search_memory(group_ev, "草莓奶油蛋糕"), "未找到与该查询相关的长期记忆。")
            self.assertEqual(await bridge.search_memory(other_ev, "草莓奶油蛋糕"), "未找到与该查询相关的长期记忆。")

            # 3. on_llm_request injects temp <system_reminder> block, preserving static system_prompt!
            req = ProviderRequest(system_prompt="STATIC_SYSTEM", prompt="草莓奶油蛋糕")
            await bridge.inject_memories(owner_ev, req)
            self.assertEqual(req.system_prompt, "STATIC_SYSTEM")
            self.assertEqual(len(req.extra_user_content_parts), 1)
            self.assertTrue(req.extra_user_content_parts[0]._no_save)
            self.assertIn("【长期记忆】", req.extra_user_content_parts[0].text)
            self.assertIn("草莓奶油蛋糕", req.extra_user_content_parts[0].text)

            store = bridge.container.memory_store
            mid = owner_ev.get_extra("kaju_mem_hits")[0]
            owner_ev.set_result(SimpleNamespace(chain=["草莓奶油蛋糕"]))
            await bridge.credit_recalled(owner_ev)
            self.assertEqual(store.memories.get(mid)["uses"], 0)
            check = AstrMessageEvent(sender=owner_ev.get_sender_id(), text="谁最喜欢草莓奶油蛋糕？")
            await bridge.search_memory(check, check.message_str)
            self.assertIn("草莓奶油蛋糕", check.get_extra("kaju_memory_check"))
            self.assertNotIn("心里话", check.get_extra("kaju_memory_check"))
            check.set_extra("kaju_mem_hits", [mid])
            check.message_str = "喜欢什么？"
            check.set_result(SimpleNamespace(chain=[SimpleNamespace(text="草莓奶油蛋糕")]))
            await bridge.credit_recalled(check)
            await bridge.credit_recalled(check)
            self.assertEqual(store.memories.get(mid)["uses"], 1)

            empty = AstrMessageEvent(text="")
            header = "[发言人：测试，QQ 111111111] "
            media = ProviderRequest(prompt=header)
            caption = SimpleNamespace(text="[Image in this message: 表情包。小猫]")
            media.extra_user_content_parts.append(caption)
            with patch.object(bridge.container.retriever, "search_memories", new=AsyncMock(return_value={})) as search:
                await bridge.inject_memories(empty, media)
                search.assert_not_awaited()
                self.assertEqual(media.extra_user_content_parts, [caption])
                media.prompt += "<system_reminder>\n旧记录\n</system_reminder> [Image Attachment: original path D:/cat.jpg]"
                await bridge.inject_memories(empty, media)
                search.assert_not_awaited()
                media.prompt += " 草莓奶油蛋糕"
                await bridge.inject_memories(empty, media)
                search.assert_awaited_once()
                self.assertEqual(search.await_args.args[0], "草莓奶油蛋糕")

            # Double-injection guard: if legacy memorix is still active, KajuBridge skips injection
            ctx.stars = [SimpleNamespace(name="astrbot_plugin_memorix", star_cls=object(), activated=True)]
            req_skip = ProviderRequest(system_prompt="STATIC_SYSTEM", prompt="草莓奶油蛋糕")
            await bridge.inject_memories(owner_ev, req_skip)
            self.assertEqual(req_skip.extra_user_content_parts, [])
            ctx.stars = []

            # A model result is not a delivery. Startup must not skip live rows.
            await bridge.capture_reply(owner_ev, LLMResponse("记好啦兄长大人"))
            self.assertEqual(store.raw.count(), 1)
            owner_ev.set_result(SimpleNamespace(chain=["final text"]))
            await bridge.credit_recalled(owner_ev)
            await bridge.credit_recalled(owner_ev)
            self.assertEqual(store.raw.count(), 2)
            self.assertEqual(store.raw.since_id(1)[0]["content"], "final text")
            self.assertEqual(store.ops.get_watermark("batch_extract")[0], 0)

            reminder = AstrMessageEvent(sender=owner_ev.get_sender_id(), text="明天提醒我交电费")
            await bridge.capture_incoming(reminder)
            await bridge.ingest_text(reminder, "明天提醒交电费", kind="keepsake")
            await bridge.ingest_text(reminder, "办理健身卡", kind="keepsake")
            records = store.db._conn.execute("SELECT id FROM memories WHERE kind='keepsake' AND status='active'").fetchall()
            self.assertEqual(len(records), 1)
            record = store.memories.get(records[0][0])
            self.assertEqual(record["evidence"][0]["msg_ids"], [reminder.get_extra("kaju_raw_id")])
            self.assertGreater(record["meta"]["expires_at"], record["event_ts"])
            self.assertLess(record["meta"]["expires_at"] - record["event_ts"], 4 * 86400)

            # 5. HeartMind routes inner_voice directly to KajuBridge without legacy memorix!
            heart = HeartMind(AstrBody(ctx, SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, debug=lambda *a: None)), {"inner": {"store_memorix": True}})
            try:
                self.assertTrue(heart._memorix_ready())
                entry = {
                    "t": 1700000100.0,
                    "t0": 1700000000.0,
                    "t1": 1700000090.0,
                    "chat": "p111111111",
                    "group": "",
                    "n": 2,
                    "text": "【佳树心里】刚才兄长大人夸了我，心里暖暖的",
                    "emos": ["开心"],
                }
                status, mid, reason = await heart._ingest_detail(entry)
                self.assertEqual(status, "stored")
                self.assertTrue(mid.startswith("inner_"))
                self.assertEqual(reason, "")
                # Idempotent retry returns duplicate instead of duplicating row
                status2, mid2, _ = await heart._ingest_detail(entry)
                self.assertEqual(status2, "duplicate")
                self.assertEqual(mid2, mid)
                # Verify stored as subjective inner_voice searchable in owner private chat only
                inner_hit = await bridge.search_memory(owner_ev, "暖暖的")
                self.assertIn("心里话", inner_hit)
                self.assertEqual(await bridge.search_memory(group_ev, "暖暖的"), "未找到与该查询相关的长期记忆。")
            finally:
                await heart.terminate()
        finally:
            await bridge.terminate()
            self.assertIsNone(parts.get("kaju_bridge"))


if __name__ == "__main__":
    unittest.main()
