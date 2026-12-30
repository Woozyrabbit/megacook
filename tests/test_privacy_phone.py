"""Regression coverage for the privacy phone-number classifier.

The phone pattern must recognise plausible UK phone numbers while leaving
timestamps, test counts and bare digit runs alone. False positives used to mark
ordinary prompts private and refuse them with 403 when private_providers was
empty.
"""
from __future__ import annotations

import pytest

from megacook.privacy import (
    DEFAULT_PRIVATE_PATTERNS,
    PHONE_NUMBER_PATTERN,
    classify_trust,
    content_private,
    redact_patterns,
)

VALID_PHONES = [
    "07700900000",
    "+44 7700 900000",
    "020 7946 0958",
    "(020) 7946 0958",
    "07700 900 000",
    "+44 (0) 7700 900000",
    "020-7946-0958",
]

FALSE_POSITIVES = [
    "20261230-0615",
    "465542 (401",
    "1798613737",
    "10041 (419",
]


def body(text):
    return {"messages": [{"role": "user", "content": text}]}


@pytest.mark.parametrize("phone", VALID_PHONES)
def test_phone_numbers_are_private(cfg, phone):
    cfg["security"]["redact_denylist"] = []
    assert content_private(body(f"call {phone} now"), cfg)
    assert classify_trust(body(f"call {phone} now"), None, cfg) == "private"


@pytest.mark.parametrize("text", FALSE_POSITIVES)
def test_digit_runs_and_timestamps_are_not_private(cfg, text):
    cfg["security"]["redact_denylist"] = []
    prompt = f"report {text} tests summary"
    assert not content_private(body(prompt), cfg)
    assert classify_trust(body(prompt), None, cfg) == "public"


def test_default_config_uses_the_tightened_privacy_patterns(cfg):
    assert cfg["security"]["private_patterns"] == list(DEFAULT_PRIVATE_PATTERNS)


def test_redaction_uses_the_same_tightened_phone_pattern():
    # Router redaction substitutes DEFAULT_PRIVATE_PATTERNS; real phones are
    # redacted, while the timestamp/test-count digit runs are preserved.
    for phone in VALID_PHONES:
        assert redact_patterns(phone, DEFAULT_PRIVATE_PATTERNS) == "[REDACTED]"
    for text in FALSE_POSITIVES:
        assert redact_patterns(text, DEFAULT_PRIVATE_PATTERNS) == text


def test_phone_pattern_is_part_of_default_patterns():
    assert PHONE_NUMBER_PATTERN in DEFAULT_PRIVATE_PATTERNS


def test_router_routes_prompt_with_false_positive_digit_runs(cfg, router, upstream):
    for name, provider in cfg["providers"].items():
        provider["enabled"] = name == "groq"
    cfg["security"]["private_providers"] = []
    cfg["security"]["redact_denylist"] = []
    prompt = "Evidence 20261230-0615: 465542 (401 tests, epoch 1798613737, 10041 (419"
    selected, _ = router.complete({
        "model": "groq/openai/gpt-oss-20b",
        "messages": [{"role": "user", "content": prompt}],
    })
    assert selected.startswith("groq/")
    assert len(upstream.calls) == 1
    assert prompt in upstream.calls[0]["body"]["messages"][0]["content"]
