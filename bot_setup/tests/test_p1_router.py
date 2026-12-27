"""P1-B 离线路由回归。所有生成调用使用替身，同时支持 python -I 与 pytest 运行。"""

import asyncio
import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

HERE = Path(__file__).resolve().parent
SETUP = HERE.parent
for _p in (SETUP, SETUP / "plugins", SETUP / "tools", HERE / "stubs"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from eval import probe_models  # noqa: E402
from kaju_astr import AstrBody  # noqa: E402
from kaju_basics.router import Router  # noqa: E402
from kaju_core import slots  # noqa: E402
from kaju_core.body import Body  # noqa: E402
from kaju_core.life.daily import Daily  # noqa: E402
from kaju_core.life.diary import Diary  # noqa: E402
from kaju_core.memory.working import WorkingMemo  # noqa: E402
from kaju_core.senses import health  # noqa: E402


def candidate(pid, acc="a"):
    return dict(pid=pid, account=acc, slot=f"{acc}|m|{pid}")


class TestP1Router(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._patches = [
            patch.dict(os.environ, {"STUB_DATA": str(self.tmp_path)}),
            patch.object(health, "_path_override", str(self.tmp_path / "health.json")),
            patch.object(health, "FAIL_STREAK", 1),
            patch.object(health, "COOL_MINUTES", 2),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def test_classify(self):
        cases = [
            (
                "auth_disabled",
                [
                    "401",
                    "API key is disabled",
                    "invalid_api_key",
                    "authentication",
                    "Unauthorized",
                    "账号已停用",
                    "分组已停用",
                ],
            ),
            (
                "quota_or_missing",
                ["403", "404", "model_not_found", "no available route", "insufficient_quota", "does not exist"],
            ),
            ("transient", ["429", "500", "502", "503", "504", "Timeout", "连接中断"]),
        ]
        for kind, errors in cases:
            for err in errors:
                with self.subTest(kind=kind, err=err):
                    self.assertEqual(health.classify_error(err), kind)

    async def test_auth(self):
        call = AsyncMock()
        router = Router(SimpleNamespace(llm_generate=call), dict, Mock())
        router.candidates = lambda: [candidate("x")]
        self.assertTrue(health.record("a", "a|m|x", False, 1, why="401", now=10))
        self.assertEqual(health.cooled("a", 10), 86400)
        self.assertFalse(health.is_disabled("a", 86410))
        self.assertEqual(await router.probe_once(5000), [])
        call.assert_not_awaited()
        rows = health.rank([candidate("x"), candidate("y", "b")], "low", {}, 11)
        self.assertEqual(rows[-1]["why"], "密钥失效已隔离")

    def test_slot_only(self):
        health.record("a", "a|m|x", False, 1, True, "403", 10)
        self.assertFalse(health.cooled("a", 11))
        self.assertFalse(health.slot_disabled("a|m|y", 11))
        self.assertFalse(health.slot_disabled("a|m|x", 21610))
        rows = health.rank([candidate("x"), candidate("y")], "low", {"share_tiers": True}, 11)
        self.assertEqual(rows[-1]["why"], "模型不可用已隔离")
        self.assertEqual(rows[0]["pid"], "y")
        self.assertLess(rows[0]["est"], 12)

    def test_backoff_and_paths(self):
        now = 100
        for minutes in (2, 5, 15, 30, 30):
            self.assertTrue(health.record("a", "s", False, 1, why="502", now=now))
            self.assertEqual(health.cooled("a", now), minutes * 60)
            now += minutes * 60
        health.record("a", "s", True, 1, now=now)
        health.record("a", "s", False, 1, now=now)
        self.assertEqual(health.cooled("a", now), 120)
        with patch.object(health, "_path_override", str(self.tmp_path / "other")):
            self.assertFalse(health.cooled("a", now))

    def test_big(self):
        health.record("a", "other", False, 2, True, "timeout", 100)
        health.record("a", "other", True, 1, now=101)

        def reason(now, **cfg):
            return health.rank([candidate("x")], "high", cfg, now)[0]["why"]

        self.assertIn("大请求", reason(1899))
        self.assertNotIn("大请求", reason(1900))
        self.assertIn("大请求", reason(1900, big_bad_minutes=720))

    def test_slots(self):
        self.assertFalse(hasattr(slots, "slot" + "_rest"))
        for pid in ("x", "y"):
            path = self.tmp_path / pid
            path.write_text(json.dumps({"slots": {"learner": [pid]}}), encoding="utf-8")
            os.utime(path, (100, 100))
            self.assertEqual(slots.providers("diary", path), [pid])
        self.assertEqual(
            {s for s in slots.SLOTS if slots.slot_want(s) == "high"},
            {"planner", "memory", "learner", "diary"},
        )

    async def test_chain(self):
        order = Mock(return_value=["b", "a", "foreign"])
        note = Mock()
        helper = SimpleNamespace(task_model_order=order, note_task_result=note)
        call = AsyncMock(side_effect=[RuntimeError("403"), SimpleNamespace(completion_text="ok")])
        body = AstrBody(SimpleNamespace(llm_generate=call))
        body.find = lambda attr: helper
        with patch.object(slots, "table", lambda path: {"diary": ["a", "b"], "utils": ["a", "foreign"]}):
            self.assertEqual(await slots.generate_slot(body, "diary", "p", model="a"), "ok")
            order.assert_called_once_with(["a", "b"], 60, want="high")
            self.assertEqual([c.args[:2] for c in note.call_args_list], [("a", False), ("b", True)])
            call.side_effect = RuntimeError("502")
            with self.assertRaises(RuntimeError):
                await body.generate_slot("diary", "p", want="low")
            self.assertEqual(order.call_args.kwargs["want"], "low")
            self.assertEqual([c.kwargs["chat_provider_id"] for c in call.await_args_list], ["a", "b", "b", "a"])

    async def test_deadline_and_background(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        active = peak = 0

        async def generate(prompt, **kw):
            nonlocal active, peak
            if prompt == "online":
                return SimpleNamespace(completion_text="ok")
            active += 1
            peak = max(active, peak)
            if active == 3:
                entered.set()
            try:
                await release.wait()
                return SimpleNamespace(completion_text="ok")
            finally:
                active -= 1

        body = AstrBody(SimpleNamespace(llm_generate=generate, get_provider_by_id=lambda x: x))
        body.find = lambda attr: None
        with patch.object(slots, "providers", lambda name: ["x", "y", "z"]):
            tasks = [asyncio.create_task(body.generate_slot(s, "bg", timeout=2)) for s in slots.BACKGROUND_SLOTS]
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertEqual(await body.generate_slot("fast", "online", timeout=0.2), "ok")
                with self.assertRaises(asyncio.TimeoutError):
                    await body.generate_slot("utils", "queued", timeout=0.05)
                self.assertEqual(peak, 3)
            finally:
                release.set()
                await asyncio.gather(*tasks)
            release.clear()
            start = asyncio.get_running_loop().time()
            with self.assertRaises(asyncio.TimeoutError):
                await body.generate_slot("fast", "slow", timeout=0.25)
            self.assertLess(asyncio.get_running_loop().time() - start, 0.45)

    async def test_memo_diary_daily(self):
        body = SimpleNamespace(
            log=Mock(),
            conversation_id=AsyncMock(return_value="c"),
            generate_slot=AsyncMock(return_value="无"),
            think=AsyncMock(),
        )
        memo = WorkingMemo(body, dict, str(self.tmp_path))
        await memo._update("u", "c", 1, 0, "test")
        await Diary._ask(SimpleNamespace(body=body, cfg=dict), "s", "p")
        await Daily(body, dict, str(self.tmp_path)).generate("u", "d", dt.datetime.now())
        self.assertEqual([c.args[0] for c in body.generate_slot.await_args_list], ["fast", "diary", "diary"])
        body.think.assert_not_awaited()

    async def test_legacy(self):
        body = Body()
        body.think = AsyncMock(return_value="ok")
        self.assertEqual(await slots.generate_slot(body, "diary", "p"), "ok")
        body.generate = AsyncMock(return_value="memo")
        self.assertEqual(await slots.generate_slot(body, "fast", "p"), "memo")

    def test_dry_run(self):
        buf = io.StringIO()
        real_load = probe_models.load

        def load_clean(root):
            providers, models, table, _ = real_load(root)
            return providers, models, table, {"accounts": {}, "slots": {}}

        with (
            patch.object(probe_models, "request", side_effect=AssertionError("network")),
            patch.object(probe_models, "load", side_effect=load_clean),
        ):
            with contextlib.redirect_stdout(buf):
                self.assertEqual(probe_models.main(["--dry-run"]), 0)
        self.assertFalse(json.loads(buf.getvalue())["issues"])
        _, models, table, _ = probe_models.load(probe_models.ROOT)
        self.assertTrue(
            all("daitu2" not in pid and pid not in ("gemini", "claude_supergpt") for ids in table.values() for pid in ids)
        )
        self.assertFalse(models["claude_supergpt"]["enabled"])
        for pid, row in models.items():
            if pid.startswith("gemini_daitu2"):
                self.assertTrue(row["drops_system_prompt"] and not row["enabled"])

    async def test_real_bridge_once(self):
        class Provider:
            provider_config = {"id": "demo", "api_base": "https://demo.invalid", "model": "m"}

            async def text_chat(self, **kw):
                return SimpleNamespace(completion_text="ok")

        prov = Provider()
        ctx = SimpleNamespace(
            get_all_providers=lambda: [prov], get_provider_by_id=lambda pid: prov, llm_generate=prov.text_chat
        )
        router = Router(ctx, dict, Mock())
        helper = SimpleNamespace(task_model_order=router.order_task, note_task_result=router.note_task)
        body = AstrBody(ctx)
        body.find = lambda attr: helper
        with patch.object(slots, "providers", lambda name: ["demo"]):
            router._patch_providers()
            ctx.llm_generate = prov.text_chat
            try:
                self.assertEqual(await body.generate_slot("fast", "p"), "ok")
                with self.assertRaises(RuntimeError):
                    await body.generate_slot("fast", "p", validate=lambda s: False)
                data = json.loads(Path(health._path_override).read_text("utf8"))
                rows = next(iter(data["slots"].values()))["small"]
                self.assertEqual([row[1] for row in rows], [1, 0])
            finally:
                router.uninstall()

    def test_probe_offline_responses(self):
        def fake(cfg, system, prompt):
            if system:
                return system.split()[-1]
            if "JSON" in prompt:
                return '{"ok":true}'
            return "喝水呀" if "喝水" in prompt else "OK"

        with patch.object(probe_models, "request", fake):
            results = probe_models.probe({})
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r["ok"] for r in results.values()))
        with patch.object(probe_models, "request", lambda *a: "123"):
            self.assertFalse(probe_models.probe({})["system"]["ok"])

    def test_monthly_budget_circuit_breaker(self):
        from kaju_basics.router import skip_reason
        from kaju_core.senses import budget

        cfg_path = self.tmp_path / "api_budgets.json"
        led_path = self.tmp_path / "budget_ledger.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "timezone": "America/Los_Angeles",
                    "rules": [
                        {
                            "id": "google_pro_monthly",
                            "enabled": True,
                            "match_hosts": ["generativelanguage.googleapis.com"],
                            "monthly_limit_usd": 9.50,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        old_cfg, old_led = budget._config_path_override, budget._ledger_path_override
        budget._config_path_override = str(cfg_path)
        budget._ledger_path_override = str(led_path)
        budget._cfg_cache = (None, {})
        budget._ledger_cache = (None, {})
        try:
            self.assertEqual(health.classify_error("HTTP Error 402: Payment Required"), "quota_or_missing")
            g_acc = health.account("https://generativelanguage.googleapis.com", "demo-google-key")
            b_acc = health.account("https://www.bb-api.com", "demo-bb-key")
            dec_ts = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.timezone.utc).timestamp()
            jan_ts = dt.datetime(2027, 1, 2, 12, 0, tzinfo=dt.timezone.utc).timestamp()

            self.assertFalse(budget.is_exceeded(g_acc, now=dec_ts))
            self.assertFalse(health.is_disabled(g_acc, now=dec_ts))

            # Spend $5.00 (500k output tokens @ $10/1M for gemini-2.5-pro) -> still under $9.50
            cost1, tripped1 = budget.record_usage(
                g_acc, "gemini-2.5-pro", input_tokens=0, output_tokens=500_000, now=dec_ts
            )
            self.assertAlmostEqual(cost1, 5.0, places=4)
            self.assertFalse(tripped1)
            self.assertFalse(budget.is_exceeded(g_acc, now=dec_ts))

            # Spend another $4.60 via thinking + cached input -> $9.60 >= $9.50 -> TRIPS!
            cost2, tripped2 = budget.record_usage(
                g_acc,
                "gemini-2.5-pro",
                input_tokens=100_000,
                cached_tokens=100_000,
                output_tokens=200_000,
                thinking_tokens=260_000,
                now=dec_ts,
            )
            self.assertGreater(cost2, 4.5)
            self.assertTrue(tripped2)
            self.assertTrue(budget.is_exceeded(g_acc, now=dec_ts))
            self.assertTrue(health.is_disabled(g_acc, now=dec_ts))
            self.assertIn("预算已达上限", skip_reason(g_acc, [b_acc], set(), now=dec_ts))

            # Multimodal order_keys automatically excludes exceeded Google Pro key and keeps fallback
            ordered = health.order_keys(
                [
                    {"base_url": "https://generativelanguage.googleapis.com", "api_key": "demo-google-key"},
                    {"base_url": "https://www.bb-api.com", "api_key": "demo-bb-key"},
                ],
                now=dec_ts,
            )
            self.assertEqual([k["base_url"] for k in ordered], ["https://www.bb-api.com"])

            # Next month (2027-01) auto-resets to $0.00 -> Google Pro key is re-enabled!
            self.assertFalse(budget.is_exceeded(g_acc, now=jan_ts))
            self.assertFalse(health.is_disabled(g_acc, now=jan_ts))
            self.assertTrue(budget.summary_lines(now=dec_ts))
        finally:
            budget._config_path_override = old_cfg
            budget._ledger_path_override = old_led
            budget._cfg_cache = (None, {})
            budget._ledger_cache = (None, {})

    def test_background_only_excluded_from_main_chat(self):
        from kaju_basics import router as rmod

        p_chat = SimpleNamespace(provider_config={"id": "chat_p", "api_base": "https://a.invalid", "model": "m1"})
        p_bg = SimpleNamespace(provider_config={"id": "bg_p", "api_base": "https://b.invalid", "model": "m2"})
        ctx = SimpleNamespace(
            get_all_providers=lambda: [p_chat, p_bg],
            get_provider_by_id=lambda pid: {"chat_p": p_chat, "bg_p": p_bg}.get(pid),
            get_config=lambda: {"agent_runner": {"config": {"model": {"provider_id": "chat_p", "fallback_provider_ids": ["bg_p"]}}}},
        )
        r = Router(ctx, dict, Mock())
        fake_table = {
            "chat_p": {"quality": 8, "price": 1, "think": "high", "secs": 5, "enabled": True},
            "bg_p": {"quality": 9, "price": 0.2, "think": "high", "secs": 2, "enabled": True, "background_only": True},
        }
        with patch.object(rmod, "load_table", return_value=fake_table):
            chat_ids = [c["pid"] for c in r.candidates(text_ok=True, ids=None)]
            self.assertEqual(chat_ids, ["chat_p"])
            task_ids = r.order_task(["chat_p", "bg_p"], 30.0, want="high")
            self.assertIn("bg_p", task_ids)


if __name__ == "__main__":
    unittest.main()
