"""知识本的原子写入、快照和单次合并的乐观撤销。"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import TypedDict
from uuid import uuid4


class MergeDelta(TypedDict):
    keep: str
    drop: str
    t: float
    before: dict
    after: dict


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def after_hashes(book, delta):
    cards = book["cards"]
    return {"keep": digest(cards[delta["keep"]]), "drop": digest(cards[delta["drop"]]),
            "links": {cid: digest(cards[cid]["links"]) for cid in delta["before"]["links"]}}


def plan_undo_merge(book, delta):
    from .book import build_name_index, names_of, norm
    a, b = delta["keep"], delta["drop"]
    before = delta["before"]
    if (a == b or before["keep"]["id"] != a or before["drop"]["id"] != b
            or {a, b} & before["links"].keys()
            or any(book["cards"].get(i, {}).get("removed") for i in before["links"])
            or book["cards"].get(b, {}).get("merged_into") != a):
        raise ValueError("合并记录与当前知识本不符")
    try:
        if after_hashes(book, delta) != delta["after"]:
            raise ValueError("卡片或关联已变更，不能直接撤销")
    except KeyError as exc:
        raise ValueError("合并涉及的卡片缺失") from exc
    index = build_name_index(book)
    if any(index.get(norm(n), set()) - {a, b} for k in ("keep", "drop") for n in names_of(before[k])):
        raise ValueError("恢复的名字已被第三方占用")
    return deepcopy(delta)


def apply_undo_merge(book, plan):
    delta = plan_undo_merge(book, plan)
    cards, before = book["cards"], delta["before"]
    for key in ("keep", "drop"):
        cards[delta[key]] = before[key]
    for cid, links in before["links"].items():
        cards[cid]["links"] = links
    return {delta["keep"], delta["drop"], *before["links"]}


def restore_snapshot(state, snap, mode="knowledge"):
    if (mode not in ("knowledge", "full_state") or not isinstance(snap, dict)
            or not isinstance(snap.get("book"), dict) or not isinstance(snap["book"].get("cards"), dict)):
        raise ValueError("无效恢复模式或快照")
    restored = deepcopy(snap if mode == "full_state" else state)
    if mode == "knowledge":
        restored["book"] = deepcopy(snap["book"])
    return restored


def _atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_json(path, data):
    _atomic(path, json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1).encode())


def prune_snapshots(folder, now, *, days=14, maximum=30, minimum=3, budget=256 * 1024**2):
    def timestamp(p):
        try:
            return int(p.name.split("-", 1)[0]) / 1000
        except ValueError:
            return p.stat().st_mtime

    size = 0
    exhausted = False
    for i, path in enumerate(sorted(Path(folder).glob("*.json.gz"), key=timestamp, reverse=True)):
        size += path.stat().st_size
        exhausted |= i >= maximum or size > budget or now - timestamp(path) > days * 86400
        if i >= minimum and exhausted:
            path.unlink()


def write_snapshot(root, state, now):
    path = Path(root) / "snapshots" / f"{int(now * 1000)}-{uuid4().hex}.json.gz"
    _atomic(path, gzip.compress(json.dumps(state, ensure_ascii=False, allow_nan=False).encode()))
    return path


def read_snapshot(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def write_records(root, snapshot, deltas, pending):
    """账本先于主文件落盘。中断时即使留下孤立账本，后像校验也会拒绝撤销。"""
    root = Path(root)
    run = snapshot.name.removesuffix(".json.gz")
    for i, delta in enumerate(deltas):
        atomic_json(root / "ledgers" / f"{run}-{i:04}.json", dict(delta, snapshot=snapshot.name))
    if pending:
        path = root / "pending" / "review.jsonl"
        old = path.read_bytes() if path.exists() else b""
        rows = "".join(json.dumps(dict(p, snapshot=snapshot.name), ensure_ascii=False) + "\n" for p in pending)
        _atomic(path, old + rows.encode())
