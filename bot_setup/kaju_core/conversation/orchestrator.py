"""Unified ConversationOrchestrator and conservative P3b DirectReplyPolicy."""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable

from kaju_core.voice import brain, gate, guard, meme

from .contracts import ConversationPlan, DirectReplyDecision, ReplyResult, TurnContext

NEEDS_BRAIN_TOKEN = "[NEEDS_BRAIN]"

# Patterns that MUST always go through Brain (never direct-Replyer!)
_TOOL_OR_ACTION_HINT = re.compile(
    r"查|搜|看看|打开|链接|http|www\.|说说|空间|表情包|存一下|收藏|提醒|闹钟|明天|点叫我|记住|记一下|"
    r"改称呼|叫我|群里|b站|抖音|视频|文件|小说|读到|章节|帮我|能不能|发一下",
    re.I,
)
_MEMORY_OR_REF_HINT = re.compile(
    r"上次|之前|以前|那天|昨天|前天|还记得|记得吗|忘了吗|是谁|谁说的|原话|聊天记录|"
    r"那个|这个|那件|那本|那首|他呢|她呢|怎么了|后来|怎么样了|为什么|为啥|怎么回事|判断|比较|分析",
)
_QUESTION_OR_INTERROGATIVE = re.compile(
    r"[?？]|(?:吗|嘛|呢)[！!。.~～\s]*$|怎么|咋|多少|几个|哪里|哪个|哪儿|谁|知不知|有没有|是不是|要不要|好不好|能不能|行不行|可不可以|什么|啥"
)
_SIMPLE_GREETING_OR_CHIT = re.compile(
    r"^[\u4e00-\u9fff0-9a-zA-Z，,！!？?。.~～\s]{1,24}$"
)


class DirectReplyPolicy:
    """Conservative P3b gate for simple private chitchat skipping Brain (always shadow/canary safe)."""

    @staticmethod
    def evaluate(turn: TurnContext) -> DirectReplyDecision:
        if not turn.is_private:
            return DirectReplyDecision(False, "not_private")
        if turn.has_media or turn.has_quote:
            return DirectReplyDecision(False, "has_media_or_quote")
        text = (turn.text or "").strip()
        if not text or len(text) > 24:
            return DirectReplyDecision(False, "empty_or_too_long")
        if not _SIMPLE_GREETING_OR_CHIT.match(text):
            return DirectReplyDecision(False, "complex_punctuation_or_url")
        if _QUESTION_OR_INTERROGATIVE.search(text):
            return DirectReplyDecision(False, "question_needs_brain")
        if _TOOL_OR_ACTION_HINT.search(text):
            return DirectReplyDecision(False, "possible_tool_or_action")
        if _MEMORY_OR_REF_HINT.search(text):
            return DirectReplyDecision(False, "possible_memory_or_ellipsis_ref")
        return DirectReplyDecision(True, "simple_private_chitchat")


class ConversationOrchestrator:
    """Explicit dependency-injected turn pipeline: Gate -> (Direct|Brain) -> Replyer -> Guard -> Meme."""

    def __init__(
        self,
        *,
        body: Any,
        brain_fn: Callable[[TurnContext], Awaitable[ConversationPlan | None]],
        replyer_fn: Callable[[TurnContext, ConversationPlan, bool], Awaitable[str]],
        llm_guard_fn: Callable[..., Awaitable[tuple[bool, str, bool]]] | None = None,
        meme_lib: meme.MemeLibrary | None = None,
        enable_direct_private: bool = False,
        shadow_direct_private: bool = False,
    ):
        self.body = body
        self.brain_fn = brain_fn
        self.replyer_fn = replyer_fn
        self.llm_guard_fn = llm_guard_fn
        self.meme_lib = meme_lib
        self.enable_direct_private = bool(enable_direct_private)
        self.shadow_direct_private = bool(shadow_direct_private)
        self.shadow_records: list[dict[str, Any]] = []

    async def handle_turn(self, turn: TurnContext) -> ReplyResult:
        # 1. Group pre-gate (0ms rules + ~600-char tool-free fast check for uncalled group turns)
        gdec = await gate.should_run_brain(
            self.body,
            is_private=turn.is_private,
            directly_called=turn.directly_called,
            message_text=turn.text,
            recent_lines=turn.recent_lines,
            how=turn.how,
        )
        if not gdec.go:
            return ReplyResult(sent=False, path="gate_skip", reason=f"{gdec.via}:{gdec.why}")

        # 2. P3b Direct-Replyer fast path (active or shadow mode)
        direct_dec = DirectReplyPolicy.evaluate(turn)
        if self.enable_direct_private and direct_dec.eligible:
            direct_plan = ConversationPlan(
                should_reply=True,
                situation=f"{turn.sender_title}在私聊发来简短日常消息，直接自然回应",
                catch_point=turn.text,
                points=[f"反应：自然接住{turn.sender_title}这句话"],
                emotion=turn.mood_words or "开心",
            )
            direct_out = (await self.replyer_fn(turn, direct_plan, True) or "").strip()
            if direct_out and NEEDS_BRAIN_TOKEN not in direct_out.upper():
                return await self._finalize(
                    turn, direct_plan, direct_out, path="direct_replyer", escalated=False
                )
            # Replyer requested Brain escalation!
            return await self._run_brain_path(turn, escalated=True)

        result = await self._run_brain_path(turn, escalated=False)
        if self.shadow_direct_private and direct_dec.eligible:
            self.shadow_records.append({
                "chat_id": turn.chat_id,
                "text": turn.text,
                "eligible": True,
                "brain_sent": result.sent,
                "brain_text": result.text[:120],
                "used_tools": bool(turn.tool_receipts),
            })
        return result

    async def _run_brain_path(self, turn: TurnContext, *, escalated: bool) -> ReplyResult:
        plan = await self.brain_fn(turn)
        if plan is None or not plan.should_reply:
            return ReplyResult(
                sent=False,
                path="brain_skip",
                escalated_to_brain=escalated,
                reason="brain_declined_or_empty",
            )
        candidate = (await self.replyer_fn(turn, plan, False) or "").strip()
        if not candidate:
            return ReplyResult(
                sent=False,
                path="direct_escalated" if escalated else "brain_replyer",
                escalated_to_brain=escalated,
                reason="replyer_empty",
            )
        return await self._finalize(
            turn,
            plan,
            candidate,
            path="direct_escalated" if escalated else "brain_replyer",
            escalated=escalated,
        )

    async def _finalize(
        self,
        turn: TurnContext,
        plan: ConversationPlan,
        raw_candidate: str,
        *,
        path: str,
        escalated: bool,
    ) -> ReplyResult:
        cleaned, inline_cat = meme.extract_meme_intent(raw_candidate)
        draft = brain.reference(plan.to_legacy_dict())
        outcome = await guard.evaluate_candidate(
            said=turn.text,
            draft=draft,
            candidate=cleaned,
            title=turn.sender_title,
            kind="私聊" if turn.is_private else "群聊",
            rich_ctx=turn.rich_lines,
            fallback_ctx=turn.recent_lines,
            tool_receipts=turn.tool_receipts,
            recent_replies=turn.recent_own_replies,
            plan=plan.to_legacy_dict(),
            llm_guard_fn=self.llm_guard_fn,
            conditional=True,
        )
        if outcome.blocked:
            # Retry once with Replyer (retry cap = 1)
            retry_raw = (await self.replyer_fn(turn, plan, False) or "").strip()
            cleaned, inline_cat = meme.extract_meme_intent(retry_raw)
            outcome = await guard.evaluate_candidate(
                said=turn.text,
                draft=draft,
                candidate=cleaned,
                title=turn.sender_title,
                kind="私聊" if turn.is_private else "群聊",
                rich_ctx=turn.rich_lines,
                fallback_ctx=turn.recent_lines,
                tool_receipts=turn.tool_receipts,
                recent_replies=turn.recent_own_replies,
                plan=plan.to_legacy_dict(),
                llm_guard_fn=self.llm_guard_fn,
                conditional=True,
            )
            if outcome.blocked:
                return ReplyResult(
                    sent=False,
                    path=path,
                    guard_used_llm=outcome.used_llm,
                    escalated_to_brain=escalated,
                    reason=f"guard_blocked:{outcome.reason}",
                )

        meme_file = ""
        chosen_cat = plan.meme_category or inline_cat
        if chosen_cat and self.meme_lib is not None:
            picked = self.meme_lib.pick_image(chosen_cat, turn.chat_id, force=bool(plan.meme_category))
            if picked is not None:
                meme_file = str(picked)
                chosen_cat = self.meme_lib.resolve_category(chosen_cat)
            else:
                chosen_cat = ""

        return ReplyResult(
            sent=True,
            text=cleaned,
            meme_file=meme_file,
            meme_category=chosen_cat,
            at_names=list(plan.at_names),
            path=path,
            guard_used_llm=outcome.used_llm,
            escalated_to_brain=escalated,
        )
