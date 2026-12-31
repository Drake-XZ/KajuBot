"""Unified single AstrBot bridge plugin (`astrbot_plugin_kaju`).

Owns the explicit dependency container (`KajuContainer`) holding `UnifiedMemoryStore`,
`HybridRetriever` and `MemeLibrary`, plus live
privacy-first memory retrieval (`on_llm_request`), memory tools (`search_memory`,
`ingest_text`), raw message capture, background batch extraction + vector indexing, and
direct `inner_voice` ingestion for `kaju_heart`.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import os
import re
import time
from dataclasses import dataclass

import aiohttp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.message import TextPart
import kaju_core

kaju_core.fresh("mem", "memory", "voice")

from kaju_astr import AstrBody, plugin_log  # noqa: E402
from kaju_astr.delivery import finish_delivery, observe_delivery  # noqa: E402
from kaju_astr.compat import compat_status  # noqa: E402
from kaju_core import parts, people  # noqa: E402
from kaju_core.infra import default_service  # noqa: E402
from kaju_core.mem import UnifiedMemoryStore  # noqa: E402
from kaju_core.mem.attribution import source_for  # noqa: E402
from kaju_core.mem.extractor import BatchExtractor  # noqa: E402
from kaju_core.mem.facts import attribute, question_topic, record_fact, record_keepsake  # noqa: E402
from kaju_core.mem.search import HybridRetriever, QueryContext, index_missing_vectors, normalize_platform, qualified_chat  # noqa: E402
from kaju_core.memory.carry import is_followup  # noqa: E402
from kaju_core.memory import cue, review, weigh  # noqa: E402
from kaju_core.voice.meme import MemeLibrary  # noqa: E402

PLUGIN_NAME = "astrbot_plugin_kaju"
LEGACY_MEMORIX = "astrbot_plugin_memorix"


def _resolve_owner_qq(body: AstrBody | None) -> str:
    owner = str(people.owner() or "").strip()
    if owner:
        return owner
    if body is not None:
        book = body.find("address_of")
        if book is not None and getattr(book, "owner", ""):
            return str(book.owner).strip()
    return os.environ.get("KAJU_OWNER_QQ", "").strip()


def _is_owner_identity(platform: str, user_id: str, body: AstrBody | None) -> bool:
    uid = str(user_id or "").strip()
    if not uid:
        return False
    norm_plat = normalize_platform(platform)
    try:
        reg = people.registry()
        if reg.owner():
            return reg.is_owner(norm_plat, uid)
    except Exception:  # noqa: BLE001
        pass
    owner = _resolve_owner_qq(body)
    return bool(owner and uid == owner)


def _fmt_date(ts: float | int | None) -> str:
    if not ts:
        return ""
    try:
        return dt.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


@dataclass
class KajuContainer:
    """Explicit DI container for Kaju core services."""

    body: AstrBody
    memory_store: UnifiedMemoryStore
    retriever: HybridRetriever
    memes: MemeLibrary
    owner_include_groups: bool = False
    extracts_messages: bool = False

    def qq_scope(self, chat: str) -> str:
        if chat.startswith("g"):
            return "group"
        return "private_owner" if _is_owner_identity("qq", chat[1:], self.body) else "private_other"

    def query_context(self, event: AstrMessageEvent) -> QueryContext:
        platform = normalize_platform(event.get_platform_name() if hasattr(event, "get_platform_name") else "qq")
        gid = str(event.get_group_id() or "").strip()
        sid = str(event.get_sender_id() or "").strip()
        chat = f"g{gid}" if gid else f"p{sid}"
        return QueryContext(
            chat_id=qualified_chat(platform, chat),
            platform=platform,
            is_private=not gid,
            is_owner=_is_owner_identity(platform, sid, self.body),
            include_groups_for_owner=self.owner_include_groups,
        )

    async def store_inner_voice(self, entry: dict) -> tuple[str, str, str]:
        """Persist a subjective `kaju_heart` inner voice entry directly into `kaju_mem.db`."""
        text = str(entry.get("text") or "").strip()
        if not text:
            return ("filtered", "-", "empty_text")
        chat = str(entry.get("chat") or "").strip()
        group = str(entry.get("group") or "").strip()
        if group:
            chat_id, scope = f"g{group}", "group"
        elif chat.startswith("g") and len(chat) > 1:
            chat_id, scope = chat, "group"
        elif chat.startswith("p") and len(chat) > 1:
            uid = chat[1:]
            chat_id = chat
            scope = "private_owner" if _is_owner_identity("qq", uid, self.body) else "private_other"
        else:
            chat_id, scope = chat, "quarantined"

        t0 = float(entry.get("t0") or entry.get("t") or time.time())
        t1 = float(entry.get("t1") or entry.get("t") or t0)
        mid = "inner_" + hashlib.sha1(f"{chat_id}:{int(t0)}:{text[:80]}".encode("utf-8")).hexdigest()[:14]

        with self.memory_store.db.readonly() as conn:
            existing = conn.execute("SELECT id, status FROM memories WHERE id = ?", (mid,)).fetchone()
        if existing and str(existing["status"]) != "deleted":
            return ("duplicate", mid, "already_stored")

        emos = [str(x) for x in (entry.get("emos") or []) if x]
        owner_qq = chat_id[1:] if scope in ("private_owner", "private_other") and chat_id.startswith("p") else ""
        self.memory_store.memories.upsert(
            mem_id=mid,
            kind="inner_voice",
            content=text,
            platform="qq",
            chat_id=chat_id,
            owner_qq=owner_qq,
            privacy_scope=scope,
            is_subjective=True,
            importance=2,
            emotion=emos[0] if emos else "",
            source_ref="kaju_heart:inner",
            meta={
                "umo": str(entry.get("umo") or ""),
                "people": list(entry.get("people") or []),
                "names": list(entry.get("names") or []),
                "emos": emos[:6],
                "turns": int(entry.get("n") or 1),
            },
            event_ts=t1,
            created_at=float(entry.get("t") or time.time()),
            updated_at=time.time(),
        )
        await self._embed_memory_best_effort(mid, text)
        return ("stored", mid, "")

    async def _embed_memory_best_effort(self, mem_id: str, text: str) -> bool:
        embed = getattr(self.retriever, "embed", None)
        if embed is None or not text.strip():
            return False
        try:
            vec = await embed.embed_one(text, timeout=4.0, normalize=True)
            self.memory_store.index.upsert_vector(
                "memory", mem_id, vec, model=getattr(embed, "model", "BAAI/bge-m3"), text=text
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self.body.log.debug(f"kaju_bridge: 向量索引暂缓 ({mem_id}): {type(exc).__name__}: {exc}")
            return False


@register(PLUGIN_NAME, "dsh", "佳树统一桥接插件：集中生命周期、统一记忆库、实时检索工具与兼容补丁自检", "1.1.0")
class KajuBridge(Star):
    """Single AstrBot host adapter owning core infrastructure lifecycle and unified memory hooks."""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.body = AstrBody(context, plugin_log(logger))
        mem_path = self.config.get("memory_db_path")
        store = UnifiedMemoryStore(mem_path)
        embed = default_service()
        retriever = HybridRetriever(store, embed_service=embed)
        memes = MemeLibrary(self.config.get("meme_dir"))
        self.container = KajuContainer(
            body=self.body,
            memory_store=store,
            retriever=retriever,
            memes=memes,
            owner_include_groups=bool(self.config.get("owner_include_groups", False)),
        )
        self._bg_task: asyncio.Task | None = None
        if self.config.get("enable_background_extract", True):
            try:
                loop = asyncio.get_running_loop()
                self._bg_task = loop.create_task(self._memory_maintenance_loop())
                self.container.extracts_messages = bool(self.config.get("enable_raw_capture", True))
            except RuntimeError:
                pass
        parts.register("kaju_bridge", self.container)

    def _memorix_active(self) -> bool:
        return parts.active_plugin(self.body, LEGACY_MEMORIX) is not None

    @staticmethod
    def _format_memory_lines(hits: list[dict], *, max_chars: int = 240) -> list[str]:
        lines: list[str] = []
        for idx, h in enumerate(hits, 1):
            date_s = _fmt_date(h.get("event_ts") or h.get("created_at"))
            tags: list[str] = []
            if date_s:
                tags.append(date_s)
            if h.get("is_subjective") or h.get("kind") == "inner_voice":
                tags.append("心里话")
            elif h.get("kind") == "person_fact":
                tags.append("人物事实")
            elif h.get("kind") == "keepsake":
                tags.append("郑重记下")
            if h.get("status") == "faded":
                tags.append("记得有点模糊")
            prefix = f"[{' / '.join(tags)}] " if tags else ""
            body = str(h.get("content") or "").replace("\n", " ").strip()[:max_chars]
            if body:
                lines.append(f"{idx}. {prefix}{body}")
        return lines

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-9000)
    async def capture_incoming(self, event: AstrMessageEvent):
        """Record incoming messages into `kaju_mem.db` `raw_messages` with idempotent source_key."""
        if event.get_extra("kaju_raw_id") or not self.config.get("enable_raw_capture", True):
            return
        text = str(event.get_message_str() or "").strip()
        if not text or text.startswith("/"):
            return
        ctx = self.container.query_context(event)
        platform, chat_id, scope = ctx.platform, ctx.chat_id, ctx.scope
        sid = str(event.get_sender_id() or "").strip() if hasattr(event, "get_sender_id") else ""
        sname = str(event.get_sender_name() or "").strip() if hasattr(event, "get_sender_name") else ""
        msg_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "").strip()
        source_key = f"in:{platform}:{chat_id}:{msg_id}" if msg_id else None
        try:
            raw_id = self.container.memory_store.raw.append(
                chat_id=chat_id,
                scope=scope,
                content=text[:2000],
                ts=float(getattr(event, "created_at", 0) or time.time()),
                platform=platform,
                sender_id=sid,
                sender_name=sname,
                role="user",
                source_key=source_key,
            )
            event.set_extra("kaju_raw_id", raw_id)
        except Exception as exc:  # noqa: BLE001
            self.body.log.debug(f"kaju_bridge: 原始消息写入跳过: {exc}")

    @filter.on_llm_response(priority=-90000)
    async def capture_reply(self, event: AstrMessageEvent, resp: LLMResponse):
        """Only mark eligible replies here. Persist the actual delivered segments later."""
        reply = str(getattr(resp, "completion_text", "") or "").strip()
        eligible = (self.config.get("enable_raw_capture", True) and not getattr(resp, "tools_call_name", None)
                    and reply and "[SKIP]" not in reply.upper() and "[DONE]" not in reply.upper())
        event.set_extra("kaju_capture_reply", bool(eligible))

    @filter.on_decorating_result(priority=-100002)
    async def track_delivery(self, event: AstrMessageEvent):
        # AstrBot may catch a failed segment and still fire after_message_sent.
        receipts = ("kaju_capture_reply", "_ks_pending_reply", "_ks_attached_meme", "_chime_reply_start")
        if not event.is_stopped() and any(event.get_extra(key) for key in receipts):
            observe_delivery(event)

    def _record_sent(self, event, answer):
        ctx = self.container.query_context(event)
        raw_id = event.get_extra("kaju_raw_id")
        try:
            self.container.memory_store.raw.append(
                chat_id=ctx.chat_id, scope=ctx.scope, content=answer[:2000], ts=time.time(),
                platform=ctx.platform, sender_id=str(event.get_self_id() or ""), sender_name="佳树",
                role="assistant", source_key=f"out:{ctx.platform}:{ctx.chat_id}:{raw_id}" if raw_id else None,
            )
        except Exception as exc:  # noqa: BLE001
            self.body.log.debug(f"kaju_bridge: 回复记录写入跳过: {exc}")

    @filter.on_llm_request(priority=-40)
    async def inject_memories(self, event: AstrMessageEvent, req: ProviderRequest):
        """Inject privacy-scoped long-term memories as a trailing temp part (prefix-cache safe)."""
        if self.config.get("enable_memory_retrieval", True) is False or self._memorix_active():
            return
        query = str(
            (event.get_message_str() if hasattr(event, "get_message_str") else "")
            or getattr(req, "prompt", "")
            or ""
        ).strip()
        query = re.sub(r"<system_reminder>.*?</system_reminder>", " ", query, flags=re.S).strip()
        query = re.sub(r"^\[发言人：[^\]]*\]\s*", "", query)
        query = re.sub(r"\[(?:Image Attachment|Image in this message|Video|Voice|File):[^\]]*\]", " ", query).strip()
        if len(query) < 2 or query.startswith("/"):
            return
        ctx = self.container.query_context(event)
        explicit = cue.requested(query)
        top_k = max(1, min(int(self.config.get("retrieve_top_k", 6) or 6), 10))
        try:
            if len(query) <= 40 and getattr(req, "contexts", None):
                followup = is_followup(query)
                topic = self.container.retriever.previous_topic(
                    ctx, str(event.get_sender_id()), float(getattr(event, "created_at", 0) or time.time()),
                    event.get_extra("kaju_raw_id") or 0, followup=followup,
                )
                if topic and topic.casefold() not in query.casefold():
                    event.set_extra("kaju_previous_topic", topic)
                    if followup:
                        query = f"{topic} {query}"
            res = await self.container.retriever.search_memories(query, ctx, top_k=top_k, turn=event)
        except Exception as exc:  # noqa: BLE001
            self.body.log.warning(f"kaju_bridge: 长期记忆检索失败: {type(exc).__name__}: {exc}")
            return
        shown = set(event.get_extra("memory_weight_keepsakes", []) or [])
        supplied = event.get_extra("memory_weight_shown") or set()
        hits = [h for h in res.get("hits") or []
                if not (h["id"].startswith("ks:") and h["id"][3:] in shown)
                and not (h.get("kind") == "keepsake" and (h["chat_id"], h["owner_qq"], h["content"]) in supplied)]
        if hits and not explicit:
            hits = self._automatic_hits(query, hits)
        if not hits:
            return
        lines = self._remember_hits(event, query, hits, res.get("degraded_rerank"))
        if not lines:
            return
        block = (
            "<system_reminder>\n"
            "【长期记忆】以下是与当前会话严格隔离检索到的相关记忆（标「心里话」的是你当时的主观感受，不要当成既定客观事实）：\n"
            + "\n".join(lines)
            + "\n</system_reminder>"
        )
        parts_list = getattr(req, "extra_user_content_parts", None)
        if parts_list is None:
            req.extra_user_content_parts = [TextPart(text=block).mark_as_temp()]
        else:
            parts_list.append(TextPart(text=block).mark_as_temp())

    @staticmethod
    def _automatic_hits(query, hits):
        """只限制自动带入的材料。主动查找、人物属性问题和完整原句仍可命中。"""
        words = cue.anchors(query)
        field = question_topic(query)[0]
        now = time.time()
        selected = []
        for hit in hits:
            fact = hit["kind"] in ("person_fact", "keepsake")
            age = now - (hit.get("event_ts") or hit.get("created_at") or now)
            score = hit.get("rerank_score")
            # 普通摘要过一个半衰期后需明确话题交集。近期高置信的同义表述仍可只靠语义通过。
            if score is not None and (fact or (score >= 0.75 and age <= weigh.DEFAULT_HALF_LIFE[1] * 86400)):
                selected.append(hit)
                continue
            if (fact and field and field == hit.get("field")) or cue.supports(query, words, hit["content"]):
                selected.append(hit)
        return selected

    def _remember_hits(self, event, query, hits, degraded=False, max_chars=240):
        lines = self._format_memory_lines(hits, max_chars=max_chars)
        ids = event.get_extra("kaju_mem_hits") or []
        event.set_extra("kaju_mem_hits", list(dict.fromkeys([*ids, *(h["id"] for h in hits)])))
        backed = [h for h in hits if h.get("speaker") and not h.get("is_subjective")]
        if (review.CORRECTION.search(query) or "谁" in query or len({h["owner_qq"] for h in backed}) > 1
                or (backed and (degraded or any(h["status"] != "active" for h in backed)))):
            event.set_extra("kaju_memory_check", "\n".join(self._format_memory_lines(backed[:3])))
        return lines

    @filter.after_message_sent(priority=10000)
    async def credit_recalled(self, event: AstrMessageEvent):
        capture = event.get_extra("kaju_capture_reply")
        event.set_extra("kaju_capture_reply", False)
        answer = finish_delivery(event)
        if not answer or event.is_stopped() or event.get_extra("_chime_undone"):
            return
        if capture:
            self._record_sent(event, answer)
        ids = event.get_extra("kaju_mem_hits")
        if not ids:
            return
        event.set_extra("kaju_mem_hits", [])
        said = event.get_message_str() or ""
        reply, echo = weigh.keywords(answer), weigh.keywords(said)
        where, params = self.container.query_context(event).memory_scope_sql()
        db = self.container.memory_store.db
        marks = ",".join("?" for _ in ids)
        with db.readonly() as conn:
            rows = conn.execute(f"SELECT id,kind,content FROM memories WHERE {where} AND id IN ({marks})",
                                (*params, *ids)).fetchall()
        used = []
        for row in rows:
            text = row["content"]
            key, value = attribute(text) if row["kind"] == "person_fact" else ("", "")
            if ((key and len(value) >= 2 and value in answer.casefold() and value not in said.casefold())
                    or weigh.used_terms(weigh.keywords(text), reply, echo, set())):
                used.append((time.time(), row["id"], *params))
        if not used:
            return
        with db.transaction() as conn:
            conn.executemany(f"UPDATE memories SET uses=uses+1,last_used=? WHERE id=? AND {where}", used)

    @filter.llm_tool(name="search_memory")
    async def search_memory(self, event: AstrMessageEvent, query: str, top_k: int = 6):
        """按语义与关键词检索当前会话可见的长期记忆（严格遵守私聊/群聊隐私隔离）。
        当需要回想以前聊过的事、人物事实、约定或心里话时调用。

        Args:
            query(string): 要查找的内容或关键词，例如 "兄长大人喜欢的甜点" 或 "上次约好去看电影"
            top_k(number): 最多返回几条结果，默认 6，最多 12
        """
        q = str(query or "").strip()
        if not q:
            return "未提供检索关键词。"
        ctx = self.container.query_context(event)
        limit = max(1, min(int(top_k or 6), 12))
        res = await self.container.retriever.search_memories(q, ctx, top_k=limit, turn=event)
        shown = set(event.get_extra("memory_weight_keepsakes", []) or [])
        supplied = event.get_extra("memory_weight_shown") or set()
        hits = [h for h in res.get("hits") or []
                if not (h["id"].startswith("ks:") and h["id"][3:] in shown)
                and not (h.get("kind") == "keepsake" and (h["chat_id"], h["owner_qq"], h["content"]) in supplied)]
        if not hits:
            return "未找到与该查询相关的长期记忆。"
        lines = self._remember_hits(event, q, hits, res.get("degraded_rerank"), max_chars=320)
        return "检索到以下长期记忆：\n" + "\n".join(lines)

    @filter.llm_tool(name="ingest_text")
    async def ingest_text(self, event: AstrMessageEvent, text: str, kind: str = "summary", importance: int = 2):
        """将当前会话里确认需要长期记住的重要事实、约定或信息写入长期记忆库。
        不要用来记录普通寒暄；主观感受不可写成客观人物事实。

        Args:
            text(string): 要记下的具体内容，写清人名和事实
            kind(string): 记忆类型：summary（摘要/事件）、person_fact（客观人物事实）、keepsake（郑重约定/嘱托）
            importance(number): 重要程度 1~3，默认 2
        """
        body = str(text or "").strip()
        if not body:
            return "未写入：内容为空。"
        ctx = self.container.query_context(event)
        platform, chat_id, scope = ctx.platform, ctx.chat_id, ctx.scope
        sid = str(event.get_sender_id() or "").strip() if hasattr(event, "get_sender_id") else ""
        raw_kind = str(kind or "summary").strip().lower()
        if body.lstrip().startswith("【佳树心里】") or raw_kind == "inner_voice":
            mem_kind = "inner_voice"
            subjective = True
        elif raw_kind in ("person_fact", "person", "fact"):
            mem_kind = "person_fact" if raw_kind != "fact" else "summary"
            subjective = False
        elif raw_kind == "keepsake":
            mem_kind = "keepsake"
            subjective = False
        else:
            mem_kind = "summary"
            subjective = False
        imp = max(1, min(3, int(importance or 2)))
        mid = ""
        owner = sid if ctx.is_private else ""
        needs_source = mem_kind in ("person_fact", "keepsake")
        if needs_source:
            raw_id = event.get_extra("kaju_raw_id")
            rows = self.container.memory_store.raw.by_ids([raw_id]) if raw_id else []
            source = source_for(rows, sid, fact=body if mem_kind == "person_fact" else "")
            if source and (source["platform"], source["chat_id"], source["scope"]) == (platform, chat_id, scope):
                if mem_kind == "person_fact":
                    mid = record_fact(self.container.memory_store, source, body[:1200], importance=imp, origin="tool:ingest_text")
                else:
                    mid = record_keepsake(self.container.memory_store, source, body[:1200], quote=source["content"],
                                          importance=imp, origin="tool:ingest_text")
            if not mid:
                mem_kind, owner = "summary", ""
        if not mid:
            key = f"{platform}:{chat_id}:{scope}:{raw_kind}:{sid}:{body[:1200]}"
            mid = self.container.memory_store.memories.upsert(
                mem_id="tool_" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:14],
                kind=mem_kind, content=body[:1200], platform=platform, chat_id=chat_id,
                owner_qq=owner, privacy_scope=scope, is_subjective=subjective, importance=imp,
                source_ref=f"tool:ingest_text:{chat_id}",
                status="disputed" if needs_source else "active",
            )
        stored = self.container.memory_store.memories.get(mid)
        if stored["status"] == "active":
            await self.container._embed_memory_best_effort(mid, stored["content"])
        return f"已记入当前会话的长期记忆（id={mid}，类型={mem_kind}，范围={scope}）。"

    async def _memory_maintenance_loop(self) -> None:
        first_delay = max(1.0, float(self.config.get("extract_first_delay_seconds", 90.0)))
        interval = max(30.0, float(self.config.get("extract_interval_seconds", 300.0)))
        await asyncio.sleep(first_delay)
        while True:
            try:
                await self.run_maintenance_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.body.log.warning(f"kaju_bridge: 后台记忆整理出错: {type(exc).__name__}: {exc}")
            await asyncio.sleep(interval)

    async def run_maintenance_once(self) -> dict:
        """Run one incremental extraction + missing-vector backfill pass."""
        out: dict = {"extracted": {}, "indexed": {}}
        extractor = BatchExtractor(
            self.container.memory_store, self.body, owner_qq=_resolve_owner_qq(self.body)
        )
        try:
            out["extracted"] = await extractor.run_once(max_messages=100, min_segment_messages=2)
        except Exception as exc:
            self.body.log.warning(f"kaju_bridge: 后台记忆整理出错: {type(exc).__name__}: {exc}")
            out["extracted"] = {"error": type(exc).__name__}
        embed = getattr(self.container.retriever, "embed", None)
        if embed is not None:
            try:
                out["indexed"] = await index_missing_vectors(self.container.memory_store, embed, batch_size=16)
            except Exception as exc:  # noqa: BLE001
                self.body.log.debug(f"kaju_bridge: 后台补齐向量暂缓: {type(exc).__name__}: {exc}")
        return out

    async def _probe_embed_status(self) -> str:
        embed = getattr(self.container.retriever, "embed", None)
        if embed is None:
            return "未配置"
        endpoint = f"{embed.url.removesuffix('/v1')}/models" if embed.backend == "infinity" else f"{embed.url}/api/tags"
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2.0)) as s:
                async with s.get(endpoint) as r:
                    if r.status == 200:
                        return f"{embed.backend} 在线（{embed.url}，{embed.model}）"
                    return f"{embed.backend} 异常 HTTP {r.status}（{embed.url}）"
        except Exception:  # noqa: BLE001
            return f"{embed.backend} 离线（{embed.url}）"

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("佳树健康")
    async def cmd_health(self, event: AstrMessageEvent):
        """查看佳树统一桥接状态、记忆库完整性、向量服务与兼容补丁自检。"""
        ok = self.container.memory_store.db.quick_check()
        counts = self.container.memory_store.memories.count_by_status()
        vec_total = self.container.memory_store.index.vector_count()
        embed_status = await self._probe_embed_status()
        status = compat_status()
        degraded = [k for k, v in status.items() if v.get("degraded")]
        mx_state = "运行中（兼容过渡）" if self._memorix_active() else "已退役（kaju_mem 接管）"
        lines = [
            f"kaju_mem.db: {'OK' if ok else 'CORRUPT'}（{counts}，向量 {vec_total} 条）",
            f"向量服务: {embed_status}",
            f"旧版 memorix: {mx_state}",
            f"原生表情分类: {len(self.container.memes.categories())} 类",
            f"兼容补丁: {len(status)} 项（降级 {len(degraded)} 项）",
        ]
        try:
            from kaju_core.senses import budget

            b_lines = budget.summary_lines()
            if b_lines:
                lines.append("月度预算: " + "；".join(b_lines))
        except Exception:  # noqa: BLE001
            pass
        yield event.plain_result("\n".join(lines))

    async def terminate(self):
        if self._bg_task is not None:
            self._bg_task.cancel()
            await asyncio.gather(self._bg_task, return_exceptions=True)
            self._bg_task = None
        parts.unregister("kaju_bridge", self.container)
        self.container.memory_store.close()
        await default_service().close()
