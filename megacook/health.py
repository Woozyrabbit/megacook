from __future__ import annotations

import json
import time
import urllib.error
import urllib.request

from .store import MARKER, QuotaStateError, Store


def check_router(cfg, timeout=None):
    timeout = cfg.get("health", {}).get("router_timeout_seconds", 2) if timeout is None else timeout
    url = f"http://127.0.0.1:{cfg['server']['port']}/health"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            data = json.load(resp)
        if isinstance(data, dict) and data.get("status") == "ok" and data.get("free_only") is True:
            return {"ok": True, "status": "ok"}
        return {"ok": False, "status": "down", "error": "unexpected health payload"}
    except (OSError, ValueError, urllib.error.URLError) as e:
        return {"ok": False, "status": "down", "error": type(e).__name__}


def check_autoscaler(cfg, store, now=None):
    now = time.time() if now is None else now
    stale = cfg.get("health", {}).get("autoscaler_stale_seconds", 180)
    raw = store.get_state("autoscaler")
    if not raw:
        return {"ok": False, "status": "missing"}
    try:
        data = json.loads(raw)
        ts = float(data["timestamp"])
    except (TypeError, ValueError, KeyError):
        return {"ok": False, "status": "invalid"}
    if now - ts > stale:
        return {"ok": False, "status": "stale", "age_seconds": now - ts}
    return {"ok": True, "status": "ok", "age_seconds": now - ts}


def check_quota(cfg, store=None):
    try:
        store = store or Store(cfg)
        if not store.path.exists() or store.path.stat().st_size <= 0:
            return {"ok": False, "status": "missing"}
        marker = store.path.parent / MARKER
        if not marker.exists():
            return {"ok": False, "status": "unmarked"}
        store.get_state("autoscaler")
        return {"ok": True, "status": "ok"}
    except (OSError, QuotaStateError) as e:
        return {"ok": False, "status": "error", "error": type(e).__name__}


def local_health(cfg, store=None, now=None):
    quota = check_quota(cfg, store)
    router = check_router(cfg)
    autoscaler = check_autoscaler(cfg, store, now=now) if store is not None and quota["ok"] else {
        "ok": False, "status": "unavailable"}
    report = {
        "quota": quota,
        "router": router,
        "autoscaler": autoscaler,
    }
    report["ok"] = all(part["ok"] for part in report.values())
    return report
