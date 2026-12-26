"""重想时只识别群聊记录核实请求。这里不访问聊天记录或模型。"""
from dataclasses import dataclass
import hashlib
import json
import re


@dataclass(frozen=True)
class VerifyIntent:
    kind: str
    message_ids: tuple[str, ...]
    query: str
    speaker: str = ""
    required: bool = True


@dataclass(frozen=True)
class VerificationResult:
    status: str
    text: str
    hits: int
    query: str


def message_id(row):
    if row.get("i") is not None and row["i"] != "":
        return str(row["i"])
    fields = [row.get(k) for k in ("c", "mid", "d", "t", "ts", "u", "x")]
    return "log:" + hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()[:24]


_CHECK = re.compile(
    r"(?:谁|哪位|哪天|什么时候|几号)(?:在群里|之前|当时)?(?:说|提|发)(?:过|的|了)(?!算)"
    r"|(?:查查?|翻翻?|搜搜?|看看?|核实|确认)(?:一[下查翻看搜]|下)?(?:之前的?)?(?:群里?的?)?(?:聊天的?|群聊|@?[\w·-]{1,16}的聊天)?记录"
    r"|(?:查|翻|搜|核实|确认).{0,12}(?:说过|发过|提过|原话|出处|来源)")
_QUOTE = re.compile(r'[“「『"]([^”」』"]+)[”」』"]')
_SPEAKER = re.compile(r"(?:^|[\s，,：:])@?([\w·-]{1,16}?)(?:之前|当时|到底|有没有|是)?(?:哪天|什么时候|几号)?(?:说|提|发)(?:过|的|了)?")
_EDGE = " \t\n，。！？、,.:：?！~～吗呢呀啊"


def _keywords(row, plan):
    raw = str(row.get("x") or "")
    text = re.sub(r"^(?:@?小?佳树|请|帮我|你再想想|你再|麻烦你?|再|你|查一下|翻一下|搜一下|翻翻|看看|查查|核实一下|[ ，,：:])+",
                  "", raw).strip(_EDGE)
    owner = re.match(r"^@?([\w·-]{1,16}?)的聊天记录", text)
    if owner and owner[1] in ("之前", "群", "群里"):
        owner = None
    if owner:
        text = text[owner.end():].strip(_EDGE)
    text = re.sub(r"^(?:之前的?)?(?:群里?的?)?(?:聊天|群聊)?记录[里中]?", "", text).strip(_EDGE)
    match = _SPEAKER.search(text)
    speaker = owner[1] if owner else match[1] if match else ""
    if re.search(r"谁|哪位|哪天|什么时候|几号", speaker) or speaker in ("是", "这", "这是", "你再想想"):
        speaker = ""
    if speaker == "我":
        speaker = str(row.get("u") or "")
    quoted = _QUOTE.search(raw)
    if quoted:
        return quoted[1], speaker
    if isinstance(row.get("q"), dict) and row["q"].get("x"):
        return str(row["q"]["x"]), speaker
    if match and speaker and not owner:
        text = text[match.end():]
    text = re.sub(r"(?:这句(?:话)?|这个|那句(?:话)?|到底|究竟)?是?(?:谁|哪位|哪天|什么时候|几号)(?:说|提|发)(?:过|的|了)?",
                  "", text).strip(_EDGE)
    if text and text not in ("这", "那", "这话", "这事", "这句话", "是谁", "一下", "什么", "昨天", "之前"):
        return text, speaker
    for key in ("要表达的", "要接住的", "局面", "背景"):
        values = plan.get(key) or []
        for item in values if isinstance(values, list) else [values]:
            value = str(item).split("：", 1)[-1].strip(_EDGE)
            if q := _QUOTE.search(value):
                return q[1], speaker
            value = re.split(r"说过?|提过|问过?|发过", value)[-1].strip(_EDGE)
            if value:
                return value, speaker
    return "", speaker


def requests_check(row):
    return bool(_CHECK.search(str(row.get("x") or "")))


def directed(row):
    return row.get("am") or "佳树" in str(row.get("x") or "")


def replan_batch(rows):
    """保留最近八条，必要时为最后一次点名核实让出一条。"""
    batch = rows[-8:]
    for row in reversed(rows):
        if directed(row) and requests_check(row):
            if row not in batch:
                batch = [row, *batch[-7:]]
            break
    return batch


def verification_intent(new_rows, plan) -> VerifyIntent | None:
    """一次只查一个主题。同主题的追问共享结果，其他请求留待处理。"""
    requests = [r for r in new_rows if requests_check(r)]
    if not requests:
        return None
    target = next((r for r in reversed(requests) if directed(r)), requests[-1])
    query, speaker = _keywords(target, plan)
    ids = tuple(message_id(r) for r in requests if _keywords(r, plan) == (query, speaker))
    return VerifyIntent("chat", ids, query[:200], speaker)
