"""Read-only knowledge card lookups shared by merge, rollback and recall."""
from __future__ import annotations

import re
import unicodedata

from ..infra.keys import normalize_key

# 不算"学来的东西"：她自己、兄长大人（人设里的事），以及聊天里的人（另有人物记忆）
SELF_NAMES = {"佳树", "温水佳树", "小佳树", "兄长大人", "兄长", "哥哥", "温水和彦", "和彦", "温水君"}
# 太普通的叫法，当名字、别名会让她天天误想起来（"妹妹"）
GENERIC = {"我", "你", "他", "她", "它", "妹妹", "哥哥", "姐姐", "弟弟", "女友", "前女友", "男友", "女主", "男主", "主角",
           "角色", "作者", "视频", "游戏", "动画", "小说", "歌", "歌曲", "电影", "梗", "作品", "老师", "同学", "妈妈", "爸爸",
           "母亲", "父亲", "朋友", "大家", "那个", "这个", "东西", "微调", "模型", "AI", "ai", "UP主", "up主"}


def identity_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


# ---------------------------------------------------------------- 名字
def clean(s, cap: int = 16) -> str:
    s = str(s or "").strip()
    m = re.search(r"《([^《》]+)》", s)
    if m and len(m.group(1).strip()) >= 2:  # "《妹妹人生》上（台版）" → 妹妹人生
        s = m.group(1)
    s = re.sub(r"(?:\s+|[（(])(?:上|下|中)[）)]?(?=\s*》|\s*$)", "", s)
    s = re.sub(r"\s*第[0-9一二三四五六七八九十百]{1,3}[册卷集话季部]\s*(?=》|$)", "", s)
    s = re.sub(r"\s+", " ", s).strip(" 「」\"'“”《》【】")
    return s[:cap]


def norm(s: str) -> str:
    """比较用：忽略空格和装饰标点，保留版本小数点与语言名符号。"""
    return re.sub(r"[^\w.+#]|_", "", identity_key(clean(s, 40)))


def is_self(name, extra: set[str] | None = None) -> bool:
    n = norm(name)
    return not n or n in {norm(x) for x in SELF_NAMES | (extra or set())}


def is_generic(name) -> bool:
    n = norm(name)
    return len(n) < 2 or n in {norm(x) for x in GENERIC}


def names_of(card: dict) -> list[str]:
    return [card["name"], *card.get("aliases", [])]


def live(book: dict) -> list[dict]:
    return [c for c in book["cards"].values() if not c.get("removed")]


def build_name_index(book) -> dict[str, set[str]]:
    index = {}
    for c in live(book):
        for name in names_of(c):
            if key := norm(name):
                index.setdefault(key, set()).add(c["id"])
    return index


def get_live_exact(book, cid):
    c = book["cards"].get(cid) if isinstance(cid, str) else None
    return c if c and not c.get("removed") and c["id"] == cid else None


def get(book: dict, cid) -> dict | None:
    cid = str(cid or "").strip()
    visited = set()
    while cid and cid not in visited:
        visited.add(cid)
        c = book["cards"].get(cid)
        if not c or not c.get("removed"):
            return c
        cid = c.get("merged_into")
    return None


def valid_alias(alias, exclude=None):
    if not isinstance(alias, str) or not alias.strip():
        return ""
    a = clean(alias, len(alias))
    if not a or len(norm(a)) < 2 or is_self(a, exclude) or is_generic(a) or len(a) > 16:
        return ""
    return a


def familiarity(card: dict) -> float:
    return (len(set(card.get("days", [])))
            + 0.5 * min(len(card.get("facts", [])), 8)
            + 0.3 * min(int(card.get("used", 0)), 10)
            + (0.5 if card.get("view") else 0)
            + (0.5 if card.get("what") else 0))


def _ascii(s: str) -> bool:
    return all(ord(ch) < 128 for ch in s)


def mentioned(card: dict, text: str, *, partial: bool = False) -> str:
    """这段话里提到了这样东西的哪个叫法（没提到返回 ""）。英文名要整词、至少 3 个字母；中文名至少 2 个字。"""
    if not text:
        return ""
    low = identity_key(text)
    for name in sorted(names_of(card), key=len, reverse=True):
        n = clean(name, 40)
        if not n:
            continue
        key = identity_key(n)
        if _ascii(key):
            if len(n) < 3:
                continue
            if re.search(r"(?<![a-z0-9])" + re.escape(key) + r"(?![a-z0-9])", low):
                return n
        elif len(key) >= 2:
            if key in low:
                return n
            target, cue = normalize_key(n), normalize_key(text)
            if len(target) >= 4 and (target in cue or (partial and len(cue) >= 3 and cue in target)):
                return n
    return ""
