"""佳树的数据：部署 kaju_core、清缓存（clean-cache）、备份她本人（backup-self）。
（11-08 的一次性搬家 migrate 11-18 整理时删了，旧版在 _backup\archive-20261118.zip）

kaju_data 的排法见 bot_setup\\kaju_core\\paths.py。由 botctl.py 调用，只用标准库。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _astrbot_client import env

SETUP = Path(__file__).resolve().parent.parent
HOME = env.kaju_home()
KAJU = env.kaju_data()
SELF, ACCOUNTS, CACHE = KAJU / "self", KAJU / "accounts", KAJU / "cache"
INSTANCE = env.astrbot_instance_dir()
DATA = INSTANCE / "core" / "data"
PLUGIN_DATA = DATA / "plugin_data"
LIB = DATA / "kaju_lib"                               # 部署好的 kaju_core 在 LIB\kaju_core
SITE = INSTANCE / "venv" / "Lib" / "site-packages"
BACKUP = HOME / "_backup"

NON_PLUGIN_SELF = ("people", "persona", "kaju_mem")
DB_EXTS = (".db", ".sqlite", ".sqlite3")
THIRD_PARTY = {"memorix": "astrbot_plugin_memorix", "meme_manager": "meme_manager"}
LOGINS = ["bili_login.json", "douyin_login.json", "douyin_profile"]  # 原来在 kaju_basics 的数据目录里
# 浏览器资料夹里的缓存（删了浏览器会自己重建；登录在 Default\Network\Cookies 等处，不在这些里面）
CHROME_CACHES = ["Default/Cache", "Default/Code Cache", "Default/GPUCache", "Default/DawnGraphiteCache",
                 "Default/DawnWebGPUCache", "Default/Service Worker/CacheStorage", "Default/Service Worker/ScriptCache",
                 "GrShaderCache", "GraphiteDawnCache", "ShaderCache", "GPUPersistentCache",
                 "component_crx_cache", "extensions_crx_cache"]


def _own_plugins() -> list[str]:
    return sorted(p.name for p in (SETUP / "plugins").iterdir() if (p / "main.py").exists())


def _legacy(short: str) -> Path:
    return PLUGIN_DATA / (THIRD_PARTY.get(short) or "astrbot_plugin_" + short)


def _is_link(p: Path) -> bool:
    return os.path.isjunction(p) or p.is_symlink()


def _mb(n: int) -> str:
    return f"{n / 1048576:.1f} MiB"


def keeper_running() -> list[int] | None:
    """返回抖音常驻浏览器进程号，查不到进程状态时返回 None。"""
    ps = ("Get-CimInstance Win32_Process -Filter \"name='chrome.exe'\" -ErrorAction Stop | "
          "Where-Object { $_.CommandLine -like '*douyin_profile*' } | ForEach-Object { $_.ProcessId }")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             encoding="oem", errors="replace", timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    pids = [int(x) for x in out.split() if x.isdigit()]
    port = _keeper_port() if not pids else 0
    if port:
        import socket

        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return None  # 端口还开着，但未能从进程列表确认浏览器身份。
        except ConnectionRefusedError:
            pass
        except OSError:
            return None
    return pids


def _keeper_port() -> int:
    for p in (ACCOUNTS / "douyin_login.json", _legacy("kaju_basics") / "douyin_login.json"):
        try:
            return int((json.loads(p.read_text(encoding="utf-8")).get("keeper") or {}).get("port") or 0)
        except (OSError, ValueError):
            continue
    return 0


# ---------------------------------------------------------------- deploy

# 哪一块由哪些插件用（热重载那些插件，它们开头的 kaju_core.fresh / kaju_platforms.fresh 就会换上新的）
AREA_PLUGINS = {
    "heart": ["kaju_heart"],
    "memory": ["memory_weight", "kaju"],
    "learn": ["kaju_learn", "kaju_style"],
    "life": ["kaju_life"],
    "voice": ["kaju_style", "kaju"],
    "mem": ["kaju"],
}
PLATFORM_PLUGINS = {"bili": ["kaju_basics", "kaju_dm"], "douyin": ["kaju_basics", "kaju_dm"],
                    "shared": ["kaju_basics", "kaju_dm"], "qq": ["kaju_heart"], "dm": ["kaju_dm"]}
# 部署到 kaju_lib 的几个包：(名字, 块 → 插件)。块以外的顶层文件改了要重启 AstrBot
LIBS = [("kaju_core", AREA_PLUGINS), ("kaju_astr", {}), ("kaju_platforms", PLATFORM_PLUGINS)]


def _core_changes(src: Path, dst: Path) -> tuple[set[str], list[str]]:
    """Return changed packages and top-level files, including additions and deletions."""
    def files(root: Path) -> dict[str, bytes]:
        out = {}
        if root.exists():
            for f in root.rglob("*"):
                if f.is_file() and "__pycache__" not in f.parts and f.name != "_root.py":
                    out[f.relative_to(root).as_posix()] = f.read_bytes()
        return out
    a, b = files(src), files(dst)
    changed = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)}
    areas = {k.split("/", 1)[0] for k in changed if "/" in k}
    top = sorted(k for k in changed if "/" not in k)
    return areas, top


def deploy_core() -> list[str] | None:
    """Return affected plugins, or None when this update requires a full host restart."""
    plugins: set[str] = set()
    restart: list[str] = []
    said = []
    for name, users in LIBS:
        src, dst = SETUP / name, LIB / name
        if not src.exists():
            continue
        areas, top = _core_changes(src, dst)
        # Preserve unchanged packages' mtimes. fresh() uses them to detect a changed package.
        for part in ([""] if top or not dst.exists() else sorted(areas)):
            source, target = src / part, dst / part
            if target.exists():
                shutil.rmtree(target)
            if source.is_dir():
                shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__", "_root.py"),
                                copy_function=shutil.copy)
        if name == "kaju_core":
            root = dst / "_root.py"
            value = f'ROOT = r"{KAJU}"\n'
            if not root.is_file() or root.read_text(encoding="utf-8") != value:
                top.append("_root.py")
                root.write_text(value, encoding="utf-8")
        for a in sorted(areas):
            if a in users and (src / a / "__init__.py").is_file():
                plugins.update(users[a])
            else:  # 未明确支持热更新的模块（含账本、共享服务、宿主适配器）一律重启
                top.append(a)
        restart += [f"{name}/{t}" for t in top]
        said.append(f"{name}：{'、'.join(sorted(areas.union(top))) or '没改'}")
    pth = SITE / "kaju_core.pth"
    if not pth.exists() or pth.read_text(encoding="utf-8").strip() != str(LIB):
        pth.write_text(str(LIB) + "\n", encoding="utf-8")
        restart.append(pth.name)
    plugins_l = sorted(plugins)
    print(f"已部署到 {LIB}（数据根 {KAJU}）。改了——{'；'.join(said)}"
          + (f"；--reload 会重载 {'、'.join(plugins_l)}" if plugins_l and not restart else ""))
    if restart:
        print(f"  注意：{'、'.join(restart)} 改了，热重载换不了，要重启 AstrBot 才生效")
        return None
    return plugins_l


# ---------------------------------------------------------------- clean-cache

def _old_files(folder: Path, older_than: float, skip: tuple[str, ...] = ()) -> list[tuple[Path, os.stat_result]]:
    out = []
    try:
        if folder.resolve() != folder.absolute():
            return out
    except OSError:
        return out
    cutoff = time.time() - older_than
    for root, dirs, files in os.walk(folder):
        parent = Path(root)
        dirs[:] = [d for d in dirs if (parent != folder or d not in skip) and not _is_link(parent / d)]
        for name in files:
            if parent == folder and name in skip:
                continue
            p = parent / name
            try:
                info = p.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_mtime <= cutoff:
                    out.append((p, info))
            except OSError:
                pass
    return out


def _profile() -> Path:
    p = ACCOUNTS / "douyin_profile"
    return p if p.exists() else _legacy("kaju_basics") / "douyin_profile"


def clean_cache(dry: bool = False, everything: bool = False) -> None:
    """清理可重建缓存，浏览器停用后才清它的缓存，保留运行状态和登录文件。"""
    pids = keeper_running()
    skip = ("gpu_busy", "model_health.json")
    if pids != []:
        skip += ("douyin_chrome",)
        state = f"开着（进程 {pids}）" if pids else "状态无法确认"
        print(f"抖音常驻浏览器{state}，跳过浏览器缓存")
    memes = SELF / "meme_manager"
    if not memes.exists():
        memes = _legacy("meme_manager")
    groups = [
        ("kaju_data\\cache", _old_files(CACHE, 0 if everything else 600, skip)),
        ("AstrBot temp（一天前的）", _old_files(DATA / "temp", 86400)),
        ("表情包插件 temp（一天前的）", _old_files(memes / "temp", 86400)),
    ]
    if pids == []:
        prof = _profile()
        browser_files = [item for c in CHROME_CACHES for item in _old_files(prof / c, 0)]
        groups.append(("抖音浏览器资料夹缓存", browser_files))
    total = 0
    for title, items in groups:
        count = size = 0
        for p, info in items:
            if not dry:
                try:
                    current = p.lstat()
                    if p.resolve() != p.absolute() or (current.st_ino, current.st_mtime_ns, current.st_size) != (
                        info.st_ino, info.st_mtime_ns, info.st_size
                    ):
                        continue
                    p.unlink()
                except OSError:
                    continue
            count += 1
            size += info.st_size
        total += size
        print(f"{title}: {count} 项，{_mb(size)}")
        if count < len(items):
            print(f"  有 {len(items) - count} 项发生变化或无法删除")
    print(("会清掉" if dry else "清掉了") + f" 一共 {_mb(total)}")


# ---------------------------------------------------------------- backup-self

def _sqlite_copy(src: Path, dst: Path, timeout: float = 30) -> bool:
    """分批在线备份。超时或校验失败时不再使用此副本。"""
    deadline = time.monotonic() + timeout

    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"SQLite 备份超时：{src}")

    with closing(sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as con:
        with closing(sqlite3.connect(dst)) as out:
            con.backup(out, pages=256, progress=progress, sleep=0.05)
            return out.execute("PRAGMA quick_check").fetchall() == [("ok",)]


def _snapshot(src: Path, tmp: Path) -> Path:
    dst = tmp / "snapshot.db"
    dst.unlink(missing_ok=True)
    try:
        if _sqlite_copy(src, dst):
            return dst
    except (sqlite3.Error, OSError) as exc:
        raise RuntimeError(f"SQLite 备份失败：{src}（{exc}）") from exc
    raise RuntimeError(f"SQLite 备份或 quick_check 失败：{src}")


def _walk_error(error):
    raise error


def _add_tree(z: zipfile.ZipFile, folder: Path, arc: str, skip=(), tmp: Path | None = None) -> int:
    """只有浏览器资料目录允许直接存放被锁定的数据库。"""
    n = 0
    for root, dirs, files in os.walk(folder, onerror=_walk_error):
        rel_root = Path(root).relative_to(folder)
        dirs[:] = [d for d in dirs if d != "__pycache__" and (rel_root / d).as_posix() not in skip]
        for f in files:
            p = Path(root) / f
            rel = (rel_root / f).as_posix()
            if f.endswith(("-wal", "-shm", "-journal")) or f in ("LOCK", "lockfile", "SingletonLock") or rel in skip:
                continue
            name = f"{arc}/{rel}"
            browser = arc == "accounts/douyin_profile" and tmp is None
            if p.suffix.lower() in DB_EXTS and not browser:
                if tmp is None:
                    raise RuntimeError(f"SQLite 备份缺少临时目录：{p}")
                p = _snapshot(p, tmp)
            try:
                z.write(p, name)
                n += 1
            except OSError as exc:
                if not browser:
                    raise
                print(f"  没备份上 {p}: {exc}")
    return n


def backup_self(accounts: bool = False) -> None:
    BACKUP.mkdir(exist_ok=True)
    now = dt.datetime.now().astimezone()
    out = BACKUP / f"self-{now:%Y%m%d-%H%M%S-%f}.zip"
    with tempfile.TemporaryDirectory(dir=BACKUP) as td:
        tmp = Path(td)
        partial = tmp / "pending.zip"
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            counts = _write_backup(z, tmp, accounts)
        with zipfile.ZipFile(partial, "a") as z:
            _write_manifest(z, now, accounts, counts)
        partial.replace(out)
    print(f"备份好了：{out}（{_mb(out.stat().st_size)}）" + ("，含登录和 API key，别外传" if accounts else ""))


def _write_backup(z, tmp, accounts):
    counts = {}
    for short in _own_plugins() + list(THIRD_PARTY) + list(NON_PLUGIN_SELF):
        folder = SELF / short if (SELF / short).exists() else _legacy(short)
        if folder.exists():  # 没 migrate 之前登录还在 kaju_basics 里：不算她本人，跳过（--accounts 另外放）
            counts[short] = _add_tree(z, folder, f"self/{short}", tmp=tmp,
                                      skip={"temp", "web_import_tmp", *LOGINS})
    db = DATA / "data_v4.db"
    if db.exists():
        z.write(_snapshot(db, tmp), "astrbot/data_v4.db")
    cfg = DATA / "config"
    names = {f"astrbot_plugin_{s}_config.json" for s in _own_plugins()} | \
            {f"{v}_config.json" for v in THIRD_PARTY.values()}
    for p in sorted(cfg.glob("*.json")) if cfg.exists() else []:
        if p.name in names:
            z.write(p, f"astrbot/config/{p.name}")
    if accounts:  # 浏览器资料夹里的库被 Chrome 锁着：直接拷文件（tmp=None），不走 sqlite backup
        if ACCOUNTS.exists():
            _add_tree(z, ACCOUNTS, "accounts", skip={"douyin_profile"}, tmp=tmp)
            profile = ACCOUNTS / "douyin_profile"
            if profile.is_dir():
                _add_tree(z, profile, "accounts/douyin_profile", skip=CHROME_CACHES, tmp=None)
        else:  # 还没 migrate：登录在 kaju_basics 的目录里
            basics = _legacy("kaju_basics")
            for f in LOGINS:
                p = basics / f
                if p.is_file():
                    z.write(p, f"accounts/{f}")
                elif p.is_dir():
                    _add_tree(z, p, f"accounts/{f}", skip=CHROME_CACHES, tmp=None)
        if (DATA / "cmd_config.json").exists():
            z.write(DATA / "cmd_config.json", "astrbot/cmd_config.json")
    z.writestr("_说明.txt", (
        f"佳树本人的备份 {dt.datetime.now():%Y-%m-%d %H:%M}\n"
        "self/        = kaju_data\\self（每个插件一个目录）\n"
        "astrbot/     = data_v4.db（人格、聊天记录）+ 插件配置\n"
        + ("accounts/    = 登录（有 Cookie，别外传）+ cmd_config.json（有 API key）\n" if accounts else "")
        + "恢复：停机器人 → 解到对应位置 → 启动。\n"
        + json.dumps(counts, ensure_ascii=False)))
    return counts


def _write_manifest(z, now, accounts, counts):
    hashes = {}
    for name in z.namelist():
        if name.lower().endswith((*DB_EXTS, ".json")):
            with z.open(name) as stream:
                digest = hashlib.sha256()
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
                hashes[name] = digest.hexdigest()
    manifest = {"created_at": now.isoformat(), "modules": sorted(counts), "file_count": len(z.namelist()),
                "sha256": hashes, "accounts": accounts}
    z.writestr("_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- people（谁是谁）

def _people():
    os.environ.setdefault("KAJU_DATA", str(KAJU))
    sys.path.insert(0, str(SETUP))
    from kaju_core import people

    return people


def people_cmd(args: list[str]) -> None:
    """botctl people [list] | init | link 钥匙 平台 号 [备注] | unlink 平台 号 | owner 钥匙"""
    people = _people()
    reg = people.registry()
    cmd = args[0] if args else "list"
    if cmd == "init":  # 一次性：从以前散在各插件配置里的兄长账号生成
        def cfg(name):
            try:
                return json.loads((DATA / "config" / f"astrbot_plugin_{name}_config.json").read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return {}
        book, dm = cfg("address_book"), cfg("kaju_dm")
        owner = str(book.get("owner_qq") or "").strip()
        if not owner:
            sys.exit("称呼簿配置里没有 owner_qq，不知道兄长的 QQ")
        if reg.owner() and reg.owner() != owner:
            sys.exit(f"身份表里的兄长已经是 {reg.owner()}，和配置里的 {owner} 不一样：先自己看一下")
        reg.set_owner(owner)
        for platform, key in (("bili", "owner_bili_mid"), ("douyin", "owner_douyin_uid")):
            account = str(dm.get(key) or "").strip()
            if account:
                print(reg.link(owner, platform, account))
    elif cmd == "link" and len(args) >= 4:
        print(reg.link(args[1], args[2], args[3], " ".join(args[4:])))
    elif cmd == "unlink" and len(args) >= 3:
        print(reg.unlink(args[1], args[2]))
    elif cmd == "owner" and len(args) >= 2:
        reg.set_owner(args[1])
    elif cmd != "list":
        sys.exit(people_cmd.__doc__)
    print(f"身份表 {reg.path}：")
    print("\n".join(reg.describe()) or "（空的）")
