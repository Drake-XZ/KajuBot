import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

SETUP = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SETUP))
from tools.eval import baseline_eval as ev  # noqa: E402


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf8")


class Baseline(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        k = self.k = root / "kaju_data"
        instance = root / "instance"
        self.enterContext(
            patch.dict(
                os.environ,
                KAJU_DATA=str(k),
                KAJU_HOME=str(root),
                ASTRBOT_INSTANCE_DIR=str(instance),
            )
        )
        d = instance / "core/data"
        put(
            d / "cmd_config.json",
            dict(
                provider_sources=[],
                provider=[
                    dict(id=i, enable=False)
                    for i in ("local_qwen3_vl", "claude_supergpt")
                ],
            ),
        )

        def config(name, data):
            put(d / f"config/astrbot_plugin_{name}_config.json", data)

        config(
            "memorix",
            dict(
                integration=dict(feedback_correction_enabled=False),
                retrieval=dict(search=dict(source_empty_fallback=dict(enabled=False))),
            ),
        )
        config("kaju_style", dict(rewrite=dict(replyer_models=[])))
        config(
            "kaju_basics",
            dict(media={i + "_provider_id": "" for i in ("vision", "gif", "image")}),
        )
        put(k / "accounts/model_slots.json", dict(slots={}))
        put(k / "accounts/text_models.json", dict(keys=[]))
        put(
            k / "accounts/model_router.json",
            dict(
                models={},
                tasks={n: dict(models=[]) for n in ("image", "gif", "replyer")},
            ),
        )
        put(k / "cache/model_health.json", dict(accounts={}, slots={}))
        base = k / "self"
        for n in ("aiocqhttp", "qq_2746831953", "webchat"):
            p = base / "memorix/scopes" / n / "metadata/metadata.db"
            p.parent.mkdir(parents=True)
            with closing(sqlite3.connect(p)) as db:
                db.executescript("""
                create table paragraphs(hash,is_deleted);
                insert into paragraphs values('x',0),('y',1),('z',0);
                create table relations(vector_index);
                insert into relations values(null),(0);
                create table episode_pending_paragraphs(status);
                insert into episode_pending_paragraphs values('pending');
                create table fact_claims(status);
                insert into fact_claims values('active');
                create table memory_feedback_tasks(status);
                insert into memory_feedback_tasks values('skipped');
                """)
        put(base / "memory_weight/state.json", dict(paras=dict(x=dict(chat=""))))
        put(base / "kaju_learn/book.json", dict(book=dict(cards=dict(a=dict(used=1)))))
        put(base / "kaju_learn/lessons.json", dict(lessons=[{}]))
        put(base / "kaju_learn/jargon.json", dict(groups=dict(g=[{}])))
        day = dt.datetime.now(ev.replay.TZ).replace(
            hour=12, minute=0, second=0, microsecond=0
        )
        t = day.timestamp()

        def log(folder, *rows):
            p = base / folder / (day.date().isoformat() + ".jsonl")
            p.parent.mkdir(parents=True)
            p.write_text(
                "".join(json.dumps(row) + "\n" for row in rows) + "{", encoding="utf8"
            )

        log(
            "kaju_life/log",
            dict(t="12:00", u="42", x="hello", c="g"),
            dict(t="12:01", u="self", c="g", x="secret_sample"),
        )
        log(
            "kaju_style/draft_inputs",
            dict(
                t=t,
                system_prompt="【铭记在心】\n- secret_sample",
                prompt="[发言人：abc，QQ 42] hello",
                extra=[ev.HEAD, ev.brain.AI_TALK_NOTE],
            ),
            dict(t=t + 1, system_prompt="abc", prompt="", extra=[]),
        )
        log(
            "kaju_style/rewrites",
            dict(
                t=t,
                kind="群聊",
                ms=10,
                brain=[dict(plan={"回不回": "不回"})],
                guard=[dict(ms=4, bad=True), dict(ms=7, error="error")],
            ),
            dict(t=t + 1, kind="私聊", ms=30),
        )

    def test_cli(self):
        for script, target in [
            ("memory_replay", "memory_replay.json"),
            ("baseline_eval", "custom.json"),
        ]:
            path = self.k / "cache/eval" / target
            cmd = [
                sys.executable,
                "-I",
                "-B",
                str(SETUP / f"tools/eval/{script}.py"),
                "--days",
                "1",
            ]
            if script == "baseline_eval":
                cmd += ["--out", str(path)]
            subprocess.run(cmd, check=True, timeout=15)
            self.assertNotIn("secret_sample", path.read_text("utf8"))
        report = ev.read(path)
        self.assertEqual(
            report["memory"], ev.read(path.with_name("memory_replay.json"))
        )
        self.assertEqual(report["memory"]["per_source"]["铭记"]["给了"], 1)
        self.assertEqual(report["memory_weight"]["db_only"], 1)
        self.assertEqual(report["memorix"]["webchat"]["without_vector"], 1)
        self.assertEqual(report["kaju_learn"]["used"], 1)
        s = report["speech"]
        self.assertEqual(s["guard"]["errors"], 1)
        self.assertEqual(s["guard"]["blocked"], 1)
        self.assertEqual(s["post_ms"]["p50"], 20)
        self.assertEqual(s["system_prompt"]["私聊"]["median"], 3)
        self.assertEqual(s["system_prompt"]["群聊"]["moved"]["hits"], 1)
        self.assertEqual(s["ai_talk_note"]["hits"], 1)
        self.assertEqual(s["no_reply"]["hits"], 1)

    def test_unsafe_and_empty(self):
        self.assertEqual(ev.replay.replay(1, [])["turns"], 0)
        p = self.k / "accounts/model_slots.json"
        put(p, dict(slots=dict(memory=["claude_hardys"])))
        with self.assertRaisesRegex(AssertionError, "hardys_removed"):
            ev.safety()
        p.write_text('{"slots":{}}', encoding="utf-8-sig")
        with self.assertRaisesRegex(AssertionError, "no_bom"):
            ev.safety()


if __name__ == "__main__":
    unittest.main()
