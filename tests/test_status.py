"""Read-only /v1/status dashboard endpoint."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from megacook.router import RequestError
from megacook.server import make_server

OR = "recursive/flint-v1.1:free"


def req(model="auto"):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}]}


def only(cfg, *names):
    for name, p in cfg["providers"].items():
        p["enabled"] = name in names


@pytest.fixture
def local_server(router):
    server = make_server(router, port=0)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    t.join()


def call(base, path, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    reqq = urllib.request.Request(base + path, data=data, headers=h)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(reqq, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_v1_status_has_providers_models_workers_cooldowns_and_errors(cfg, router, store,
                                                                     upstream, local_server, clock):
    only(cfg, "openrouter")
    # a 500 -> provider cooldown + an error line
    upstream.responses["openrouter"] = [{"status": 500}]
    with pytest.raises(RequestError):
        router.complete(req())
    clock.advance(5)
    # a 429 -> model cooldown + rate_limits row
    upstream.responses["openrouter"] = [{"status": 429}]
    with pytest.raises(RequestError):
        router.complete(req())
    store.set_state("autoscaler", json.dumps({
        "timestamp": clock.now, "dry_run": True, "queue_depth": 7,
        "current_workers": 2, "target_workers": 3, "status": "ok"}))

    status, data = call(local_server, "/v1/status")
    assert status == 200
    d = json.loads(data)
    assert d["object"] == "megacook.status" and d["free_only"] is True
    assert d["time"] == clock.now

    p = d["providers"]["openrouter"]
    assert p["enabled"] is True and p["configured"] is True
    assert p["models"] == ["openrouter/" + OR]
    assert "provider:openrouter" in p["buckets"]
    assert p["rate_limits_today"] == 1
    assert p["last_rate_limited_at"] == clock.now
    assert d["providers"]["gemini"] == {"enabled": False}

    m = d["models"][0]
    assert m["model"] == "openrouter/" + OR
    assert m["configured"] is True
    assert m["available"] is False
    assert m["cooling_until"] == clock.now + 2.0
    assert m["last_error"]["error"]

    assert d["workers"] == {"current": 2, "target": 3, "queue_depth": 7, "dry_run": True,
                            "status": "ok", "last_tick": clock.now}
    assert d["queue_depth"] == 7
    assert d["cooldowns"] == {"openrouter/" + OR: clock.now + 2.0}
    assert d["rate_limits"]["total"] == 1
    assert d["last_errors"][0]["model"] == "openrouter/" + OR
    assert d["last_errors"][0]["error"]
    assert len(d["last_errors"]) >= 1
    assert d["paid"] is None

    # No credentials anywhere in the payload.
    assert b"test-openrouter" not in data and b"test-gemini" not in data
    assert b"Authorization" not in data and b"Bearer" not in data


def test_v1_status_is_read_only(cfg, router, store, local_server, clock):
    before = store.quota_snapshot()
    s1, d1 = call(local_server, "/v1/status")
    s2, d2 = call(local_server, "/v1/status")
    assert s1 == s2 == 200
    assert json.loads(d1) == json.loads(d2)  # same clock, same data
    assert store.quota_snapshot() == before
    # A POST is not allowed.
    code, _ = call(local_server, "/v1/status", body={"x": 1})
    assert code == 404
    assert router.stats()["models"]  # still healthy after the reads


def test_v1_status_without_autoscaler_tick(cfg, router, local_server, clock):
    only(cfg, "gemini")
    status, data = call(local_server, "/v1/status")
    d = json.loads(data)
    assert status == 200
    assert d["workers"]["status"] == "autoscaler_not_ticked"
    assert d["queue_depth"] is None
    assert d["cooldowns"] == {}
    assert d["models"][0]["provider"] == "gemini"
