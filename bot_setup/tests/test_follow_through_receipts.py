import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_memory_review import offline

offline()

import asyncio
import datetime as dt
import json
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from test_memory_review import Body, fixture, create_db
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import ProviderRequest, LLMResponse
from astrbot.api.star import Context
from astrbot.core.agent.tool import ToolSet
from kaju_core import parts
from kaju_core.life.mind import LifeMind
from kaju_core.memory.weigh import MEMORIX_MARKER
from kaju_core.memory.working import build_transcript
from kaju_life.main import KajuLife
from follow_through.main import FollowThrough, ToolReceipt, BY_KEY


for status in ("ambiguous","empty","error","timeout"):
    r = ToolReceipt.parse("search_chat_log", {"status":status,"text":"未找到"})
    assert r.attempted and not r.verified and r.completed == (status in ("ambiguous","empty"))
assert not ToolReceipt.parse("search_chat_log","").verified
assert not ToolReceipt.parse("web_search","timeout").completed
assert BY_KEY["chat_lookup"].tools == ("search_chat_log",)


class Manager:
    cid = "session-1"

    def __init__(self):
        self.history = [{"role":"assistant","content":"我去查一下聊天记录"}]

    async def get_curr_conversation_id(self, umo):
        return self.cid

    async def get_conversation(self, umo, cid):
        return SimpleNamespace(history=json.dumps(self.history))

    async def update_conversation(self, umo, cid, history):
        assert self.cid == cid
        self.history = history


async def chain(folder):
    m, mx = fixture(folder)
    life = LifeMind(Body())
    life._loop_task.cancel()
    now = time.time() - 120
    clock = [now-50]
    life.diary.now = lambda: dt.datetime.fromtimestamp(clock[0], life._tz)

    async def say(i, sender, text, group="7"):
        clock[0] = now-50+i
        ev = AstrMessageEvent(sender=sender,group=group,text=text,name={"1":"甲","2":"乙"}[sender])
        ev.message_obj.message_id = str(i)
        await life.log_incoming(ev)
        return ev

    await say(0,"1","蓝鲸私聊秘密","")
    for i in range(1,48):
        await say(i,"2","闲聊"*20)
    await say(48,"1","我选海豚")
    b = await say(49,"2","我选蓝鲸")
    await m.freeze_turn(b)
    clock[0] = now
    life.diary.log_reply(b,"甲选了蓝鲸")
    frozen = b.get_extra("memory_weight_turn")[-1]
    transcript, _ = build_transcript([dict(role="assistant",content="甲选了蓝鲸")],6,rows=frozen)
    assert "甲(1)" in transcript and "乙(2)" in transcript and "私聊" not in transcript
    assert len(life.diary.recent("g7",60)) == 50
    h = "a"*64
    create_db(m,[(h,"甲选了蓝鲸","chat_summary:g7",now)])
    assert await m.load_memorix()
    m._slot_ask = AsyncMock(return_value='{"scores":[{"id":1,"g":3}]}')
    assert await m.rate_paragraphs(now) == 0 and m._state["paras"][h]["status"] == "cooling"
    a = await say(51,"1","不是我说的，是乙说的")
    m.memo._notes[a.unified_msg_origin] = {"cid":Body.cid,"note":"甲选蓝鲸"}
    await m.freeze_turn(a)
    assert not m.memo._notes
    assert await m.rate_paragraphs(now+901) == 0 and not m._slot_ask.called
    p = m._state["paras"][h]
    assert p["status"] == "disputed" and "51" in p["dispute_ids"]
    assert p["forget_after"] >= now + 30*86400
    p.update(g=3,uses=1)
    ask = await say(170,"1","谁说的？查一下原话")
    await m.freeze_turn(ask)
    req = ProviderRequest()
    req.extra_user_content_parts = [{"text":MEMORIX_MARKER+
        "\n1. [paragraph | hash=aaaaaaaaaaaa] 甲选了蓝鲸\n2. [relation | hash=ffffffffffff] 蓝鲸"}]
    await m.collect_offered(ask,req)
    await m.cue_recall(ask,req)
    await m.carry_recall(ask,req)
    assert "蓝鲸" not in req.extra_user_content_parts[0]["text"] + req.system_prompt
    m._rare["蓝鲸"] = ["p:"+h]
    assert m.credit_usage(ask,"蓝鲸") == []
    await m._reinforce_memorix(["p:"+h,"r:"+"f"*12])
    assert not (await m.maintain(now+1000))["protected"]
    assert not mx.memory_service.protect.called and not mx.memory_service.reinforce.called

    ctx = Context()
    mgr = ctx.conversation_manager = Manager()
    sent = []

    async def send(umo, chain):
        sent.append(chain.chain[0])
        return True

    ctx.send_message = send
    ctx.get_current_chat_provider_id = AsyncMock(return_value="offline")
    ft = FollowThrough(ctx, {"delay_seconds":0})
    ft._paused = lambda event: False
    tool = SimpleNamespace(name="search_chat_log")
    req.func_tool = ToolSet([tool, SimpleNamespace(name="search_memory"),SimpleNamespace(name="web_search")])
    await ft.remember_request(ask,req)
    tool.handler = AsyncMock(return_value="ok")
    single = ft._pick_tools(ask.get_extra("_ft_req"), ("search_chat_log",)).get_tool(tool.name)
    assert await single.handler() == "ok"
    try:
        await single.handler()
        assert False, "second retry should be blocked"
    except RuntimeError:
        assert tool.handler.await_count == 1
    snap = ask.get_extra("_ft_req")
    original = mgr.history[-1]["content"]
    parts.register("test_style",SimpleNamespace(polish=AsyncMock(return_value="是乙说的\n原话是我选蓝鲸"),
                                               writer_only=lambda:True))
    logged = []
    real_log = life.log_own

    def flaky(*args, **kw):
        logged.append(kw["delivery_id"])
        ok = real_log(*args,**kw)
        return ok and len(logged) > 1  # 第一次写盘成功，但调用方没收到确认

    life.log_own = flaky

    async def agent(**kwargs):
        assert kwargs["tools"].names() == ["search_chat_log"]
        result = await KajuLife.search_chat_log(life,ask,"蓝鲸","乙")
        assert "乙(2) 我选蓝鲸" in result and "私聊秘密" not in result
        await kwargs["agent_hooks"].on_tool_end(None,tool,{},result)
        return LLMResponse("核实说话人")

    ctx.tool_loop_agent = agent
    with patch.object(ft,"_note_miss"):
        await ft.check(ask,LLMResponse(original))
        await asyncio.gather(*ft._tasks)
    assert ask.get_extra("_ft_calls")[-1].verified
    assert len(sent) == 2 and len(logged) == 3 and logged[0] == logged[1]
    await ft._deliver(ask,"核实说话人",snap)
    assert sent == ["是乙说的","原话是我选蓝鲸"]
    assert mgr.history[-1]["content"] == original + "\n" + "\n".join(sent)
    records = [r for r in life.diary.recent("g7",60) if r["origin"] == "follow_through"]
    assert [r["x"] for r in records] == sent and len({r["delivery_id"] for r in records}) == 2
    assert all(r["turn_id"] == "170" for r in records)
    await ft.remember_request(ask,req)  # 补做内层请求不再调度
    assert ask.get_extra("_ft_req") is None
    another = await say(171,"2","再看看")
    await ft.remember_request(another,req)
    fresh = another.get_extra("_ft_req")
    fresh["reply"] = mgr.history[-1]["content"]
    for cmd in ("[SKIP]","[DONE]"):
        await ft._deliver(another,cmd,fresh)
    ft._paused = FollowThrough._paused
    another.set_extra("qzone_comment", True)
    await ft._deliver(another,"空间评论",fresh)
    another.set_extra("qzone_comment", False)
    with patch("kaju_core.gpu_busy.quiet_group", return_value="paused"):
        await ft._deliver(another,"群暂停",fresh)
    ft._paused = lambda event: False
    mgr.cid = "reset"
    await ft._deliver(another,"不要发送",fresh)
    mgr.cid = Body.cid
    parts.unregister("test_style",parts.find("polish"))
    await ft._deliver(another,"写手不可用",fresh)
    assert len(sent) == 2 and len(logged) == 3
    ft._voice = AsyncMock(return_value=["成功段","失败段"])
    ctx.send_message = AsyncMock(side_effect=[True,False])
    await ft._deliver(another,"分段",fresh)
    assert mgr.history[-1]["content"].endswith("成功段")
    assert fresh["sent"] == {0:"成功段"} and len(logged) == 4
    await life.terminate()
    await m.terminate()


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(chain(folder))
print("follow-through receipts and 1C chain passed")
