from __future__ import annotations

import copy
import os
import re
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_TEMPLATE = Path(__file__).with_name("config.toml")

# Built-in free providers. Only these documented endpoints may receive provider
# credentials; the router refuses anything else (see PAID_PROVIDERS below).
OFFICIAL = {
    "openrouter": "https://openrouter.ai/api/v1",
    "groq": "https://api.groq.com/openai/v1",
    "cloudflare": "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
}

# Providers refused even with a ":free" model id: their ":free" models bill the
# account's paid balance (Nous did, 2026-12-29 — a ":free" name is not proof).
# A disabled stanza is tolerated in an existing config file, but enabling one is
# a hard config error, and the router never lists or routes the provider.
PAID_PROVIDERS = frozenset({"nous"})

# The one provider on which a single priced model may be explicitly allowlisted
# (paid = true). Every other model must be free.
PAID_PROVIDER = "openrouter"


def provider_allowed(name: str) -> bool:
    """The hard free allowlist: a built-in endpoint that is not a paid provider."""
    return name in OFFICIAL and name not in PAID_PROVIDERS


class ConfigError(ValueError):
    pass


def check_free(provider: str, model: dict) -> None:
    if not provider_allowed(provider):
        raise ConfigError(f"{provider}: provider is not on the free allowlist")
    mid = model.get("id")
    if not isinstance(mid, str) or not mid or mid != mid.strip() or any(c.isspace() for c in mid):
        raise ConfigError(f"{provider}: invalid model id")
    if model.get("free") is not True:
        raise ConfigError(f"{provider}/{mid}: model must be explicitly marked free = true")
    if provider == "openrouter":
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:free", mid):
            raise ConfigError(f"{provider}/{mid}: refused; only model ids ending in :free are allowed")


def check_paid(provider: str, model: dict) -> None:
    """Validate the single allowlisted paid model: priced so the router can meter it."""
    mid = model.get("id")
    if provider != PAID_PROVIDER:
        raise ConfigError(f"{provider}/{mid}: paid models are only allowed on {PAID_PROVIDER}")
    if not isinstance(mid, str) or not mid or mid != mid.strip() or any(c.isspace() for c in mid):
        raise ConfigError(f"{provider}: invalid model id")
    if mid.endswith(":free"):
        raise ConfigError(f"{provider}/{mid}: a paid model must not carry a :free id")
    if model.get("free") is True:
        raise ConfigError(f"{provider}/{mid}: paid model must not be marked free = true")
    for key in ("input_usd_per_mtok", "output_usd_per_mtok"):
        _num(model, key, 0, True)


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

        lim = cfg.get("limits")
        if lim is None:
            lim = {}
        if not isinstance(lim, dict):
            raise ConfigError("limits must be a table")
        lim.setdefault("max_attempts_per_task", 6)
        lim.setdefault("max_identical_requests_per_task", 3)
        _int(lim, "max_attempts_per_task", 1, 1000)
        _int(lim, "max_identical_requests_per_task", 1, 1000)
        cfg["limits"] = lim

        tr = cfg.get("tool_results")
        if tr is None:
            tr = {}
        if not isinstance(tr, dict):
            raise ConfigError("tool_results must be a table")
        tr.setdefault("enabled", False)
        tr.setdefault("compact_over_chars", 4000)
        tr.setdefault("keep_fields", [])
        if not isinstance(tr["enabled"], bool):
            raise ConfigError("tool_results.enabled must be boolean")
        _int(tr, "compact_over_chars", 1, 10_000_000)
        kf = tr["keep_fields"]
        if not isinstance(kf, list) or any(not isinstance(x, str) or not x for x in kf):
            raise ConfigError("tool_results.keep_fields must be a list of field names")
        cfg["tool_results"] = tr

        pg = cfg.get("prefix_guard")
        if pg is None:
            pg = {}
        if not isinstance(pg, dict):
            raise ConfigError("prefix_guard must be a table")
        pg.setdefault("enabled", True)
        if not isinstance(pg["enabled"], bool):
            raise ConfigError("prefix_guard.enabled must be boolean")
        cfg["prefix_guard"] = pg

        roles = cfg.get("roles")
        if roles is None:
            roles = {}
        if not isinstance(roles, dict):
            raise ConfigError("roles must be a table")
        for name, rc in roles.items():
            if not re.match(r"^[A-Za-z0-9._-]{1,32}$", name):
                raise ConfigError(f"roles.{name}: invalid role name")
            if not isinstance(rc, dict):
                raise ConfigError(f"roles.{name} must be a table")
            if "max_output_tokens" in rc:
                _int(rc, "max_output_tokens", 1, 10_000_000)
            if "model" in rc and (not isinstance(rc["model"], str) or not rc["model"].strip()):
                raise ConfigError(f"roles.{name}.model must be a model id string")
            if "reasoning_effort" in rc and rc["reasoning_effort"] not in (
                    "low", "medium", "high", "minimal", "none"):
                raise ConfigError(f"roles.{name}.reasoning_effort must be low/medium/high/none")
        cfg["roles"] = roles

        paid_cfg = cfg.get("paid")
        if paid_cfg is not None:
            if not isinstance(paid_cfg, dict):
                raise ConfigError("paid must be a table")
            _num(paid_cfg, "daily_usd", 0, True)
            _num(paid_cfg, "lifetime_usd", 0, True)
            _int({"max_output_tokens": paid_cfg.setdefault("max_output_tokens", 4096)},
                 "max_output_tokens", 1, 1_000_000)
            paid_roles = paid_cfg.get("roles")
            if (not isinstance(paid_roles, list) or not paid_roles
                    or any(not isinstance(x, str) or not re.match(r"^[A-Za-z0-9._-]{1,32}$", x)
                           for x in paid_roles)):
                raise ConfigError("paid.roles must be a non-empty list of role names")
            cfg["paid"] = paid_cfg

        providers = cfg["providers"]
        if not isinstance(providers, dict):
            raise ConfigError("providers must be a table")
        paid_models = 0
        for name, p in providers.items():
            if name in PAID_PROVIDERS:
                if not isinstance(p, dict):
                    raise ConfigError(f"providers.{name} must be a table")
                if p.get("enabled", True):
                    raise ConfigError(f"{name}: paid provider refused — not on the free allowlist")
                continue  # disabled stanza: kept for reference, never routed
            if name not in OFFICIAL:
                raise ConfigError(f"unknown provider {name}; allowed: {', '.join(OFFICIAL)}")
            if not isinstance(p.get("enabled", True), bool):
                raise ConfigError(f"{name}.enabled must be boolean")
            base = str(p.get("base_url", "")).rstrip("/")
            if base != OFFICIAL[name]:
                raise ConfigError(f"{name}: base_url must be the verified endpoint {OFFICIAL[name]}")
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
                if m.get("paid") is True:
                    check_paid(name, m)
                    paid_models += 1
                else:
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

        if paid_models > 1:
            raise ConfigError("at most one paid model is allowed (paid = true)")
        if paid_models and "paid" not in cfg:
            raise ConfigError("a paid model requires a [paid] table (daily_usd, lifetime_usd, roles)")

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


def env_file_path(path=None) -> Path:
    return Path(path or os.environ.get("MEGACOOK_ENV_FILE") or "~/.config/megacook/env").expanduser()


def load_env_file(path=None) -> dict:
    """Read simple KEY=VALUE lines from the key file (default ~/.config/megacook/env).

    Blank lines and # comments are ignored; an optional leading 'export ' and matching
    single/double quotes are accepted. Missing or unreadable files yield {}. Values are
    never logged.
    """
    out = {}
    try:
        text = env_file_path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        out[key] = val
    return out


def env_with_file(env=None, path=None) -> dict:
    """Mapping with empty/missing keys filled from the env file; explicit values win."""
    base = dict(os.environ if env is None else env)
    for key, val in load_env_file(path).items():
        if not str(base.get(key, "")).strip():
            base[key] = val
    return base


def load(path=None) -> dict:
    p = config_path(path)
    with p.open("rb") as f:
        return validate(tomllib.load(f))


def state_dir(cfg) -> Path:
    return Path(cfg["server"]["state_dir"]).expanduser()
