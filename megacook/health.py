from __future__ import annotations

import http.client
import json
import math
import time
import urllib.error
import urllib.request

from .store import MARKER, QuotaStateError, Store

# The healthy payload is a tiny {"status": "ok", "free_only": true} object.
# Anything larger is a buggy or squatting process on the router port, not a
# health answer, so the probe never buffers more than this.
MAX_HEALTH_BYTES = 64 * 1024
# A liveness probe that waits longer than this is not a liveness probe; the
# watchdog/heartbeat callers poll on much shorter cycles. Config validation
# only requires a positive number, so re-check here for direct callers too
# (same reasoning as check_autoscaler's timestamp re-validation).
MAX_ROUTER_TIMEOUT_SECONDS = 60.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: the probe must stay on 127.0.0.1:<port>/health.

    Returning None makes urllib raise HTTPError for the 30x instead of
    following it, so a process squatting the router port cannot bounce the
    probe off loopback.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _down(error):
    return {"ok": False, "status": "down", "error": error}


def check_router(cfg, timeout=None):
    """Probe the router's /health on loopback; report down, never raise.

    Invalid timeout/port/config shapes are reported down before any socket
    work, the response body is read with a hard cap, and redirects are
    refused, so a bad config or a squatting process cannot crash or OOM
    the watchdog/heartbeat callers that rely on this verdict.
    """
    if not isinstance(cfg, dict):
        return _down("invalid config")
    health = cfg.get("health", {})
    if not isinstance(health, dict):
        return _down("invalid config")
    if timeout is None:
        timeout = health.get("router_timeout_seconds", 2)
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0
            or timeout > MAX_ROUTER_TIMEOUT_SECONDS):
        return _down("invalid timeout")
    server = cfg.get("server")
    port = server.get("port") if isinstance(server, dict) else None
    if isinstance(port, bool) or not isinstance(port, int) \
            or not 1 <= port <= 65535:
        return _down("invalid port")
    url = f"http://127.0.0.1:{port}/health"
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(url, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if status is None and hasattr(resp, "getcode"):
                status = resp.getcode()
            if status is not None and status != 200:
                return _down("unexpected health payload")
            body = resp.read(MAX_HEALTH_BYTES + 1)
        if len(body) > MAX_HEALTH_BYTES:
            return _down("health payload too large")
        data = json.loads(body)
        if isinstance(data, dict) and data.get("status") == "ok" and data.get("free_only") is True:
            return {"ok": True, "status": "ok"}
        return _down("unexpected health payload")
    except (OSError, ValueError, OverflowError, urllib.error.URLError,
            http.client.HTTPException) as e:
        return _down(type(e).__name__)


def check_autoscaler(cfg, store, now=None):
    """Report autoscaler freshness; invalid/unreadable state, never raise.

    Same contract as check_router: this verdict feeds the autoscaler
    watchdog and local_health, so a corrupt store or a malformed
    config/clock/threshold shape must read as not-ok, not crash the
    probe that exists to report exactly that state.  Bool/string
    thresholds and clocks are rejected rather than coerced (a bool
    threshold would silently become 1 second), matching the bool
    re-checks check_router already does for timeout/port.
    """
    if not isinstance(cfg, dict):
        return {"ok": False, "status": "invalid"}
    health = cfg.get("health", {})
    if not isinstance(health, dict):
        return {"ok": False, "status": "invalid"}
    now = time.time() if now is None else now
    stale = health.get("autoscaler_stale_seconds", 180)
    try:
        raw = store.get_state("autoscaler")
    except (AttributeError, OSError, QuotaStateError):
        return {"ok": False, "status": "invalid"}
    if not raw:
        return {"ok": False, "status": "missing"}
    try:
        data = json.loads(raw)
        stamp = data["timestamp"]
        for value in (stamp, now, stale):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("timestamp/clock/threshold is not a number")
        ts = float(stamp)
        now = float(now)
        stale = float(stale)
    except (TypeError, ValueError, KeyError, OverflowError):
        return {"ok": False, "status": "invalid"}
    # Fail closed on an untrustworthy clock reading: a NaN/Infinity or
    # future timestamp (corrupt state, clock stepped backwards) would make
    # the staleness comparison False forever, so the watchdog would keep
    # pinging for a hung autoscaler.  Config validation already requires a
    # finite stale threshold; re-checking keeps direct callers honest too.
    if not (math.isfinite(ts) and math.isfinite(now)
            and math.isfinite(stale) and stale >= 0 and ts <= now):
        return {"ok": False, "status": "invalid"}
    if now - ts > stale:
        return {"ok": False, "status": "stale", "age_seconds": now - ts}
    return {"ok": True, "status": "ok", "age_seconds": now - ts}


def check_quota(cfg, store=None):
    """Report quota-store presence; malformed config/store, never raise.

    Store construction raises ConfigError (a ValueError) for a malformed
    config shape, which used to escape and crash local_health instead of
    reporting not-ok.  Only the exception type name is reported: the
    message can carry local paths.
    """
    try:
        store = Store(cfg) if store is None else store
        if not store.path.exists() or store.path.stat().st_size <= 0:
            return {"ok": False, "status": "missing"}
        marker = store.path.parent / MARKER
        if not marker.exists():
            return {"ok": False, "status": "unmarked"}
        store.get_state("autoscaler")
        return {"ok": True, "status": "ok"}
    except (AttributeError, OSError, QuotaStateError, TypeError,
            ValueError) as e:
        return {"ok": False, "status": "error", "error": type(e).__name__}


def local_health(cfg, store=None, now=None):
    """Combined quota/router/autoscaler report.

    With ``store=None`` the autoscaler state cannot be read, so that part
    reports ``unavailable`` and the overall verdict is not ok: an
    unverifiable autoscaler must not read as healthy.
    """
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
