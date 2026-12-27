"""Unified kaju_mem.db SQLite memory engine (WAL + FTS5 + exact float16 vectors)."""

import time

from .schema import (
    PRIVACY_SCOPES,
    SCHEMA_VERSION,
    MemoryDB,
    pack_f16,
    tokenize_fts,
    unpack_f16,
)
from .repos import (
    KnowledgeRepo,
    LifeRepo,
    MemoryRepo,
    OpsRepo,
    RawEventRepo,
    SearchIndexRepo,
    UnifiedMemoryStore,
)

LOADED_AT = time.time()

__all__ = [
    "KnowledgeRepo",
    "LifeRepo",
    "MemoryDB",
    "MemoryRepo",
    "OpsRepo",
    "PRIVACY_SCOPES",
    "RawEventRepo",
    "SCHEMA_VERSION",
    "SearchIndexRepo",
    "UnifiedMemoryStore",
    "pack_f16",
    "tokenize_fts",
    "unpack_f16",
]
