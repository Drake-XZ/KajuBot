"""kaju_core 在 AstrBot 上的那一层：用 AstrBot 的模型、设置、QQ 接口实现 kaju_core.body.Body。

各插件这样用（log 要在插件自己的模块里取，AstrBot 才知道日志是哪个插件的）：
    from astrbot.api import logger
    from kaju_astr import AstrBody, plugin_log
    body = AstrBody(self.context, plugin_log(logger))

和 kaju_core 一起部署（botctl deploy kaju_core）；改了要重启 AstrBot。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from weakref import WeakKeyDictionary

from kaju_core import parts, slots
from kaju_core.body import Body
from kaju_core.senses.health import classify_error


def plugin_log(logger):
    """把插件拿到的 astrbot.api.logger 绑成固定的几个方法（必须在插件模块里调用）。"""
    return SimpleNamespace(info=logger.info, warning=logger.warning, debug=logger.debug, error=logger.error)


_bg_gates: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def _background_gate(loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
    gate = _bg_gates.get(loop)
    if gate is None:
        gate = asyncio.Semaphore(3)
        _bg_gates[loop] = gate
    return gate


class AstrBody(Body):
    def __init__(self, context, log=None):
        super().__init__(log)
        self.context = context

    async def think(self, prompt: str, system: str = "", who: str = "", model: str = "",
                    timeout: float | None = None) -> str:
        ctx = self.context
        if model:
            prov = ctx.get_provider_by_id(model)
        elif who:
            prov = await ctx.get_using_provider_async(who)
        else:
            prov = ctx.get_using_provider()
        if prov is None:
            raise RuntimeError("没有可用的模型")
        pid = (getattr(prov, "provider_config", None) or {}).get("id") or prov.meta().id
        if not pid:
            raise RuntimeError("没有可用的模型")
        return await self.generate(pid, prompt, system, timeout)

    def _fallbacks(self, pid: str) -> list[str]:
        """只有主模型使用 AstrBot 的后备链。"""
        try:
            m = self.context.get_config()["agent_runner"]["config"]["model"]
            main = m.get("provider_id")
            main_chain = [x for x in [main] + list(m.get("fallback_provider_ids") or []) if x]
        except Exception:  # noqa: BLE001
            main, main_chain = "", []
        if pid and pid == main:
            return [x for x in main_chain if x != pid]
        return []

    async def slot_model(self, slot: str, model: str = "", who: str = "") -> str:
        if not model:
            try:
                from kaju_core import slots
                for pid in slots.providers(slot):
                    if self.context.get_provider_by_id(pid) is not None:
                        return pid
            except Exception:  # noqa: BLE001
                pass
        return await self.model_id(model, who)

    @staticmethod
    def _pid(prov) -> str:
        return (getattr(prov, "provider_config", None) or {}).get("id") or prov.meta().id

    async def model_id(self, model: str = "", who: str = "") -> str:
        prov = self.context.get_provider_by_id(model) if model else None
        if prov is None:
            prov = await (self.context.get_using_provider_async(who) if who else self.context.get_using_provider_async())
        return self._pid(prov) if prov is not None else ""

    async def generate(self, model_id: str, prompt: str, system: str = "", timeout: float | None = None) -> str:
        """调一个模型；它是主模型就按后备一个个试（第一个只给一部分时间，留给后备）。"""
        return await self._generate_chain([model_id, *self._fallbacks(model_id)], prompt, system, timeout)

    async def generate_slot(self, slot: str, prompt: str, system: str = "", timeout: float = 60.0,
                            model: str = "", validate=None, want: str | None = None) -> str:
        loop = asyncio.get_running_loop()
        end = loop.time() + float(timeout)
        gate = _background_gate(loop) if slot in slots.BACKGROUND_SLOTS else None
        if gate:
            await asyncio.wait_for(gate.acquire(), timeout)
        try:
            ids = slots.providers(slot)
            if model:
                ids = list(dict.fromkeys([model, *ids]))
            if not ids:
                pid = await self.slot_model(slot)
                if not pid:
                    raise slots.NoProvider(slot)
                left = end - loop.time()
                if left <= 0:
                    raise asyncio.TimeoutError()
                result = await asyncio.wait_for(self.generate(pid, prompt, system, timeout=left), left)
                if validate is not None and not validate(result):
                    raise RuntimeError("模型输出不合格式")
                return result
            router = self.find("task_model_order")
            if router is not None:
                ordered = router.task_model_order(ids, timeout, want=want or slots.slot_want(slot))
                chain = list(dict.fromkeys(pid for pid in ordered if pid in ids))
            else:
                chain = [pid for pid in ids if self.context.get_provider_by_id(pid) is not None]
            if model in chain:
                chain.remove(model)
                chain.insert(0, model)
            if not chain:
                raise RuntimeError(f"{slot} 槽没有可用的模型")
            left = end - loop.time()
            if left <= 0:
                raise asyncio.TimeoutError()
            return await self._generate_chain(chain, prompt, system, left, tight=True, validate=validate)
        finally:
            if gate:
                gate.release()

    def _note_result(self, pid, ok, secs, why="", timeout_cancel=False):
        try:
            note = self.find("note_task_result")
            if note is not None:
                note.note_task_result(pid, ok, secs, why, timeout_cancel=timeout_cancel)
        except Exception:  # noqa: BLE001
            self.log.warning(f"kaju: {pid} 健康记录失败")

    async def _generate_chain(self, chain: list[str], prompt: str, system: str,
                              timeout: float | None, tight: bool = False, validate=None) -> str:
        loop = asyncio.get_running_loop()
        total = float(timeout or 0)
        end = loop.time() + total if total else None
        last: Exception | None = None
        for i, pid in enumerate(chain):
            left = (end - loop.time()) if end else None
            if left is not None and left <= (0 if tight else 1):
                break
            share = left
            if i + 1 < len(chain):  # 后面还有后备：这个最多给一部分时间（没给总时限时 45 秒）
                if left is None:
                    share = 45.0
                elif tight:
                    min_share = min(5.0, total * 0.4)
                    min_tail = min(4.0, total * 0.25)
                    share = min(left, max(min_share, left * 0.45))
                    if left - share < min_tail:
                        share = left
                else:
                    share = min(left, max(8.0, left * 0.4))
            t0 = loop.time()
            token = slots.task_provider.set(pid) if tight else None
            try:
                call = self.context.llm_generate(chat_provider_id=pid, prompt=prompt, system_prompt=system)
                resp = await asyncio.wait_for(call, timeout=share) if share else await call
                if getattr(resp, "role", "") == "err" and (tight or i + 1 < len(chain)):
                    raise RuntimeError(getattr(resp, "completion_text", "") or "模型报错")
                result = getattr(resp, "completion_text", "") or ""
                if tight and not result.strip():
                    raise RuntimeError("模型回复为空")
                if validate is not None and not validate(result):
                    raise RuntimeError("模型输出不合格式")
                if tight:
                    self._note_result(pid, True, loop.time() - t0)
                if i:
                    self.log.info(f"kaju: {chain[0]} 没答上来，换后备 {pid} 答了")
                return result
            except Exception as e:  # noqa: BLE001
                if tight:
                    timed_out = isinstance(e, asyncio.TimeoutError)
                    self._note_result(pid, False, loop.time() - t0, classify_error(str(e)), timed_out)
                    e = asyncio.TimeoutError() if timed_out else RuntimeError(f"{pid} 模型调用失败")
                last = e
                if i + 1 < len(chain):
                    self.log.warning(f"kaju: 模型 {pid} 没答上来，换下一个 {type(e).__name__}: {str(e)[:80]}")
            finally:
                if token is not None:
                    slots.task_provider.reset(token)
        raise last or asyncio.TimeoutError()

    async def chat(self, messages: list[dict], temperature: float | None = None, extra_body: dict | None = None,
                   timeout: float | None = None) -> str | None:
        """llm_generate 会丢掉额外参数（关不了思考）→ 能拿到提供方自己的 OpenAI 客户端就直接用；拿不到退回 llm_generate。"""
        prov = await self.context.get_using_provider_async()
        if prov is None:
            return None
        client = getattr(prov, "client", None)
        if client is not None and hasattr(prov, "get_model"):
            kw = {"model": prov.get_model(), "messages": messages}
            if temperature is not None:
                kw["temperature"] = temperature
            if extra_body is not None:
                kw["extra_body"] = extra_body
            r = await asyncio.wait_for(client.chat.completions.create(**kw), timeout=timeout)
            return r.choices[0].message.content or ""
        system = next((m["content"] for m in messages if m.get("role") == "system"), "")
        user = next((m["content"] for m in reversed(messages) if m.get("role") == "user"), "")
        return await self.generate(self._pid(prov), user, system, timeout)

    async def conversation_id(self, who: str) -> str:
        return await self.context.conversation_manager.get_curr_conversation_id(who)

    def qq(self):
        """(aiocqhttp 平台, 它的客户端)；没连上是 (None, None)。"""
        try:
            platform = self.context.get_platform("aiocqhttp")
            return platform, (platform.get_client() if platform else None)
        except Exception:  # noqa: BLE001
            return None, None

    def settings(self) -> dict:
        try:
            return self.context.get_config() or {}
        except Exception:  # noqa: BLE001
            return {}

    async def group_name(self, turn, gid: str) -> str:
        """先看消息里带的群名，没有再问 QQ（get_group_info）。"""
        name = ""
        try:
            grp = getattr(getattr(turn, "message_obj", None), "group", None)
            name = getattr(grp, "group_name", "") or ""
            if not name and hasattr(turn, "bot"):
                info = await turn.bot.call_action("get_group_info", group_id=int(gid))
                info = info.get("data", info) if isinstance(info, dict) else {}
                name = str(info.get("group_name", "") or "")
        except Exception:  # noqa: BLE001
            pass
        return name

    def stars(self) -> list:
        return list(self.context.get_all_stars() or [])

    def find(self, attr: str):
        """先在她自己的部分里找（kaju_core.parts），没有再翻 AstrBot 的插件表（称呼簿、memorix 这些外面的插件）。"""
        own = parts.find(attr)
        if own is not None:
            return own
        for meta in getattr(self.context, "get_all_stars", list)() or []:
            star = getattr(meta, "star_cls", None)
            if star is not None and hasattr(star, attr):
                return star
        return None

    async def send(self, where: str, text: str = "", image: str = "") -> bool:
        """往会话 where（unified_msg_origin）发一条：图（本机文件）在前、文字在后。"""
        from astrbot.api.event import MessageChain
        from astrbot.api.message_components import Image, Plain

        parts = ([Image.fromFileSystem(image)] if image else []) + ([Plain(text)] if text else [])
        if not parts:
            return False
        if ":GroupMessage:" in str(where):  # 显卡在训练 / 兄长在控制台暂停了群聊（2026-11-17；kaju_astr 改了要重启才生效）
            try:
                from kaju_core import gpu_busy
                if gpu_busy.quiet_group():
                    return False
            except Exception:  # noqa: BLE001
                pass
        return bool(await self.context.send_message(where, MessageChain(parts)))

    def private_chat_id(self, user_id: str, like: str = "") -> str:
        """QQ 上和 user_id 私聊的会话 id：平台名借 like（一段已知会话），没有就问 aiocqhttp 平台。"""
        pid = str(like or "").split(":", 1)[0]
        if not pid:
            try:
                pid = self.context.get_platform("aiocqhttp").meta().id
            except Exception:  # noqa: BLE001
                pid = "aiocqhttp"
        return f"{pid}:FriendMessage:{user_id}"

    async def qq_call(self, action: str, turn=None, **params):
        """调 OneBot 接口：消息自己带着 QQ 客户端（turn.bot）就用它的，不然用平台的；返回去掉 status/retcode 外壳的 data。"""
        bot = getattr(turn, "bot", None) if turn is not None else None
        if bot is None:
            _, bot = self.qq()
        if bot is None:
            raise RuntimeError("连不上 QQ")
        res = await bot.call_action(action, **params)
        if isinstance(res, dict) and "data" in res and ("retcode" in res or "status" in res):
            return res["data"]
        return res

    async def add_to_history(self, where: str, user: str, assistant: str) -> bool:
        """往会话 where 当前的对话里补一轮（AstrBot 的 conversation_manager）；这段聊天还没有对话返回 False。"""
        cm = self.context.conversation_manager
        cid = await cm.get_curr_conversation_id(where)
        if not cid:
            return False
        await cm.add_message_pair(cid, {"role": "user", "content": user}, {"role": "assistant", "content": assistant})
        return True
