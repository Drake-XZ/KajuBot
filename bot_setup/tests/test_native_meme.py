"""Offline checks for native sticker selection, the outgoing chain and the diary."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "stubs"), str(HERE.parent / "plugins"), str(HERE.parent)]

from astrbot.api.event import AstrMessageEvent, MessageChain  # noqa: E402
from astrbot.api.message_components import Image  # noqa: E402
from astrbot.api.provider import LLMResponse  # noqa: E402
from kaju_core.life.diary import Diary  # noqa: E402
from kaju_core.voice.meme import MemeLibrary  # noqa: E402
from kaju_life.main import KajuLife  # noqa: E402
from kaju_style.main import KajuStyle  # noqa: E402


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

    async def test_auto_is_per_chat_and_uses_existing_selection_limits(self):
        async def pick(group):
            event = AstrMessageEvent(group=group)
            text = await self.style._pick_emoji(event, "ok", {"情绪": "开心又有点小得意"}, [])
            self.assertEqual(text, "ok")
            return event.get_extra("_ks_meme_file")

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
                    await life.log_group_reply(event)
                    await life.log_group_reply(event)
                    chat = "groom" if group else "pme"
                    self.assertEqual([(r["c"], r["x"]) for r in rows],
                                     [(chat, "ok")] + ([(chat, "[表情包：happy]")] if attach else []))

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
            diary = Mock()
            Diary.log_reply(diary, event, text)
            self.assertEqual([c.args[0]["x"] for c in diary._append_log.call_args_list],
                             ["ok", f"[表情包：{expected}]"])


if __name__ == "__main__":
    unittest.main()
