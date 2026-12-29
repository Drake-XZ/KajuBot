"""Single-pass batch memory extractor consuming raw_messages by per-task watermarks."""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from typing import Any

from kaju_core.infra.json_extract import extract_json
from kaju_core.slots import generate_slot

from .attribution import evidence_for, sender_ref, source_for
from .repos import UnifiedMemoryStore

EXTRACTOR_SYSTEM = (
    "你是温水佳树的后台记忆整理器。阅读同一段聊天记录，仅输出一个合法 JSON 对象，字段如下：\n"
    '{"summary": "本段客观摘要(<=180字,可空)", "importance": 0~3整数, '
    '"emotion": "主导情绪(可空)", "emotion_strength": 0.0~1.0, '
    '"keepsakes": [{"who": "发言人ID", "name": "称呼", "memory": "郑重嘱托/约定", "quote": "原话"}], '
    '"open_loops": [{"who": "发言人ID", "name": "称呼", "what": "未了的事", "due_date": "YYYY-MM-DD或空"}], '
    '"person_facts": [{"who": "发言人ID", "fact": "明确客观人物事实"}], '
    '"knowledge_items": [{"name": "事物名", "kind": "类别", "what": "一句话定义", "facts": ["事实"]}]}\n'
    "铁律：只抽取原文有明确证据的事实；不得把主观猜测写成 person_fact；寻常寒暄留空数组与 importance=0。"
)


def _format_segment(rows: list[dict]) -> str:
    lines = []
    for r in rows:
        text = r.get("content", "")
        caps = r.get("captions") or []
        if caps:
            text = f"{text} [图注: {' ; '.join(str(c)[:80] for c in caps)}]"
        lines.append(json.dumps({
            "msg_id": r["id"], "role": r["role"], "sender_id": sender_ref(r),
            "sender_name": r["sender_name"], "content": text[:500],
        }, ensure_ascii=False))
    return "\n".join(lines)


class BatchExtractor:
    """Replaces 5 redundant log-reading pipelines with one watermarked structured pass."""

    TASK_MAIN = "batch_extract"
    TASK_KEEPSAKE = "batch_keepsake"
    TASK_LOOP = "batch_loop"
    TASK_KNOWLEDGE = "batch_knowledge"

    def __init__(self, store: UnifiedMemoryStore, body: Any, *, owner_qq: str = ""):
        self.store = store
        self.body = body
        self.owner_qq = str(owner_qq or "").strip()

    async def run_once(self, *, max_messages: int = 200, min_segment_messages: int = 2) -> dict[str, int]:
        """Consume raw_messages after main watermark and write all derived artifacts atomically."""
        stats = {"processed": 0, "memories": 0, "keepsakes": 0, "loops": 0, "knowledge": 0}
        last_id, cursor = self.store.ops.get_watermark(self.TASK_MAIN)
        rows = self.store.raw.by_ids(cursor.get("pending_ids", [])) + self.store.raw.since_id(last_id, limit=max_messages)
        by_chat = defaultdict(list)
        for r in rows:
            by_chat[r["platform"], r["chat_id"], r["scope"]].append(r)

        ready = []
        pending = []
        for (platform, chat_id, scope), seg in by_chat.items():
            if len(seg) < min_segment_messages:
                pending.extend(r["id"] for r in seg)
                continue
            prompt = f"会话: {chat_id} (隐私作用域: {scope})\n聊天记录:\n{_format_segment(seg)}"
            raw = await generate_slot(
                self.body, "memory", prompt, EXTRACTOR_SYSTEM, timeout=45.0,
                validate=lambda s: isinstance(extract_json(s, dict), dict),
            )
            parsed = extract_json(raw, dict)
            if not isinstance(parsed, dict):
                pending.extend(r["id"] for r in seg)
                continue
            ready.append((chat_id, platform, scope, seg, parsed))

        # Track skipped rows independently of the scan position. Do not hold a DB lock during inference.
        if rows and (ready or rows[-1]["id"] > last_id):
            with self.store.db.transaction():
                if self.store.ops.get_watermark(self.TASK_MAIN) != (last_id, cursor):
                    return stats
                for chat_id, platform, scope, seg, parsed in ready:
                    self._persist_segment(chat_id, platform, scope, seg, parsed, stats)
                    stats["processed"] += len(seg)
                for task in (self.TASK_MAIN, self.TASK_KEEPSAKE, self.TASK_LOOP, self.TASK_KNOWLEDGE):
                    self.store.ops.set_watermark(task, max(last_id, rows[-1]["id"]), {"pending_ids": pending})
        return stats

    def _persist_segment(
        self,
        chat_id: str,
        platform: str,
        scope: str,
        seg: list[dict],
        parsed: dict,
        stats: dict[str, int],
    ) -> None:
        now = time.time()
        event_ts = float(seg[-1]["ts"])
        evidence_ids = [int(r["id"]) for r in seg]
        importance = max(0, min(3, int(parsed.get("importance") or 0)))
        emotion = str(parsed.get("emotion") or "").strip()[:24]
        emo_strength = max(0.0, min(1.0, float(parsed.get("emotion_strength") or 0.0)))

        summary = str(parsed.get("summary") or "").strip()
        if summary and importance > 0:
            mid = "seg_" + hashlib.sha1(f"{chat_id}:{evidence_ids[0]}:{evidence_ids[-1]}".encode()).hexdigest()[:14]
            self.store.memories.upsert(
                mem_id=mid,
                kind="summary",
                content=summary,
                platform=platform,
                chat_id=chat_id,
                privacy_scope=scope,
                is_subjective=False,
                importance=importance,
                emotion=emotion,
                emotion_strength=emo_strength,
                source_ref=f"batch_extract:{chat_id}",
                evidence=[{"msg_ids": evidence_ids}],
                event_ts=event_ts,
                created_at=now,
                updated_at=now,
            )
            stats["memories"] += 1

        for pf in parsed.get("person_facts") or []:
            if not isinstance(pf, dict):
                continue
            fact = str(pf.get("fact") or "").strip()
            if not fact or fact.startswith("【佳树心里】"):
                continue
            src = source_for(seg, str(pf.get("who") or "").strip(), fact=fact)
            if not src:
                continue
            fid = "pf_" + hashlib.sha1(f"{chat_id}:{src['id']}:{fact}".encode()).hexdigest()[:14]
            self.store.memories.upsert(
                mem_id=fid,
                kind="person_fact",
                content=fact,
                platform=platform,
                chat_id=chat_id,
                owner_qq=src["sender_id"],
                privacy_scope=scope,
                is_subjective=False,
                importance=max(2, importance),
                source_ref=f"batch_extract:{chat_id}",
                evidence=evidence_for(src),
                event_ts=src["ts"],
                created_at=now,
                updated_at=now,
            )
            stats["memories"] += 1

        for ks in parsed.get("keepsakes") or []:
            if not isinstance(ks, dict):
                continue
            mem = str(ks.get("memory") or "").strip()
            quote = str(ks.get("quote") or "").strip()
            src = source_for(seg, str(ks.get("who") or "").strip(), quote=quote)
            if not mem or not quote or not src:
                continue
            kid = "ks_" + hashlib.sha1(f"{chat_id}:{src['sender_id']}:{mem}".encode()).hexdigest()[:14]
            self.store.memories.upsert(
                mem_id=kid,
                kind="keepsake",
                content=mem,
                summary=quote[:160],
                platform=platform,
                chat_id=chat_id,
                owner_qq=src["sender_id"],
                privacy_scope=scope,
                is_subjective=False,
                importance=max(2, importance),
                source_ref=f"batch_extract:{chat_id}",
                evidence=evidence_for(src, quote),
                event_ts=src["ts"],
                created_at=now,
                updated_at=now,
            )
            stats["keepsakes"] += 1

        for lp in parsed.get("open_loops") or []:
            if not isinstance(lp, dict):
                continue
            what = str(lp.get("what") or "").strip()
            src = source_for(seg, str(lp.get("who") or "").strip(), quote=str(lp.get("quote") or "").strip())
            if not what or not src:
                continue
            lid = "lp_" + hashlib.sha1(f"{chat_id}:{src['sender_id']}:{what}".encode()).hexdigest()[:14]
            self.store.ops.upsert_loop(
                loop_id=lid,
                chat_id=chat_id,
                privacy_scope=scope,
                person_id=src["sender_id"],
                person_name=src["sender_name"],
                meta={"msg_ids": [src["id"]]},
                what=what,
                due_date=str(lp.get("due_date") or ""),
                importance=max(1, importance),
                created_at=now,
                updated_at=now,
            )
            stats["loops"] += 1

        for item in parsed.get("knowledge_items") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            cid = hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:8]
            existing = self.store.knowledge.get_card(cid)
            if existing and (existing["source_chats"] != [chat_id] or existing["privacy_scope"] != scope):
                # Never merge a private fact into an existing card from another context.
                cid = hashlib.sha1(f"{platform}:{scope}:{chat_id}:{name.casefold()}".encode()).hexdigest()[:16]
                existing = self.store.knowledge.get_card(cid)
            if existing:
                if existing["status"] != "active" or existing["merged_into"]:
                    continue
                merged_facts = list(dict.fromkeys([*existing["facts"], *(str(x) for x in (item.get("facts") or []) if x)]))
                self.store.knowledge.upsert_card(
                    card_id=cid,
                    name=existing["name"],
                    aliases=existing["aliases"],
                    kind=existing["kind"] or str(item.get("kind") or ""),
                    what=existing["what"] or str(item.get("what") or ""),
                    facts=merged_facts,
                    unsure=existing["unsure"],
                    opinion=existing["opinion"],
                    links=existing["links"],
                    corrections=existing["corrections"],
                    privacy_scope=scope,
                    source_chats=[chat_id],
                    level=existing["level"],
                    uses=existing["uses"],
                    last_used=existing["last_used"],
                    last_seen=now,
                    created_at=existing["created_at"],
                    updated_at=now,
                )
            else:
                self.store.knowledge.upsert_card(
                    card_id=cid,
                    name=name,
                    kind=str(item.get("kind") or ""),
                    what=str(item.get("what") or ""),
                    facts=[str(x) for x in (item.get("facts") or []) if x],
                    privacy_scope=scope,
                    source_chats=[chat_id],
                    last_seen=now,
                    created_at=now,
                    updated_at=now,
                )
            stats["knowledge"] += 1
