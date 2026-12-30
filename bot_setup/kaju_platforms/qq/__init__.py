"""QQ：找兄长帮忙——私聊他、群里 @ 他、记进私聊历史（bond）。"""

import json
import time as _time

LOADED_AT = _time.time()  # kaju_platforms.fresh("qq") 用


def card_text(data) -> str:
    """Normalize the JSON envelope and escaped URLs of QQ share cards."""
    if isinstance(data, dict) and isinstance(data.get("data"), str):
        try:
            data = json.loads(data["data"])
        except json.JSONDecodeError:
            pass
    try:
        text = json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(data)
    return text.replace("\\/", "/")
