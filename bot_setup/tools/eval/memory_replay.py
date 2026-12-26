"""离线估计记忆关键词命中率。只导出汇总，不保存样本。"""

import argparse
import datetime as dt
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

if __name__ == "__main__":
    sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from kaju_core import env
from kaju_core.memory import rater, weigh

TZ = dt.timezone(dt.timedelta(hours=8))


def arguments(name):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--out", type=Path, default=env.kaju_data() / "cache/eval" / name)
    a = ap.parse_args()
    if a.days < 1:
        ap.error("days must be positive")
    return a


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf8")


def logs(folder, days, life=False):
    today = dt.datetime.now(TZ).date()
    start = today - dt.timedelta(days=days - 1 + int(life))
    for p in sorted(folder.glob("*.jsonl")):
        if not start.isoformat() <= p.stem <= today.isoformat():
            continue
        if life:
            for row in rater.read_log_lines(str(p)):
                try:
                    yield dict(row, ts=rater.line_time(p.stem, row.get("t"), 5, TZ))
                except (TypeError, ValueError):
                    continue
        else:
            with p.open(encoding="utf-8-sig") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and isinstance(row.get("t"), (int, float)):
                        yield row


HEAD = re.compile(r"^\[发言人：([^，,\]]*)[，,]\s*QQ\s*(\d+)\]\s*")


def whole(s):
    return "\n".join(
        [s.get("system_prompt") or ""]
        + [
            e if isinstance(e, str) else json.dumps(e, ensure_ascii=False)
            for e in (s.get("extra") or [])
        ]
    )


def section(text, mark, stop=r"\n\n【|\Z"):
    i = text.find(mark)
    if i < 0:
        return ""
    m = re.search(stop, text[i + len(mark) :])
    return text[i : i + len(mark) + (m.start() if m else len(text))]


def offered(s):
    """这一轮给她看的记忆：[(来源, 文本)]。"""
    t = whole(s)
    out = []
    mx = section(t, weigh.MEMORIX_MARKER, r"\n\n(?=【(?!长期记忆|人物画像|Memorix))|\Z")
    for h in weigh.parse_hits(mx):
        out.append(("memorix 检索", h["content"]))
    for line in section(mx, "待确认事实线索").splitlines()[1:]:
        if line.strip().startswith("- ") and len(line.strip()) > 3:
            out.append(("memorix 人物线索", line.strip()[2:]))
    for mark, src in (
        ("【铭记在心】", "铭记"),
        ("【还没结果的事】", "还没结果的事"),
        ("【珍藏的文件】", "珍藏"),
    ):
        for line in section(t, mark).splitlines()[1:]:
            if line.strip().startswith("- "):
                out.append((src, line.strip()[2:]))
    cue = section(t, "【触景生情】")
    if cue:
        out.append(("触景生情", cue))
    return out


def her_reply(rows, qq, said, t):
    """对方那句（时间最近、同一个人）之后，同一个聊天里 5 分钟内她发的话。"""
    cand = [
        i
        for i, r in enumerate(rows)
        if str(r.get("u")) == qq and abs(r["ts"] - t) <= 180
    ]
    if not cand:
        return "", ""
    key = said[:8]
    cand.sort(
        key=lambda i: (key not in str(rows[i].get("x", "")), abs(rows[i]["ts"] - t))
    )
    i = cand[0]
    chat, t0 = rows[i].get("c"), rows[i]["ts"]
    out = [
        str(r.get("x", ""))
        for r in rows[i + 1 :]
        if r.get("c") == chat and r.get("u") == "self" and 0 <= r["ts"] - t0 <= 300
    ]
    return "\n".join(out), str(chat)


def replay(days, drafts=None):
    base = env.kaju_data() / "self"
    rows = list(logs(base / "kaju_life/log", days, True))
    if drafts is None:
        drafts = logs(base / "kaju_style/draft_inputs", days)
    turns = []
    for s in drafts:
        m = HEAD.match(s.get("prompt") or "")
        if not m:
            continue
        said = (s.get("prompt") or "")[m.end() :]
        reply, chat = her_reply(rows, m.group(2), said, float(s["t"]))
        if reply:
            turns.append(
                {
                    "t": s["t"],
                    "chat": chat,
                    "said": said,
                    "reply": reply,
                    "items": offered(s),
                    "ctx": " ".join(
                        str(c.get("text", ""))[:200]
                        for c in (s.get("contexts") or [])[-4:]
                    ),
                }
            )
    docs = {txt: weigh.keywords(txt) for tr in turns for _src, txt in tr["items"]}
    common = weigh.common_terms(weigh.doc_freq(list(docs.values())), len(docs))
    per = defaultdict(lambda: {"给了": 0, "用上": 0})
    any_used = 0
    for tr in turns:
        reply_kw = weigh.keywords(tr["reply"])
        echo_kw = weigh.keywords(tr["said"] + " " + tr["ctx"])
        hit = False
        for src, txt in tr["items"]:
            u = weigh.used_terms(docs[txt], reply_kw, echo_kw, common)
            per[src]["给了"] += 1
            if u:
                per[src]["用上"] += 1
                hit = True
        any_used += hit

    for name in (
        "memorix 检索",
        "memorix 人物线索",
        "铭记",
        "还没结果的事",
        "珍藏",
        "触景生情",
    ):
        item = per[name]
        item["avg_injected"] = item["给了"] / len(turns) if turns else None
        item["hit_rate"] = item["用上"] / item["给了"] if item["给了"] else None
    return dict(days=days, turns=len(turns), any_used=any_used, per_source=per)


if __name__ == "__main__":
    args = arguments("memory_replay.json")
    save(args.out, replay(args.days))
