# KajuBot Architecture

## System Layers

1. **AstrBot Host Boundary (`bot_setup/plugins/kaju`, `bot_setup/kaju_astr/`)**
   - `AstrBody` implements the platform-agnostic `Body` interface, including slot-based routing (`generate_slot`), shared end-to-end deadlines, and a per-event-loop background concurrency gate (`Semaphore(3)`).
   - `kaju_astr/compat/registry.py` isolates all host monkey-patches behind startup contract checks with explicit version targets, exit conditions, and loud degradation logging.

2. **Unified Memory Engine (`bot_setup/kaju_core/mem/`, `kaju_data/self/kaju_mem/kaju_mem.db`)**
   - Single SQLite WAL database organized into six repository-isolated layers:
     1. `raw_messages`: full message transcripts, image/video captions, and tool receipts.
     2. `memories`, `relations`, `memory_corrections`, `tombstones`: long-term memories with privacy scopes, subjective markers, evidence-backed `superseded_by` chains, and durable hard-delete tombstones.
     3. `knowledge_cards`, `jargon_terms`, `behavior_lessons`, `merge_queue`: world knowledge with long half-life decay, semantic/plan usage attribution, and reversible auto-merge snapshots.
     4. `diary_entries`, `self_facts`, `person_identities`, `persona_versions`: time-ordered life records and identity bindings.
     5. `open_loops`, `action_jobs`, `task_watermarks`: operational state and per-task consumption cursors for the single-pass `BatchExtractor`.
     6. `vectors`, `search_fts`, `person_profiles`: exact L2-normalized `float16` vectors, CJK bigram + ASCII FTS5 index, and scope-isolated derived person profiles.
   - Retrieval enforces SQL `WHERE` access control before hybrid cosine + BM25 RRF fusion (Top 30) and local `BAAI/bge-reranker-v2-m3` cross-encoder reranking (Top 8, batch size 8).

3. **Conversation & Voice Pipeline (`bot_setup/kaju_core/voice/`, `bot_setup/kaju_core/conversation/`)**
   - Group pre-gate (`gate.py`) filters uncalled filler and off-topic group messages via zero-ms rules plus a compact tool-free fast check before invoking Brain.
   - Four-part prompt assembly (`prompts.py`) keeps static Brain/Replyer prefixes byte-identical for prefix cache hits while routing volatile context into trailing `<system_reminder>` blocks.
   - Conditional Guard (`guard.py`) runs zero-ms deterministic checks on every turn and invokes synchronous LLM verification only on high-risk turns using the same caption-aligned context seen by Replyer.
   - Native `MemeLibrary` (`meme.py`) reads pack manifests and aliases directly from `kaju_data/self/meme_manager/`, parsing Replyer inline `[表情:分类]` tags across private, group, and chime-in turns.
   - `DirectReplyPolicy` (P3b) supports conservative fast-path direct Replyer handling for simple private chitchat with automatic `[NEEDS_BRAIN]` escalation.

4. **Model Routing & Action Reliability (`bot_setup/kaju_core/senses/health.py`, `slots.py`, `actions/ledger.py`)**
   - Error classification separates `auth_disabled` (24h account isolation, skipped by probes), `quota_or_missing` (6h single-slot isolation), and `transient` (exponential backoff `2m -> 5m -> 15m -> 30m`).
   - `FollowThroughLedger` persists deterministic `job_id` claims in `kaju_data/self/follow_through/jobs.json`, reconciles interrupted `running` jobs on startup, and halts provider fallback on `UncertainExecutionError` whenever a side-effect tool has started or emitted a receipt.
