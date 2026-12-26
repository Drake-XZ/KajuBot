"""Exercise the actual patch with a virtual clock and no provider I/O."""

import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

SETUP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SETUP))
from kaju_core.senses import health  # noqa: E402


def load_slot():
    diff = (SETUP / "patches/memorix-local.patch").read_text(encoding="utf8")
    part = diff.split("+async def _try_memory_slot", 1)[1].split("\n \n", 1)[0]
    body = "async def _try_memory_slot" + part.splitlines()[0] + "\n"
    for line in part.splitlines()[1:]:
        if not line.startswith("+"):
            break
        body += line[1:] + "\n"
    namespace = dict(asyncio=asyncio, Any=object, _memory_slot_ids=lambda ctx: ctx.ids)
    exec(body, namespace)
    return namespace["_try_memory_slot"]


class Bridge(unittest.TestCase):
    def exercise(self, results):
        clock = SimpleNamespace(now=0)
        clock.time = lambda: clock.now
        ctx = SimpleNamespace(ids=list("abcde"))
        ctx.get_provider_by_id = lambda pid: SimpleNamespace(
            provider_config={"api_base": pid, "model": "test"},
            get_current_key=lambda: "",
        )
        ctx.llm_generate = lambda **kw: kw["chat_provider_id"]
        calls = []

        async def wait(pid, timeout):
            calls.append((pid, timeout))
            result = results[len(calls) - 1]
            if result == "timeout":
                clock.now += timeout
                raise TimeoutError
            return SimpleNamespace(completion_text=result)

        record = Mock()
        with (
            patch.object(asyncio, "get_running_loop", return_value=clock),
            patch.object(asyncio, "wait_for", wait),
            patch.object(health, "cooled", lambda a: a.startswith("a#")),
            patch.object(health, "record", record),
        ):
            # No real awaits or sockets: the fake waiter resolves synchronously.
            with self.assertRaises(StopIteration) as done:
                load_slot()(ctx, "", 0, 1).send(None)
        return done.exception.value, calls, [x.args[2] for x in record.call_args_list]

    def test_deadline(self):
        self.assertEqual(
            self.exercise(["timeout"] * 3),
            ("", [("b", 25), ("c", 25), ("d", 10)], [False] * 3),
        )

    def test_cap(self):
        self.assertEqual(
            self.exercise([""] * 4),
            ("", [("b", 25), ("c", 25), ("d", 25)], [False] * 3),
        )

    def test_skip_and_success(self):
        self.assertEqual(
            self.exercise(["", "ok"]), ("ok", [("b", 25), ("c", 25)], [False, True])
        )


if __name__ == "__main__":
    unittest.main()
