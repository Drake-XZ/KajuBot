"""P0-A 离线回归。所有数据都在临时目录。"""
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

SETUP = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SETUP), str(SETUP / "tools")]
from kaju_core import env, people
from kaju_core.senses import perceive
import _astrbot_client as client

with patch.dict(os.environ, ASTRBOT_INSTANCE_DIR=str(SETUP), KAJU_DATA=str(SETUP)):
    import kajudata as kd
    import memes
    import persona


class Safety(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, KAJU_HOME=str(self.root)))
        for name in ("ASTRBOT_INSTANCE_DIR", "ASTRBOT_INSTANCE_ID", "ASTRBOT_URL", "ASTRBOT_DASHBOARD_PASSWORD",
                     "KAJU_DATA", "OLLAMA_URL"):
            os.environ.pop(name, None)
        self.panel = env.kaju_data() / "accounts" / "panel.json"
        self.panel.parent.mkdir(parents=True)

    def configure(self, **values):
        self.panel.write_text(json.dumps(values), encoding="utf-8-sig")

    def test_discovery(self):
        with self.assertRaisesRegex(FileNotFoundError, "ASTRBOT_INSTANCE_DIR.*panel.json"):
            env.astrbot_instance_dir()
        root = self.root / "AstrBot-Data" / "instances"
        for name in ("z", "b"):
            (root / name / "core" / "data").mkdir(parents=True)
        (root / "a").mkdir()
        for bad in ("[", "[]"):
            self.panel.write_text(bad)
            self.assertEqual(env.panel_config(), {})
            self.assertEqual(env.astrbot_instance_dir(), root / "b")
        self.configure(instance_id="z", dashboard_url="http://example.invalid")
        self.assertEqual(env.astrbot_core_dir(), root / "z" / "core")
        self.assertEqual(env.dashboard_url(), "http://example.invalid")
        os.environ["ASTRBOT_INSTANCE_ID"] = "other"
        self.assertEqual(env.astrbot_instance_dir(), root / "other")
        self.configure(astrbot_instance_dir=str(self.root))
        self.assertEqual(env.astrbot_instance_dir(), self.root)
        os.environ.update(ASTRBOT_INSTANCE_DIR=str(root), ASTRBOT_URL="url", OLLAMA_URL="local")
        self.assertEqual(env.astrbot_data_dir(), root / "core" / "data")
        self.assertEqual(env.astrbot_venv_python(), root / "venv" / "Scripts" / "python.exe")
        self.assertEqual((env.dashboard_url(), env.ollama_url()), ("url", "local"))
        del os.environ["KAJU_HOME"]
        self.assertEqual(env.kaju_home(), SETUP.parent)
        os.environ["KAJU_DATA"] = str(root)
        with patch.object(env, "__file__", str(self.root / "kaju_lib" / "kaju_core" / "env.py")):
            self.assertEqual(env.kaju_home(), root.parent)
            self.assertEqual(env.kaju_data(), root)

    def test_password(self):
        for read, error in ((client.dashboard_password, RuntimeError), (persona._password, persona.PersonaError),
                            (memes._password, memes.MemeError)):
            self.configure()
            with self.assertRaisesRegex(error, "panel.json"):
                read()
            self.configure(dashboard_password="fixture")
            self.assertEqual(read(), "fixture")
            with patch.dict(os.environ, ASTRBOT_DASHBOARD_PASSWORD="override"):
                self.assertEqual(read(), "override")
        with patch("urllib.request.urlopen", return_value=io.BytesIO(b'{"data":{"token":"test"}}')) as send:
            self.assertEqual(client.login_token("http://localhost"), "test")
            self.assertEqual(json.loads(send.call_args.args[0].data)["password"], "fixture")

    def backup_paths(self):
        self.enterContext(patch.multiple(kd, BACKUP=self.root / "out", SELF=self.root / "self",
                                        DATA=self.root, PLUGIN_DATA=self.root / "legacy",
                                        ACCOUNTS=self.panel.parent))
        for short in kd.NON_PLUGIN_SELF:
            folder = kd.SELF / short
            folder.mkdir(parents=True)
            (folder / f"{short}.json").write_text("{}")

    def test_manifest_and_wal(self):
        self.backup_paths()
        with closing(sqlite3.connect(self.root / "data_v4.db")) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE t(n)")
            db.execute("INSERT INTO t VALUES (42)")
            db.commit()
            kd.backup_self()
        with zipfile.ZipFile(next(kd.BACKUP.glob("*.zip"))) as archive:
            manifest = json.loads(archive.read("_manifest.json"))
            self.assertEqual(set(manifest["modules"]), {"people", "persona", "kaju_mem"})
            self.assertEqual(manifest["file_count"], len(archive.namelist()) - 1)
            for name in ("self/people/people.json", "self/persona/persona.json", "astrbot/data_v4.db"):
                self.assertEqual(manifest["sha256"][name], hashlib.sha256(archive.read(name)).hexdigest())
            copy = archive.extract("astrbot/data_v4.db", self.root)
        with closing(sqlite3.connect(copy)) as db:
            self.assertEqual(db.execute("SELECT n FROM t").fetchone(), (42,))

    def test_failed_backup(self):
        self.backup_paths()
        for path in (kd.SELF / "persona" / "a.sqlite", self.root / "data_v4.db", kd.ACCOUNTS / "b.sqlite3"):
            with self.subTest(path=path), patch.object(kd, "_sqlite_copy", return_value=False):
                path.touch()
                with self.assertRaisesRegex(RuntimeError, "SQLite"):
                    kd.backup_self(accounts=True)
                self.assertEqual(list(kd.BACKUP.iterdir()), [])
                path.unlink()
        profile = kd.ACCOUNTS / "douyin_profile"
        profile.mkdir()
        (profile / "locked.db").write_bytes(b"raw")
        kd.backup_self(accounts=True)
        with zipfile.ZipFile(next(kd.BACKUP.glob("*.zip"))) as archive:
            self.assertEqual(archive.read("accounts/douyin_profile/locked.db"), b"raw")

    def test_quick_check_rejects_errors(self):
        source, dest = Mock(), Mock()
        dest.execute.return_value.fetchall.return_value = [("corrupt",)]
        with patch.object(sqlite3, "connect", side_effect=[source, dest]):
            self.assertFalse(kd._sqlite_copy(self.root / "source", self.root / "target"))
        source.backup.assert_called_once()
        dest.execute.assert_called_once_with("PRAGMA quick_check")
        source.close.assert_called_once()
        dest.close.assert_called_once()

    def test_cli_corruption(self):
        instance = self.root / "instance"
        data = instance / "core" / "data"
        data.mkdir(parents=True)
        (data / "data_v4.db").write_bytes(b"invalid sqlite" * 200)
        result = subprocess.run([sys.executable, "-B", "-I", str(SETUP / "tools" / "botctl.py"), "backup-self"],
                                env=dict(os.environ, ASTRBOT_INSTANCE_DIR=str(instance)),
                                capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"SQLite", result.stderr)
        self.assertEqual(list((self.root / "_backup").iterdir()), [])

    def test_revocation(self):
        path = self.root / "people.json"
        path.write_text('{"owner":"42","people":{"42":{"accounts":{"bili":"9","qq":"5"}}}}')
        reg = people.People(str(path))
        self.assertEqual(reg.key("unknown", "42"), "unknown_42")
        self.assertFalse(reg.is_owner("unknown", "42"))
        self.assertFalse(reg.is_owner("qq", ""))
        for platform, account in (("bili", "9"), ("qq", "5"), ("qq", "42")):
            self.assertTrue(reg.is_owner(platform, account))
            reg.unlink(platform, account)
            self.assertFalse(reg.is_owner(platform, account))
            self.assertFalse(people.People(str(path)).is_owner(platform, account))
            reg.link("42", platform, account)
            self.assertTrue(reg.is_owner(platform, account))
        reg.unlink("qq", "42")
        reg.set_owner("42")
        self.assertTrue(reg.is_owner("qq", "42"))
        reg.set_owner("douyin_7")
        self.assertFalse(reg.is_owner("douyin", "7"))
        reg.link("douyin_7", "douyin", "7")
        self.assertTrue(reg.is_owner("douyin", "7"))

    def test_identifiers(self):
        # 禁止任何硬编码的实例 UUID，也检查用户标识和 Windows SID。
        forbidden = re.compile(r"S-" r"1-5-|18" r"525|[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", re.I)
        leaks = []
        for path in SETUP.rglob("*"):
            if not path.is_file() or path.suffix.lower() in {".pyc", ".pyo"}:
                continue
            data = path.read_bytes()
            encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
            if forbidden.search(data.decode(encoding, errors="ignore")):
                leaks.append(str(path.relative_to(SETUP)))
        self.assertEqual(leaks, [])


class Video(unittest.IsolatedAsyncioTestCase):
    async def test_omni_first(self):
        senses = perceive.Senses(None, lambda: {})
        senses._omni = AsyncMock(return_value="ok")
        with patch.object(perceive.media, "probe", return_value=(15, False)), \
                patch.object(perceive.media, "grab_scene_frames") as scene, \
                patch.object(perceive.media, "grab_frames") as grid:
            result = await senses._describe_video("key", AsyncMock(return_value=__file__), "user")
            self.assertEqual(result, "ok")
            self.assertEqual(senses._watched["key"]["duration"], 15)
            scene.assert_not_called()
            grid.assert_not_called()

    async def test_close_even_on_error(self):
        for scene in (False, True):
            senses = perceive.Senses(None, lambda: {"video_scene_sampling": scene})
            senses._omni = AsyncMock(return_value="")
            senses._video_captions = AsyncMock(return_value="caption", side_effect=ValueError if scene else None)
            frames = [(i, Image.new("RGB", (2, 2))) for i in range(3)]
            sampler = "grab_scene_frames" if scene else "grab_frames"
            with patch.object(perceive.media, "probe", return_value=(1, False)), \
                    patch.object(perceive.media, sampler, return_value=(frames, 1, False)) as grab:
                task = senses._describe_video("key", AsyncMock(return_value=__file__), "user")
                if scene:
                    with self.assertRaises(ValueError):
                        await task
                else:
                    self.assertIn("caption", await task)
                senses._omni.assert_awaited_once()
                grab.assert_called_once()
                for _, image in frames:
                    with self.assertRaises(ValueError):
                        image.load()


if __name__ == "__main__":
    unittest.main()
