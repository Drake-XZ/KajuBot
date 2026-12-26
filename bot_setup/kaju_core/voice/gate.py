"""Lightweight group pre-gate cutting wasted heavy Brain calls on uncalled group turns."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kaju_core.infra.json_extract import extract_json
from kaju_core.slots import generate_slot

_FILLER = re.compile(
    r"^(?:哈+|嗯+|哦+|噢+|啊+|嗷+|草+|艹+|6+|666+|好+|好的|收到|是吧|是的|对+|确实|行|可以|笑死|绷|乐|"
    r"\?+|？+|。+|…+|\.+|ok|hhh+|233+|wc|卧槽|牛|nb|[!！~～\s]+)$",
    re.I,
)

PREGATE_SYSTEM = (
    "你在替初三女生温水佳树做群聊快筛：判断她此刻应不应该插这句嘴。\n"
    "只在群里公开讨论具体话题、提问、分享、吐槽或笑点，且佳树能添具体看法/信息/追问时判 go=true。\n"
    "若只是两人私事、公告转发、已结束话题、或佳树只能附和/复述，判 go=false。\n"
    '只输出 JSON：{"go": true/false, "why": "15字内原因"}'
)


@dataclass(frozen=True)
class GateDecision:
    go: bool
    via: str  # "rule_private" | "rule_called" | "rule_filler" | "llm_fast" | "llm_error_fail_closed"
    why: str = ""


def _compact_lines(lines: list[str], max_lines: int = 8, max_chars: int = 560) -> str:
    kept = [str(x).strip()[:90] for x in (lines or [])[-max_lines:] if str(x).strip()]
    out = "\n".join(kept)
    return out[-max_chars:]


async def should_run_brain(
    body: Any,
    *,
    is_private: bool,
    directly_called: bool,
    message_text: str,
    recent_lines: list[str],
    how: str = "",
    timeout: float = 8.0,
) -> GateDecision:
    """Fast pre-gate before invoking the heavy Brain planner."""
    if is_private:
        return GateDecision(True, "rule_private", "私聊直通")
    if directly_called:
        return GateDecision(True, "rule_called", "直接点名/引用直通")
    cleaned = (message_text or "").strip()
    if not cleaned or _FILLER.match(cleaned):
        return GateDecision(False, "rule_filler", "纯碎语直接跳过")

    prompt = (
        f"触发方式：{how or '主动插话'}\n"
        f"最近群聊：\n{_compact_lines(recent_lines)}\n"
        f"最新一句：{cleaned[:140]}\n"
        "判断佳树要不要插话，只输出 JSON。"
    )
    try:
        raw = await generate_slot(
            body, "fast", prompt, PREGATE_SYSTEM, timeout=timeout,
            validate=lambda s: isinstance(extract_json(s, dict), dict) and isinstance(extract_json(s, dict).get("go"), bool),
        )
        parsed = extract_json(raw, dict) or {}
        go = bool(parsed.get("go", False))
        return GateDecision(go, "llm_fast", str(parsed.get("why") or "")[:30])
    except Exception as exc:  # noqa: BLE001 - uncalled chime fails closed to avoid wasted Brain load
        return GateDecision(False, "llm_error_fail_closed", type(exc).__name__)
