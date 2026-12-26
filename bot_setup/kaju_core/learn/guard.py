"""整轮消化的确定性判定。模型只提出候选，人为确认从上下文传入。"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LearnPolicy:
    merge_mode: str = "strict"
    max_merges: int = 2
    max_inherit_aliases: int = 2
    max_new_aliases: int = 1
    merge_cooldown_days: float = 7
    mature_days: int = 3
    mature_facts: int = 4
    mature_familiarity: float = 6.0
    allow_role_short_name: bool = True
    freeze_conflicted_updates: bool = True
    fallback_links: bool = False
    max_aliases: int = 8
    alias_lookup_fallback: bool = False


@dataclass
class DigestContext:
    conflicted: set[str] = field(default_factory=set)
    confirmed_pairs: set[tuple[str, str]] = field(default_factory=set)
    involved: set[str] = field(default_factory=set)
    frozen: set[str] = field(default_factory=set)
    added: dict[str, int] = field(default_factory=dict)
    pending: list[dict] = field(default_factory=list)
    deltas: list[dict] = field(default_factory=list)


def identity_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", name).casefold().split())


def mature(card, policy):
    from .book import familiarity
    facts = {identity_key(f["x"]) for f in card.get("facts", []) if f.get("sure", True) and f.get("x")}
    return (len(set(card.get("days", []))) >= policy.mature_days
            or len(facts - {""}) >= policy.mature_facts
            or familiarity(card) >= policy.mature_familiarity)


def valid_pair(a, b):
    return all(isinstance(i, str) and i and i.strip() == i for i in (a, b)) and a != b


def resolve_merge_graph(proposals) -> set[str]:
    """返回整轮要隔离的节点。同向重复只计一次，反向重复算冲突。"""
    edges = set()
    adj = {}
    bad = set()
    for pair in proposals:
        a, b = (pair.get("keep"), pair.get("drop")) if isinstance(pair, dict) else pair
        if not valid_pair(a, b):
            continue
        if (b, a) in edges:
            bad.update((a, b))
        edges.add((a, b))
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    bad.update(k for k, v in adj.items() if len(v) > 1)
    todo = list(bad)
    while todo:
        for node in adj[todo.pop()] - bad:
            bad.add(node)
            todo.append(node)
    return bad


def _works(book, card):
    from .book import get, norm
    what = card.get("what", "")
    works = set(re.findall(r"《([^》]+)》", what))
    origin = re.match(r"^(?:出自|来自|属于)?([^《》，。]{2,16}?)(?:里|中)的(?:人物|角色)", what)
    if origin:
        works.add(origin[1])
    if card.get("work"):
        works.add(card["work"])
    for link in card.get("links", []):
        target = get(book, link.get("to"))
        if (target and target["kind"] in ("作品", "游戏")) or re.search("出自|来自|所属|登场|角色", link.get("rel", "")):
            works.add(target["name"] if target else link.get("name") or link.get("to", ""))
    return {norm(x) for x in works if x}


def _short_role(book, a, b, policy):
    from .book import is_generic, live, names_of
    long, short = a["name"], b["name"]
    if not (policy.allow_role_short_name and a["kind"] == b["kind"] == "角色"
            and re.fullmatch(r"[一-鿿]{3,4}", long) and long[1:] == short
            and not is_generic(short) and not mature(b, policy)):
        return False
    if any(c["kind"] == "角色" and c["id"] not in (a["id"], b["id"]) and
           any(name.endswith(short) for name in names_of(c)) for c in live(book)):
        return False
    x, y = _works(book, a), _works(book, b)
    return not (x and y and x != y)


def _versions(key):
    return re.findall(r"\d+(?:\.\d+)*[a-z]*", key)


def decide_merge(book, keep_id, drop_id, *, ids, ctx, policy, now) -> str:
    """返回 invalid / pending / merge。保留方向固定，绝不替模型反转提案。"""
    from .book import build_name_index, get_live_exact, names_of, norm, valid_alias
    if not valid_pair(keep_id, drop_id):
        return "invalid"
    pair = {keep_id, drop_id}
    a, b = (get_live_exact(book, i) for i in (keep_id, drop_id))
    if (not pair <= ids or not a or not b or pair & (ctx.conflicted | ctx.involved | ctx.frozen)
            or len(ctx.deltas) >= policy.max_merges or policy.merge_mode not in ("strict", "legacy")):
        return "pending"
    if a["kind"] != b["kind"] and "其他" not in (a["kind"], b["kind"]):
        return "pending"
    x, y = identity_key(a["name"]), identity_key(b["name"])
    if not x or not y or _versions(x) != _versions(y):
        return "pending"
    if any(c.get("last_merge_at") is not None and now - c["last_merge_at"] < policy.merge_cooldown_days * 86400
           for c in (a, b)):
        return "pending"
    index = build_name_index(book)
    if any(index.get(norm(n), set()) - pair for n in names_of(a) + names_of(b)):
        return "pending"
    if norm(b["name"]) not in {norm(n) for n in names_of(a)}:
        if not valid_alias(b["name"]) or len(a.get("aliases", [])) >= policy.max_aliases:
            return "pending"
    if mature(b, policy):
        return "pending"  # 双方成熟，或提案要丢掉唯一成熟卡
    confirmed = (keep_id, drop_id) in ctx.confirmed_pairs or (drop_id, keep_id) in ctx.confirmed_pairs
    if x == y or _short_role(book, a, b, policy) or confirmed or policy.merge_mode == "legacy":
        return "merge"
    return "pending"
