"""AstrBot 管理接口，支持直接运行 tools 下的脚本。"""
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kaju_core import env


def dashboard_password() -> str:
    password = os.getenv("ASTRBOT_DASHBOARD_PASSWORD") or env.panel_config().get("dashboard_password")
    if not isinstance(password, str) or not password.strip():
        raise RuntimeError("请在 kaju_data/accounts/panel.json 配置 dashboard_password 或设置 ASTRBOT_DASHBOARD_PASSWORD")
    return password


def login_token(base_url, username="astrbot", timeout=30) -> str:
    body = json.dumps({"username": username, "password": dashboard_password()}).encode()
    request = urllib.request.Request(base_url.rstrip("/") + "/api/auth/login", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.load(response)
        data = result.get("data", result)
        token = data.get("token")
        if result.get("status") in (None, "ok") and isinstance(token, str) and token:
            return token
    except (OSError, ValueError, AttributeError) as exc:
        raise RuntimeError(f"登录 AstrBot 失败：{exc}") from exc
    raise RuntimeError("登录 AstrBot 失败，未获得有效 token")


def online(base_url, timeout=3) -> bool:
    try:
        with urllib.request.urlopen(base_url, timeout=timeout):
            return True
    except urllib.error.HTTPError as exc:
        exc.close()
        return True
    except (OSError, ValueError):
        return False
