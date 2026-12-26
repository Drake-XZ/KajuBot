"""Offline infrastructure regression tests, also runnable with python -I."""

import asyncio
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kaju_core.infra import clock, embed, events, extract_json, store  # noqa: E402


class Basics(unittest.IsolatedAsyncioTestCase):
    async def test_storage(self):
        with tempfile.TemporaryDirectory() as folder:
            a, b = (Path(folder) / sub / "same.json" for sub in ("a", "b"))
            await asyncio.gather(*(store.write_json_async(a, {"i": i}) for i in range(40)))
            self.assertIn(store.read_json(a)["i"], range(40))
            with self.assertRaises(TypeError):
                store.write_json(a, object())
            self.assertFalse(list(a.parent.glob("*.tmp.*")))
            store.write_json(b, {})
            b.write_text('{"名字":1}', encoding="utf-8-sig")
            os.utime(b, ns=(a.stat().st_mtime_ns,) * 2)
            cache = store.JsonCache()
            self.assertIn("i", cache.read(a))
            self.assertEqual(cache.read(b), {"名字": 1})
            b.write_text("{")
            default = {"items": []}
            store.read_json(b, default)["items"].append(1)
            self.assertEqual(default["items"], [])
            b.unlink()
            self.assertIsNone(cache.read(b))
            await asyncio.gather(*(store.append_jsonl_async(b, [i, "字"]) for i in range(30)))
            self.assertEqual(
                sorted(map(json.loads, b.read_text(encoding="utf8").splitlines())), [[i, "字"] for i in range(30)]
            )

    def test_clock(self):
        tz = clock.get_tz("Missing/Zone")
        midnight = dt.datetime(2025, 1, 1, tzinfo=tz).timestamp()
        self.assertEqual(midnight % 86400, 16 * 3600)
        boundary = midnight + 5 * 3600
        for ts in [midnight - 1, midnight, boundary - 1]:
            self.assertEqual(clock.day_window(ts, tz=tz), ("2024-12-31", boundary - 86400, boundary))
        self.assertEqual(clock.life_day(boundary, tz=tz), "2025-01-01")

    def test_extract(self):
        self.assertEqual(extract_json('解释 ```json\n{"x":"}"}\n``` []'), {"x": "}"})
        self.assertEqual(extract_json("abc {bad} [2] [3]"), [2])
        self.assertEqual(extract_json('[] {"ok":1}', dict), {"ok": 1})
        self.assertIsNone(extract_json("no {bad"))


class Models(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.vector = [3, 4]
        self.fail = False
        self.delay = 0
        self.url = "http://mock.invalid"
        post = patch.object(aiohttp.ClientSession, "post", autospec=True, side_effect=self.handle)
        post.start()
        self.addCleanup(post.stop)
        self.ollama = embed.EmbedService("ollama", self.url, "bge-m3")
        self.addAsyncCleanup(self.ollama.close)
        with patch.dict(
            os.environ,
            KAJU_EMBED_BACKEND="infinity",
            KAJU_EMBED_URL=self.url,
            KAJU_EMBED_MODEL="",
            KAJU_RERANK_MODEL="",
        ):
            self.inf = embed.EmbedService()
        self.addAsyncCleanup(self.inf.close)

    def handle(self, session, url, *, json, timeout):
        path = url.removeprefix(self.url)
        self.calls.append((path, json, session))
        response = MagicMock()
        if path == "/api/embed":
            data = {"embeddings": [self.vector for _ in json["input"]]}
        elif path == "/v1/embeddings":
            data = {"data": [{"index": i, "embedding": self.vector} for i in reversed(range(len(json["input"])))]}
        elif path == "/rerank":
            if self.fail:
                response.raise_for_status.side_effect = aiohttp.ClientError()
            data = {"results": [{"index": i, "relevance_score": float(x)} for i, x in enumerate(json["documents"])]}
        else:
            raise AssertionError(path)

        async def payload():
            await asyncio.sleep(self.delay)
            return data

        response.json = payload
        context = MagicMock()
        context.__aenter__.return_value = response
        return context

    async def test_cache(self):
        event = SimpleNamespace(extra={})
        results = await asyncio.gather(*(self.ollama.embed_turn(event, " test ") for _ in range(10)))
        self.assertEqual(results, [[3, 4]] * 10)
        self.assertIn(events.TURN_EMBED_KEY, event.extra)
        self.assertEqual(await self.ollama.embed_one("test", normalize=True), [0.6, 0.8])
        self.ollama._cache.clear()
        self.assertEqual(await self.ollama.embed_turn(event, "test"), [3, 4])
        self.assertEqual(len(self.calls), 1)
        await self.ollama.embed_turn(event, "test", model="other")
        self.assertEqual(len(self.calls), 2)
        self.assertIs(self.calls[0][2], self.calls[1][2])
        self.assertEqual(self.calls[0][:2], ("/api/embed", {"input": ["test"], "model": "bge-m3"}))

    async def test_lru_and_expiry(self):
        self.ollama.maxsize = 2
        for text in ("a", "b", "a", "c", "b"):
            await self.ollama.embed_one(text)
        self.assertEqual([body["input"][0] for _, body, _ in self.calls], ["a", "b", "c", "b"])
        self.ollama.ttl = 0
        await self.ollama.embed_one("expires")
        await self.ollama.embed_one("expires")
        self.assertEqual(len(self.calls), 6)
        await self.ollama.close()
        self.assertTrue(self.calls[-1][2].closed)

    async def test_callers(self):
        from kaju_core.learn.mind import LearnMind
        from kaju_core.life.selffacts import SelfFacts
        from kaju_core.voice import replyer

        def defaults(key, default):
            return default

        event = {}
        with patch.object(embed, "_default", self.inf), embed.turn_scope(event):
            self.inf.ttl = 0
            self.assertEqual(await LearnMind._embed(SimpleNamespace(_cfg=defaults), ["hello"]), [[3, 4]])
            self.assertEqual(await SelfFacts._embed(SimpleNamespace(_c=defaults), ["hello"]), [[3, 4]])
            self.assertEqual(await replyer.embed("hello", embed.OLLAMA_URL), [3, 4])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][:2], ("/v1/embeddings", {"input": ["hello"], "model": "BAAI/bge-m3"}))

    async def test_invalid(self):
        for service in (self.inf, self.ollama):
            for self.vector in ([], [1, 2, 3, 4, float("nan")], [float("inf")], [False]):
                with self.assertRaises(ValueError):
                    await service.embed_one("x")

    async def test_rerank(self):
        docs = list(map(str, range(10)))
        result = await self.inf.rerank("q", docs, 3)
        self.assertEqual(result, [(9, 9.0), (8, 8.0), (7, 7.0)])
        self.assertFalse(result.degraded)
        self.assertEqual([len(data["documents"]) for _, data, _ in self.calls], [8, 2])
        self.assertEqual(self.calls[0][1]["model"], "BAAI/bge-reranker-v2-m3")
        self.fail = True
        for service in (self.inf, self.ollama):
            result = await service.rerank("q", docs, 2)
            self.assertTrue(result.degraded)
            self.assertEqual(result, [(0, 0.0), (1, 0.0)])
        self.fail = False
        self.delay = 0.05
        self.assertTrue((await self.inf.rerank("q", docs, timeout=0.01)).degraded)


if __name__ == "__main__":
    unittest.main()
