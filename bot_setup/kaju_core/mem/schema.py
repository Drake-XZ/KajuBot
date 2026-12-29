"""SQLite WAL schema, connection management, FTS5 tokenizer, and float16 vector helpers for kaju_mem.db."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import struct
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

SCHEMA_VERSION = 1

PRIVACY_SCOPES = frozenset({
    "group",
    "private_owner",
    "private_other",
    "public",
    "quarantined",
})

MEMORY_STATUSES = frozenset({
    "active",
    "faded",
    "forgotten",
    "disputed",
    "superseded",
    "deleted",
    "quarantined",
})

_CJK_RUN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")
_ASCII_WORD = re.compile(r"[a-z0-9_]{2,}", re.I)

DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    # Layer 1: Raw Events (full un-truncated messages + captions + tool receipts)
    """
    CREATE TABLE IF NOT EXISTS raw_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_key TEXT UNIQUE,
        platform TEXT NOT NULL DEFAULT 'qq',
        chat_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        sender_id TEXT NOT NULL DEFAULT '',
        sender_name TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'user',
        content TEXT NOT NULL,
        captions_json TEXT NOT NULL DEFAULT '[]',
        tool_receipts_json TEXT NOT NULL DEFAULT '[]',
        meta_json TEXT NOT NULL DEFAULT '{}',
        ts REAL NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_chat_ts ON raw_messages(chat_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_raw_messages_scope_ts ON raw_messages(scope, ts)",
    # Layer 2: Long-Term Memories, Relations, Corrections, Tombstones
    """
    CREATE TABLE IF NOT EXISTS memories (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        content TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        platform TEXT NOT NULL DEFAULT 'qq',
        chat_id TEXT NOT NULL DEFAULT '',
        owner_qq TEXT NOT NULL DEFAULT '',
        privacy_scope TEXT NOT NULL,
        is_subjective INTEGER NOT NULL DEFAULT 0,
        importance INTEGER NOT NULL DEFAULT 1,
        retention REAL NOT NULL DEFAULT 1.0,
        uses INTEGER NOT NULL DEFAULT 0,
        last_used REAL NOT NULL DEFAULT 0,
        emotion TEXT NOT NULL DEFAULT '',
        emotion_strength REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'active',
        superseded_by TEXT NOT NULL DEFAULT '',
        source_ref TEXT NOT NULL DEFAULT '',
        evidence_json TEXT NOT NULL DEFAULT '[]',
        meta_json TEXT NOT NULL DEFAULT '{}',
        event_ts REAL NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_memories_scope_chat_status ON memories(privacy_scope, chat_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_memories_kind_status ON memories(kind, status)",
    "CREATE INDEX IF NOT EXISTS idx_memories_event_ts ON memories(event_ts)",
    """
    CREATE TABLE IF NOT EXISTS relations (
        id TEXT PRIMARY KEY,
        memory_id TEXT NOT NULL DEFAULT '',
        subject TEXT NOT NULL,
        predicate TEXT NOT NULL,
        object TEXT NOT NULL,
        chat_id TEXT NOT NULL DEFAULT '',
        privacy_scope TEXT NOT NULL,
        confidence REAL NOT NULL DEFAULT 0.8,
        status TEXT NOT NULL DEFAULT 'active',
        superseded_by TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_relations_scope_chat_status ON relations(privacy_scope, chat_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_relations_memory ON relations(memory_id)",
    """
    CREATE TABLE IF NOT EXISTS memory_corrections (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        replacement_id TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL,
        reason TEXT NOT NULL,
        evidence_text TEXT NOT NULL DEFAULT '',
        evidence_msg_id TEXT NOT NULL DEFAULT '',
        actor TEXT NOT NULL DEFAULT 'system',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_corrections_target ON memory_corrections(target_type, target_id)",
    """
    CREATE TABLE IF NOT EXISTS tombstones (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        actor TEXT NOT NULL DEFAULT 'owner',
        propagated_ids_json TEXT NOT NULL DEFAULT '[]',
        deleted_at REAL NOT NULL,
        UNIQUE(target_type, target_id)
    )
    """,
    # Layer 3: Knowledge Cards, Jargon, Lessons, Merge Queue
    """
    CREATE TABLE IF NOT EXISTS knowledge_cards (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        aliases_json TEXT NOT NULL DEFAULT '[]',
        kind TEXT NOT NULL DEFAULT '',
        what TEXT NOT NULL DEFAULT '',
        facts_json TEXT NOT NULL DEFAULT '[]',
        unsure_json TEXT NOT NULL DEFAULT '[]',
        opinion TEXT NOT NULL DEFAULT '',
        links_json TEXT NOT NULL DEFAULT '[]',
        corrections_json TEXT NOT NULL DEFAULT '[]',
        privacy_scope TEXT NOT NULL DEFAULT 'public',
        source_chats_json TEXT NOT NULL DEFAULT '[]',
        level INTEGER NOT NULL DEFAULT 0,
        uses INTEGER NOT NULL DEFAULT 0,
        last_used REAL NOT NULL DEFAULT 0,
        last_seen REAL NOT NULL DEFAULT 0,
        half_life_days REAL NOT NULL DEFAULT 30.0,
        status TEXT NOT NULL DEFAULT 'active',
        merged_into TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_knowledge_status_scope ON knowledge_cards(status, privacy_scope)",
    """
    CREATE TABLE IF NOT EXISTS jargon_terms (
        id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL,
        term TEXT NOT NULL,
        meaning TEXT NOT NULL,
        examples_json TEXT NOT NULL DEFAULT '[]',
        uses INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active',
        meta_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_jargon_chat ON jargon_terms(chat_id, status)",
    """
    CREATE TABLE IF NOT EXISTS behavior_lessons (
        id TEXT PRIMARY KEY,
        situation TEXT NOT NULL,
        lesson TEXT NOT NULL,
        where_scope TEXT NOT NULL DEFAULT '',
        count INTEGER NOT NULL DEFAULT 1,
        strong INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active',
        evidence_json TEXT NOT NULL DEFAULT '[]',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS merge_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        confidence REAL NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        snapshot_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    # Layer 4: Self & Life (Diaries, Self-Facts, People, Persona Versions)
    """
    CREATE TABLE IF NOT EXISTS diary_entries (
        id TEXT PRIMARY KEY,
        period TEXT NOT NULL,
        period_key TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT '',
        full_text TEXT NOT NULL,
        public_text TEXT NOT NULL,
        brief TEXT NOT NULL DEFAULT '',
        todos_json TEXT NOT NULL DEFAULT '[]',
        written_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_diary_period ON diary_entries(period, period_key)",
    """
    CREATE TABLE IF NOT EXISTS self_facts (
        id TEXT PRIMARY KEY,
        origin TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        fact TEXT NOT NULL,
        count INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'active',
        evidence_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS person_identities (
        person_key TEXT PRIMARY KEY,
        display_name TEXT NOT NULL DEFAULT '',
        is_owner INTEGER NOT NULL DEFAULT 0,
        accounts_json TEXT NOT NULL DEFAULT '{}',
        aliases_json TEXT NOT NULL DEFAULT '[]',
        note TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS persona_versions (
        id TEXT PRIMARY KEY,
        filename TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        content TEXT NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    # Layer 5: Operational State (Open Loops, Action Jobs, Task Watermarks)
    """
    CREATE TABLE IF NOT EXISTS open_loops (
        id TEXT PRIMARY KEY,
        chat_id TEXT NOT NULL DEFAULT '',
        privacy_scope TEXT NOT NULL,
        person_id TEXT NOT NULL DEFAULT '',
        person_name TEXT NOT NULL DEFAULT '',
        what TEXT NOT NULL,
        quote TEXT NOT NULL DEFAULT '',
        due_date TEXT NOT NULL DEFAULT '',
        importance INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'open',
        result TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_loops_scope_status ON open_loops(privacy_scope, chat_id, status)",
    """
    CREATE TABLE IF NOT EXISTS action_jobs (
        job_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        umo TEXT NOT NULL DEFAULT '',
        turn_id TEXT NOT NULL DEFAULT '',
        actions_json TEXT NOT NULL DEFAULT '[]',
        has_side_effect INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL,
        receipts_json TEXT NOT NULL DEFAULT '[]',
        error TEXT NOT NULL DEFAULT '',
        delivered INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_watermarks (
        task_name TEXT PRIMARY KEY,
        last_message_id INTEGER NOT NULL DEFAULT 0,
        cursor_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    )
    """,
    # Layer 6: Derived Search Index (Exact float16 Vectors, FTS5, Scoped Person Profiles)
    """
    CREATE TABLE IF NOT EXISTS vectors (
        owner_type TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        model TEXT NOT NULL,
        dim INTEGER NOT NULL,
        dtype TEXT NOT NULL DEFAULT 'float16',
        vec BLOB NOT NULL,
        text_hash TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (owner_type, owner_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vectors_type_model ON vectors(owner_type, model)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
        owner_type UNINDEXED,
        owner_id UNINDEXED,
        chat_id UNINDEXED,
        privacy_scope UNINDEXED,
        status UNINDEXED,
        tokens,
        content_raw UNINDEXED,
        tokenize='unicode61'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS person_profiles (
        person_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        profile_text TEXT NOT NULL,
        evidence_ids_json TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL,
        PRIMARY KEY (person_key, scope)
    )
    """,
)


def tokenize_fts(text: str) -> str:
    """Produce CJK bigram/unigram + ASCII lowercase tokens for SQLite FTS5 unicode61."""
    if not text:
        return ""
    tokens: list[str] = []
    for word in _ASCII_WORD.findall(text.lower()):
        tokens.append(word)
    for run in _CJK_RUN.findall(text):
        n = len(run)
        if n == 1:
            tokens.append(run)
        else:
            for i in range(n - 1):
                tokens.append(run[i : i + 2])
            if n <= 4:
                tokens.append(run)
            for ch in run:
                tokens.append(ch)
    return " ".join(tokens)


def text_sha1(text: str) -> str:
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:16]


def pack_f16(vector: list[float] | tuple[float, ...]) -> tuple[bytes, int]:
    """L2-normalize a float vector and pack as exact little-endian float16 bytes."""
    if not vector:
        raise ValueError("empty vector")
    if np is not None:
        arr = np.asarray(vector, dtype=np.float32)
        if not np.all(np.isfinite(arr)):
            raise ValueError("non-finite vector values")
        norm = float(np.linalg.norm(arr))
        if norm <= 0 or not math.isfinite(norm):
            raise ValueError("zero norm vector")
        arr = (arr / norm).astype("<f2")
        return arr.tobytes(), int(arr.shape[0])
    norm = math.hypot(*vector)
    if norm <= 0 or not math.isfinite(norm):
        raise ValueError("zero norm vector")
    normed = [float(x) / norm for x in vector]
    return struct.pack(f"<{len(normed)}e", *normed), len(normed)


def unpack_f16(blob: bytes, dim: int):
    """Unpack float16 bytes into a float32 numpy array (or Python list if numpy absent)."""
    if np is not None:
        return np.frombuffer(blob, dtype="<f2", count=dim).astype(np.float32)
    return list(struct.unpack(f"<{dim}e", blob))


def default_db_path() -> Path:
    from kaju_core import paths
    return Path(paths.self_dir("kaju_mem")) / "kaju_mem.db"


class MemoryDB:
    """Thread-safe SQLite WAL connection manager for kaju_mem.db."""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path is not None else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = self._open()
        self._init_schema()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self.transaction() as conn:
            for ddl in DDL_STATEMENTS:
                conn.execute(ddl)
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES('created_at', ?)",
                (str(round(time.time(), 3)),),
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            # Repository calls can share a larger unit of work. Only its owner commits.
            if self._conn.in_transaction:
                yield self._conn
                return
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    @contextmanager
    def readonly(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def quick_check(self) -> bool:
        with self.readonly() as conn:
            row = conn.execute("PRAGMA quick_check").fetchone()
            return bool(row and str(row[0]).lower() == "ok")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
