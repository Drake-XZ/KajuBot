"""Shared normalization for lookup keys."""

import unicodedata


def normalize_key(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def normalize_platform(raw: str | None) -> str:
    p = str(raw or "qq").strip().lower()
    return "qq" if p in ("", "aiocqhttp", "onebot") else p


def qualified_chat(platform: str, chat: str) -> str:
    return chat if platform == "qq" or chat.startswith(platform + ":") else f"{platform}:{chat}"
