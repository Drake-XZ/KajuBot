"""Shared local embeddings. A degraded ranking retains original order and has degraded=True."""

import asyncio
import math
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import aiohttp

from .events import TURN_EMBED_KEY, get_extra, set_extra

OLLAMA_URL = "http://127.0.0.1:11435"
OLLAMA_MODEL = "bge-m3"
Key = tuple[str, str, str, str]
Vector = tuple[float, ...]
_turn: ContextVar[Any] = ContextVar("embed_turn", default=None)


@contextmanager
def turn_scope(event: Any) -> Iterator[None]:
    token = _turn.set(event)
    try:
        yield
    finally:
        _turn.reset(token)


class Ranking(list[tuple[int, float]]):
    degraded: bool = False


def _vector(values: Any) -> Vector:
    if (
        not isinstance(values, list)
        or not values
        or not all(type(x) in (int, float) and math.isfinite(x) for x in values)
    ):
        raise ValueError("invalid embedding")
    return tuple(map(float, values))


def _output(vector: Vector, normalize: bool) -> list[float]:
    if normalize:
        norm = math.hypot(*vector)
        if not norm or not math.isfinite(norm):
            raise ValueError("invalid L2 norm")
        return [x / norm for x in vector]
    return list(vector)


class EmbedService:
    def __init__(
        self,
        backend: str | None = None,
        url: str | None = None,
        model: str | None = None,
        rerank_model: str | None = None,
        *,
        batch_size: int = 8,
        normalize: bool = False,
        ttl: float = 15,
        maxsize: int = 128,
    ) -> None:
        self.backend = (backend or os.getenv("KAJU_EMBED_BACKEND") or "infinity").lower()
        if self.backend not in ("ollama", "infinity") or batch_size < 1 or maxsize < 0:
            raise ValueError("invalid embedding configuration")
        infinity = self.backend == "infinity"
        base = url or os.getenv("KAJU_EMBED_URL") or ("http://127.0.0.1:7997" if infinity else OLLAMA_URL)
        self.url = base.rstrip("/")
        self.model = model or os.getenv("KAJU_EMBED_MODEL") or ("BAAI/bge-m3" if infinity else OLLAMA_MODEL)
        self.rerank_model = rerank_model or os.getenv("KAJU_RERANK_MODEL") or "BAAI/bge-reranker-v2-m3"
        self.batch_size = batch_size
        self.normalize = normalize
        self.ttl = ttl
        self.maxsize = maxsize
        self._cache: OrderedDict[Key, tuple[float, Vector]] = OrderedDict()
        self._lock = threading.Lock()
        self._sessions: dict[asyncio.AbstractEventLoop, aiohttp.ClientSession] = {}
        self._pending: dict[tuple[asyncio.AbstractEventLoop, Key], asyncio.Task[Vector]] = {}
        self._embed_endpoint = "/v1/embeddings"
        self._rerank_endpoint = "/rerank"

    async def close(self) -> None:
        """Close this loop's pool before stopping the loop."""
        session = self._sessions.pop(asyncio.get_running_loop(), None)
        if session:
            await session.close()

    async def _post(self, url: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        session = self._sessions.get(loop)
        if session is None or session.closed:
            session = self._sessions[loop] = aiohttp.ClientSession()
        async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            response.raise_for_status()
            data = await response.json()
            if not isinstance(data, dict):
                raise ValueError("invalid model response")
            return data

    async def _request(self, texts: list[str], url: str, model: str, timeout: float) -> list[Vector]:
        body = {"model": model, "input": texts}
        if self.backend == "infinity":
            base = url.removesuffix("/v1")
            try:
                data = await self._post(base + self._embed_endpoint, body, timeout)
            except aiohttp.ClientResponseError as exc:
                if exc.status != 404 or self._embed_endpoint == "/embeddings":
                    raise
                self._embed_endpoint = "/embeddings"
                data = await self._post(base + self._embed_endpoint, body, timeout)
            rows = sorted(data["data"], key=lambda row: row.get("index", 0))
            if any(row.get("index", i) != i for i, row in enumerate(rows)):
                raise ValueError("invalid embedding indices")
            values = [row["embedding"] for row in rows]
        else:
            values = (await self._post(url + "/api/embed", body, timeout))["embeddings"]
        if not isinstance(values, list) or len(values) != len(texts):
            raise ValueError("embedding count mismatch")
        vectors = [_vector(v) for v in values]
        if len({len(v) for v in vectors}) != 1:
            raise ValueError("embedding dimension mismatch")
        return vectors

    async def _load(self, key: Key, timeout: float) -> Vector:
        _, url, model, text = key
        (vector,) = await self._request([text], url, model, timeout)
        with self._lock:
            self._cache[key] = time.monotonic() + self.ttl, vector
            self._cache.move_to_end(key)
            while len(self._cache) > self.maxsize:
                self._cache.popitem(last=False)
        return vector

    async def embed_turn(
        self,
        turn: Any,
        text: str,
        url: str | None = None,
        model: str | None = None,
        timeout: float = 4.0,
        *,
        normalize: bool | None = None,
    ) -> list[float]:
        key = (self.backend, (url or self.url).rstrip("/"), model or self.model, text.strip())
        if not key[-1]:
            raise ValueError("empty query")
        turn = _turn.get() if turn is None else turn
        saved = get_extra(turn, TURN_EMBED_KEY)
        vector = None
        if isinstance(saved, tuple) and len(saved) == 2 and saved[0] == key and isinstance(saved[1], tuple):
            vector = _vector(list(saved[1]))
        if vector is None:
            with self._lock:
                entry = self._cache.get(key)
                if entry and entry[0] > time.monotonic():
                    self._cache.move_to_end(key)
                    vector = entry[1]
        if vector is None:
            slot = asyncio.get_running_loop(), key
            task = self._pending.get(slot)
            if task is None:
                task = self._pending[slot] = asyncio.create_task(self._load(key, timeout))

                def finished(done: asyncio.Task[Vector]) -> None:
                    self._pending.pop(slot, None)
                    if not done.cancelled():
                        done.exception()

                task.add_done_callback(finished)
            vector = await asyncio.wait_for(asyncio.shield(task), timeout)
        set_extra(turn, TURN_EMBED_KEY, (key, vector))
        return _output(vector, self.normalize if normalize is None else normalize)

    async def embed_one(
        self,
        text: str,
        url: str | None = None,
        model: str | None = None,
        timeout: float = 4.0,
        *,
        turn: Any = None,
        normalize: bool | None = None,
    ) -> list[float]:
        return await self.embed_turn(turn, text, url, model, timeout, normalize=normalize)

    async def embed_many(
        self, texts: list[str], url: str | None = None, model: str | None = None, timeout: float = 4.0
    ) -> list[list[float]]:
        if not texts:
            return []
        if len(texts) == 1:
            return [await self.embed_one(texts[0], url, model, timeout)]
        vectors = await self._request(texts, (url or self.url).rstrip("/"), model or self.model, timeout)
        return [_output(v, self.normalize) for v in vectors]

    async def rerank(
        self, query: str, documents: list[str], top_n: int = 8, timeout: float = 4.0
    ) -> list[tuple[int, float]]:
        limit = max(0, min(top_n, len(documents)))
        if not limit:
            return Ranking()
        fallback = Ranking((i, 0.0) for i in range(limit))
        fallback.degraded = True
        if self.backend != "infinity":
            return fallback

        async def rank() -> Ranking:
            scores = Ranking()
            for offset in range(0, len(documents), self.batch_size):
                batch = documents[offset : offset + self.batch_size]
                body = {"query": query, "documents": batch, "model": self.rerank_model, "top_n": len(batch)}
                base = self.url.removesuffix("/v1")
                try:
                    data = await self._post(base + self._rerank_endpoint, body, timeout)
                except aiohttp.ClientResponseError as exc:
                    if exc.status != 404 or self._rerank_endpoint == "/v1/rerank":
                        raise
                    self._rerank_endpoint = "/v1/rerank"
                    data = await self._post(base + self._rerank_endpoint, body, timeout)
                seen: set[int] = set()
                for row in data["results"]:
                    i, score = row["index"], float(row["relevance_score"])
                    if type(i) is not int or not 0 <= i < len(batch) or i in seen or not math.isfinite(score):
                        raise ValueError("invalid rerank result")
                    seen.add(i)
                    scores.append((offset + i, score))
                if len(seen) != len(batch):
                    raise ValueError("incomplete rerank result")
            scores.sort(key=lambda pair: (-pair[1], pair[0]))
            return Ranking(scores[:limit])

        try:
            return await asyncio.wait_for(rank(), timeout)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, KeyError, OverflowError):
            return fallback


_default: EmbedService | None = None
_default_lock = threading.Lock()


def default_service() -> EmbedService:
    global _default
    with _default_lock:
        if _default is None:
            _default = EmbedService()
        return _default


def _legacy(url: str | None, model: str | None) -> tuple[str | None, str | None]:
    # Older plugin configs include explicit Ollama defaults even when the backend changes.
    return (None if (url or "").rstrip("/") == OLLAMA_URL else url, None if model == OLLAMA_MODEL else model)


async def embed_one(
    text: str, url: str | None = None, model: str | None = None, timeout: float = 4.0, *, turn: Any = None
) -> list[float]:
    return await default_service().embed_one(text, *_legacy(url, model), timeout, turn=turn)


async def embed_many(
    texts: list[str], url: str | None = None, model: str | None = None, timeout: float = 4.0
) -> list[list[float]]:
    return await default_service().embed_many(texts, *_legacy(url, model), timeout)


async def embed_turn(
    turn: Any,
    text: str,
    url: str | None = None,
    model: str | None = None,
    timeout: float = 4.0,
    *,
    normalize: bool | None = None,
) -> list[float]:
    return await default_service().embed_turn(turn, text, *_legacy(url, model), timeout, normalize=normalize)


def embed_one_sync(text: str, url: str | None = None, model: str | None = None, timeout: float = 4.0) -> list[float]:
    async def run() -> list[float]:
        try:
            return await embed_one(text, url, model, timeout)
        finally:
            await default_service().close()

    return asyncio.run(run())
