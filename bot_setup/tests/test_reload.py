"""Offline deployment, router ownership and shared-package reload regressions."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

SETUP = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SETUP), str(SETUP / "plugins"), str(SETUP / "tools"), str(SETUP / "tests/stubs")]
import kaju_core  # noqa: E402
import kaju_platforms  # noqa: E402
from kaju_astr.compat import compat_status  # noqa: E402
from kaju_basics.router import Router  # noqa: E402
from kaju_core import actions, infra  # noqa: E402

with patch.dict(os.environ, ASTRBOT_INSTANCE_DIR=str(SETUP), KAJU_DATA=str(SETUP)):
    import kajudata as kd


class ReloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_changed_packages_and_restart_only_modules(self):
        source = self.root / "src"
        lib = self.root / "lib"
        site = self.root / "site"
        site.mkdir()
        for part in ["voice", "actions", "infra", "future"]:
            folder = source / "kaju_core" / part
            folder.mkdir(parents=True)
            (folder / "__init__.py").write_text("n = 1")
        with (patch.multiple(kd, SETUP=source, LIB=lib, SITE=site, KAJU=self.root),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertIsNone(kd.deploy_core())
            self.assertEqual(kd.deploy_core(), [])
            untouched = lib / "kaju_core/infra/__init__.py"
            os.utime(untouched, (10, 10))
            (source / "kaju_core/voice/__init__.py").write_text("n = 2")
            self.assertEqual(kd.deploy_core(), ["kaju", "kaju_style"])
            self.assertEqual(untouched.stat().st_mtime, 10)
            for part in ["actions", "infra", "future"]:
                (source / "kaju_core" / part / "__init__.py").write_text("n = 2")
                self.assertIsNone(kd.deploy_core())

    def test_only_reloadable_packages_are_evicted(self):
        with patch.object(actions, "LOADED_AT", 0, create=True), patch.object(infra, "LOADED_AT", 0):
            self.assertEqual(kaju_core.fresh("infra", "actions"), [])
        fake = SimpleNamespace(LOADED_AT=0, __file__=__file__)
        with patch.dict(sys.modules, {"kaju_platforms.testpart": fake}):
            self.assertEqual(kaju_platforms.fresh("testpart"), ["kaju_platforms.testpart"])

    def test_live_host_bindings_and_late_uninstall(self):
        agent = ModuleType("astrbot.core.astr_main_agent")
        runner = ModuleType("astrbot.core.agent.runners.tool_loop_agent_runner")
        runner.ToolLoopAgentRunner = type("Runner", (), {"_iter_llm_responses": lambda self: None})
        agent._select_provider = original = lambda *args: None
        agent._get_fallback_chat_providers = lambda *args: []
        first, second = (Router(SimpleNamespace(), dict, lambda _: None) for _ in range(2))
        with patch.dict(sys.modules, {agent.__name__: agent, runner.__name__: runner}):
            try:
                self.assertTrue(all(s["degraded"] for s in compat_status().values()))
                self.assertTrue(first.install())
                self.assertTrue(second.install())
                first.uninstall()
                self.assertTrue(all(s["installed"] for s in compat_status().values()))
                agent._select_provider = original
                self.assertTrue(compat_status()["astr_main_agent_provider_select"]["degraded"])
                second.uninstall()
                self.assertTrue(all(s["degraded"] for s in compat_status().values()))
                del agent._get_fallback_chat_providers
                self.assertFalse(first.install())
                self.assertIs(agent._select_provider, original)
                self.assertEqual(compat_status()["astr_main_agent_provider_select"]["reason"], "contract_mismatch")
            finally:
                first.uninstall()
                second.uninstall()


if __name__ == "__main__":
    unittest.main()
