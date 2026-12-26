import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_memory_review import offline

offline()

import asyncio
import inspect
import json
import os
import tempfile
from test_memory_review import Body, fixture
from kaju_core.life.chat_search import LogQuery, search_rows
from kaju_core.life.mind import LifeMind
from kaju_core.memory.rater import read_log_lines
from kaju_life.main import KajuLife
from astrbot.api.event import AstrMessageEvent


rows = [dict(c="g1",u="1",n="甲",x="前文"),dict(c="p1",u="2",n="乙",x="秘密"),
        dict(c="g1",u="2",n="乙",x="原话.*"),dict(c="g1",u="3",n="乙",x="后文"),
        dict(c="g1",u="self",n="佳树",x="原话")]
result = search_rows(rows, LogQuery("g1",".*","2"))
assert result.hits == 1 and "秘密" not in result.text and "前文" in result.text and "后文" in result.text
assert search_rows(rows,LogQuery("g1","原话","乙")).status == "ambiguous"
assert search_rows(rows,LogQuery("p1","原话")).status == "empty"
assert search_rows(rows,LogQuery("g1","原话","佳树")).hits == 1
assert search_rows(rows,LogQuery("g1","原话")).text.count("前文") == 1
big = search_rows([dict(c="g1",x="x"*300)]*30,LogQuery("g1","x"))
assert big.status == "partial" and big.hits <= 8 and len(big.render()) <= 3000
assert "chat" not in inspect.signature(KajuLife.search_chat_log).parameters


async def test(folder):
    os.environ["STUB_DATA"] = folder
    life = LifeMind(Body())
    life._loop_task.cancel()
    ev = AstrMessageEvent(sender="1",group="1",text="甘蔗",name="甲")
    ev.message_obj.message_id = 42
    await life.log_incoming(ev)
    assert life.log_own("g1","甘蔗很好",delivery_id="id")
    assert life.log_own("g1","甘蔗很好",delivery_id="id")
    assert life.log_own("p1","甘蔗秘密")
    data = json.loads(await KajuLife.search_chat_log(life,ev,"甘蔗"))
    assert data["hits"] == 2 and "秘密" not in data["text"]
    path = Path(life.diary._dir)/"log"/(life._day_key()+".jsonl")
    first = read_log_lines(path)[0]
    assert first["mid"] == "42" and first["origin"] == "incoming" and not first["truncated"]
    with path.open("ab") as f:
        f.write(b'{"x":"tail","c":"g1","u":"2","t":"12:00"}')
    assert len(read_log_lines(path)) == 3 and len(life.diary._read_log(life._day_key())) == 3
    memory, _ = fixture(folder)
    memory.config["keepsake"] = {"max_calls_per_round":0}
    await memory.scan_logs(life._now().timestamp())
    assert memory._state["log_pos"][path.name] == 3
    with path.open("ab") as f:
        f.write(b"\n")
    await memory.scan_logs(life._now().timestamp())
    assert memory._state["log_pos"][path.name] == 4
    assert memory._state["pending"]["g1"][-1]["x"] == "tail"
    await memory.terminate()
    assert read_log_lines(path,3)[0]["x"] == "tail"
    assert (await life.search_chat_log_for("g1","tail")).status == "hit"
    await life.terminate()


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(test(folder))
print("chat search passed")
