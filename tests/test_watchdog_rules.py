import math

import pytest

from megacook.watchdog_rules import WatchdogConfig, WatchdogRules


def make(clock=[1000.0], kill=None, **cfg):
    return WatchdogRules(WatchdogConfig(**cfg), kill_switch=kill,
                         clock=lambda: clock[0])


def test_healthy_heartbeat_no_heal():
    clock = [1000.0]
    w = make(clock)
    calls = []
    assert w.register("a", lambda t: calls.append(t) or True)
    assert w.heartbeat("a", 1000.0)
    clock[0] = 1010.0
    assert [(d.action, d.count) for d in w.evaluate()] == [("healthy", 1)]
    assert calls == []


def test_stale_heals_and_resets():
    clock = [1000.0]
    w = make(clock, stale_after=30)
    assert w.register("a", lambda t: True)
    w.heartbeat("a", 1000.0)
    clock[0] = 1031.0
    assert w.evaluate()[0].action == "healed"
    assert w.evaluate()[0].action == "healthy"


def test_never_seen_is_stale():
    w = make()
    w.register("a", lambda t: True)
    assert w.evaluate()[0].action == "healed"


def test_bounded_attempts_then_evict_once():
    clock = [1000.0]
    evicted = []
    w = make(clock, max_attempts=2, base_backoff=1, cooldown=1)
    w.register("a", lambda t: False, evict=lambda t: evicted.append(t))
    w.evaluate()                      # attempt 1
    clock[0] += 5
    acts = [d.action for d in w.evaluate()]  # attempt 2 -> evict
    assert "evicted" in acts and evicted == ["a"]
    clock[0] += 100
    assert w.evaluate() == []         # never healed again
    assert evicted == ["a"]


def test_backoff_and_cooldown_skip():
    clock = [1000.0]
    calls = []
    w = make(clock, max_attempts=5, base_backoff=10, cooldown=10)
    w.register("a", lambda t: calls.append(clock[0]) or False)
    w.evaluate()
    clock[0] += 5
    assert w.evaluate()[0].action == "cooldown"
    clock[0] += 6
    w.evaluate()
    assert calls == [1000.0, 1011.0]


def test_kill_switch_refuses_all():
    for kill in (lambda: True, lambda: 1, lambda: None,
                 lambda: (_ for _ in ()).throw(RuntimeError())):
        w = make(kill=kill)
        calls = []
        w.register("a", lambda t: calls.append(t) or True)
        assert w.evaluate()[0].action == "refused"
        assert calls == []
        assert w.poison("a") is False


def test_kill_switch_explicit_false_allows():
    w = make(kill=lambda: False)
    w.register("a", lambda t: True)
    assert w.evaluate()[0].action == "healed"


@pytest.mark.parametrize("bad", [True, "1000", math.nan, math.inf,
                                 -1, 99999999999, None.__class__])
def test_hostile_heartbeat_timestamps_refused(bad):
    w = make()
    w.register("a", lambda t: True)
    assert w.heartbeat("a", bad) is False


def test_future_heartbeat_refused():
    clock = [1000.0]
    w = make(clock)
    w.register("a", lambda t: True)
    assert w.heartbeat("a", 9999.0) is False


def test_heartbeat_never_rewinds():
    w = make()
    w.register("a", lambda t: True)
    assert w.heartbeat("a", 1000.0)
    assert w.heartbeat("a", 900.0) is False


def test_poison_evicts_once_never_heals():
    evicted = []
    w = make()
    w.register("a", lambda t: True, evict=lambda t: evicted.append(t))
    w.heartbeat("a", 1000.0)
    assert w.poison("a") is True
    assert w.poison("a") is False
    assert w.heartbeat("a", 1000.0) is False
    assert w.evaluate() == []
    assert evicted == ["a"]


def test_heal_exception_and_nonbool_fail_closed():
    clock = [1000.0]
    w = make(clock, max_attempts=1)
    w.register("a", lambda t: (_ for _ in ()).throw(RuntimeError()))
    acts = [d.action for d in w.evaluate()]
    assert "heal_failed" in acts and "evicted" in acts
    w2 = make(clock, max_attempts=1)
    w2.register("b", lambda t: "yes")  # truthy is not True
    assert "heal_failed" in [d.action for d in w2.evaluate()]


def test_evict_hook_failure_still_evicted():
    w = make()
    w.register("a", lambda t: True,
               evict=lambda t: (_ for _ in ()).throw(RuntimeError()))
    assert w.poison("a") is True
    assert w.stats()["evicted_targets"] == 1


@pytest.mark.parametrize("cfg", [
    dict(stale_after=0), dict(stale_after=math.inf), dict(max_attempts=0),
    dict(max_attempts=True), dict(max_attempts=99), dict(base_backoff=-1),
    dict(base_backoff=10, max_backoff=5), dict(cooldown="x"),
])
def test_config_bounds_fail_closed(cfg):
    with pytest.raises(ValueError):
        WatchdogConfig(**cfg)


def test_register_validation_and_bound():
    w = make()
    assert w.register("", lambda t: True) is False
    assert w.register("x" * 200, lambda t: True) is False
    assert w.register("a", "not-callable") is False
    assert w.register("a", lambda t: True)
    assert w.register("a", lambda t: True) is False  # duplicate


def test_broken_clock_refuses():
    w = WatchdogRules(clock=lambda: (_ for _ in ()).throw(RuntimeError()))
    w.register("a", lambda t: True)
    assert w.evaluate()[0].action == "refused"
    w2 = WatchdogRules(clock=lambda: "soon")
    w2.register("a", lambda t: True)
    assert w2.evaluate()[0].action == "refused"


def test_stats_counts_only_no_ids():
    w = make()
    w.register("secret-worker-1", lambda t: True)
    w.evaluate()
    stats = w.stats()
    assert "secret-worker-1" not in repr(stats)
    assert stats["healed"] == 1 and stats["targets"] == 1
