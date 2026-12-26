import datetime as dt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def get_tz(name: str = "Asia/Shanghai") -> dt.tzinfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return dt.timezone(dt.timedelta(hours=8))


def now(tz: dt.tzinfo | None = None) -> dt.datetime:
    return dt.datetime.now(tz or get_tz())


def day_window(ts: float | None = None, start_hour: int = 5, tz: dt.tzinfo | None = None) -> tuple[str, float, float]:
    local = now(tz) if ts is None else dt.datetime.fromtimestamp(ts, tz or get_tz())
    start = local.replace(hour=start_hour, minute=0, second=0, microsecond=0, fold=0)
    if local.hour < start_hour:
        start -= dt.timedelta(days=1)
    return start.date().isoformat(), start.timestamp(), (start + dt.timedelta(days=1)).timestamp()


def life_day(ts: float | None = None, start_hour: int = 5, tz: dt.tzinfo | None = None) -> str:
    return day_window(ts, start_hour, tz)[0]
