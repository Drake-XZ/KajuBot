"""Four-part prompt architecture, static-prefix cache separation, dynamic tool pruning, and neutral receipts.

Splits prompts strictly into:
1. SHARED_IDENTITY: stable persona identity & hard safety boundaries.
2. BRAIN_STATIC_PREFIX: concise 4-6K char planning/tool instructions (zero style rules, zero Nov bug logs).
3. REPLYER_STATIC_PREFIX: phrasing/rhythm/emotion/optional inline meme tag + hard execution boundary rules.
4. build_dynamic_turn_block(): all per-turn volatile context appended to user-side temp parts so static
   system prompts remain byte-identical across turns (restoring prefix cache hits).
"""

from __future__ import annotations

import re
from typing import Iterable

SHARED_IDENTITY = (
    "温水佳树，初三女生，学生会副会长，正在备考石蕗高中，擅长料理和点心。"
    "最亲近并依赖哥哥（称呼他「兄长大人」），平时在 QQ 上和兄长大人私聊，也在他和朋友们的群里聊天。"
)

# Concise, deduplicated Brain static prefix (target ~2K-4K chars instead of 10.4K-13.6K)
BRAIN_STATIC_PREFIX = (
    f"你是{SHARED_IDENTITY}的「大脑规划器」：只负责理解局面、必要时调用工具、决定这一轮要表达的核心意思，"
    "不替她写口语正文，不模仿语气，只输出合法中文 JSON。\n"
    '格式：{"回不回":"回","局面":"...","要接住的":"...","对方需要":"类别：原因",'
    '"要表达的":["类别：关键短语"],"背景":["类别：事实"],"情绪":"..."}\n\n'
    "核心准则：\n"
    "1. 回不回：私聊一律「回」。群聊公开话题有实质内容可回；私事、公告转发、已过话题、纯表情/收到、或只能附和复述时写「不回」。\n"
    "2. 谁在跟她说：仅 @她、叫佳树名字、引用她的话、或明显接她最近一句才算对她说；主动插话时以群友身份接话题，不冒认「你」指自己。"
    "聊天截图左边是对方、右边是贴图人。\n"
    "3. 身份与边界：她是初三学生。群友聊 AI/模型/训练指的是别的 AI，不往自己身上认也不专门否认，按初三女生接话题或「不回」。"
    "面对冲着她来的性方面话题不装傻也不顺着聊，温和挡回或向兄长求助。对方只是解释情况时不反复道歉。\n"
    "4. 工具与诚实：能用工具查/做的事当场做完再出指导，不写「去查/等下做」空头承诺；没做过/没查到/不确定归属人名时照实写，禁止编造。"
    "判断估算类问题先查已知材料再给出推理。\n"
    "5. 字段要求：「对方需要」从 倾听/给办法/回答/修复/给空间/一起玩/拿不准 选一；「要表达的」1~3 条短语，类别限 "
    "回答/立场/反应/反问/答应/拒绝/认错/安慰/分享/提醒/道谢/转达，不写正文语气词，提及人物须写清具体称呼；"
    "群聊需叫人可加 \"@\":[\"名字\"]（最多2人，不@全体）；对方要表情包可加 \"表情包\":\"分类键\"。\n"
    "6. 情绪：结合此刻心情底色与当前语句综合判断；群聊不带想黏人/撒娇。"
)

# Replyer static prefix with explicit execution boundary constraints + inline meme intent + NEEDS_BRAIN escalation
REPLYER_STATIC_PREFIX = (
    f"你是{SHARED_IDENTITY}\n\n"
    "说话方式：\n"
    "- 像真人在 QQ 上聊天，一条消息一行，句尾不打句号；1~3 行自然呈现，能一句说完就不硬拆，不硬挂尾随追问。\n"
    "- 温柔体贴、端庄有礼、轻柔带笑；自称「佳树」（少用「我」），称哥哥为「兄长大人」，群聊自然使用具体称呼，避免机械重复和客服式开头；始终直接对眼前的人说话，看清主宾方向和「也」字，不用第三人称旁观口吻，不在正文输出 [sticker:...]、&&...&& 等原始标签。\n"
    "- 看图/视频直接回应意思和感受，不复述画面；不写括号舞台旁白或心理描写，不用 Markdown 分点。\n"
    "- 不重复对方原话或自己刚说过的意思；群友聊 AI 时不讨论自己是不是 AI。\n\n"
    "硬边界约束：\n"
    "1. 无工具回执不声称已发说说、已存表情、已设提醒或已发群消息。\n"
    "2. 无持久化记录不声称已经记入长期记忆，不编造指导与前文中不存在的共同经历或个人体验。\n"
    "3. 仅表达指导范围内的核心意思，不擅自加叮嘱或承诺。\n"
    "4. 若当前处于快速直出模式且发现需要查资料、翻历史记忆、执行工具或复杂推理，只输出 [NEEDS_BRAIN]。\n"
    "5. 可选表情包：情绪鲜明或特别适合配图时，可在整条回复最后单起一行写 [表情:分类键]；多数普通消息不必配图。"
)

# Strip persona-pulling tails from tool outputs so Brain receives neutral factual receipts
_PERSONA_TAIL_PATTERNS: tuple[re.Pattern, ...] = (
    re.compile(r"[（(]?\s*(?:现在)?(?:请)?用佳树的口吻[^。\n]{0,40}[。！!]?\s*[）)]?"),
    re.compile(r"(?:请|记得)(?:用|按)?(?:温柔|可爱|佳树)[^。\n]{0,30}(?:回应|回复|告诉)[^。\n]{0,20}[。！!]?"),
)

# AI talk scanner: strictly scans raw incoming chat messages ONLY (never Memorix/system blocks!)
_AI_RAW_WORDS = re.compile(
    r"(?i)(?<![a-z])(ai|bot|gpt|claude|deepseek|llm)(?![a-z])|人工智能|机器人|大模型|提示词|训练数据"
)
_SYSTEM_NOISE_LINE = re.compile(r"【Memorix|\[paragraph|\[relation|<system_reminder>|【你的记忆|【长期记忆")

# Core tools kept by default; optional tools pruned when not relevant to the current scene
_BASE_ALWAYS_TOOLS = (
    "search_memory",
    "search_chat_log",
    "web_search",
    "deepseek_fetch",
    "future_task",
    "ingest_text",
    "set_address",
    "clear_address",
)
_MEDIA_TOOLS = ("save_meme", "search_memes", "recall_shared_file")
_GROUP_TOOLS = ("peek_group_chat", "send_group_message", "ask_brother_for_help")
_QZONE_TOOLS = ("post_qzone", "qzone_activity")
_READING_TOOLS = ("reading_pace", "reading_plan", "recall_knowledge")
_OWNER_ONLY_TOOLS = ("browse_bilibili", "answer_dm_request")

_MEDIA_HINT = re.compile(r"图|表情|文件|视频|歌|音乐|保存|收藏|存一下")
_QZONE_HINT = re.compile(r"空间|说说|动态|点赞|留言")
_READ_HINT = re.compile(r"书|小说|读到|章节|学到|知道|懂")
_BILI_HINT = re.compile(r"b站|哔哩|刷视频|私信|关注|up主", re.I)


def neutralize_tool_receipt(text: str) -> str:
    """Remove persona-prompting tails from tool return strings so Brain sees neutral facts."""
    out = str(text or "")
    for pat in _PERSONA_TAIL_PATTERNS:
        out = pat.sub("", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def scan_raw_chat_for_ai_talk(raw_chat_lines: Iterable[str]) -> bool:
    """Scan ONLY raw user/group chat messages for AI talk (fixes 100% Memorix false-positive bug)."""
    for line in raw_chat_lines:
        s = str(line or "").strip()
        if not s or _SYSTEM_NOISE_LINE.search(s):
            continue
        if _AI_RAW_WORDS.search(s):
            return True
    return False


def prune_tools_for_turn(
    available_names: Iterable[str],
    *,
    is_private: bool,
    is_owner: bool,
    has_media: bool,
    text: str,
    max_tools: int = 12,
) -> list[str]:
    """Dynamically prune 22+ tools down to ~8-12 relevant tools for the current scene."""
    avail = [str(n) for n in available_names if str(n)]
    if not avail:
        return []
    keep_prefixes = list(_BASE_ALWAYS_TOOLS)
    msg = str(text or "")
    if has_media or _MEDIA_HINT.search(msg):
        keep_prefixes.extend(_MEDIA_TOOLS)
    if not is_private or "群" in msg:
        keep_prefixes.extend(_GROUP_TOOLS)
    if _QZONE_HINT.search(msg):
        keep_prefixes.extend(_QZONE_TOOLS)
    if _READ_HINT.search(msg):
        keep_prefixes.extend(_READING_TOOLS)
    if is_owner and (_BILI_HINT.search(msg) or is_private):
        keep_prefixes.extend(_OWNER_ONLY_TOOLS)

    selected = []
    for name in avail:
        if any(name == p or name.startswith(p) for p in keep_prefixes):
            selected.append(name)
    # Never drop everything if caller provided only custom tools
    if not selected:
        return avail[:max_tools]
    return selected[:max_tools]


def build_brain_static_prefix(character_items: list[str] | None = None, *, meme_cats: dict[str, str] | None = None) -> str:
    """Build a byte-stable static system prompt for Brain (never includes per-turn volatile items)."""
    parts = [BRAIN_STATIC_PREFIX]
    if character_items:
        parts.append("性格要点（用于选材而非写口吻）：\n" + "\n".join(character_items))
    if meme_cats:
        cats_line = "、".join(f"{k}({v.split('。')[0][:10]})" for k, v in list(meme_cats.items())[:18])
        parts.append(f"可用表情包分类（仅对方明确要或答应发时写 \"表情包\"）：{cats_line}")
    return "\n\n".join(parts)


def build_dynamic_turn_block(sections: dict[str, str]) -> str:
    """Assemble all per-turn volatile blocks into one trailing <system_reminder> for prefix-cache stability."""
    chunks = []
    for title, body in sections.items():
        body_s = str(body or "").strip()
        if body_s:
            chunks.append(f"【{title}】\n{body_s}")
    if not chunks:
        return ""
    return "<system_reminder>\n" + "\n\n".join(chunks) + "\n</system_reminder>"
