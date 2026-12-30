"""回复器（2026-11-18 兄长：“那按照他们这个思路试试”→ 回放盲选 28:9 赢 →“做上线开关”；AGENT.md 第十节）。

照 MaiBot 的做法：大脑（主模型，brain.py）想清楚这一轮要表达什么，回复器（API 大模型）用她的口吻写出来；不训练模型。
回复器的提示 = 她是谁 + 她是什么样的人（kaju_data\\self\\persona\\character.md）+ 几条说话方式 + 最近 10 条聊天
+ 这一轮对方的话 + 大脑的指导 + 按场合挑出的几句她以前说过的话（MaiBot 的“表达方式”：当对方说…时，她说…）。

例子库 kaju_data\\self\\kaju_style\\replyer_bank.json：[{situation, line, src, vec}]（voice_train\\scripts\\build_replyer_bank.py 造）；
按“这一轮对方的话 + 要接住的”用本机 bge-m3 挑最近的几句，原作的最多 2 句；向量服务不在就不放例子。
11-20 晚起再加上 kaju_learn 每晚从她真实聊天里挑的效果好的话（replyer_learned.json，src = "live"，一轮最多 rewrite.replyer_live_max 句）。
模型在 kaju_data\\accounts\\text_models.json，按 rewrite.replyer_models 的名字前缀从前往后试，一个不行换下一个；都不行返回 ''（这次不说）。
她说的话只由回复器写（11-21 起本地写手和第四版要点卡都删了）：大脑的指导、插件给的要点、主动说的话整理成的指导，都是同一种 plan。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import math
import os
import re
import time

from kaju_core import people
from kaju_core.learn.phrases import voice_fit
from kaju_core.learn.shape import Shape, shape_similarity, signature, strong_skeleton
from kaju_core.voice import brain, continuation, rewrite

BANK_FILE = ("kaju_style", "replyer_bank.json")
LEARNED_FILE = "replyer_learned.json"  # 从真实聊天里长的例句（11-20 晚）
# 回复器看的聊天里她自己那几行（11-18 晚，照 MaiBot 的“{bot_name}(你)”：自己说过的话和别人的分清）
ME_LABEL = "佳树(你)"
CHAT_NOTE = (f"最近的聊天（标着“{ME_LABEL}”的是你自己说过的话，注意和别人的区分；“（回复X：…）”是这句在回谁的哪句话，"
             "“@佳树”是有人 @ 了你，“[图片：…]”是图里的内容）：")
DEFAULT_MODELS = ["hardysapi · claude-sonnet-5-5", "bb-api · claude-sonnet-5"]

STYLE = """说话方式：
- 写她在 QQ 上会发的话，一条消息一行，句尾不打句号；按话量自然呈现 1 行、2 行或 3 行，一句就能说完就干脆发一行，不要硬凑成两行，也不要为了撑篇幅硬挂一句尾随追问。
- 她的底色是原作里那种温柔体贴、礼数周全、乖巧可爱的妹妹：对方着急或失落时先温柔接住对方的心情；平时即使轻轻开一句小玩笑或有点小得意，也保持轻柔带笑的口吻，不用“哈哈”“小迷糊”“好吗”“哪门子”“怎么搞”“wwww”这类大咧咧的网聊吐槽或带呛的说法。
- 人称与称呼是她可爱与教养感的核心：说到自己的想法、动作、感受时习惯自称“佳树”（尽量不用“我”）；叫哥哥一定叫“兄长大人”；在群聊里对人说话或提到人时，合适时自然带上聊天里给出的具体称呼（如“王家状学长”“555学长”“女王大人”“哆啦a梦学姐”），少叫泛泛的“学长/学姐”。称呼不必每次都放在第一行开头，放句中、句尾、第二行开头，或者连聊快接时自然省略都可以，别同一句里连着重复三遍，也别凭空猜称呼。
- 说话始终是对着眼前这个人直接开口，不用第三人称旁观语气点评对方；看清“谁对谁”的主宾方向和“也”字落点（例如对方说“爱你 / 喜欢你”时，回应“佳树也最喜欢兄长大人了”，不要把主宾或“也”字说反成“兄长大人也爱佳树呢”）。
- 语气温软自然，合适时用“呢”“呀”“哦”“喔”“啦”“嘛”等柔和句尾，不必每行结尾都叠语气词，更别每轮都用同一种双行对称收尾；避免机械套用“佳树也有点好奇……”“是因为A，还是B呢”这类固定二选一反问模板；看图直接接画面，避免“看到啦”之类的客服式汇报开头和空泛夸赞。
- 不复述对方刚说的话，也不把你自己最近几条说过的意思再说一遍；不写时间、名字前缀、括号里的动作、心理描写或舞台提示（如“（稍后）”“（想了想）”）。
- 大脑的指导是这一轮要表达的意思，照着说到，但用她自己的话；指导里没有的事不加（对方没说累、没说吃饭，就不顺手叮嘱吃饭、休息），
  尤其不编她自己的经历（指导里没写她试过、用过、去过、看过的，就别说“佳树之前试过”）。
- 聊天里群友说“AI”“机器人”“模型”“训练”，说的是群里别的 AI，不是你：不说自己是不是 AI（不否认、不承认、不说“才不是 AI”），
  也不从 AI、训练数据的角度说话，只照指导接话题本身。
- 硬边界：没有工具回执绝不声称已发说说、已存表情、已设提醒或已发群消息；没有持久化记录不声称已记住长期事项；缺历史不编造共同经历；绝不在正文里写 [sticker:...]、[meme:...]、[emoji:...]、&&...&& 等原始标签，也不直呼英文表情分类名（配图由系统自动附带）；若被要求直接回复但发现需要查资料、用工具或复杂推理，只输出 [NEEDS_BRAIN]。"""

_bank_cache: tuple = ((), [])

STYLE_EXAMPLES = {
    "群聊": [
        {"id": "grp-1", "situation": "群友笑她刚才那点坚持得还挺倔", "line": "就因为认真看过了，佳树才不打算轻易改口哦"},
        {"id": "grp-2", "situation": "学姐提到一个佳树没听过的新词", "line": "这个佳树还是头一回听说，听起来很有意思呢，哆啦a梦学姐"},
        {"id": "grp-3", "situation": "群友说准备了很久，还是有点紧张", "line": "准备了这么久肯定没问题的，王家状学长先放宽心嘛"},
        {"id": "grp-4", "situation": "群里聊到一家很好吃的点心店", "line": "听得佳树都有点馋了\n先记下来，改天也试着做做看"},
        {"id": "grp-5", "situation": "群友突然发了一张看不出出处的截图", "line": "咦，这画面看着好眼熟\n555学长，这是哪部作品里的呀"},
    ],
    "私聊": {"id": "prv-1", "situation": "兄长大人说今天做得不太顺利", "line": "兄长大人辛苦了呢\n要是想说说，佳树一直都在听哦"},
}


def traits() -> list[str]:
    return [x for x in brain.character().splitlines() if x.startswith("- ")]


def _fmt_example(text: str, cap: int, multiline: bool = False) -> str:
    """把例句库里用 “ / ” 拼起来的多行消息还原成真正的换行（免得回复器照抄字面斜杠）。"""
    s = str(text or "")[:cap]
    if " / " not in s:
        return s
    return s.replace(" / ", "\n  ") if multiline else s.replace(" / ", " ")


def system_prompt(examples: list[dict], trait_lines: list[str] | None = None) -> str:
    ts = traits() if trait_lines is None else trait_lines
    s = f"你是{brain.ME}。"
    if ts:
        s += "\n\n她是什么样的人：\n" + "\n".join(ts)
    s += "\n\n" + STYLE
    if examples:
        s += ("\n\n你可以视情况参考她以前在类似场合说过的话（只学说法和语气，内容照这一轮的指导，不要照抄）：\n"
              + "\n".join(
                  f"- 当对方说“{_fmt_example(b['situation'], 60)}”时，她说：“{_fmt_example(b['line'], 100, multiline=True)}”"
                  for b in examples
              ))
    return s


def plan_text(plan: dict) -> str:
    lines = [f"局面：{plan.get('局面', '')}"]
    if plan.get("要接住的"):
        lines.append(f"要接住的：{plan['要接住的']}")
    if plan.get("对方需要"):  # 11-18：对方这一刻要什么（大脑判断，照 anima-brain 的 attunement）
        lines.append(f"对方需要：{plan['对方需要']}")
    lines.append("要表达的：" + ("；".join(plan.get("要表达的") or []) or "（随口接一句）"))
    if plan.get("背景"):
        lines.append("背景：" + "；".join(plan["背景"]))
    if plan.get("@"):  # 11-21：这条开头真的会 @ 那个人（发出去时自动加），话可以直接对他说
        lines.append("这条会 @：" + "、".join(plan["@"]) + "（发出去时自动加在开头，你不用写“@”）")
    if plan.get("表情包"):
        lines.append(
            f"表情包：系统会自动附带一张「{plan['表情包']}」类表情包图片"
            "（正文里正常接话即可，不要写 [sticker:...]、[表情:...]、&&...&& 标记，也不要说出英文分类名）"
        )
    if plan.get("情绪"):
        lines.append(f"情绪：{plan['情绪']}")
    if plan.get("底色"):  # 心情底色（kaju_heart，2026-11-18 照 anima-brain：状态直接交给写话的模型）；“情绪”是这一刻对这句话的
        lines.append(f"心情底色：{plan['底色']}")
    return "\n".join(lines)


# 这一轮群聊怎么来的（brain.how_came），照 MaiBot 的“现在X说的：…引起了你的注意”写成中性的一句（11-18 晚：
# 原来一律写“这一轮对方说”，插话时回复器也当成对方在跟她说，写出“被哆啦a梦学姐点名了”）
HOW_LINE = {
    "插话": "现在群里这句引起了她的注意（没人叫她，是她自己想插一句；这句不是对她说的）：\n{said}",
    "接着聊": "现在群里这句引起了她的注意（刚和她说过话的人又发的，没叫她，不一定是对她说的）：\n{said}",
}


def user_prompt(kind: str, title: str, ctx: list[str], plan: dict, said: str = "", ctx_lines: int = 10,
                how: str = "") -> str:
    """ctx_lines：聊天看最后几行；0 = 给多少看多少（线上回复器自己那份：群聊 50 行、私聊 20 行，11-18）。
    how：这一轮群聊怎么来的（"插话" / "接着聊" / "" = 被叫到或私聊）。"""
    lines = list(ctx or [])
    # 本轮原话已有单独位置。只合并末尾一模一样的那条，保留时间、图注、引用和排队顺序。
    if said and lines and re.sub(r"^\d\d:\d\d ", "", lines[-1]) == said:
        said = lines.pop()
        if lines and re.fullmatch(r"【\d\d-\d\d】", lines[-1]):
            lines.pop()
    chat = "\n".join(lines[-ctx_lines:] if ctx_lines > 0 else lines) or "（没有前文）"
    said = said or ((ctx or [""])[-1] if ctx else "")
    if how in HOW_LINE:
        who = f"，当前发言人：{title}" if title else ""
        head, now = f"场合：{kind or '群聊'}{who}", HOW_LINE[how].format(said=said)
    else:
        head, now = f"场合：{kind or '私聊'}，对象：{title or '无'}", f"这一轮对方说：\n{said}"
    note = CHAT_NOTE if ME_LABEL in chat or "（回复" in chat or "[图片：" in chat or "@佳树" in chat else "最近的聊天："
    alias_note = people.owner_alias_note()
    identity = (alias_note + "\n") if alias_note and people.mentions_owner_alias(chat + said + plan_text(plan)) else ""
    return (f"{rewrite.date_context()}\n{identity}{head}\n\n{note}\n{chat}\n\n{now}\n\n"
            f"大脑的指导：\n{plan_text(plan)}\n\n请直接以佳树本人视角回应眼前这个人，只输出你要发的话。")


def _read_bank(path: str, learned: bool) -> list[dict]:
    try:
        d = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if learned:  # 从真实聊天里长的（kaju_learn 每晚挑，kaju_core\learn\phrases.py）：{items: [...]}，只要还在用的
        d = [x for x in (d.get("items") if isinstance(d, dict) else None) or []
             if isinstance(x, dict) and x.get("status", "active") == "active" and voice_fit(str(x.get("line") or ""))]
    return [b for b in d if isinstance(b, dict) and b.get("vec") and b.get("line")]


def load_bank(path: str = "", learned_path: str | None = None) -> list[dict]:
    """原来的例子库 + 从真实聊天里学到的（11-20 晚，replyer_learned.json，src = "live"）；两个文件按改动时间缓存。"""
    global _bank_cache
    if not path:
        try:
            from kaju_core import paths
            folder = paths.self_dir(BANK_FILE[0])
        except Exception:  # noqa: BLE001
            return []
        path = os.path.join(folder, BANK_FILE[1])
        if learned_path is None:
            learned_path = os.path.join(folder, LEARNED_FILE)
    files = [(path, False)] + ([(learned_path, True)] if learned_path else [])
    mt = []
    for f, _ in files:
        try:  # 改动时间 + 大小：同一毫秒里改了两次（删一句例句）时间可能一样，大小会变
            st = os.stat(f)
            mt.append((st.st_mtime_ns, st.st_size))
        except OSError:
            mt.append((0, 0))
    key = (path, learned_path, tuple(mt))
    if key != _bank_cache[0]:
        _bank_cache = (key, [b for f, lr in files if os.path.exists(f) for b in _read_bank(f, lr)])
    return _bank_cache[1]


def _cos(a, b) -> float:
    n = sum(x * y for x, y in zip(a, b))
    d = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return n / d if d else 0.0


_SPEAKER_HEAD = re.compile(
    r"^(?:\d{1,2}:\d{2}\s+)?"
    r"(?:\[发言人：[^\]]*\]\s*|(?!(?:https?|ftp):)(?!\d{1,2}:\d{2}(?!\d))([^：:\n]{1,20})[：:]\s*)"
)
_QUOTE_HEAD = re.compile(r"（(?:回复|引用)[^）]*?：")
_QUERY_NOISE = re.compile(r"佳树\(你\)|@佳树|兄长大人|佳树")
_NON_WORD = re.compile(r"[\s\d\W_]+")
MIN_QUERY_CHARS = 3
# 群聊不抽私聊撒娇 / 哄睡 / 叮嘱吃饭类例句，免得把群聊语气带偏成私聊腔
_PRIVATE_ONLY = re.compile(
    r"撒娇|撒撒娇|被窝|钻被窝|黏人|早安|晚安|睡吧|快去睡|想兄长大人|想哥|"
    r"陪着兄长大人|陪兄长大人|帮兄长大人|给兄长大人煮|给兄长大人做|心疼兄长大人|吃过午饭了吗|吃过饭了吗|吃饱了吗"
)


def example_query(said: str, title: str = "") -> str:
    """挑例子用的那句：对方的话本身，去掉发言人标注、称呼前缀和称呼（称呼到处都有，会把例子拉向“带称呼的”而不是“同话题的”）。"""
    s = str(said or "").strip()
    who = ""
    m = _SPEAKER_HEAD.match(s)
    if m:
        who = (m.group(1) or "").strip()
        s = s[m.end():]
    s = _QUOTE_HEAD.sub("（", s)
    s = _QUERY_NOISE.sub("", s)
    for name in (title, who):
        name = str(name or "").strip()
        if len(name) >= 2:
            s = s.replace(name, "")
    return s.strip()[:200]


def query_usable(q: str, min_chars: int = MIN_QUERY_CHARS) -> bool:
    """清洗后的检索词至少有几个实义字（去掉空白、数字和标点）；单字“了”“好”或纯“666”宁可不放例子。"""
    return len(_NON_WORD.sub("", str(q or ""))) >= max(1, int(min_chars))


_MEDIA = re.compile(r"\[(?:图片|表情包?|动画表情|动图|视频|语音|戳一戳)(?:[：:]([^\]]+))?\]")
_QUOTED = re.compile(r"（(?:引用|回复)[^）]*?[：:]([^）]*)）")
_POKE = re.compile(r"（有人戳了戳你.*）|^(?:戳一戳|戳了戳你)$", re.S)


def resolve_example_query(said: str, title: str = "", *, source: dict | None = None) -> tuple[str, str]:
    """返回检索词与来源，取不到时第二项是兜底原因。只处理当前消息。"""
    source = source or {}
    raw = _POKE.sub("", str(source.get("text", said) or ""))
    quotes = _QUOTED.findall(raw)
    body = _QUOTED.sub("", raw)
    caps = source.get("cap") or source.get("captions") or ()
    if isinstance(caps, str):
        caps = [caps]
    images = [*caps, *_MEDIA.findall(body)]
    quote = source.get("quote") or source.get("q")
    if isinstance(quote, dict):
        quote = quote.get("x")
    nonempty = False
    for origin, items in (("text", [body]), ("image", images), ("quote", [quote, *quotes])):
        for item in items:
            q = example_query(_MEDIA.sub("", str(item or "")), title)
            if _POKE.fullmatch(q):
                continue
            if query_usable(q):
                return q, origin
            nonempty |= bool(q)
    return "", "unusable_query" if nonempty else "empty_query"


@dataclass
class SelectionState:
    source: dict | None = None
    titles: tuple = ()
    recent_shapes: tuple[Shape, ...] = ()
    recent_ids: tuple = ()
    exclude_ids: tuple = ()
    used_ids: tuple = ()
    embedded: bool = False
    vec: list[float] | None = None
    talk: continuation.Recent | None = None


SELECTION = ContextVar[SelectionState | None]("replyer_selection", default=None)


def example_id(row):
    if row.get("id") is not None:
        return str(row["id"])
    return hashlib.sha256(row["line"].encode()).hexdigest()[:20]


def _allowed(line, kind, title):
    return kind != "群聊" or (not _PRIVATE_ONLY.search(line) and (title == "兄长大人" or "兄长大人" not in line))


def _risk(shape, recent):
    key = strong_skeleton(shape)
    return sum(1.0 if key and key == strong_skeleton(old) else shape_similarity(shape, old)
               for old in recent) / max(1, len(recent))


def pick_fallback(pool, *, kind, title, mode="pool", recent_shapes=(), recent_ids=(), exclude_ids=(),
                  titles=()) -> list[dict]:
    if mode not in ("legacy", "pool") or not pool:
        return []
    rows = [pool] if isinstance(pool, dict) else pool
    blocked = set(map(str, exclude_ids))
    if mode == "legacy":
        rows = rows[:1]
    else:
        blocked.update(map(str, recent_ids))
    valid = [b for b in rows if isinstance(b, dict) and b.get("line") and example_id(b) not in blocked
             and (mode == "legacy" or _allowed(b["line"], kind, title))]
    if not valid:
        return []
    names = (*titles, title, "兄长大人")
    return [min(valid, key=lambda b: _risk(signature(b["line"], titles=names, example=True), recent_shapes))]


def _number(cfg, key, default):
    try:
        return type(default)(cfg.get(key, default))
    except (ValueError, TypeError, OverflowError):
        return default


def pick(bank: list[dict], vec: list[float], k: int = 5, max_novel: int = 2, floor: float = 0.0,
         max_live: int = 2, max_old: int = 1, kind: str = "", title: str = "", *, policy=None,
         recent_shapes=(), recent_ids=(), exclude_ids=()) -> list[dict]:
    """max_live：从真实聊天里学到的（src = "live"）上限；max_old：早期老例句（src = "curated_old"）上限；
    群聊时过滤私聊撒娇/哄睡/叮嘱吃饭类例句，对象不是兄长大人时也避开直接叫“兄长大人”的私聊口吻。"""
    if k <= 0:
        return []
    scored = [(s, i, b) for i, b in enumerate(bank) if (s := _cos(vec, b["vec"])) >= floor]
    scored.sort(key=lambda item: -item[0])
    candidates = [item for item in scored if _allowed(item[2]["line"], kind, title)]
    limits = {"novel": max_novel, "live": max_live, "curated_old": max_old}
    counts, skeletons, seen = Counter(), Counter(), set()
    out = []

    def eligible(row):
        src = row.get("src")
        return row["line"][:12] not in seen and (src not in limits or counts[src] < limits[src])

    def take(row):
        seen.add(row["line"][:12])
        counts[row.get("src")] += 1
        out.append(row)

    if policy is None or policy is False:
        for _, _, row in candidates:
            if eligible(row):
                take(row)
                if len(out) >= k:
                    break
        return out

    if policy is True:
        policy = {}
    # 诊断随本次调用返回，不写入配置、例句库或跨轮共享状态。
    if (diag := policy.get("diagnostics")) is not None:
        diag["fallback_reason"] = ("below_floor" if not scored else "scene_filtered" if not candidates
                                   else "quota_filtered")
    names = (*policy.get("titles", ()), title, "兄长大人")
    blocked, used = set(map(str, exclude_ids)), set(map(str, recent_ids))
    width = max(0., _number(policy, "bandwidth", .10))
    cap = _number(policy, "shape_max", 2)
    batch_weight = _number(policy, "shape_penalty", .12)
    history_weight = _number(policy, "history_penalty", .10)
    id_weight = _number(policy, "id_penalty", .06)
    rows = []
    for cosine, index, row in candidates[:max(0, _number(policy, "top_n", 40))]:
        ident = example_id(row)
        if ident in blocked:
            continue
        shape = signature(row["line"], titles=names, example=True)
        score = cosine - history_weight * _risk(shape, recent_shapes) - id_weight * (ident in used)
        if talk := policy.get("talk"):
            score -= history_weight * talk.example_risk(row)
        rows.append((cosine, index, row, shape, strong_skeleton(shape), score))
    batch = []
    while len(out) < k:
        best = cutoff = None
        for cosine, index, row, shape, key, score in rows:
            if cutoff is not None and cosine < cutoff:
                break
            if not eligible(row) or (key and skeletons[key] >= cap):
                continue
            if cutoff is None:
                cutoff = cosine - width
            score -= batch_weight * max((shape_similarity(shape, old) for old in batch), default=0.)
            if best is None or (score, -index) > best[:2]:
                best = (score, -index, row, shape, key)
        if best is None:
            break
        _, _, row, shape, key = best
        take(row)
        batch.append(shape)
        skeletons[key] += 1
        if policy.get("adaptive_floor"):
            rows = [item for item in rows if item[0] >= cutoff]
    return out


async def embed(text: str, url: str, timeout: float = 1.5) -> list[float] | None:
    from kaju_core.infra import embed as embeddings

    try:
        return await embeddings.embed_one(text, url=url, timeout=timeout)
    except Exception:  # noqa: BLE001
        return None


def keys_for(names: list[str]) -> list[dict]:
    from kaju_core.senses import omni
    ks = omni.text_keys()
    out = []
    for n in names:
        out += [k for k in ks if str(k.get("name", "")).startswith(n) and k not in out]
    return out


def clean(out: str) -> str:
    """去掉模型偶尔加的整句引号和首尾空白；不改她的字。"""
    t = (out or "").strip()
    if len(t) >= 2 and t[0] in "“\"「" and t[-1] in "”\"」" and t.count(t[0]) == 1:
        t = t[1:-1].strip()
    return t


async def _select_examples(kind, title, said, cfg, state, info):
    k = _number(cfg, "replyer_examples", 5)
    info["fallback_reason"] = ""
    if k <= 0 or not cfg.get("replyer_examples", 5):
        return []
    query, origin = resolve_example_query(said, title, source=state.source)
    info["query_source"] = origin if query else ""
    history = dict(recent_shapes=state.recent_shapes, recent_ids=state.recent_ids, exclude_ids=state.exclude_ids)
    if not query:
        info["fallback_reason"] = origin
    elif not (bank := load_bank()):
        info["fallback_reason"] = "empty_bank"
    else:
        if not state.embedded:
            state.embedded = True
            timeout = _number(cfg, "replyer_embed_timeout", 1.5)
            url = str(cfg.get("replyer_embed_url", "http://127.0.0.1:11435"))
            try:
                state.vec = await asyncio.wait_for(embed(query, url, timeout), timeout)
            except (TimeoutError, OSError):
                state.vec = None
        if not state.vec:
            info["fallback_reason"] = "embed_failed"
        else:
            use_div = bool(cfg.get("structure_enabled", True)) and bool(cfg.get("replyer_diversity", True))
            policy = ({key.removeprefix("replyer_"): val for key, val in cfg.items() if key.startswith("replyer_")}
                      if use_div else None)
            if policy is not None:
                policy.update(titles=state.titles, diagnostics=info, talk=state.talk)
            rows = pick(bank, state.vec, k, _number(cfg, "replyer_novel_max", 2),
                        _number(cfg, "replyer_example_min", .52), _number(cfg, "replyer_live_max", 2),
                        _number(cfg, "replyer_old_max", 1), kind, title, policy=policy, **history)
            if rows:
                info["fallback_reason"] = ""
                return rows
    if not cfg.get("structure_enabled", True):
        mode = "legacy"
    else:
        mode = (cfg.get("replyer_fallback_group", "pool") if kind == "群聊"
                else cfg.get("replyer_fallback_private", "legacy"))
    return pick_fallback(STYLE_EXAMPLES.get(kind), kind=kind, title=title, mode=mode, titles=state.titles, **history)


async def reply(kind: str, title: str, ctx: list[str], plan: dict, cfg: dict, said: str = "", log=None,
                ctx_lines: int = 10, how: str = "") -> tuple[str, dict]:
    """写一遍。返回 (她的话, 记录)；都不行返回 ('', 记录)。cfg = rewrite 那一段配置。"""
    from kaju_core.senses import omni
    info: dict = {"examples": [], "model": "", "secs": 0.0, "errors": []}
    t0 = time.time()
    state = SELECTION.get() or SelectionState()
    examples = await _select_examples(kind, title, said, cfg, state, info)
    state.used_ids = tuple(map(example_id, examples))
    info["example_ids"] = list(state.used_ids)
    info["examples"] = [b["line"] for b in examples]
    info["live_examples"] = sum(b.get("src") == "live" for b in examples)
    system, user = system_prompt(examples), user_prompt(kind, title, ctx, plan, said, ctx_lines, how)
    info["how"] = how
    names = cfg.get("replyer_models") or DEFAULT_MODELS
    if isinstance(names, str):
        names = [x.strip() for x in names.split(",") if x.strip()]
    try:
        per = float(cfg.get("replyer_timeout", 26) or 26)
    except (TypeError, ValueError):
        per = 26.0
    candidates = [k for k, _ in omni.plan("replyer", keys_for(list(names))) if k.get("fmt") == "openai"]
    deadline = time.monotonic() + per
    min_share = min(7.0, per * 0.45)
    min_tail = min(5.0, per * 0.25)
    for i, k in enumerate(candidates):
        t1 = time.monotonic()
        left = deadline - t1
        if left <= 0:
            break
        if i + 1 < len(candidates):
            limit = min(left, max(min_share, left * 0.45))
            if left - limit < min_tail:
                limit = left
        else:
            limit = left
        try:
            out = await asyncio.wait_for(asyncio.to_thread(
                omni._openai_chat, k, [{"role": "system", "content": system}, {"role": "user", "content": user}], limit), limit)
            text = clean(out)
            omni._note(k, bool(text), time.monotonic() - t1, False, "" if text else "空回复", task="replyer")
            if text:
                info.update(model=k.get("name", ""), secs=round(time.time() - t0, 1))
                return text, info
            info["errors"].append(f"{k.get('name', '')[:20]}: 空")
        except Exception as e:  # noqa: BLE001
            omni._note(k, False, time.monotonic() - t1, False, type(e).__name__, task="replyer")
            info["errors"].append(f"{k.get('name', '')[:20]}: {type(e).__name__}")
            if log:
                log.info(f"kaju_style: 回复器 {k.get('name', '')[:24]} 没答上来（{time.monotonic() - t1:.0f}s）{type(e).__name__}")
    info["secs"] = round(time.time() - t0, 1)
    return "", info


# 回复器写出来的话发之前看一眼（原来第四版卡那边的 sane_v4）：空的、漏出指导的格式、写出参照里没有的繁体字、卡死打转，
# 都不算写好（交给“再写一次”）。只判这一遍要不要，不改她的字；不按字数卡长短（兄长：不要强行限制她的字数）。
LEAK = re.compile(r"^(场合|对象|局面|要接住的|要表达的|对方需要|背景|情绪|心情底色|指导|聊天|这条会 @)：", re.M)

# 只在繁体里出现的常用字（简体不用）。写出原稿 / 指导里没有的繁体字（2026-11-09 "今天也要上課"）→ 这一遍不算写好
TRAD = set(
    "這個們說話時會來對還沒為麼樣嗎學開關點錢見讓給過現間問題聽覺東車長門電腦書寫買賣從後裡帶頭謝愛歡樂媽爺歲氣體實應當經"
    "網線號機發認識記讀練習鐘夢雙邊遠進選運達課週準備場決參與壓壞歷總變權風飛馬魚鳥龍麵飯飲館憶聲臉帳團園圖幾兩亂產價優傳"
    "傷僅兒內劃劇動務勝勢區協單卻員喚嚇嚴國圍圓執堅報塊夠夥奪奮嬌孫寧寶寵審寬導將專尋屬島幣幫幹廣廠廢廳彈彎徑徹戀戰戲戶"
    "擁擇擊擔據擴擺攜敗敵數斷晝曉暫曆朧條棄楊業極構槍標檢歐歸殺毀漢潔濟灣無熱爭爾牆獎獨獲環畫療盡盤眾睏礙禮禱稱種穩窮"
    "競筆節範簡糧紀約紅級細終組結絕絲綠維緊練縣繼續纏罰羅職聯聖肅腳興舉舊艱藝蘋蘭處蟲術衛裝補複視親觀計訂討訓託訪設許訴"
    "診詞試詩該詳語誤請諸調談論諾謎護豐貓貝負財貧貨販貴費貼賀資賓賞質購賽趕趙跡踐蹤軌軍軟較載輕輛輩輪輸辦農迴連遊違遞適遺"
    "郵鄉醫釋針鈕鉛銀銷鋼錄錯鍵鍋鏡鐵閃閉閒閱陽階際陳陸隊隨險隱隻雖雜雞離難電霧靈靜韓頁項順須預頓額顏願類顯餅養餓駕騎"
    "驗驚鬆鬧鮮鴨鹽麥黃黨齊齒")


def trad_chars(new: str, ref: str = "") -> str:
    """写出来、ref（原稿 / 指导）里没有的繁体字。"""
    return "".join(sorted({ch for ch in new or "" if ch in TRAD and ch not in (ref or "")}))


def loops(text: str, n: int = 6, times: int = 3) -> bool:
    """卡死在打转：同一段（n 字以上）出现 times 次以上，或同一行（n 字以上）出现两次。"""
    t = re.sub(r"\s", "", text or "")
    lines = [x.strip() for x in (text or "").split("\n") if len(x.strip()) >= n]
    if len(lines) != len(set(lines)):
        return True
    seen: dict[str, int] = {}
    for i in range(0, max(0, len(t) - n + 1)):
        g = t[i:i + n]
        seen[g] = seen.get(g, 0) + 1
        if seen[g] >= times:
            return True
    return False


def sane(new: str, ref: str = "") -> bool:
    if not (new or "").strip() or LEAK.search(new) or trad_chars(new, ref):
        return False
    return not loops(new)
