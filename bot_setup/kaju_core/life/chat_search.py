"""同会话日志的字面检索。结果中的 * 标记命中行。"""
from dataclasses import dataclass
import json
import re


@dataclass(frozen=True)
class LogQuery:
    chat: str
    keywords: str
    speaker: str = ""
    days: int = 30
    max_hits: int = 8
    budget: int = 3000


@dataclass(frozen=True)
class SearchResult:
    status: str
    text: str = ""
    hits: int = 0

    def render(self):
        return json.dumps(vars(self), ensure_ascii=False)


def search_rows(rows, query):
    if not re.fullmatch(r"[gp]\d+", query.chat or "") or not isinstance(query.keywords, str):
        return SearchResult("error")
    data = [r for r in rows if r.get("c") == query.chat]
    data.sort(key=lambda r: r.get("ts", 0))
    speaker = str(query.speaker or "").strip()
    if speaker in ("佳树", "self"):
        speaker = "self"
    elif speaker and not speaker.isdigit():
        ids = {str(r["u"]) for r in data if r.get("n") == speaker and r.get("u")}
        if len(ids) != 1:
            return SearchResult("ambiguous" if ids else "empty")
        speaker = ids.pop()
    phrase = query.keywords.casefold().strip()
    words = set(phrase.split())
    if not words:
        return SearchResult("empty")
    ranked = []
    for i, row in enumerate(data):
        if speaker and str(row.get("u")) != speaker:
            continue
        text = str(row.get("x") or "").casefold()
        score = sum(w in text for w in words)
        if score:
            ranked.append((phrase in text, score, i))
    if not ranked:
        return SearchResult("empty")
    ranked.sort(reverse=True)
    limit = min(8, max(1, query.max_hits))
    budget = min(3000, query.budget)
    selected, hits = set(), set()
    partial = len(ranked) > limit

    def render(indices, matches):
        lines = []
        last = -1
        for i in sorted(indices):
            r = data[i]
            if last >= 0 and i > last + 1:
                lines.append("…")
            last = i
            who = f"{r.get('n') or '未知'}({r.get('u') or '未知'})"
            stamp = f"{r.get('d', '')} {r.get('t', '')}".strip()
            body = str(r.get("x") or "").replace("\n", " / ")
            lines.append(f"{'*' if i in matches else ' '}[{stamp}] {who} {body}")
        return SearchResult("partial" if partial or any(data[i].get("truncated") for i in indices) else "hit", "\n".join(lines), len(matches))

    for _, _, i in ranked[:limit]:
        if len(render(selected | {i}, hits | {i}).render()) > budget:
            partial = True
            continue
        selected.add(i)
        hits.add(i)
    for distance in (1, 2):
        for _, _, i in ranked[:limit]:
            if i not in hits:
                continue
            for j in (i - distance, i + distance):
                if 0 <= j < len(data) and j not in selected:
                    if len(render(selected | {j}, hits).render()) <= budget:
                        selected.add(j)
                    else:
                        partial = True
    return render(selected, hits)
