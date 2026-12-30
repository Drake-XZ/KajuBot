"""Registry of unavoidable AstrBot host monkey-patches with explicit contract self-checks."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module
from typing import Callable


@dataclass(frozen=True)
class CompatPatch:
    name: str
    target_symbol: str
    astrbot_version: str
    reason: str
    exit_condition: str
    check_fn: Callable[[], bool]
    install_fn: Callable[[], bool]
    uninstall_fn: Callable[[], None] | None = None


class CompatRegistry:
    """Manages host compatibility patches with explicit self-check and loud degradation logging."""

    def __init__(self, log=None):
        self.log = log
        self._patches: dict[str, CompatPatch] = {}
        self.status: dict[str, dict[str, str | bool]] = {}

    def register(self, patch: CompatPatch) -> None:
        self._patches[patch.name] = patch

    def install_all(self) -> dict[str, dict[str, str | bool]]:
        results: dict[str, dict[str, str | bool]] = {}
        for name, p in self._patches.items():
            ok = False
            phase = "self_check"
            try:
                if p.check_fn():
                    phase = "install"
                    ok = bool(p.install_fn())
                    err = "" if ok else "install_returned_false"
                else:
                    err = "contract_mismatch"
            except Exception as exc:  # noqa: BLE001
                err = f"{phase}_error:{type(exc).__name__}"
            results[name] = {
                "installed": ok, "degraded": not ok, "reason": err,
                "target": p.target_symbol, "exit_condition": p.exit_condition,
            }
            if not ok and self.log:
                failure = "契约自检失败" if phase == "self_check" else "安装异常"
                self.log.warning(f"kaju_astr.compat: 补丁 {name} ({p.target_symbol}) {failure}（{err}），已降级跳过")
        self.status = results
        return results

    def uninstall_all(self) -> None:
        for p in self._patches.values():
            if p.uninstall_fn is not None:
                try:
                    p.uninstall_fn()
                except Exception:  # noqa: BLE001
                    pass


ORIG = "_kaju_router_hooks"


@dataclass
class _Bindings:
    originals: dict[str, Callable]
    wrappers: dict[str, Callable]

    def active(self, target) -> bool:
        return all(getattr(target, k, None) is fn for k, fn in self.wrappers.items())


class RouterHooks:
    """Own the exact wrappers installed by one router, even across overlapping reloads."""

    def __init__(self):
        self._owned = {}

    def owns(self, target):
        return target in self._owned and vars(target).get(ORIG) is self._owned[target]

    @staticmethod
    def original(target, name):
        hooks = vars(target).get(ORIG)
        return hooks.originals[name] if hooks else getattr(target, name)

    def replace(self, target, **wrappers):
        originals = {k: self.original(target, k) for k in wrappers}
        hooks = _Bindings(originals, wrappers)
        self._owned[target] = hooks
        setattr(target, ORIG, hooks)
        for k, wrapper in wrappers.items():
            setattr(target, k, wrapper)
        return hooks.active(target)

    def restore(self):
        for target, hooks in self._owned.items():
            if not self.owns(target):
                continue
            for name, fn in hooks.wrappers.items():
                if getattr(target, name, None) is fn:
                    setattr(target, name, hooks.originals[name])
            delattr(target, ORIG)
        self._owned.clear()


_HOST_HOOKS = {
    "astr_main_agent_provider_select": (
        "astrbot.core.astr_main_agent", "", ("_select_provider", "_get_fallback_chat_providers"),
        "Dynamic provider selection", "Native provider-order hook",
    ),
    "tool_loop_runner_iter": (
        "astrbot.core.agent.runners.tool_loop_agent_runner", "ToolLoopAgentRunner", ("_iter_llm_responses",),
        "Per-provider timeout", "Native per-provider timeout",
    ),
}


def _target(name):
    module, cls, attrs, *_ = _HOST_HOOKS[name]
    obj = import_module(module)
    obj = getattr(obj, cls) if cls else obj
    return obj if all(callable(getattr(obj, k, None)) for k in attrs) else None


def compat_status() -> dict[str, dict[str, str | bool]]:
    """Observe current host bindings without installing anything or relying on plugin load order."""
    status = {}
    for name in _HOST_HOOKS:
        try:
            target = _target(name)
        except Exception:  # noqa: BLE001 - a broken host import must not break diagnostics
            target = None
        hooks = vars(target).get(ORIG) if target is not None else None
        installed = isinstance(hooks, _Bindings) and hooks.active(target)
        status[name] = {"installed": installed, "degraded": not installed,
                        "reason": "" if installed else "contract_mismatch" if target is None else "not_installed"}
    return status


def router_registry(router, log=None) -> CompatRegistry:
    reg = CompatRegistry(log=log)
    for name, install in (("astr_main_agent_provider_select", router._patch_agent),
                          ("tool_loop_runner_iter", router._patch_runner)):
        module, cls, attrs, reason, exit_condition = _HOST_HOOKS[name]
        reg.register(CompatPatch(
            name, ".".join(x for x in (module, cls, attrs[0]) if x), "4.x", reason, exit_condition,
            check_fn=lambda key=name: _target(key) is not None,
            install_fn=lambda key=name, fn=install: fn(_target(key)),
        ))
    return reg
