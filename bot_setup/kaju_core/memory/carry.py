"""只保存引用和摘要指纹。正文在使用时重新取。"""
import hashlib
import re
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from .review import SessionKey, same_session


def digest(text):
    return hashlib.sha256(text.strip().encode()).hexdigest()


@dataclass(frozen=True)
class CarryRef:
    paragraph_id: str
    terms: tuple = ()
    fragment_hash: str = ""


@dataclass(frozen=True)
class CarryFrame:
    session: SessionKey
    sender: str
    refs: tuple[CarryRef, ...]
    at: float
    reply_hash: str = ""
    turn_id: str = ""
    anchor: str = ""


@dataclass(frozen=True)
class CarryDecision:
    refs: tuple[CarryRef, ...] = ()
    query_expand: bool = False


class CarryBuffer:
    def __init__(self, ttl=480, capacity=256, clock=time.monotonic):
        self.ttl, self.capacity, self.clock = ttl, capacity, clock
        self.frames = OrderedDict()

    def add(self, frame):
        key = frame.session
        bucket = self.frames.setdefault(key, deque(maxlen=2))
        if not frame.turn_id or not bucket or frame.turn_id != bucket[-1].turn_id:
            bucket.append(frame)
        self.frames.move_to_end(key)
        while len(self.frames) > self.capacity:
            self.frames.popitem(last=False)

    def latest(self, session, now=None):
        bucket = self.frames.get(session)
        if not bucket:
            return None
        age = (self.clock() if now is None else now) - bucket[-1].at
        if not 0 <= age < self.ttl:
            self.frames.pop(session)
            return None
        self.frames.move_to_end(session)
        return bucket[-1]


# 仅允许接续上文的指代和追问词，剩余的新实体或新话题不带入。
_FOLLOW = re.compile(
    r"(?>佳树|那个|这个|这么|这样|上面|那|这|到底|具体|从|个|看见|看到|读到|听到|听说|听|说法|凭|为什么|为啥|"
    r"怎么回事|怎么说|有没有|内容|原句|当时|说啥|提到|印象|翻一下|查到|查查|查一下|查|是否|靠不靠谱|"
    r"多久|之前|哪个|你|她|他|我|刚刚|刚才|说的|说过|是|不是|没|别人|别|乱|再|好好|仔细|想想|想一想|想一下|想|"
    r"记岔|搞混|记反|说反|来着|真的|真|有人|有|吗|呢|啊|呀|么|嘛|吧|了|就|在|的|能|看|一下|给我|把|出来|找到|"
    r"翻翻|怎么|知道|哪|谁|啥|什么|时候|里|儿|来|自|句话|句|条|段|说|教|过|讲|确定|依据|证据|出处|原文|原话|"
    r"来源|可信|消息|记录|聊天|记得|记错|截图|群聊|群|发|时间|还|可以|瞎编|编的|靠谱|属实|确认|核实|现在|后来|当时|以前|做|改成|[？?！!。，,~～\s])+"
)
_SOURCE = re.compile(r"谁|哪|来源|原[文话句]|凭什么|听说|有没有|出处|依据|证据|确定|真|可信|什么时候|说过|教过|"
                     r"记录|记错|记岔|搞混|记反|说反|再想|想想|不是我|我没说|编|靠谱|属实|核实|确认|怎么知道")


def is_followup(text: str) -> bool:
    return len(text) <= 24 and bool(_FOLLOW.fullmatch(text) and (
        _SOURCE.search(text) or re.search(r"(?:现在|后来|以前|当时)(?:呢|怎么样|改成什么)", text)))


def decide_carry(frame, *, session, sender, text, others=0, quoted=False):
    if not frame or not same_session(frame.session, session) or not sender:
        return CarryDecision()
    t = text.strip()
    if not t or t.strip("？?！!。~ ") in ("嗯", "真的假的", "嗯嗯"):
        return CarryDecision()
    if sender == frame.sender:
        if (session.chat.startswith("g") and others > 12) or not is_followup(t):
            return CarryDecision()
    elif not quoted or not _FOLLOW.fullmatch(t):
        return CarryDecision()
    return CarryDecision(frame.refs[:2])
