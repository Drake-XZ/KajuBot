"""佳树控制台主动配图频率接口。get 或 set <0-100>，标准输出为单行 JSON。"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kaju_core import env  # noqa: E402
from kaju_core.infra.store import write_json  # noqa: E402
from kaju_core.voice.meme import DEFAULT_AUTO_PERCENT, FREQUENCY_FILE, auto_percent  # noqa: E402


def frequency(args: list[str]) -> int:
    folder = env.kaju_data() / "self" / "meme_manager"
    if not folder.is_dir():
        raise ValueError("找不到表情包目录，请检查佳树的数据路径")
    if args == ["get"]:
        value = auto_percent(folder)
        return DEFAULT_AUTO_PERCENT if value is None else value
    if len(args) != 2 or args[0] != "set" or not re.fullmatch(r"[0-9]{1,3}", args[1]) or int(args[1]) > 100:
        raise ValueError("请输入 0 到 100 的整数")
    value = int(args[1])
    write_json(folder / FREQUENCY_FILE, {"percent": value})
    if auto_percent(folder) != value:
        raise OSError("保存后读回的数值有变化")
    return value


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        percent = frequency(sys.argv[1:])
    except (OSError, ValueError) as exc:
        message = "无法读写频率设置，请重试" if isinstance(exc, (OSError, json.JSONDecodeError)) else str(exc)
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        sys.exit(1)
    print(json.dumps({"ok": True, "percent": percent}))
