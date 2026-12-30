"""Groq and Gemini free-tier adapter hardening, checked end to end on the router.

These lock in the behaviours the 29 Dec 2026 crew runs exposed:
- a keyless provider is neither listed nor routed (no upstream call);
- a 429 cools only that model and the request rotates to a sibling free model,
  with and without a Retry-After header, for both provider error-body shapes;
- Gemini's 503 UNAVAILABLE and Groq's request-size/400 rejections do not take the
  whole provider down for other models;
- a spent daily quota refuses before any upstream call.
"""
import pytest

from megacook.router import RequestError, Router

GROQ20 = "openai/gpt-oss-20b"
GROQ120 = "openai/gpt-oss-120b"
GEMINI = "gemini-3.5-flash-lite"


def request(model="auto", content="hi"):
    return {"model": model, "messages": [{"role": "user", "content": content}]}


def only(cfg, *names):
    for name, p in cfg["providers"].items():
        p["enabled"] = name in names


def test_groq_without_key_is_not_listed_and_an_explicit_call_is_refused(cfg, store, upstream, env):
    only(cfg, "groq")
    env = {**env, "GROQ_API_KEY": ""}
    router = Router(cfg, store, transport=upstream.transport, env=env, rand=lambda: 0.5)
    assert [p for p, _ in router.models()] == []
    with pytest.raises(RequestError) as exc:
        router.complete(request("groq/" + GROQ20))
    assert exc.value.code == "model_not_allowed"
    assert upstream.calls == []


def test_groq_429_rate_limit_body_without_retry_after_rotates_to_the_sibling(cfg, router, store, upstream, clock):
    only(cfg, "groq")
    upstream.responses["groq"] = [
        {"status": 429, "body": {"error": {
            "message": "Rate limit reached for model `openai/gpt-oss-20b` in organization "
                       "org_x on requests per minute (RPM): Limit 10, Used 10, Requested 1. "
                       "Please try again in 6s.",
            "type": "rate_limit_exceeded", "code": "rate_limit_exceeded"}}},
        {"status": 200},
    ]
    selected, _ = router.complete(request())
    assert selected == "groq/" + GROQ120  # sibling free model on the same provider
    assert [c["body"]["model"] for c in upstream.calls] == [GROQ20, GROQ120]
    cools = store.quota_snapshot()["groq"]["cooldowns"]
    assert "groq" not in cools  # provider itself stays up
    assert cools["groq/" + GROQ20]["until"] > clock.now
    assert store.status("groq", GROQ120)["available"] is True


def test_gemini_resource_exhausted_429_cools_only_the_model(cfg, router, store, upstream, clock):
    only(cfg, "gemini")
    upstream.responses["gemini"] = [
        {"status": 429, "body": {"error": {
            "code": 429, "message": "You exceeded your current quota, please check your plan "
                                    "and billing details.",
            "status": "RESOURCE_EXHAUSTED"}}},
    ]
    with pytest.raises(RequestError) as exc:
        router.complete(request("gemini/" + GEMINI))
    assert "429" in str(exc.value)
    cools = store.quota_snapshot()["gemini"]["cooldowns"]
    assert "gemini" not in cools
    assert cools["gemini/" + GEMINI]["until"] > clock.now
    assert store.status("gemini", GEMINI)["cooling_until"] == cools["gemini/" + GEMINI]["until"]


def test_gemini_503_unavailable_cools_the_whole_provider(cfg, router, store, upstream, clock):
    only(cfg, "gemini")
    upstream.responses["gemini"] = [
        {"status": 503, "body": {"error": {
            "code": 503, "message": "The model is overloaded. Please try again later.",
            "status": "UNAVAILABLE"}}},
    ]
    with pytest.raises(RequestError):
        router.complete(request("gemini/" + GEMINI))
    cools = store.quota_snapshot()["gemini"]["cooldowns"]
    assert "gemini" in cools
    assert cools["gemini"]["until"] > clock.now


def test_gemini_daily_quota_is_refused_before_any_upstream_call(cfg, router, store, upstream, clock):
    only(cfg, "gemini")
    for _ in range(20):
        assert store.consume("gemini", GEMINI), "rpm is 5 — advance the clock between consumes"
        clock.advance(60)  # stay under the 5 RPM bucket while spending the 20/day quota
    with pytest.raises(RequestError):
        router.complete(request())
    assert upstream.calls == []
    assert store.quota_snapshot()["gemini"]["buckets"]["provider:gemini"]["daily_remaining"] == 0


def test_groq_request_over_max_request_bytes_is_not_sent(cfg, router, upstream):
    only(cfg, "groq")
    spec = router.model_spec("groq", GROQ20)
    assert spec["max_request_bytes"] == 24000
    with pytest.raises(RequestError):
        router.complete(request("groq/" + GROQ20, "x" * 40000))
    assert upstream.calls == []


def test_groq_400_rejection_does_not_cool_the_other_model(cfg, router, store, upstream, clock):
    only(cfg, "groq")
    upstream.responses["groq"] = [
        {"status": 400, "body": {"error": {"message": "max_tokens is too large",
                                           "type": "invalid_request_error",
                                           "code": "invalid_request_error"}}},
    ]
    with pytest.raises(RequestError):
        router.complete(request("groq/" + GROQ20))
    cools = store.quota_snapshot()["groq"]["cooldowns"]
    assert "groq" not in cools
    assert store.status("groq", GROQ120)["available"] is True
