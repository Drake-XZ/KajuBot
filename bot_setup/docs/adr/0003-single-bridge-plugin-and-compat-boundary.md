# ADR-0003: Single Bridge Plugin and Isolated Compat Boundary

## Status
Accepted

## Context
Thirteen individual AstrBot plugins coupled through dynamic `body.find()` lookups, over 100 `event.extra` string keys, and scattered AstrBot monkey-patches made refactoring fragile and upgrades risky.

## Decision
Introduce a unified bridge plugin (`astrbot_plugin_kaju`) owning an explicit dependency container (`KajuContainer`), typed turn contracts (`TurnContext`, `ConversationPlan`, `ReplyResult`), `ConversationOrchestrator`, and a centralized `kaju_astr/compat/registry.py` with startup contract self-checks and loud degradation reporting.

## Consequences
- Host monkey-patches are documented, version-pinned, and self-checked on boot.
- Core logic stays platform-independent and directly unit-testable without live AstrBot internals.
- Existing modular plugin wrappers remain operational during P3 transition and can be retired cleanly in P4.
