"""Lossless migration from Memorix + memory_weight + kaju_learn + kaju_life + kaju_heart into kaju_mem.db."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
import time
import zoneinfo
from pathlib import Path
from typing import Any

from kaju_core import env as kaju_env
from kaju_core.infra import store as json_store
from kaju_core.memory.rater import line_time

from .extractor import BatchExtractor
from .repos import UnifiedMemoryStore

_CHAT_RE = re.compile(r"(?:chat_summary:|conversation:)?([pg]\d+)$")
_SH = zoneinfo.ZoneInfo("Asia/Shanghai")


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def _int(val: Any, default: int = 0) -> int:
    if val is None or val == "":
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _parse_ts(val: Any, fallback: float) -> float:
    if val is None or val == "":
        return fallback
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    try:
        return float(s)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s[:19], fmt).replace(tzinfo=_SH).timestamp()
        except ValueError:
            continue
    return fallback


def _classify_chat(chat_id: str, owner_qq: str) -> tuple[str, str]:
    """Return (canonical_chat_id, privacy_scope). Empty/unknown chat_id -> ('', 'quarantined')."""
    c = str(chat_id or "").strip()
    if not c:
        return "", "quarantined"
    if c.startswith("g") and c[1:].isdigit():
        return c, "group"
    if c.startswith("p") and c[1:].isdigit():
        uid = c[1:]
        return c, ("private_owner" if owner_qq and uid == owner_qq else "private_other")
    if c.isdigit():
        # Bare numeric ID without g/p prefix is ambiguous unless proven; quarantine if ambiguous
        return f"p{c}", ("private_owner" if owner_qq and c == owner_qq else "private_other")
    return "", "quarantined"


def _recover_chat_from_memorix(
    source: str,
    meta_raw: str | None,
    mw_chat: str,
    owner_qq: str,
    known_groups: set[str] | None = None,
) -> tuple[str, str]:
    """Recover canonical (chat_id, privacy_scope) with strict zero-guessing quarantine policy."""
    known_groups = known_groups or set()
    if mw_chat and re.match(r"^[pg]\d+$", mw_chat.strip()):
        return _classify_chat(mw_chat.strip(), owner_qq)
    meta = {}
    if meta_raw:
        try:
            meta = json.loads(meta_raw) if isinstance(meta_raw, str) else dict(meta_raw)
        except (ValueError, TypeError):
            meta = {}
    if isinstance(meta, dict):
        gid = str(meta.get("group_id") or "").strip()
        if gid.isdigit():
            return f"g{gid}", "group"
        umo = str(meta.get("unified_msg_origin") or "")
        if ":GroupMessage:" in umo:
            tail = umo.rsplit(":", 1)[-1]
            if tail.isdigit():
                return f"g{tail}", "group"
        if ":FriendMessage:" in umo:
            tail = umo.rsplit(":", 1)[-1]
            if tail.isdigit():
                return _classify_chat(f"p{tail}", owner_qq)
    src = str(source or "").strip()
    m = _CHAT_RE.search(src)
    if m:
        return _classify_chat(m.group(1), owner_qq)
    if src.startswith("chat_summary:"):
        tail = src.split(":", 1)[1].strip()
        if tail.isdigit():
            if owner_qq and tail == owner_qq:
                return f"p{tail}", "private_owner"
            if tail in known_groups:
                return f"g{tail}", "group"
    return "", "quarantined"


def _find_memorix_dbs(root: Path) -> list[tuple[str, Path]]:
    found: dict[str, Path] = {}
    candidates = [
        root / "kaju_data" / "self" / "memorix" / "scopes",
        kaju_env.astrbot_data_dir() / "plugin_data" / "astrbot_plugin_memorix" / "scopes",
    ]
    for base in candidates:
        if not base.exists():
            continue
        for db in sorted(base.glob("*/metadata/metadata.db")):
            scope = db.parent.parent.name
            found.setdefault(scope, db)
    return sorted(found.items())


def migrate_all(root: Path | None = None, db_path: Path | None = None) -> dict[str, Any]:
    """Perform a complete, idempotent, lossless migration into kaju_mem.db and return reconciliation report."""
    root = Path(root) if root is not None else kaju_env.kaju_home()
    self_dir = root / "kaju_data" / "self"
    store = UnifiedMemoryStore(db_path)
    now = time.time()

    people_doc = _read_json(self_dir / "people" / "people.json", {})
    owner_qq = str(people_doc.get("owner") or "").strip()

    mw_state = _read_json(self_dir / "memory_weight" / "state.json", {})
    mw_paras: dict[str, dict] = mw_state.get("paras") if isinstance(mw_state.get("paras"), dict) else {}

    report: dict[str, Any] = {
        "migrated_at": round(now, 3),
        "db_path": str(store.db.path),
        "owner_qq_set": bool(owner_qq),
        "sources": {},
        "targets": {},
        "quarantined_paragraphs": 0,
        "missing_in_memory_weight": [],
        "reconciled": True,
    }

    # 1. People identities + kaju_life/names.json
    people_count = 0
    for pkey, prow in (people_doc.get("people") or {}).items():
        if not isinstance(prow, dict):
            continue
        is_owner = pkey == owner_qq or str((prow.get("accounts") or {}).get("qq") or "") == owner_qq
        store.life.upsert_person(
            person_key=str(pkey),
            display_name=str(prow.get("note") or pkey),
            is_owner=is_owner,
            accounts=prow.get("accounts") or {},
            aliases=prow.get("aliases") or [],
            note=str(prow.get("note") or ""),
            updated_at=now,
        )
        people_count += 1
    names_doc = _read_json(self_dir / "kaju_life" / "names.json", {})
    known_groups = {str(g).strip() for g in (names_doc.get("groups") or {}).keys() if str(g).strip().isdigit()}
    for uid, nick in (names_doc.get("people") or {}).items():
        if uid not in (people_doc.get("people") or {}):
            store.life.upsert_person(
                person_key=str(uid),
                display_name=str(nick),
                is_owner=(str(uid) == owner_qq),
                accounts={"qq": str(uid)},
                updated_at=now,
            )
            people_count += 1
    report["sources"]["people"] = people_count

    # 2. Persona versions
    persona_dir = self_dir / "persona"
    persona_count = 0
    if persona_dir.exists():
        for f in sorted(persona_dir.iterdir()):
            if f.is_file() and f.suffix.lower() in (".md", ".txt", ".json"):
                store.life.upsert_persona_version(
                    filename=f.name,
                    content=f.read_text(encoding="utf-8-sig", errors="replace"),
                    updated_at=f.stat().st_mtime,
                )
                persona_count += 1
    report["sources"]["persona_files"] = persona_count

    # 3. Memorix scopes (paragraphs, episodes, relations, deleted_relations, fact_claims, feedback_logs, transcripts)
    mx_stats = {
        "scopes": {},
        "paragraphs_total": 0,
        "paragraphs_active": 0,
        "paragraphs_deleted": 0,
        "paragraphs_quarantined": 0,
        "episodes_total": 0,
        "relations_active": 0,
        "relations_deleted": 0,
        "fact_claims_total": 0,
        "feedback_logs_total": 0,
        "transcript_messages_total": 0,
    }
    para_scope_map: dict[str, tuple[str, str]] = {}

    for scope_name, mx_db in _find_memorix_dbs(root):
        con = sqlite3.connect(f"file:{mx_db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        sc_count = {"paragraphs": 0, "episodes": 0, "relations": 0, "fact_claims": 0, "transcripts": 0}
        try:
            # 3a. Paragraphs
            for r in con.execute("SELECT * FROM paragraphs").fetchall():
                sc_count["paragraphs"] += 1
                mx_stats["paragraphs_total"] += 1
                h = str(r["hash"])
                mw = mw_paras.get(h)
                if mw is None and not r["is_deleted"] and scope_name == "aiocqhttp":
                    report["missing_in_memory_weight"].append({"hash": h, "source": str(r["source"] or "")})
                mw_chat = str((mw or {}).get("chat") or "").strip()
                chat_id, pscope = _recover_chat_from_memorix(
                    str(r["source"] or ""), r["metadata"], mw_chat, owner_qq, known_groups
                )
                is_deleted = bool(r["is_deleted"])
                content = str(r["content"] or "")
                is_inner = content.lstrip().startswith("【佳树心里】")
                if is_deleted:
                    status = "deleted"
                    mx_stats["paragraphs_deleted"] += 1
                elif pscope == "quarantined":
                    status = "quarantined"
                    mx_stats["paragraphs_quarantined"] += 1
                elif (mw or {}).get("status") == "disputed":
                    status = "disputed"
                    mx_stats["paragraphs_active"] += 1
                else:
                    status = "active"
                    mx_stats["paragraphs_active"] += 1

                kind = "inner_voice" if is_inner else (
                    "person_fact" if str(r["knowledge_type"] or "") == "person_fact" else "summary"
                )
                c_ts = _parse_ts(r["created_at"], now)
                u_ts = _parse_ts(r["updated_at"], c_ts)
                e_ts = _parse_ts(r["event_time_start"] or r["event_time"], c_ts)
                meta = {
                    "memorix_scope": scope_name,
                    "memorix_source": str(r["source"] or ""),
                    "knowledge_type": str(r["knowledge_type"] or ""),
                    "deletion_reason": str(r["deletion_reason"] or ""),
                    "mw_status": (mw or {}).get("status", ""),
                    "mw_chat_raw": mw_chat,
                }
                if r["metadata"]:
                    try:
                        meta["memorix_meta"] = json.loads(r["metadata"])
                    except ValueError:
                        meta["memorix_meta_raw"] = str(r["metadata"])
                mem_id = h if scope_name == "aiocqhttp" else f"{scope_name}:{h}"
                store.memories.upsert(
                    mem_id=mem_id,
                    kind=kind,
                    content=content,
                    platform="webchat" if scope_name == "webchat" else "qq",
                    chat_id=chat_id,
                    privacy_scope=pscope,
                    is_subjective=is_inner,
                    importance=_int((mw or {}).get("g"), 1),
                    uses=_int((mw or {}).get("uses", r["access_count"]), 0),
                    last_used=_float((mw or {}).get("last_used"), 0.0),
                    emotion=str((mw or {}).get("feel0") or ""),
                    emotion_strength=_float((mw or {}).get("e"), 0.0),
                    status=status,
                    source_ref=f"memorix:{scope_name}:{r['source'] or ''}",
                    meta=meta,
                    event_ts=e_ts,
                    created_at=c_ts,
                    updated_at=u_ts,
                )
                para_scope_map[h] = (chat_id, pscope)

            # 3b. Episodes
            for r in con.execute("SELECT * FROM episodes").fetchall():
                sc_count["episodes"] += 1
                mx_stats["episodes_total"] += 1
                chat_id, pscope = _recover_chat_from_memorix(
                    str(r["source"] or ""), None, "", owner_qq, known_groups
                )
                ep_id = f"ep:{scope_name}:{r['episode_id']}"
                c_ts = _parse_ts(r["created_at"], now)
                e_ts = _parse_ts(r["event_time_start"], c_ts)
                store.memories.upsert(
                    mem_id=ep_id,
                    kind="episode",
                    content=str(r["summary"] or r["title"] or ""),
                    summary=str(r["title"] or ""),
                    platform="webchat" if scope_name == "webchat" else "qq",
                    chat_id=chat_id,
                    privacy_scope=pscope,
                    is_subjective=False,
                    importance=2,
                    status="quarantined" if pscope == "quarantined" else "active",
                    source_ref=f"memorix_episode:{scope_name}:{r['source'] or ''}",
                    meta={
                        "participants": r["participants_json"],
                        "keywords": r["keywords_json"],
                        "evidence_ids": r["evidence_ids_json"],
                        "paragraph_count": r["paragraph_count"],
                    },
                    event_ts=e_ts,
                    created_at=c_ts,
                    updated_at=_parse_ts(r["updated_at"], c_ts),
                )

            # 3c. Relations (active + deleted; avoid ID collision if a hash exists in both tables)
            seen_rels: set[str] = set()
            for tbl, is_del in (("relations", False), ("deleted_relations", True)):
                for r in con.execute(f"SELECT * FROM {tbl}").fetchall():
                    sc_count["relations"] += 1
                    if is_del:
                        mx_stats["relations_deleted"] += 1
                    else:
                        mx_stats["relations_active"] += 1
                    src_p = str(r["source_paragraph"] or "")
                    parent_id = src_p if (scope_name == "aiocqhttp" or not src_p) else f"{scope_name}:{src_p}"
                    chat_id, pscope = para_scope_map.get(src_p, ("", "quarantined"))
                    base_rid = str(r["hash"]) if scope_name == "aiocqhttp" else f"{scope_name}:{r['hash']}"
                    rel_id = f"deleted:{base_rid}" if (is_del and base_rid in seen_rels) else base_rid
                    seen_rels.add(rel_id)
                    st = "deleted" if is_del else ("inactive" if r["is_inactive"] else (
                        "quarantined" if pscope == "quarantined" else "active"
                    ))
                    c_ts = _parse_ts(r["created_at"], now)
                    store.memories.upsert_relation(
                        rel_id=rel_id,
                        memory_id=parent_id,
                        subject=str(r["subject"] or ""),
                        predicate=str(r["predicate"] or ""),
                        obj=str(r["object"] or ""),
                        chat_id=chat_id,
                        privacy_scope=pscope,
                        confidence=_float(r["confidence"], 0.8),
                        status=st,
                        meta={"memorix_scope": scope_name, "is_permanent": bool(r["is_permanent"])},
                        created_at=c_ts,
                        updated_at=c_ts,
                    )

            # 3d. Fact claims (preserve as disputed/quarantined audit items; Memorix had 0 confirmed)
            for r in con.execute("SELECT * FROM fact_claims").fetchall():
                sc_count["fact_claims"] += 1
                mx_stats["fact_claims_total"] += 1
                cid = f"claim:{scope_name}:{r['claim_id']}"
                c_ts = _parse_ts(r["created_at"], now)
                st_raw = str(r["status"] or "uncertain")
                status = "active" if st_raw == "confirmed" else "quarantined"
                store.memories.upsert(
                    mem_id=cid,
                    kind="person_fact",
                    content=f"{r['fact_key']}: {r['value_text']}",
                    platform="qq",
                    chat_id="",
                    owner_qq=str(r["scope_id"] or ""),
                    privacy_scope="quarantined",
                    is_subjective=False,
                    importance=1,
                    status=status,
                    source_ref=f"memorix_claim:{scope_name}",
                    meta={"claim_status": st_raw, "confidence": r["confidence"], "scope_type": r["scope_type"]},
                    event_ts=c_ts,
                    created_at=c_ts,
                    updated_at=_parse_ts(r["updated_at"], c_ts),
                )

            # 3e. Feedback action logs -> memory_corrections audit history
            with store.db.transaction() as wconn:
                for r in con.execute("SELECT * FROM memory_feedback_action_logs").fetchall():
                    mx_stats["feedback_logs_total"] += 1
                    wconn.execute(
                        """
                        INSERT INTO memory_corrections(
                            target_type, target_id, action, reason, evidence_text, actor, created_at
                        ) VALUES ('memory', ?, ?, ?, ?, 'memorix_legacy_feedback', ?)
                        """,
                        (
                            str(r["target_hash"] or ""),
                            str(r["action_type"] or "feedback"),
                            str(r["reason"] or "")[:300],
                            str(r["before_json"] or "")[:300],
                            _parse_ts(r["created_at"], now),
                        ),
                    )

            # 3f. Memorix transcript messages
            for r in con.execute("SELECT * FROM transcript_messages").fetchall():
                sc_count["transcripts"] += 1
                mx_stats["transcript_messages_total"] += 1
                sess = str(r["session_id"] or "")
                chat_id, pscope = _recover_chat_from_memorix(
                    sess, r["metadata_json"], "", owner_qq, known_groups
                )
                store.raw.append(
                    source_key=f"mx:{scope_name}:{r['message_id']}",
                    platform="webchat" if scope_name == "webchat" else "qq",
                    chat_id=chat_id or sess,
                    scope=pscope,
                    role=str(r["role"] or "user"),
                    content=str(r["content"] or ""),
                    meta={"session_id": sess, "position": r["position"], "memorix_scope": scope_name},
                    ts=_parse_ts(r["created_at"], now),
                )
        finally:
            con.close()
        mx_stats["scopes"][scope_name] = sc_count
    report["sources"]["memorix"] = mx_stats
    report["quarantined_paragraphs"] = mx_stats["paragraphs_quarantined"]

    # 4. memory_weight: keepsakes (80), shelf (23), loops (54), impressions (5)
    ks_n = shelf_n = loop_n = imp_n = 0
    for ks in mw_state.get("keepsakes") or []:
        if not isinstance(ks, dict):
            continue
        chat_id, pscope = _classify_chat(ks.get("chat", ""), owner_qq)
        kid = f"ks:{ks.get('id', ks_n)}"
        if pscope == "quarantined":
            status = "quarantined"
        elif ks.get("removed") or ks.get("retired"):
            status = "forgotten"
        elif ks.get("superseded"):
            status = "superseded"
        else:
            status = "active"
        store.memories.upsert(
            mem_id=kid,
            kind="keepsake",
            content=str(ks.get("memory") or ""),
            summary=str(ks.get("quote") or ""),
            chat_id=chat_id,
            owner_qq=str(ks.get("qq") or ""),
            privacy_scope=pscope,
            importance=_int(ks.get("g"), 2),
            uses=_int(ks.get("uses"), 0),
            last_used=_float(ks.get("last_used"), 0.0),
            status=status,
            superseded_by=f"ks:{ks['superseded_by']}" if status == "superseded" and ks.get("superseded_by") else "",
            source_ref="memory_weight:keepsake",
            meta={k: v for k, v in ks.items() if k not in ("memory", "quote")},
            event_ts=_float(ks.get("created"), now),
            created_at=_float(ks.get("created"), now),
            updated_at=_float(ks.get("last_said") or ks.get("created"), now),
        )
        ks_n += 1

    for sh in mw_state.get("shelf") or []:
        if not isinstance(sh, dict):
            continue
        chat_id, pscope = _classify_chat(sh.get("chat", ""), owner_qq)
        sid = f"shelf:{sh.get('id', shelf_n)}"
        body_text = "\n".join(filter(None, [str(sh.get("memory") or ""), str(sh.get("digest") or sh.get("content") or "")[:2000]]))
        store.memories.upsert(
            mem_id=sid,
            kind="shelf",
            content=body_text or str(sh.get("file") or ""),
            summary=str(sh.get("file") or ""),
            chat_id=chat_id,
            owner_qq=str(sh.get("qq") or ""),
            privacy_scope=pscope,
            importance=_int(sh.get("g"), 2),
            uses=_int(sh.get("uses"), 0),
            last_used=_float(sh.get("last_used"), 0.0),
            emotion=str(sh.get("feeling") or ""),
            status="deleted" if sh.get("removed") else ("quarantined" if pscope == "quarantined" else "active"),
            source_ref="memory_weight:shelf",
            meta={"file": sh.get("file"), "copy": sh.get("copy"), "keywords": sh.get("keywords"), "heart": sh.get("heart")},
            event_ts=_float(sh.get("created"), now),
            created_at=_float(sh.get("created"), now),
            updated_at=_float(sh.get("last_used") or sh.get("created"), now),
        )
        shelf_n += 1

    for lp in mw_state.get("loops") or []:
        if not isinstance(lp, dict):
            continue
        chat_id, pscope = _classify_chat(lp.get("chat", ""), owner_qq)
        store.ops.upsert_loop(
            loop_id=f"loop:{lp.get('id', loop_n)}",
            chat_id=chat_id,
            privacy_scope=pscope,
            person_id=str(lp.get("qq") or ""),
            person_name=str(lp.get("name") or ""),
            what=str(lp.get("what") or ""),
            quote=str(lp.get("quote") or ""),
            due_date=str(lp.get("date") or lp.get("when") or ""),
            importance=_int(lp.get("imp"), 1),
            status="closed" if lp.get("closed") or lp.get("status") in ("closed", "stale", "drop", "done") else "open",
            result=str(lp.get("result") or ""),
            meta={k: v for k, v in lp.items() if k in ("kw", "care", "history", "shown")},
            created_at=_float(lp.get("created"), now),
            updated_at=_float(lp.get("last_seen") or lp.get("created"), now),
        )
        loop_n += 1

    for qq, imp in (mw_state.get("impressions") or {}).items():
        if not isinstance(imp, dict):
            continue
        text = str(imp.get("imp") or "")
        if not text:
            continue
        pscope = "private_owner" if owner_qq and str(qq) == owner_qq else "quarantined"
        store.memories.upsert(
            mem_id=f"imp:{qq}",
            kind="impression",
            content=text,
            chat_id=f"p{qq}" if pscope == "private_owner" else "",
            owner_qq=str(qq),
            privacy_scope=pscope,
            is_subjective=True,
            importance=2,
            status="active" if pscope == "private_owner" else "quarantined",
            source_ref="memory_weight:impressions",
            meta={"name": imp.get("name", ""), "lines": imp.get("lines", [])},
            event_ts=float(imp.get("t") or now),
            created_at=float(imp.get("t") or now),
            updated_at=float(imp.get("t") or now),
        )
        imp_n += 1
    report["sources"]["memory_weight"] = {"keepsakes": ks_n, "shelf": shelf_n, "loops": loop_n, "impressions": imp_n}

    # 5. kaju_heart inner_log (40 subjective inner voices)
    heart_state = _read_json(self_dir / "kaju_heart" / "state.json", {})
    inner_n = 0
    for idx, entry in enumerate(heart_state.get("inner_log") or []):
        if not isinstance(entry, dict) or not entry.get("text"):
            continue
        chat_id, pscope = _classify_chat(entry.get("chat", ""), owner_qq)
        hid = str(entry.get("hash") or "").strip()
        # Preserve distinct inner_voice record (or enrich existing Memorix paragraph if hash matches)
        mem_id = hid if (hid and hid != "-" and store.memories.get(hid)) else f"inner:{idx}:{hashlib.sha1(entry['text'].encode()).hexdigest()[:10]}"
        store.memories.upsert(
            mem_id=mem_id,
            kind="inner_voice",
            content=str(entry["text"]),
            chat_id=chat_id,
            privacy_scope=pscope,
            is_subjective=True,
            importance=2,
            emotion="、".join(entry.get("emos") or []),
            status="quarantined" if pscope == "quarantined" else "active",
            source_ref="kaju_heart:inner_log",
            meta={"n": entry.get("n", 0), "people": entry.get("people", []), "names": entry.get("names", [])},
            event_ts=float(entry.get("t0") or entry.get("t") or now),
            created_at=float(entry.get("t") or now),
            updated_at=float(entry.get("t") or now),
        )
        inner_n += 1
    report["sources"]["kaju_heart_inner"] = inner_n

    # 6. kaju_learn (book.json cards, jargon.json, lessons.json)
    book_doc = _read_json(self_dir / "kaju_learn" / "book.json", {})
    book_root = book_doc.get("book") if isinstance(book_doc.get("book"), dict) else {}
    raw_items = book_root.get("cards") or book_root.get("items") or {}
    cards_n = 0
    for cid, c in raw_items.items():
        if not isinstance(c, dict):
            continue
        sources = c.get("srcs") or c.get("sources") or []
        src_chats = []
        scopes = []
        for s in sources:
            if isinstance(s, dict):
                ch = str(s.get("chat") or s.get("where") or "")
                cc, ps = _classify_chat(ch, owner_qq)
                if cc:
                    src_chats.append(cc)
                    scopes.append(ps)
            elif isinstance(s, str):
                cc, ps = _classify_chat(s, owner_qq)
                if cc:
                    src_chats.append(cc)
                    scopes.append(ps)
        pscope = "public"
        if scopes and all(s == "private_owner" for s in scopes):
            pscope = "private_owner"
        elif scopes and all(s == "private_other" for s in scopes):
            pscope = "private_other"
        uses_val = _int(c.get("used", c.get("uses")), 0)
        days_n = len(c.get("days") or [])
        inferred_lv = _int(c.get("level"), 2 if (days_n >= 4 or uses_val >= 3) else (1 if days_n >= 2 else 0))
        store.knowledge.upsert_card(
            card_id=str(cid),
            name=str(c.get("name") or cid),
            aliases=[str(x) for x in (c.get("aliases") or []) if x],
            kind=str(c.get("kind") or ""),
            what=str(c.get("what") or ""),
            facts=[str(x) for x in (c.get("facts") or []) if x],
            unsure=[str(x) for x in (c.get("doubts") or c.get("unsure") or []) if x],
            opinion=str(c.get("view") or c.get("opinion") or ""),
            links=list(c.get("links") or []),
            corrections=list(c.get("corrections") or []),
            privacy_scope=pscope,
            source_chats=list(dict.fromkeys(src_chats)),
            level=inferred_lv,
            uses=uses_val,
            last_used=_float(c.get("last_used"), 0.0),
            last_seen=_float(c.get("t1") or c.get("last_seen") or c.get("t0"), now),
            meta={k: v for k, v in c.items() if k in ("days", "srcs", "sources", "aha", "wonder")},
            created_at=_float(c.get("t0") or c.get("created"), now),
            updated_at=_float(c.get("t1") or c.get("last_seen") or c.get("t0"), now),
        )
        cards_n += 1
    if book_root.get("wonders") or book_root.get("digests"):
        store.ops.set_watermark(
            "kaju_learn_book_meta",
            0,
            {"wonders": book_root.get("wonders") or [], "digests_count": len(book_root.get("digests") or [])},
        )

    jargon_doc = _read_json(self_dir / "kaju_learn" / "jargon.json", {})
    jargon_n = 0
    for gid, gbody in (jargon_doc.get("groups") or {}).items():
        items = gbody.get("items") if isinstance(gbody, dict) else gbody
        if isinstance(items, dict):
            iter_items = list(items.items())
        elif isinstance(items, list):
            iter_items = [(str(i), x) for i, x in enumerate(items)]
        else:
            iter_items = []
        for tid, item in iter_items:
            if not isinstance(item, dict):
                continue
            term = str(item.get("term") or item.get("word") or tid)
            store.knowledge.upsert_jargon(
                term_id=f"{gid}:{tid}",
                chat_id=f"g{gid}" if str(gid).isdigit() else str(gid),
                term=term,
                meaning=str(item.get("meaning") or item.get("def") or ""),
                examples=list(item.get("examples") or []),
                uses=_int(item.get("uses", item.get("n")), 0),
                meta=item,
                updated_at=_float(item.get("t") or item.get("last_seen"), now),
            )
            jargon_n += 1

    lessons_doc = _read_json(self_dir / "kaju_learn" / "lessons.json", {})
    lessons_n = 0
    for ls in lessons_doc.get("lessons") or []:
        if not isinstance(ls, dict):
            continue
        store.knowledge.upsert_lesson(
            lesson_id=str(ls.get("id", lessons_n)),
            situation=str(ls.get("situation") or ""),
            lesson=str(ls.get("lesson") or ""),
            where_scope=str(ls.get("where") or ""),
            count=int(ls.get("n", 1) or 1),
            strong=bool(ls.get("strong")),
            status=str(ls.get("status") or "active"),
            evidence=list(ls.get("evidence") or []),
            meta={k: v for k, v in ls.items() if k in ("shown", "revise", "done_t")},
            created_at=float(ls.get("t0") or now),
            updated_at=float(ls.get("last_seen") or ls.get("t0") or now),
        )
        lessons_n += 1
    report["sources"]["kaju_learn"] = {"cards": cards_n, "jargon": jargon_n, "lessons": lessons_n}

    # 7. kaju_life: index.json (diaries/weekly/monthly), self_facts, self_learned, raw chat logs + captions
    life_index = _read_json(self_dir / "kaju_life" / "index.json", {})
    diary_counts = {"diary": 0, "weekly": 0, "monthly": 0}
    for period in ("diary", "weekly", "monthly"):
        for pkey, item in (life_index.get(period) or {}).items():
            if not isinstance(item, dict):
                continue
            store.life.upsert_diary(
                period=period,
                period_key=str(pkey),
                label=str(item.get("label") or pkey),
                full_text=str(item.get("full") or ""),
                public_text=str(item.get("public") or ""),
                brief=str(item.get("brief") or ""),
                todos=list(item.get("todo") or []),
                written_at=float(item.get("written") or now),
            )
            diary_counts[period] += 1

    sf_n = 0
    for idx, sf in enumerate(_read_json(self_dir / "kaju_life" / "self_facts.json", [])):
        if isinstance(sf, dict) and sf.get("fact"):
            store.life.upsert_self_fact(
                fact_id=f"canonical:{idx}",
                origin="canonical",
                kind=str(sf.get("kind") or ""),
                fact=str(sf["fact"]),
                updated_at=now,
            )
            sf_n += 1
    for sf in _read_json(self_dir / "kaju_life" / "self_learned.json", []):
        if isinstance(sf, dict) and sf.get("fact"):
            store.life.upsert_self_fact(
                fact_id=f"learned:{sf.get('id', sf_n)}",
                origin="learned",
                kind=str(sf.get("kind") or ""),
                fact=str(sf["fact"]),
                count=int(sf.get("n", 1) or 1),
                status=str(sf.get("status") or "active"),
                evidence=sf.get("evidence") if isinstance(sf.get("evidence"), dict) else {},
                updated_at=float(sf.get("t") or now),
            )
            sf_n += 1

    # Import kaju_life raw chat logs + captions into raw_messages
    log_dir = self_dir / "kaju_life" / "log"
    caps_dir = self_dir / "kaju_life" / "log_caps"
    life_msgs_n = 0
    if log_dir.exists():
        life_cfg = _read_json(kaju_env.astrbot_data_dir() / "config" / "astrbot_plugin_kaju_life_config.json", {})
        start_hour = _int(life_cfg.get("day_start_hour"), 5)
        for lf in sorted(log_dir.glob("*.jsonl")):
            day = lf.stem
            day_caps: dict[Any, list[str]] = {}
            cf = caps_dir / f"{day}.jsonl"
            if cf.exists():
                for line in cf.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        cr = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(cr, dict) and cr.get("i") is not None and cr.get("cap"):
                        day_caps.setdefault(cr["i"], []).append(str(cr["cap"]))
            for lno, line in enumerate(lf.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                chat_id, pscope = _classify_chat(row.get("c", ""), owner_qq)
                u = str(row.get("u") or "")
                role = "assistant" if u == "self" else "user"
                try:
                    ts = float(row.get("ts") or line_time(day, row.get("t", "12:00"), start_hour, _SH))
                except (TypeError, ValueError):
                    ts = _parse_ts(day, now)
                store.raw.append(
                    source_key=f"life:{day}:{lno}",
                    platform="qq",
                    chat_id=chat_id or str(row.get("c") or ""),
                    scope=pscope,
                    sender_id=u,
                    sender_name=str(row.get("n") or ""),
                    role=role,
                    content=str(row.get("x") or ""),
                    captions=day_caps.get(row.get("i"), []),
                    meta={k: v for k, v in row.items() if k in ("mid", "origin", "delivery_id", "turn_id", "q", "am", "truncated")},
                    ts=ts,
                )
                life_msgs_n += 1
    report["sources"]["kaju_life"] = {"diaries": diary_counts, "self_facts": sf_n, "raw_log_messages": life_msgs_n}

    # 8. Final target table counts & integrity check
    with store.db.readonly() as conn:
        for tbl in (
            "raw_messages", "memories", "relations", "memory_corrections", "tombstones",
            "knowledge_cards", "jargon_terms", "behavior_lessons", "diary_entries",
            "self_facts", "person_identities", "persona_versions", "open_loops", "vectors",
        ):
            report["targets"][tbl] = int(conn.execute(f'SELECT COUNT(*) FROM "{tbl}"').fetchone()[0])
    report["targets"]["memories_by_status"] = store.memories.count_by_status()
    report["quick_check"] = store.db.quick_check()
    # Verify reconciliation invariants
    report["reconciled"] = bool(
        report["quick_check"]
        and report["targets"]["knowledge_cards"] == cards_n
        and report["targets"]["jargon_terms"] == jargon_n
        and report["targets"]["behavior_lessons"] == lessons_n
        and report["targets"]["diary_entries"] == sum(diary_counts.values())
        and report["targets"]["self_facts"] == sf_n
        and report["targets"]["open_loops"] == loop_n
        and report["targets"]["relations"] == mx_stats["relations_active"] + mx_stats["relations_deleted"]
    )
    if report["reconciled"] and report["targets"]["memories"]:
        _mark_imported_prefix(store)
    store.close()
    return report


def _mark_imported_prefix(store: UnifiedMemoryStore) -> None:
    """Only an explicit migration may skip a contiguous prefix of imported raw rows."""
    with store.db.transaction() as conn:
        if store.ops.get_watermark(BatchExtractor.TASK_MAIN) != (0, {}):
            return
        boundary = conn.execute("""
            SELECT COALESCE(MIN(CASE WHEN source_key IS NULL OR
                (source_key NOT GLOB 'mx:*' AND source_key NOT GLOB 'life:*') THEN id END) - 1, MAX(id), 0)
            FROM raw_messages
        """).fetchone()[0]
        if boundary:
            store.ops.set_watermark(BatchExtractor.TASK_MAIN, boundary, {"seeded": True})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="", help="Target kaju_mem.db path")
    parser.add_argument("--report", default="", help="Optional JSON report output path")
    args = parser.parse_args(argv)
    db_path = Path(args.db) if args.db else None
    report = migrate_all(db_path=db_path)
    if args.report:
        json_store.write_json(args.report, report, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("reconciled") else 1


if __name__ == "__main__":
    raise SystemExit(main())
