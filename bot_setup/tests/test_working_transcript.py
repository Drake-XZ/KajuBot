import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_memory_review import offline

offline()

import asyncio
import tempfile
from types import SimpleNamespace
from test_memory_review import Body
from kaju_core.memory.working import WorkingMemo, transcript_rows, trim_rows, build_transcript
from kaju_core.memory.review import SessionKey


async def test(folder):
    raw = [dict(u="1", n="甲", x="原话", q={"n":"乙", "u":"2", "x":"引用"}),
           dict(u="2", n="乙", x="不是我说的"), dict(x="身份不明")]
    msgs = [dict(role="assistant", tool_calls=[{}], content="计划"), dict(role="tool", content="中间结果"),
            dict(role="assistant", content="回复")]
    text, last = build_transcript(msgs, 6, rows=raw)
    assert last == "回复" and "甲(1)" in text and "乙(2)" in text and "未知(未知)" in text
    assert "未证实" in text and "计划" not in text and "中间" not in text
    assert build_transcript([dict(role="assistant", content="[SKIP]")], 6) == ("", "")
    rows = transcript_rows(msgs, rows=raw + [{"x":"闲聊"}]*28 + [{"x":"长"*5000}])
    kept = trim_rows(rows, max_rows=5, transcript_chars=160)
    assert rows[0] in kept and rows[1] in kept and rows[-1] in kept and rows[-2] not in kept
    body = Body()
    memo = WorkingMemo(body, lambda:{}, folder)
    key = SessionKey("u", "g1", body.cid)
    calls, lock = [], asyncio.Event()

    async def generate(pid, prompt, system, timeout):
        calls.append(prompt)
        await lock.wait()
        return "摘要"

    body.generate = generate

    def start(i):
        memo.on_done("u", SimpleNamespace(messages=msgs), key, str(i), f"回复{i}", rows=raw)

    start(1)
    await asyncio.sleep(0)
    start(2)
    start(3)
    raw[0]["x"] = "后台新增"
    lock.set()
    await memo._tasks["u"]
    assert len(calls) == 2 and "回复3" in calls[-1] and "后台新增" not in calls[-1]
    lock.clear()
    start(4)
    await asyncio.sleep(0)
    memo.invalidate_note("u", cid=key.cid, reason="correction")
    lock.set()
    await memo._tasks["u"]
    assert not memo._notes
    lock.clear()
    start(5)
    await asyncio.sleep(0)
    body.cid = "changed"
    lock.set()
    await memo._tasks["u"]
    assert not memo._notes
    await memo.close()


with tempfile.TemporaryDirectory() as folder:
    asyncio.run(test(folder))
print("working transcript passed")
