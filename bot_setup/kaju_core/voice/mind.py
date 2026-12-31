"""佳树的说话习惯：几条管"怎么说话"的小规则 + 写她的话（大脑的指导 → 回复器）。

- 聊天节奏（rhythm）：按句号等标点分行，去掉句尾句号，默认不在逗号处拆句；可配置拆分长句。
  发送前和存进历史前各处理一次。
- 被纠正提醒（rebuttal）：对方引用/接着她的话在纠正她时，提醒她先接住对方的意思、别沿用原来的说法。
  提醒放在所有提示的最后（离她作答最近）。
- 说具体、说连贯（concrete，1.6.0）：聊一部作品的时候（memory_weight 给了珍藏的内容、刚读了文件/看了视频、或者在问一部作品的看法），
  提醒"用具体的情节、人物、原话说看法，句和句接得上"，这一轮不在逗号处拆消息。
- 写她的话（rewrite 这一节配置）：主模型当大脑，只出 JSON 指导（brain.py）→ 回复器（replyer.py，API 大模型）用她的口吻写
  → 核对（编了事 / 丢了要紧信息 / 叫错人就再写）；只发回复器写的话（writer_only）。
  大脑没给出 JSON：同一份材料再问它一遍；还不行，私聊说一句在忙，群里不说。
  插件主动说的话（polish）先把草稿整理成同样格式的指导；插件给要点（say_from_card）直接拼成指导。
  2026-11-21 兄长：第四版要点卡（Gemini 从草稿摘卡）和本地写手整条删掉，来龙去脉见 git 历史。
- 2026-11-13 删掉了早就关着的几条：开头少用"诶"、开头别老"好的…"、说话要有变化、说大白话、句子说短、带称呼和语气词，
  还有看草稿改写的旧"重说"模式（kaju-rewriter）。兄长的规矩：说法交给模型和训练数据，不靠提示词和正则改她的话。
- 先回应，别当解说员（respond）：对方在抱怨发泄时提醒先哄一句、站到 TA 那边，原因办法放后面；
  她最近第一句在描述/点评对方（"女王大人这会儿是真上火了呀""学姐这是……呀"）时也提醒，并引用那句。
- 深夜催睡（bedtime）：深夜可以关心早点睡，但同一个人一晚只催一次左右，同一个群刚催过别人也先不催。
  深夜按 AstrBot 配置的时区（北京时间，和她看到的时间一致）算，不按服务器本机时间。
"""

from __future__ import annotations

from ..body import Answer, Request, Turn  # noqa: F401 — 只用在类型标注里
import asyncio
import datetime as dt
import json
import os
import random
import re
import time
import contextvars
from copy import deepcopy
from dataclasses import dataclass
import zoneinfo
from collections import defaultdict, deque
from kaju_core.slots import generate_slot  # noqa: E402
from kaju_core import parts, paths  # noqa: E402
from kaju_core.voice import asks, brain, concrete, emoji, guard as voice_guard, longctx, meme as voice_meme, prompts as voice_prompts, replyer, rewrite, routine  # noqa: E402
from kaju_core.voice.respond import build_note as respond_note  # noqa: E402
from kaju_core.voice.rhythm import NOTE as RHYTHM_NOTE  # noqa: E402
from kaju_core.voice.rhythm import restyle  # noqa: E402
from kaju_core.voice.routine import clean_reply, text_of  # noqa: E402
from kaju_core.voice import continuation, records, replan_verify  # noqa: E402
from kaju_core.voice.rebuttal import build_note as rebuttal_note  # noqa: E402
from kaju_core.voice.rebuttal import is_rebuttal, quoted_own  # noqa: E402

# 回复器看的前文（rewrite_snapshot 里按 replyer_ctx_group / replyer_ctx_private 取；没有就用短的那份最后 10 行）。
# 用 ContextVar 不用 self：几个人同时说话时各轮互不串。
_REPLYER_CTX: contextvars.ContextVar = contextvars.ContextVar("kaju_replyer_ctx", default=None)
# 这一轮群聊怎么来的（brain.how_came："插话" / "接着聊" / ""），给回复器（11-18 晚）
_HOW: contextvars.ContextVar = contextvars.ContextVar("kaju_how", default="")
_SAID: contextvars.ContextVar = contextvars.ContextVar("kaju_said", default="")

PLUGIN_NAME = "astrbot_plugin_kaju_style"
AT_KEY = "_ks_at"  # 这条开头要 @ 的人 [{qq, name}]（_note_at 放、add_at 加进消息；kaju_life 记进聊天记录）


# ---- 深夜催睡
NAG_WORDS = re.compile(r"早点睡|早睡|快睡|去睡|睡觉|睡吧|该睡|熬夜|休息|晚安|别太晚|不早了")


USER_SLEEPY = re.compile(r"睡|困|晚安|熬夜|失眠|累")

# 主模型连后备全挂了时让 DeepSeek 写的通知（2026-11-13 兄长：“由 DeepSeek 用佳树的 QQ、抖音给我发消息告知”）。
# 这是给兄长的故障通知，不是她平时说话；平时的话只由回复器写。（11-21 起只剩主模型这一种：出卡的 Gemini 那条删了）
DOWN_SYSTEM = "你是温水佳树（《败犬女主太多了！》），兄长大人的妹妹，这会儿在给兄长大人发私聊消息。"
DOWN_PROMPT = ("你这边写回复用的模型刚才没答上来：主模型和它的几个后备都没答上来（多半是中转站太慢或在报错）。"
               "在它恢复之前，你在群里不说话、私聊也没法回。用一两句话照实告诉兄长大人这件事（别说成别的情况），"
               "请他看一下模型的 key 和中转站。只输出要发的话本身。")
# 主模型（连后备）全失败时 AstrBot 自己拼的报错（tool_loop_agent_runner / astr_agent_run_util）
MODEL_ERROR = re.compile(r"^(LLM 响应错误|All chat models|All available chat models|Error occurred during AI execution|"
                         r"No messages remain for the LLM)")


_MEDIA_LABELS = {"Image in this message": "图片", "Video": "视频", "Voice": "语音", "File": "文件"}


def _media_summary(req: Request) -> str:
    summary = ""
    for part in getattr(req, "extra_user_content_parts", None) or []:
        text = (getattr(part, "text", "") or "").strip()
        match = re.match(r"\[(Image in this message|Video|Voice|File):\s*([^\]]+)\]", text)
        if not match:
            continue
        kind, description = match.groups()
        description = " ".join(description.split())
        if not description or re.search(r"Image Attachment:|<system_reminder>|【长期记忆】|[A-Za-z]:[\\/]|^[/\\]", description):
            continue
        label = _MEDIA_LABELS[kind]
        prefix = (" " if summary else "") + f"[{label}："
        available = 160 - len(summary) - len(prefix) - 1
        if available < 1:
            break
        summary += prefix + description[:available] + "]"
    return summary


@dataclass(slots=True)
class _RewriteTurn:
    """一次回复的输入和计划。各次重试只读它，不与排队的其他轮共享。"""

    event: Turn
    resp: Answer
    cfg: dict
    strict: bool
    ctx: list[str]
    kind: str
    title: str
    plan: dict
    draft: str
    excluded: set[str]
    tags: list[str]
    arrived: float
    late: float


class StyleMind:
    """KajuStyle 的逻辑（AstrBot 外壳在 plugins\\kaju_style\\main.py；只认 self.body = kaju_core.body.Body）。"""

    def __init__(self, body, config: dict | None = None):
        self.body = body  # kaju_core.body.Body：模型、设置、别的部分、日志
        parts.register(PLUGIN_NAME.removeprefix("astrbot_plugin_"), self)  # 登记成她的一个部分：别的部分用 body.find 先在这里找
        self.log = body.log
        self.config = config or {}
        self._rng = random.Random()
        # 会话 -> 最近回复（对话历史里有就优先用历史）
        self._replies: dict[str, deque] = defaultdict(lambda: deque(maxlen=8))
        # 会话 -> 最近被纠正的时间
        self._rebutted: dict[str, deque] = defaultdict(lambda: deque(maxlen=10))
        self._gd_told = 0.0  # 上次告诉兄长主模型全挂了的时间

        folder = paths.self_dir(PLUGIN_NAME)
        os.makedirs(folder, exist_ok=True)
        self._bed_path = os.path.join(folder, "bedtime.json")
        try:
            with open(self._bed_path, encoding="utf-8") as f:
                self._bed: dict = json.load(f)
        except FileNotFoundError:
            self._bed = {}
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"kaju_style: 读不了催睡记录: {exc}")
            self._bed = {}
        self._bed.setdefault("users", {})
        self._bed.setdefault("groups", {})
        try:
            self._tz = zoneinfo.ZoneInfo(self.body.settings().get("timezone") or "Asia/Shanghai")
        except Exception:  # noqa: BLE001
            self._tz = dt.timezone(dt.timedelta(hours=8))
        # 线上每一次重说都原样记下（records.py）：以后出题、改写、攒训练数据用和线上一样的输入
        self._rec = records.Recorder(self, os.path.join(folder, "rewrites"), self._tz)
        self._rec.install()
        # 会话 -> 她最近发过的 50 句（发之前查套路用，routine.py）；重启后第一次用时从重说记录里读回来
        self._example_ids = defaultdict(lambda: deque(maxlen=3))
        self._sent: dict[str, deque] | None = None

    def _sent_of(self, umo: str) -> deque:
        if self._sent is None:
            self._sent = defaultdict(lambda: deque(maxlen=routine.WINDOW))
            try:
                for k, v in routine.load_sent(self._rec.folder).items():
                    self._sent[k].extend(v)
            except Exception as e:  # noqa: BLE001
                self.log.warning(f"kaju_style: 没读回最近发过的话（查套路从空的开始） {type(e).__name__}: {e}")
        return self._sent[umo]

    def _routine_hits(self, event: Turn, new: str, mode: str) -> list[str]:
        """这句撞了哪些套路（和旧话太像 / 开头连着一样 / 书面套路）；顺手记进重说记录。出错当没撞。"""
        try:
            hits = routine.check(new, list(self._sent_of(event.unified_msg_origin)))
            self._rec.note("routine", {"new": new, "hits": hits, "mode": mode})
            return hits
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"kaju_style: 查套路出错（当没撞） {type(e).__name__}: {e}")
            return []

    async def terminate(self):
        parts.unregister(PLUGIN_NAME.removeprefix("astrbot_plugin_"), self)

    def _sec(self, name: str) -> dict:
        sec = self.config.get(name)
        return sec if isinstance(sec, dict) else {}

    # ------------------------------------------------------------ 深夜催睡
    def _is_late(self) -> bool:
        cfg = self._sec("bedtime")
        if not cfg.get("enable", True):
            return False
        start = int(cfg.get("late_start_hour", 23))
        end = int(cfg.get("late_end_hour", 5))
        h = dt.datetime.now(self._tz).hour
        return h >= start or h < end if start > end else start <= h < end

    def _night_key(self) -> str:
        # 往前推 12 小时，23 点和凌晨 2 点算同一个"晚上"
        return (dt.datetime.now(self._tz) - dt.timedelta(hours=12)).strftime("%Y-%m-%d")

    def _bedtime_note(self, event: Turn) -> str:
        uid = str(event.get_sender_id() or "")
        rec = self._bed["users"].get(uid)
        nagged = int(rec.get("count", 0)) if rec and rec.get("night") == self._night_key() else 0

        if USER_SLEEPY.search(event.message_str or ""):
            return (
                "【深夜关心】对方自己提到了困/睡觉/熬夜，可以自然回应；"
                + ("你今晚已经叮嘱过TA早点睡了，这次简短一句就好，别再长篇唠叨。" if nagged else "简单关心一句就好。")
            )
        # 与 character.md / brain.py 对齐：对方没提困或睡觉时，不主动催睡或叮嘱休息
        return (
            "【深夜关心】现在虽然很晚了，但对方没提休息或睡觉，这次正常接着话题聊，不要主动催对方早点睡。"
            + ("（你今晚已经叮嘱过TA了，再说就唠叨了。）" if nagged else "")
        )

    def _record_nag(self, event: Turn) -> None:
        uid = str(event.get_sender_id() or "")
        gid = str(event.get_group_id() or "")
        night = self._night_key()
        rec = self._bed["users"].get(uid)
        if not rec or rec.get("night") != night:
            rec = {"night": night, "count": 0}
        rec["count"] = int(rec.get("count", 0)) + 1
        rec["last"] = time.time()
        self._bed["users"][uid] = rec
        if gid:
            self._bed["groups"][gid] = time.time()
        # 只留今晚的，文件不会越来越大
        self._bed["users"] = {k: v for k, v in self._bed["users"].items() if v.get("night") == night}
        try:
            with open(self._bed_path, "w", encoding="utf-8") as f:
                json.dump(self._bed, f, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            self.log.warning(f"kaju_style: 存催睡记录失败: {exc}")

    # ------------------------------------------------------------ 请求前的提醒
    async def remind(self, event: Turn, req: Request):
        if self._is_late():
            req.system_prompt = (req.system_prompt or "") + "\n\n" + self._bedtime_note(event)

    def _recent_replies(self, event: Turn, req: Request) -> list[str]:
        """Her recent replies in this conversation, oldest first (history preferred over our own log)."""
        from_ctx = [text_of(m.get("content")) for m in (req.contexts or [])
                    if isinstance(m, dict) and m.get("role") == "assistant"]
        from_ctx = [t for t in from_ctx if t.strip() and not t.strip().startswith("[SKIP")]
        mine = list(self._replies[event.unified_msg_origin])
        return from_ctx[-8:] if len(from_ctx) >= len(mine) else mine

    def _rebuttal(self, event: Turn, req: Request) -> str:
        """The 被纠正 note for this request ('' if none). Worked out once per event."""
        cached = event.get_extra("kaju_style_rebuttal")
        if cached is not None:
            return cached
        note = ""
        cfg = self._sec("rebuttal")
        if cfg.get("enable", True):
            replies = self._recent_replies(event, req)
            last = clean_reply(replies[-1]) if replies else ""
            quoted = quoted_own(event, req)
            if is_rebuttal(event.message_str or "", quoted, last):
                times = self._rebutted[event.unified_msg_origin]
                now = time.time()
                times.append(now)
                window = float(cfg.get("window_minutes", 120)) * 60
                note = rebuttal_note(clean_reply(quoted) if quoted else quoted, last,
                                     sum(now - t <= window for t in times))
        event.set_extra("kaju_style_rebuttal", note)
        return note

    async def remind_rhythm(self, event: Turn, req: Request):
        cfg = self._sec("rhythm")
        if cfg.get("enable", True) and cfg.get("prompt_note", True):
            req.system_prompt = (req.system_prompt or "") + RHYTHM_NOTE

    def _concrete(self, event: Turn) -> bool:
        """This turn is about a work (cached per event)."""
        cached = event.get_extra("kaju_style_concrete")
        if cached is not None:
            return bool(cached)
        on = bool(self._sec("concrete").get("enable", True)) and concrete.should_fire(
            event.message_str or "", bool(event.get_extra("memory_weight_shelf_offered")),
            bool(event.get_extra("kaju_docs_read")))
        if on and event.get_extra("_kaju_felt"):
            # 这一轮的视频 / 歌她是带着感受看完的（全模态那条路）：手里拿的是自己的感觉，
            # 再催"用具体情节来说"就又变成把内容讲一遍（2026-11-11 兄长定：这种时候不提醒）
            on = False
        event.set_extra("kaju_style_concrete", on)
        return on

    async def remind_concrete(self, event: Turn, req: Request):
        if self._concrete(event):  # 聊作品：说具体、说连贯
            req.system_prompt = (req.system_prompt or "") + concrete.NOTE
            self.log.info(f"kaju_style: 聊作品，说具体 {event.unified_msg_origin}")

    def _titles(self, event: Turn) -> tuple[str, tuple[str, ...]]:
        """(title for the sender, every registered title) from address_book's 称呼表."""
        path = os.path.join(paths.self_dir("address_book"), "addresses.json")
        try:
            with open(path, encoding="utf-8") as f:
                book = json.load(f)
        except Exception:  # noqa: BLE001
            book = {}
        sender = str(event.get_sender_id() or "")
        mine = ""
        addr = self.body.find("address_of")  # 称呼簿算的称呼（兄长大人本人 / 名字+学长学姐 / 特别称呼）
        if addr is not None:
            try:
                mine = str(addr.address_of(sender, event.get_sender_name() or "") or "")
            except Exception:  # noqa: BLE001
                mine = ""
        mine = mine or (book.get(sender) or {}).get("address") or ("对方" if event.get_group_id() else "兄长大人")
        every = tuple(str(v.get("address") or "") for v in book.values() if isinstance(v, dict))
        return mine, tuple(t for t in every if t)

    async def remind_respond(self, event: Turn, req: Request):
        if not self._sec("respond").get("enable", True):
            return
        title, _ = self._titles(event)
        note = respond_note(event.message_str or "", self._recent_replies(event, req), title)
        if note:
            req.system_prompt = (req.system_prompt or "") + note
            self.log.info(f"kaju_style: 先回应提醒 {event.unified_msg_origin} -> {note[-60:]!r}")

    async def remind_rebuttal(self, event: Turn, req: Request):
        note = self._rebuttal(event, req)
        if note:
            req.system_prompt = (req.system_prompt or "") + note
            self.log.info(f"kaju_style: 被纠正提醒 {event.unified_msg_origin} -> {note[:80]!r}")

    # ------------------------------------------------------------ 问之前先听懂（asks.py）
    # ------------------------------------------------------------ 主模型当大脑（2026-11-17 兄长定；11-21 起只有这一种）
    async def brain_request(self, event: Turn, req: Request):
        """别的插件都加完材料之后：把人设里扮佳树说话的那一段换成大脑的要求（brain.swap_persona），这一轮记上 _ks_brain。
        这一轮不重说（rewrite 关着、插件自己发起的请求）就不换。"""
        if not self._rewrite_on(event):
            return
        try:
            rcfg = self._sec("rewrite")
            sp = req.system_prompt or ""
            separate = str(rcfg.get("emoji", "brain")) in ("separate", "replyer")
            meme_cats = None
            if separate:  # 表情包单独挑（separate/replyer）：那一大段说明不给大脑，只告诉大脑可用分类与 JSON 点名
                sp, block = emoji.cut_block(sp)
                event.set_extra("_ks_meme_block", block or None)
                meme_cats = emoji.categories(block)
                if not meme_cats:
                    meme_cats = self._meme_lib().categories() or None
                elif rcfg.get("emoji") == "replyer":
                    # 旧插件只认识普通分类，按图指定由原生选图器单独处理。
                    meme_cats.update(self._meme_lib().specific_categories())
            event.set_extra("_ks_how", brain.how_came(sp))  # 被叫 / 插话 / 接着聊：回复器也要知道（11-18 晚）
            self._fix_ctx_clock(req)  # 群聊上下文的时间是本机时钟，改成北京时间（11-18 晚，本机快 3 小时）
            sp = brain.adapt_group_notes(sp)  # 插话 / 接着聊的长说明换成一行“这一轮怎么来的”（11-18）
            sp = brain.slim(sp)  # 跟大脑规则重复的“说到做到”几条去掉（11-20）
            req.system_prompt = brain.swap_persona(sp, bool(rcfg.get("brain_character", False)), meme=not separate,
                                                   meme_cats=meme_cats, auto_meme=rcfg.get("emoji") == "replyer")
            # 更新稳定前缀基线，避免 move_volatile 因人设被替换为大脑任务而 0% 命中
            if hasattr(event, "set_extra") and event.get_extra("_stable_prefix_base") is not None:
                m_dyn = re.search(r"\n\n【", req.system_prompt)
                static_head = req.system_prompt[:m_dyn.start()] if m_dyn else req.system_prompt
                event.set_extra("_stable_prefix_base", static_head)
            req.system_prompt += "\n\n" + rewrite.date_context() + " 历史消息的相对时间以消息发出当日为准；指导里的事件日期尽量保留绝对年月。"
            if event.get_group_id():
                if queued := self._queued_replies(event):
                    recent = "\n".join(f"{r.get('t', '')} 佳树：{longctx._clean(r['x'])}" for r in queued)
                    req.system_prompt += "\n\n排队期间佳树已经发过的话（继续看触发消息，别重复发同一个意思）：\n" + recent
            try:  # 群里在聊 AI：只扫描原始聊天消息，不扫描 Memorix 记忆文本（修复 100% 误报）
                parts_list = getattr(req, "extra_user_content_parts", None)
                for p in parts_list or []:  # Memorix 那段的固定规则和技术信息大脑用不上（11-20 精简）
                    if isinstance(getattr(p, "text", None), str):
                        p.text = brain.slim_memorix(p.text)
                if parts_list:
                    tp = next((type(p) for p in parts_list if isinstance(getattr(p, "text", None), str)), None)
                    if tp is not None:
                        def _temp(text: str):
                            item = tp(text=text)
                            if hasattr(item, "mark_as_temp"):
                                item.mark_as_temp()
                            return item
                        if event.get_group_id():
                            raw_chat = [getattr(req, "prompt", None) or "", getattr(event, "message_str", "") or ""]
                            if voice_prompts.scan_raw_chat_for_ai_talk(raw_chat):
                                parts_list.append(_temp(brain.AI_TALK_NOTE))
                            if event.get_extra("_ks_how") == "插话":
                                parts_list.append(_temp(brain.CHIME_DECISION))
                        # 对话历史里 assistant 都是佳树的自然口吻正文；在末尾补一句临时提醒，避免 Claude 顺着写正文不给 JSON
                        parts_list.append(_temp(brain.JSON_REMINDER))
            except Exception:  # noqa: BLE001
                pass
            event.set_extra("_ks_brain", True)
            event.set_extra("_ks_brain_req", req)  # 重想（_replan）、没给出 JSON 再问一遍（_rethink）都拿它
        except Exception as e:  # noqa: BLE001  换不成：主模型这一轮写的是草稿，回来时整理成指导（_plan_from_draft）
            self.log.warning(f"kaju_style: 换成大脑的提示没成（回来的草稿再整理成指导） {type(e).__name__}: {e}")

    def _asks_on(self, event: Turn) -> bool:
        if event.get_extra("_ks_brain"):  # 大脑出的是 JSON 指导，不是她要说的话：问句把关不管
            return False
        cfg = self._sec("asks")
        if not cfg.get("enable", True):
            return False
        if event.get_group_id() and not cfg.get("groups", False):
            return False
        return True

    async def asks_snapshot(self, event: Turn, req: Request):
        """记下这一轮的聊天上下文，回复回来时拿去把关。"""
        if not self._asks_on(event):
            return
        try:
            quote = ""
            for c in event.get_messages() or []:
                if type(c).__name__ == "Reply":  # 引用
                    quote = " ".join(str(getattr(c, "message_str", "") or "").split())[:200]
                    break
            lines = asks.context_lines(req.contexts, event.message_str or req.prompt or "", quote)
            event.set_extra("_ks_asks", lines)
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"kaju_style: 问句把关记上下文出错 {type(e).__name__}: {e}")

    async def _judge(self, prompt: str) -> str:
        cfg = self._sec("asks")
        return await generate_slot(self.body, "fast", prompt, asks.SYSTEM, timeout=float(cfg.get("timeout", 6)),
                                   model=str(cfg.get("provider_id", "") or "").strip())

    async def asks_check(self, event: Turn, resp: Answer):
        """回复里认真问了对方刚说过答案的事：发之前删掉那一行（出错、超时就照原样发）。"""
        lines = event.get_extra("_ks_asks")
        if not lines or getattr(resp, "tools_call_name", None) or event.get_extra("_ks_brain"):
            return
        event.set_extra("_ks_asks", None)  # 一轮只看一次
        reply = getattr(resp, "completion_text", "") or ""
        if not asks.question_lines(reply):
            return
        t0 = time.time()
        try:
            drop = asks.parse(await self._judge(asks.build_prompt(lines, reply)), reply)
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"kaju_style: 问句把关没做成（照原样发） {type(e).__name__}: {e}")
            return
        if not drop:
            return
        new = asks.drop_lines(reply, drop)
        if new is None or new == reply:
            return
        resp.completion_text = new
        event.set_extra("_ks_asks_dropped", drop)
        self.log.info(f"kaju_style: 问了他刚说过的，删掉 {drop}（{time.time() - t0:.1f}s）")

    async def asks_history(self, event: Turn, run_context, response: Answer):
        """存进历史的那份在回复钩子之前就写好了：也删掉，免得下一轮她以为自己问过。"""
        drop = event.get_extra("_ks_asks_dropped")
        if not drop:
            return
        try:
            msgs = run_context.messages
            if not msgs or msgs[-1].role != "assistant":
                return
            msg = msgs[-1]
            if isinstance(msg.content, str):
                msg.content = asks.drop_lines(msg.content, drop) or msg.content
            elif isinstance(msg.content, list):
                for part in msg.content:
                    if getattr(part, "type", None) == "text" and getattr(part, "text", None):
                        part.text = asks.drop_lines(part.text, drop) or part.text
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"kaju_style: 历史里的多余问句没删掉: {e!r}")

    # ------------------------------------------------------------ 重说层（rewrite.py）
    def _address_of(self, qq: str, name: str) -> str:
        book = self.body.find("address_of")
        if book is None:
            return ""
        try:
            return str(book.address_of(qq, name) or "")
        except Exception:  # noqa: BLE001
            return ""

    def _rewrite_on(self, event: Turn) -> bool:
        cfg = self._sec("rewrite")
        if not cfg.get("enable", False):
            return False
        return bool(cfg.get("group", True)) if event.get_group_id() else bool(cfg.get("private", True))

    @staticmethod
    def _ctx_end(recs: list[dict], event: Turn) -> tuple[int, dict | None]:
        """聊天记录里这一句在哪：返回 (这一句之前有几条, 这一句的记录或 None)。
        记录里存的是到达时的原话；戳一戳那种改写过的，原话包在里面。对不上就到这个人最后一句为止都算前文。"""
        sender = str(event.get_sender_id() or "")
        now = (event.message_str or "").strip()

        def same(x: str) -> bool:
            x = x.strip()
            return bool(x) and (x == now or x in now or (len(now) >= 6 and now[:30] in x))

        ref = event.get_extra("_kaju_log_ref") if hasattr(event, "get_extra") else None
        end = next((i for i, r in enumerate(recs) if ref and r.get("i") == ref[1]), None)
        if end is None:
            end = next((i for i in range(len(recs) - 1, -1, -1)
                        if str(recs[i].get("u")) == sender and same(str(recs[i].get("x") or ""))), None)
        if end is not None:
            hit = recs[end]
            # 连发合并（kaju_basics burst）：这一轮的话是他连着发的几条拼起来的，前面那几条也已经在这句里了，
            # 往回退到这一串的第一条，不然长前文里一条条出现一遍、最后一行又整串出现一遍（11-17 16:33 线上看到的）
            while end > 0 and str(recs[end - 1].get("u")) == sender and str(recs[end - 1].get("x") or "").strip() \
                    and str(recs[end - 1].get("x")).strip() in now:
                end -= 1
            return end, hit
        return next((i + 1 for i in range(len(recs) - 1, -1, -1) if str(recs[i].get("u")) == sender), len(recs)), None

    def _example_source(self, event, current, hit) -> dict:
        ref = event.get_extra("_kaju_log_ref")
        if (not hit or (ref and hit.get("i") != ref[1]) or str(hit.get("u")) != str(event.get_sender_id())
                or (not ref and "有人戳了戳你" in current)):
            hit = {}
        caps = hit.get("cap") or event.get_extra("_kaju_pending_caps") or []
        return {"text": current, "cap": deepcopy(caps), "q": deepcopy(hit.get("q"))}

    def _long_ctx(self, event: Turn, title_of, sender_title: str, current: str,
                  max_lines: int = longctx.MAX_LINES, max_chars: int = longctx.MAX_CHARS,
                  me: str = "佳树", rich: bool = False, media: str = "") -> list[str] | None:
        """回复器看的前文：kaju_life 的聊天记录里这一句之前的最后几行（带时间、换天插日期，格式见 longctx.py），
        最后一行是对方这一句（current，含引用）。拿不到记录 → None（用短的）。"""
        life = self.body.find("log_own")
        diary = getattr(life, "diary", None)
        if diary is None or not hasattr(diary, "recent"):
            return None
        gid = event.get_group_id()
        chat = f"g{gid}" if gid else f"p{event.get_sender_id()}"
        recs = diary.recent(chat, max_lines + 20)
        if not recs:
            return None
        end, hit = self._ctx_end(recs, event)
        now = dt.datetime.now(self._tz)
        day, hm = (hit.get("d"), hit.get("t")) if hit else (now.strftime("%Y-%m-%d"), now.strftime("%H:%M"))
        if rich and hasattr(event, "set_extra"):
            event.set_extra("_ks_rw_example_source", self._example_source(event, current, hit))
        if rich and hit:  # 这一句也带上引用 / @她 / 图片内容（引用从记录里拿，不用 current 后面拼的那段）
            if media:
                # 本轮摘要已含图片描述，保留记录中的引用和 @，避免重复追加图片。
                hit = {**hit, "x": media, "cap": []}
            else:
                hit = {**hit, "x": (event.message_str or "").replace("\n", " / ")[:160]}
            current = longctx.marked(hit, title_of, me)
        after = [r for r in recs[end + 1:] if str(r.get("u")) == "self"] if hit is not None else []
        return longctx.from_log(recs[:end], title_of, current=(day, hm, sender_title, current),
                                max_lines=max_lines, max_chars=max_chars, me=me, rich=rich, after=after)

    def _group_ctx(self, event: Turn, title_of) -> list[str] | None:
        """群聊：这一句之前的几行群聊（称呼：话），和训练时群聊样本一样（build_layered.group_samples 取前 8 行）。

        2026-11-09：原来只用她自己那段对话的最后 3 条，群里别人之间的话抽卡 / 写手 / 核对都看不到——
        哆啦a梦说"感觉两个号比较合适"，她回"用两个号轮着换，最亏的是记忆断掉"，卡上抽成了"佳树用两个号轮着换"
        （重抽 6 次都这样；补上前 8 行群聊 6 次都抽对）。聊天记录在 kaju_life（按到达顺序）。拿不到 → None（用老办法）。"""
        try:
            n = int(self._sec("rewrite").get("group_ctx_lines", 8) or 0)
        except (TypeError, ValueError):
            n = 8
        life = self.body.find("log_own")
        diary = getattr(life, "diary", None)
        if n <= 0 or diary is None or not hasattr(diary, "recent"):
            return None
        recs = diary.recent(f"g{event.get_group_id()}", n + 20)
        if not recs:
            return None
        end, _ = self._ctx_end(recs, event)
        out = []
        for r in recs[max(0, end - n):end]:
            x = str(r.get("x") or "").strip().replace("\n", " / ")[:120]
            if not x:
                continue
            uid, name = str(r.get("u") or ""), str(r.get("n") or "")
            who = "佳树" if uid == "self" else (title_of(uid, name) or name or "身份不明")
            out.append(f"{who}：{x}")
        return out

    def _queued_replies(self, event: Turn) -> list[dict]:
        gid = event.get_group_id()
        if not gid:
            return []
        diary = getattr(self.body.find("log_own"), "diary", None)
        if not hasattr(diary, "recent"):
            return []
        rows = diary.recent(f"g{gid}", 70)
        end, hit = self._ctx_end(rows, event)
        if hit is None:
            return []
        return [r for r in rows[end + 1:] if r.get("u") == "self" and r.get("x") and not r["x"].startswith("[表情包")][-3:]

    @staticmethod
    def _own_ctx_line(row: dict) -> str:
        return f"佳树：{row['x']}".replace("\n", " / ")

    @staticmethod
    def _optional_reply_expired(event: Turn) -> bool:
        obsolete = event.get_extra("_chime_obsolete")
        if obsolete and obsolete():
            event.set_extra("_ks_chime_expired", True)
            return True
        return False

    def _clock_shift(self) -> int:
        """北京时间（self._tz）比本机时钟快多少秒（本机快 3 小时就是 -10800）。"""
        now = dt.datetime.now(dt.timezone.utc)
        local = now.astimezone().utcoffset() or dt.timedelta(0)
        want = now.astimezone(self._tz).utcoffset() or dt.timedelta(0)
        return int((want - local).total_seconds())

    def _fix_ctx_clock(self, req: Request) -> None:
        """AstrBot 群聊上下文每行的“/HH:MM:SS]:”是本机时钟：这一轮的材料和历史里以前几轮的都挪成北京时间。"""
        shift = self._clock_shift()
        if not shift:
            return
        for p in (getattr(req, "extra_user_content_parts", None) or []):
            if isinstance(getattr(p, "text", None), str):
                p.text = brain.fix_clock(p.text, shift)
        for m in (getattr(req, "contexts", None) or []):
            if not isinstance(m, dict):
                continue
            c = m.get("content")
            if isinstance(c, str):
                m["content"] = brain.fix_clock(c, shift)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        part["text"] = brain.fix_clock(part["text"], shift)

    def _arrived_since(self, event: Turn) -> list[dict]:
        """群聊：这一句之后、她还没开口之前，群里又来的消息（kaju_life 聊天记录；她自己说了话就到那为止）。"""
        life = self.body.find("log_own")
        diary = getattr(life, "diary", None)
        gid = event.get_group_id()
        if not gid or diary is None or not hasattr(diary, "recent"):
            return []
        recs = diary.recent(f"g{gid}", 40)
        if not recs:
            return []
        end, hit = self._ctx_end(recs, event)
        if hit is None:
            return []
        # end 可能已退到合并消息的开头，只有实际命中行之后才是新消息。
        start = next(i for i in range(end, len(recs)) if recs[i] is hit)
        out = []
        for r in recs[start + 1:]:
            if str(r.get("u")) == "self":
                break
            x = str(r.get("x") or "").strip()
            if x or r.get("cap") or r.get("q"):
                out.append(r)
        return out

    async def _verify_chat(self, event, intent):
        result = replan_verify.VerificationResult("error", "", 0, intent.query)
        if event.get_extra("_ks_verify_started") or not intent.query:
            return result
        event.set_extra("_ks_verify_started", True)
        try:
            life = self.body.find("search_chat_log_for")
            if life is not None:
                chat = f"g{event.get_group_id()}"
                found = await asyncio.wait_for(life.search_chat_log_for(chat, intent.query, speaker=intent.speaker), 2)
                result = replan_verify.VerificationResult(found.status, found.text, found.hits, intent.query)
        except Exception as exc:  # 查不到时保留待处理 ID，重想仍可用原材料
            self.log.info(f"kaju_style: 核实聊天记录失败 {type(exc).__name__}")
        return result

    async def _replan(self, event: Turn, plan: dict) -> dict:
        """想的时候群里又来了消息：带上新来的几条让大脑重想一遍（rewrite.replan，默认开；一轮只重想一次）。
        主动插话已经有要说的内容时，让发言把关一起检查新消息，省去再跑一遍主模型。
        其他情况重想用主模型。重想失败时直接唤醒沿用原指导，主动插话撤掉。
        重想了还把新来的几条接到回复器看的前文后面（不然它只看到这句为止）。"""
        cfg = self._sec("rewrite")
        if not cfg.get("replan", True) or not event.get_group_id():
            return plan
        req = event.get_extra("_ks_brain_req")
        seen_t = time.time()
        new = deepcopy(self._arrived_since(event))
        if req is None or not new:
            return plan
        ids = [replan_verify.message_id(r) for r in new]
        lookup = cfg.get("replan_verify", True) and cfg.get("replan_chat_lookup", True)
        batch = replan_verify.replan_batch(new) if lookup else new[-8:]
        intent = replan_verify.verification_intent(batch, plan) if lookup else None
        title_of = lambda qq, name: self._address_of(qq, name) if qq else "身份不明"  # noqa: E731
        lines = [f"{r.get('t', '')} {title_of(str(r.get('u') or ''), str(r.get('n') or ''))}：{longctx._clean(longctx.marked(r, title_of, replyer.ME_LABEL))}".strip()
                 for r in batch]
        extra = "".join(getattr(p, "text", "") or "" for p in (getattr(req, "extra_user_content_parts", None) or []))
        chime = event.get_extra("_chime_in") is True
        if (chime and not intent and plan.get("回不回") == "回" and event.get_extra("_ks_how") == "插话"
                and cfg.get("action_judge", True)):
            event.set_extra("_ks_chime_updates", lines)
            return plan
        verify_note = ""
        verified = []
        # 先保留全部未处理 ID。只有成功解析了重想结果才能确认覆盖。
        event.set_extra("_ks_replan_coverage", {
            "processed_ids": [], "pending_ids": ids, "watermark": seen_t, "verified_ids": [],
        })
        pending = set(ids).difference(map(replan_verify.message_id, batch))
        if intent:
            required = {replan_verify.message_id(r) for r in batch if replan_verify.requests_check(r)}
            result = await self._verify_chat(event, intent)
            verify_note = json.dumps({"chat_verification": {**vars(result), "speaker": intent.speaker,
                                                            "message_ids": intent.message_ids}}, ensure_ascii=False)
            if result.status == "hit" and result.hits > 0:
                verified = list(intent.message_ids)
            pending.update(required.difference(verified))
        prompt = brain.replan_prompt((req.prompt or "") + extra, self._history_of(req), lines, verify_note=verify_note)
        fallback = {**plan, "回不回": "不回", "局面": "群里来了新消息，插话重想没完成"} if chime else plan
        action = "撤掉插话" if chime else "用原来的指导"
        t0 = time.time()
        try:
            pid = await self.body.model_id()
            raw = await self.body.generate(pid, prompt, req.system_prompt or "",
                                           timeout=float(cfg.get("replan_timeout", 45) or 45))
        except Exception as e:  # noqa: BLE001
            self.log.info(f"kaju_style: 又来了 {len(new)} 条，重想没答上来（{action}） {type(e).__name__}: {str(e)[:60]}")
            self._rec.note("replan", {"new": lines, "error": type(e).__name__})
            return fallback
        again = brain.parse(raw)
        self._rec.note("replan", {"new": lines, "plan": again, "raw": None if again else (raw or "")[:300],
                                  "secs": round(time.time() - t0, 1)})
        if again is None:
            self.log.info(f"kaju_style: 又来了 {len(new)} 条，重想的解析不了（{action}） {(raw or '')[:60]!r}")
            return fallback
        self.log.info(f"kaju_style: 想的时候又来了 {len(new)} 条，重想了一遍（{time.time() - t0:.0f}s）"
                      f"{again.get('回不回', '')} {again.get('局面', '')[:40]!r}")
        short = [f"{title_of(str(r.get('u') or ''), str(r.get('n') or ''))}：{longctx._clean(longctx.marked(r, title_of, replyer.ME_LABEL))}" for r in batch]
        cur = _REPLYER_CTX.get()
        if cur:
            _REPLYER_CTX.set(list(cur) + lines)
        event.set_extra("_ks_replan_ctx", short)
        uids = {str(r.get("u") or "") for r in batch if str(r.get("u") or "")}
        event.set_extra("_ks_replan_coverage", {
            "processed_ids": [i for i in ids if i not in pending],
            "pending_ids": [i for i in ids if i in pending],
            "watermark": seen_t, "verified_ids": verified,
        })
        if uids and not pending:
            event.set_extra("_ks_replan_covered", (seen_t, uids))
        return again

    async def _action_judge(self, event: Turn, plan: dict, ctx: list[str]) -> dict:
        """没人叫她的群聊轮次（插话 / 接着聊），大脑说要回：快模型（“fast”那一格）看最后 6 条聊天和大脑的想法，
        再定一次回不回（rewrite.action_judge，默认开；照 MaiBot 的 planner_action_judge）。说“不回”就把指导改成不回；
        有新消息需要核实时，出错 / 超时 / 认不出来就撤掉插话。被叫到的轮次不问。"""
        cfg = self._sec("rewrite")
        how = event.get_extra("_ks_how") or ""
        if not cfg.get("action_judge", True) or how not in ("插话", "接着聊"):
            return plan
        chat = list(_REPLYER_CTX.get() or ctx or [])[-6:]
        if _REPLYER_CTX.get():
            for line in ctx[-3:]:
                if line.startswith("佳树：") and not any(line[3:120] in other for other in chat):
                    chat.append(line)
            chat = chat[-6:]
        updates = event.get_extra("_ks_chime_updates")
        if updates:
            chat.extend(["【想好后又来的群消息】", *updates,
                         "【检查时效】如果已经换话题、问题已解决、事实变了或原想法不再适合，就判不回。"])
        t0 = time.time()
        try:
            out = await generate_slot(self.body, "fast", brain.judge_prompt(how, chat, replyer.plan_text(plan)), brain.JUDGE_SYSTEM,
                                      float(cfg.get("action_judge_timeout", 16) or 16),
                                      str(cfg.get("action_judge_provider_id", "") or "").strip(),
                                      validate=lambda s: bool(brain.parse_judge(s)[0]))
        except Exception as e:  # noqa: BLE001
            action = "撤掉插话" if updates else "照常回"
            self.log.info(f"kaju_style: 发之前把关没答上来（{action}） {type(e).__name__}")
            self._rec.note("judge", {"error": type(e).__name__})
            return {**plan, "回不回": "不回", "局面": "新消息未能核实"} if updates else plan
        verdict, why = brain.parse_judge(out)
        if updates:
            if not verdict:
                verdict, why = "不回", "新消息把关结果无法解析"
            self.log.info(f"kaju_style: 插话合并检查 {len(updates)} 条新消息，{time.time() - t0:.1f}s，{verdict}")
        self._rec.note("judge", {"verdict": verdict, "why": why, "secs": round(time.time() - t0, 1),
                                 "raw": None if verdict else (out or "")[:200]})
        if verdict == "不回":
            self.log.info(f"kaju_style: 发之前把关说不回（{how}）：{why[:50]!r}")
            return {**plan, "回不回": "不回", "局面": f"{plan.get('局面', '')}（把关：{why}）"}
        return plan

    async def rewrite_snapshot(self, event: Turn, req: Request):
        """记下这一轮的上下文（按训练时的格式：称呼：话），回复回来时给重说层用。"""
        if not self._rewrite_on(event):
            return
        try:
            sender_title = self._titles(event)[0]
            title_of = lambda qq, name: (self._address_of(qq, name) if qq else  # noqa: E731
                                         ("身份不明" if event.get_group_id() else sender_title))
            # 多取几条再去掉系统文字和空行（rewrite.tidy_ctx），留最后 3 条，和训练时一样多
            ctx = rewrite.tidy_ctx([rewrite.label(m.get("role"), text_of(m.get("content")), title_of)
                                    for m in (req.contexts or [])[-8:]
                                    if isinstance(m, dict) and m.get("role") in ("user", "assistant")])[-3:]
            if event.get_group_id():
                lines = self._group_ctx(event, title_of)
                if lines is not None:
                    ctx = rewrite.tidy_ctx(lines)
            quote = next((m for p in (getattr(req, "extra_user_content_parts", None) or [])
                          if (m := rewrite.QUOTE.search(getattr(p, "text", "") or ""))), None)
            quoted = f"（引用{quote.group(1) or '身份不明'}：{quote.group(2).strip()[:80]}）" if quote else ""
            text = event.message_str or ""
            media = _media_summary(req) if not text.strip() else ""
            current = (media or text.replace("\n", " / ")[:160]) + quoted
            ctx.append(f"{sender_title}：" + current)
            event.set_extra("_ks_rw_example_source", self._example_source(event, current, None))
            event.set_extra("_ks_rw_ctx", ctx)
            event.set_extra("_ks_rw_title", sender_title)
            rcfg = self._sec("rewrite")
            # 回复器多看聊天（2026-11-18 兄长：“群聊改成跟人家一样，但是私聊可以相对少一点”）：
            # MaiBot 群聊参考最近 50 条（max_context_size）、私聊 75；这里群聊 50、私聊 20
            key, dflt = ("replyer_ctx_group", 50) if event.get_group_id() else ("replyer_ctx_private", 20)
            try:
                n = int(rcfg.get(key, dflt) or 0)
            except (TypeError, ValueError):
                n = dflt
            rc = None
            if n > 0:
                try:
                    rc = self._long_ctx(event, title_of, sender_title, current, max_lines=n,
                                        max_chars=n * longctx.LINE_CHARS, me=replyer.ME_LABEL, rich=True, media=media)
                except Exception as e:  # noqa: BLE001  拿不到就用短的那份
                    self.log.info(f"kaju_style: 回复器的前文没拿到（用短的） {type(e).__name__}: {e}")
            event.set_extra("_ks_rw_replyer", rc)
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"kaju_style: 重说层记上下文出错 {type(e).__name__}: {e}")

    def writer_only(self) -> bool:
        """只发回复器写的话（2026-11-13 兄长：“我不希望写手会经过 DeepSeek”）：默认开（rewrite.writer_only）。
        回晚了、大脑没给出指导、回复器出错、核对没过……都不发主模型回的原话：
        核对几遍都没过按 guard_fail 处理，回复器根本没写成就这次不说。"""
        return bool(self._sec("rewrite").get("writer_only", True))

    def _guard_fail_mode(self) -> str:
        """核对几遍都没过时（只发写手的话）："silent" = 这句不说（11-13 兄长定：写手编的“兄长大人好帅”核对拦了三遍，
        照发写手最后一遍就把它发出去了）；"send_writer" = 照发写手最后一遍；
        "busy"（默认，11-15 兄长：一直不说话会以为哪里坏了）= 先让核对模型只改被拦的那一处、再核对一次，
        还不行就说一句“这会儿在忙，等下再好好回”。silent / busy 都先试改错（rewrite.guard_repair，默认开）。"""
        mode = str(self._sec("rewrite").get("guard_fail", "busy") or "busy")
        return mode if mode in ("silent", "send_writer", "busy") else "busy"

    def _mood_words(self, group: bool = False) -> str:
        """给回复器的心情底色（2026-11-18 兄长“照 anima 做”）：和 kaju_heart【此刻的心情】里“- 心情：”同一套词
        （heart.mood_words），按北京时间算困不困。读不到返回 ''（这一行就不加）。
        群聊不带“想黏人 / 想撒娇”那一维（11-19 凌晨群里“兄长大人又想起佳树了呢，佳树好开心~”：那是对一个人的，不是对一群人的）。"""
        try:
            from kaju_core.heart import heart
            h = parts.find("mood_snapshot")
            if h is None:
                return ""
            hour = dt.datetime.now(zoneinfo.ZoneInfo("Asia/Shanghai")).hour
            words = heart.mood_words(h.mood_snapshot()["mood"], hour)
            if group:
                words = [w for w in words if "黏人" not in w and "撒娇" not in w] or ["心情平常，挺平静的"]
            return "、".join(words)
        except Exception as e:  # noqa: BLE001
            self.log.info(f"kaju_style: 心情底色读不到（这次不带） {type(e).__name__}: {e}")
            return ""

    def _history_of(self, req) -> list[tuple[str, str]]:
        """大脑那一轮请求里最近几轮对话，压成 (role, 文字)（重想、再问一遍时带上）。"""
        return [(str(m.get("role")), text_of(m.get("content"))) for m in (getattr(req, "contexts", None) or [])[-6:]
                if isinstance(m, dict) and m.get("role") in ("user", "assistant")]

    async def _rethink(self, event: Turn, raw: str) -> dict | None:
        """大脑这一轮回的不是能用的 JSON（11-21 两次：兄长喊她“妈妈”，Claude 直接用她的口吻写了回复）：
        拿同一份材料再问一遍，最后叮嘱只输出 JSON（brain.RETHINK_NOTE）。走模型挑选和后备；这一遍没有工具。
        还不行 → None。原来这时把它写的话当草稿摘第四版要点卡，11-21 兄长：不要那种卡了，换成规划器的形式。"""
        req = event.get_extra("_ks_brain_req")
        if req is None:
            return None
        cfg = self._sec("rewrite")
        extra = "".join(getattr(p, "text", "") or "" for p in (getattr(req, "extra_user_content_parts", None) or []))
        prompt = brain.rethink_prompt((req.prompt or "") + extra, self._history_of(req), raw, bool(event.get_group_id()))
        t0 = time.time()
        try:
            pid = await self.body.model_id()
            out = await self.body.generate(pid, prompt, req.system_prompt or "",
                                           timeout=float(cfg.get("rethink_timeout", 45) or 45))
        except Exception as e:  # noqa: BLE001
            self.log.info(f"kaju_style: 大脑再想一遍没答上来 {type(e).__name__}: {str(e)[:60]}")
            self._rec.note("rethink", {"error": type(e).__name__, "secs": round(time.time() - t0, 1)})
            return None
        plan = brain.parse(out)
        if plan is not None and not event.get_group_id() and not plan.get("局面"):
            plan = None  # 私聊一律回：只写了“不回”也不算
        self._rec.note("rethink", {"plan": plan, "raw": None if plan else (out or "")[:300],
                                   "secs": round(time.time() - t0, 1)})
        if plan is None:
            self.log.info(f"kaju_style: 大脑再想一遍还是没给出指导 {(out or '')[:60]!r}")
        else:
            self.log.info(f"kaju_style: 大脑再想了一遍（{time.time() - t0:.0f}s）{plan.get('回不回', '')} "
                          f"{plan.get('局面', '')[:40]!r}")
        return plan

    async def _plan_from_draft(self, ctx: list[str], draft: str, kind: str, title: str) -> dict | None:
        """插件主动让她说的话（刷到视频想分享、补上答应的事、说说）：草稿交给主模型整理成大脑那样的指导（brain.FROM_DRAFT），
        回复器再照指导写。整理不出来 → None（调用的地方这次就不说）。"""
        cfg = self._sec("rewrite")
        pid = await self.body.model_id()
        if not pid:
            return None
        t0 = time.time()
        out = await self.body.generate(pid, brain.from_draft_prompt(kind, title, ctx, draft), brain.FROM_DRAFT,
                                       timeout=float(cfg.get("rethink_timeout", 45) or 45))
        plan = brain.parse(out)
        self._rec.note("from_draft", {"plan": plan, "raw": None if plan else (out or "")[:300],
                                      "secs": round(time.time() - t0, 1)})
        if plan is None:
            self.log.info(f"kaju_style: 主动的话整理不出指导 {(out or '')[:60]!r}")
        return plan

    async def _write(self, ctx: list[str], plan: dict, kind: str, title: str, ref: str = "") -> str:
        """回复器照指导写一遍（每次都不一样，被核对拦下时可以拿同一份指导再写）。没写成 / 不像回复 → ''。
        ref：判繁体字时的参照（草稿 / 大脑定下的意思）。"""
        cfg = self._sec("rewrite")
        if cfg.get("replyer_mood", True):  # 心情底色直接给回复器（11-18 量过：大脑写“情绪”时基本不看底色）
            tone = self._mood_words(group=kind == "群聊")
            plan = {**plan, "底色": tone} if tone else plan
        rctx = _REPLYER_CTX.get()  # 回复器自己那份（群聊 50 行 / 私聊 20 行）；没有就用短的那份、只看最后 10 行
        new, info = await replyer.reply(kind or "私聊", title, list(rctx or ctx or []), plan, cfg,
                                        said=_SAID.get() or ((ctx or [""])[-1] if ctx else ""), log=self.log,
                                        ctx_lines=0 if rctx else 10, how=_HOW.get())
        if (state := replyer.SELECTION.get()) is not None:
            state.used_ids = tuple(info.get("example_ids", ()))
        info["底色"] = plan.get("底色", "")
        info["前文行数"] = len(rctx or (ctx or [])[-10:])
        self._rec.note("replyer", {**info, "text": new[:300]})
        if new and replyer.sane(new, (ref or "") + replyer.plan_text(plan)):
            self.log.info(f"kaju_style: 回复器写好（{info.get('model', '')[:24]}，{info.get('secs')}s）{new[:40]!r}")
            return new
        self.log.info(f"kaju_style: 回复器没写成（{'；'.join(info.get('errors') or []) or '不像回复'}）")
        return ""

    def _meme_lib(self) -> voice_meme.MemeLibrary:
        bridge = parts.get("kaju_bridge")
        if bridge is not None and getattr(bridge, "memes", None) is not None:
            return bridge.memes
        lib = getattr(self, "_native_memes", None)
        if lib is None:
            lib = self._native_memes = voice_meme.MemeLibrary()
        return lib

    @staticmethod
    def _finish_meme(event: Turn, *, sent: bool = False) -> None:
        pick = event.get_extra("_ks_meme_pick")
        if pick is None:
            return
        event.set_extra("_ks_meme_pick", None)
        attached = sent and not event.get_extra("_ks_meme_file")
        pick.finish(attached)
        if not attached:
            event.set_extra("_ks_meme_file", None)
            event.set_extra("_ks_meme_label", None)

    async def _pick_emoji(self, event: Turn, text: str, plan: dict, ctx: list[str]) -> str:
        """表情包选择：
        - rewrite.emoji == 'replyer': 直接解析回复器输出的 [表情:分类] 或大脑点名，本地 MemeLibrary 选图（不再调用独立表情 LLM，且支持群聊插话！）。
        - rewrite.emoji == 'separate': 保留既有兼容路径。
        返回清理掉内联标签后的正文。"""
        cfg = self._sec("rewrite")
        mode = str(cfg.get("emoji", "brain"))
        if mode == "replyer":
            cleaned, inline_cat = voice_meme.extract_meme_intent(text)
            # 原生路径接管配图时清空旧 meme_manager 通道，避免同一轮连发两张表情包
            event.set_extra("found_emotions", [])
            event.set_extra("meme_manager_legacy_probability_hit", False)
            want, force = voice_meme.selection_intent(
                plan, inline_cat,
                allow_auto=bool(cleaned and not event.get_extra("_ks_guard_rejected") and not event.get_extra("kaju_style_busy")),
            )
            if want:
                lib = self._meme_lib()
                chat_id = f"g{event.get_group_id()}" if event.get_group_id() else f"p{event.get_sender_id()}"
                pick = lib.reserve_image(want, chat_id, force=force)
                if pick is not None:
                    canon, img = pick.category, pick.image
                    event.set_extra("_ks_meme_pick", pick)
                    event.set_extra("_ks_meme_file", str(img))
                    event.set_extra("_ks_meme_label", canon)
                    self._rec.note("emoji", {"model": "replyer_native", "secs": 0, "pick": canon, "file": img.name})
                    self.log.info(f"kaju_style: 表情包挑了 {canon}（replyer_native，{img.name}）")
            return cleaned
        block = event.get_extra("_ks_meme_block")
        if mode != "separate" or not block:
            return text
        cats = emoji.categories(block)
        if not cats:
            return text
        want = str((plan or {}).get("表情包") or "").strip()
        if want in cats:  # 大脑点名要发（对方要了 / 她答应了，brain.MEME_ASK）：不掷骰、不再问模型，一定发（11-19）
            event.set_extra("found_emotions", [want])
            event.set_extra("meme_manager_legacy_probability_hit", True)
            event.set_extra("_ks_meme_label", emoji.label(cats, want))  # kaju_life 记进聊天记录用（11-20）
            self._rec.note("emoji", {"model": "brain", "secs": 0, "pick": want, "raw": "大脑点名"})
            self.log.info(f"kaju_style: 表情包照大脑点名发 {want}")
            return text
        if want:
            self.log.info(f"kaju_style: 大脑点名的表情包分类 {want!r} 不在分类里，照常挑")
        if event.get_extra("meme_manager_legacy_probability_hit") is False:
            return text  # 这一轮 meme_manager 掷骰没中：本来就不配图，也不用问模型
        try:
            system, user = emoji.prompt(cats, text, list(_REPLYER_CTX.get() or ctx or []), plan.get("情绪", ""), emoji.own_note(block))
            t0 = time.time()
            model = str(cfg.get("emoji_provider_id", "") or "").strip()
            out = await generate_slot(self.body, "emoji", user, system, float(cfg.get("emoji_timeout", 18) or 18), model,
                                      validate=emoji.valid)
            key = emoji.parse(out, cats)
            self._rec.note("emoji", {"model": model or "emoji", "secs": round(time.time() - t0, 1), "pick": key, "raw": (out or "")[:120]})
            if key:
                event.set_extra("found_emotions", [key])
                event.set_extra("_ks_meme_label", emoji.label(cats, key))
                self.log.info(f"kaju_style: 表情包挑了 {key}（{model or 'emoji'}，{time.time() - t0:.1f}s）")
        except Exception as e:  # noqa: BLE001
            self.log.info(f"kaju_style: 挑表情包没成（这次不配图） {type(e).__name__}: {e}")
        return text

    def _note_at(self, event: Turn, plan: dict) -> list[tuple[str, str]]:
        """大脑要 @ 的人（brain.AT_PART，11-21）认成 QQ 号，放进 AT_KEY；外壳在发出去前把 @ 加在开头（put_at，外壳 add_at 调）。
        只认最近群聊记录里出现过的人；认不出就不 @，话照发。"""
        names = (plan or {}).get("@") or []
        pre = [(str(a["qq"]), str(a.get("name") or "")) for a in (event.get_extra(brain.AT_ADD_KEY) or []) if a.get("qq")]
        if not (names or pre) or not self._sec("rewrite").get("at", True):
            return []
        life = self.body.find("log_own")
        diary = getattr(life, "diary", None)
        try:
            recs = diary.recent(f"g{event.get_group_id()}", 400) if diary is not None else []
        except Exception:  # noqa: BLE001
            recs = []
        owner = ""
        try:
            from kaju_core import people
            owner = people.owner()
        except Exception:  # noqa: BLE001
            pass
        if not owner:
            book = self.body.find("address_of")
            owner = str(getattr(book, "owner", "") or "") if book is not None else ""
        ats = brain.at_targets(names, recs, owner, self._address_of)
        card = {q: n for q, n in brain.at_targets([q for q, _ in pre], recs, owner) if n}
        found = dict(ats)
        ats = [(q, n or card.get(q) or found.get(q) or "兄长大人") for q, n in pre] + [(q, n) for q, n in ats if q not in dict(pre)]
        ats = ats[:2]
        me = str(event.get_self_id() or "") if hasattr(event, "get_self_id") else ""
        ats = [(q, n) for q, n in ats if q != me]
        if ats:
            event.set_extra(AT_KEY, [{"qq": q, "name": n} for q, n in ats])
            self.log.info(f"kaju_style: 这条开头 @ {'、'.join(f'{n}({q})' for q, n in ats)}（大脑写的 {names}）")
        else:
            self.log.info(f"kaju_style: 大脑要 @ {names}，群聊记录里认不出是谁，这次不 @")
        self._rec.note("at", {"want": names, "got": [q for q, _ in ats]})
        return ats

    def put_at(self, event: Turn, make_at, make_text) -> None:
        """发出去前（on_decorating_result）：AT_KEY 里的人 @ 在这条开头（引用之后），后面空一格。
        make_at(qq, name) / make_text(text) 由外壳给（AstrBot 的消息段）。"""
        ats = event.get_extra(AT_KEY)
        if not ats:
            return
        result = event.get_result()
        if not result or not getattr(result, "chain", None):
            return
        event.set_extra(AT_KEY, None)  # 分段发时只加一次（respond 阶段把开头的 @ 挂在第一段上）
        chain = result.chain
        i = 0
        while i < len(chain) and type(chain[i]).__name__ == "Reply":
            i += 1
        if i < len(chain) and type(chain[i]).__name__ == "Plain" and getattr(chain[i], "text", ""):
            chain[i].text = " " + chain[i].text.lstrip()
        else:
            chain.insert(i, make_text(" "))
        for a in reversed(ats):
            chain.insert(i, make_at(str(a["qq"]), str(a.get("name") or "")))

    def notify_model_down(self) -> None:
        """后台：DeepSeek 写一两句，用她的 QQ 私聊和抖音私信告诉兄长主模型连后备都没答上来。
        rewrite.gemini_down_notify_minutes（默认 30）分钟内只说一次；用哪个模型看 rewrite.gemini_down_provider_id（默认 deepseek）。
        报错原文不给 DeepSeek（里面可能有中转地址）。"""
        cfg = self._sec("rewrite")
        try:
            gap = float(cfg.get("gemini_down_notify_minutes", 30) or 0) * 60
        except (TypeError, ValueError):
            gap = 1800.0
        if time.time() - self._gd_told < gap:
            return
        self._gd_told = time.time()

        async def go():
            try:
                from kaju_core import people
                pid = await self.body.model_id(str(cfg.get("gemini_down_provider_id", "deepseek") or "deepseek"))
                if not pid:
                    self.log.warning("kaju_style: 主模型全挂了，可找不到 DeepSeek，没法告诉兄长")
                    return
                text = (await self.body.generate(pid, DOWN_PROMPT, DOWN_SYSTEM, timeout=40)).strip()
                text = rewrite.split_tags(text)[0].strip()
                if not text or text.upper().startswith("[SKIP"):
                    self.log.warning("kaju_style: DeepSeek 没写出主模型挂了的通知")
                    return
                told = []
                owner = people.owner()
                if owner:
                    try:
                        if await self.body.send(self.body.private_chat_id(owner), text):
                            told.append("QQ")
                    except Exception as e:  # noqa: BLE001
                        self.log.warning(f"kaju_style: QQ 上没告诉成兄长主模型挂了 {type(e).__name__}: {e}")
                dm = self.body.find("tell_owner_dm")
                if dm is not None:
                    try:
                        told += await dm.tell_owner_dm(text, ("douyin",))
                    except Exception as e:  # noqa: BLE001
                        self.log.warning(f"kaju_style: 抖音上没告诉成兄长主模型挂了 {type(e).__name__}: {e}")
                self.log.warning(f"kaju_style: 已告诉兄长主模型全挂了（{'、'.join(told) or '哪边都没发出去'}）{text[:40]!r}")
                if not told:
                    self._gd_told = 0.0  # 一边都没发出去：下次再挂时再试
            except Exception as e:  # noqa: BLE001
                self._gd_told = 0.0
                self.log.warning(f"kaju_style: 告诉兄长主模型挂了时出错 {type(e).__name__}: {e}")

        asyncio.create_task(go())

    def _hush(self, event: Turn, resp: Answer) -> None:
        """这一句不发。事件停了后面的插件看不到：先叫一声登记了 _on_hush 的（插话插件退冷却）。"""
        resp.completion_text = ""
        self._finish_meme(event)
        try:
            hooks = list(event.get_extra("_on_hush") or [])
        except Exception:  # noqa: BLE001
            hooks = []
        for hook in hooks:
            try:
                hook()
            except Exception as e:  # noqa: BLE001
                self.log.warning(f"kaju_style: 不发时通知别的插件出错 {e!r}")
        for name in ("clear_result", "stop_event"):
            fn = getattr(event, name, None)
            if fn is not None:
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass

    def _tries(self) -> int:
        """照指导最多写几遍：第一遍 + rewrite.retry（默认 1）。"""
        try:
            return 1 + max(0, int(self._sec("rewrite").get("retry", 1) or 0))
        except (TypeError, ValueError):
            return 2

    async def _guard(self, said: str, draft: str, new: str, title: str = "", ctx=None, known="") -> tuple[bool, str, bool]:
        """(bad?, why, opener ok?)"""
        if why := rewrite.relative_date_error(draft, new):
            return True, why, True
        out = await self._ask_checker(rewrite.guard_prompt(said, draft, new, title, ctx, known=known), rewrite.GUARD,
                                      validate=lambda s: rewrite.guard_bad(s)[1] != "核对结果读不懂")
        return (*rewrite.guard_bad(out), rewrite.guard_opener_ok(out))

    async def _guard_turn(self, event, draft, new, title, ctx):
        """重写和改错复核共用本轮证据。无证据时保留原有的五参数调用。"""
        args = (event.message_str or "", draft, new, title, ctx)
        if evidence := event.get_extra("kaju_memory_check"):
            args += (evidence,)
        return await self._guard(*args)

    async def _ask_checker(self, prompt: str, system: str, *, validate=None) -> str:
        """问核对用的模型（pid）：它慢 / 出错就把剩下的时间给 guard_backup_provider_id。核对和改错（_repair）共用。"""
        cfg = self._sec("rewrite")
        total = float(cfg.get("guard_timeout", 24))
        model = str(cfg.get("guard_provider_id", "") or "").strip()
        if not model:
            return await generate_slot(self.body, "guard", prompt, system, total, validate=validate)
        pid = await self.body.model_id(model)
        # 后备（2026-11-13）：核对先问 aigocode gemini-3.8-flash（抓“佳树吃过午饭了”这种编的事比 hardysapi 的 3-flash 准），
        # 它慢 / 出错就把剩下的时间给 guard_backup_provider_id（hardysapi）。后备没填 = 只问一个。
        backup = str(cfg.get("guard_backup_provider_id", "") or "").strip()
        backup = await self.body.model_id(backup) if backup else ""
        if backup and backup != pid:
            t0 = time.monotonic()
            first = min(total * 0.9, max(2.0, total * float(cfg.get("guard_first_share", 0.5) or 0.5)))
            try:
                return await asyncio.wait_for(self.body.generate(pid, prompt, system, timeout=first), timeout=first)
            except Exception as e:  # noqa: BLE001
                left = total - (time.monotonic() - t0)
                if left <= 0:
                    raise
                self.log.info(f"kaju_style: 核对 {pid} 没答上来，换 {backup} {type(e).__name__}: {str(e)[:60]}")
                pid, total = backup, left
        return await self.body.generate(pid, prompt, system, timeout=total)

    async def _repair(self, said: str, draft: str, new: str, why: str, title: str = "") -> str:
        """核对几遍都没过：让核对用的模型只改核对说的那一处（“帮他”→“帮她”），别的字不动。改不了 / 改多了 → ''。
        2026-11-15 兄长：一直被拦也得回一句，不能一直不说话（03:46 写手四遍里后两遍只错了一个“她”字）。"""
        if not new.strip():
            return ""
        prompt = rewrite.date_context() + "\n\n" + rewrite.repair_prompt(said, draft, new, why, title)
        out = (await self._ask_checker(prompt, rewrite.REPAIR) or "").strip()
        out = rewrite.clean_output(out)
        if not out or "无法修改" in out or out.strip() == new.strip() or not rewrite.small_edit(new, out):
            self.log.info(f"kaju_style: 改错没改成 {out[:40]!r}")
            return ""
        return out

    async def _after_all_rejected(self, event: Turn, ctx: list[str], draft: str, flagged: tuple, why: str,
                                  title: str, kind: str, tries: int, mode: str, *, can_repair: bool = True):
        """核对 tries 遍都没过：先改错（只改那一处，再核对一次）；mode=busy 时还不行就说一句在忙。返回要发的那一遍或 None。"""
        new, _, attempt, t1 = flagged
        said = event.message_str or ""
        if can_repair and self._sec("rewrite").get("guard_repair", True):
            try:
                fixed = await self._repair(said, draft, new, why, title)
                if fixed:
                    bad, what = (await self._guard_turn(event, draft, fixed, title, ctx))[:2]
                    if not bad:
                        self.log.info(f"kaju_style: 核对 {tries} 遍都没过，改掉那一处（{why}）再核对过了 {fixed[:40]!r}")
                        return (fixed, [], attempt, t1)
                    self.log.info(f"kaju_style: 改过的还是没过（{what}） {fixed[:40]!r}")
            except Exception as e:  # noqa: BLE001
                self.log.info(f"kaju_style: 改错出错 {type(e).__name__}: {str(e)[:60]}")
        if mode == "busy" and kind == "群聊" and not event.get_extra("_kaju_called"):
            # 11-15 兄长：群里只有 @ 她、戳她才说在忙；提到名字、自己插话的，全被拦就照旧不说
            self.log.info("kaju_style: 群里没 @ 也没戳她（提到名字 / 自己插话），不说在忙")
        elif mode == "busy":
            try:
                busy = await self._busy_line(event, ctx, title, kind)
            except Exception as e:  # noqa: BLE001
                busy = ""
                self.log.info(f"kaju_style: 说在忙那句也没写成 {type(e).__name__}: {str(e)[:60]}")
            if busy:
                self.log.warning(f"kaju_style: 核对 {tries} 遍都没过、改错也没成，先说一句在忙 {busy[:40]!r}")
                event.set_extra("kaju_style_busy", True)
                return (busy, [], attempt, time.time())
        self.log.warning(f"kaju_style: 核对 {tries} 遍都没过，这次不说（rewrite.guard_fail={mode}）")
        return None

    def _doing_now(self) -> str:
        """日程里她这会儿在做的事（两小时内开始的那件）；没有 → ''。"""
        life = parts.find("doing_now")
        try:
            return str(life.doing_now() or "") if life is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    async def _busy_line(self, event: Turn, ctx: list[str], title: str, kind: str) -> str:
        """回不成正经的话（核对全拦、改错也没成；私聊里大脑两遍都没给出指导）：让回复器说一句“这会儿在忙，等下再好好回”
        （在忙什么取日程），不说固定的句子。回复器不行 → ''。"""
        doing = self._doing_now()
        plan = {"局面": f"{title}说了最后这句，她想好好回，可一时没整理好",
                "要表达的": [f"解释：这会儿在忙（{doing}）" if doing else "解释：这会儿有点忙",
                          f"答应：等一下再好好回{title or '对方'}刚才说的"]}
        new = await self._write(ctx, plan, kind, title)
        return (new or "").strip()

    async def polish(self, draft: str, ctx: list[str] | None = None, said: str = "", title: str = "兄长大人",
                     kind: str = "私聊", split: bool = True) -> str:
        """给插件主动发的话用（kaju_basics 刷到视频想跟兄长说；qzone_post 的说说 kind="说说"）：私聊开着就过一遍
        草稿整理成指导（_plan_from_draft）+ 回复器 + 核对，再按聊天节奏分行（split=False 不分行）。
        ctx 是"兄长大人：…""佳树：…"这样的上下文行；said 是触发这句话的事（给核对看）。任何一步不行就用原稿。
        只发回复器的话（writer_only，说说除外）：不用原稿——核对都没过按 guard_fail，整理不出指导 / 回复器没写成就返回 ''
        （调用的地方这次就不说）。"""
        text = (draft or "").strip()
        cfg = self._sec("rewrite")
        strict = self.writer_only() and kind != "说说" and cfg.get("enable", False) and cfg.get("private", True)
        why = rewrite.skip_reason(text, int(cfg.get("max_chars", 400))) if text else "空"
        if strict and why and why != "空" and "[SKIP" not in text.upper():
            why = ""  # 带链接 / 太长 / 中文少：以前直接发原稿，现在照样交给回复器
        if text and cfg.get("enable", False) and cfg.get("private", True) and not why:
            last = ""  # 回复器写出来、但核对没过的最后一遍
            selection = replyer.SELECTION.set(replyer.SelectionState(source={"text": said}, titles=(title,)))
            try:
                wtitle = "" if kind == "说说" else title
                plan = await self._plan_from_draft(list(ctx or []), text, kind, wtitle)
                tries = self._tries() if plan else 0
                for attempt in range(tries):  # 照指导写没过就拿同一份指导再写一次（同 _rewrite_reply）
                    new = await self._write(list(ctx or []), plan, kind, wtitle, text)
                    if not (new and (strict or new.strip() != text) and
                            (cfg.get("guard", True) or not rewrite.needs_title_guard(new, title, kind))):
                        continue
                    if rewrite.relative_date_error(text, new):
                        continue
                    ok = True
                    if cfg.get("guard", True):
                        try:
                            res = await self._guard(said, text, new, title, list(ctx or []))
                        except Exception:  # noqa: BLE001
                            last = ""
                            raise
                        ok = not res[0]
                        if ok and rewrite.added_opener(new, text) and len(res) > 2 and not res[2]:
                            new = rewrite.strip_opener(new)
                    if ok:
                        self.log.info(f"kaju_style: 主动的话重说{f'（第 {attempt + 1} 遍）' if attempt else ''} "
                                    f"{text[:30]!r} -> {new[:30]!r}")
                        text, last = new, ""
                        break
                    last = new
                else:
                    if strict:
                        send_last = self._guard_fail_mode() == "send_writer"
                        if last:
                            self.log.info(f"kaju_style: 主动的话核对 {tries} 遍都没过，"
                                          f"{'发最后一遍' if send_last else '这次不说'} {last[:30]!r}")
                        text = last if send_last else ""
            except Exception as e:  # noqa: BLE001
                if strict:
                    self.log.info(f"kaju_style: 主动的话没写成（这次不说） {type(e).__name__}: {e}")
                    text = last if self._guard_fail_mode() == "send_writer" else ""
                else:
                    self.log.info(f"kaju_style: 主动的话没重说成（用原稿） {type(e).__name__}: {e}")
            finally:
                replyer.SELECTION.reset(selection)
        elif strict and text:
            text = ""  # 只剩 [SKIP]
        if text and split and self._sec("rhythm").get("enable", True):
            text = self._restyle(text)
        return text

    async def say_plan(self, plan: dict, ctx: list[str] | None = None, said: str = "", title: str = "兄长大人",
                       kind: str = "私聊", split: bool = True) -> str:
        """主动发消息直出通道：直接收结构化 plan 交给回复器，跳过「先写散文再 _plan_from_draft」二次规划。"""
        cfg = self._sec("rewrite")
        if not plan or not cfg.get("enable", False):
            return ""
        wtitle = "" if kind == "说说" else title
        ref = brain.reference(plan)
        selection = replyer.SELECTION.set(replyer.SelectionState(source={"text": said}, titles=(title,)))
        try:
            new = await self._write(list(ctx or []), plan, kind, wtitle, ref)
            if not new:
                return ""
            bad, why = voice_guard.deterministic_check(ref, new, title=wtitle, kind=kind)
            if bad:
                self.log.info(f"kaju_style: 主动计划回复未过确定性检查（{why}）")
                return ""
            if split and self._sec("rhythm").get("enable", True):
                new = self._restyle(new)
            return new.strip()
        finally:
            replyer.SELECTION.reset(selection)

    async def say_from_card(self, event: Turn, points: list[str], emotion: str = "平常",
                            attitude: str = "平常", reply_to: str = "", said: str = "") -> str:
        """插件要她先说一句（kaju_basics 看视频前"先去看"）：不用主模型起草，插件给的要点直接拼成指导交给回复器，
        说法每次由回复器按上下文定（不从固定的几句里挑）。回复器没写成、写出来不像话 → ''（就不说）。
        emotion / attitude 是第一版卡留下的参数，现在不用（留着，调用的插件不用改）。"""
        cfg = self._sec("rewrite")
        if not cfg.get("enable", False) or not points:
            return ""
        title = self._titles(event)[0]
        kind = "群聊" if event.get_group_id() else "私聊"
        ctx = [f"{title}：{said}"] if said else []
        about = f"，接的是“{reply_to}”" if reply_to else ""
        plan = {"局面": (f"{title}说了上面这句{about}，轮到她回" if said else f"轮到她对{title}开口"),
                "要表达的": list(points)}
        new = await self._write(ctx, plan, kind, title)
        if not new:
            return ""
        if self._sec("rhythm").get("enable", True):
            new = self._restyle(new)
        self.log.info(f"kaju_style: 照要点写了一句 {new[:30]!r}")
        return new.strip()

    async def rewrite_reply(self, event: Turn, resp: Answer):
        """外面这层只负责记录（records.py）：重说本身在 _rewrite_reply。"""
        rec = self._rec.begin("reply", event, resp)
        replyer_ctx = _REPLYER_CTX.set(None)
        how = _HOW.set("")
        said = _SAID.set("")
        try:
            await self._rewrite_reply(event, resp)
        finally:
            _REPLYER_CTX.reset(replyer_ctx)
            _HOW.reset(how)
            _SAID.reset(said)
            if event.get_extra("_ks_chime_expired") and (restore := event.get_extra("_chime_restore")):
                await restore()
                self.log.info("kaju_style: 插话已过时或有新的点名，这次不发")
            self._rec.end(rec, getattr(resp, "completion_text", "") or "",
                          used=event.get_extra("kaju_style_rewritten") is not None, event=event)

    async def _rewrite_reply(self, event: Turn, resp: Answer):
        cfg = self._sec("rewrite")
        umo = event.unified_msg_origin
        window = max(1, replyer._number(cfg, "shape_window", 8))
        recent = list(self._sent_of(umo))[-window:]
        mine, names = self._titles(event)
        titles = tuple(dict.fromkeys((*names, mine, event.get_extra("_ks_rw_title") or "", "兄长大人")))
        state = replyer.SelectionState(
            source=event.get_extra("_ks_rw_example_source"), titles=titles,
            recent_shapes=tuple(routine.signature(text, titles=titles) for text in recent),
            recent_ids=tuple(i for batch in self._example_ids[umo] for i in batch))
        token = replyer.SELECTION.set(state)
        try:
            from kaju_core.infra.embed import turn_scope

            with turn_scope(event):
                await self._rewrite_with_selection(event, resp, state, recent, window)
        finally:
            replyer.SELECTION.reset(token)

    def _take_context(self, event, resp, strict):
        ctx = event.get_extra("_ks_rw_ctx")
        if not ctx:
            if not strict:
                return
            # 这一轮没记上下文（rewrite_snapshot 没跑到 / 出错）：只拿对方这句给回复器
            title0 = event.get_extra("_ks_rw_title") or self._titles(event)[0]
            ctx = [f"{title0}：" + (event.message_str or "").replace("\n", " / ")[:160]]
            event.set_extra("_ks_rw_title", title0)
            self.log.info("kaju_style: 这一轮没记上下文，只拿对方这句给回复器")
        event.set_extra("_ks_rw_ctx", None)  # 一轮只写一次
        event.set_extra("_ks_rw_done", True)
        _REPLYER_CTX.set(event.get_extra("_ks_rw_replyer") or None)  # 回复器看的前文（群聊 50 行、私聊 20 行）
        _HOW.set(event.get_extra("_ks_how") or "")
        _SAID.set(ctx[-1])
        if self._optional_reply_expired(event):
            self._hush(event, resp)
            return
        return ctx

    def _queued_context(self, event):
        queued_ctx = []
        for row in self._queued_replies(event):
            queued_ctx.append(self._own_ctx_line(row))
            if (rich := _REPLYER_CTX.get()) and not any(
                f"{replyer.ME_LABEL}：{longctx._clean(row['x'])}" in old for old in rich
            ):
                _REPLYER_CTX.set([*rich, f"{row.get('t', '')} {replyer.ME_LABEL}：{longctx._clean(row['x'])}"])
        return queued_ctx

    @staticmethod
    def _rewrite_timeout(event, cfg, strict):
        # 已经回晚了（模型卡过、群里排着队）：写 + 核对还要 3~4 秒，先把话发出去（只发回复器的话时不跳过）
        try:
            late = 0.0 if strict else float(cfg.get("skip_when_late", 25) or 0)
            arrived = float(event.get_extra("_kaju_quote_t") or 0)  # kaju_basics 记的这条消息到达时间
        except (TypeError, ValueError):
            late, arrived = 0.0, 0.0
        if late > 0 and (event.get_extra("_kaju_felt") or event.get_extra("kaju_docs_read")):
            # 这一轮她是看完视频 / 听完歌 / 读完文件才回的：等的时间本来就花在看上，不算"回晚了"。
            late = 0.0
        return arrived, late

    async def _brain_guidance(self, event, resp, draft, kind, ctx, queued_ctx, recent):
        plan = brain.parse(draft)
        if plan is not None and kind != "群聊" and not plan.get("局面"):
            plan = None  # 私聊一律回：只写了“不回”不算
        self._rec.note("brain", {"plan": plan, "raw": None if plan else draft[:500]})
        if event.get_extra("_chime_in") is True:
            verdict = plan["回不回"] if plan else "无有效指导"
            self.log.info(f"kaju_style: 主动插话大脑初判 {verdict}")
        if plan is None:
            self.log.info(f"kaju_style: 大脑没给出指导，拿同一份材料再问一遍 {draft[:60]!r}")
            brain_pid = event.get_extra("_kaju_brain_pid") if hasattr(event, "get_extra") else ""
            if brain_pid:
                try:
                    note = self.body.find("note_task_result")
                    if note is not None:
                        note.note_task_result(str(brain_pid), False, 0.0, "大脑未输出JSON", big=True)
                except Exception:  # noqa: BLE001
                    pass
            plan = await self._rethink(event, draft)
        elif kind == "群聊":  # 想的时候群里又来了：重想一遍（11-18 晚）
            plan = await self._replan(event, plan)
            more = event.get_extra("_ks_replan_ctx")
            if more:
                ctx = list(ctx) + list(more)
        if self._optional_reply_expired(event):
            self._hush(event, resp)
            return
        if plan and plan.get("回不回") != "不回" and not event.get_extra("_ft_calls"):
            plan = continuation.focus_memory(plan, event.message_str or "", recent)
        if plan is not None and kind == "群聊" and plan.get("回不回") != "不回":  # 没人叫她的轮次：发之前单独把一下关
            plan = await self._action_judge(event, plan, [*ctx, *queued_ctx])
            if plan.get("回不回") == "回" and (updates := event.get_extra("_ks_chime_updates")):
                ctx = [*ctx, *updates]
                if rich := _REPLYER_CTX.get():
                    _REPLYER_CTX.set([*rich, *updates])
        return plan, ctx

    async def _missing_guidance(self, event, resp, ctx, title, kind, draft, state):
        busy = ""
        if kind != "群聊":  # 11-21 兄长：私聊说一句在忙（群里照旧不说）
            try:
                busy = await self._busy_line(event, ctx, title, kind)
            except Exception as e:  # noqa: BLE001
                self.log.info(f"kaju_style: 说在忙那句也没写成 {type(e).__name__}: {str(e)[:60]}")
        if busy:
            self.log.warning(f"kaju_style: 大脑两遍都没给出指导，先说一句在忙 {busy[:40]!r}")
            event.set_extra("kaju_style_busy", True)
            event.set_extra("_ks_example_ids", state.used_ids)
            resp.completion_text = busy
            event.set_extra("kaju_style_rewritten", {"draft": draft, "new": busy})
            return
        self.log.warning(f"kaju_style: 大脑两遍都没给出指导，{'群里' if kind == '群聊' else ''}这次不说")
        event.set_extra("kaju_style_rewritten", {"draft": draft, "new": ""})  # 历史里别留下它写的东西
        self._hush(event, resp)

    async def _prepare_rewrite(self, event, resp, state, recent) -> _RewriteTurn | None:
        if getattr(resp, "tools_call_name", None) or event.get_extra("_ks_rw_done") or getattr(resp, "role", "") == "err":
            return  # 报错不是指导（主模型全挂时由 hush_model_error 处理）
        strict = self.writer_only() and self._rewrite_on(event)
        ctx = self._take_context(event, resp, strict)
        if not ctx:
            return None
        queued_ctx = self._queued_context(event)
        cfg = self._sec("rewrite")
        arrived, late = self._rewrite_timeout(event, cfg, strict)
        if late > 0 and arrived and time.time() - arrived > late:
            self.log.info(f"kaju_style: 写的这层跳过（这条已经等了 {time.time() - arrived:.0f}s，先快点回）")
            return
        title = event.get_extra("_ks_rw_title") or ""
        kind = "群聊" if event.get_group_id() else "私聊"
        brain_turn = bool(event.get_extra("_ks_brain"))
        raw = getattr(resp, "completion_text", "") or ""
        # 原生选图直接解析 JSON，不能把字段里的 &&分类&& 拆出来贴回正文。
        draft, tags = (raw, []) if brain_turn and cfg.get("emoji") == "replyer" else rewrite.split_tags(raw)
        plan = None
        if brain_turn:  # 主模型这一轮当的是大脑：回来的应该是 JSON 指导（brain.py）
            result = await self._brain_guidance(event, resp, draft, kind, ctx, queued_ctx, recent)
            if result is None:  # 已过期，不能再调用忙碌回复
                return None
            plan, ctx = result
        elif not draft.strip() or "[SKIP" in draft.upper():
            if strict:  # 这一轮没换成大脑、主模型自己说了不回
                self._hush(event, resp)
            return
        else:  # 这一轮没换成大脑（换提示时出错）：回来的是她的话的草稿，整理成指导
            try:
                plan = await self._plan_from_draft(ctx, draft, kind, title)
            except Exception as e:  # noqa: BLE001
                self.log.info(f"kaju_style: 草稿整理成指导没成 {type(e).__name__}: {str(e)[:60]}")
        if plan is None:
            if strict:
                await self._missing_guidance(event, resp, ctx, title, kind, draft, state)
            return None
        if kind == "群聊" and event.get_extra(brain.AT_ADD_KEY):  # 工具要这条一定 @ 谁（被骚扰找兄长）：回复器和核对也知道
            plan = {**plan, "@": list(dict.fromkeys([*(a.get("label") or "兄长大人" for a in event.get_extra(brain.AT_ADD_KEY)),
                                                     *(plan.get("@") or [])]))[:2]}
        excluded = set()
        if mismatch := event.get_extra("kaju_topic_mismatch"):
            plan, excluded = voice_guard.focus_plan(plan, *mismatch, event.get_extra("kaju_visible_diary") or "")
        event.set_extra("_ks_plan", plan)  # follow_through 看“答应：…”有没有真做（11-19：答应“去查 Hoody”却没调工具）
        if kind == "群聊" and plan.get("回不回") == "不回":
            if event.get_extra("_chime_in") is True or str(cfg.get("planner_skip", "log")) == "group":
                self.log.info(f"kaju_style: 群聊最终不回 {plan.get('局面', '')[:40]!r}")
                event.set_extra("kaju_style_rewritten", {"draft": draft, "new": ""})  # 历史里别留下 JSON
                self._hush(event, resp)
                return
            self.log.info(f"kaju_style: 大脑说群里这句可以不回（只记，照样回） {plan.get('局面', '')[:40]!r}")
        if self._optional_reply_expired(event):
            self._hush(event, resp)
            return
        draft = brain.reference(plan)  # 核对、改错拿“大脑定下的意思”当草稿比
        ctx = [*ctx, *queued_ctx]
        talk = None
        if brain_turn and not event.get_extra("_ft_calls"):
            talk = continuation.recent(ctx, _SAID.get(), plan, rich=_REPLYER_CTX.get(), group=kind == "群聊")
        state.talk = talk
        return _RewriteTurn(event, resp, cfg, strict, ctx, kind, title, plan, draft, excluded, tags, arrived, late)

    async def _check_reply(self, turn: _RewriteTurn, new, recent):
        """核对前仍取最新排队消息，核对异常和明确拒绝交给调用方分别处理。"""
        event, cfg, draft = turn.event, turn.cfg, turn.draft
        title, kind = turn.title, turn.kind
        date_error = rewrite.relative_date_error(draft, new)
        if date_error:
            return True, date_error, True
        if not cfg.get("guard", True):
            return False, "", True
        latest = [self._own_ctx_line(r) for r in self._queued_replies(event)]
        check_ctx = [*turn.ctx, *(line for line in latest if line not in turn.ctx)]
        aligned_ctx = voice_guard.align_guard_context(_REPLYER_CTX.get(), check_ctx, limit=12)
        if cfg.get("guard_mode") == "conditional":
            receipts = event.get_extra("_ft_calls") or []
            bad, why = voice_guard.deterministic_check(
                draft, new, title=title, kind=kind, tool_receipts=receipts, recent_replies=recent,
            )
            if bad:
                return True, why, True
            risky, _ = voice_guard.needs_llm_guard(
                tool_receipts=receipts, plan=turn.plan, draft=draft, candidate=new, title=title, kind=kind,
            )
            if not risky and event.get_extra("kaju_memory_check") is None:
                return False, "", True
        return await self._guard_turn(event, draft, new, title, aligned_ctx)

    def _rank_reply(self, turn, new, state, recent, window, attempt, again):
        event, cfg = turn.event, turn.cfg
        # 发之前查套路（routine.py）：off 不查 / log 只记不拦（默认）/ on 撞了再写一遍，两遍里挑撞得少的
        routine_mode = str(cfg.get("routine", "log") or "off")
        shape_mode = cfg.get("shape_retry", "log")
        hits = self._routine_hits(event, new, routine_mode) if routine_mode != "off" else []
        risk = routine.shape_risk(new, recent, titles=state.titles, window=window,
                                  streak_high=replyer._number(cfg, "shape_streak_high", 4),
                                  density_high=replyer._number(cfg, "shape_density_high", 6))
        if shape_mode != "off":
            self._rec.note("shape", {**vars(risk), "mode": shape_mode, "attempt": attempt})
        shape_retry = (shape_mode == "on" and risk.level == "high"
                       and not event.get_extra("_chime_in") and _HOW.get() != "插话")
        retry = again and (shape_retry or (hits and routine_mode == "on"))
        if hits or shape_retry:
            self.log.info(f"kaju_style: 套路 {hits} 结构 {risk.level}{'，再写一次' if retry else ''}")
        lexical = any(h.startswith(("same:", "opener:")) for h in hits)
        severity = {"none": 0, "low": 1, "medium": 2, "high": 3}[risk.level] if shape_mode == "on" else 0
        rank = (clean_reply(new) in recent, lexical, severity,
                sum(not h.startswith(("same:", "opener:")) for h in hits), attempt)
        return hits, rank, retry

    async def _retry_reply(self, turn, state, writer_plan, echo_retry, echo_backup, fallback):
        if turn.late > 0 and turn.arrived and time.time() - turn.arrived > turn.late:
            self.log.info("kaju_style: 来不及再写一次了" + fallback)
            return None
        if echo_retry:
            state.exclude_ids = state.used_ids
            if state.talk:
                writer_plan = state.talk.focus(turn.plan, retry=True)
        try:
            new = await self._write(turn.ctx, writer_plan, turn.kind, turn.title, turn.draft)
        except Exception as e:  # noqa: BLE001
            self.log.info(f"kaju_style: 再写一次没回{fallback} {type(e).__name__}: {e}")
            if echo_backup is None:
                return None
            new = ""
        if echo_backup and (not new or any(n in new for n in turn.excluded)):
            new, state.used_ids = echo_backup
        return new

    async def _rejected_reply(self, turn, flagged, flagged_why, tries):
        event, ctx, draft, title, kind = turn.event, turn.ctx, turn.draft, turn.title, turn.kind
        mode = self._guard_fail_mode()
        guard_failed = flagged_why.startswith("核对失败") or flagged_why == "核对结果读不懂"
        repeated = "重复" in flagged_why
        if mode == "send_writer" and not (rewrite.relative_date_error(draft, flagged[0]) or guard_failed or repeated):
            event.set_extra("_ks_guard_rejected", True)
            self.log.info(f"kaju_style: 核对 {tries} 遍都没过，发最后一遍")
            return flagged
        if not repeated:
            return await self._after_all_rejected(event, ctx, draft, flagged, flagged_why, title, kind, tries, mode,
                                                  can_repair=not guard_failed)

    async def _select_reply(self, turn, state, recent, window, writer_plan, new):
        """本地去重、核对、句式检查共用同一重试预算。保留上一份通过核对的候选和它的样例。"""
        event, resp, cfg, strict = turn.event, turn.resp, turn.cfg, turn.strict
        talk, draft, title, kind = state.talk, turn.draft, turn.title, turn.kind
        tries = self._tries()
        held_rank = None
        winner_ids = ()
        held = None  # 核对过了、但撞了套路的那一遍 (new, hits, attempt, t1)：再写的那遍不行就发它
        done = None  # 最后要发的那一遍
        flagged = None  # 只发回复器的话：核对没过、但总归是回复器写的最后一遍
        flagged_why = ""  # 那一遍核对说的问题（改错用）
        echo_retry = False  # 本地检测和核对共用一次重写机会
        echo_backup = None  # 尚未核对，第二遍没写成时仍须走下方同一条核对路径
        fallback = "" if strict else "（发原话）"
        for attempt in range(tries):
            if self._optional_reply_expired(event):
                self._hush(event, resp)
                return
            again = attempt + 1 < tries and held is None and not echo_retry
            if attempt:
                new = await self._retry_reply(turn, state, writer_plan, echo_retry, echo_backup, "" if held else fallback)
                if new is None:
                    break
            if new and any(n in new for n in turn.excluded):
                if again:
                    continue
                break
            if not new or (not strict and new.strip() == draft.strip()):
                why = "一样" if new else "不像回复"
                self.log.info(f"kaju_style: 写的结果不用（{why}）{'，再写一次' if again else ''}")
                if again:
                    continue
                break
            if talk and (cut := talk.trim(new)) != new:
                retry_echo = not cut and not attempt and again
                self._rec.note("continuation", {"attempt": attempt, "removed": len(new) - len(cut),
                                                "full": not cut, "retry": retry_echo})
                if cut:
                    new = cut
                elif retry_echo:
                    echo_retry = True
                    echo_backup = (new, state.used_ids)
                    continue
                elif held:
                    break
                elif event.get_extra("_chime_in"):
                    self._hush(event, resp)
                    return
                else:
                    again = False
            if rewrite.needs_title_guard(new, title, kind) and not cfg.get("guard", True) and not strict:
                self.log.info(f"kaju_style: 兄长称呼需要核对但核对未启用（发原话） {new[:40]!r}")
                break
            t1 = time.time()
            try:
                res = await self._check_reply(turn, new, recent)
                errored = False
            except Exception as e:  # noqa: BLE001
                res, errored = (True, f"核对失败 {type(e).__name__}"), True
            bad, what = res[0], res[1]
            if bad:
                if event.get_extra("_chime_in") is True and "重复" in what:
                    self._hush(event, resp)
                    return
                if strict:
                    flagged = (new, [], attempt, t1)
                    flagged_why = what
                if again and not errored and not (attempt and "重复" in what):
                    echo_retry = "重复" in what
                    self.log.info(f"kaju_style: 核对没过（{what}），再写一次 {new[:40]!r}")
                    continue
                self.log.info(f"kaju_style: 核对没过（{'' if held or strict else '发原话：'}{what}） {new[:40]!r}")
                break
            op = rewrite.added_opener(new, draft)
            if op and len(res) > 2 and not res[2]:
                new = rewrite.strip_opener(new)
                self.log.info(f"kaju_style: 开头「{op}」不合场合，去掉")
            hits, rank, retry = self._rank_reply(turn, new, state, recent, window, attempt, again)
            if retry:
                held = (new, hits, attempt, t1)
                held_rank = rank
                winner_ids = state.used_ids
                state.exclude_ids = state.used_ids
                state.recent_shapes += (routine.signature(new, titles=state.titles),)
                continue
            if held is None or rank < held_rank:
                done = (new, hits, attempt, t1)
                winner_ids = state.used_ids
            break
        done = done or held
        if not done and flagged and not echo_retry:
            done = await self._rejected_reply(turn, flagged, flagged_why, tries)
        if not done:
            if strict:
                self.log.warning("kaju_style: 回复器这一轮一句也没写成（这次不说）")
                self._hush(event, resp)
            return
        return done, winner_ids

    async def _rewrite_with_selection(self, event, resp, state, recent, window):
        """主模型这一轮当大脑：回来的 JSON 指导交给回复器写，核对没问题才换上。
        大脑没给出能用的指导 → 同一份材料再问它一遍（_rethink）；还不行，私聊说一句在忙、群里不说（11-21 兄长定）。
        只发回复器写的话（writer_only，默认，2026-11-13）：主模型回的东西本身从不发出去；核对几遍都没过按 guard_fail 处理。
        writer_only 关了，没指导时才照发主模型的原话。"""
        turn = await self._prepare_rewrite(event, resp, state, recent)
        if turn is None:
            return
        ctx, plan, draft, kind, title = turn.ctx, turn.plan, turn.draft, turn.kind, turn.title
        talk = state.talk
        writer_plan = talk.focus(plan) if talk else plan
        if writer_plan != plan:
            self._rec.note("continuation", {"focused": True})
        t0 = time.time()
        try:
            new = await self._write(ctx, writer_plan, kind, title, draft)
        except Exception as e:  # noqa: BLE001
            if turn.strict:
                self.log.warning(f"kaju_style: 回复器这边没回（这次不说） {type(e).__name__}: {e}")
                self._hush(event, resp)
                return
            self.log.warning(f"kaju_style: 回复器这边没回（发原话） {type(e).__name__}: {e}")
            return
        selection = await self._select_reply(turn, state, recent, window, writer_plan, new)
        if selection is None:
            return
        done, winner_ids = selection
        new, _, attempt, t1 = done
        if self._optional_reply_expired(event):
            self._hush(event, resp)
            return
        new = await self._pick_emoji(event, new, plan, ctx)
        if self._optional_reply_expired(event):
            self._hush(event, resp)
            return
        event.set_extra("_ks_example_ids", state.used_ids if event.get_extra("kaju_style_busy") else winner_ids)
        resp.completion_text = rewrite.with_tags(new, turn.tags)
        ats = self._note_at(event, plan) if kind == "群聊" else []
        head = "".join(f"@{n} " for _, n in ats)  # 历史里也记上她 @ 了谁（下一轮大脑知道已经叫过了）
        event.set_extra("kaju_style_rewritten", {"draft": draft, "new": head + resp.completion_text})
        how = "照指导写" + (f"（第 {attempt + 1} 遍）" if attempt else "")
        self.log.info(f"kaju_style: {how} {t1 - t0:.1f}s + 核对 {time.time() - t1:.1f}s {draft[:30]!r} -> {new[:30]!r}")

    async def rewrite_history(self, event: Turn, run_context, response: Answer):
        """历史里存的是重说之前的那版（回复钩子之前就写好了）：换成真正发出去的。"""
        done = event.get_extra("kaju_style_rewritten")
        if not done:
            return
        try:
            msgs = run_context.messages
            if not msgs or msgs[-1].role != "assistant":
                return
            msg = msgs[-1]
            if isinstance(msg.content, str):
                msg.content = done["new"]
            elif isinstance(msg.content, list):
                for part in msg.content:
                    if getattr(part, "type", None) == "text" and getattr(part, "text", None):
                        part.text = done["new"]
                        break
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"kaju_style: 历史里没换成重说后的回复: {e!r}")

    # ------------------------------------------------------------ 收到回复后
    async def after_reply(self, event: Turn, resp: Answer):
        text = getattr(resp, "completion_text", "") or ""
        if getattr(resp, "tools_call_name", None) or not text.strip():
            return
        reply = clean_reply(text)
        if (reply and not getattr(event, "is_stopped", lambda: False)()
                and not reply.startswith("[SKIP") and getattr(resp, "role", "") != "err"
                and not event.get_extra("_ks_guard_rejected") and not event.get_extra("_ks_chime_expired")
                and event.get_extra("_ks_pending_reply") is None):
            event.set_extra("_ks_pending_reply", reply)

    def _confirm_reply(self, event: Turn, sent: str | None) -> None:
        """None 表示宿主没有分段回执。空字符串表示没有文字发出。"""
        pending = event.get_extra("_ks_pending_reply")
        event.set_extra("_ks_pending_reply", "")
        self._rec.delivered(event, sent)
        if not pending:
            return
        reply = pending if sent is None else clean_reply(sent)
        if not reply:
            return
        if self._is_late() and NAG_WORDS.search(reply):
            self._record_nag(event)
        umo = event.unified_msg_origin
        self._example_ids[umo].append(tuple(event.get_extra("_ks_example_ids") or ()))
        self._replies[umo].append(reply)
        self._sent_of(umo).append(reply)

    # ------------------------------------------------------------ 聊天节奏
    def _max_lines(self) -> int:
        try:
            return int(self._sec("rhythm").get("max_lines", 4))
        except (TypeError, ValueError):
            return 4

    def _restyle(self, text: str, event: Turn | None = None) -> str:
        cfg = self._sec("rhythm")
        try:
            split_max = int(cfg.get("split_max_lines", 5))
            long_line = int(cfg.get("split_long", 0))
        except (TypeError, ValueError):
            split_max, long_line = 5, 0
        if event is not None and (event.get_extra("kaju_style_concrete") or event.get_extra("kaju_style_rewritten")):
            split_max = 0  # 聊作品时 / 重说层说的完整句子：不在逗号处拆
        return restyle(text, self._max_lines(), split_max, long_line)

    def _model_error_texts(self) -> list[str]:
        """主模型全挂时 AstrBot 自己发的那句：人设里的 custom_error_message（正本 kaju_data\\self\\persona\\persona.json）。"""
        try:
            with open(os.path.join(paths.self_dir("persona"), "persona.json"), encoding="utf-8") as f:
                msg = (json.load(f) or {}).get("custom_error_message") or ""
            return [msg.strip()] if msg.strip() else []
        except Exception:  # noqa: BLE001
            return []

    async def hush_model_error(self, event: Turn):
        """只发回复器的话（2026-11-13）：主模型连后备都失败时，AstrBot 会直接发人设里的固定句子
        （“唔…佳树刚才走神了…”）或“LLM 响应错误: …”。这句不是回复器写的 → 不发，DeepSeek 告诉兄长。"""
        if not self.writer_only():
            return
        result = event.get_result()
        if not result or not result.chain or result.is_llm_result():
            return
        text = "".join(getattr(c, "text", "") or "" for c in result.chain if type(c).__name__ == "Plain").strip()
        if not text:
            return
        if not (MODEL_ERROR.match(text) or text in self._model_error_texts()):
            return
        self.log.warning(f"kaju_style: 主模型全挂了，AstrBot 要发的报错这次不发 {text[:60]!r}")
        self.notify_model_down()
        for name in ("clear_result", "stop_event"):
            fn = getattr(event, name, None)
            if fn is not None:
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass

    async def restyle_outgoing(self, event: Turn):
        if not self._sec("rhythm").get("enable", True):
            return
        result = event.get_result()
        if not result or not result.chain or not result.is_llm_result():
            return
        for comp in result.chain:
            if type(comp).__name__ == "Plain" and comp.text:  # 文字段
                new = self._restyle(comp.text, event)
                if new != comp.text:
                    self.log.info(f"kaju_style: 节奏 {comp.text[:40]!r} -> {new[:40]!r}")
                    comp.text = new

    async def restyle_history(self, event: Turn, run_context, response: Answer):
        """把存进历史的那条回复也改掉，模型就不会从上下文里学回句号。"""
        if not self._sec("rhythm").get("enable", True):
            return
        try:
            msgs = run_context.messages
            if not msgs or msgs[-1].role != "assistant":
                return
            msg = msgs[-1]
            if isinstance(msg.content, str):
                msg.content = self._restyle(msg.content, event)
            elif isinstance(msg.content, list):
                for part in msg.content:
                    if getattr(part, "type", None) == "text" and getattr(part, "text", None):
                        part.text = self._restyle(part.text, event)
        except Exception as e:  # 历史没改成不影响发送
            self.log.warning(f"kaju_style: 历史节奏改写失败: {e}")
