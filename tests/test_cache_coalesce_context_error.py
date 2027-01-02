"""#247 residual: a coalescing leader refused by the context policy must
release its Inflight slot.

The pending 413 is raised after the cache lookup (so a hit can still
replay), but on a miss the leader slot was created first and never
finished: followers blocked until the server timeout, and every later
identical request became a follower of the leaked slot forever instead
of leading (or replaying) itself.
"""
import threading

import pytest

from megacook.router import RequestError

AGENT = {"X-Megacook-Agent": "stream-agent"}


def _too_big_router(cfg, router):
    cfg["cache"]["enabled"] = True
    cfg["server"]["timeout_seconds"] = 2
    for provider in cfg["providers"].values():
        for model in provider.get("models", []):
            model["context_tokens"] = 1
    router.cfg = cfg
    return router


def _request():
    return {"model": "auto",
            "messages": [{"role": "user", "content": "hi"}]}


def test_context_refusal_releases_coalescing_slot(cfg, router, upstream):
    router = _too_big_router(cfg, router)
    with pytest.raises(RequestError) as exc:
        router.complete(_request(), headers=AGENT)
    assert exc.value.status == 413
    assert router.inflight._pending == {}
    assert upstream.calls == []


def test_identical_request_can_lead_after_context_refusal(cfg, router, upstream):
    router = _too_big_router(cfg, router)
    with pytest.raises(RequestError):
        router.complete(_request(), headers=AGENT)
    # A model that now fits: the identical request must lead upstream
    # itself, not wait on the leaked slot and fail with a timeout 503.
    for provider in cfg["providers"].values():
        for model in provider.get("models", []):
            model.pop("context_tokens", None)
    _, body = router.complete(_request(), headers=AGENT)
    assert body["choices"][0]["message"]["content"] == "hello"
    assert len(upstream.calls) == 1
    assert router.inflight._pending == {}


def test_follower_receives_leader_context_refusal(cfg, router, upstream):
    # A follower already waiting on the leader's slot must receive the
    # leader's 413 promptly, not block until the server timeout (503).
    router = _too_big_router(cfg, router)
    real_lead = router.inflight.lead
    follower_joined = threading.Event()
    outcome = {}

    def follower():
        try:
            router.complete(_request(), headers=AGENT)
        except RequestError as exc:
            outcome["status"] = exc.status

    def lead(key):
        leader, slot = real_lead(key)
        if leader:
            thread = threading.Thread(target=follower, daemon=True)
            thread.start()
            outcome["thread"] = thread
            assert follower_joined.wait(5)
        else:
            follower_joined.set()
        return leader, slot

    router.inflight.lead = lead
    with pytest.raises(RequestError) as exc:
        router.complete(_request(), headers=AGENT)
    assert exc.value.status == 413
    outcome["thread"].join(5)
    assert not outcome["thread"].is_alive()
    assert outcome["status"] == 413
    assert router.inflight._pending == {}
    assert upstream.calls == []
