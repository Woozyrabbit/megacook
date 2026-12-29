from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from .config import state_dir
from .hooks import run_command, secret_names

log = logging.getLogger("megacook")


def _path(cfg) -> Path:
    directory = state_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    return directory / "alerts.json"


def read_alerts(cfg) -> dict:
    path = _path(cfg)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(cfg, data) -> None:
    path = _path(cfg)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def raise_alert(cfg, key, message, env=None, clock=time.time) -> bool:
    """Raise one alert per open incident. Returns True when this call is the first."""
    alerts = read_alerts(cfg)
    current = alerts.get(key)
    if isinstance(current, dict) and current.get("open"):
        log.info("alert suppressed duplicate %s", key)
        return False
    alerts[key] = {"open": True, "at": clock(), "message": message}
    _write(cfg, alerts)
    log.error("ALERT %s %s", key, message)
    hook = (cfg.get("alert") or {}).get("hook", "")
    if hook:
        timeout = (cfg.get("alert") or {}).get("timeout_seconds", 15)
        try:
            run_command(hook, timeout, env=env, extra={
                "MEGACOOK_ALERT_KEY": key,
                "MEGACOOK_ALERT_MESSAGE": message,
            }, hide=secret_names(cfg))
        except Exception as e:
            log.error("alert hook failed (%s)", type(e).__name__)
    return True


def clear_alert(cfg, key) -> None:
    alerts = read_alerts(cfg)
    current = alerts.get(key)
    if isinstance(current, dict) and current.get("open"):
        current["open"] = False
        alerts[key] = current
        _write(cfg, alerts)
