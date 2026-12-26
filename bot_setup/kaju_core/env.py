"""本地工具与部署环境共用的目录和服务地址。"""
import json
import os
from pathlib import Path


def kaju_home() -> Path:
    if home := os.getenv("KAJU_HOME"):
        return Path(home)
    setup = Path(__file__).resolve().parents[1]
    if setup.name == "bot_setup":
        return setup.parent
    data = os.getenv("KAJU_DATA")
    return Path(data).parent if data else Path(r"D:\JiashuBot")


def kaju_data() -> Path:
    return Path(os.getenv("KAJU_DATA") or kaju_home() / "kaju_data")


def panel_config() -> dict:
    try:
        cfg = json.loads((kaju_data() / "accounts" / "panel.json").read_text(encoding="utf-8-sig"))
        return cfg if isinstance(cfg, dict) else {}
    except (OSError, ValueError):
        return {}


def astrbot_instance_dir() -> Path:
    if directory := os.getenv("ASTRBOT_INSTANCE_DIR"):
        return Path(directory)
    cfg = panel_config()
    if directory := cfg.get("astrbot_instance_dir"):
        return Path(directory)
    root = kaju_home() / "AstrBot-Data" / "instances"
    if instance := os.getenv("ASTRBOT_INSTANCE_ID") or cfg.get("instance_id"):
        return root / instance
    if root.is_dir():
        for folder in sorted(root.iterdir(), key=lambda p: p.name):
            if (folder / "core" / "data").is_dir():
                return folder
    raise FileNotFoundError(f"{root} 下没有 AstrBot 实例，请设置 ASTRBOT_INSTANCE_DIR 或配置 accounts/panel.json")


def astrbot_core_dir() -> Path:
    return astrbot_instance_dir() / "core"


def astrbot_data_dir() -> Path:
    return astrbot_core_dir() / "data"


def astrbot_venv_python() -> Path:
    return astrbot_instance_dir() / "venv" / "Scripts" / "python.exe"


def dashboard_url() -> str:
    return (os.getenv("ASTRBOT_URL") or panel_config().get("dashboard_url") or "http://127.0.0.1:6185").rstrip("/")


def ollama_url() -> str:
    return os.getenv("OLLAMA_URL") or "http://127.0.0.1:11435"
