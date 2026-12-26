import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_memory_review import offline

offline()

import asyncio
import datetime as dt
import tempfile
from test_memory_review import fixture
from kaju_core.memory.review import classify_keepsake, keepsake_active
from astrbot.api.event import AstrMessageEvent

tz = dt.timezone(dt.timedelta(hours=8))
created = dt.datetime(2026,12,26,10,tzinfo=tz).timestamp()
for text, kind, ttl in [("明天10点提醒", "one_off", 48), ("12月28日10点提醒", "one_off", 72),
                        ("稍后帮我查", "one_off", 48), ("以后叫我甲", "durable", 0),
                        ("项目聚餐", "uncertain", 168)]:
    result = classify_keepsake(text, text, "g1", created, tz)
    assert result["kind"] == kind
    if ttl:
        result.update(g=3, uses=100)
        assert keepsake_active(result, created+ttl*3600-1)
        assert not keepsake_active(result, created+ttl*3600)
    else:
        assert result["expires_at"] is None


async def test(folder):
    m, _ = fixture(folder)
    for chat in ("g1","g2"):
        m._add_keepsake(chat, {"ts":created,"u":"7"}, 3, "稍后查蓝鲸", "稍后查蓝鲸")
    assert len(m._state["keepsakes"]) == 2
    ev = AstrMessageEvent(sender="7", group="1")
    assert not m.keepsakes_for(ev, created+172800)
    assert not m.keepsakes_for(AstrMessageEvent(sender="7"), created+1)
    d = dict(source="chat_summary:g1", content="蓝鲸", start=created, end=created)
    assert m._keepsake_gravity_near(d, created+172800) == 0
    assert m._keepsake_gravity_near(dict(d,content="宇宙飞船"), created+1) == 0
    m.config["keepsake"] = {"expiry":False}
    assert len(m.keepsakes_for(ev, created+172800)) == 1
    m.config["keepsake"]["expiry"] = True
    m.config["wave_1b"] = False
    assert len(m.keepsakes_for(ev, created+172800)) == 1 and not m._cfg("carry.enable", True)
    await m.terminate()


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(test(folder))
print("keepsake expiry passed")
