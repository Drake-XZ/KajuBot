"""P0 只读盘点。时间窗为北京时间最近 N 个自然日，百分位取最近秩。"""

import json
import math
import sqlite3
import statistics
from contextlib import closing

if __package__:
    from . import memory_replay as replay
else:
    import sys
    from pathlib import Path

    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import memory_replay as replay
from kaju_core import env
from kaju_core.voice import brain
from plugins.kaju_basics.prefix import HEAD


def read(p):
    return json.loads(p.read_text(encoding="utf-8-sig"))


def safety():
    d = env.astrbot_data_dir()
    a = env.kaju_data() / "accounts"
    c = d / "config"

    def plugin(n):
        return read(c / f"astrbot_plugin_{n}_config.json")

    m = plugin("memorix")
    cmd = read(d / "cmd_config.json")
    providers = {x["id"]: x["enable"] for x in cmd["provider"]}
    ids = {"claude_hardys", "claude_hardys_api"}
    labels = {"hardysapi · claude-sonnet-5-5", "hardysapi-api · claude-sonnet-5-5"}
    router = read(a / "model_router.json")
    health = read(a.parent / "cache/model_health.json")
    files = [
        *c.glob("*.json"),
        *a.glob("*.json"),
        d / "cmd_config.json",
        a.parent / "cache/model_health.json",
    ]
    checks = dict(
        feedback_off=m["integration"]["feedback_correction_enabled"] is False,
        fallback_off=m["retrieval"]["search"]["source_empty_fallback"]["enabled"]
        is False,
        supergpt_off=providers.get("claude_supergpt") is False,
        vision_off=providers.get("local_qwen3_vl") is False
        and all(
            plugin("kaju_basics")["media"][i + "_provider_id"] == ""
            for i in ("vision", "gif", "image")
        ),
        hardys_removed=not ids.intersection(providers)
        and not ids.intersection(router["models"])
        and not {i + "_source" for i in ids}.intersection(
            x["id"] for x in cmd["provider_sources"]
        )
        and not labels.intersection(plugin("kaju_style")["rewrite"]["replyer_models"])
        and not any(
            x["name"].split("（")[0] in labels
            for x in read(a / "text_models.json")["keys"]
        )
        and not any(
            ids.intersection(v) for v in read(a / "model_slots.json")["slots"].values()
        )
        and not any(
            x.get("match") in labels
            or (
                x.get("match") in ("hardysapi.com", "api.hardysapi.com")
                and x.get("model") == "claude-sonnet-5-5"
            )
            for n in ("image", "gif", "replyer")
            for x in router["tasks"][n]["models"]
        )
        and not any(
            "#b740f7" in key for n in ("accounts", "slots") for key in health[n]
        ),
        no_bom=all(not p.read_bytes().startswith(b"\xef\xbb\xbf") for p in files),
    )
    if not all(checks.values()):
        raise AssertionError([n for n, v in checks.items() if not v])
    return checks


def inventory(base):
    scopes = {}
    for name in ("aiocqhttp", "qq_2746831953", "webchat"):
        p = base / "memorix/scopes" / name / "metadata/metadata.db"
        # Never open a WAL database without an existing shared-memory index.
        wal = p.with_name(p.name + "-wal")
        if wal.exists() and not p.with_name(p.name + "-shm").exists():
            raise RuntimeError("missing WAL index")
        uri = (
            p.resolve().as_uri() + "?mode=ro" + ("" if wal.exists() else "&immutable=1")
        )
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("begin")

            def count(sql):
                return db.execute("select count(*) from " + sql).fetchone()[0]

            def statuses(table):
                return dict(
                    db.execute(f"select status,count(*) from {table} group by status")
                )

            active = {
                x[0]
                for x in db.execute("select hash from paragraphs where is_deleted=0")
            }
            if name == "aiocqhttp":
                live = active
            scopes[name] = dict(
                active=len(active),
                deleted=count("paragraphs where is_deleted=1"),
                relations=count("relations"),
                without_vector=count(
                    "relations where vector_index is null or vector_index<0"
                ),
                pending=statuses("episode_pending_paragraphs"),
                fact_claims=statuses("fact_claims"),
                feedback=statuses("memory_feedback_tasks"),
            )
    paras = read(base / "memory_weight/state.json")["paras"]
    weight = dict(
        total=len(paras),
        empty_chat=sum(v.get("chat") == "" for v in paras.values()),
        matched=len(live & paras.keys()),
        db_only=len(live - paras.keys()),
        weight_only=len(paras.keys() - live),
    )
    learn = base / "kaju_learn"
    cards = read(learn / "book.json")["book"]["cards"]
    return dict(
        memorix=scopes,
        memory_weight=weight,
        kaju_learn=dict(
            cards=len(cards),
            used=sum(bool(x.get("used")) for x in cards.values()),
            lessons=len(read(learn / "lessons.json")["lessons"]),
            jargon=sum(map(len, read(learn / "jargon.json")["groups"].values())),
        ),
    )


def latency(values):
    v = sorted(x for x in values if isinstance(x, (int, float)))
    return dict(
        n=len(v),
        p50=statistics.median(v) if v else None,
        p90=v[math.ceil(len(v) * 0.9) - 1] if v else None,
        max=max(v, default=None),
    )


def rate(values):
    return dict(
        n=len(values),
        hits=sum(values),
        rate=sum(values) / len(values) if values else None,
    )


def speech(drafts, rows):
    kinds = {r["t"]: r["kind"] for r in rows}
    prompts = {}
    for name in ("群聊", "私聊", "unknown"):
        group = [x for x in drafts if kinds.get(x["t"], "unknown") == name]
        lengths = [len(x["system_prompt"]) for x in group]
        prompts[name] = dict(
            n=len(group),
            median=statistics.median(lengths) if lengths else None,
            max=max(lengths, default=None),
            moved=rate([any(HEAD in t for t in x.get("extra", [])) for x in group]),
        )
    plans = [
        (g.get("plan") or {}).get("回不回")
        for x in rows
        if x["kind"] == "群聊"
        for g in x.get("brain", [])
    ]
    guards = [g for x in rows for g in x.get("guard", [])]
    groups = [x for x in drafts if kinds.get(x["t"]) == "群聊"]
    return dict(
        drafts=len(drafts),
        rewrites=len(rows),
        system_prompt=prompts,
        no_reply=rate([p == "不回" for p in plans if p in ("回", "不回")]),
        guard=dict(
            calls=len(guards),
            ms=latency(g.get("ms") for g in guards),
            errors=sum(bool(g.get("error")) for g in guards),
            blocked=sum(bool(g.get("bad")) for g in guards),
            rejected_turns=sum(x.get("outcome") == "guard_rejected" for x in rows),
        ),
        post_ms=latency(x.get("ms") for x in rows),
        ai_talk_note=rate(
            [any(brain.AI_TALK_NOTE in t for t in x.get("extra", [])) for x in groups]
        ),
        ai_talk_recomputed=rate(
            [
                brain.ai_talk(
                    [x.get("prompt", "")]
                    + [
                        t[-1500:]
                        for t in x.get("extra", [])
                        if brain.AI_TALK_NOTE not in t
                    ]
                )
                for x in groups
            ]
        ),
    )


def baseline(days):
    base = env.kaju_data() / "self"
    style = base / "kaju_style"
    drafts = list(replay.logs(style / "draft_inputs", days))
    rows = list(replay.logs(style / "rewrites", days))
    return dict(
        days=days,
        through=replay.dt.datetime.now(replay.TZ).date().isoformat(),
        safety=safety(),
        **inventory(base),
        speech=speech(drafts, rows),
        memory=replay.replay(days, drafts),
    )


if __name__ == "__main__":
    args = replay.arguments("baseline_p0.json")
    replay.save(args.out, baseline(args.days))
