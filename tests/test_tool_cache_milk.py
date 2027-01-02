"""Tool-result cache M2a: the harms are serving another account's data,
retrying through a 429 on the shared account, and serving stale state
into a merge/approval decision. Every test here pins one of those shut.
Fake clock + counting fake fetch; no network, disk or sleeping.
"""
import math
import threading

import pytest

from megacook import tool_cache as tc
from megacook.tool_cache import (FetchFailed, FetchResult, NotCacheable,
                                 RateLimited, ToolResultCache, auth_scope_hash)

AUTH = auth_scope_hash("woozyrabbit123")
OTHER_AUTH = auth_scope_hash("someone-else")


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class Fetch:
    """Counting fake fetch returning queued results/exceptions."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else FetchResult({"ok": True})
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def make(clock=None, **kw):
    clock = clock or Clock()
    return ToolResultCache(clock=clock, **kw), clock


def get(cache, fetch, op="github.pr_view", args=None, **kw):
    kw.setdefault("repo_scope", "woozyrabbit123/megacook")
    kw.setdefault("auth_hash", AUTH)
    kw.setdefault("agent", "milk")
    return cache.get_or_fetch(op, {"number": 1} if args is None else args,
                              fetch, **kw)


# -- allowlist / key isolation ------------------------------------------

def test_unknown_op_not_cacheable_fetch_not_called():
    cache, _ = make()
    fetch = Fetch()
    with pytest.raises(NotCacheable):
        get(cache, fetch, op="github.delete_repo", args={})
    assert fetch.calls == 0


def test_send_tool_in_table_still_not_cacheable(monkeypatch):
    monkeypatch.setattr(tc, "OP_CLASSES", {**tc.OP_CLASSES, "send_email":
                        ("metadata", 120.0, 900.0, True, frozenset(), frozenset())})
    cache, _ = make()
    fetch = Fetch()
    with pytest.raises(NotCacheable):
        get(cache, fetch, op="send_email", args={})
    assert fetch.calls == 0


def test_op_table_invariants():
    for op, (cls, ttl, max_stale, stale_ok, allowed, required) in tc.OP_CLASSES.items():
        assert cls in ("immutable", "metadata", "volatile", "decision")
        assert ttl > 0 and max_stale >= 0 and required <= allowed
        if cls == "decision":
            assert not stale_ok and max_stale == 0
        assert not tc.is_send_tool(op)


@pytest.mark.parametrize("kw", [
    {"auth_hash": OTHER_AUTH}, {"agent": "cookie"},
    {"trust": "private"}, {"repo_scope": "other/repo"},
])
def test_key_isolation_dimensions_are_misses(kw):
    cache, _ = make()
    fetch = Fetch(FetchResult({"n": 1}), FetchResult({"n": 2}))
    assert get(cache, fetch).value == {"n": 1}
    assert get(cache, fetch, **kw).value == {"n": 2}
    assert fetch.calls == 2


def test_arg_order_same_key_unknown_and_volatile_args_rejected():
    cache, _ = make()
    fetch = Fetch(FetchResult([1]))
    get(cache, fetch, op="github.pr_list", args={"state": "open", "limit": 5})
    hit = get(cache, fetch, op="github.pr_list", args={"limit": 5, "state": "open"})
    assert hit.source == "hit" and fetch.calls == 1
    for bad in ({"state": "open", "timestamp": 9}, {"state": "open", "bogus": 1}):
        with pytest.raises(NotCacheable):
            get(cache, fetch, op="github.pr_list", args=bad)
    with pytest.raises(NotCacheable):  # missing required
        get(cache, fetch, args={})
    assert fetch.calls == 1


def test_arg_type_collisions_are_distinct_keys():
    # Typed arg validation rejects "1"/True/1.0 outright: they can never
    # merge with (or be served) the int 1 entry.
    cache, _ = make()
    fetch = Fetch(FetchResult("int"))
    assert get(cache, fetch, args={"number": 1}).value == "int"
    for bad in ("1", True, 1.0, 0, -1):
        with pytest.raises(NotCacheable):
            get(cache, fetch, args={"number": bad})
    assert fetch.calls == 1


@pytest.mark.parametrize("bad", ["", "  ", None, 42, "ghp_abc123",
                                 "github_pat_abc", "a" * 65, "has space"])
def test_auth_scope_hash_rejects_tokens_and_junk(bad):
    # "a"*65 is hex-shaped; a login that long is refused fail-closed.
    with pytest.raises(NotCacheable):
        auth_scope_hash(bad)


def test_raw_identity_or_token_as_auth_hash_rejected():
    cache, _ = make()
    fetch = Fetch()
    for bad in ("woozyrabbit123", "ghp_secret", "Z" * 64):
        with pytest.raises(NotCacheable):
            get(cache, fetch, auth_hash=bad)
    assert fetch.calls == 0


def test_separator_collision_args_distinct():
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2))
    get(cache, fetch, op="github.search", args={"query": "a|b", "limit": 1})
    get(cache, fetch, op="github.search", args={"query": "a", "limit": 1})
    assert fetch.calls == 2


def test_anonymous_agent_and_empty_scope_rejected():
    cache, _ = make()
    fetch = Fetch()
    for kw in ({"agent": ""}, {"agent": " "}, {"repo_scope": ""}, {"trust": ""}):
        with pytest.raises(NotCacheable):
            get(cache, fetch, **kw)
    assert fetch.calls == 0


# -- TTL / envelope / stale ----------------------------------------------

def test_fresh_hit_age_and_deepcopy():
    cache, clock = make()
    fetch = Fetch(FetchResult({"items": [1]}))
    first = get(cache, fetch)
    first.value["items"].append(99)  # mutating leader copy must not poison
    clock.now += 10
    hit = get(cache, fetch)
    assert hit.source == "hit" and not hit.stale
    assert hit.value == {"items": [1]} and hit.age_seconds == 10
    assert hit.fetched_at == 1000.0 and fetch.calls == 1
    hit.value["items"].append(7)
    assert get(cache, fetch).value == {"items": [1]}


def test_empty_success_value_is_cached():
    cache, _ = make()
    fetch = Fetch(FetchResult([]))
    assert get(cache, fetch).value == []
    assert get(cache, fetch).source == "hit" and fetch.calls == 1


def test_per_class_expiry_and_ttl_cap():
    cache, clock = make()
    fetch = Fetch(FetchResult("v"), FetchResult("m"), FetchResult("v2"))
    get(cache, fetch, op="github.pr_list", args={})
    get(cache, fetch)  # metadata
    clock.now += 31
    assert get(cache, fetch).source == "hit"  # metadata still fresh
    assert get(cache, fetch, op="github.pr_list", args={}).value == "v2"
    with pytest.raises(ValueError):
        get(cache, fetch, ttl_seconds=121)
    for bad in (0, -1, float("nan"), float("inf"), True, "soon"):
        with pytest.raises(ValueError):
            get(cache, fetch, ttl_seconds=bad)


def test_shorter_caller_ttl_honoured():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(2))
    get(cache, fetch, ttl_seconds=5)
    clock.now += 6
    assert get(cache, fetch, ttl_seconds=5).value == 2


def test_stale_on_500_then_past_max_stale_raises():
    cache, clock = make()
    fetch = Fetch(FetchResult({"pr": 1}), FetchResult(None, status=500),
                  FetchResult(None, status=500))
    get(cache, fetch)
    clock.now += 200  # expired (120) but inside max_stale (900)
    stale = get(cache, fetch)
    assert stale.stale and stale.source == "stale_error"
    assert stale.value == {"pr": 1}
    clock.now = 1000 + 120 + 900  # exactly stale_until: no longer served
    with pytest.raises(FetchFailed):
        get(cache, fetch)


def test_stale_window_does_not_slide_on_repeated_errors():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=503),
                  FetchResult(None, status=503))
    get(cache, fetch)
    clock.now += 500
    assert get(cache, fetch).stale
    clock.now = 1000 + 120 + 901
    with pytest.raises(FetchFailed):
        get(cache, fetch)


def test_decision_class_never_stale():
    cache, clock = make()
    fetch = Fetch(FetchResult({"mergeable": True}),
                  FetchResult(None, status=500))
    get(cache, fetch, op="github.mergeable")
    clock.now += 16
    with pytest.raises(FetchFailed):
        get(cache, fetch, op="github.mergeable")


def test_no_stale_on_404_or_422_and_404_evicts():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=404),
                  FetchResult(2))
    get(cache, fetch)
    clock.now += 200
    with pytest.raises(FetchFailed) as exc:
        get(cache, fetch)
    assert exc.value.status == 404
    assert get(cache, fetch).value == 2  # evicted: refetched, not stale


@pytest.mark.parametrize("bad_clock", [float("nan"), float("inf"), True, None])
def test_broken_clock_neither_serves_nor_stores(bad_clock):
    clock = Clock()
    cache, _ = make(clock)
    fetch = Fetch(FetchResult(1), FetchResult(2), FetchResult(3))
    get(cache, fetch)
    clock.now = bad_clock
    env = get(cache, fetch)
    assert env.source == "miss" and env.value == 2
    clock.now = 1000.0
    assert get(cache, fetch).value == 1  # original entry untouched


def test_clock_exception_and_rewind_fail_closed():
    clock = Clock()
    cache, _ = make(clock)
    fetch = Fetch(FetchResult(1), FetchResult(2), FetchResult(3))
    get(cache, fetch)
    clock.now = 500.0  # rewound before fetched_at: not fresh
    assert get(cache, fetch).value == 2

    class ExplodingClock:
        def __call__(self):
            raise RuntimeError("clock dead")

    cache2 = ToolResultCache(clock=ExplodingClock())
    fetch2 = Fetch(FetchResult(1), FetchResult(2))
    assert get(cache2, fetch2).value == 1  # fetch-and-return, store nothing
    assert get(cache2, fetch2).value == 2
    assert cache2.snapshot()["entries"] == 0


# -- 429 / rate headers ---------------------------------------------------

def test_429_cooldown_hard_stop_no_retry_then_recovers():
    cache, clock = make()
    fetch = Fetch(FetchResult(None, status=429,
                              headers={"retry-after": "120"}),
                  FetchResult({"ok": True}))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == 1120.0 and fetch.calls == 1
    clock.now += 60
    with pytest.raises(RateLimited):
        get(cache, fetch)
    assert fetch.calls == 1  # fetch not called inside cooldown
    clock.now = 1120.0
    assert get(cache, fetch).value == {"ok": True}
    assert fetch.calls == 2


def test_429_with_stale_eligible_entry_serves_flagged_stale():
    cache, clock = make()
    fetch = Fetch(FetchResult({"pr": 1}),
                  FetchResult(None, status=429, headers={"retry-after": "60"}))
    get(cache, fetch)
    clock.now += 200
    stale = get(cache, fetch)
    assert stale.stale and stale.source == "cooldown_stale"
    again = get(cache, fetch)  # inside cooldown: still no fetch
    assert again.stale and fetch.calls == 2


def test_fresh_hit_served_during_cooldown_without_fetch():
    cache, clock = make()
    fetch = Fetch(FetchResult(1),
                  FetchResult(None, status=429, headers={"retry-after": "60"}))
    get(cache, fetch)
    with pytest.raises(RateLimited):  # other op trips the cooldown
        get(cache, fetch, op="github.issue_view")
    hit = get(cache, fetch)
    assert hit.source == "hit" and not hit.stale and fetch.calls == 2


def test_opt_out_does_not_punch_through_cooldown():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429, headers={"retry-after": "60"}))
    with pytest.raises(RateLimited):
        get(cache, fetch)
    with pytest.raises(RateLimited):
        get(cache, fetch, opt_out=True)
    assert fetch.calls == 1


@pytest.mark.parametrize("headers", [{"retry-after": "30"},
                                     {"x-ratelimit-remaining": "0"}])
def test_secondary_403_treated_as_429(headers):
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=403, headers=headers))
    with pytest.raises(RateLimited):
        get(cache, fetch)
    with pytest.raises(RateLimited):
        get(cache, fetch)
    assert fetch.calls == 1


@pytest.mark.parametrize("status", [401, 403])
def test_plain_401_403_evict_no_stale_no_cooldown(status):
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=status),
                  FetchResult(2))
    get(cache, fetch)
    clock.now += 200
    with pytest.raises(FetchFailed) as exc:
        get(cache, fetch)
    assert exc.value.status == status
    assert get(cache, fetch).value == 2  # no cooldown: fetch allowed


@pytest.mark.parametrize("retry_after,expected", [
    ("-5", 1060.0), ("nan", 1060.0), ("1000000000", 4600.0), ("junk", 1060.0),
])
def test_absurd_retry_after_bounded(retry_after, expected):
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429,
                              headers={"retry-after": retry_after}))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == expected


def test_http_date_retry_after():
    cache, _ = make()
    # 1000 epoch = Thu, 01 Jan 1970 00:16:40 GMT; +120s:
    fetch = Fetch(FetchResult(None, status=429, headers={
        "retry-after": "Thu, 01 Jan 1970 00:18:40 GMT"}))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == 1120.0


def test_rate_headers_recorded_and_malformed_ignored():
    cache, _ = make()
    fetch = Fetch(FetchResult(1, headers={
        "x-ratelimit-remaining": "4999", "x-ratelimit-reset": "2000",
        "x-ratelimit-resource": "core"}),
        FetchResult(2, headers={"x-ratelimit-remaining": "junk",
                                "x-ratelimit-reset": "-3"}))
    get(cache, fetch)
    get(cache, fetch, op="github.issue_view")
    snap = cache.snapshot()
    assert snap["rate"]["core"] == {"remaining": 4999, "reset": 2000.0}


def test_cooldown_scoped_to_auth_not_other_accounts():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429, headers={"retry-after": "60"}),
                  FetchResult("other"))
    with pytest.raises(RateLimited):
        get(cache, fetch)
    assert get(cache, fetch, auth_hash=OTHER_AUTH).value == "other"


# -- negative / completeness / caps / opt-out / coalescing ----------------

def test_404_not_negative_cached():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=404), FetchResult(1))
    with pytest.raises(FetchFailed):
        get(cache, fetch)
    assert get(cache, fetch).value == 1 and fetch.calls == 2


def test_incomplete_result_returned_not_stored():
    cache, _ = make()
    fetch = Fetch(FetchResult([1], complete=False), FetchResult([1, 2]))
    assert get(cache, fetch, op="github.pr_list", args={}).value == [1]
    assert get(cache, fetch, op="github.pr_list", args={}).value == [1, 2]
    assert fetch.calls == 2


def test_oversized_and_unserialisable_returned_not_stored():
    cache, _ = make(max_bytes=200)
    big = {"blob": "x" * 500}
    fetch = Fetch(FetchResult(big), FetchResult(big))
    assert get(cache, fetch).value == big
    get(cache, fetch)
    assert fetch.calls == 2
    fetch2 = Fetch(FetchResult({"bad": float("nan")}),
                   FetchResult({"bad": float("nan")}))
    get(cache, fetch2, op="github.issue_view")
    get(cache, fetch2, op="github.issue_view")
    assert fetch2.calls == 2


def test_lru_eviction_by_entries_and_bytes():
    cache, _ = make(max_entries=2)
    fetch = Fetch(FetchResult(1), FetchResult(2), FetchResult(3),
                  FetchResult(1))
    for n in (1, 2, 3):
        get(cache, fetch, args={"number": n})
    assert cache.snapshot()["entries"] == 2
    get(cache, fetch, args={"number": 1})  # evicted LRU: refetch
    assert fetch.calls == 4


@pytest.mark.parametrize("kw", [{"max_entries": 0}, {"max_entries": True},
                                {"max_entries": 1.5}, {"max_bytes": -1},
                                {"max_bytes": float("nan")},
                                {"wait_timeout": 0}])
def test_constructor_rejects_bad_limits(kw):
    with pytest.raises(ValueError):
        ToolResultCache(**kw)


def test_opt_out_flag_and_header_bypass_and_do_not_populate():
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2), FetchResult(3))
    get(cache, fetch)
    assert get(cache, fetch, opt_out=True).value == 2
    assert get(cache, fetch, headers={"cache-control": "no-store"}).value == 3
    assert get(cache, fetch).value == 1  # original entry intact
    assert fetch.calls == 3


def test_lookalike_header_does_not_opt_out():
    cache, _ = make()
    fetch = Fetch(FetchResult(1))
    get(cache, fetch)
    hit = get(cache, fetch, headers={"cache-control": "x-no-cache"})
    assert hit.source == "hit" and fetch.calls == 1


def test_concurrent_identical_calls_coalesce():
    cache, _ = make()
    started, release = threading.Event(), threading.Event()
    calls = []

    def slow_fetch():
        calls.append(1)
        started.set()
        assert release.wait(5)
        return FetchResult({"items": [1]})

    results, errors = [], []

    def worker():
        try:
            results.append(get(cache, slow_fetch))
        except BaseException as exc:  # noqa: BLE001 - test capture
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    assert started.wait(5)
    release.set()
    for t in threads:
        t.join(5)
    assert not errors and len(calls) == 1 and len(results) == 4
    assert all(r.value == {"items": [1]} for r in results)
    results[0].value["items"].append(9)
    assert any(r.value == {"items": [1]} for r in results[1:])


def test_leader_error_propagates_to_waiters():
    cache, _ = make()
    started, release = threading.Event(), threading.Event()

    def failing_fetch():
        started.set()
        assert release.wait(5)
        return FetchResult(None, status=500)

    errors = []

    def worker():
        try:
            get(cache, failing_fetch, op="github.mergeable")
        except BaseException as exc:  # noqa: BLE001 - test capture
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    assert started.wait(5)
    release.set()
    for t in threads:
        t.join(5)
    assert len(errors) == 3
    assert all(isinstance(e, FetchFailed) for e in errors)


def test_fetch_exception_stale_or_typed_failure_and_interrupt_propagates():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), ConnectionError("down"))
    get(cache, fetch)
    clock.now += 200
    assert get(cache, fetch).stale
    cache2, _ = make()
    with pytest.raises(FetchFailed):
        get(cache2, Fetch(ConnectionError("down")))
    with pytest.raises(KeyboardInterrupt):
        get(cache2, Fetch(KeyboardInterrupt()))


def test_invalidate_by_scope_and_op():
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2), FetchResult(3))
    get(cache, fetch)
    get(cache, fetch, repo_scope="other/repo")
    get(cache, fetch, op="github.issue_view")
    assert cache.invalidate(repo_scope="other/repo") == 1
    assert cache.invalidate(op="github.issue_view") == 1
    assert cache.snapshot()["entries"] == 1
    assert cache.invalidate() == 1


def test_snapshot_has_no_values_identity_or_tokens():
    cache, _ = make()
    secret_value = "PRIVATE-VALUE-MARKER"
    get(cache, Fetch(FetchResult({"title": secret_value})))
    snap = repr(cache.snapshot())
    assert secret_value not in snap
    assert "woozyrabbit123" not in snap and AUTH not in snap
    assert "ghp_" not in snap


def test_error_body_not_leaked_in_exception():
    cache, _ = make()
    fetch = Fetch(FetchResult({"detail": "SECRET-BODY"}, status=422))
    with pytest.raises(FetchFailed) as exc:
        get(cache, fetch)
    assert "SECRET-BODY" not in str(exc.value)
    assert exc.value.status == 422


def test_non_fetchresult_and_bad_status_fail_closed():
    cache, _ = make()
    with pytest.raises(FetchFailed):
        get(cache, Fetch({"not": "a result"}))
    with pytest.raises(FetchFailed):
        get(cache, Fetch(FetchResult(1, status="200")))
    with pytest.raises(FetchFailed):
        get(cache, Fetch(FetchResult(1, status=304)))


# -- checklist gaps / P0 edges (cycle0441 lane A) -------------------------
# Known module defects below are strict xfails: a fix turns the suite red
# until the marker is removed, so the defect cannot silently regress.

@pytest.mark.parametrize("name", ["Send_Message", " send_message ",
                                  "github.send_message",
                                  "mcp__slack__send_message"])
def test_send_tool_name_variants_in_table_still_not_cacheable(monkeypatch, name):
    monkeypatch.setattr(tc, "OP_CLASSES", {**tc.OP_CLASSES, name:
                        ("metadata", 120.0, 900.0, True, frozenset(), frozenset())})
    cache, _ = make()
    fetch = Fetch()
    with pytest.raises(NotCacheable):
        get(cache, fetch, op=name, args={})
    assert fetch.calls == 0


@pytest.mark.parametrize("op", [None, 42, b"github.pr_view", ""])
def test_non_string_op_rejected(op):
    cache, _ = make()
    fetch = Fetch()
    with pytest.raises(NotCacheable):
        get(cache, fetch, op=op, args={})
    assert fetch.calls == 0


@pytest.mark.parametrize("prefix", ["gho_", "ghu_", "ghs_", "ghr_", "GHP_"])
def test_auth_scope_hash_rejects_all_token_prefixes(prefix):
    with pytest.raises(NotCacheable):
        auth_scope_hash(prefix + "a" * 30)


def test_auth_scope_hash_determinism_case_and_boundary():
    assert auth_scope_hash("octocat") == auth_scope_hash(" octocat ")
    # Case splits into two scopes: a miss, never a leak. Pin the choice.
    assert auth_scope_hash("OctoCat") != auth_scope_hash("octocat")
    assert len(auth_scope_hash("a" * 64)) == 64  # rejection is >64 hex


def test_token_absent_from_key():
    key = tc.tool_cache_key("github.pr_view", {"number": 1},
                            repo_scope="woozyrabbit123/megacook",
                            auth_hash=AUTH, agent="milk", trust="public")
    assert "ghp_" not in key and "woozyrabbit123" not in key
    assert len(key) == 64


def test_arg_ordering_and_typed_arg_values():
    cache, _ = make()
    fetch = Fetch(FetchResult("a"))
    get(cache, fetch, op="github.pr_list",
        args={"state": "open", "limit": 5, "page": 1})
    hit = get(cache, fetch, op="github.pr_list",
              args={"page": 1, "limit": 5, "state": "open"})
    assert hit.source == "hit"
    for op, args in (("github.pr_list", {"state": "bogus"}),
                     ("github.pr_list", {"limit": 0}),
                     ("github.checks", {"ref": "  "}),
                     ("github.tree_at_sha",
                      {"sha": "a" * 40, "recursive": "yes"})):
        with pytest.raises(NotCacheable):
            get(cache, fetch, op=op, args=args)
    assert fetch.calls == 1


@pytest.mark.parametrize("args", ["number=1", [("number", 1)],
                                  {"number": math.nan},
                                  {"number": math.inf},
                                  {"number": object()},
                                  {"number": 1, "request_id": "r"}])
def test_bad_args_rejected_without_fetch(args):
    cache, _ = make()
    fetch = Fetch()
    with pytest.raises(NotCacheable):
        get(cache, fetch, args=args)
    assert fetch.calls == 0


def test_expiry_boundary_instant_is_a_miss():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(2))
    get(cache, fetch, ttl_seconds=10)
    clock.now += 10  # now == expires
    assert get(cache, fetch).value == 2


def test_decision_429_and_immutable_500_never_stale():
    cache, clock = make()
    fetch = Fetch(FetchResult({"mergeable": True}),
                  FetchResult(None, status=429, headers={"retry-after": "30"}))
    get(cache, fetch, op="github.mergeable")
    clock.now += 16
    with pytest.raises(RateLimited):
        get(cache, fetch, op="github.mergeable")
    cache2, clock2 = make()
    fetch2 = Fetch(FetchResult("blob"), FetchResult(None, status=503))
    get(cache2, fetch2, op="github.blob_at_sha", args={"sha": "a" * 40})
    clock2.now += 86401
    with pytest.raises(FetchFailed):
        get(cache2, fetch2, op="github.blob_at_sha", args={"sha": "a" * 40})


def test_stale_not_served_on_422():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=422))
    get(cache, fetch)
    clock.now += 200
    with pytest.raises(FetchFailed) as exc:
        get(cache, fetch)
    assert exc.value.status == 422


def test_422_evicts_so_later_500_cannot_serve_ghost():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=422),
                  FetchResult(None, status=500))
    get(cache, fetch)
    clock.now += 200
    with pytest.raises(FetchFailed):
        get(cache, fetch)
    with pytest.raises(FetchFailed):
        get(cache, fetch)


def test_past_max_stale_evicts_entry():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=500))
    get(cache, fetch)
    clock.now = 1000 + 120 + 901
    with pytest.raises(FetchFailed):
        get(cache, fetch)
    assert cache.snapshot()["entries"] == 0


def test_ttl_numeric_string_rejected():
    cache, _ = make()
    with pytest.raises(ValueError):
        get(cache, Fetch(), ttl_seconds="10")


def test_cooldown_retry_at_boundary_and_not_extended_by_blocked_calls():
    cache, clock = make()
    fetch = Fetch(FetchResult(None, status=429, headers={"retry-after": "60"}),
                  FetchResult(1))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == 1060.0
    clock.now = 1059.0
    with pytest.raises(RateLimited) as exc2:
        get(cache, fetch)
    assert exc2.value.retry_at == 1060.0  # blocked call did not extend it
    clock.now = 1060.0  # now == retry_at: fetch allowed
    assert get(cache, fetch).value == 1
    assert fetch.calls == 2


def test_opt_out_429_sets_cooldown():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429, headers={"retry-after": "60"}))
    with pytest.raises(RateLimited):
        get(cache, fetch, opt_out=True)
    with pytest.raises(RateLimited):
        get(cache, fetch)
    assert fetch.calls == 1


def test_cooldown_scoped_by_resource():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429, headers={
                      "retry-after": "60",
                      "x-ratelimit-resource": "search"}),
                  FetchResult("core-ok"))
    with pytest.raises(RateLimited):
        get(cache, fetch, op="github.search", args={"query": "x"})
    assert get(cache, fetch).value == "core-ok"


def test_secondary_403_remaining_zero_uses_reset_for_retry_at():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=403, headers={
        "x-ratelimit-remaining": "0", "x-ratelimit-reset": "1090"}))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == 1090.0


@pytest.mark.parametrize("retry_after,expected", [
    ("0", 1060.0), (float("inf"), 1060.0), (float("nan"), 1060.0),
    (-5, 1060.0),
])
def test_more_absurd_retry_after_bounded(retry_after, expected):
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429,
                              headers={"retry-after": retry_after}))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == expected


def test_retry_after_and_reset_max_wins_and_header_case():
    cache, _ = make()
    fetch = Fetch(FetchResult(None, status=429, headers={
        "Retry-After": "30", "X-RateLimit-Reset": "1200"}))
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch)
    assert exc.value.retry_at == 1200.0
    cache2, _ = make()
    fetch2 = Fetch(FetchResult(None, status=429, headers={
        "retry-after": "90", "x-ratelimit-reset": "500"}))  # reset in past
    with pytest.raises(RateLimited) as exc2:
        get(cache2, fetch2)
    assert exc2.value.retry_at == 1090.0


def test_rate_headers_recorded_per_resource():
    cache, _ = make()
    fetch = Fetch(
        FetchResult(1, headers={"x-ratelimit-resource": "core",
                                "x-ratelimit-remaining": "5",
                                "x-ratelimit-reset": "2000"}),
        FetchResult(2, headers={"x-ratelimit-resource": "search",
                                "x-ratelimit-remaining": "29",
                                "x-ratelimit-reset": "3000"}),
        FetchResult(3))
    get(cache, fetch)
    get(cache, fetch, op="github.search", args={"query": "x"})
    rate = cache.snapshot()["rate"]
    assert rate["core"] == {"remaining": 5, "reset": 2000.0}
    assert rate["search"] == {"remaining": 29, "reset": 3000.0}
    assert get(cache, fetch, op="github.issue_view").value == 3


def test_malformed_rate_header_values_ignored():
    cache, _ = make()
    fetch = Fetch(FetchResult(1, headers={
        "x-ratelimit-remaining": "1.5", "x-ratelimit-reset": "junk"}))
    get(cache, fetch)
    assert cache.snapshot()["rate"].get("core", {}) == {}


def test_snapshot_does_not_leak_resource_header():
    cache, _ = make()
    token = "ghp_" + "s3cr3t" * 6
    get(cache, Fetch(FetchResult(1, headers={
        "x-ratelimit-resource": token, "x-ratelimit-remaining": "5"})))
    assert token not in repr(cache.snapshot())


def test_broken_clock_429_still_blocks_next_call():
    clock = Clock()
    clock.now = math.nan
    cache, _ = make(clock)
    fetch = Fetch(FetchResult(None, status=429, headers={"retry-after": "60"}),
                  FetchResult(1))
    with pytest.raises(RateLimited):
        get(cache, fetch)
    with pytest.raises(RateLimited):
        get(cache, fetch)
    assert fetch.calls == 1


def test_broken_clock_with_recorded_cooldown_fails_closed():
    clock = Clock()
    cache, _ = make(clock)
    fetch = Fetch(FetchResult(None, status=429, headers={"retry-after": "60"}),
                  FetchResult(1))
    with pytest.raises(RateLimited):
        get(cache, fetch)
    clock.now = math.nan  # cannot prove cooldown expired: do not fetch
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch, opt_out=True)
    assert exc.value.retry_at is None
    assert fetch.calls == 1


@pytest.mark.parametrize("value", [object(), {1, 2}, b"bytes",
                                   {"nested": [math.inf]},
                                   {"nested": {"deep": math.nan}}])
def test_unserialisable_or_non_finite_value_never_stored(value):
    cache, _ = make()
    fetch = Fetch(FetchResult(value), FetchResult("second"))
    env = get(cache, fetch)
    assert env.source == "miss"
    assert get(cache, fetch).value == "second"
    assert fetch.calls == 2


def test_deeply_nested_value_returned_not_stored_no_crash():
    value = current = []
    for _ in range(5000):
        child = []
        current.append(child)
        current = child
    cache, _ = make()
    fetch = Fetch(FetchResult(value), FetchResult("second"))
    assert get(cache, fetch).source == "miss"
    assert get(cache, fetch).value == "second"


@pytest.mark.parametrize("complete", [False, "yes", 1, None])
def test_only_complete_true_is_stored(complete):
    cache, _ = make()
    fetch = Fetch(FetchResult([1], complete=complete), FetchResult([2]))
    get(cache, fetch, op="github.pr_list", args={})
    assert get(cache, fetch, op="github.pr_list", args={}).value == [2]
    assert fetch.calls == 2


def test_exact_max_bytes_stored_one_more_not():
    # size = len(canonical JSON) + len(key)=64; "x"*n canonical is n+2.
    cache, _ = make(max_bytes=66 + 10)
    fetch = Fetch(FetchResult("x" * 10), FetchResult("y" * 11),
                  FetchResult("z"))
    get(cache, fetch)
    assert get(cache, fetch).source == "hit"
    get(cache, fetch, op="github.issue_view")  # 11 chars: over cap
    assert get(cache, fetch, op="github.issue_view").value == "z"


def test_lru_bytes_eviction_hit_recency_and_replace_no_double_count():
    cache, clock = make(max_bytes=250)  # each entry: 52 canonical + 64 key
    fetch = Fetch(FetchResult("a" * 50), FetchResult("b" * 50),
                  FetchResult("c" * 50))
    get(cache, fetch, args={"number": 1})
    get(cache, fetch, args={"number": 2})
    snap = cache.snapshot()
    assert snap["bytes"] == 232 and snap["entries"] == 2
    get(cache, fetch, args={"number": 1})  # hit refreshes recency
    get(cache, fetch, args={"number": 3})  # evicts number=2, not 1
    assert cache.snapshot()["entries"] == 2
    fetch2 = Fetch(FetchResult("d" * 50))
    assert get(cache, fetch2, args={"number": 1}).source == "hit"
    assert fetch2.calls == 0
    # Replacing an expired entry does not double-count bytes.
    clock.now += 200
    before = cache.snapshot()["bytes"]
    get(cache, Fetch(FetchResult("a" * 50)), args={"number": 1})
    assert cache.snapshot()["bytes"] == before


@pytest.mark.parametrize("kw", [{"max_entries": math.inf},
                                {"max_entries": "10"},
                                {"max_bytes": None},
                                {"max_bytes": 2.5},
                                {"wait_timeout": math.nan},
                                {"wait_timeout": True},
                                {"wait_timeout": 10 ** 400},
                                {"clock": 42}])
def test_constructor_more_bad_limits(kw):
    with pytest.raises(ValueError):
        ToolResultCache(**kw)


@pytest.mark.parametrize("kw", [{"max_entries": 10 ** 400},
                                {"max_bytes": 10 ** 400}])
def test_constructor_huge_limits_rejected(kw):
    with pytest.raises(ValueError):
        ToolResultCache(**kw)


def test_opt_out_with_no_entry_does_not_populate():
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2))
    assert get(cache, fetch, opt_out=True).value == 1
    assert get(cache, fetch).value == 2
    assert fetch.calls == 2


@pytest.mark.parametrize("headers", [{"cache-control": "no-cache"},
                                     {"cache-control": "max-age=0"},
                                     {"x-megacook-cache": "bypass"}])
def test_other_opt_out_headers(headers):
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2))
    get(cache, fetch)
    assert get(cache, fetch, headers=headers).value == 2


def test_different_keys_do_not_coalesce():
    cache, _ = make()
    barrier = threading.Barrier(2)

    def make_fetch(value):
        def fetch():
            barrier.wait(5)  # both leaders must be in flight together
            return FetchResult(value)
        return fetch

    results = {}

    def worker(number):
        results[number] = get(cache, make_fetch(number),
                              args={"number": number}).value

    threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert results == {1: 1, 2: 2}


class _CountingInflight(tc.Inflight):
    """Signals when N waiters have joined, for deterministic coalescing."""

    def __init__(self, target):
        super().__init__()
        self.target = target
        self.waiters = 0
        self.all_waiting = threading.Event()
        self._count_lock = threading.Lock()

    def wait(self, slot, timeout):
        with self._count_lock:
            self.waiters += 1
            if self.waiters >= self.target:
                self.all_waiting.set()
        return super().wait(slot, timeout)


def _coalesce(monkeypatch, cache, fetch, workers=3, **get_kw):
    counting = _CountingInflight(workers - 1)
    cache._inflight = counting
    results, errors = [], []

    def worker():
        try:
            results.append(get(cache, fetch, **get_kw))
        except BaseException as exc:  # noqa: BLE001 - test capture
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    return threads, results, errors, counting


def test_coalesced_waiters_independent_copies_and_counter(monkeypatch):
    cache, _ = make()
    release = threading.Event()
    calls = []

    def slow():
        calls.append(1)
        assert release.wait(5)
        return FetchResult({"items": [1]})

    threads, results, errors, counting = _coalesce(monkeypatch, cache, slow)
    assert counting.all_waiting.wait(5)
    release.set()
    for t in threads:
        t.join(5)
    assert not errors and len(calls) == 1 and len(results) == 3
    results[0].value["items"].append(9)
    assert all(r.value == {"items": [1]} for r in results[1:])
    assert cache.snapshot()["misses"] == 1  # waiters are not extra misses


def test_coalesced_waiters_share_stale_and_leader_base_exception(monkeypatch):
    cache, clock = make()
    get(cache, Fetch(FetchResult("old")))
    clock.now += 200
    release = threading.Event()

    def failing():
        assert release.wait(5)
        return FetchResult(None, status=500)

    threads, results, errors, counting = _coalesce(monkeypatch, cache, failing)
    assert counting.all_waiting.wait(5)
    release.set()
    for t in threads:
        t.join(5)
    assert not errors and len(results) == 3
    assert all(r.stale and r.value == "old" for r in results)

    cache2, _ = make()
    release2 = threading.Event()

    def interrupting():
        assert release2.wait(5)
        raise KeyboardInterrupt

    threads, results, errors, counting = _coalesce(
        monkeypatch, cache2, interrupting)
    assert counting.all_waiting.wait(5)
    release2.set()
    for t in threads:
        t.join(5)
    assert len(errors) == 3
    assert all(isinstance(e, KeyboardInterrupt) for e in errors)
    # Inflight slot freed: next call can fetch.
    assert get(cache2, Fetch(FetchResult(1))).value == 1


def test_opt_out_does_not_join_inflight_leader():
    cache, _ = make()
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        assert release.wait(5)
        return FetchResult("leader")

    leader = threading.Thread(
        target=lambda: get(cache, slow), daemon=True)
    leader.start()
    assert started.wait(5)
    env = get(cache, Fetch(FetchResult("opt-out")), opt_out=True)
    assert env.value == "opt-out"
    release.set()
    leader.join(5)


def test_invalidate_during_inflight_does_not_resurrect():
    cache, _ = make()
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        assert release.wait(5)
        return FetchResult(1)

    leader = threading.Thread(target=lambda: get(cache, slow), daemon=True)
    leader.start()
    assert started.wait(5)
    cache.invalidate(repo_scope="woozyrabbit123/megacook")
    release.set()
    leader.join(5)
    fetch = Fetch(FetchResult(2))
    assert get(cache, fetch).value == 2


def test_invalidate_combined_no_match_and_cooldown_preserved():
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2),
                  FetchResult(None, status=429, headers={"retry-after": "60"}))
    get(cache, fetch)
    get(cache, fetch, op="github.issue_view")
    assert cache.invalidate(repo_scope="woozyrabbit123/megacook",
                            op="github.pr_view") == 1
    assert cache.invalidate(repo_scope="nope/repo") == 0
    with pytest.raises(RateLimited):
        get(cache, fetch, op="github.search", args={"query": "x"})
    cache.invalidate()
    with pytest.raises(RateLimited):  # invalidate does not clear cooldown
        get(cache, fetch, op="github.search", args={"query": "x"})
    assert fetch.calls == 3
    with pytest.raises(ValueError):
        cache.invalidate(repo_scope=42)


def test_snapshot_counters_and_copy_isolation():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(None, status=500))
    get(cache, fetch)                       # miss
    get(cache, fetch)                       # hit
    with pytest.raises(NotCacheable):
        get(cache, fetch, op="github.nope", args={})
    clock.now += 200
    assert get(cache, fetch).stale          # stale_error serve
    snap = cache.snapshot()
    assert snap["misses"] == 2 and snap["hits"] == 1
    assert snap["stale_served"] == 1 and snap["not_cacheable"] == 1
    assert snap["entries"] == 1 and snap["schema"] == tc.SCHEMA
    snap["hits"] = 999
    snap["rate"]["core"] = {"remaining": 0}
    assert cache.snapshot()["hits"] == 1
    assert cache.snapshot()["rate"] == {"core": {}}  # copy, not alias


def test_error_headers_not_leaked_and_non_200_success_stored():
    cache, _ = make()
    fetch = Fetch(FetchResult({"detail": "SECRET"}, status=403, headers={
        "authorization": "Bearer SECRET-TOKEN"}))
    with pytest.raises(FetchFailed) as exc:
        get(cache, fetch)
    assert "SECRET" not in str(exc.value)
    assert "SECRET" not in repr(cache.snapshot())
    for status in (201, 204):
        cache2, _ = make()
        fetch2 = Fetch(FetchResult(status, status=status))
        get(cache2, fetch2)
        assert get(cache2, fetch2).source == "hit"
        assert fetch2.calls == 1


@pytest.mark.parametrize("status", [True, 99, 600, 301, 422])
def test_bad_or_redirect_status_fails_closed(status):
    cache, _ = make()
    with pytest.raises(FetchFailed):
        get(cache, Fetch(FetchResult(1, status=status)))
    assert cache.snapshot()["entries"] == 0


# -- hostile-review amendments ---------------------------------------------

def test_immutable_sha_must_be_full_hex_not_branch_name():
    cache, _ = make()
    fetch = Fetch(FetchResult(1))
    with pytest.raises(NotCacheable):
        get(cache, fetch, op="github.blob_at_sha", args={"sha": "main"})
    assert get(cache, fetch, op="github.blob_at_sha",
               args={"sha": "a" * 40}).value == 1


def test_remaining_zero_on_success_sets_cooldown():
    cache, clock = make()
    fetch = Fetch(FetchResult(1, headers={"x-ratelimit-remaining": "0",
                                          "x-ratelimit-reset": "1300"}))
    assert get(cache, fetch).value == 1
    clock.now += 200  # expired; budget exhausted until 1300
    with pytest.raises(RateLimited) as exc:
        get(cache, fetch, op="github.issue_view")
    assert exc.value.retry_at == 1300.0 and fetch.calls == 1


def test_401_evicts_all_entries_for_auth_scope():
    cache, _ = make()
    fetch = Fetch(FetchResult(1), FetchResult(2),
                  FetchResult(None, status=401), FetchResult(3))
    get(cache, fetch)
    get(cache, fetch, op="github.issue_view")
    with pytest.raises(FetchFailed):
        get(cache, fetch, op="github.repo_view", args={})
    assert cache.snapshot()["entries"] == 0
    assert get(cache, fetch).value == 3


def test_response_private_no_store_never_stored():
    cache, _ = make()
    fetch = Fetch(FetchResult(1, headers={"cache-control": "private"}),
                  FetchResult(2, headers={"cache-control": "no-store"}))
    assert get(cache, fetch).value == 1
    assert get(cache, fetch).value == 2 and fetch.calls == 2


def test_malformed_request_headers_fail_closed():
    cache, _ = make()
    fetch = Fetch()
    with pytest.raises(ValueError):
        get(cache, fetch, headers=[("cache-control", "no-store")])
    assert fetch.calls == 0


def test_caller_ttl_bounds_hit_age():
    cache, clock = make()
    fetch = Fetch(FetchResult(1), FetchResult(2))
    get(cache, fetch)
    clock.now += 30
    assert get(cache, fetch, ttl_seconds=10).value == 2


def test_tuple_and_int_key_values_not_stored():
    cache, _ = make()
    fetch = Fetch(FetchResult((1, 2)), FetchResult((1, 2)),
                  FetchResult({1: "a"}), FetchResult({1: "a"}))
    get(cache, fetch); get(cache, fetch)
    get(cache, fetch, op="github.issue_view")
    get(cache, fetch, op="github.issue_view")
    assert fetch.calls == 4


def test_deeply_nested_value_not_stored_no_crash():
    cache, _ = make()
    deep = current = []
    for _ in range(200):
        nxt = []
        current.append(nxt)
        current = nxt
    fetch = Fetch(FetchResult(deep), FetchResult(deep))
    get(cache, fetch); get(cache, fetch)
    assert fetch.calls == 2


def test_invalidate_during_fetch_does_not_resurrect():
    cache, _ = make()
    calls = []

    def fetch():
        calls.append(1)
        cache.invalidate()
        return FetchResult(1)

    assert get(cache, fetch).value == 1
    assert cache.snapshot()["entries"] == 0
