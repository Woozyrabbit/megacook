from __future__ import annotations

import copy
import os
import re
import tomllib
import urllib.parse
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_TEMPLATE = Path(__file__).with_name("config.toml")

# Built-in providers: only these documented official endpoints may receive provider credentials.
OFFICIAL = {
    "openrouter": "https://openrouter.ai/api/v1",
    "nous": "https://inference-api.nousresearch.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "cloudflare": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}

EXTRA_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


class ConfigError(ValueError):
    pass


def check_free(provider: str, model: dict) -> None:
    mid = model.get("id")
    if not isinstance(mid, str) or not mid or mid != mid.strip() or any(c.isspace() for c in mid):
        raise ConfigError(f"{provider}: invalid model id")
    if model.get("free") is not True:
        raise ConfigError(f"{provider}/{mid}: model must be explicitly marked free = true")
    if provider in ("openrouter", "nous"):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:free", mid):
            raise ConfigError(f"{provider}/{mid}: refused; only model ids ending in :free are allowed")


def _int(d, key, minimum=0, maximum=None):
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or v < minimum or (maximum is not None and v > maximum):
        raise ConfigError(f"{key} must be an integer >= {minimum}" + (f" and <= {maximum}" if maximum is not None else ""))


def _num(d, key, minimum=0, strict=False):
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not (v == v and abs(v) != float("inf")):
        raise ConfigError(f"{key} must be a finite number")
    if v < minimum or (strict and v == minimum):
        raise ConfigError(f"invalid value for {key}")


def _extra_providers(cfg: dict) -> dict:
    """Read the optional [extra_providers] table: provider name -> https base URL."""
    extra = cfg.get("extra_providers", {})
    if not isinstance(extra, dict):
        raise ConfigError("extra_providers must be a table of provider name = base_url")
    out = {}
    for name, base in extra.items():
        if not isinstance(name, str) or not EXTRA_NAME.fullmatch(name):
            raise ConfigError(f"extra_providers: invalid provider name {name!r}")
        if name in OFFICIAL:
            raise ConfigError(f"extra_providers: {name} is a built-in provider and cannot be redefined")
        if not isinstance(base, str):
            raise ConfigError(f"extra_providers.{name} must be an https base URL string")
        base = base.rstrip("/")
        parts = urllib.parse.urlsplit(base)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.query or parts.fragment or "@" in base or "\\" in base
                or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in base)):
            raise ConfigError(
                f"extra_providers.{name} must be an https base URL with no credentials, query or fragment"
            )
        out[name] = base
    return out


def validate(cfg: dict) -> dict:
    cfg = copy.deepcopy(cfg)
    try:
        s = cfg["server"]
        if s.get("host") != "127.0.0.1":
            raise ConfigError("server.host must be 127.0.0.1")
        _int(s, "port", 1, 65535)
        _num(s, "timeout_seconds", 0, True)
        _int(s, "max_body_bytes", 1)
        _num(s, "backoff_base_seconds", 0, True)
        _num(s, "backoff_max_seconds", 0, True)

        r = cfg["ranking"]
        _num(r, "half_life_seconds", 0, True)
        _num(r, "latency_scale_seconds", 0, True)
        _num(r, "latency_penalty", 0)
        if r["latency_penalty"] >= 1:
            raise ConfigError("latency_penalty must be < 1")

        allowed = {**OFFICIAL, **_extra_providers(cfg)}
        providers = cfg["providers"]
        if not isinstance(providers, dict):
            raise ConfigError("providers must be a table")
        for name, p in providers.items():
            if name not in allowed:
                raise ConfigError(f"unknown provider {name}; allowed: {', '.join(allowed)}")
            if not isinstance(p.get("enabled", True), bool):
                raise ConfigError(f"{name}.enabled must be boolean")
            raw_base = p.get("base_url")
            if not isinstance(raw_base, str):
                raise ConfigError(f"{name}.base_url must be a string")
            base = raw_base.rstrip("/")
            if base != allowed[name]:
                raise ConfigError(f"{name}: base_url must be the verified endpoint {allowed[name]}")
            p["base_url"] = base
            for k in ("api_key_env", "account_id_env"):
                if k == "account_id_env" and name != "cloudflare":
                    continue
                v = p.get(k)
                if not isinstance(v, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]*", v):
                    raise ConfigError(f"{name}.{k} must name one environment variable")
            p.setdefault("reset_timezone", "UTC")
            p.setdefault("reset_time", "00:00")
            ZoneInfo(p["reset_timezone"])
            if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", p["reset_time"]):
                raise ConfigError(f"{name}: reset_time must be HH:MM")
            seen = set()
            for m in p.get("models", []):
                check_free(name, m)
                if m["id"] in seen:
                    raise ConfigError(f"{name}: duplicate model {m['id']}")
                seen.add(m["id"])
                if not isinstance(m.get("enabled", True), bool):
                    raise ConfigError("model.enabled must be boolean")
                _int(m, "rpm")
                _int(m, "daily")
                _int({"max_output_tokens": m.setdefault("max_output_tokens", 2048)}, "max_output_tokens", 1)
                if "max_request_bytes" in m:
                    _int(m, "max_request_bytes", 1)
            active = [m for m in p.get("models", []) if m.get("enabled", True)]
            for k in ("rpm", "daily"):
                p.setdefault(k, sum(m[k] for m in active))
                _int(p, k)
            if name == "cloudflare":
                _int(p, "neurons_daily", 0, 10000)
                for m in p.get("models", []):
                    _num(m, "input_neurons_per_million", 0, True)
                    _num(m, "output_neurons_per_million", 0, True)
            elif "neurons_daily" in p:
                raise ConfigError("neurons_daily is only supported for Cloudflare")

        a = cfg["autoscaler"]
        if not isinstance(a.get("dry_run"), bool):
            raise ConfigError("autoscaler.dry_run must be true or false")
        _int(a, "max_workers", 1, 8)
        _int(a, "min_workers", 0, a["max_workers"])
        for k in ("interval_seconds", "tasks_per_worker", "worker_mb", "requests_per_task",
                  "scale_up_cycles", "scale_down_cycles"):
            _int(a, k, 1)
        for k in ("reserve_mb", "swap_extra_reserve_mb", "pacing_minutes"):
            _num(a, k, 0)
        _num(a, "swap_pressure_fraction", 0)
        _num(a, "quota_safety_fraction", 0, True)
        _num(a, "adapter_timeout_seconds", 0, True)
        if a["quota_safety_fraction"] > 1 or a["swap_pressure_fraction"] > 1:
            raise ConfigError("fractions must be <= 1")
        ad = a["adapter"]
        if ad.get("type") not in ("command", "http", "plugin"):
            raise ConfigError("autoscaler.adapter.type must be command, http or plugin")
    except ConfigError:
        raise
    except (KeyError, TypeError, AttributeError, ValueError) as e:
        raise ConfigError(f"invalid configuration: {e}") from e
    return cfg


def config_path(path=None) -> Path:
    return Path(path or os.environ.get("MEGACOOK_CONFIG") or "~/.config/megacook/config.toml").expanduser()


def load(path=None) -> dict:
    p = config_path(path)
    with p.open("rb") as f:
        return validate(tomllib.load(f))


def state_dir(cfg) -> Path:
    return Path(cfg["server"]["state_dir"]).expanduser()
