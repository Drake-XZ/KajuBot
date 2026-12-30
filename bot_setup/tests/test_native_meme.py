"""Offline checks for native sticker selection, the outgoing chain and the diary."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "stubs"), str(HERE.parent / "plugins"), str(HERE.parent)]

from astrbot.api.event import AstrMessageEvent, MessageChain  # noqa: E402
from astrbot.api.message_components import Image  # noqa: E402
from astrbot.api.provider import LLMResponse, ProviderRequest  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from kaju_astr.delivery import finish_delivery, observe_delivery  # noqa: E402
from kaju_core import parts  # noqa: E402
from kaju_core.life.diary import Diary  # noqa: E402
from kaju_core.voice import brain, emoji, meme, replyer  # noqa: E402
from kaju_core.voice.meme import MemeLibrary  # noqa: E402
from kaju_life.main import KajuLife  # noqa: E402
from kaju_style.main import KajuStyle  # noqa: E402
from smart_chime_in.main import SmartChimeIn  # noqa: E402


class NativeMemeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for category in ("happy", "proud", "shy"):
            folder = root / "packs" / "demo" / "memes" / category
            folder.mkdir(parents=True)
            for i in range(2):
                (folder / f"{i}.png").touch()
        self.style = object.__new__(KajuStyle)
        self.style.config = {"rewrite": {"emoji": "replyer"}}
        self.style.log = Mock()
        self.style._rec = Mock()
        self.lib = self.style._native_memes = MemeLibrary(root, default_prob=1)

    async def test_specific_stickers_are_explicit_and_can_be_owner_private(self):
        pack = self.lib.root / "packs" / "demo"
        specific = pack / "specific"
        specific.mkdir()
        for name in ("K001", "K002", "K003", "happy"):
            (specific / f"{name}.png").touch()
        manifest = {"specific": {
            "K001": {"description": "private", "owner_private": True},
            "K002": {"description": "joke"},
            "happy": {"description": "collision"},
        }}
        (pack / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        self.assertEqual(self.lib.specific_categories(), {"K001": "private", "K002": "joke"})
        self.assertNotIn("K003", self.lib.categories())
        self.assertNotEqual(self.lib.pick_image("happy", "groom", force=True).parent, specific)
        self.assertIsNone(self.lib.pick_image("K002", "gother"))
        self.assertEqual(self.lib.pick_image("K002", "gother", force=True), specific / "K002.png")
        for owner, sender, group, allowed in (
            ("me", "me", "room", False), ("me", "other", "", False),
            ("", "me", "", False), ("me", "me", "", True),
        ):
            event = AstrMessageEvent(sender=sender, group=group)
            with patch("kaju_core.people.owner", return_value=owner):
                text = await self.style._pick_emoji(event, "ok [表情:K001]", {}, [])
            self.assertEqual(text, "ok")
            expected = str(specific / "K001.png") if allowed else None
            self.assertEqual(event.get_extra("_ks_meme_file"), expected)
            self.assertEqual(event.get_extra("found_emotions"), [])

    def test_disabled_pack_cannot_be_reactivated_by_stale_default_rule(self):
        root = self.lib.root
        self.assertIn("happy", self.lib.categories())
        rules = {"rules": [{"scope": "default", "pack_ids": ["demo"]}]}
        (root / "selection_rules.json").write_text(json.dumps(rules), encoding="utf-8")
        registry = {"installed_packs": [{"id": "demo", "enabled": False}]}
        (root / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        self.assertEqual(self.lib.categories(), {})
        self.assertIsNone(self.lib.pick_image("happy", "groom", force=True))

    async def test_specific_ids_extend_only_the_native_replyer_catalog(self):
        self.style._tz = timezone(timedelta(hours=8))
        self.style._rewrite_on = Mock(return_value=True)
        block = f"{emoji.START}\n[可用分类：分类键 - 用途]\nhappy - 开心\n{emoji.END}"
        for mode in ("separate", "replyer"):
            self.style.config["rewrite"]["emoji"] = mode
            req = ProviderRequest(system_prompt=block, prompt="你好")
            with patch.object(self.lib, "specific_categories", return_value={"K001": "熟人玩笑"}):
                await self.style.brain_request(AstrMessageEvent(), req)
            self.assertNotIn(emoji.START, req.system_prompt)
            self.assertIn("happy - 开心", req.system_prompt)
            self.assertEqual("K001 - 熟人玩笑" in req.system_prompt, mode == "replyer")
            self.assertEqual("建议配图" in req.system_prompt, mode == "replyer")

    async def test_suggestion_goes_through_probability_and_cooldown(self):
        raw = {"局面": "睡前", "要表达的": ["休息"], "情绪": "平静", "建议配图": "shy"}
        plan = brain.parse(json.dumps(raw, ensure_ascii=False))
        self.assertNotIn("表情包", plan)
        self.assertEqual(plan["建议配图"], "shy")

        async def pick():
            event = AstrMessageEvent(sender="guest")
            await self.style._pick_emoji(event, "收到", plan, [])
            event.set_result(MessageChain().message("收到"))
            await self.style.add_at(event)
            await self.style.confirm_sent(event)
            return event.get_extra("_ks_meme_label")

        self.lib.default_prob = 0
        with patch.object(self.lib._rng, "random", return_value=0.0):
            self.assertIsNone(await pick())
        self.lib.default_prob = 1
        self.assertEqual(await pick(), "shy")
        self.assertIsNone(await pick())
        plan["表情包"] = "proud"
        self.assertEqual(await pick(), "proud")

    async def test_inline_tag_does_not_override_a_planned_reply(self):
        self.lib.cooldown_seconds = 0
        self.style.config["rewrite"].update(guard=False, routine="off")
        self.style._write = AsyncMock(return_value="收到\n[表情:happy]")
        for percent, fields, expected in (
            (0, {}, None),
            (100, {}, "happy"),
            (0, {"建议配图": "shy"}, None),
            (100, {"建议配图": "无"}, None),
            (100, {"建议配图": "&&shy&&"}, "shy"),
            (0, {"表情包": "&&proud&&", "建议配图": "无"}, "proud"),
        ):
            with self.subTest(percent=percent, fields=fields):
                self.lib.default_prob = percent / 100
                event = AstrMessageEvent()
                event.set_extra("_ks_brain", True)
                event.set_extra("_ks_rw_ctx", ["你好"])
                resp = LLMResponse(json.dumps({"局面": "问候", **fields}, ensure_ascii=False))
                await self.style._rewrite_with_selection(event, resp, replyer.SelectionState(), [], 8)
                self.assertEqual(resp.completion_text, "收到")
                self.assertEqual(event.get_extra("_ks_meme_label"), expected)
                self.style._finish_meme(event)

    async def test_comfort_and_skip(self):
        folder = self.lib.root / "packs" / "demo" / "memes" / "comfort"
        folder.mkdir()
        (folder / "hug.png").touch()
        for n, feeling in enumerate(("心疼对方，想陪着他", "有点担心她，想听她说说", "想安慰他")):
            event = AstrMessageEvent(sender=f"guest{n}")
            await self.style._pick_emoji(event, "慢慢说", {"情绪": feeling}, [])
            self.assertEqual(event.get_extra("_ks_meme_label"), "comfort")
        for feeling in ("不想安慰他", "担心他不开心", "被安慰到了", "希望他心疼我", "假装心疼他"):
            self.assertEqual(meme.reaction_category(feeling), "")
        for suggestion in ("无", "missing", "K999"):
            event = AstrMessageEvent(sender=suggestion)
            await self.style._pick_emoji(event, "嗯", {"情绪": "开心", "建议配图": suggestion}, [])
            self.assertIsNone(event.get_extra("_ks_meme_file"))

    def test_panel_setting_round_trip_in_running_library(self):
        folder = self.lib.root / "self" / "meme_manager"
        category = folder / "packs" / "test" / "memes" / "happy"
        category.mkdir(parents=True)
        (category / "ok.png").touch()
        selector = MemeLibrary(folder, cooldown_seconds=0)

        def cli(*args, valid=True):
            proc = subprocess.run(
                [sys.executable, "-B", "-I", str(HERE.parent / "tools" / "meme_frequency.py"), *args],
                env={**os.environ, "KAJU_DATA": str(self.lib.root)}, capture_output=True,
                encoding="utf-8", timeout=15,
            )
            self.assertEqual(proc.returncode == 0, valid, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertIs(data["ok"], valid)
            return data.get("percent")

        self.assertEqual(cli("get"), 35)
        self.assertEqual(cli("set", "0"), 0)
        with patch.object(selector._rng, "random", return_value=0.0):
            self.assertIsNone(selector.pick_image("happy", "pguest"))
            self.assertIsNotNone(selector.pick_image("happy", "pguest", force=True))
        self.assertEqual(cli("set", "73"), 73)
        for invalid in ("-1", "101", "0.5", "abc"):
            cli("set", invalid, valid=False)
        self.assertEqual(cli("get"), 73)
        with patch.object(selector._rng, "random", side_effect=[0.729, 0.73, 0.999]):
            self.assertIsNotNone(selector.pick_image("happy", "pguest"))
            self.assertIsNone(selector.pick_image("happy", "pguest"))
            self.assertEqual(cli("set", "100"), 100)
            self.assertIsNotNone(selector.pick_image("happy", "pguest"))

    async def test_auto_is_per_chat_and_uses_existing_selection_limits(self):
        async def pick(group):
            event = AstrMessageEvent(group=group)
            text = await self.style._pick_emoji(event, "ok", {"情绪": "开心又有点小得意"}, [])
            self.assertEqual(text, "ok")
            selected = event.get_extra("_ks_meme_file")
            event.set_result(MessageChain().message(text))
            await self.style.add_at(event)
            await self.style.confirm_sent(event)
            return selected

        first = await pick("a")
        self.assertIsNotNone(first)
        self.assertEqual(Path(first).parent.name, "proud")
        self.assertIsNone(await pick("a"))
        self.assertTrue(await pick("b"))
        self.lib.cooldown_seconds = 0
        self.assertNotEqual(first, await pick("a"))
        self.lib.default_prob = 0
        self.assertIsNone(await pick("c"))

    async def test_no_inference_from_dialogue_or_ambiguous_mood(self):
        for emotion in ("", "平静", "好奇", "不太开心", "想让他开心", "担心他不开心", "有点失落但也开心"):
            event = AstrMessageEvent()
            await self.style._pick_emoji(event, "开心", {"情绪": emotion, "底色": "开心"}, ["得意"])
            self.assertIsNone(event.get_extra("_ks_meme_file"), emotion)
        self.style._rec.note.assert_not_called()

    async def test_auto_diary_requires_attachment_and_after_send(self):
        life = object.__new__(KajuLife)
        life.config = {"daily": {"enable": False}}
        life.diary = object.__new__(Diary)
        self.lib.cooldown_seconds = 0
        for group in ("", "room"):
            for attach in (False, True):
                with self.subTest(group=group, attach=attach):
                    rows = []
                    life.diary._append_log = rows.append
                    event = AstrMessageEvent(sender="me", group=group)
                    text = await self.style._pick_emoji(event, "ok", {"情绪": "开心"}, [])
                    self.assertTrue(event.get_extra("_ks_meme_file"))
                    await life.log_reply(event, LLMResponse(text))
                    event.set_result(MessageChain().message(text))
                    with patch.object(Image, "fromFileSystem", Image.fromFileSystem if attach else None):
                        await self.style.add_at(event)
                    self.assertEqual(rows, [])
                    await self.style.confirm_sent(event)
                    await life.log_group_reply(event)
                    await life.log_group_reply(event)
                    chat = "groom" if group else "pme"
                    self.assertEqual([(r["c"], r["x"]) for r in rows],
                                     [(chat, "ok")] + ([(chat, "[表情包：happy]")] if attach else []))

    def test_bridge_replacement_and_fallback(self):
        bridge = SimpleNamespace(memes=MemeLibrary(self.lib.root))
        with patch.object(parts, "get", return_value=bridge) as lookup:
            self.assertIs(self.style._meme_lib(), bridge.memes)
            lookup.assert_called_once_with("kaju_bridge")
            bridge.memes = MemeLibrary(self.lib.root)
            self.assertIs(self.style._meme_lib(), bridge.memes)
        self.assertIs(self.style._meme_lib(), self.lib)

    def test_reservations_only_commit_their_own_receipt(self):
        first = self.lib.reserve_image("happy", "gtest", now=100)
        self.assertIsNone(self.lib.reserve_image("happy", "gtest", now=101))
        forced = self.lib.reserve_image("happy", "gtest", now=102, force=True)
        self.assertNotEqual(first.image, forced.image)
        first.finish(False)
        self.assertIsNone(self.lib.reserve_image("happy", "gtest", now=103))
        self.assertFalse(self.lib._recent)
        forced.finish(True, now=110)
        first.finish(True, now=113)
        forced.finish(True, now=117)
        self.assertEqual(list(self.lib._recent["gtest"]), [str(forced.image)])
        self.assertIsNone(self.lib.reserve_image("happy", "gtest", now=154))
        stale = self.lib.reserve_image("happy", "gtest", now=155)
        self.assertEqual(stale.image, first.image)
        fresh = self.lib.reserve_image("happy", "gtest", now=216)
        stale.finish(True, now=217)
        fresh.finish(False)
        self.assertIsNotNone(self.lib.reserve_image("happy", "gtest", now=218))

    async def test_cancel_or_partial_delivery_releases_pending_image(self):
        plugin = SmartChimeIn(Context())
        for mode in ("hush", "obsolete", "missing", "partial", "stopped", "confirmed"):
            with self.subTest(mode=mode):
                event = AstrMessageEvent(group="room")
                event.set_extra("_chime_in", True)
                await self.style._pick_emoji(event, "ok", {"建议配图": "happy"}, [])
                self.assertTrue(event.get_extra("_ks_meme_file"))
                event.set_result(MessageChain().message("ok"))
                if mode == "hush":
                    self.style._hush(event, LLMResponse("ok"))
                elif mode == "obsolete":
                    event.set_extra("_chime_obsolete", lambda: True)
                    await plugin.mark_reply_start(event)
                else:
                    if mode != "missing":
                        await self.style.add_at(event)
                    if mode == "stopped":
                        event.stop_event()
                    if mode in ("partial", "confirmed"):
                        chain = event.get_result().chain
                        event.send = AsyncMock(side_effect=[None, OSError() if mode == "partial" else None])
                        observe_delivery(event)
                        await event.send(MessageChain(chain[:1]))
                        if mode == "partial":
                            with self.assertRaises(OSError):
                                await event.send(MessageChain(chain[1:]))
                        else:
                            await event.send(MessageChain(chain[1:]))
                        self.assertEqual(finish_delivery(event), "ok")
                    await self.style.confirm_sent(event)
                    await self.style.confirm_sent(event)
                    self.assertEqual(bool(event.get_extra("_ks_meme_label")), mode == "confirmed")
                self.assertFalse(self.lib._pending)
                self.assertEqual(bool(self.lib._last_sent), mode == "confirmed")
                self.assertEqual(len(self.lib._recent.get("groom", [])), int(mode == "confirmed"))

    async def test_skip_unavailable_categories_and_fallback_replies(self):
        for flag in ("_ks_guard_rejected", "kaju_style_busy"):
            event = AstrMessageEvent()
            event.set_extra(flag, True)
            await self.style._pick_emoji(event, "ok", {"情绪": "开心"}, [])
            self.assertIsNone(event.get_extra("_ks_meme_file"))
        for plan in ({"情绪": "惊喜"}, {"表情包": "missing", "情绪": "开心"}):
            event = AstrMessageEvent()
            await self.style._pick_emoji(event, "ok", plan, [])
            self.assertIsNone(event.get_extra("_ks_meme_label"))
        self.style._rec.note.assert_not_called()

    async def test_explicit_priority_single_image_and_diary(self):
        self.lib.default_prob = 0
        for plan, expected in (({"表情包": "shy", "情绪": "开心"}, "shy"), ({}, "proud")):
            event = AstrMessageEvent()
            event.set_extra("found_emotions", ["happy"])
            text = await self.style._pick_emoji(event, "ok\n[表情:proud]", plan, [])
            self.assertEqual(text, "ok")
            self.assertEqual(event.get_extra("found_emotions"), [])
            self.assertIs(event.get_extra("meme_manager_legacy_probability_hit"), False)
            event.set_result(MessageChain().message(text))
            await self.style.add_at(event)
            await self.style.add_at(event)
            images = [part for part in event.get_result().chain if isinstance(part, Image)]
            self.assertEqual([Path(img.path).parent.name for img in images], [expected])
            await self.style.confirm_sent(event)
            diary = Mock()
            Diary.log_reply(diary, event, text)
            self.assertEqual([c.args[0]["x"] for c in diary._append_log.call_args_list],
                             ["ok", f"[表情包：{expected}]"])


if __name__ == "__main__":
    unittest.main()
