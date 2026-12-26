"""Unified single AstrBot bridge plugin (`astrbot_plugin_kaju`).

Replaces scattered cross-plugin `body.find()` and magic `event.extra` coupling with an explicit
dependency container (`KajuContainer`) holding `UnifiedMemoryStore`, `HybridRetriever`,
`MemeLibrary`, `FollowThroughLedger`, `CompatRegistry`, and `ConversationOrchestrator`.

Runs in safe bridge mode alongside existing modular plugins during transition, or standalone
once legacy plugins are disabled in P4.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from kaju_astr import AstrBody, plugin_log
from kaju_astr.compat import CompatRegistry, default_registry
from kaju_core import parts, paths
from kaju_core.actions.ledger import FollowThroughLedger
from kaju_core.infra import default_service
from kaju_core.mem import UnifiedMemoryStore
from kaju_core.mem.search import HybridRetriever
from kaju_core.voice.meme import MemeLibrary

PLUGIN_NAME = "astrbot_plugin_kaju"


@dataclass
class KajuContainer:
    """Explicit DI container for Kaju core services."""

    body: AstrBody
    memory_store: UnifiedMemoryStore
    retriever: HybridRetriever
    memes: MemeLibrary
    ledger: FollowThroughLedger
    compat: CompatRegistry


@register(PLUGIN_NAME, "dsh", "佳树统一桥接插件：集中生命周期、统一记忆库、对话编排与兼容补丁自检", "1.0.0")
class KajuBridge(Star):
    """Single AstrBot host adapter owning core infrastructure lifecycle."""

    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.body = AstrBody(context, plugin_log(logger))
        mem_path = self.config.get("memory_db_path")
        store = UnifiedMemoryStore(mem_path)
        embed = default_service()
        retriever = HybridRetriever(store, embed_service=embed)
        memes = MemeLibrary(self.config.get("meme_dir"))
        ledger_path = self.config.get("ledger_path") or os.path.join(paths.self_dir("follow_through"), "jobs.json")
        ledger = FollowThroughLedger(ledger_path)
        compat = default_registry(log=self.body.log)
        self.compat_status = compat.install_all()
        self.container = KajuContainer(
            body=self.body,
            memory_store=store,
            retriever=retriever,
            memes=memes,
            ledger=ledger,
            compat=compat,
        )
        parts.register("kaju_bridge", self.container)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("佳树健康")
    async def cmd_health(self, event: AstrMessageEvent):
        """查看佳树统一桥接状态、记忆库完整性与兼容补丁自检。"""
        ok = self.container.memory_store.db.quick_check()
        counts = self.container.memory_store.memories.count_by_status()
        degraded = [k for k, v in self.compat_status.items() if v.get("degraded")]
        lines = [
            f"kaju_mem.db: {'OK' if ok else 'CORRUPT'}（{counts}）",
            f"原生表情分类: {len(self.container.memes.categories())} 类",
            f"兼容补丁: {len(self.compat_status)} 项（降级 {len(degraded)} 项）",
        ]
        yield event.plain_result("\n".join(lines))

    async def terminate(self):
        parts.unregister("kaju_bridge", self.container)
        self.container.compat.uninstall_all()
        self.container.memory_store.close()
        await default_service().close()
