"""Typed data contracts replacing scattered event.extra magic keys across the voice pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TurnContext:
    """Normalized immutable-ish view of an incoming chat turn."""

    platform: str
    chat_id: str
    umo: str
    sender_id: str
    sender_name: str
    sender_title: str
    text: str
    is_private: bool
    is_owner: bool
    directly_called: bool = False
    how: str = ""  # "" | "插话" | "接着聊"
    has_media: bool = False
    has_quote: bool = False
    turn_id: str = ""
    recent_lines: list[str] = field(default_factory=list)
    rich_lines: list[str] = field(default_factory=list)
    recent_own_replies: list[str] = field(default_factory=list)
    tool_receipts: list[dict[str, Any]] = field(default_factory=list)
    mood_words: str = ""


@dataclass
class ConversationPlan:
    """Structured Brain output passed cleanly to Replyer and Guard."""

    should_reply: bool = True
    situation: str = ""
    catch_point: str = ""
    need: str = ""
    points: list[str] = field(default_factory=list)
    background: list[str] = field(default_factory=list)
    emotion: str = ""
    at_names: list[str] = field(default_factory=list)
    meme_category: str = ""
    meme_suggestion: str = ""

    def to_legacy_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "回不回": "回" if self.should_reply else "不回",
            "局面": self.situation,
            "要接住的": self.catch_point,
            "对方需要": self.need,
            "要表达的": list(self.points),
            "背景": list(self.background),
            "情绪": self.emotion,
        }
        if self.at_names:
            out["@"] = list(self.at_names)
        if self.meme_category:
            out["表情包"] = self.meme_category
        if self.meme_suggestion:
            out["建议配图"] = self.meme_suggestion
        return out

    @classmethod
    def from_legacy_dict(cls, data: dict[str, Any]) -> ConversationPlan:
        return cls(
            should_reply=str(data.get("回不回", "回")) != "不回",
            situation=str(data.get("局面") or ""),
            catch_point=str(data.get("要接住的") or ""),
            need=str(data.get("对方需要") or ""),
            points=[str(x) for x in (data.get("要表达的") or [])],
            background=[str(x) for x in (data.get("背景") or [])],
            emotion=str(data.get("情绪") or ""),
            at_names=[str(x) for x in (data.get("@") or [])],
            meme_category=str(data.get("表情包") or ""),
            meme_suggestion=str(data.get("建议配图") or ""),
        )


@dataclass(frozen=True)
class DirectReplyDecision:
    """Eligibility result for P3b simple-private direct-Replyer fast path."""

    eligible: bool
    reason: str


@dataclass
class ReplyResult:
    """Final structured output of ConversationOrchestrator.handle_turn()."""

    sent: bool
    text: str = ""
    meme_file: str = ""
    meme_category: str = ""
    at_names: list[str] = field(default_factory=list)
    path: str = "brain_replyer"  # "gate_skip" | "brain_skip" | "brain_replyer" | "direct_replyer" | "direct_escalated"
    guard_used_llm: bool = False
    escalated_to_brain: bool = False
    reason: str = ""
