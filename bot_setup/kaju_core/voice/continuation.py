"""只比较眼前几句。删完整的复述，保留写手自己的原话，不造句。"""

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from kaju_core.memory import cue
from kaju_core.voice import routine

_REQUEST = re.compile(r"复述|重复|原话|原样|一字不|照[说念读抄]|再[说讲发念读]一[次遍下]|刚才说[的了]|总结|翻译[一下成]|转告")
_BOUND = re.compile(r"[@#“”「」『』‘’\"《》()（）\[\]【】\x60]|&&|https?://")
_LINK = re.compile(r"^(?:如果|要是|因为|虽然|既然|只有|只要|即使|除非|所以|才会|就会|而且|否则|的话|一样|而是)")
_BREAK = re.compile(r"(?<=[，,。！？!?])(?=[^，,。！？!?])")
_NUMBER = re.compile(r"[\d零一二三四五六七八九十百千万两]+")
_QUANTITY = re.compile(_NUMBER.pattern + r"[次遍回]")
_TIME = re.compile(r"^(\d\d):(\d\d) ")
_SWAP = str.maketrans("我你", "你我")
_CLOCK = re.compile(r"(?:早上|上午|下午|晚上|夜里)(?=" + _NUMBER.pattern + r"点)")


_RECALL = re.compile(r"记得|想起")
_PAST = re.compile(_RECALL.pattern + r"|当时|那时|上次|那次|以前|曾经|[天周月年]前|去年")


def focus_memory(plan, said, recent):
    """大脑可以用背景做判断。写手和核对只接收本轮需要讲的往事。"""
    points = plan.get("要表达的") or []
    if (cue.requested(said) or _REQUEST.search(said)
            or any(p.startswith(("认错", "纠正", "复述", "转达")) for p in points)):
        return plan

    def optional(item):
        kind, _, body = item.replace(":", "：", 1).partition("：")
        kind = kind.strip()
        return kind in ("记忆", "回忆", "记得") or (kind in ("分享", "联想") and _PAST.search(body))

    core = [p for p in points if not optional(p)]
    background = plan.get("背景") or []
    if core == points and not any(optional(p) for p in background):
        return plan
    topics = cue.anchors(said)
    repeated = any(_RECALL.search(line) for line in recent[-3:])
    kept = [p for p in points if p in core or (not repeated and cue.supports(said, topics, p))]
    # 本轮已决定要说的内容保留相应证据，不能因刚提过往事就丢掉事实依据。
    evidence = cue.anchors(" ".join(re.split("[:：]", p, 1)[-1] for p in kept))
    context = [p for p in background if not optional(p) or cue.connected(evidence & cue.anchors(p))
               or (not repeated and cue.supports(said, topics, p))]
    return {**plan, "要表达的": kept, "背景": context}


def _key(text):
    return re.sub(r"[\W_]|真的|[了的]", "", text.casefold()).rstrip("呀啊啦呢哦哇哟噢呐嘛")


def _question(text):
    return routine.signature(re.sub("好几|什么的", "", text)).question


def _covered(key, source, *, spans=False):
    """短句内不允许跳过人物、地点等实词。跨句比对只用于已核实话题和次数的回顾。"""
    if key == source:
        return True
    if len(source) < len(key) or re.search(r"[不没别未无]", source + key):
        return False
    if not set(_NUMBER.findall(key)) <= set(_NUMBER.findall(source)):
        return False
    if key in source:
        return True
    if not spans:
        # 略去量词、口语重叠、已明确的钟点前缀，不把“我妹妹喜欢”缩成“我喜欢”。
        short = re.sub(r"([一-鿿]{2})\1", r"\1", _CLOCK.sub("", source))
        return key in short or key in short.replace("个", "")
    blocks = SequenceMatcher(None, key, source, autojunk=False).get_matching_blocks()
    return sum(b.size for b in blocks if b.size >= 2) == len(key)


def _span_coverage(text, source):
    """重排参考材料时允许换序。真正删句还要逐字核对顺序。"""
    pairs = {i for i in range(len(text) - 1) if text[i:i + 2] in source}
    return len(pairs | {i + 1 for i in pairs})


@dataclass(frozen=True)
class Recent:
    title: str
    own: tuple[str, ...]
    other: tuple[str, ...]
    group: bool

    def example_risk(self, row):
        """同样贴题时，少选照搬场景或刚说过的话的例句。"""
        text = _key(routine.norm(row["line"]))
        if len(text) < routine.MIN_CHARS:
            return 0.
        sources = (_key(routine.norm(row.get("situation", ""))), *self.own, *self.other)
        covered = max(_span_coverage(text, s) for s in sources)
        return (covered / len(text)) ** 2

    def echo(self, phrase):
        if _BOUND.search(phrase) or _question(phrase):
            return False
        key = _key(phrase.replace(self.title, "你").replace("佳树", "我"))
        key = re.sub(r"^(?:原来|这么说|也就是说|看来)(?:是)?", "", key)
        if len(key) < routine.MIN_CHARS:
            return False
        if any(_covered(key, old) for old in self.own):
            return True
        # 对方说“我”时，佳树接话会说“你”。她自己也有同感是新内容。
        if "我" not in key:
            body = key.removeprefix("你")
            for old in self.other:
                source = old.removeprefix("你")
                if (key.startswith("你") or old.startswith("你")) and body[:2] != source[:2]:
                    continue
                if _covered(body, source):
                    return True
        # 话题提到句首、补上对方说过的次数。要求话题和次数同源，余下内容仍须按顺序命中。
        if not self.own or re.search(r"[我你他她把被给向从到不没别未无]", key):
            return False
        detail = _QUANTITY.search(key)
        if not detail or not any(detail[0] in x and key[:2] in x for x in self.other):
            return False
        rest = key.replace(detail[0], "", 1).replace("很", "")
        return (len(rest) >= routine.MIN_CHARS and rest[:2] in self.own[0]
                and _covered(rest[2:], self.own[0], spans=True))

    def focus(self, plan, retry=False):
        """只收窄写手看到的重复材料。原计划仍供核对、配图和履约使用。"""
        points = []
        for point in plan.get("要表达的", ()):
            kind, _, text = point.partition("：")
            if kind in ("反应", "回应", "安慰") and self.echo(text):
                continue
            points.append(point)
        view = {**plan, "要表达的": points}
        hook = plan.get("要接住的")
        previous = (*self.own, *self.other[1:])
        if not self.group and hook and (points or retry):
            for field in ("局面", "对方需要"):
                value = plan.get(field, "")
                if any(_span_coverage(_key(value), old) >= 4 for old in previous):
                    if field == "局面":
                        view.update(局面=hook, 要接住的="")
                    else:
                        view[field] = value.partition("：")[0]
        return view

    def trim(self, text):
        """返回空串表示整条都在复述，是否重写由现有重试预算决定。"""
        if _BOUND.search(text):
            return text
        out, changed = [], False
        for line in text.splitlines():
            pieces = _BREAK.split(line)
            if any(_LINK.match(p.lstrip()) for p in pieces):
                return text
            kept = "".join(p for p in pieces if not self.echo(p))
            if kept != line:
                changed = True
                kept = kept.strip().rstrip("，,")
                if len(routine.norm(kept.replace(self.title, ""))) < 2:
                    continue
            out.append(kept)
        return "\n".join(out).strip() if changed else text


def recent(ctx, said, plan, *, rich=None, group=False):
    """从本轮已有的对话取样。时间可用时不跨天、不跨过半小时的空档。"""
    title, _, current = said.partition("：")
    if (not title or _REQUEST.search(current) or "（引用" in current
            or any(x.startswith(("回答", "认错", "道歉", "转达", "纠正", "复述")) for x in plan.get("要表达的", ()))):
        return None
    own, other = [], []
    now = None
    for line in reversed((rich or ctx)[-6:]):
        if line.startswith("【"):
            break
        if m := _TIME.match(line):
            minute = int(m[1]) * 60 + int(m[2])
            if now is None:
                now = minute
            if not 0 <= now - minute <= 30:
                break
            line = line[m.end():]
        who, _, text = line.partition("：")
        text = text.removeprefix("@佳树 ")
        if not text or _BOUND.search(text):
            continue
        if who in ("佳树", "佳树(你)"):
            own.append(_key(text.replace(title, "你").replace("佳树", "我")))
        elif who == title and not (group and other and title in ("对方", "身份不明", "学长", "学姐")):
            other.append("" if _question(text) else _key(text.replace("佳树", "你").translate(_SWAP)))
    # 短上下文可能把连发合并，带时间的记录仍是多行，不再按两条消息截断对方。
    return Recent(title, tuple(own[:2]), tuple(other), group)
