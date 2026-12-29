import pytest

from megacook.router import RequestError, extract_usage

OR = "recursive/flint-v1.1:free"
NOUS = "upstage/solar-mini-4-5:free"


def request(model="auto", **kw):
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **kw}


def completion(usage):
    return {"id": "fake", "object": "chat.completion", "model": "x",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"},
                         "finish_reason": "stop"}], "usage": usage}


def test_non_streaming_usage_recorded(cfg, router, upstream):
    usage = {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150,
             "completion_tokens_details": {"reasoning_tokens": 10},
             "prompt_tokens_details": {"cached_tokens": 40}}
    upstream.responses["openrouter"] = [{"body": completion(usage)}]
    router.complete(request("openrouter/" + OR))
    summary = router.stats()["usage"]
    assert summary["requests"] == 1 and summary["successful"] == 1
    assert summary["prompt_tokens"] == 120
    assert summary["completion_tokens"] == 30
    assert summary["total_tokens"] == 150
    assert summary["reasoning_tokens"] == 10
    assert summary["cached_tokens"] == 40
    assert summary["tokens_per_success"] == 150.0
    row = summary["by_model"]["openrouter/" + OR]
    assert row["requests"] == 1 and row["total_tokens"] == 150


def test_streaming_usage_captured_from_final_chunk(cfg, router, upstream):
    events = [
        {"id": "fake", "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}]},
        {"id": "fake", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        {"id": "fake", "choices": [], "usage": {"prompt_tokens": 80, "completion_tokens": 12,
                                                 "total_tokens": 92}},
        "[DONE]",
    ]
    upstream.responses["openrouter"] = [{"events": events}]
    _, stream = router.complete(request("openrouter/" + OR, stream=True,
                                        stream_options={"include_usage": True}))
    assert list(stream)
    summary = router.stats()["usage"]
    assert summary["requests"] == 1 and summary["successful"] == 1
    assert summary["prompt_tokens"] == 80
    assert summary["completion_tokens"] == 12
    assert summary["total_tokens"] == 92


def test_usage_aggregates_across_models(cfg, router, upstream):
    upstream.responses["openrouter"] = [{"body": completion(
        {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15})}]
    upstream.responses["nous"] = [{"body": completion(
        {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25})}]
    router.complete(request("openrouter/" + OR))
    router.complete(request("nous/" + NOUS))
    summary = router.stats()["usage"]
    assert summary["requests"] == 2 and summary["successful"] == 2
    assert summary["total_tokens"] == 40
    assert summary["tokens_per_success"] == 20.0
    assert summary["by_model"]["openrouter/" + OR]["total_tokens"] == 15
    assert summary["by_model"]["nous/" + NOUS]["total_tokens"] == 25


def test_failed_request_has_no_usage_row(cfg, router, upstream):
    upstream.responses["openrouter"] = [{"status": 500}]
    with pytest.raises(RequestError):
        router.complete(request("openrouter/" + OR))
    summary = router.stats()["usage"]
    assert summary["requests"] == 0
    assert summary["by_model"] == {}
    assert summary["tokens_per_success"] is None


def test_response_without_usage_block_counts_zero():
    assert extract_usage({}) is None
    assert extract_usage({"usage": None}) is None


def test_extract_usage_normalises_counts():
    assert extract_usage({"usage": {"prompt_tokens": 5, "completion_tokens": 7}}) == {
        "prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12,
        "reasoning_tokens": None, "cached_tokens": None}
    flat = extract_usage({"usage": {"total_tokens": 9, "reasoning_tokens": 3, "cached_tokens": 4}})
    assert flat["total_tokens"] == 9 and flat["reasoning_tokens"] == 3 and flat["cached_tokens"] == 4
    assert extract_usage({"usage": {"prompt_tokens": True}}) is None
    assert extract_usage({"usage": {"prompt_tokens": -1}}) is None
    # An empty OpenAI usage block (3.1 style: all zeros) is still a valid usage row.
    zero = extract_usage({"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})
    assert zero["total_tokens"] == 0
