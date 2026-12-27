"""Local monthly API spend ledger and hard circuit breaker (e.g., Google AI Pro $10/month cap).

Tracks exact token usage (prompt, cached prompt, output, thinking/reasoning) per budgeted rule
into `kaju_data/cache/budget_ledger.json` keyed by `YYYY-MM` in the configured billing timezone
(default `America/Los_Angeles` for Google Cloud billing cycles). Once spend reaches
`monthly_limit_usd` (e.g. $9.50), `is_exceeded()` immediately returns True so KajuBot's router,
slot runner, and multimodal caller skip that key and fail over to other APIs without charging
extra money. Automatically resets on the 1st of the next month.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
import time
import zoneinfo
from typing import Any

from kaju_core import paths
from kaju_core.infra import store

DEFAULT_TIMEZONE = "America/Los_Angeles"
DEFAULT_RATES_USD_PER_1M: dict[str, dict[str, float]] = {
    "gemini-2.5-pro": {"in": 1.25, "cached": 0.125, "out": 10.0, "in_long": 2.50, "out_long": 15.0, "long_threshold": 200_000},
    "gemini-2.5-flash": {"in": 0.30, "cached": 0.03, "out": 2.50},
    "gemini-2.5-flash-lite": {"in": 0.10, "cached": 0.01, "out": 0.40},
    "gemini-3-pro": {"in": 2.00, "cached": 0.20, "out": 12.0, "in_long": 4.00, "out_long": 18.0, "long_threshold": 200_000},
    "gemini-3-flash": {"in": 0.50, "cached": 0.05, "out": 3.00},
    "gemini-3.5-flash": {"in": 0.50, "cached": 0.05, "out": 3.00},
    "gemini-3.8-flash": {"in": 0.50, "cached": 0.05, "out": 3.00},
    "gemini-4-hydrogen": {"in": 0.60, "cached": 0.06, "out": 3.50},
    "gemini-4-carbon": {"in": 0.50, "cached": 0.05, "out": 3.00},
    "gemini-4-neon": {"in": 2.00, "cached": 0.20, "out": 12.0, "in_long": 4.00, "out_long": 18.0, "long_threshold": 200_000},
    # Conservative default so newly released Google models never under-count spend.
    "_default_google": {"in": 2.00, "cached": 0.20, "out": 12.0},
}

_lock = threading.Lock()
_cfg_cache: tuple[tuple[str, Any] | None, dict] = (None, {})
_ledger_cache: tuple[tuple[str, Any] | None, dict] = (None, {})
_config_path_override: str | None = None
_ledger_path_override: str | None = None


def _config_path() -> str:
    if _config_path_override:
        return _config_path_override
    return paths.account("api_budgets.json")


def _ledger_path() -> str:
    if _ledger_path_override:
        return _ledger_path_override
    return os.path.join(paths.root(), "cache", "budget_ledger.json")


def _stamp(path: str) -> tuple[str, Any]:
    ap = os.path.abspath(path)
    try:
        st = os.stat(ap)
        return (ap, (st.st_mtime_ns, st.st_size, st.st_ino))
    except OSError:
        return (ap, None)


def load_config() -> dict:
    global _cfg_cache
    path = _config_path()
    st = _stamp(path)
    if st == _cfg_cache[0]:
        return _cfg_cache[1]
    data = store.read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    _cfg_cache = (st, data)
    return data


def _load_ledger_locked() -> dict:
    global _ledger_cache
    path = _ledger_path()
    st = _stamp(path)
    if st == _ledger_cache[0]:
        return _ledger_cache[1]
    data = store.read_json(path, {})
    if not isinstance(data, dict):
        data = {}
    data.setdefault("months", {})
    _ledger_cache = (st, data)
    return data


def _save_ledger_locked(data: dict) -> None:
    global _ledger_cache
    path = _ledger_path()
    try:
        store.write_json(path, data, indent=2)
        _ledger_cache = (_stamp(path), data)
    except OSError:
        pass


def month_key(now: float | None = None, tz_name: str | None = None) -> str:
    ts = time.time() if now is None else float(now)
    name = tz_name or str(load_config().get("timezone") or DEFAULT_TIMEZONE)
    try:
        tz = zoneinfo.ZoneInfo(name)
    except Exception:  # noqa: BLE001
        tz = dt.timezone.utc
    return dt.datetime.fromtimestamp(ts, tz).strftime("%Y-%m")


def _host_of(acc: str) -> str:
    return str(acc or "").split("#", 1)[0].strip().lower()


def matching_rules(acc: str, *, pid: str = "", now: float | None = None) -> list[dict]:
    """Return enabled budget rules matching account `host#tip` or provider id."""
    cfg = load_config()
    rules = cfg.get("rules")
    if not isinstance(rules, list) or not rules:
        return []
    host = _host_of(acc)
    acc_l = str(acc or "").strip().lower()
    pid_l = str(pid or "").strip().lower()
    out: list[dict] = []
    for r in rules:
        if not isinstance(r, dict) or r.get("enabled", True) is False:
            continue
        rid = str(r.get("id") or "").strip()
        try:
            limit = float(r.get("monthly_limit_usd") or 0)
        except (TypeError, ValueError):
            limit = 0.0
        if not rid or limit <= 0:
            continue
        hosts = [str(x).strip().lower() for x in (r.get("match_hosts") or []) if x]
        accs = [str(x).strip().lower() for x in (r.get("match_accounts") or []) if x]
        pids = [str(x).strip().lower() for x in (r.get("match_pids") or []) if x]
        if (host and host in hosts) or (acc_l and acc_l in accs) or (pid_l and pid_l in pids):
            out.append(r)
    return out


def _rate_for(model: str) -> dict[str, float]:
    cfg_rates = load_config().get("rates_usd_per_1m")
    table = dict(DEFAULT_RATES_USD_PER_1M)
    if isinstance(cfg_rates, dict):
        for k, v in cfg_rates.items():
            if isinstance(v, dict):
                table[str(k).lower()] = {rk: float(rv) for rk, rv in v.items() if isinstance(rv, (int, float))}
    ml = str(model or "").strip().lower().removeprefix("models/")
    if ml in table:
        return table[ml]
    # Longest prefix match (e.g., gemini-2.5-pro-preview-05-06 -> gemini-2.5-pro)
    for k in sorted((x for x in table if not x.startswith("_")), key=len, reverse=True):
        if ml.startswith(k) or k in ml:
            return table[k]
    return table.get("_default_google", DEFAULT_RATES_USD_PER_1M["_default_google"])


def estimate_cost_usd(
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    thinking_tokens: int = 0,
) -> float:
    """Compute conservative USD cost for a single API request."""
    rate = _rate_for(model)
    in_tok = max(0, int(input_tokens or 0))
    cached_tok = max(0, min(in_tok, int(cached_tokens or 0)))
    billable_in = max(0, in_tok - cached_tok)
    out_tok = max(0, int(output_tokens or 0)) + max(0, int(thinking_tokens or 0))

    long_th = int(rate.get("long_threshold") or 0)
    use_long = bool(long_th and in_tok > long_th)
    in_price = float(rate.get("in_long") if use_long and "in_long" in rate else rate.get("in", 2.0))
    cached_price = float(rate.get("cached", in_price * 0.1))
    out_price = float(rate.get("out_long") if use_long and "out_long" in rate else rate.get("out", 12.0))

    cost = (billable_in * in_price + cached_tok * cached_price + out_tok * out_price) / 1_000_000.0
    return round(max(0.0, cost), 8)


def is_exceeded(acc: str, *, pid: str = "", now: float | None = None) -> bool:
    """Return True if any active monthly budget rule for `acc` / `pid` has reached its USD cap."""
    rules = matching_rules(acc, pid=pid, now=now)
    if not rules:
        return False
    mk = month_key(now)
    with _lock:
        ledger = _load_ledger_locked()
        m_rec = (ledger.get("months") or {}).get(mk) or {}
        for r in rules:
            rid = str(r["id"])
            limit = float(r["monthly_limit_usd"])
            spent = float((m_rec.get(rid) or {}).get("spent_usd") or 0.0)
            if spent >= limit:
                return True
    return False


def exceed_reason(acc: str, *, pid: str = "", now: float | None = None) -> str:
    rules = matching_rules(acc, pid=pid, now=now)
    if not rules:
        return ""
    mk = month_key(now)
    with _lock:
        ledger = _load_ledger_locked()
        m_rec = (ledger.get("months") or {}).get(mk) or {}
        for r in rules:
            rid = str(r["id"])
            limit = float(r["monthly_limit_usd"])
            spent = float((m_rec.get(rid) or {}).get("spent_usd") or 0.0)
            if spent >= limit:
                return f"本月预算已达上限（{rid}: ${spent:.2f}/${limit:.2f}），自动切换备用渠道"
    return ""


def record_usage(
    acc: str,
    model: str,
    *,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    thinking_tokens: int = 0,
    pid: str = "",
    now: float | None = None,
) -> tuple[float, bool]:
    """Record token usage for all matching budget rules. Returns (cost_usd, tripped_now)."""
    rules = matching_rules(acc, pid=pid, now=now)
    if not rules:
        return 0.0, False
    cost = estimate_cost_usd(
        model,
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        thinking_tokens=thinking_tokens,
    )
    if cost <= 0 and not (input_tokens or output_tokens or thinking_tokens):
        return 0.0, False
    mk = month_key(now)
    ts = time.time() if now is None else float(now)
    tripped = False
    with _lock:
        ledger = _load_ledger_locked()
        months = ledger.setdefault("months", {})
        m_rec = months.setdefault(mk, {})
        for r in rules:
            rid = str(r["id"])
            limit = float(r["monthly_limit_usd"])
            row = m_rec.setdefault(
                rid,
                {
                    "spent_usd": 0.0,
                    "limit_usd": limit,
                    "calls": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "output_tokens": 0,
                    "thinking_tokens": 0,
                    "updated_at": 0.0,
                },
            )
            before = float(row.get("spent_usd") or 0.0)
            after = round(before + cost, 6)
            row["spent_usd"] = after
            row["limit_usd"] = limit
            row["calls"] = int(row.get("calls") or 0) + 1
            row["input_tokens"] = int(row.get("input_tokens") or 0) + max(0, int(input_tokens or 0))
            row["cached_tokens"] = int(row.get("cached_tokens") or 0) + max(0, int(cached_tokens or 0))
            row["output_tokens"] = int(row.get("output_tokens") or 0) + max(0, int(output_tokens or 0))
            row["thinking_tokens"] = int(row.get("thinking_tokens") or 0) + max(0, int(thinking_tokens or 0))
            row["updated_at"] = round(ts, 1)
            if before < limit <= after:
                tripped = True
        # Keep only the most recent 6 months of history
        if len(months) > 6:
            for old in sorted(months)[:-6]:
                months.pop(old, None)
        _save_ledger_locked(ledger)
    return cost, tripped


def extract_usage_from_llm_response(
    resp: Any,
    *,
    fallback_in_chars: int = 0,
    fallback_out_chars: int = 0,
) -> tuple[int, int, int, int]:
    """Extract (input_tokens, cached_tokens, output_tokens, thinking_tokens) from AstrBot LLMResponse."""
    in_tok = cached_tok = out_tok = think_tok = 0
    usage = getattr(resp, "usage", None)
    if usage is not None:
        in_other = int(getattr(usage, "input_other", 0) or 0)
        cached_tok = int(getattr(usage, "input_cached", 0) or 0)
        in_tok = in_other + cached_tok
        out_tok = int(getattr(usage, "output", 0) or 0)

    raw = getattr(resp, "raw_completion", None)
    if raw is not None:
        # Google GenAI SDK response (`usage_metadata`)
        um = getattr(raw, "usage_metadata", None)
        if um is None and isinstance(raw, dict):
            um = raw.get("usageMetadata") or raw.get("usage_metadata")
        if um is not None:
            g_in = int(um.get("promptTokenCount") if isinstance(um, dict) else getattr(um, "prompt_token_count", 0) or 0)
            g_cached = int(um.get("cachedContentTokenCount") if isinstance(um, dict) else getattr(um, "cached_content_token_count", 0) or 0)
            g_out = int(um.get("candidatesTokenCount") if isinstance(um, dict) else getattr(um, "candidates_token_count", 0) or 0)
            g_think = int(um.get("thoughtsTokenCount") if isinstance(um, dict) else getattr(um, "thoughts_token_count", 0) or 0)
            if g_in:
                in_tok = max(in_tok, g_in)
            if g_cached:
                cached_tok = max(cached_tok, g_cached)
            if g_out:
                out_tok = max(out_tok, g_out)
            if g_think:
                think_tok = max(think_tok, g_think)

        # OpenAI SDK response (`usage`)
        ou = getattr(raw, "usage", None)
        if ou is None and isinstance(raw, dict):
            ou = raw.get("usage")
        if ou is not None:
            o_in = int(ou.get("prompt_tokens") if isinstance(ou, dict) else getattr(ou, "prompt_tokens", 0) or 0)
            o_out = int(ou.get("completion_tokens") if isinstance(ou, dict) else getattr(ou, "completion_tokens", 0) or 0)
            p_det = ou.get("prompt_tokens_details") if isinstance(ou, dict) else getattr(ou, "prompt_tokens_details", None)
            c_det = ou.get("completion_tokens_details") if isinstance(ou, dict) else getattr(ou, "completion_tokens_details", None)
            o_cached = int((p_det.get("cached_tokens") if isinstance(p_det, dict) else getattr(p_det, "cached_tokens", 0)) or 0) if p_det else 0
            o_think = int((c_det.get("reasoning_tokens") if isinstance(c_det, dict) else getattr(c_det, "reasoning_tokens", 0)) or 0) if c_det else 0
            if o_in:
                in_tok = max(in_tok, o_in)
            if o_cached:
                cached_tok = max(cached_tok, o_cached)
            if o_out:
                out_tok = max(out_tok, o_out)
            if o_think:
                # OpenAI completion_tokens usually already includes reasoning_tokens; avoid double count if o_out >= o_think
                if o_out < o_think:
                    think_tok = max(think_tok, o_think)

    if in_tok == 0 and out_tok == 0 and (fallback_in_chars > 0 or fallback_out_chars > 0):
        # Conservative char-to-token fallback (Chinese ~1-2 chars/token -> divide by 2.0)
        in_tok = max(1, int(fallback_in_chars / 2.0))
        out_tok = max(1, int(fallback_out_chars / 2.0))
    return in_tok, cached_tok, out_tok, think_tok


def record_llm_response(
    acc: str,
    model: str,
    resp: Any,
    *,
    pid: str = "",
    fallback_in_chars: int = 0,
    fallback_out_chars: int = 0,
    now: float | None = None,
) -> tuple[float, bool]:
    if not matching_rules(acc, pid=pid, now=now):
        return 0.0, False
    in_tok, cached_tok, out_tok, think_tok = extract_usage_from_llm_response(
        resp, fallback_in_chars=fallback_in_chars, fallback_out_chars=fallback_out_chars
    )
    return record_usage(
        acc,
        model,
        input_tokens=in_tok,
        cached_tokens=cached_tok,
        output_tokens=out_tok,
        thinking_tokens=think_tok,
        pid=pid,
        now=now,
    )


def summary_lines(now: float | None = None) -> list[str]:
    """Human-readable monthly budget status lines for `/佳树健康`."""
    cfg = load_config()
    rules = cfg.get("rules")
    if not isinstance(rules, list) or not rules:
        return []
    mk = month_key(now)
    with _lock:
        ledger = _load_ledger_locked()
        m_rec = (ledger.get("months") or {}).get(mk) or {}
    lines: list[str] = []
    for r in rules:
        if not isinstance(r, dict) or r.get("enabled", True) is False:
            continue
        rid = str(r.get("id") or "")
        limit = float(r.get("monthly_limit_usd") or 0)
        if not rid or limit <= 0:
            continue
        row = m_rec.get(rid) or {}
        spent = float(row.get("spent_usd") or 0.0)
        calls = int(row.get("calls") or 0)
        left = max(0.0, limit - spent)
        state = "已达上限熔断" if spent >= limit else f"剩余 ${left:.2f}"
        lines.append(f"{rid}({mk}): ${spent:.2f} / ${limit:.2f}（{state}，本月 {calls} 次）")
    return lines
