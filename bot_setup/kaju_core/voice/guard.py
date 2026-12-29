"""Zero-ms deterministic checks + high-risk conditional LLM Guard with caption-aligned context."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kaju_core.voice import rewrite

_STAGE_DIR = re.compile(r"(?:^|\n)\s*[（(](?:想了想|稍后|顿了顿|轻声|小声|捂脸|歪头|点头|叹气|沉默)[^）)]{0,16}[）)]|\*[^*\n]{1,12}\*")
_MARKDOWN_POLLUTION = re.compile(r"(?:^|\n)\s*(?:#{1,3}\s|[-*]\s|\d+\.\s)|```")
_JSON_LEAK = re.compile(r'\{\s*"(?:回不回|局面|要表达的|bad|go)"\s*:')
_EXPERIENCE_CLAIM = re.compile(r"佳树(?:以前|之前|刚才|自己)?(?:也)?(?:试过|用过|去过|看过|玩过|吃过|体验过)")
_OWNER_VOCATIVE = re.compile(r"(?:^|\n)\s*(?:好的|嗯嗯|是的呢|呜+|诶+|唔+)?\s*兄长大人(?:[，,！!～~？?\s]|$)")

_UNVERIFIED_ACTION_PATTERNS: tuple[tuple[str, re.Pattern, tuple[str, ...]], ...] = (
    ("发说说", re.compile(r"(?:说说|空间|动态).{0,6}(?:发好|发出去了|发上去了)"), ("post_qzone",)),
    ("存表情", re.compile(r"(?:表情|图).{0,6}(?:存好|存进|收藏好|收藏进)"), ("save_meme",)),
    ("设提醒", re.compile(r"(?:提醒|闹钟).{0,6}(?:设好|定好|约好)"), ("future_task", "reading_plan")),
    ("发群消息", re.compile(r"(?:在|往|到)群里(?:回好|发好|说好)"), ("send_group_message",)),
)


@dataclass(frozen=True)
class GuardOutcome:
    blocked: bool
    reason: str
    used_llm: bool
    risk_reason: str = ""


def focus_plan(plan: dict, topic: str, unrelated: set[str], diary: str) -> tuple[dict, set[str]]:
    """Keep the on-topic evidence if unrelated recent speakers displaced it."""
    evidence = [s for s in re.split(r"[。！？；\n]", diary) if topic in s.casefold()]
    excluded = {n for n in unrelated if evidence and not any(n in s for s in evidence)}
    points = plan.get("要表达的") or []
    relevant = [p for p in plan.get("背景") or [] if topic in p.casefold() and not any(n in p for n in excluded)]
    if not relevant or not any(n in p for n in excluded for p in points):
        return plan, set()
    if any(not p.startswith(("回答：", "分享：", "反应：")) for p in points):
        return plan, set()
    kept = [p for p in points if not any(n in p for n in excluded)]
    return {
        **plan,
        "要表达的": [relevant[0], *kept],
        "背景": [p for p in plan["背景"] if p != relevant[0]],
    }, excluded


def deterministic_check(
    draft: str,
    candidate: str,
    *,
    title: str = "",
    kind: str = "私聊",
    tool_receipts: list[dict] | None = None,
    recent_replies: list[str] | None = None,
    today=None,
) -> tuple[bool, str]:
    """0ms deterministic guard catching clear errors without any LLM call."""
    text = (candidate or "").strip()
    if not text:
        return True, "回复为空"
    if _JSON_LEAK.search(text):
        return True, "泄露了内部 JSON 结构"
    if _STAGE_DIR.search(text):
        return True, "夹带括号舞台旁白或动作描写"
    if _MARKDOWN_POLLUTION.search(text):
        return True, "包含 Markdown 分点或代码块"
    if date_err := rewrite.relative_date_error(draft, text, today=today):
        return True, date_err
    # Calling a non-owner addressee "兄长大人" as vocative
    if title and title != "兄长大人" and _OWNER_VOCATIVE.search(text):
        return True, f"把对方「{title}」错叫成兄长大人"
    # Claiming side-effect tool completion without a verified tool receipt
    verified_tools = {
        str(r.get("name", ""))
        for r in (tool_receipts or [])
        if isinstance(r, dict) and r.get("verified")
    }
    for label, pat, prefixes in _UNVERIFIED_ACTION_PATTERNS:
        if pat.search(text) and not any(t.startswith(p) for t in verified_tools for p in prefixes):
            # Allow if the Brain draft itself explicitly reported a verified completion
            if not pat.search(draft or ""):
                return True, f"缺少工具回执却声称已完成{label}"
    # Exact duplicate of last 2 replies
    norm = re.sub(r"[\s，。！？、～~…,.!?]+", "", text)
    for prev in (recent_replies or [])[-2:]:
        pnorm = re.sub(r"[\s，。！？、～~…,.!?]+", "", str(prev or ""))
        if norm and pnorm and norm == pnorm:
            return True, "与上一条回复完全重复"
    return False, ""


def needs_llm_guard(
    *,
    tool_receipts: list[dict] | None = None,
    plan: dict | None = None,
    draft: str = "",
    candidate: str = "",
    title: str = "",
    kind: str = "私聊",
) -> tuple[bool, str]:
    """Decide whether a turn is high-risk enough to warrant a synchronous LLM Guard call."""
    if tool_receipts:
        return True, "tool_turn"
    if rewrite.needs_title_guard(candidate, title, kind):
        return True, "owner_title_mention"
    if isinstance(plan, dict):
        if plan.get("@"):
            return True, "group_at_target"
        express = " ".join(str(x) for x in (plan.get("要表达的") or []))
        if any(k in express for k in ("答应：", "转达：", "提醒：", "认错：")):
            return True, "promise_or_attribution"
    if _EXPERIENCE_CLAIM.search(candidate or "") and not _EXPERIENCE_CLAIM.search(draft or ""):
        return True, "possible_invented_experience"
    if rewrite.added_opener(candidate, draft):
        return True, "added_opener_check"
    return False, ""


def align_guard_context(rich_ctx: list[str] | None, fallback_ctx: list[str] | None, limit: int = 12) -> list[str]:
    """Feed Guard the exact same marked + [图片：...] captioned context that Replyer saw."""
    src = list(rich_ctx) if rich_ctx else list(fallback_ctx or [])
    return src[-limit:]


async def evaluate_candidate(
    *,
    said: str,
    draft: str,
    candidate: str,
    title: str = "",
    kind: str = "私聊",
    rich_ctx: list[str] | None = None,
    fallback_ctx: list[str] | None = None,
    tool_receipts: list[dict] | None = None,
    recent_replies: list[str] | None = None,
    plan: dict | None = None,
    llm_guard_fn: Any = None,
    conditional: bool = True,
    today=None,
) -> GuardOutcome:
    """Run 0ms deterministic checks first, then conditional LLM Guard only on high-risk turns."""
    bad, why = deterministic_check(
        draft, candidate,
        title=title, kind=kind,
        tool_receipts=tool_receipts, recent_replies=recent_replies,
        today=today,
    )
    if bad:
        return GuardOutcome(True, why, used_llm=False, risk_reason="deterministic")

    risky, risk_reason = needs_llm_guard(
        tool_receipts=tool_receipts, plan=plan, draft=draft, candidate=candidate, title=title, kind=kind
    )
    if conditional and not risky:
        return GuardOutcome(False, "", used_llm=False, risk_reason="low_risk_bypass")
    if llm_guard_fn is None:
        return GuardOutcome(False, "", used_llm=False, risk_reason=risk_reason)

    aligned_ctx = align_guard_context(rich_ctx, fallback_ctx, limit=12)
    res = await llm_guard_fn(said, draft, candidate, title, aligned_ctx)
    return GuardOutcome(bool(res[0]), str(res[1] or ""), used_llm=True, risk_reason=risk_reason)
