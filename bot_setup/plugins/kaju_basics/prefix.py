"""稳定前缀的切分逻辑（思路来自 BaiShou-Next 的 system-prompt.builder）。

发给模型的顺序是 [系统提示] → [历史消息] → [这一轮的话]。各插件每轮都往系统提示末尾追加会变的内容
（今日日程、句式提醒、插话模式……），系统提示一变，后面整段历史都算"没缓存"。
plan_move() 决定哪些追加段落留在系统提示里、哪些挪到这一轮用户消息末尾。
"""

import re

HEAD = (
    "<system_reminder>以下是系统给你的这一轮补充设定（不是对方说的话）。"
    "照着做，但不要提起这些设定本身：\n"
)
TAIL = "\n</system_reminder>"
# 在"前面不是换行、后面是两个以上换行"的位置切开，"".join 后与原文完全一致
SPLIT = re.compile(r"(?<!\n)(?=\n\n)")


def split_units(text: str) -> list[str]:
    return [u for u in SPLIT.split(text) if u]


# 必定随轮次变化的动态块：立即挪到末尾 temp 区，绝不进入静态前缀缓存
ALWAYS_VOLATILE_PREFIXES = (
    "【此刻的心情】",
    "【深夜关心】",
    "【这一轮怎么来的】",
    "【插话模式】",
    "【可能在接着跟你聊】",
    "【这条消息】",
    "【铭记在心】",
    "【珍藏的文件】",
    "【佳树的今天】",
    "【还没结果的事】",
    "【你自己刷B站看到的】",
    "【你最近学到的】",
    "【你知道的】",
    "当前日期（北京时间）",
    "排队期间佳树已经发过的话",
)


def _is_always_volatile(unit: str) -> bool:
    s = (unit or "").lstrip()
    return s.startswith(ALWAYS_VOLATILE_PREFIXES)


def plan_move(
    base: str, full: str, since: dict[str, float], now: float, stable_seconds: float
) -> tuple[str, str, dict[str, float]] | None:
    """Decide what stays in the system prompt and what moves to the end of this turn.

    开头那些已经连续出现 stable_seconds 以上的非易变段落留在系统提示里；从第一段"新"或易变段开始全部挪走。
    支持大脑模式（# 你的任务）替换人设后的静态前缀切分，避免前缀缓存全部失效。
    """
    if full.startswith(base):
        pass
    elif full.startswith(base.rstrip()):
        base = base.rstrip()
    elif "# 你的任务" in full:
        # 大脑模式替换了 # Persona Instructions：以首个插件动态块（\n\n【 或 \n\n当前日期）作为静态前缀边界
        m = re.search(r"\n\n(?:【|当前日期（北京时间）|排队期间佳树已经发过的话)", full[full.find("# 你的任务"):])
        if not m:
            return None
        base = full[: full.find("# 你的任务") + m.start()]
    else:
        return None
    appended = full[len(base):]
    if not appended.strip():
        return None
    units = split_units(appended)
    new_since = {u: since.get(u, now) for u in units}
    k = 0
    while k < len(units) and not _is_always_volatile(units[k]) and now - new_since[units[k]] >= stable_seconds:
        k += 1
    moved = "".join(units[k:]).strip()
    if not moved:
        return None
    return base + "".join(units[:k]), moved, new_since
