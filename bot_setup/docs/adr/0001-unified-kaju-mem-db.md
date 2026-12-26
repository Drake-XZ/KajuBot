# ADR-0001: Unified `kaju_mem.db` SQLite Engine

## Status
Accepted

## Context
Previously, memory and knowledge were split across Memorix (FAISS + SQLite), `memory_weight/state.json`, `kaju_learn/{book,jargon,lessons}.json`, `kaju_life/{log,index,self_facts}.json`, and `kaju_heart/state.json`. This caused cross-chat privacy leaks (`source_empty_fallback`), 1,426 unindexed relations (`vector_state='none'`), blind LLM feedback deletion, five redundant log-reading loops, and unverified `chat=""` paragraphs.

## Decision
Consolidate all memory and knowledge layers into a single SQLite WAL database (`kaju_data/self/kaju_mem/kaju_mem.db`) accessed strictly through six layer-isolated repositories (`RawEventRepo`, `MemoryRepo`, `KnowledgeRepo`, `LifeRepo`, `OpsRepo`, `SearchIndexRepo`), paired with local `infinity-emb` (`BAAI/bge-m3` + `BAAI/bge-reranker-v2-m3`) and exact `float16` vectors.

## Consequences
- SQL `WHERE` enforces privacy boundaries before any vector or FTS5 scoring; zero-hit is valid with no fallback.
- Subjective `inner_voice` entries cannot be promoted to objective `person_fact`.
- Corrections require evidence (`superseded_by`); hard deletes persist durable tombstones that replay across backup restores.
- Legacy Memorix remains readable during shadow validation and can be retired cleanly in P4.
