"""默认离线体检。手动实测示例：python probe_models.py --live --provider gemini_bbapi25"""

import argparse
import json
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "bot_setup"))
from kaju_core import slots  # noqa: E402
from kaju_core.infra.store import write_json  # noqa: E402
from kaju_core.senses import health  # noqa: E402


def read(path):
    return json.loads(path.read_text("utf-8-sig"))


def load(root):
    data = root / "kaju_data"
    (cmd,) = (root / "AstrBot-Data").glob("instances/*/core/data/cmd_config.json")
    config = read(cmd)
    sources = {s["id"]: s for s in config["provider_sources"]}
    providers = {}
    for row in config["provider"]:
        source = sources.get(row.get("provider_source_id"), {})
        cfg = {**source, **row}
        keys = cfg.get("key")
        cfg["key"] = (keys or [""])[0] if isinstance(keys, list) else keys
        cfg["enabled"] = source.get("enable", True) and row.get("enable", True)
        providers[row["id"]] = cfg
    models = read(data / "accounts/model_router.json")["models"]
    table = read(data / "accounts/model_slots.json")["slots"]
    state = read(data / "cache/model_health.json")
    return providers, models, table, state


def audit(providers, models, table, state):
    now = time.time()
    issues = {}
    for name in dict.fromkeys((*slots.SLOTS, *table)):
        ids = table.get(name, [])
        if not ids and name != "planner":
            issues[name] = ["empty"]
        for pid in ids:
            cfg = providers.get(pid, {})
            row = models.get(pid, {})
            reasons = []
            if not cfg.get("enabled") or pid not in models or row.get("enabled") is False:
                reasons.append("disabled_or_missing")
            if not cfg.get("key") or not cfg.get("api_base") or not cfg.get("model"):
                reasons.append("incomplete")
            if row.get("drops_system_prompt"):
                reasons.append("drops_system_prompt")
            acc = health.account(cfg.get("api_base", ""), cfg.get("key", ""))
            slot = f"{acc}|{cfg.get('model', '')}|{pid}"
            account = state["accounts"].get(acc, {})
            if account.get("disabled_until", 0) > now:
                reasons.append("auth_disabled")
            if account.get("cool_until", 0) > now:
                reasons.append("cooling")
            if state["slots"].get(slot, {}).get("slot_disabled_until", 0) > now:
                reasons.append("slot_disabled")
            if reasons:
                issues[f"{name}/{pid}"] = reasons
    return {"slots": {k: len(v) for k, v in table.items()}, "issues": issues}


def request(cfg, system, prompt):
    import httpx

    base = cfg["api_base"].rstrip("/")
    model = cfg["model"]
    google = cfg["type"] == "googlegenai_chat_completion"
    if google:
        if not base.endswith(("/v1beta", "/v1")):
            base += "/v1beta"
        url = f"{base}/models/{quote(model, safe='')}:generateContent"
        headers = {"x-goog-api-key": cfg["key"]}
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
    elif cfg["type"] == "openai_chat_completion":
        url = base + "/chat/completions"
        headers = {"Authorization": "Bearer " + cfg["key"]}
        messages = [{"role": "system", "content": system}] if system else []
        messages.append({"role": "user", "content": prompt})
        body = {**(cfg.get("custom_extra_body") or {}), "model": model, "messages": messages}
    else:
        raise ValueError("不支持的渠道")
    response = httpx.post(url, json=body, headers=headers, timeout=30)
    response.raise_for_status()
    data = response.json()
    if google:
        return data["candidates"][0]["content"]["parts"][-1]["text"].strip()
    return data["choices"][0]["message"]["content"].strip()


def probe(cfg):
    marker = secrets.token_hex(5)
    tests = [
        ("system", f"只输出 {marker}", "只输出 123", lambda x: x == marker),
        ("json", "", '仅输出 JSON 对象 {"ok":true}', lambda x: json.loads(x) == {"ok": True}),
        (
            "tone",
            "",
            "用中文温柔地提醒我喝水。含“喝水”，以“呀”结尾，不加标点，限十五字。",
            lambda x: "喝水" in x and x.endswith("呀") and len(x) <= 15,
        ),
        ("latency", "", "只回复 OK", lambda x: x == "OK"),
    ]
    result = {}
    for name, system, prompt, check in tests:
        start = time.monotonic()
        try:
            ok = check(request(cfg, system, prompt))
        except Exception:
            ok = False
        result[name] = {"ok": ok, "seconds": round(time.monotonic() - start, 3)}
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--live", action="store_true")
    modes.add_argument("--dry-run", action="store_true")
    parser.add_argument("--provider", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        providers, models, table, state = load(ROOT)
        report = audit(providers, models, table, state)
        if args.live:
            if not args.provider or any(pid not in providers for pid in args.provider):
                parser.error("实测须用 --provider 指定已配置的渠道")
            report["live"] = {pid: probe(providers[pid]) for pid in dict.fromkeys(args.provider)}
            write_json(ROOT / "kaju_data/cache/eval/probe_models.json", report)
        print(json.dumps(report, ensure_ascii=False))
        return int(
            bool(report["issues"]) or any(not t["ok"] for r in report.get("live", {}).values() for t in r.values())
        )
    except Exception:
        print("无法完成体检，请检查实例数量、配置文件和输出目录。", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
