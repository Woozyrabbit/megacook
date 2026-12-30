import json

import pytest

from megacook import secgate


def _reply(obj):
    return json.dumps({"choices": [{"message": {"content": json.dumps(obj)}}]})


def test_route_order_prefers_groq_then_nvidia_then_cloudflare():
    env = {"GROQ_API_KEY": "g", "NVIDIA_API_KEY": "n",
           "CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
    routes = secgate.attempts(env)
    assert routes[0] == ("groq", "openai/gpt-oss-120b")
    assert routes[1] == ("groq", "openai/gpt-oss-20b")
    assert ("nvidia", "openai/gpt-oss-120b") in routes
    assert routes[-2:] == [("cloudflare", "@cf/openai/gpt-oss-120b"),
                           ("cloudflare", "@cf/openai/gpt-oss-20b")]


def test_no_route_fails_closed():
    out = secgate.check("merge", "clean change", env={})
    assert out["verdict"] == "block"
    assert "no free gpt-oss route" in out["reason"]


def test_clean_merge_passes_via_cloudflare(monkeypatch):
    calls = []

    def fake_post(url, key, payload, timeout=120):
        calls.append(url)
        return {"result": {"choices": [{"message": {"content": _reply(
            {"verdict": "pass", "reason": "clean", "findings": []})}}]}}

    monkeypatch.setattr(secgate, "post_json", fake_post)
    env = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
    out = secgate.check("merge", "README typo fix, approved by Sentinel", env=env)
    assert out["verdict"] == "pass"
    assert out["model"] == "cloudflare:@cf/openai/gpt-oss-120b"
    assert "accounts/a/ai/run/@cf/openai/gpt-oss-120b" in calls[0]


def test_secret_is_blocked_and_falls_back_to_20b(monkeypatch):
    seen = []

    def fake_post(url, key, payload, timeout=120):
        seen.append(url)
        if payload.get("model") == "openai/gpt-oss-120b" or url.endswith("gpt-oss-120b"):
            raise OSError("120b unavailable")
        return {"result": {"choices": [{"message": {"content": _reply(
            {"verdict": "block", "reason": "leaked key",
             "findings": [{"severity": "high", "issue": "API key"}]})}}]}}

    monkeypatch.setattr(secgate, "post_json", fake_post)
    env = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
    out = secgate.check("secrets", "OPENAI_API_KEY=sk-proj-fakefakefake", env=env)
    assert out["verdict"] == "block"
    assert out["model"] == "cloudflare:@cf/openai/gpt-oss-20b"
    assert len(seen) == 2


def test_gate_error_fails_closed(monkeypatch):
    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(secgate, "post_json", boom)
    env = {"CLOUDFLARE_API_TOKEN": "t", "CLOUDFLARE_ACCOUNT_ID": "a"}
    out = secgate.check("command", "rm -rf /", env=env)
    assert out["verdict"] == "block"
    assert "gate error" in out["reason"]


def test_cli_exit_codes(capsys):
    assert secgate.run_cli.__module__ == "megacook.secgate"
    assert secgate.EXIT_CODES == {"pass": 0, "warn": 10, "block": 20}
