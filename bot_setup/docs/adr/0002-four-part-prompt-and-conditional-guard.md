# ADR-0002: Four-Part Prompts, Prefix Cache Recovery, and Conditional Guard

## Status
Accepted

## Context
Baseline logs showed Brain `system_prompt` averaging 10.4K to 13.6K chars with 0/428 prefix cache moves (because `brain.swap_persona` altered the prefix before `move_volatile`), 100% false positives on `AI_TALK_NOTE`, 58% to 62% wasted group Brain calls returning `不回`, and 15s P50 Guard latency with false blocks caused by missing image captions.

## Decision
1. Separate prompts into four layers (`SHARED_IDENTITY`, `BRAIN_STATIC_PREFIX`, `REPLYER_STATIC_PREFIX`, and trailing dynamic `<system_reminder>` blocks), updating `_stable_prefix_base` after persona swap and always moving volatile blocks.
2. Restrict `AI_TALK_NOTE` scanning strictly to raw chat messages and neutralize persona-pulling tails in tool receipts.
3. Introduce a lightweight group pre-gate (`gate.py`), merge meme selection into Replyer + native `MemeLibrary` (`meme.py`), and convert synchronous Guard into zero-ms deterministic checks plus high-risk conditional LLM Guard with caption-aligned context and retry cap 1.

## Consequences
- Static system prefixes remain byte-identical across turns, restoring prefix cache hits.
- Low-risk turns drop synchronous Guard latency to ~0ms while high-risk turns receive image-captioned context.
- Group chime-in turns can now send native memes without depending on `meme_manager` runtime hooks.
