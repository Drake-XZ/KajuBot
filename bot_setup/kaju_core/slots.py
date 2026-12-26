"""每项工作一格模型（2026-11-18 兄长：“我们可不可以也参考他们的结构……每项工作都调用 api，而不是全押给主脑做”→“先做第一步”；AGENT.md 第十节）。

照 MaiBot 的 model_task_config：每格填一串 AstrBot 的模型 id（provider id）。按任务的思考档和共享健康度排序。
表在 kaju_data\\accounts\\model_slots.json，改了下一次调用就读到。格子都空着时用主模型。
谁用哪格（插件自己的 provider_id 填了就还是用它，空着才看格子）：
  planner  规划（大脑）+ 调工具 —— 现在就是 AstrBot 主模型本身，这一格先只记着，不接管
  utils    心情变化（kaju_heart）、刷 B站挑视频（browsing）这类小的分析活
  memory   长期记忆的总结、抽取、写回（memorix 是别人的插件，用它自己的 chat_provider_id；这一格先只记着）
  learner  知识本消化（kaju_learn），以后的“表达方式学习”；空着用 utils
  diary   日记和日程，空着用 learner
  fast     要马上出结果的小活：问句把关（asks）、读书核对（kaju_learn reading check）；空着用 utils
  guard   发言核对和改错；空着用 fast
  emoji   挑表情包
回复器和看图看视频由 model_router.json 的 tasks 维护候选，
语音转文字、向量（本机）本来就各管各的，不在这张表里。
"""

from __future__ import annotations

import inspect
from contextvars import ContextVar

from kaju_core.infra.store import JsonCache

FILE = "model_slots.json"
FALLBACK = {"diary": "learner", "learner": "utils", "fast": "utils", "guard": "fast"}
SLOTS = ("planner", "utils", "memory", "learner", "diary", "fast", "guard", "emoji")
SLOT_WANT = {s: "high" if s in ("planner", "memory", "learner", "diary") else "low" for s in SLOTS}
BACKGROUND_SLOTS = frozenset({"utils", "memory", "learner", "diary"})
_cache = JsonCache()
# 槽位调用在校验输出后统一记账，底层 text_chat 不重复记。
task_provider = ContextVar("task_provider", default="")


class NoProvider(RuntimeError):
    """未配置槽位，旧接口也没有提供默认模型。"""


def slot_want(slot: str) -> str:
    return SLOT_WANT.get(slot, "low")


def _path() -> str:
    from kaju_core import paths
    return paths.account(FILE)


def table(path: str = "") -> dict:
    data = _cache.read(path or _path(), {})
    rows = data.get("slots") if isinstance(data, dict) else None
    if not isinstance(rows, dict):
        return {}
    return {k: [str(x) for x in v if str(x).strip()] for k, v in rows.items() if isinstance(v, list)}


def providers(slot: str, path: str = "") -> list[str]:
    """这一格填的模型 id（空着就看它回退的那一格）；都空 = []，用主模型。"""
    t = table(path)
    while not t.get(slot) and slot in FALLBACK:
        slot = FALLBACK[slot]
    return list(t.get(slot) or [])


async def slot_model(body, slot: str, model: str = "", who: str = "") -> str:
    """body.slot_model 的稳妥版：body 是旧的（热重载换不了 body.py，要重启 AstrBot 才有 slot_model）就照原来 model_id。"""
    fn = getattr(body, "slot_model", None)
    if fn is not None:
        return await fn(slot, model, who)
    return await (body.model_id(model, who) if who else body.model_id(model))


async def legacy_generate(body, slot, prompt, system, timeout, model, validate):
    generate = getattr(body, "generate", None)
    if generate:
        pid = model
        if hasattr(body, "slot_model") or hasattr(body, "model_id"):
            pid = await slot_model(body, slot, model)
        try:
            result = await generate(pid or model, prompt, system, timeout=timeout)
        except NotImplementedError:
            pass
        else:
            if validate and not validate(result):
                raise ValueError("模型输出不合格式")
            return result
    result = await body.think(prompt, system, timeout=timeout)
    if validate and not validate(result):
        raise ValueError("模型输出不合格式")
    return result


async def generate_slot(body, slot, prompt, system="", timeout=60.0, model="", validate=None, want=None) -> str:
    route = getattr(body, "generate_slot", None)
    if route is not None:
        params = inspect.signature(route).parameters
        kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if not model or kwargs or "model" in params:
            opts = {"model": model, "validate": validate, "want": want}
            return await route(slot, prompt, system, timeout, **{
                k: v for k, v in opts.items() if v and (kwargs or k in params)
            })
    return await legacy_generate(body, slot, prompt, system, timeout, model, validate)
