"""Native meme/sticker library replacing meme_manager runtime hooks and patches.

Reads existing packs directly from kaju_data/self/meme_manager/ (registry.json,
selection_rules.json, category_aliases.json, packs/<id>/manifest.json & memes/<cat>/*),
supports Replyer-embedded emotion tags (&&cat&& or [表情:cat]), and works uniformly across
private chats, direct group replies, AND group chime-in/follow-up turns.
"""

from __future__ import annotations

import json
import os
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
DEFAULT_AUTO_PERCENT = 35
FREQUENCY_FILE = "auto_frequency.json"
_INLINE_TAG = re.compile(
    r"(?i)(?:\[(?:表情包?|sticker|meme|emoji)\s*[：:]\s*([^\]]{1,30})\s*\]|&&([^&\n]{1,30})&&)"
)
_REACTIONS = (
    ("proud", ("得意", "自豪")),
    ("shy", ("害羞", "脸红")),
    ("surprised", ("惊喜",)),
    ("happy", ("开心", "高兴", "兴奋")),
)


def reaction_category(emotion: str) -> str:
    """Use only this turn's planned reaction. Avoid negated or mixed signals."""
    # 安慰的是对方。仅凭“担心”或“被安慰”不判断配图，也不从对话正文猜。
    if isinstance(emotion, str) and re.search(
        r"心疼(?:他|她|你|对方|兄长)|想(?:安慰|陪陪|抱抱)(?:他|她|你|对方|兄长)"
        r"|担心(?:他|她|你|对方|兄长).{0,8}想(?:陪|听|抱)", emotion
    ) and not re.search(r"不|没|假装|希望|想让|被|但是|开心|高兴|得意|生气|紧急|危险", emotion):
        return "comfort"
    if not isinstance(emotion, str) or re.search(
        r"不|没|难过|失落|委屈|生气|担心|安慰|道歉|低落|勉强|伤心|害怕|假装|想让|希望", emotion
    ):
        return ""
    for category, cues in _REACTIONS:
        if any(cue in emotion for cue in cues):
            return category
    return ""


def selection_intent(plan: dict | None, inline_cat: str, *, allow_auto: bool = True) -> tuple[str, bool]:
    """Only explicit requests bypass frequency limits. Legacy turns may name an image inline."""
    plan = plan or {}
    want = str(plan.get("表情包") or "").strip() if plan else inline_cat
    if want or not allow_auto:
        return want, bool(want)
    want = plan.get("建议配图") or inline_cat or reaction_category(plan.get("情绪", ""))
    return ("" if want in ("无", "不发") else want), False


def auto_percent(root: Path) -> int | None:
    """Read the panel setting at selection time. A missing file keeps the library default."""
    try:
        raw = json.loads((root / FREQUENCY_FILE).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    value = raw.get("percent") if isinstance(raw, dict) else None
    if type(value) is not int or not 0 <= value <= 100:
        raise ValueError("主动配图频率必须是 0 到 100 的整数")
    return value


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def extract_meme_intent(text: str) -> tuple[str, str]:
    """Strip inline emotion tags ([表情:key], [sticker:key], &&key&&, etc.) and return (clean_text, category_key)."""
    found = ""

    def _capture(m: re.Match) -> str:
        nonlocal found
        if not found:
            found = (m.group(1) or m.group(2) or "").strip()
        return ""

    out_lines: list[str] = []
    for raw_line in (text or "").splitlines():
        had_tag = bool(_INLINE_TAG.search(raw_line))
        cleaned_line = _INLINE_TAG.sub(_capture, raw_line).rstrip()
        if had_tag and not cleaned_line.strip():
            continue
        out_lines.append(cleaned_line)
    while out_lines and not out_lines[-1].strip():
        out_lines.pop()
    while out_lines and not out_lines[0].strip():
        out_lines.pop(0)
    return "\n".join(out_lines).strip(), found


@dataclass(eq=False, frozen=True)
class MemeReservation:
    """One pending attachment. Only its own send receipt may consume the reservation."""

    library: MemeLibrary
    chat_id: str
    image: Path
    category: str

    def finish(self, sent: bool, *, now: float | None = None) -> None:
        lib = self.library
        with lib._lock:
            if lib._pending.pop(self, None) is None or not sent:
                return
            recent = lib._recent.setdefault(self.chat_id, deque(maxlen=lib._recent_window))
            recent.append(str(self.image))
            lib._last_sent[self.chat_id] = time.time() if now is None else now


class MemeLibrary:
    """Direct local meme selector with alias mapping, per-chat cooldown, and recent de-dup."""

    def __init__(self, root: str | os.PathLike[str] | None = None, *, cooldown_seconds: float = 45.0,
                 default_prob: float = DEFAULT_AUTO_PERCENT / 100, recent_window: int = 8):
        if root is None:
            from kaju_core import paths
            root = paths.self_dir("meme_manager")
        self.root = Path(root)
        self.cooldown_seconds = float(cooldown_seconds)
        self.default_prob = float(default_prob)
        self._recent: dict[str, deque[str]] = {}
        self._recent_window = max(1, int(recent_window))
        self._last_sent: dict[str, float] = {}
        self._pending: dict[MemeReservation, float] = {}
        self._lock = Lock()
        self._rng = random.Random()
        self._cache_sig: tuple = ()
        self._catalog: dict[str, str] = {}
        self._aliases: dict[str, str] = {}
        self._files: dict[str, list[Path]] = {}
        self._specific: dict[str, bool] = {}  # 指定图编号 -> 是否只给兄长私聊

    def _signature(self) -> tuple:
        keys = []
        for rel in ("registry.json", "selection_rules.json", "category_aliases.json"):
            p = self.root / rel
            try:
                st = p.stat()
                keys.append((rel, st.st_mtime_ns, st.st_size))
            except OSError:
                keys.append((rel, 0, 0))
        return tuple(keys)

    def reload_if_changed(self) -> None:
        sig = self._signature()
        if sig == self._cache_sig and self._catalog:
            return
        self._cache_sig = sig
        aliases_raw = _read_json(self.root / "category_aliases.json", {})
        self._aliases = {
            str(k).strip(): str(v).strip()
            for k, v in (aliases_raw.items() if isinstance(aliases_raw, dict) else [])
            if not str(k).startswith("_") and str(v).strip()
        }

        reg = _read_json(self.root / "registry.json", {})
        installed = {
            str(p["id"]): bool(p.get("enabled", True))
            for p in (reg.get("installed_packs") or [])
            if isinstance(p, dict) and p.get("id")
        }
        rules = _read_json(self.root / "selection_rules.json", {})
        ordered_packs: list[str] = []
        for r in rules.get("rules") or []:
            if isinstance(r, dict) and r.get("scope") == "default":
                ordered_packs.extend(str(pid) for pid in (r.get("pack_ids") or []) if pid)
        pack_order = list(dict.fromkeys([*ordered_packs, *installed]))
        if not pack_order and (self.root / "packs").is_dir():
            pack_order = sorted(p.name for p in (self.root / "packs").iterdir() if p.is_dir())

        catalog: dict[str, str] = {}
        files: dict[str, list[Path]] = {}
        specific: dict[str, tuple[Path, str, bool]] = {}
        for pid in pack_order:
            if not installed.get(pid, True):
                continue  # 停用优先于尚未更新的默认顺序
            pdir = self.root / "packs" / pid
            if not pdir.is_dir():
                continue
            manifest = _read_json(pdir / "manifest.json", {})
            cats = manifest.get("categories") if isinstance(manifest, dict) else {}
            if isinstance(cats, dict):
                for raw_cat, meta in cats.items():
                    canon = self._resolve_raw(str(raw_cat))
                    desc = str(meta.get("description") or "") if isinstance(meta, dict) else str(meta or "")
                    if canon not in catalog and desc:
                        catalog[canon] = desc
            # 限定场景图单独存放，不让旧插件从 memes/ 随机抽到。只认清单点名的文件。
            entries = manifest.get("specific") if isinstance(manifest, dict) else None
            folder = pdir / "specific"
            if isinstance(entries, dict) and folder.is_dir():
                for image in sorted(folder.iterdir()):
                    meta = entries.get(image.stem)
                    if not isinstance(meta, dict) or not meta.get("description"):
                        continue
                    if image.suffix.lower() in IMAGE_EXTS and image.is_file():
                        specific.setdefault(image.stem, (image, str(meta["description"]), bool(meta.get("owner_private"))))
            memes_dir = pdir / "memes"
            if not memes_dir.is_dir():
                continue
            for cdir in sorted(memes_dir.iterdir()):
                if not cdir.is_dir():
                    continue
                canon = self._resolve_raw(cdir.name)
                imgs = [f for f in sorted(cdir.iterdir()) if f.is_file() and f.suffix.lower() in IMAGE_EXTS]
                if imgs:
                    files.setdefault(canon, []).extend(imgs)
                    catalog.setdefault(canon, canon)
        self._specific = {}
        for key, (image, desc, owner_private) in specific.items():
            if key in files or key in self._aliases:
                continue
            files[key] = [image]
            catalog[key] = desc
            self._specific[key] = owner_private
        self._catalog = {k: v for k, v in catalog.items() if k in files}
        self._files = files

    def _resolve_raw(self, raw: str) -> str:
        key = str(raw or "").strip().strip("&").strip()
        seen = set()
        while key in self._aliases and key not in seen:
            seen.add(key)
            key = self._aliases[key]
        return key

    def resolve_category(self, raw: str) -> str:
        self.reload_if_changed()
        return self._resolve_raw(raw)

    def categories(self) -> dict[str, str]:
        self.reload_if_changed()
        return dict(self._catalog)

    def specific_categories(self) -> dict[str, str]:
        self.reload_if_changed()
        return {key: self._catalog[key] for key in self._specific}

    def prompt_catalog(self, max_items: int = 18) -> str:
        """Compact category hint for Replyer's optional inline [表情:分类] output."""
        cats = self.categories()
        if not cats:
            return ""
        items = list(cats.items())[:max_items]
        return "、".join(f"{k}({v.split('。')[0][:12]})" if v != k else k for k, v in items)

    def pick_image(
        self,
        raw_category: str,
        chat_id: str,
        *,
        force: bool = False,
        now: float | None = None,
    ) -> Path | None:
        """Immediate selection for synchronous callers without a separate send stage."""
        pick = self.reserve_image(raw_category, chat_id, force=force, now=now)
        if pick is None:
            return None
        pick.finish(True, now=now)
        return pick.image

    def reserve_image(self, raw_category: str, chat_id: str, *, force: bool = False,
                      now: float | None = None) -> MemeReservation | None:
        """Reserve without charging cooldown or history until the adapter confirms delivery."""
        canon = self.resolve_category(raw_category)
        pool = self._files.get(canon)
        if not pool:
            return None
        if canon in self._specific:
            if not force or raw_category.strip() != canon:
                return None
            if self._specific[canon]:
                from kaju_core import people
                owner = people.owner()
                if not owner or chat_id != f"p{owner}":
                    return None
        if not force:
            try:
                percent = auto_percent(self.root)
            except (OSError, ValueError):
                return None  # 设置异常时不主动发，也不影响正文或明确点图。
            probability = self.default_prob if percent is None else percent / 100
        with self._lock:
            now = time.time() if now is None else float(now)
            pending = set()
            for pick, deadline in list(self._pending.items()):
                if deadline <= now:
                    del self._pending[pick]
                elif pick.chat_id == chat_id:
                    pending.add(pick.image)
            if not force:
                last = self._last_sent.get(chat_id)
                if pending or (last is not None and now - last < self.cooldown_seconds):
                    return None
                if self._rng.random() >= probability:
                    return None
            recent = self._recent.get(chat_id, ())
            available = [p for p in pool if p not in pending] or pool
            fresh = [p for p in available if str(p) not in recent]
            pick = MemeReservation(self, chat_id, self._rng.choice(fresh or available), canon)
            self._pending[pick] = now + 60  # A lost after_message_sent must not block later turns.
            return pick
