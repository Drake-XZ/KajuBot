"""只分析句子结构，不改写原文。"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Shape:
    lines: int
    address: str
    first_tail: str
    last_tail: str
    question: str
    frame: str
    transition: str


_END = " \t。！？?!，,、；;：:…~～.「」“”\"'）)】"
_TAG = re.compile(r"(?:&&[^&\n]+&&\s*)+")
_TRANSITION = re.compile(r"^(可是|但是|不过|然而|所以|于是|然后|那就|那你|那|结果|话说|对了)")
_QUESTION = re.compile(r"怎么|为什么|什么|哪[里个儿天样]|谁|多少|几[点个天]|是不是|有没有|要不要|能不能|[吗嘛么]$")
_RHETORICAL = re.compile(r"难道|怎么会|岂不是|怎么可能|不就|不是.+[吗么嘛]|谁会|哪有")
_PARTICLES = "呀啊啦呢吗嘛吧哦哇哟诶噢耶呐"


def _choice(text):
    for match in re.finditer("是(因为)?", text):
        if match.start() and text[match.start() - 1] == "还":
            continue
        left, sep, right = text[match.end():].partition("还是")
        if not sep:
            break
        right = right.lstrip(" ，,").removeprefix("因为")
        if all(re.search(r"[\w]", side.strip(_END + _PARTICLES)) for side in (left, right)):
            return "cause_choice" if match[1] else "choice"
    return ""


def signature(text, *, titles=(), example=False) -> Shape:
    # 只有带空白的斜线是例句分隔符，保留 URL 和路径。
    raw = re.sub(r"[ \t]+/[ \t]+", "\n", text) if example else text
    lines = [s.strip() for s in raw.splitlines() if s.strip(_END) and not _TAG.fullmatch(s.strip(_END))]
    if not lines:
        return Shape(0, "", "", "", "", "", "")
    clean = [s.rstrip(_END) for s in lines]
    first, last = clean[0], clean[-1]
    names = tuple(t for t in titles if t)
    address = "start" if first.startswith(names) else "end" if last.endswith(names) else ""
    frame = _choice("".join(clean))
    question = ""
    if frame:
        question = "choice"
    elif _RHETORICAL.search(last):
        question = "rhetorical"
    elif re.search(r"[?？]", lines[-1]) or _QUESTION.search(last):
        question = "ask"
    transition = _TRANSITION.match(last) if len(lines) > 1 else None
    return Shape(len(lines), address, first[-1] if first[-1] in _PARTICLES else "",
                 last[-1] if last[-1] in _PARTICLES else "", question, frame,
                 transition[1] if transition else "")


def strong_skeleton(shape: Shape) -> str | None:
    if shape.frame in ("cause_choice", "choice"):
        return shape.frame
    if shape.lines == 2 and shape.address == "start":
        if shape.first_tail in ("呀", "啊", "啦") and shape.last_tail in ("呢", "呀"):
            return "address_particles"
        if shape.question in ("rhetorical", "ask"):
            return "address_question"
    return None


def shape_similarity(a: Shape, b: Shape) -> float:
    weights = {"lines": .15, "address": .20, "first_tail": .15, "last_tail": .10,
               "question": .15, "frame": .20, "transition": .05}
    return round(sum(w for k, w in weights.items()
                     if (v := getattr(a, k)) and v not in ("none", "plain", "normal")
                     and v == getattr(b, k)), 10)
