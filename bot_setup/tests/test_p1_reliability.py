"""P1-C execution reliability tests for follow_through ledger and kaju_heart inner-voice durability."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

HERE = Path(__file__).resolve().parent
SETUP = HERE.parent
for _p in (SETUP, SETUP / "plugins", HERE / "stubs"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

os.environ.setdefault("KAJU_OWNER_QQ", "111111111")

from astrbot.api.event import AstrMessageEvent  # noqa: E402
from astrbot.api.provider import LLMResponse, ProviderRequest  # noqa: E402
from astrbot.api.star import Context  # noqa: E402
from astrbot.core.agent.tool import ToolSet  # noqa: E402
from follow_through.main import (  # noqa: E402
    BY_KEY,
    FollowThrough,
    UncertainExecutionError,
    is_side_effect_tool,
)
from kaju_core import parts  # noqa: E402
from kaju_core.actions.ledger import (  # noqa: E402
    STATUS_FAILED_CLEAN,
    STATUS_SKIPPED,
    STATUS_SUCCEEDED,
    STATUS_SUPERSEDED,
    STATUS_UNCERTAIN_TIMEOUT,
    FollowThroughLedger,
    make_job_id,
)
from kaju_heart.main import KajuHeart  # noqa: E402

OWNER = "111111111"


class _ConvMgr:
    def __init__(self, cid="cid-1"):
        self.cid = cid
        self.history = [{"role": "assistant", "content": "这就去发说说"}]

    async def get_curr_conversation_id(self, umo):
        return self.cid

    async def get_conversation(self, umo, cid):
        return SimpleNamespace(history=json.dumps(self.history, ensure_ascii=False))

    async def update_conversation(self, umo, cid, history):
        self.history = history


class _RouterStub:
    def __init__(self, pids):
        self.pids = list(pids)

    def on(self):
        return True

    def order(self, want):
        return [{"pid": p} for p in self.pids]


class TestFollowThroughLedgerAndSafety(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {"STUB_DATA": str(self.tmp), "KAJU_OWNER_QQ": OWNER})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_action_side_effect_classification(self):
        self.assertFalse(BY_KEY["chat_lookup"].side_effect)
        self.assertFalse(BY_KEY["search"].side_effect)
        for key in ("qzone", "meme", "address", "remind", "remember", "group_send"):
            self.assertTrue(BY_KEY[key].side_effect, key)
        self.assertFalse(is_side_effect_tool("web_search"))
        self.assertFalse(is_side_effect_tool("search_chat_log"))
        self.assertFalse(is_side_effect_tool("search_memes"))
        self.assertTrue(is_side_effect_tool("post_qzone"))
        self.assertTrue(is_side_effect_tool("send_group_message"))
        self.assertTrue(is_side_effect_tool("future_task"))
        self.assertTrue(is_side_effect_tool("save_meme"))
        self.assertTrue(is_side_effect_tool("set_address"))
        self.assertTrue(is_side_effect_tool("ingest_text"))

    def test_ledger_idempotency_and_crash_reconciliation(self):
        path = self.tmp / "jobs.json"
        ledger = FollowThroughLedger(path)
        jid_se = make_job_id("follow_up", "g1", "turn-1", ["qzone"])
        jid_ro = make_job_id("follow_up", "g1", "turn-2", ["search"])
        self.assertTrue(ledger.claim(jid_se, kind="follow_up", chat="g1", turn_id="turn-1",
                                     actions=["qzone"], has_side_effect=True, now=100))
        self.assertFalse(ledger.claim(jid_se, kind="follow_up", chat="g1", turn_id="turn-1",
                                      actions=["qzone"], has_side_effect=True, now=101))
        self.assertTrue(ledger.claim(jid_ro, kind="follow_up", chat="g1", turn_id="turn-2",
                                     actions=["search"], has_side_effect=False, now=102))

        # A passive reader must not rewrite live jobs. Only the executor recovers after restart.
        before = path.read_bytes()
        self.assertFalse(FollowThroughLedger(path).reconciled)
        self.assertEqual(path.read_bytes(), before)
        restarted = FollowThroughLedger.for_process(path)
        self.assertEqual(set(restarted.reconciled), {jid_se, jid_ro})
        self.assertEqual(restarted.get(jid_se)["status"], STATUS_UNCERTAIN_TIMEOUT)
        self.assertEqual(restarted.get(jid_ro)["status"], STATUS_FAILED_CLEAN)
        # Side-effect uncertain job remains blocked after restart; clean read-only failure can be re-claimed
        self.assertFalse(restarted.claim(jid_se, kind="follow_up", chat="g1", turn_id="turn-1",
                                         actions=["qzone"], has_side_effect=True, now=200))
        self.assertTrue(restarted.claim(jid_ro, kind="follow_up", chat="g1", turn_id="turn-2",
                                        actions=["search"], has_side_effect=False, now=200))

    async def test_reload_preserves_inflight_executor(self):
        first, _, path = await self._make_ft(["p1"], agent_fn=AsyncMock())
        args = dict(kind="follow_up", chat="g1", actions=["qzone"], has_side_effect=True)
        self.assertTrue(first.ledger.claim("live", **args))
        before = path.read_bytes()
        second, _, _ = await self._make_ft(["p1"], agent_fn=AsyncMock())
        self.assertIs(first.ledger, second.ledger)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(second.ledger.claim("live", **args))
        first.ledger.finish("live", STATUS_SUCCEEDED)
        self.assertEqual(second.ledger.get("live")["status"], STATUS_SUCCEEDED)

    async def _make_ft(self, pids, *, agent_fn, style_text="好啦"):
        ctx = Context()
        ctx.conversation_manager = _ConvMgr()
        ctx.stars = [SimpleNamespace(star_cls=SimpleNamespace(_router=_RouterStub(pids)))]
        ctx.get_current_chat_provider_id = AsyncMock(return_value=pids[0])
        ctx.tool_loop_agent = agent_fn
        sent = []

        async def send_message(umo, chain):
            sent.append(chain.chain[0] if getattr(chain, "chain", None) else str(chain))
            return True

        ctx.send_message = send_message
        style = SimpleNamespace(polish=AsyncMock(return_value=style_text), writer_only=lambda: True)
        parts.register("test_p1c_style", style)
        self.addCleanup(parts.unregister, "test_p1c_style", style)
        ledger_path = self.tmp / "follow_through_jobs.json"
        ft = FollowThrough(ctx, {
            "delay_seconds": 0,
            "cooldown_seconds": 0,
            "attempt_seconds": 0.15,
            "timeout_seconds": 30,
            "ledger_path": str(ledger_path),
        })
        ft._paused = lambda ev: False
        return ft, sent, ledger_path

    async def test_readonly_timeout_falls_back_and_reports_clean_failure(self):
        tried = []
        search_tool = SimpleNamespace(name="web_search")

        async def slow_search(**kw):
            tried.append(kw["chat_provider_id"])
            await kw["agent_hooks"].on_tool_start(None, search_tool, {"q": "test"})
            await kw["agent_hooks"].on_tool_end(None, search_tool, {"q": "test"}, "timeout")
            await asyncio.sleep(2)

        ft, sent, ledger_path = await self._make_ft(["p1", "p2"], agent_fn=slow_search, style_text="这次没查到")
        ev = AstrMessageEvent(sender=OWNER, group="777", text="帮我查查天气")
        ev.message_obj.message_id = "msg-ro-1"
        req = ProviderRequest(system_prompt="sys")
        req.func_tool = ToolSet([search_tool])
        await ft.remember_request(ev, req)
        await ft.check(ev, LLMResponse("佳树马上去查一下"))
        await asyncio.gather(*ft._tasks)

        self.assertEqual(tried, ["p1", "p2"])
        self.assertEqual(sent, ["这次没查到"])
        reloaded = FollowThroughLedger(ledger_path)
        jid = make_job_id("follow_up", "g777", "msg-ro-1", ["search"])
        rec = reloaded.get(jid)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], STATUS_FAILED_CLEAN)
        self.assertFalse(rec["has_side_effect"])

    async def test_side_effect_receipt_timeout_stops_fallback_and_never_claims_failure(self):
        for action_tool, user_text, reply_text in (
            ("post_qzone", "帮我发一条说说", "佳树马上去发说说"),
            ("send_group_message", "去群里回复一下大家", "佳树这就去群里回大家"),
            ("future_task", "明天八点提醒我", "明天八点佳树提醒你"),
        ):
            with self.subTest(tool=action_tool):
                tried = []
                tool = SimpleNamespace(name=action_tool)

                async def side_effect_then_timeout(**kw):
                    tried.append(kw["chat_provider_id"])
                    await kw["agent_hooks"].on_tool_start(None, tool, {})
                    await kw["agent_hooks"].on_tool_end(None, tool, {}, '{"ok": true, "id": "ok1"}')
                    await asyncio.sleep(2)

                ft, sent, ledger_path = await self._make_ft(
                    ["p1", "p2"], agent_fn=side_effect_then_timeout, style_text="没做成"
                )
                ev = AstrMessageEvent(sender=OWNER, group="888", text=user_text)
                ev.message_obj.message_id = f"msg-{action_tool}"
                req = ProviderRequest(system_prompt="sys")
                req.func_tool = ToolSet([tool])
                await ft.remember_request(ev, req)
                await ft.check(ev, LLMResponse(reply_text))
                await asyncio.gather(*ft._tasks)

                self.assertEqual(tried, ["p1"])
                self.assertEqual(sent, [])
                reloaded = FollowThroughLedger(ledger_path)
                rec = reloaded.recent(1)[-1]
                self.assertEqual(rec["status"], STATUS_UNCERTAIN_TIMEOUT)
                self.assertTrue(rec["has_side_effect"])
                self.assertFalse(rec["delivered"])
                self.assertEqual([r["name"] for r in rec["receipts"]], [action_tool])

    async def test_side_effect_in_flight_timeout_before_receipt_still_stops_fallback(self):
        tried = []
        tool = SimpleNamespace(name="post_qzone")

        async def hang_inside_tool(**kw):
            tried.append(kw["chat_provider_id"])
            await kw["agent_hooks"].on_tool_start(None, tool, {})
            await asyncio.sleep(2)

        ft, sent, _ = await self._make_ft(["p1", "p2"], agent_fn=hang_inside_tool, style_text="没做成")
        ev = AstrMessageEvent(sender=OWNER, group="889", text="发说说")
        ev.message_obj.message_id = "msg-inflight"
        req = ProviderRequest(system_prompt="sys")
        req.func_tool = ToolSet([tool])
        await ft.remember_request(ev, req)
        with self.assertRaises(UncertainExecutionError):
            await ft._run_agent(ev, ev.get_extra("_ft_req"), "这就去发说说", "补做", req.func_tool)
        self.assertEqual(tried, ["p1"])
        self.assertEqual(sent, [])

    async def test_duplicate_trigger_and_restart_blocked_by_ledger(self):
        calls = 0
        tool = SimpleNamespace(name="post_qzone")

        async def ok_agent(**kw):
            nonlocal calls
            calls += 1
            await kw["agent_hooks"].on_tool_start(None, tool, {})
            await kw["agent_hooks"].on_tool_end(None, tool, {}, "已发布")
            return LLMResponse("说说发好啦")

        ft, sent, ledger_path = await self._make_ft(["p1"], agent_fn=ok_agent, style_text="说说发好啦")
        ev = AstrMessageEvent(sender=OWNER, group="901", text="发条说说")
        ev.message_obj.message_id = "same-turn-id"
        req = ProviderRequest(system_prompt="sys")
        req.func_tool = ToolSet([tool])
        await ft.remember_request(ev, req)
        await ft.check(ev, LLMResponse("这就去发说说"))
        await asyncio.gather(*ft._tasks)
        self.assertEqual(calls, 1)
        self.assertEqual(sent, ["说说发好啦"])

        # Same turn triggered again after restart -> blocked by persisted succeeded record
        ft2, sent2, _ = await self._make_ft(["p1"], agent_fn=ok_agent, style_text="说说发好啦")
        self.assertEqual(ft2.ledger.path, ledger_path)
        ev2 = AstrMessageEvent(sender=OWNER, group="901", text="发条说说")
        ev2.message_obj.message_id = "same-turn-id"
        await ft2.remember_request(ev2, req)
        await ft2.check(ev2, LLMResponse("这就去发说说"))
        await asyncio.gather(*ft2._tasks)
        self.assertEqual(calls, 1)
        self.assertEqual(sent2, [])
        jid = make_job_id("follow_up", "g901", "same-turn-id", ["qzone"])
        self.assertEqual(ft2.ledger.get(jid)["status"], STATUS_SUCCEEDED)
        self.assertTrue(ft2.ledger.get(jid)["delivered"])

    async def test_superseded_and_skipped_statuses(self):
        tool = SimpleNamespace(name="web_search")

        async def skip_agent(**kw):
            return LLMResponse("[SKIP]")

        ft, sent, _ = await self._make_ft(["p1"], agent_fn=skip_agent)
        ev = AstrMessageEvent(sender=OWNER, group="902", text="查一下")
        ev.message_obj.message_id = "turn-skip"
        req = ProviderRequest(system_prompt="sys")
        req.func_tool = ToolSet([tool])
        await ft.remember_request(ev, req)
        await ft.check(ev, LLMResponse("这就去查一下"))
        await asyncio.gather(*ft._tasks)
        jid_skip = make_job_id("follow_up", "g902", "turn-skip", ["search"])
        self.assertEqual(ft.ledger.get(jid_skip)["status"], STATUS_SKIPPED)
        self.assertEqual(sent, [])

        # Superseded when conversation switches before delivery
        ev2 = AstrMessageEvent(sender=OWNER, group="902", text="再查一下")
        ev2.message_obj.message_id = "turn-sup"
        await ft.remember_request(ev2, req)
        snap = ev2.get_extra("_ft_req")
        ft.context.conversation_manager.cid = "cid-new"
        await ft._follow_up(ev2, snap, "这就去查一下", [BY_KEY["search"]])
        jid_sup = make_job_id("follow_up", "g902", "turn-sup", ["search"])
        self.assertEqual(ft.ledger.get(jid_sup)["status"], STATUS_SUPERSEDED)


class _FakeProvider:
    provider_config = {"id": "fake"}


class _FakeMemorix:
    def __init__(self, handler):
        self.ingest_service = SimpleNamespace(ingest_summary=handler)

    def _resolve_scope(self, event):
        return "aiocqhttp"


def _memorix_star(mx):
    return type("Meta", (), {"name": "astrbot_plugin_memorix", "star_cls": mx})()


class TestKajuHeartReliability(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._env = patch.dict(os.environ, {"STUB_DATA": str(self.tmp), "KAJU_OWNER_QQ": OWNER})
        self._env.start()
        self.addCleanup(self._env.stop)

    def _make_heart(self, answer_fn, mx=None):
        ctx = Context()
        ctx.providers = {"fake": _FakeProvider()}
        if mx is not None:
            ctx.stars = [_memorix_star(mx)]

        async def llm_generate(chat_provider_id, prompt, system_prompt):
            return LLMResponse(answer_fn(prompt))

        ctx.llm_generate = llm_generate
        heart = KajuHeart(ctx, {})
        self.addAsyncCleanup(heart.terminate)
        return heart, ctx

    def _seed_turn(self, heart, chat="p" + OWNER, t=1000.0):
        heart._state["inner"][chat] = {
            "umo": f"aiocqhttp:FriendMessage:{OWNER}",
            "group": "",
            "session": OWNER,
            "scope": "aiocqhttp",
            "turns": [{
                "t": t,
                "hm": "20:00",
                "who": OWNER,
                "name": "晴川",
                "said": "今天过得怎么样",
                "reply": "佳树今天很开心",
                "think": "he cares about me",
                "emo": "开心",
                "i": 2,
                "cause": "兄长大人关心佳树",
            }],
        }

    async def test_inner_failed_queue_preserves_turns_and_requeues(self):
        state = {"resp": "不是JSON"}
        calls = []

        async def ok_ingest(**kw):
            calls.append(kw)
            return {"stored_ids": ["hash_requeued_1"]}

        heart, _ = self._make_heart(lambda p: state["resp"], _FakeMemorix(ok_ingest))
        self._seed_turn(heart, t=1000.0)
        for _ in range(3):
            out = await heart.write_inner(now=2000.0)
            self.assertEqual(out, [])

        # Active queue is cleared (no head-of-line blocking), but turns are preserved in inner_failed
        self.assertNotIn("p" + OWNER, heart._state["inner"])
        self.assertEqual(len(heart._state["inner_failed"]), 1)
        failed = heart._state["inner_failed"][0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["fails"], 3)
        self.assertEqual(len(failed["turns"]), 1)
        self.assertEqual(failed["turns"][0]["said"], "今天过得怎么样")

        # Persisted on disk and survives reload
        reloaded_state = json.loads(Path(heart._path).read_text(encoding="utf-8"))
        self.assertEqual(len(reloaded_state["inner_failed"]), 1)

        # Requeue and succeed once model recovers
        moved = heart.requeue_failed_inner()
        self.assertEqual(moved, 1)
        self.assertEqual(heart._state["inner_failed"], [])
        self.assertIn("p" + OWNER, heart._state["inner"])
        state["resp"] = '{"skip": false, "about": "他关心我", "voice": "被问候的时候心里暖暖的。"}'
        out = await heart.write_inner(now=3000.0)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["hash"], "hash_requeued_1")
        self.assertEqual(out[0]["ingest_status"], "stored")
        self.assertEqual(len(calls), 1)

    async def test_ingest_status_separation_and_retry_recovery(self):
        valid_inner = '{"skip": false, "about": "聊近况", "voice": "今晚聊得很安心。"}'
        mode = {"kind": "stored"}
        attempts = 0

        async def ingest(**kw):
            nonlocal attempts
            attempts += 1
            k = mode["kind"]
            if k == "stored":
                return {"stored_ids": [f"h_{attempts}"]}
            if k == "filtered":
                return {"stored_ids": [], "filtered": True, "detail": "chat_filtered"}
            if k == "duplicate":
                return {"stored_ids": [], "duplicate": True, "existing_id": "dup_99", "detail": "already exists"}
            if k == "empty":
                return {"stored_ids": []}
            if k == "raise":
                raise RuntimeError("db busy")
            return {}

        heart, _ = self._make_heart(lambda p: valid_inner, _FakeMemorix(ingest))

        # 1) stored
        mode["kind"] = "stored"
        self._seed_turn(heart, t=1000.0)
        out = await heart.write_inner(now=2000.0)
        self.assertEqual(out[0]["ingest_status"], "stored")
        self.assertEqual(out[0]["hash"], "h_1")
        self.assertNotIn("tries", out[0])

        # 2) filtered -> terminal "-", never retried
        mode["kind"] = "filtered"
        self._seed_turn(heart, t=3000.0)
        out = await heart.write_inner(now=4000.0)
        self.assertEqual(out[0]["ingest_status"], "filtered")
        self.assertEqual(out[0]["hash"], "-")
        self.assertNotIn("tries", out[0])

        # 3) duplicate -> terminal, never retried
        mode["kind"] = "duplicate"
        self._seed_turn(heart, t=5000.0)
        out = await heart.write_inner(now=6000.0)
        self.assertEqual(out[0]["ingest_status"], "duplicate")
        self.assertEqual(out[0]["hash"], "dup_99")
        self.assertNotIn("tries", out[0])

        # 4) empty stored_ids -> transient_error -> pending_retry (NOT "-")
        mode["kind"] = "empty"
        self._seed_turn(heart, t=7000.0)
        out = await heart.write_inner(now=8000.0)
        e_empty = out[0]
        self.assertEqual(e_empty["ingest_status"], "pending_retry")
        self.assertEqual(e_empty["hash"], "")
        self.assertEqual(e_empty["tries"], 1)
        self.assertGreater(e_empty["next_retry_at"], 8000.0)

        # Before backoff expires -> NOT retried yet
        before = attempts
        await heart._retry_pending(now=8100.0)
        self.assertEqual(attempts, before)

        # After backoff expires and backend recovers -> stored! (filtered & duplicate untouched)
        mode["kind"] = "stored"
        await heart._retry_pending(now=8400.0)
        self.assertEqual(attempts, before + 1)
        self.assertEqual(e_empty["ingest_status"], "stored")
        self.assertTrue(e_empty["hash"].startswith("h_"))
        self.assertNotIn("tries", e_empty)

        # 5) repeated exceptions -> backoff until failed_ingest -> manual retry_failed_ingests recovers
        mode["kind"] = "raise"
        self._seed_turn(heart, t=10000.0)
        out = await heart.write_inner(now=11000.0)
        e_err = out[0]
        self.assertEqual(e_err["ingest_status"], "pending_retry")
        self.assertEqual(e_err["hash"], "")
        self.assertIn("db busy", e_err["last_error"])

        t = 11000.0
        for _ in range(4):
            t += 20000.0
            await heart._retry_pending(now=t)
        self.assertEqual(e_err["ingest_status"], "failed_ingest")
        self.assertEqual(e_err["hash"], "")
        self.assertEqual(e_err["tries"], 5)

        # Automatic retry skips failed_ingest
        before = attempts
        await heart._retry_pending(now=t + 50000.0)
        self.assertEqual(attempts, before)

        # Manual replay recovers failed_ingest
        mode["kind"] = "stored"
        recovered = await heart.retry_failed_ingests(now=t + 60000.0)
        self.assertEqual(recovered, 1)
        self.assertEqual(e_err["ingest_status"], "stored")
        self.assertTrue(e_err["hash"].startswith("h_"))

    async def test_legacy_inner_log_without_ingest_status_still_retries(self):
        async def ok_ingest(**kw):
            return {"stored_ids": ["legacy_hash"]}

        heart, _ = self._make_heart(lambda p: '{"skip": true}', _FakeMemorix(ok_ingest))
        heart._state["inner_log"] = [
            {"t": 100.0, "chat": "p" + OWNER, "t0": 90.0, "t1": 95.0, "n": 1, "text": "旧记录",
             "hash": "", "tries": 1, "umo": "", "group": "", "session": OWNER, "scope": "aiocqhttp",
             "people": [OWNER], "names": ["兄长大人"]},
            {"t": 100.0, "chat": "p" + OWNER, "t0": 80.0, "t1": 85.0, "n": 1, "text": "旧过滤",
             "hash": "-", "umo": "", "group": "", "session": OWNER, "scope": "aiocqhttp",
             "people": [OWNER], "names": ["兄长大人"]},
        ]
        await heart._retry_pending(now=200.0)
        self.assertEqual(heart._state["inner_log"][0]["hash"], "legacy_hash")
        self.assertEqual(heart._state["inner_log"][0]["ingest_status"], "stored")
        self.assertEqual(heart._state["inner_log"][1]["hash"], "-")


if __name__ == "__main__":
    unittest.main()
