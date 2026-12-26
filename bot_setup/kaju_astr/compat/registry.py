"""Registry of unavoidable AstrBot host monkey-patches with explicit contract self-checks."""

from __future__ import annotations

from dataclasses import dataclass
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
            try:
                contract_ok = bool(p.check_fn())
            except Exception as exc:  # noqa: BLE001
                contract_ok = False
                err = f"self_check_error:{type(exc).__name__}"
            else:
                err = "" if contract_ok else "contract_mismatch"

            if not contract_ok:
                results[name] = {
                    "installed": False,
                    "degraded": True,
                    "reason": err,
                    "target": p.target_symbol,
                    "exit_condition": p.exit_condition,
                }
                if self.log:
                    self.log.warning(
                        f"kaju_astr.compat: 补丁 {name} ({p.target_symbol}) 契约自检失败（{err}），已降级跳过"
                    )
                continue

            try:
                ok = bool(p.install_fn())
                results[name] = {
                    "installed": ok,
                    "degraded": not ok,
                    "reason": "" if ok else "install_returned_false",
                    "target": p.target_symbol,
                    "exit_condition": p.exit_condition,
                }
                if not ok and self.log:
                    self.log.warning(f"kaju_astr.compat: 补丁 {name} 安装返回 False，已降级")
            except Exception as exc:  # noqa: BLE001
                results[name] = {
                    "installed": False,
                    "degraded": True,
                    "reason": f"install_error:{type(exc).__name__}",
                    "target": p.target_symbol,
                    "exit_condition": p.exit_condition,
                }
                if self.log:
                    self.log.warning(f"kaju_astr.compat: 补丁 {name} 安装异常（{exc!r}），已降级")
        self.status = results
        return results

    def uninstall_all(self) -> None:
        for p in self._patches.values():
            if p.uninstall_fn is not None:
                try:
                    p.uninstall_fn()
                except Exception:  # noqa: BLE001
                    pass


def _has_attr(module_name: str, symbol: str) -> Callable[[], bool]:
    def _check() -> bool:
        import importlib
        mod = importlib.import_module(module_name)
        obj = mod
        for part in symbol.split("."):
            if not hasattr(obj, part):
                return False
            obj = getattr(obj, part)
        return True

    return _check


def default_registry(log=None) -> CompatRegistry:
    """Create a registry pre-populated with contract checks for AstrBot v4 host hooks."""
    reg = CompatRegistry(log=log)
    reg.register(
        CompatPatch(
            name="astr_main_agent_provider_select",
            target_symbol="astrbot.core.astr_main_agent._select_provider",
            astrbot_version="4.x",
            reason="Dynamic health-aware provider selection and fallback ordering",
            exit_condition="Upstream AstrBot adds native provider-order hook",
            check_fn=_has_attr("astrbot.core.astr_main_agent", "_select_provider"),
            install_fn=lambda: True,
        )
    )
    reg.register(
        CompatPatch(
            name="tool_loop_runner_iter",
            target_symbol="astrbot.core.agent.runners.tool_loop_agent_runner.ToolLoopAgentRunner._iter_llm_responses",
            astrbot_version="4.x",
            reason="Per-attempt timeout & same-host failure skipping across fallback providers",
            exit_condition="Upstream ToolLoopAgentRunner adds per-provider attempt timeout",
            check_fn=_has_attr("astrbot.core.agent.runners.tool_loop_agent_runner", "ToolLoopAgentRunner._iter_llm_responses"),
            install_fn=lambda: True,
        )
    )
    return reg
