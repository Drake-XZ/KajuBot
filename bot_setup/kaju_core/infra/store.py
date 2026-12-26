import asyncio
import json
import os
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any
from uuid import uuid4

PathLike = str | os.PathLike[str]
_replace_lock = threading.Lock()


def read_json(path: PathLike, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return deepcopy(default)


def write_json(path: PathLike, data: Any, *, indent: int | None = 2, ensure_ascii: bool = False) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.tmp.{os.getpid()}.{uuid4().hex[:8]}")
    file = tmp.open("x", encoding="utf-8")
    try:
        with file:
            json.dump(data, file, indent=indent, ensure_ascii=ensure_ascii)
            file.flush()
        # Windows can temporarily deny replacement while a reader still holds the file.
        with _replace_lock:
            for attempt in range(6):
                try:
                    os.replace(tmp, target)
                    break
                except PermissionError:
                    if os.name != "nt" or attempt == 5:
                        raise
                    time.sleep(0.005 * 2**attempt)
    finally:
        tmp.unlink(missing_ok=True)


async def write_json_async(path: PathLike, data: Any, *, indent: int | None = 2, ensure_ascii: bool = False) -> None:
    await asyncio.to_thread(write_json, path, data, indent=indent, ensure_ascii=ensure_ascii)


_append_lock = threading.Lock()


def append_jsonl(path: PathLike, row: Any) -> None:
    data = (json.dumps(row, ensure_ascii=False) + "\n").encode()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with _append_lock, open(path, "ab", buffering=0) as f:
        if f.write(data) != len(data):
            raise OSError("short JSONL write")


async def append_jsonl_async(path: PathLike, row: Any) -> None:
    await asyncio.to_thread(append_jsonl, path, row)


class JsonCache:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[int, Any]] = {}
        self._lock = threading.Lock()

    def read(self, path: PathLike, default: Any = None) -> Any:
        key = os.path.normcase(os.path.realpath(path))
        with self._lock:
            try:
                stamp = os.stat(key).st_mtime_ns
            except OSError:
                self._cache.pop(key, None)
                return deepcopy(default)
            cached = self._cache.get(key)
            if cached and cached[0] == stamp:
                return deepcopy(cached[1])
            try:
                with open(key, encoding="utf-8-sig") as f:
                    value = json.load(f)
            except (OSError, ValueError):
                return deepcopy(default)
            self._cache[key] = stamp, value
            return deepcopy(value)

    get = read
