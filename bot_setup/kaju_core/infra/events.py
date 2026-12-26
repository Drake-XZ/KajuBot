from typing import Any

TURN_EMBED_KEY = "_kaju_turn_embed"
DOCS_READ_KEY = "kaju_docs_read"
EXAMPLE_SOURCE_KEY = "_ks_rw_example_source"
REWRITE_TITLE_KEY = "_ks_rw_title"


def get_extra(event: Any, key: str, default: Any = None) -> Any:
    try:
        if hasattr(event, "get_extra"):
            return event.get_extra(key, default)
        return getattr(event, "extra", event).get(key, default)
    except Exception:
        return default


def set_extra(event: Any, key: str, value: Any) -> None:
    try:
        if hasattr(event, "set_extra"):
            event.set_extra(key, value)
        elif event is not None:
            getattr(event, "extra", event)[key] = value
    except Exception:
        pass
