import json
import re
from typing import Any


def extract_json(text: str, expect: type | tuple[type, ...] = (dict, list)) -> Any | None:
    decoder = json.JSONDecoder()
    end = 0
    for match in re.finditer(r"[\[{]", text):
        if match.start() < end:
            continue
        try:
            value, end = decoder.raw_decode(text, match.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(value, expect):
            return value
    return None
