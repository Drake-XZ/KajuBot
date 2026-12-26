# KajuBot Engineering Guide (AGENTS.md)

This file is the canonical engineering entry point for human maintainers and coding agents working on `D:\JiashuBot` (KajuBot / 温水佳树). Do not append chronological worklogs here; historical notes live in `docs/changelog/` (local-only for chat-bearing history) and architecture decisions live in [bot_setup/docs/adr/](file:///d:/JiashuBot/bot_setup/docs/adr/).

## 1. Architecture at a Glance

- **Host boundary**: AstrBot v4 instance auto-discovered via [bot_setup/kaju_core/env.py](file:///d:/JiashuBot/bot_setup/kaju_core/env.py) and `kaju_data/accounts/panel.json`.
- **Core library** ([bot_setup/kaju_core/](file:///d:/JiashuBot/bot_setup/kaju_core/)): platform-independent logic deployed to AstrBot `core/data/kaju_lib/`:
  - `infra/`: atomic JSON/JSONL storage (`store.py`), shared timezone/life-day clock (`clock.py`), JSON extraction, and `EmbedService` (`embed.py`, supporting both `ollama` and `infinity` backends with per-turn caching and `bge-reranker-v2-m3` graceful degradation).
  - `mem/`: unified `kaju_mem.db` SQLite WAL engine (`schema.py`, `repos.py`, `search.py`, `extractor.py`, `knowledge_ops.py`, `migrate.py`, `shadow.py`).
  - `voice/`: four-part prompt system (`prompts.py`), group pre-gate (`gate.py`), conditional caption-aligned guard (`guard.py`), native meme selector (`meme.py`), Brain/Replyer/rhythm logic.
  - `conversation/`: typed `TurnContext` / `ConversationPlan` / `ReplyResult` contracts, `ConversationOrchestrator`, and P3b `DirectReplyPolicy`.
  - `actions/`: persistent idempotent `FollowThroughLedger` (`ledger.py`) with crash reconciliation and side-effect fallback circuit breaker.
  - `senses/` & `slots.py`: unified health classification (`auth_disabled`, `quota_or_missing`, `transient`) and slot-based routing.
  - `heart/`, `learn/`, `life/`, `memory/`, `people.py`: emotion/affection, knowledge book, diary/self-facts, identity binding.
- **Host adapter & compat** ([bot_setup/kaju_astr/](file:///d:/JiashuBot/bot_setup/kaju_astr/)): `AstrBody` (`generate_slot`, shared deadline, background concurrency gate) and centralized monkey-patch registry (`compat/registry.py`) with startup contract self-checks.
- **Bridge plugins** ([bot_setup/plugins/](file:///d:/JiashuBot/bot_setup/plugins/)): unified `astrbot_plugin_kaju` bridge alongside modular transitional plugins.
- **Local inference**:
  - `local_embed/runtime.ps1` (`127.0.0.1:7997`): portable `infinity-emb` GPU server running `BAAI/bge-m3` + `BAAI/bge-reranker-v2-m3` in FP16.
  - `local_vision/runtime.ps1` (`127.0.0.1:11435`): legacy fallback Ollama (`bge-m3` only; local `qwen3-vl` retired).

## 2. Hard Invariants (Never Violate)

1. **Zero secrets or PII in Git**: never commit API keys, cookies, tokens, real QQ numbers, Windows SIDs, AstrBot instance UUIDs, or private chat transcripts. Run `bot_setup/tests/test_p0_safety.py` before every push.
2. **Backup before touching live data**: run `botctl.py backup-self` (SQLite Online Backup + `PRAGMA quick_check` + SHA-256 manifest) before mutating `kaju_data/self/` or runtime configs.
3. **Privacy-first memory retrieval**: SQL `WHERE` must enforce platform, `chat_id`, and `privacy_scope` before any vector/BM25 scoring. Zero-hit returns empty; never fall back across chats. Unverified legacy paragraphs remain `quarantined`.
4. **Subjective isolation & audited corrections**: `inner_voice` (`【佳树心里】`) is strictly subjective and cannot be promoted to objective `person_fact`. Corrections require evidence and use `superseded_by`; hard deletes write durable `tombstones`.
5. **No duplicate side effects**: `follow_through` stops provider fallback immediately once any side-effect tool starts or returns a receipt, records `uncertain_timeout`, and never claims failure to the user when outcome is unknown.
6. **Prefix cache discipline**: static Brain/Replyer system prompts stay byte-identical across turns; volatile per-turn context goes into trailing temporary `<system_reminder>` parts.

## 3. Common Commands

```powershell
$py = "AstrBot-Data\instances\<instance-id>\venv\Scripts\python.exe"

# Deploy kaju_core, kaju_astr, kaju_platforms, and plugins to AstrBot
& $py -I bot_setup\tools\botctl.py deploy

# Verified golden backup of kaju_data/self (including kaju_mem, people, persona)
& $py -I bot_setup\tools\botctl.py backup-self

# Offline model & slot health audit (zero network calls)
& $py -I bot_setup\tools\eval\probe_models.py --dry-run

# Run P0-P3 offline verification suites + lint
& $py -I bot_setup\tests\test_p0_safety.py
& $py -I bot_setup\tests\test_p1_infra.py
& $py -I bot_setup\tests\test_p1_router.py
& $py -I bot_setup\tests\test_p1_reliability.py
& $py -I bot_setup\tests\test_p2_memory.py
& $py -I bot_setup\tests\test_p3_voice_and_bridge.py
ruff check bot_setup\kaju_core bot_setup\kaju_astr bot_setup\tools\eval

# Local GPU embedding + reranker service (infinity-emb)
powershell -NoProfile -ExecutionPolicy Bypass -File local_embed\runtime.ps1 -Action Start
powershell -NoProfile -ExecutionPolicy Bypass -File local_embed\runtime.ps1 -Action Status
powershell -NoProfile -ExecutionPolicy Bypass -File local_embed\runtime.ps1 -Action Stop
```

## 4. Troubleshooting & Documentation Map

- **Architecture & data flow**: [bot_setup/docs/ARCHITECTURE.md](file:///d:/JiashuBot/bot_setup/docs/ARCHITECTURE.md)
- **Operations & incident runbook**: [bot_setup/docs/RUNBOOK.md](file:///d:/JiashuBot/bot_setup/docs/RUNBOOK.md)
- **Architecture Decision Records**:
  - [ADR-0001: Unified `kaju_mem.db`](file:///d:/JiashuBot/bot_setup/docs/adr/0001-unified-kaju-mem-db.md)
  - [ADR-0002: Four-Part Prompts & Conditional Guard](file:///d:/JiashuBot/bot_setup/docs/adr/0002-four-part-prompt-and-conditional-guard.md)
  - [ADR-0003: Single Bridge Plugin & Compat Boundary](file:///d:/JiashuBot/bot_setup/docs/adr/0003-single-bridge-plugin-and-compat-boundary.md)
- **Historical dev log**: archived locally at `kaju_data/cache/archive/AGENT-history-2026-12.md` (not tracked in Git).
