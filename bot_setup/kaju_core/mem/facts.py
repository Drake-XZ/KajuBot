"""Time-scoped facts in the ordinary memory ledger. No separate profile store."""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import re
import time

from ..infra.clock import get_tz
from ..memory import loops, review, weigh
from ..senses.relook import cn_number
from .attribution import evidence_for

# Only attributes with a well-defined cardinality are candidates for replacement.
# Free-form events remain independent. Preferences are single-valued per object.
_FIELDS = {
    "residence": r"居住在?|现居(?:住在)?|住在|住(?!院|宿|店|了|处|过)|常住地(?:是|为)?|搬到",
    "birthday": r"生日(?:是|为|在)?",
    "name": r"名字(?:是|叫)|姓名(?:是|为)|叫",
    "employer": r"(?:工作单位|任职公司|就职单位)(?:是|为)?|就职于",
    "school": r"(?:就读学校|学校)(?:是|为)|就读于",
    "major": r"(?:所学)?专业(?:是|为)",
}
_CORE = re.compile(r"^(?:本人|我)?(?:的)?(?:现在|目前|已经|如今)?(?:的)?")
_STATE = re.compile("|".join(f"(?P<{key}>{pat})" for key, pat in _FIELDS.items()))
_PREF = re.compile(r"(不再喜欢|不喜欢|喜欢|讨厌)(.+)")
_DATE = re.compile(r"(\d{4})[年/-](\d{1,2})[月/-](\d{1,2})")
_NUM = r"[一两二三四五六七八九十]{1,3}"
_AGO = re.compile(rf"(半|{_NUM}|\d{{1,4}})个?(天|周|月|年)前")
_CHANGED = re.compile(r"现在|如今|目前|不再|搬[到家来去]|换[了成到]|改[为成名]|从.{1,10}起")
_CORRECTED = re.compile(r"说错|写错|记错|弄错|搞错|打错|纠正|更正|不是.{1,18}而是")
_STABLE = {"birthday", "name"}
_DAY = 86400


def due_date(source: dict, proposed: str) -> str:
    """A model-supplied year must not override an anchored relative date."""
    text = source["content"]
    day = dt.datetime.fromtimestamp(source["ts"], get_tz()).date()
    if "明年年底" in text:
        return dt.date(day.year + 1, 12, 31).isoformat()
    explicit = _DATE.search(text)
    text = re.sub(_NUM + r"(?=[日号])", lambda m: str(cn_number(m[0]) or m[0]), text)
    if "元旦" in text and not re.search(r"\d+[月日号]", text):
        text = "1月1日"
    try:
        resolved = dt.date(*map(int, explicit.groups())) if explicit else loops.resolve_when(text, day)
    except ValueError:
        return ""
    if resolved:
        return resolved.isoformat()
    candidate = loops.parse_date(proposed)
    return candidate.isoformat() if candidate and candidate >= day else ""


def attribute(text: str, speaker: str = "") -> tuple[str, str]:
    """Return (exclusive attribute, normalized value), or an untyped assertion."""
    plain = re.sub(r"\s+", "", text).removeprefix(speaker).strip("，。!！.：:").casefold()
    value = _CORE.sub("", plain).removesuffix("了")
    if not re.search(r"[,，。;；、/或]|以及|还有|有时|以前|曾经|暂住|出差|旅游|短期|临时", value):
        denial = re.match(r"不(?:再)?(?=(?:居)?住)", value)
        m = _STATE.match(value, denial.end() if denial else 0)
        if m and (tail := value[m.end():]) and len(tail) <= 48:
            if m.lastgroup == "name" and (len(tail) > 16 or re.match(r"[你他她我了个]|做|作", tail)):
                return "", plain
            if m.lastgroup == "residence" and re.search(r"酒店|旅馆|宾馆|民宿|[一二三四五六七八九\d]+晚", tail):
                return "", plain
            return m.lastgroup, "!" + tail if denial else tail
        pref = _PREF.fullmatch(value)
        if pref:
            return "preference:" + pref[2], "+" if pref[1] == "喜欢" else "-"
    return "", plain


FIELD_TERMS = {
    "residence": ("住在哪", "住在", "住哪", "居住", "常住地", "现居", "搬到哪"),
    "name": ("叫什么", "名字", "姓名"),
    "birthday": ("生日",), "major": ("专业",), "school": ("学校",), "employer": ("工作单位", "就职"),
}


def question_topic(query: str) -> tuple[str, str, str]:
    """Identify the field, subject prefix and topic of an attribute question."""
    if not re.search(r"哪|谁|什么|多少|几|记得|[?？吗呢]", query):
        return "", "", ""
    plain = _AGO.sub("", _DATE.sub("", query))
    plain = re.sub(r"现在|目前|以前|之前|当时|昨天|前天|今天|\s+", "", plain)
    plain = re.sub(r"(?:还|仍然|依然)(?=住|喜欢|叫|在)", "", plain)
    for key, terms in FIELD_TERMS.items():
        for term in terms:
            if term in plain:
                return key, plain.partition(term)[0].removesuffix("的"), term
    if pref := _PREF.search(plain.rstrip("吗呢？?")):
        return "preference:" + pref[2].casefold(), plain[:pref.start()], pref[0]
    return "", "", ""


def query_time(query: str, now: float) -> float | None:
    """Explicit past questions only. Trailing dates in ordinary statements are not commands."""
    if not re.search(r"哪|谁|什么|多少|当时|那时|记得|[?？吗]", query):
        return None
    day = dt.datetime.fromtimestamp(now, get_tz()).date()
    match = _DATE.search(query)
    try:
        if match:
            target = dt.date(*map(int, match.groups()))
        elif "昨天" in query or "前天" in query:
            target = day - dt.timedelta(days=1 if "昨天" in query else 2)
        elif m := _AGO.search(query):
            n = 0.5 if m[1] == "半" else cn_number(m[1])
            if not n:
                return None
            if m[2] in ("月", "年") and (n != 0.5 or m[2] == "年"):
                year, month = divmod(day.year * 12 + day.month - 1 - int(n * (12 if m[2] == "年" else 1)), 12)
                target = dt.date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))
            else:
                target = day - dt.timedelta(days=n * {"天": 1, "周": 7, "月": 30}[m[2]])
        else:
            return None
    except ValueError:
        return None
    if target >= day:
        return None
    return dt.datetime.combine(target + dt.timedelta(days=1), dt.time(), get_tz()).timestamp() - 0.001


def strength(item: dict, now: float) -> float:
    """Weight decay at read time, independent of maintenance or bot uptime."""
    kind = item["kind"]
    key = item.get("field", "")
    gravity = item["importance"]
    if key in _STABLE or item.get("duration") == "durable":
        return float(item["retention"])
    if key.startswith("preference:"):
        gravity = 3
    elif kind == "inner_voice":
        gravity = min(gravity, 1)
    elif kind == "person_fact" and not key and re.search(r"今天|此刻|此时|当前|刚才|这会儿", item["content"]):
        gravity = 0
    anchor = max(item["event_ts"], item.get("last_seen") or 0, item.get("last_used") or 0)
    return item["retention"] * weigh.retention({"created": anchor, "g": gravity, "uses": item["uses"]}, now)


def record_keepsake(store, source: dict, text: str, *, quote: str, importance: int, origin: str = "batch_extract") -> str:
    """Only a grounded, scoped user message can supply a reminder."""
    if (not text or not quote or quote not in source["content"] or source["role"] != "user"
            or not source["sender_id"] or source["scope"] == "quarantined"
            or (text not in quote and not review.content_words(text).intersection(review.content_words(quote)))):
        return ""
    chat, ts = source["chat_id"], source["ts"]
    meta = review.classify_keepsake(text, quote, chat, ts, get_tz())
    if meta["kind"] == "one_off" and (date := due_date(source, "")):
        following = dt.date.fromisoformat(date) + dt.timedelta(days=1)
        meta["expires_at"] = max(meta["expires_at"], dt.datetime.combine(following, dt.time(), get_tz()).timestamp())
    key = (source["platform"], chat, source["scope"], source["sender_id"], text, meta["expires_at"])
    kid = "ks_" + hashlib.sha1(json.dumps(key).encode()).hexdigest()[:14]
    return store.memories.upsert(
        mem_id=kid, kind="keepsake", content=text, summary=quote[:160], platform=source["platform"],
        chat_id=chat, owner_qq=source["sender_id"], privacy_scope=source["scope"], importance=importance,
        source_ref=f"{origin}:{chat}", evidence=evidence_for(source, quote), meta=meta, event_ts=ts,
    )


def record_fact(store, source: dict, fact: str, *, importance: int = 2, origin: str = "batch_extract") -> str:
    """The batch and explicit tools share one atomic and replay-safe write path."""
    owner, name = source["sender_id"], source["sender_name"]
    platform, chat, scope = source["platform"], source["chat_id"], source["scope"]
    if not owner or source["role"] != "user" or not fact.strip() or scope == "quarantined":
        return ""
    key, value = attribute(fact, name)
    ended = key == "residence" and value.startswith("!")
    ts = source["ts"]
    evidence = evidence_for(source)
    ids = evidence[0]["msg_ids"]
    ref = f"{platform}:{chat}:{scope}:{source['id']}:{fact}"
    mid = "pf_" + hashlib.sha1(ref.encode()).hexdigest()[:14]
    repo = store.memories
    proof = dict(evidence_msg_id=",".join(map(str, ids)), evidence_text=source["content"], actor="fact_review")
    with store.db.transaction() as conn:
        if prior := repo.get(mid):
            return mid if prior["status"] in ("active", "faded", "disputed") else ""
        if conn.execute("SELECT 1 FROM tombstones WHERE target_type='memory' AND target_id=?", (mid,)).fetchone():
            return ""
        rows = conn.execute("""
            SELECT * FROM memories WHERE kind='person_fact' AND platform=? AND chat_id=?
            AND privacy_scope=? AND owner_qq=? AND is_subjective=0 AND superseded_by=''
            AND status IN ('active','faded','disputed') AND json_extract(evidence_json,'$[0].sender_id')=owner_qq
            ORDER BY event_ts DESC
        """, (platform, chat, scope, owner))
        previous = []
        for row in rows:
            old = repo._row(row)
            a, v = attribute(old["content"], old["evidence"][0].get("sender_name", ""))
            if a != key or (not key and (v != value or abs(ts - old["event_ts"]) > _DAY)):
                continue
            if ended and v not in (value, value[1:]):
                continue
            if old["meta"].get("expires_at") and old["meta"]["expires_at"] <= ts:
                continue
            if ts < max(old["event_ts"], old["meta"].get("last_seen", 0)):
                return ""
            if old["status"] != "disputed" and (v == value or (key == "residence" and v.startswith(value))):
                prior = old["evidence"][0]["msg_ids"]
                if not set(ids).issubset(prior):
                    old["evidence"][0].update(msg_ids=list(dict.fromkeys([*prior, *ids])), sender_name=name)
                    conn.execute("""UPDATE memories SET evidence_json=?, importance=max(importance,?),
                        meta_json=json_set(meta_json,'$.last_seen',?), updated_at=? WHERE id=?""",
                        (json.dumps(old["evidence"], ensure_ascii=False), importance, ts, time.time(), old["id"]))
                return old["id"]
            previous.append((old, v))

        if ended and not previous:
            return ""
        if previous:
            old, v = previous[0]
            correction = bool(_CORRECTED.search(source["content"]))
            detail = key == "residence" and value.startswith(v)
            transition = ended or v.startswith("!") or _CHANGED.search(source["content"])
            change = bool(not correction and not detail and old["status"] != "disputed"
                          and key not in _STABLE and ts > old["event_ts"] and transition)
            if correction or change or (detail and old["status"] != "disputed"):
                reason = "state_change" if change else "fact_correction" if correction else "fact_detail"
                return_id = ""
                for item, _ in previous:
                    return_id = repo.supersede(
                        item["id"], fact, reason=reason, evidence=evidence, changed=change, meta={"last_seen": ts},
                        event_ts=ts if change else old["event_ts"], replacement_id=return_id, **proof,
                    )
                return return_id
            for item, prior_value in previous:
                if item["status"] == "disputed" and prior_value == value:
                    return item["id"]
                repo.withdraw(item["id"], reason="conflicting_value", disputed=True, **proof)
        return repo.upsert(
            mem_id=mid, kind="person_fact", content=fact, platform=platform, chat_id=chat,
            owner_qq=owner, privacy_scope=scope, importance=importance, evidence=evidence,
            status="disputed" if previous else "active", source_ref=f"{origin}:{chat}", event_ts=ts,
        )
