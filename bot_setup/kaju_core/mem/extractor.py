"""Single-pass batch memory extractor consuming raw_messages by per-task watermarks."""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict
from typing import Any

from kaju_core.infra.json_extract import extract_json
from kaju_core.slots import generate_slot

from .repos import UnifiedMemoryStore, intersect_scopes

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
        who = r.get("sender_name") or r.get("sender_id") or r.get("role")
        text = r.get("content", "")
        caps = r.get("captions") or []
        if caps:
            text = f"{text} [图注: {' ; '.join(str(c)[:80] for c in caps)}]"
        lines.append(f"[{r['id']}] {who}: {text[:500]}")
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
        last_id, _ = self.store.ops.get_watermark(self.TASK_MAIN)
        rows = self.store.raw.since_id(last_id, limit=max_messages)
        if not rows:
            return {"processed": 0, "memories": 0, "keepsakes": 0, "loops": 0, "knowledge": 0}

        by_chat: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            by_chat[str(r["chat_id"])].append(r)

        stats = {"processed": 0, "memories": 0, "keepsakes": 0, "loops": 0, "knowledge": 0}
        max_done_id = last_id
        for chat_id, seg in by_chat.items():
            seg_max_id = max(int(r["id"]) for r in seg)
            if len(seg) < min_segment_messages:
                continue
            scope = intersect_scopes([str(r["scope"]) for r in seg])
            platform = str(seg[0].get("platform") or "qq")
            prompt = f"会话: {chat_id} (隐私作用域: {scope})\n聊天记录:\n{_format_segment(seg)}"
            raw = await generate_slot(
                self.body, "memory", prompt, EXTRACTOR_SYSTEM, timeout=45.0,
                validate=lambda s: isinstance(extract_json(s, dict), dict),
            )
            parsed = extract_json(raw, dict)
            if not isinstance(parsed, dict):
                continue
            self._persist_segment(chat_id, platform, scope, seg, parsed, stats)
            max_done_id = max(max_done_id, seg_max_id)
            stats["processed"] += len(seg)

        if max_done_id > last_id:
            self.store.ops.set_watermark(self.TASK_MAIN, max_done_id)
            self.store.ops.set_watermark(self.TASK_KEEPSAKE, max_done_id)
            self.store.ops.set_watermark(self.TASK_LOOP, max_done_id)
            self.store.ops.set_watermark(self.TASK_KNOWLEDGE, max_done_id)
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
            fid = "pf_" + hashlib.sha1(f"{chat_id}:{pf.get('who', '')}:{fact}".encode()).hexdigest()[:14]
            self.store.memories.upsert(
                mem_id=fid,
                kind="person_fact",
                content=fact,
                platform=platform,
                chat_id=chat_id,
                owner_qq=str(pf.get("who") or ""),
                privacy_scope=scope,
                is_subjective=False,
                importance=max(2, importance),
                source_ref=f"batch_extract:{chat_id}",
                evidence=[{"msg_ids": evidence_ids}],
                event_ts=event_ts,
                created_at=now,
                updated_at=now,
            )
            stats["memories"] += 1

        for ks in parsed.get("keepsakes") or []:
            if not isinstance(ks, dict):
                continue
            mem = str(ks.get("memory") or "").strip()
            if not mem:
                continue
            kid = "ks_" + hashlib.sha1(f"{chat_id}:{mem}".encode()).hexdigest()[:14]
            self.store.memories.upsert(
                mem_id=kid,
                kind="keepsake",
                content=mem,
                summary=str(ks.get("quote") or "")[:160],
                platform=platform,
                chat_id=chat_id,
                owner_qq=str(ks.get("who") or ""),
                privacy_scope=scope,
                is_subjective=False,
                importance=max(2, importance),
                source_ref=f"batch_extract:{chat_id}",
                evidence=[{"msg_ids": evidence_ids, "quote": str(ks.get("quote") or "")[:200]}],
                event_ts=event_ts,
                created_at=now,
                updated_at=now,
            )
            stats["keepsakes"] += 1

        for lp in parsed.get("open_loops") or []:
            if not isinstance(lp, dict):
                continue
            what = str(lp.get("what") or "").strip()
            if not what:
                continue
            lid = "lp_" + hashlib.sha1(f"{chat_id}:{what}".encode()).hexdigest()[:14]
            self.store.ops.upsert_loop(
                loop_id=lid,
                chat_id=chat_id,
                privacy_scope=scope,
                person_id=str(lp.get("who") or ""),
                person_name=str(lp.get("name") or ""),
                what=what,
                due_date=str(lp.get("due_date") or ""),
                importance=max(1, importance),
                created_at=now,
                updated_at=now,
            )
            stats["loops"] += 1

        # World knowledge inherits source privacy scope unless learned in public/group context
        card_scope = "public" if scope == "public" else scope
        for item in parsed.get("knowledge_items") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            cid = hashlib.sha1(name.lower().encode("utf-8")).hexdigest()[:8]
            existing = self.store.knowledge.get_card(cid)
            if existing:
                merged_facts = list(dict.fromkeys([*existing["facts"], *(str(x) for x in (item.get("facts") or []) if x)]))
                merged_scope = intersect_scopes([existing["privacy_scope"], card_scope])
                merged_chats = list(dict.fromkeys([*existing["source_chats"], chat_id]))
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
                    privacy_scope=merged_scope,
                    source_chats=merged_chats,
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
                    privacy_scope=card_scope,
                    source_chats=[chat_id],
                    last_seen=now,
                    created_at=now,
                    updated_at=now,
                )
            stats["knowledge"] += 1
