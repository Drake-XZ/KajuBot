"""Cached response examples and the shared lookup key used in learning and selection."""
from __future__ import annotations

import json
import os
import re

from .phrases import voice_fit

BANK_FILE = ("kaju_style", "replyer_bank.json")
LEARNED_FILE = "replyer_learned.json"  # 从真实聊天里长的例句（11-20 晚）
_bank_cache: tuple = ((), [])


def _read_bank(path: str, learned: bool) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as stream:
            d = json.load(stream)
    except (OSError, ValueError):
        return []
    if learned:  # 从真实聊天里长的（kaju_learn 每晚挑，kaju_core\learn\phrases.py）：{items: [...]}，只要还在用的
        d = [x for x in (d.get("items") if isinstance(d, dict) else None) or []
             if isinstance(x, dict) and x.get("status", "active") == "active" and voice_fit(str(x.get("line") or ""))]
    return [b for b in d if isinstance(b, dict) and b.get("vec") and b.get("line")]


def load_bank(path: str = "", learned_path: str | None = None) -> list[dict]:
    """原来的例子库 + 从真实聊天里学到的（11-20 晚，replyer_learned.json，src = "live"）；两个文件按改动时间缓存。"""
    global _bank_cache
    if not path:
        try:
            from kaju_core import paths
            folder = paths.self_dir(BANK_FILE[0])
        except Exception:  # noqa: BLE001
            return []
        path = os.path.join(folder, BANK_FILE[1])
        if learned_path is None:
            learned_path = os.path.join(folder, LEARNED_FILE)
    files = [(path, False)] + ([(learned_path, True)] if learned_path else [])
    mt = []
    for f, _ in files:
        try:  # 改动时间 + 大小：同一毫秒里改了两次（删一句例句）时间可能一样，大小会变
            st = os.stat(f)
            mt.append((st.st_mtime_ns, st.st_size))
        except OSError:
            mt.append((0, 0))
    key = (path, learned_path, tuple(mt))
    if key != _bank_cache[0]:
        _bank_cache = (key, [b for f, lr in files if os.path.exists(f) for b in _read_bank(f, lr)])
    return _bank_cache[1]


_SPEAKER_HEAD = re.compile(
    r"^(?:\d{1,2}:\d{2}\s+)?"
    r"(?:\[发言人：[^\]]*\]\s*|(?!(?:https?|ftp):)(?!\d{1,2}:\d{2}(?!\d))([^：:\n]{1,20})[：:]\s*)"
)
_QUOTE_HEAD = re.compile(r"（(?:回复|引用)[^）]*?：")
_QUERY_NOISE = re.compile(r"佳树\(你\)|@佳树|兄长大人|佳树")


def example_query(said: str, title: str = "") -> str:
    """挑例子用的那句：对方的话本身，去掉发言人标注、称呼前缀和称呼（称呼到处都有，会把例子拉向“带称呼的”而不是“同话题的”）。"""
    s = str(said or "").strip()
    who = ""
    m = _SPEAKER_HEAD.match(s)
    if m:
        who = (m.group(1) or "").strip()
        s = s[m.end():]
    s = _QUOTE_HEAD.sub("（", s)
    s = _QUERY_NOISE.sub("", s)
    for name in (title, who):
        name = str(name or "").strip()
        if len(name) >= 2:
            s = s.replace(name, "")
    return s.strip()[:200]
