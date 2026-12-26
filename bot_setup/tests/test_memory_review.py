"""Shared offline fixture. No loopback sockets or live plugin data."""
import asyncio
import os
import selectors
import sys
import tempfile
import threading
from pathlib import Path


def offline():
    sys.dont_write_bytecode = True
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "plugins"), str(root / "tests/stubs")]
    os.environ.pop("KAJU_DATA", None)
    if sys.platform == "win32":
        class LocalSelector(selectors.SelectSelector):
            def __init__(self):
                super().__init__()
                self.wake = threading.Event()

            def select(self, timeout=None):
                self.wake.wait(timeout)
                self.wake.clear()
                return []

        class OfflineLoop(asyncio.SelectorEventLoop):
            def __init__(self):
                super().__init__(LocalSelector())

            def _make_self_pipe(self):
                pass

            def _close_self_pipe(self):
                pass

            def _write_to_self(self):
                self._selector.wake.set()

        class Policy(asyncio.WindowsSelectorEventLoopPolicy):
            _loop_factory = OfflineLoop

        asyncio.set_event_loop_policy(Policy())


offline()

import json
import logging
import sqlite3
from contextlib import closing
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from kaju_core import parts
from kaju_core.memory.mind import MemoryMind, read_snapshot
from kaju_core.memory import review


class Body:
    log = logging.getLogger("offline")
    log.addHandler(logging.NullHandler())
    cid = "session-1"

    def settings(self):
        return {}

    async def group_name(self, event, gid):
        return "offline"

    async def conversation_id(self, umo):
        return self.cid

    def find(self, attr):
        return parts.find(attr)

    async def model_id(self, who):
        return "offline"


def create_db(mind, docs):
    path = Path(mind._mx_db())
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE paragraphs(hash,content,source,created_at,event_time_start,event_time_end,is_deleted);
        CREATE TABLE paragraph_relations(paragraph_hash,relation_hash);
    """)
    for h, text, source, at in docs:
        db.execute("INSERT INTO paragraphs VALUES(?,?,?,?,?,?,0)", (h, text, source, at, at-60, at))
        db.execute("INSERT INTO paragraph_relations VALUES(?,?)", (h, "f"*64))
    db.commit()
    db.close()
    return path


def fixture(folder):
    os.environ["STUB_DATA"] = folder
    mind = MemoryMind(Body(), {"first_delay_seconds": 9999, "fade": {"enable": False}})
    mx = SimpleNamespace(memory_service=SimpleNamespace(protect=AsyncMock(return_value={"success": True}),
                                                        reinforce=AsyncMock()),
                         admin_service=SimpleNamespace(delete_admin=AsyncMock()))
    mind._memorix = lambda: mx
    return mind, mx


async def test(folder):
    m, mx = fixture(folder)
    now = time.time()
    assert review.resolve_source_chat("chat_summary:12", ["g12", "p12"]) == ""
    assert review.resolve_source_chat("chat_summary:12", []) == ""
    assert review.resolve_source_chat("chat_summary:12", [{"c":"p12"}]) == "p12"
    assert not read_snapshot(m._mx_db()).ok
    path = create_db(m, [])
    assert read_snapshot(path).ok and not read_snapshot(path).docs
    docs = [(str(i), "资料", "chat_summary:g12", now - (10 if i < 8 else 1200)) for i in range(20)]
    with closing(sqlite3.connect(path)) as db, db:
        db.executemany("INSERT INTO paragraphs VALUES(?,?,?,?,?,?,0)",
                       [(h, x, c, t, t, t) for h,x,c,t in docs])
    assert await m.load_memorix()
    paras = m._state["paras"]
    calls = []

    async def rate(*args):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("batch failed")
        paras["14"]["uses"] = 2
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE paragraphs SET is_deleted=1 WHERE hash='15'")
            db.execute("UPDATE paragraphs SET content='changed' WHERE hash='16'")
        return json.dumps({"scores":[{"id":i,"g":3} for i in range(1,5)]})

    m._slot_ask = rate
    assert await m.rate_paragraphs(now) == 2
    assert paras["14"]["uses"] == 2 and paras["17"]["status"] == "rated"
    assert paras["15"]["g"] is None and paras["16"]["g"] is None and paras["18"]["g"] is None
    assert paras["0"]["eligible_at"] == docs[0][3]+900 and paras["0"]["status"] == "cooling"
    assert paras["8"]["retry_at"] > now and len(calls) == 2
    m._para_rels = {"14":["shared"], "17":["shared", "failed"]}
    protect = mx.memory_service.protect
    protect.side_effect = [{"success":True},{"success":False}]
    assert (await m.maintain(now))["protected"] == 1
    assert protect.await_count == 2 and "failed" not in paras["17"].get("rel_prot", {})
    assert paras["14"]["rel_prot"]["shared"] == now + 7*86400
    protect.side_effect = None
    m._para_rels["17"].extend(str(i) for i in range(100))
    await m.maintain(now+1)
    assert protect.await_count == 62
    assert sum(c.kwargs["query_or_hash"] == "shared" for c in protect.await_args_list) == 1
    m._mx_db = lambda: str(path.parent/"missing")
    assert (await m.tick(now))["snapshot_failed"] and protect.await_count == 62
    await m.terminate()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(test(folder))
    print("memory review passed")
