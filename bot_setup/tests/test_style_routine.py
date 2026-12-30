"""kaju_style：发之前查套路（kaju_core\\voice\\routine.py）——只记不拦 / 撞了再写一遍、挑撞得少的。

    <venv>\\Scripts\\python.exe -I D:\\JiashuBot\\bot_setup\\tests\\test_style_routine.py
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "stubs"), str(HERE.parent / "plugins"), str(HERE.parent)]
os.environ["STUB_DATA"] = tempfile.mkdtemp()

from astrbot.api.event import AstrMessageEvent, MessageChain  # noqa: E402
from astrbot.api.message_components import Image, Plain  # noqa: E402
from astrbot.api.provider import LLMResponse  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from kaju_core.voice import continuation, replyer, routine  # noqa: E402
from kaju_style.main import KajuStyle  # noqa: E402

DRAFT = "兄长大人晚安呀 / 佳树也爱兄长大人"
PLAN = '{"局面": "兄长大人道晚安、说爱她", "要表达的": ["反应：回晚安", "反应：也爱他"]}'
OLD = "今天的水饺皮好厚呀，佳树只吃了三个就饱了"
SAME = "兄长大人，今天的水饺皮好厚呀，佳树只吃了三个就饱了呢"
FRESH = "晚安兄长大人，佳树也最喜欢兄长大人了"


class RoutineRules(unittest.TestCase):
    def test_same_ignores_titles_and_particles(self):
        self.assertTrue(routine.check(SAME, [OLD])[0].startswith("same:"))
        self.assertEqual(routine.check(FRESH, [OLD]), [])

    def test_short_lines_never_match(self):
        self.assertEqual(routine.check("晚安兄长大人", ["兄长大人晚安", "晚安兄长大人"]), [])

    def test_one_line_of_a_long_reply(self):
        new = "佳树刚刚去看了一下\n今天的水饺皮好厚呀，佳树只吃了三个就饱了\n兄长大人那边呢"
        self.assertTrue(any(h.startswith("same:") for h in routine.check(new, [OLD])))

    def test_opener_three_in_a_row(self):
        a, b = "那佳树先去把作业写完再来", "那佳树先去洗个澡，回来再陪兄长大人聊"
        hits = routine.check("那佳树先去睡一会儿好了", [a, b])
        self.assertEqual([h.split(":")[0] for h in hits], ["opener"])
        self.assertEqual(routine.check("佳树去睡一会儿", [a, b]), [])
        self.assertEqual(routine.check("那佳树先去睡一会儿好了", [b]), [])  # 只连着两次不算

    def test_titles_alone_are_not_an_opener(self):
        old = ["兄长大人，佳树回来啦", "兄长大人，佳树吃过饭了"]
        self.assertEqual(routine.check("兄长大人，佳树想问一件事", old), [])

    def test_soft_needs_two(self):
        self.assertEqual(routine.check("这不是佳树偷懒，而是真的太难了", []), [])
        hits = routine.check("总之这不是佳树偷懒，而是题目本质上就超纲了", [])
        self.assertEqual(len(hits), 1)
        self.assertTrue(hits[0].startswith("soft:"))

    def test_load_sent(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "2026-11-10.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"umo": "a", "final": "第一句 &&happy&&"}, ensure_ascii=False) + "\n")
            f.write("坏行\n")
            f.write(json.dumps({"umo": "a", "final": "第二句"}, ensure_ascii=False) + "\n")
            f.write(json.dumps({"umo": "", "final": "没有会话"}, ensure_ascii=False) + "\n")
        self.assertEqual(routine.load_sent(d), {"a": ["第一句", "第二句"]})


class ContinuationRules(unittest.TestCase):
    def trimmed(self, before, current, reply, *, group=False, rich=None, **plan):
        ctx = [*before, "小北学长：" + current]
        talk = continuation.recent(ctx, ctx[-1], plan, group=group, rich=rich)
        return talk.trim(reply) if talk else reply

    def test_changed_meaning_and_intentional_repetition(self):
        for said, new in (
            ("我最喜欢下雨天看书", "佳树也最喜欢下雨天看书"),
            ("今天加班到晚上十点", "今天加班到晚上十点吗？"),
            ("我周六去图书馆借书", "佳树周日去图书馆借书"),
            ("我不喜欢芒果味的蛋糕", "小北学长喜欢芒果味的蛋糕"),
            ("我把雨伞借给了小南", "小南把雨伞借给了小北学长"),
            ("又错过了最后一班车", "如果最后一班车也能迟到一次就好了"),
            ("在地铁上坐了两个小时", "两个小时都够佳树看一部电影了呀"),
            ("我画了二十张风景画", "你画了十张风景画呀"),
            ("我家的猫在键盘上睡着了", "「你家的猫在键盘上睡着了」这句好可爱"),
            ("我家的猫在键盘上睡着了", "你家的猫在键盘上睡着了，因为那里暖和呀"),
            ("我家的猫在键盘上睡着了", "你家的猫在键盘上睡着了\n[表情:happy]"),
        ):
            with self.subTest(new=new):
                self.assertEqual(self.trimmed([], said, new), new)
        old = "蓝色的钥匙在抽屉里"
        for request in ("把刚才的话再说一遍", "请复述原话", "翻译一下刚才的话"):
            self.assertEqual(self.trimmed(["佳树：" + old], request, old), old)
        self.assertEqual(self.trimmed(["佳树：" + old], "钥匙在哪呀", old, 要表达的=["回答：" + old]), old)
        self.assertEqual(self.trimmed(["佳树：" + old], "你记错了", old, 要表达的=["认错：说错了"]), old)
        self.assertEqual(self.trimmed(["佳树：佳树也爱你 / 快去睡吧"], "晚安，我爱你", "佳树也爱你，快去睡吧"),
                         "佳树也爱你，快去睡吧")

    def test_bounded_history_and_complete_units(self):
        old, fresh = "这场雪下了整整一夜", "佳树想踩第一串脚印"
        self.assertEqual(self.trimmed(["佳树：" + old], "还在下", old + "呀\n" + fresh), fresh)
        self.assertEqual(self.trimmed(["佳树：" + old], "还在下", fresh + "，" + old + "呀"), fresh)
        self.assertEqual(self.trimmed(["小北学长：" + old], "还在下", old + "呀，" + fresh, group=True), fresh)
        self.assertEqual(self.trimmed(["小南学姐：" + old], "还在下", old, group=True), old)
        self.assertEqual(self.trimmed([], old, "哇，" + old + "呀，" + fresh), "哇，" + fresh)
        self.assertEqual(self.trimmed([], old, "小北学长，" + old + "呀"), "")
        self.assertEqual(self.trimmed([], old, "  " + fresh + "\r\n快看呀  "), "  " + fresh + "\r\n快看呀  ")
        for marker in ("【11-02】", "13:31 小北学长：还在下"):
            rich = ["13:00 佳树(你)：" + old, marker, "13:32 小北学长：还在下"]
            self.assertEqual(self.trimmed(["佳树：" + old], "还在下", old, rich=rich), old)

    def test_writer_keeps_caption_and_does_not_double_current_line(self):
        said = "小北学长：刚画了一只猫"
        for tail in (said, "10:31 " + said):
            prompt = replyer.user_prompt("群聊", "小北学长", ["10:30 佳树(你)：画好了吗", tail], {}, said)
            self.assertEqual(prompt.count(said), 1)
            self.assertIn(tail, prompt)
        rich = "10:31 小北学长：（回复佳树：画好了吗）刚画了一只猫 [图片：一只黑猫]"
        self.assertIn(rich, replyer.user_prompt("群聊", "小北学长", [rich], {}, said))

    def test_prefer_a_new_reaction_within_relevant_examples(self):
        user = "我家的猫在键盘上睡着了"
        said = "小北学长：" + user
        talk = continuation.recent([said], said, {})
        rows = [dict(line=phrase, situation=user, vec=[1, 0]) for phrase in
                ("你家的猫在键盘上睡着了呀", "佳树猜它在等鼠标动起来")]
        self.assertEqual(replyer.pick(rows, [1, 0], k=1, policy={"talk": talk}), rows[1:])
        rows[1]["vec"] = [0, 1]
        self.assertEqual(replyer.pick(rows, [1, 0], k=1, policy={"talk": talk}), rows[:1])

    def test_no_transfer_of_actor_time_or_quantity(self):
        for old, reply in (
            ("小南喜欢听古典音乐", "你喜欢听古典音乐呀"),
            ("我妹妹喜欢吃草莓蛋糕", "你喜欢吃草莓蛋糕呀"),
            ("我昨天又加班到十点", "你今天又加班到十点呀"),
            ("我把画册借给小南", "小南把画册借给你"),
            ("我刚到学校门口等你", "佳树刚到学校门口等你"),
        ):
            with self.subTest(old=old):
                self.assertEqual(self.trimmed([], old, reply), reply)
        text = "报告白写三次真的很心疼呢"
        ctx = ["小北学长：报告丢了两次", "佳树：白写了一整篇报告 / 佳树听着都心疼"]
        self.assertEqual(self.trimmed(ctx, "随便聊聊吧", text), text)
        for old, new in (("我妹妹喜欢吃草莓蛋糕", "我喜欢吃草莓蛋糕"),
                         ("周日去学校门口见面", "周日去学校见面")):
            self.assertEqual(self.trimmed(["佳树：" + old], "嗯嗯", new), new)


class RoutineLive(unittest.IsolatedAsyncioTestCase):
    def make(self, writes, guards=None, cfg=None, sent=(OLD,)):
        style = KajuStyle(Context(), {"rewrite": {"enable": True, **(cfg or {})}})
        self.writes, self.wcalls, self.gcalls = list(writes), [], []
        guards = list(guards or [(False, "", True)] * len(writes))

        real = replyer.reply

        async def fake_reply(kind, title, ctx, plan, cfg, said="", log=None, ctx_lines=10, how=""):
            self.wcalls.append(replyer.plan_text(plan))
            return self.writes.pop(0), {"model": "测试", "secs": 0.1, "examples": [], "errors": []}
        replyer.reply = fake_reply
        self.addCleanup(setattr, replyer, "reply", real)

        async def model_id(model="", who=""):
            return model or "main"

        async def generate(pid, prompt, system="", timeout=None):
            return PLAN  # 草稿整理成的指导
        style.body.model_id, style.body.generate = model_id, generate
        style._mood_words = lambda **kw: ""

        async def guard(said, draft, new, title="", ctx=None):
            self.gcalls.append(new)
            return guards.pop(0)

        style._guard = guard
        self.ev = AstrMessageEvent(text="晚安小佳树，我爱你")
        mind = getattr(style, "mind", style)
        q = mind._sent_of(self.ev.unified_msg_origin)
        q.clear()  # 别的用例写下的重说记录会被读回来，先清掉
        q.extend(sent)
        return style

    async def reply(self, style):
        self.ev.set_extra("_ks_rw_ctx", ["兄长大人：晚安小佳树，我爱你"])
        self.ev.set_extra("_ks_rw_title", "兄长大人")
        resp = LLMResponse(DRAFT)
        await style.rewrite_reply(self.ev, resp)
        return resp.completion_text

    async def planned(self, style, ctx, **plan):
        title, _, self.ev.message_str = ctx[-1].partition("：")
        self.ev.set_extra("_ks_rw_ctx", ctx)
        self.ev.set_extra("_ks_rw_title", title)
        self.ev.set_extra("_ks_brain", True)
        resp = LLMResponse(json.dumps({"局面": "在聊天", **plan}, ensure_ascii=False))
        await style.rewrite_reply(self.ev, resp)
        return resp.completion_text

    async def test_continue_from_previous_turn_before_guard(self):
        ctx = ["兄长大人：长篇报告丢了两次", "佳树：白写了好久的报告 / 佳树也替兄长大人心疼",
               "兄长大人：给我挑个笑话吧"]
        s = self.make(["好呀\n报告白写两次真的很心疼呢，佳树想起一个冷笑话"])
        self.ev.set_extra("_ks_rw_replyer", [
            "【11-02】", "09:36 兄长大人：长篇报告丢了两次", "09:36 兄长大人：愁死了",
            "09:37 佳树(你)：白写了好久的报告 / 佳树也替兄长大人心疼", "09:38 " + ctx[-1]])
        scene = "兄长大人的报告丢了两次，现在要听笑话"
        got = await self.planned(s, ctx, 局面=scene, 要接住的="兄长大人想听笑话",
                                 对方需要="倾听：报告白写了很心疼", 要表达的=["分享：一个冷笑话"])
        self.assertEqual(got, "好呀\n佳树想起一个冷笑话")
        self.assertEqual(self.gcalls, [got])
        self.assertEqual(len(self.wcalls), 1)
        self.assertNotIn("报告", self.wcalls[0])
        self.assertEqual(self.ev.get_extra("_ks_plan")["局面"], scene)
        self.assertEqual(self.ev.get_extra("kaju_style_rewritten")["new"], got)

    async def test_echo_of_user_keeps_original_joke_and_question(self):
        tail = "看来它想替你上班呢\n它打了几个字呀？"
        s = self.make(["原来你家的猫在键盘上睡着了呀\n" + tail])
        got = await self.planned(s, ["兄长大人：我家的猫在键盘上睡着了"],
                                 要表达的=["反应：你家的猫在键盘上睡着了", "反问：敲了什么"])
        self.assertEqual(got, tail)
        self.assertNotIn("键盘", self.wcalls[0])
        self.assertIn("敲了什么", self.wcalls[0])
        self.assertEqual(self.gcalls, [tail])

    async def test_full_echo_spends_only_one_existing_retry(self):
        echo = "原来今天又加班到十点了呀"
        fresh = "佳树光看时钟都觉得累了"
        s = self.make([echo, fresh, "第三遍"], cfg={"retry": 4})
        self.assertEqual(await self.planned(s, ["兄长大人：今天又加班到晚上十点"]), fresh)
        self.assertEqual((len(self.wcalls), self.gcalls), (2, [fresh]))

    async def test_echo_retry_exhausted_or_disabled(self):
        echo = "今天又加班到十点了呀"
        for retry, second in ((0, FRESH), (1, ""), (4, echo)):
            with self.subTest(retry=retry):
                s = self.make([echo, second, "第三遍"], cfg={"retry": retry})
                self.assertEqual(await self.planned(s, ["兄长大人：今天又加班到十点"]), echo)
                self.assertEqual((len(self.wcalls), self.gcalls), (2 if retry else 1, [echo]))

    async def test_guard_and_local_check_share_the_same_rewrite_limit(self):
        for first, guards in (
            ("佳树替你心疼", [(True, "重复", True), (True, "重复", True)]),
            ("今天又加班到十点了呀", [(True, "编事", True)]),
        ):
            with self.subTest(first=first):
                s = self.make([first, "第二遍", "第三遍"], guards=guards, cfg={"retry": 5})
                self.assertEqual(await self.planned(s, ["兄长大人：今天又加班到十点"]), "")
                self.assertEqual(len(self.wcalls), 2)
                self.assertFalse(self.ev.get_extra("kaju_style_busy"))

    async def test_keep_tool_results_and_drop_unsolicited_repeats(self):
        old = "新的车票已经订好了"
        s = self.make([old])
        self.ev.set_extra("_ft_calls", [{"tool": "book"}])
        self.assertEqual(await self.planned(s, ["佳树：" + old, "兄长大人：好的"]), old)
        self.assertEqual((len(self.wcalls), self.gcalls), (1, [old]))
        s = self.make([old, old])
        self.ev.set_extra("_chime_in", True)
        self.ev._g = "test"
        self.assertEqual(await self.planned(s, ["佳树：" + old, "兄长大人：好的"]), "")
        self.assertEqual((len(self.wcalls), self.gcalls), (2, []))

    async def test_expired_while_writing_never_retries(self):
        msg = "这道题卡了好几个小时"
        s = self.make([msg, FRESH])
        self.ev.set_extra("_chime_obsolete", lambda: bool(self.wcalls))
        self.assertEqual(await self.planned(s, ["兄长大人：" + msg]), "")
        self.assertEqual((len(self.wcalls), self.gcalls), (1, []))

    async def test_log_mode_sends_first_and_writes_once(self):
        s = self.make([SAME, FRESH])
        self.assertEqual(await self.reply(s), SAME)  # 默认只记不拦
        self.assertEqual(len(self.wcalls), 1)

    async def test_on_mode_rewrites_once_and_takes_cleaner(self):
        s = self.make([SAME, FRESH], cfg={"routine": "on"})
        self.assertEqual(await self.reply(s), FRESH)
        self.assertEqual((len(self.wcalls), len(self.gcalls)), (2, 2))
        self.assertEqual(self.wcalls[0], self.wcalls[1])  # 同一份指导，不加"换个说法"

    async def test_on_mode_second_fails_guard_keeps_first_not_draft(self):
        s = self.make([SAME, "编了一件事"], guards=[(False, "", True), (True, "编事", True)], cfg={"routine": "on"})
        self.assertEqual(await self.reply(s), SAME)

    async def test_on_mode_both_hit_keeps_first(self):
        s = self.make([SAME, SAME + "哦"], cfg={"routine": "on"})
        self.assertEqual(await self.reply(s), SAME)
        self.assertEqual(len(self.wcalls), 2)  # 最多再写一次

    async def test_on_mode_no_hit_no_extra_call(self):
        s = self.make([FRESH, "不该写到这一遍"], cfg={"routine": "on"})
        self.assertEqual(await self.reply(s), FRESH)
        self.assertEqual(len(self.wcalls), 1)

    async def test_off_mode(self):
        s = self.make([SAME], cfg={"routine": "off"})
        self.assertEqual(await self.reply(s), SAME)

    async def test_guard_retry_then_routine_has_no_tries_left(self):
        s = self.make(["编了一件事", SAME], guards=[(True, "编事", True), (False, "", True)], cfg={"routine": "on"})
        self.assertEqual(await self.reply(s), SAME)  # 重写的机会已经用在核对上了，照发
        self.assertEqual(len(self.wcalls), 2)


    async def test_shape_retry_budget(self):
        high = "是甲还是乙"
        for cfg, chime in [({}, False), ({"shape_retry": "on", "retry": 0}, False), ({"shape_retry": "on"}, True)]:
            style = self.make([high, FRESH], cfg=cfg, sent=[high] * 3)
            self.ev.set_extra("_chime_in", chime)
            self.assertTrue(style.writer_only())
            self.assertEqual(await self.reply(style), high)
            self.assertEqual(len(self.wcalls), 1)
            self.assertIsNone(replyer.SELECTION.get())

    async def test_shape_retry_guard_and_tie(self):
        first = "是甲还是乙"
        for second, bad in [("是丙还是丁", False), (FRESH, True)]:
            style = self.make([first, second, "第三次"], cfg={"shape_retry": "on", "retry": 2},
                              sent=["是红还是绿"] * 3, guards=[(False, "", False), (bad, "", True)])
            self.assertEqual(await self.reply(style), first)
            self.assertEqual(len(self.wcalls), 2)

    async def test_shape_retry_selection_and_history(self):
        await self.check_retry_selection(echo=False)

    async def test_echo_retry_changes_examples_without_embedding_again(self):
        await self.check_retry_selection(echo=True)

    async def check_retry_selection(self, *, echo):
        from unittest.mock import patch, AsyncMock
        from kaju_core.senses import omni
        original = replyer.reply
        high = "这道题卡了好几个小时" if echo else "是甲还是乙"
        style = self.make([high, FRESH], cfg={"shape_retry": "on", "replyer_examples": 1}, sent=[high] * 3)
        bank = [dict(id=str(i), vec=[1, 0], line=line, situation="") for i, line in enumerate(("甲选项", "乙选项"))]
        key = dict(fmt="openai", name="test")
        with patch.object(replyer, "reply", original), patch.object(replyer, "load_bank", return_value=bank), \
                patch.object(replyer, "embed", AsyncMock(return_value=[1, 0])) as embed, \
                patch.object(replyer, "keys_for", return_value=[key]), patch.object(omni, "plan", return_value=[(key, 0)]), \
                patch.object(omni, "_note"), patch.object(omni, "_openai_chat", side_effect=[high, FRESH]) as chat:
            if echo:
                self.assertEqual(await self.planned(style, ["兄长大人：" + high]), FRESH)
                self.assertEqual(self.gcalls, [FRESH])
            else:
                self.assertEqual(await self.reply(style), FRESH)
            embed.assert_awaited_once()
            prompts = [call.args[1][0]["content"] for call in chat.call_args_list]
            self.assertIn("甲选项", prompts[0])
            self.assertNotIn("甲选项", prompts[1])
            self.assertIn("乙选项", prompts[1])
        self.assertIsNone(replyer.SELECTION.get())
        umo = self.ev.unified_msg_origin
        self.assertFalse(style._example_ids[umo])
        await style.after_reply(self.ev, LLMResponse(FRESH))
        await style.confirm_sent(self.ev)
        self.assertEqual(list(style._example_ids[umo]), [("1",)])
        self.assertEqual(style._sent_of(umo)[-1], FRESH)

    async def test_concurrent_selection_and_cancellation(self):
        import asyncio
        from unittest.mock import patch
        style = self.make([])
        ready = asyncio.Event()
        states = {}

        async def write(event, resp, state, recent, window):
            states[event.message_str] = replyer.SELECTION.get()
            if len(states) == 2:
                ready.set()
            await ready.wait()
            self.assertIs(replyer.SELECTION.get(), state)
            self.assertEqual(state.source["text"], event.message_str)
            if event.message_str == "a":
                raise asyncio.CancelledError()

        async def run(key):
            ev = AstrMessageEvent(text=key, sender=key)
            ev.set_extra("_ks_rw_example_source", {"text": key})
            try:
                await style._rewrite_reply(ev, LLMResponse(""))
            except asyncio.CancelledError:
                self.assertEqual(key, "a")
            self.assertIsNone(replyer.SELECTION.get())

        with patch.object(style, "_rewrite_with_selection", write):
            await asyncio.gather(run("a"), run("b"))
        self.assertIsNot(states["a"], states["b"])

    async def test_sent_receipt_and_late_cancellation(self):
        style = self.make([])
        ev = self.ev
        umo = ev.unified_msg_origin
        for cancelled in (True, False):
            event = AstrMessageEvent()
            event.set_extra("_ks_example_ids", ("winner",))
            await style.after_reply(event, LLMResponse(FRESH))
            self.assertFalse(style._example_ids[umo])
            if cancelled:
                event.stop_event()
            await style.confirm_sent(event)
            await style.confirm_sent(event)
        self.assertEqual(list(style._example_ids[umo]), [("winner",)])
        self.assertEqual(list(style._sent_of(umo)), [OLD, FRESH])

    async def test_only_sent_segments_affect_history_chime_and_coverage(self):
        from smart_chime_in.main import SmartChimeIn
        plugin = SmartChimeIn(Context())
        style = self.make([])
        for mode in ("failed", "cancelled", "partial", "image_only", "complete"):
            with self.subTest(mode=mode):
                event = AstrMessageEvent(group=mode, sender="guest")
                umo = event.unified_msg_origin
                st = plugin._groups[umo]
                st.last_spoke = 42.0
                st.chime_times.append(st.last_spoke)
                event.set_extra("_chime_in", True)
                event.set_extra("_chime_prev_spoke", 12.0)
                event.set_extra("_ks_replan_coverage", {"processed_ids": ["msg"], "watermark": 100.0})
                plugin._arm_undo(event, st)
                await plugin.show_late_messages(event, None)
                parts = [Plain("收到"), Plain("喝汤了吗？"), Image()]
                event.set_result(MessageChain(parts))
                await style.after_reply(event, LLMResponse("收到\n喝汤了吗？"))
                await plugin.mark_reply_start(event)
                actual = {"failed": [], "partial": parts[:1], "image_only": parts[2:]}.get(mode, parts)
                event.set_extra("kaju_delivered_parts", actual)
                event.set_extra("kaju_sent_text", "\n".join(c.text for c in actual if isinstance(c, Plain)))
                if mode == "cancelled":
                    event.stop_event()
                for _ in range(2):
                    await style.confirm_sent(event)
                    await plugin.mark_spoke(event)
                expected = {"partial": ["收到"], "complete": ["收到\n喝汤了吗？"]}.get(mode, [])
                self.assertEqual(list(style._sent_of(umo)), expected)
                self.assertEqual(list(style._replies[umo]), expected)
                self.assertEqual(len(style._example_ids[umo]), len(expected))
                self.assertEqual("guest" in st.partners, mode == "complete")
                self.assertEqual("msg" in st.replan_ids, mode == "complete")
                if mode in ("failed", "cancelled"):
                    self.assertFalse(st.chime_times)
                    self.assertEqual((st.last_spoke, st.seen_until), (12.0, 0.0))
                    self.assertEqual(st.reply_start, st.reply_end)
                else:
                    self.assertGreater(st.last_spoke, 42.0)
                    self.assertEqual(st.reply_end[1], "guest")

    async def test_failed_direct_wake_does_not_undo_newer_delivery(self):
        from smart_chime_in.main import SmartChimeIn
        plugin = SmartChimeIn(Context(), {"wake_hold": False, "late_messages": False})
        for newer in (False, True):
            event = AstrMessageEvent(group=f"group-{newer}", sender="guest", text="hello")
            event.is_at_or_wake_command = True
            st = plugin._groups[event.unified_msg_origin]
            st.last_spoke = st.partners["guest"] = st.seen_until = 1.0
            async for _ in plugin.maybe_chime_in(event):
                self.fail("direct wake should not create a second request")
            await plugin.show_late_messages(event, None)
            event.set_result(MessageChain([Plain("hello")]))
            await plugin.mark_reply_start(event)
            event.set_extra("kaju_delivered_parts", [])
            if newer:
                st.last_spoke = st.partners["guest"] = st.seen_until = 2.0
                st.reply_start = (2.0, "other")
            await plugin.mark_spoke(event)
            self.assertEqual((st.last_spoke, st.partners["guest"], st.seen_until), (2.0 if newer else 1.0,) * 3)
            self.assertEqual(st.reply_start, (2.0, "other") if newer else (0.0, ""))

    async def test_shape_risk_preserves_text(self):
        text = "兄长大人辛苦啦\n佳树在听呢"
        style = self.make([text], guards=[(False, "", True)],
                          cfg={"shape_retry": "log"}, sent=[text] * 4)
        self.assertEqual(await self.reply(style), text)

    async def test_cancelled_and_rejected_not_recorded(self):
        style = self.make([FRESH], guards=[(True, "重复", True)], cfg={"retry": 0, "guard_fail": "silent"})
        self.assertEqual(await self.reply(style), "")
        await style.after_reply(self.ev, LLMResponse(""))
        self.ev.stop_event()
        await style.after_reply(self.ev, LLMResponse(FRESH))
        self.assertFalse(style._example_ids[self.ev.unified_msg_origin])


class ShapeRules(unittest.TestCase):
    def test_thresholds(self):
        for text in ("甲呀", "甲", "第一行\n第二行"):
            self.assertEqual(routine.shape_risk(text, [text] * 8, titles=("甲",)).level, "none")
        text = "甲来了呀\n还有谁呢"
        for n, level in enumerate(("none", "low", "medium", "high")):
            risk = routine.shape_risk(text, ["甲走了呀\n哪里呢"] * n, titles=("甲",))
            self.assertEqual((risk.level, risk.streak, risk.count), (level, n + 1, n + 1))
        x = "是甲还是乙"
        self.assertEqual(routine.shape_risk(x, [x, x, x, "间隔"]).level, "medium")
        self.assertEqual(routine.shape_risk(x, [x, x, x, x, x, "间隔"]).level, "medium")
        risk = routine.shape_risk(x, [x, x, "间隔", x, x, x, "间隔"])
        self.assertEqual((risk.level, risk.reason, risk.count), ("high", "density", 6))


if __name__ == "__main__":
    unittest.main()
