"""聊天来源、纠正证据和有效期。时间均为 Unix 秒。"""
import datetime as dt
import hashlib
import re
from dataclasses import dataclass

from . import weigh


@dataclass(frozen=True)
class SessionKey:
    umo: str
    chat: str
    cid: str


def chat_key(group_id, sender_id):
    key = f"g{group_id}" if group_id else f"p{sender_id}"
    return key if re.fullmatch(r"[gp]\d+", key) else ""


def same_session(a, b):
    return bool(a and b and a.umo and re.fullmatch(r"[gp]\d+", a.chat) and a.cid and a == b)


def resolve_source_chat(source, evidence):
    bits = str(source).split(":")
    key = bits[1] if len(bits) > 1 else bits[0]
    if re.fullmatch(r"[pg]\d+", key):
        return key
    if not key.isdigit():
        return ""
    matches = {r.get("c") if isinstance(r, dict) else r for r in evidence}
    choices = {f"g{key}", f"p{key}"} & matches
    return choices.pop() if len(choices) == 1 else ""


def revision(doc):
    return hashlib.sha256(repr(tuple(doc.get(k) for k in
        ("source", "created", "start", "end", "content", "revision"))).encode()).hexdigest()


def eligibility(doc, state, now, cfg):
    if state.get("status") == "disputed":
        return "disputed"
    if state.get("g") is not None:
        return "rated"
    created = doc.get("created") or state.get("first_seen") or now
    due = state.get("eligible_at", created + float(cfg.get("cooling_seconds", 900)))
    if not cfg.get("enable", True):
        due = created
    return "cooling" if now < max(due, state.get("retry_at", 0)) else "ready"


def allow_recall(state):
    return (state or {}).get("status") != "disputed"


def allow_credit(state):
    return allow_recall(state) and (state or {}).get("status") != "cooling"


def allow_protect(state):
    return allow_credit(state) and state.get("g") is not None


CORRECTION = re.compile(r"不是我|我没说|没说过|不是.{1,12}说的|说反了|搞反了|记反了|记错|弄错|搞错|说错|认错|张冠李戴|串人|纠正|不对[，,。！!]|不是.{1,20}是")
ATTRIBUTION = re.compile(r"不是我[，,。！! ]|不是我$|不是我说|我没说|说反了|记反了|张冠李戴|认错人|串人|搞反了|不是.{1,12}说的")


def correction_rows(rows, *, chat, start, end):
    return [r for r in rows if chat and r.get("c") == chat and start <= r.get("ts", 0) <= end
            and r.get("u") not in (None, "", "self") and r.get("x")]


def content_words(text):
    return weigh.keywords(text) - {"佳树", "群里", "刚才", "这个", "不是", "说的", "聊天", "自己", "希望", "记住"}


def correction_evidence(doc, rows, *, chat, now):
    end = doc.get("end") or doc["created"]
    if not chat or resolve_source_chat(doc["source"], [chat]) != chat:
        return []
    body = doc["content"]
    hits = []
    for r in correction_rows(rows, chat=chat, start=end - 59, end=now):
        text = r["x"]
        if not CORRECTION.search(text):
            continue
        q = (r.get("q") or {}).get("x", "")
        uid = str(r.get("u") or "")
        named = bool((r.get("n") and r["n"] in body) or (uid and re.search(r"(?<!\d)" + re.escape(uid) + r"(?!\d)", body)))
        overlap = content_words(body) & content_words(CORRECTION.sub(" ", text) + " " + q)
        if overlap or (q and len(q) >= 3 and q in body) or (
                named and (ATTRIBUTION.search(text) or r.get("am")) and r["ts"] <= end + 1800):
            hits.append(str(r.get("mid") or r.get("i") or f"{r['ts']}:{r['u']}"))
    return list(dict.fromkeys(hits))


_DATE = re.compile(r"(?:(\d{4})[年/-])?(\d{1,2})[月/-](\d{1,2})(?:日|号)?|大后天|后天|明天|明早|明晚|今天|今晚|今早|昨晚|昨天")
_TEMP = re.compile(r"提醒|到时|记得(?:发|做|带|去|看|查|买)|待办|限于|暂时|这回|今晚|稍晚|等下|一会|回头帮|帮我(?:把|拿|催|转|订|约)|只限|这次|本次|临时|等会|稍后|待会|一会儿|现在帮|马上|这周|本周|下周|限时|截止|帮我(?:发|查|看|买|问|找)|先别|过会|分钟后|小时后")
_LONG = re.compile(r"以后|永远|一直|长期|每[天周年月晚]|称呼|叫我|规矩|喜欢|讨厌|习惯|生日|真心|肺腑")


def classify_keepsake(memory, quote, chat, created, tz):
    text = f"{quote} {memory}"
    day = dt.datetime.fromtimestamp(created, tz).date()
    dates = list(_DATE.finditer(quote or ""))
    if not dates:
        dates = list(_DATE.finditer(memory or ""))
    expires = None
    recurring = re.search(r"每[天周年月晚]|从.{0,10}起", text)
    if recurring or ("生日" in text and not _TEMP.search(text)):
        kind = "durable"
    elif dates:
        m = dates[-1]
        try:
            if m[2]:
                due = dt.date(int(m[1] or day.year), int(m[2]), int(m[3]))
                if not m[1] and due < day and (day - due).days > 180:
                    due = due.replace(year=day.year + 1)
            else:
                offset = {"大后天": 3, "后天": 2, "昨天": -1, "昨晚": -1}.get(m[0], int(m[0].startswith("明")))
                due = day + dt.timedelta(days=offset)
            # 无时分的截止日包含当天，次日零点起再留 24 小时。
            clock = re.search(r"(下午|晚上|上午)?(\d{1,2})[:：点时](\d{1,2})?", text)
            if clock:
                hour = int(clock[2])
                if clock[1] in ("下午", "晚上") and hour < 12:
                    hour += 12
                cutoff = dt.datetime.combine(due, dt.time(hour, int(clock[3] or 0)), tz)
            else:
                cutoff = dt.datetime.combine(due + dt.timedelta(days=1), dt.time(), tz)
            expires = cutoff.timestamp() + 86400
        except ValueError:
            expires = created + 172800
        kind = "one_off"
    elif _TEMP.search(text):
        kind, expires = "one_off", created + 172800
    elif _LONG.search(text):
        kind = "durable"
    else:
        kind = "uncertain"
        if chat.startswith("g"):
            expires = created + 7 * 86400
    return {"kind": kind, "expires_at": expires}


def keepsake_active(k, now, *, for_injection=True):
    if any(k.get(flag) for flag in ("removed", "superseded", "retired")):
        return False
    return not for_injection or k.get("expires_at") is None or now < k["expires_at"]
