import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_memory_review import offline

offline()

import asyncio
import tempfile
import time
from test_memory_review import fixture, create_db
from kaju_core.memory.carry import CarryBuffer, CarryFrame, CarryRef, decide_carry
from kaju_core.memory.review import SessionKey
from astrbot.api.event import AstrMessageEvent
from astrbot.api.provider import ProviderRequest


key = SessionKey("umo","g1","cid")
frame = CarryFrame(key,"7",(CarryRef("a"*64),),10)
buf = CarryBuffer()
buf.add(frame)
assert buf.latest(key,489) and not buf.latest(key,490)
for i in range(257):
    buf.add(CarryFrame(SessionKey(str(i),"g1","c"),"7",(),10))
assert len(buf.frames) == 256


def follows(text, sender="7", session=key, **kw):
    return bool(decide_carry(frame, session=session, sender=sender, text=text, **kw).refs)


assert follows("谁说的？", others=12) and not follows("谁说的", others=13)
assert follows("你再想想是谁说的") and follows("记岔了吧，到底是谁说的")
assert follows("不是我说的，你再想想是谁说的", "8", quoted=True)
assert not follows("嗯") and not follows("真的假的") and not follows("张三说的是真的吗")
assert not follows("原话呢", "8") and follows("原话呢", "8", quoted=True)
assert not follows("原话呢", session=SessionKey("umo","p1","cid"))


async def test(folder):
    m, _ = fixture(folder)
    h, text = "a"*64, "女王大人说过喜欢泡芙"
    create_db(m, [(h,text,"chat_summary:g1",time.time()-2000)])
    assert await m.load_memorix()
    ev = AstrMessageEvent(sender="7",group="1",text="泡芙")
    await m.freeze_turn(ev)
    ev.set_extra("memory_weight_offered", [dict(id="p:"+h,text=text)])
    m.commit_carry(ev,time.monotonic()-120)
    ask = AstrMessageEvent(sender="7",group="1",text="谁说的？")
    await m.freeze_turn(ask)
    req = ProviderRequest()
    await m.carry_recall(ask,req)
    assert text in req.system_prompt and "p:"+h in ask.get_extra("memory_weight_no_credit")
    m._rare["女王大人"] = ["p:"+h]
    assert not m.credit_usage(ask, text)
    m._state["paras"][h] = dict(g=2,fade=1,frag="褪色片段")
    req = ProviderRequest()
    await m.carry_recall(ask,req)
    assert "褪色片段" in req.system_prompt and text not in req.system_prompt
    m._state["paras"][h]["status"] = "disputed"
    req = ProviderRequest()
    await m.carry_recall(ask,req)
    assert not req.system_prompt
    m._state["paras"][h].pop("status")
    m.commit_carry(ask,time.monotonic())
    await m.carry_recall(ask,req)
    assert not req.system_prompt
    await m.terminate()


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(test(folder))
print("memory carry passed")
