"""Tests for quota_tracker (Tier 3, Milk cycle1003-laneB).

On main, where ``megacook/quota_tracker.py`` does not exist, collection fails
-- that is the fail-on-main half of the proof gate.

Runnable with pytest or plain unittest (no third-party deps).
"""

import gc
import hashlib
import json
import os
import tempfile
import threading
import unittest

import megacook.quota_tracker as quota_module
from megacook.quota_tracker import QuotaError, QuotaTracker, Reservation

BASE = 1_700_000_000.0  # wall-clock epoch; monotonic values are refused


class FakeClock:
    def __init__(self, now=BASE):
        self.now = now

    def __call__(self):
        return self.now


_TEST_TMPS = []  # keep temp dirs alive for the whole test process


def new_tracker(clock=None, state_path=None):
    clock = clock or FakeClock()
    tmp = None
    if state_path is None:
        tmp = tempfile.TemporaryDirectory()
        _TEST_TMPS.append(tmp)
        state_path = os.path.join(tmp.name, "quota-state.json")
    tracker = QuotaTracker(clock=clock, state_path=state_path)
    tracker._test_tmp = tmp  # keep the temp dir alive with the tracker
    tracker._test_state_path = state_path
    return tracker


def make(clock=None, **kw):
    clock = clock or FakeClock()
    tracker = new_tracker(clock)
    args = dict(free_only=True, limit_requests=3, window_seconds=60,
                limit_tokens=100)
    args.update(kw)
    tracker.register("groq", "model-a", **args)
    return tracker, clock


def complete(tracker, decision, actual_tokens=0):
    tracker.mark_dispatched(decision.reservation)
    tracker.record_usage(decision.reservation, actual_tokens=actual_tokens)


def edit_state(path, mutate, recompute_checksum=True):
    """Tamper with persisted state JSON (hostile-review helper).

    Recomputing the checksum is the strong case: a plain sha256 is
    not a secret, so regression/invariant checks must catch the
    tamper even with a valid checksum.
    """
    with open(path, "rb") as fh:
        payload = json.loads(fh.read().decode("utf-8"))
    mutate(payload)
    if recompute_checksum and "checksum" in payload:
        payload.pop("checksum")
        canonical = json.dumps(payload, sort_keys=True,
                               separators=(",", ":"),
                               allow_nan=False).encode("utf-8")
        payload["checksum"] = hashlib.sha256(canonical).hexdigest()
    with open(path, "wb") as fh:
        fh.write(json.dumps(payload, sort_keys=True,
                            separators=(",", ":")).encode("utf-8"))


class RegistrationTests(unittest.TestCase):
    def test_free_only_must_be_exactly_true(self):
        for bad in (False, None, 1, "yes", 0):
            tracker = new_tracker()
            with self.assertRaises(QuotaError):
                tracker.register(
                    "groq", "m", free_only=bad,
                    limit_requests=1, window_seconds=60, limit_tokens=100,
                )

    def test_bad_limits_refused(self):
        for kw in (
            dict(limit_requests=0), dict(limit_requests=-1),
            dict(limit_requests=True), dict(limit_requests=1.5),
            dict(limit_tokens=0), dict(limit_tokens=-5), dict(limit_tokens=None),
            dict(window_seconds=0), dict(window_seconds=-1),
            dict(window_seconds=0.001),
            dict(window_seconds=float("inf")),
            dict(window_seconds=float("nan")),
        ):
            tracker = new_tracker()
            args = dict(free_only=True, limit_requests=3, window_seconds=60,
                        limit_tokens=100)
            args.update(kw)
            with self.assertRaises(QuotaError, msg=str(kw)):
                tracker.register("groq", "m", **args)

    def test_bad_identity_refused(self):
        tracker = new_tracker()
        for provider, model in (("", "m"), ("Groq!", "m"), ("groq", ""),
                                ("groq", "m m"), (None, "m"), ("groq", None),
                                ("groq\n", "m"), ("groq", "model-a\n")):
            with self.assertRaises(QuotaError):
                tracker.register(
                    provider, model, free_only=True,
                    limit_requests=1, window_seconds=60, limit_tokens=100,
                )

    def test_model_casefolded_same_lane(self):
        tracker, _ = make()
        with self.assertRaises(QuotaError):
            tracker.register("groq", "MODEL-A", free_only=True,
                             limit_requests=99, window_seconds=60,
                             limit_tokens=100)
        self.assertTrue(tracker.reserve("groq", "Model-A", est_tokens=1).allowed)

    def test_reregister_refused_cannot_reset_quota(self):
        tracker, _ = make()
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        # Identical config (restart re-registration) is idempotent and
        # preserves spent quota; a different config is refused.
        tracker.register("groq", "model-a", free_only=True,
                         limit_requests=3, window_seconds=60,
                         limit_tokens=100)
        with self.assertRaises(QuotaError):
            tracker.register("groq", "model-a", free_only=True,
                             limit_requests=99, window_seconds=60,
                             limit_tokens=100)
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_lane_cap(self):
        tracker = new_tracker()
        for i in range(256):
            tracker.register("groq", f"m{i}", free_only=True,
                             limit_requests=1, window_seconds=60, limit_tokens=100)
        with self.assertRaises(QuotaError):
            tracker.register("groq", "one-too-many", free_only=True,
                             limit_requests=1, window_seconds=60, limit_tokens=100)


class ReserveTests(unittest.TestCase):
    def test_unknown_lane_denied(self):
        tracker, _ = make()
        decision = tracker.reserve("groq", "other", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "unknown_lane")
        self.assertIsNone(decision.reservation)

    def test_requests_exhaust_then_window_resets(self):
        tracker, clock = make()
        for _ in range(3):
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
            self.assertTrue(decision.allowed)
            complete(tracker, decision)
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "requests_exhausted")
        self.assertGreater(denied.retry_after_seconds, 0)
        clock.now += 61
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_denied_reservation_does_not_count(self):
        tracker, clock = make(limit_requests=1)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertTrue(decision.allowed)
        complete(tracker, decision)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now += 61
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertTrue(decision.allowed)
        self.assertEqual(decision.remaining_requests, 0)

    def test_token_limit_and_estimate(self):
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=60).allowed)
        denied = tracker.reserve("groq", "model-a", est_tokens=41)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "tokens_exhausted")
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=40).allowed)

    def test_est_zero_on_token_limited_lane_denied(self):
        tracker, _ = make(limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=0)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "bad_est_tokens")

    def test_est_exceeds_limit_is_permanent(self):
        tracker, _ = make(limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=101)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "est_exceeds_limit")
        self.assertIsNone(decision.retry_after_seconds)

    def test_bad_est_tokens_denied_not_counted(self):
        tracker, _ = make()
        for bad in (-1, True, 1.5, "10", None):
            decision = tracker.reserve("groq", "model-a", est_tokens=bad)
            self.assertFalse(decision.allowed, msg=repr(bad))
        self.assertEqual(
            tracker.snapshot()["lanes"][0]["used_requests"], 0)

    def test_broken_clock_denies(self):
        tracker, clock = make()
        for bad_now in (float("nan"), float("inf"), 10**400, 1e308, -1e308):
            clock.now = bad_now
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
            self.assertFalse(decision.allowed, msg=repr(bad_now))
            self.assertEqual(decision.reason, "clock_broken")

    def test_clock_subclass_and_identity_subclass_refused(self):
        class EvilFloat(float):
            pass

        class EvilStr(str):
            pass

        tracker, clock = make()
        clock.now = EvilFloat(BASE)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now = BASE
        decision = tracker.reserve(EvilStr("groq"), "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "bad_lane_identity")

    def test_clock_backwards_poisons_until_window_end(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        complete(tracker, decision)
        clock.now -= 500
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "usage_unknown")
        self.assertTrue(
            denied.retry_after_seconds == denied.retry_after_seconds
            and denied.retry_after_seconds != float("inf")
        )
        clock.now = BASE  # forwards again, same window: still denied
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now += 61
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_concurrent_reserve_never_overspends(self):
        tracker, _ = make(limit_requests=50)
        results = []

        def worker():
            for _ in range(20):
                results.append(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(results), 50)


class RecordingTests(unittest.TestCase):
    def test_record_usage_reconciles_stored_estimate(self):
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=80)
        complete(tracker, decision, actual_tokens=10)
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=90).allowed)

    def test_overreported_usage_poisons_until_reset(self):
        tracker, clock = make(limit_requests=10, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=10)
        complete(tracker, decision, actual_tokens=101)
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "usage_unknown")
        clock.now += 61
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_used_tokens_capped_on_overreport(self):
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        complete(tracker, decision, actual_tokens=10_000)
        self.assertEqual(
            tracker.snapshot()["lanes"][0]["used_tokens"], 101)

    def test_unknown_usage_poisons(self):
        tracker, _ = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_unknown_usage(decision.reservation)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_rate_limited_cooldown(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_rate_limited(decision.reservation,
                                    retry_after_seconds=30)
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "rate_limited")
        self.assertAlmostEqual(denied.retry_after_seconds, 30)
        clock.now += 31
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_bad_retry_after_gets_max_cooldown(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_rate_limited(decision.reservation,
                                    retry_after_seconds="soon")
        clock.now += 3600
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_long_retry_after_never_shortened(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_rate_limited(decision.reservation,
                                    retry_after_seconds=48 * 3600)
        clock.now += 25 * 3600
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "rate_limited")

    def test_tiny_retry_after_floored(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_rate_limited(decision.reservation,
                                    retry_after_seconds=0.001)
        clock.now += 0.5
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now += 0.6
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_cooldown_only_extends(self):
        tracker, clock = make()
        first = tracker.reserve("groq", "model-a", est_tokens=1)
        second = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(first.reservation)
        tracker.mark_dispatched(second.reservation)
        tracker.record_rate_limited(first.reservation,
                                    retry_after_seconds=100)
        tracker.record_rate_limited(second.reservation,
                                    retry_after_seconds=1)
        clock.now += 50
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)


class HandleLifecycleTests(unittest.TestCase):
    """Hostile P0-1: no minting quota by replay / refund / stale use."""

    def test_replay_cannot_mint_quota(self):
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        a = tracker.reserve("groq", "model-a", est_tokens=100)
        complete(tracker, a, actual_tokens=0)  # legit refund, used=0
        b = tracker.reserve("groq", "model-a", est_tokens=100)
        self.assertTrue(b.allowed)
        with self.assertRaises(QuotaError):  # replay A's recording
            tracker.record_usage(a.reservation, actual_tokens=0)
        # B still counted and provider poisoned: C denied either way.
        c = tracker.reserve("groq", "model-a", est_tokens=100)
        self.assertFalse(c.allowed)

    def test_duplicate_record_raises_and_poisons(self):
        tracker, _ = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        complete(tracker, decision)
        with self.assertRaises(QuotaError):
            tracker.record_unknown_usage(decision.reservation)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_record_without_reserve_raises_and_poisons_provider(self):
        tracker, _ = make()
        tracker.register("other", "model-x", free_only=True,
                         limit_requests=3, window_seconds=60, limit_tokens=100)
        forged = Reservation(999, "groq", "model-a", 1, 0, BASE + 60)
        with self.assertRaises(QuotaError):
            tracker.record_usage(forged, actual_tokens=0)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertTrue(tracker.reserve("other", "model-x", est_tokens=1).allowed)

    def test_forged_handle_fields_poison_and_consume(self):
        tracker, _ = make(limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=10)
        handle = decision.reservation
        forged = Reservation(handle.reservation_id, "groq", "model-a",
                             10_000, handle.generation, handle.expires_at)
        tracker.mark_dispatched(handle)
        with self.assertRaises(QuotaError):
            tracker.record_usage(forged, actual_tokens=0)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_stale_dispatch_refused_and_poisons(self):
        tracker, clock = make(limit_requests=1)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        clock.now += 61  # window rolled; handle is from generation 0
        with self.assertRaises(QuotaError):
            tracker.mark_dispatched(decision.reservation)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_dispatch_at_exact_window_boundary_refused(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        clock.now += 60
        with self.assertRaises(QuotaError):
            tracker.mark_dispatched(decision.reservation)

    def test_never_recorded_handle_poisons_on_expiry(self):
        tracker, clock = make()
        tracker.reserve("groq", "model-a", est_tokens=1)  # forgotten entirely
        clock.now += 61
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "usage_unknown")
        clock.now += 61  # poison was for that window only
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_cancel_before_dispatch_refunds(self):
        tracker, _ = make(limit_requests=1, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=100)
        tracker.cancel(decision.reservation)
        again = tracker.reserve("groq", "model-a", est_tokens=100)
        self.assertTrue(again.allowed)

    def test_cancel_after_dispatch_refused_then_record_ok(self):
        tracker, _ = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        with self.assertRaises(QuotaError):
            tracker.cancel(decision.reservation)
        tracker.record_usage(decision.reservation, actual_tokens=0)
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_record_before_dispatch_refused_estimate_stays(self):
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=100)
        with self.assertRaises(QuotaError):
            tracker.record_usage(decision.reservation, actual_tokens=0)
        # Estimate still counted; lifecycle can still complete.
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        complete(tracker, decision, actual_tokens=0)
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=100).allowed)

    def test_concurrent_duplicate_record_exactly_one_succeeds(self):
        tracker, _ = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        outcomes = []

        def worker():
            try:
                tracker.record_usage(decision.reservation, actual_tokens=0)
                outcomes.append("ok")
            except QuotaError:
                outcomes.append("error")

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(outcomes.count("ok"), 1)
        self.assertEqual(outcomes.count("error"), 7)


class LateRecordingTests(unittest.TestCase):
    """Hostile P0-2: late recording is not forgiven by window rollover."""

    def test_unknown_usage_recorded_after_expiry_poisons_new_window(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        clock.now += 61  # no intervening reserve/snapshot
        with self.assertRaises(QuotaError):
            tracker.record_unknown_usage(decision.reservation)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_overreport_recorded_after_expiry_poisons_new_window(self):
        tracker, clock = make(limit_requests=10, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=10)
        tracker.mark_dispatched(decision.reservation)
        clock.now += 61
        with self.assertRaises(QuotaError):
            tracker.record_usage(decision.reservation, actual_tokens=101)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_late_refund_cannot_subtract_from_new_window(self):
        tracker, clock = make(limit_requests=10, limit_tokens=100)
        a = tracker.reserve("groq", "model-a", est_tokens=100)
        tracker.mark_dispatched(a.reservation)
        clock.now += 61
        # First touch in new window sweeps A's expired handle: poison,
        # so no fresh quota is minted by A's late refund either.
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=100).allowed)
        with self.assertRaises(QuotaError):
            tracker.record_usage(a.reservation, actual_tokens=0)


class MalformedRecordingTests(unittest.TestCase):
    """Hostile P0-3: bad recording input poisons before raising."""

    def test_bad_actual_tokens_poison(self):
        for bad in (10_000_001, 1.5, "123", -1, True, None):
            tracker, _ = make(limit_requests=10, limit_tokens=100)
            decision = tracker.reserve("groq", "model-a", est_tokens=10)
            tracker.mark_dispatched(decision.reservation)
            with self.assertRaises(QuotaError, msg=repr(bad)):
                tracker.record_usage(decision.reservation, actual_tokens=bad)
            denied = tracker.reserve("groq", "model-a", est_tokens=1)
            self.assertFalse(denied.allowed, msg=repr(bad))
            self.assertEqual(denied.reason, "usage_unknown")

    def test_non_handle_recording_poisons_globally(self):
        tracker, _ = make()
        tracker.register("other", "model-x", free_only=True,
                         limit_requests=3, window_seconds=60, limit_tokens=100)
        with self.assertRaises(QuotaError):
            tracker.record_usage("groq", actual_tokens=1)
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertFalse(tracker.reserve("other", "model-x", est_tokens=1).allowed)

    def test_unattributable_handle_poisons_globally(self):
        tracker, _ = make()
        tracker.register("other", "model-x", free_only=True,
                         limit_requests=3, window_seconds=60, limit_tokens=100)
        forged = Reservation(999, "Groq!", "model-a", 1, 0, BASE + 60)
        with self.assertRaises(QuotaError):
            tracker.record_unknown_usage(forged)
        self.assertFalse(tracker.reserve("other", "model-x", est_tokens=1).allowed)

    def test_broken_clock_recording_poisons(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        clock.now = float("nan")
        with self.assertRaises(QuotaError):
            tracker.record_usage(decision.reservation, actual_tokens=1)
        clock.now = BASE
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_rate_limited_unknown_handle_broken_clock_poisons(self):
        tracker, clock = make()
        forged = Reservation(999, "groq", "model-a", 1, 0, BASE + 60)
        clock.now = float("nan")
        with self.assertRaises(QuotaError):
            tracker.record_rate_limited(forged, retry_after_seconds=5)
        clock.now = BASE
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)


class ProviderScopeTests(unittest.TestCase):
    """Hostile P0-4: model-switching must not dodge 429/poison."""

    def make_two_models(self):
        tracker, clock = make()
        tracker.register("groq", "model-b", free_only=True,
                         limit_requests=3, window_seconds=60, limit_tokens=100)
        tracker.register("other", "model-x", free_only=True,
                         limit_requests=3, window_seconds=60, limit_tokens=100)
        return tracker, clock

    def test_429_on_one_model_denies_sibling_model(self):
        tracker, clock = self.make_two_models()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_rate_limited(decision.reservation,
                                    retry_after_seconds=30)
        denied = tracker.reserve("groq", "model-b", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "rate_limited")
        self.assertTrue(tracker.reserve("other", "model-x", est_tokens=1).allowed)
        clock.now += 31
        self.assertTrue(tracker.reserve("groq", "model-b", est_tokens=1).allowed)
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_unknown_usage_on_one_model_denies_sibling_model(self):
        tracker, _ = self.make_two_models()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_unknown_usage(decision.reservation)
        denied = tracker.reserve("groq", "model-b", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "usage_unknown")
        self.assertTrue(tracker.reserve("other", "model-x", est_tokens=1).allowed)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_counts_only_no_model_id(self):
        tracker, _ = make(limit_tokens=100)
        tracker.reserve("groq", "model-a", est_tokens=5)
        snap = tracker.snapshot()
        self.assertEqual(snap["lane_count"], 1)
        self.assertFalse(snap["clock_broken"])
        self.assertEqual(snap["pending"], 1)
        lane = snap["lanes"][0]
        self.assertEqual(lane["provider"], "groq")
        self.assertEqual(lane["lane"], 0)
        self.assertEqual(lane["used_requests"], 1)
        self.assertEqual(lane["used_tokens"], 5)
        self.assertNotIn("model-a", repr(snap))

    def test_snapshot_does_not_clear_expired_pending_poison(self):
        tracker, clock = make()
        tracker.reserve("groq", "model-a", est_tokens=1)
        clock.now += 61
        snap = tracker.snapshot()
        self.assertTrue(snap["lanes"][0]["poisoned"])
        self.assertEqual(snap["lanes"][0]["used_requests"], 0)
        # Snapshot mutated nothing: next reserve still denied.
        self.assertFalse(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_snapshot_broken_clock_conservative_and_non_mutating(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        complete(tracker, decision)
        clock.now = float("nan")
        snap = tracker.snapshot()
        self.assertTrue(snap["clock_broken"])
        self.assertTrue(snap["lanes"][0]["cooling_down"])
        self.assertTrue(snap["lanes"][0]["poisoned"])
        clock.now = BASE
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_snapshot_sibling_lanes_distinguishable(self):
        tracker, _ = make()
        tracker.register("groq", "model-b", free_only=True,
                         limit_requests=3, window_seconds=60, limit_tokens=100)
        snap = tracker.snapshot()
        self.assertEqual([lane["lane"] for lane in snap["lanes"]], [0, 1])


class PersistenceTests(unittest.TestCase):
    """Hostile P0-5: restart / fresh tracker / second worker must not
    resurrect spent quota; limit_tokens=None must not exist."""

    def exhaust(self, tracker):
        for _ in range(3):
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
            self.assertTrue(decision.allowed)
            complete(tracker, decision)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_fresh_tracker_same_path_is_singleton_and_denied(self):
        tracker, clock = make()
        self.exhaust(tracker)
        fresh = QuotaTracker(clock=clock,
                             state_path=tracker._test_state_path)
        self.assertIs(fresh, tracker)
        fresh.register("groq", "model-a", free_only=True,
                       limit_requests=3, window_seconds=60,
                       limit_tokens=100)  # identical: idempotent
        self.assertFalse(
            fresh.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_restart_reloads_spent_quota_and_pending(self):
        tracker, clock = make()
        path = tracker._test_state_path
        pending = tracker.reserve("groq", "model-a", est_tokens=40)
        tracker.mark_dispatched(pending.reservation)
        for _ in range(2):
            complete(tracker, tracker.reserve(
                "groq", "model-a", est_tokens=1))
        handle = pending.reservation
        tmp = tracker._test_tmp
        del tracker
        gc.collect()
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        # Pending reservation survived and stays counted: request
        # limit (3) is fully spent across the restart.
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)
        # The pre-restart handle records exactly once after restart.
        restarted.record_usage(handle, actual_tokens=40)
        with self.assertRaises(QuotaError):
            restarted.record_usage(handle, actual_tokens=40)
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_restart_reregister_different_config_refused(self):
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        self.exhaust(tracker)
        del tracker
        gc.collect()
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        with self.assertRaises(QuotaError):
            restarted.register("groq", "model-a", free_only=True,
                               limit_requests=99, window_seconds=60,
                               limit_tokens=100)
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_corrupt_state_fails_closed_and_is_not_overwritten(self):
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        self.exhaust(tracker)
        del tracker
        gc.collect()
        with open(path, "wb") as fh:
            fh.write(b"{not json")
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        decision = restarted.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")
        self.assertFalse(restarted.snapshot()["state_ok"])
        with self.assertRaises(QuotaError):
            restarted.register("groq", "model-a", free_only=True,
                               limit_requests=3, window_seconds=60,
                               limit_tokens=100)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"{not json")

    def test_tampered_state_lowering_used_is_schema_checked(self):
        # A truncated state file (crash mid-write in a naive writer)
        # must deny, never start empty.
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        self.exhaust(tracker)
        del tracker
        gc.collect()
        with open(path, "r+b") as fh:
            fh.truncate(10)
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_state_file_deleted_under_live_singleton_denies(self):
        tracker, _clock = make()
        self.exhaust(tracker)
        os.unlink(tracker._test_state_path)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_symlinked_state_file_denies_and_target_untouched(self):
        tmp = tempfile.TemporaryDirectory()
        target = os.path.join(tmp.name, "target.json")
        with open(target, "w") as fh:
            fh.write("sentinel")
        link = os.path.join(tmp.name, "quota-state.json")
        os.symlink(target, link)
        tracker = new_tracker(state_path=link)
        tracker._test_tmp = tmp
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        with open(target) as fh:
            self.assertEqual(fh.read(), "sentinel")

    def test_relative_or_missing_state_path_refused(self):
        with self.assertRaises(QuotaError):
            QuotaTracker(clock=FakeClock(), state_path="relative.json")
        with self.assertRaises(TypeError):
            QuotaTracker(clock=FakeClock())  # no in-memory mode

    def test_limit_tokens_and_est_tokens_are_mandatory(self):
        tracker = new_tracker()
        with self.assertRaises(TypeError):
            tracker.register("groq", "model-a", free_only=True,
                             limit_requests=3, window_seconds=60)
        with self.assertRaises(QuotaError):
            tracker.register("groq", "model-a", free_only=True,
                             limit_requests=3, window_seconds=60,
                             limit_tokens=None)
        tracker, _ = make()
        with self.assertRaises(TypeError):
            tracker.reserve("groq", "model-a")  # est_tokens required

    def test_monotonic_clock_values_refused(self):
        tracker, clock = make()
        clock.now = 1000.0  # monotonic-style, not wall epoch
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "clock_broken")

    def test_persist_failure_denies_and_rolls_back(self):
        tracker, _ = make(limit_requests=1)
        real_replace = quota_module.os.replace

        def broken_replace(_src, _dst):
            raise OSError("disk full")

        quota_module.os.replace = broken_replace
        try:
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
        finally:
            quota_module.os.replace = real_replace
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_unavailable")
        # Rolled back: the one request is still available, once.
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_state_file_rolled_back_to_older_copy_denies(self):
        tracker, _clock = make()
        with open(tracker._test_state_path, "rb") as fh:
            older = fh.read()  # registered, nothing spent yet
        self.exhaust(tracker)
        with open(tracker._test_state_path, "wb") as fh:
            fh.write(older)  # valid JSON, but regressed
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_remark_dispatched_after_expiry_refused_and_poisons(self):
        tracker, clock = make()
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.mark_dispatched(decision.reservation)
        clock.now += 61
        with self.assertRaises(QuotaError):
            tracker.mark_dispatched(decision.reservation)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_state_file_permissions_private(self):
        tracker, _ = make()
        mode = os.stat(tracker._test_state_path).st_mode & 0o777
        self.assertEqual(mode, 0o600)
        self.assertTrue(tracker.snapshot()["state_ok"])


class HostilePersistenceTests(unittest.TestCase):
    """cycle0934 hostile review of cycle0828 P0-5 persistence.

    Each test reproduces a fail-open/hang against the 0828 module
    (see proof_hostile.py old mode) and must deny on the fixed one.
    """

    def test_rollback_cannot_clear_dispatched_flag(self):
        tracker, _ = make(limit_requests=1)
        handle = tracker.reserve("groq", "model-a", est_tokens=1).reservation
        with open(tracker._test_state_path, "rb") as fh:
            older = fh.read()
        tracker.mark_dispatched(handle)
        with open(tracker._test_state_path, "wb") as fh:
            fh.write(older)
        with self.assertRaises(QuotaError):
            tracker.cancel(handle)  # must not refund a dispatched call
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_rollback_cannot_clear_poison_or_cooldown(self):
        for record in ("unknown", "rate_limited"):
            tracker, _ = make()
            handle = tracker.reserve(
                "groq", "model-a", est_tokens=1).reservation
            tracker.mark_dispatched(handle)
            with open(tracker._test_state_path, "rb") as fh:
                older = fh.read()
            if record == "unknown":
                tracker.record_unknown_usage(handle)
            else:
                tracker.record_rate_limited(handle, retry_after_seconds=3600)
            self.assertFalse(
                tracker.reserve("groq", "model-a", est_tokens=1).allowed)
            with open(tracker._test_state_path, "wb") as fh:
                fh.write(older)
            self.assertFalse(
                tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_rollback_cannot_resurrect_recorded_pending(self):
        tracker, _ = make()
        handle = tracker.reserve("groq", "model-a", est_tokens=1).reservation
        tracker.mark_dispatched(handle)
        with open(tracker._test_state_path, "rb") as fh:
            older = fh.read()
        tracker.record_usage(handle, actual_tokens=100)
        with open(tracker._test_state_path, "wb") as fh:
            fh.write(older)
        with self.assertRaises(QuotaError):
            tracker.record_usage(handle, actual_tokens=0)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_tampered_used_counts_denied_live_and_after_restart(self):
        def lower_used(payload):
            fields = payload["lanes"][0][2]
            fields["used_requests"] = 0
            fields["used_tokens"] = 0

        # Live worker, checksum recomputed: regression check catches.
        tracker, _ = make()
        for _ in range(3):
            complete(tracker, tracker.reserve(
                "groq", "model-a", est_tokens=1), actual_tokens=1)
        edit_state(tracker._test_state_path, lower_used)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

        # After restart, pending estimate uncounted: invariant catches.
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        handle = tracker.reserve("groq", "model-a", est_tokens=40).reservation
        del tracker, handle
        gc.collect()
        edit_state(path, lower_used)
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=100).allowed)
        self.assertFalse(restarted.snapshot()["state_ok"])

    def test_checksum_mismatch_denied(self):
        tracker, _ = make()
        complete(tracker, tracker.reserve("groq", "model-a", est_tokens=1))

        def lower_used(payload):
            payload["lanes"][0][2]["used_requests"] = 0

        edit_state(tracker._test_state_path, lower_used,
                   recompute_checksum=False)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_provider_entry_removal_denied_after_restart(self):
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        handle = tracker.reserve("groq", "model-a", est_tokens=1).reservation
        tracker.mark_dispatched(handle)
        tracker.record_unknown_usage(handle)  # provider poisoned
        del tracker, handle
        gc.collect()
        edit_state(path, lambda payload: payload.update(providers=[]))
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_window_start_tamper_denied_live(self):
        tracker, _ = make()
        complete(tracker, tracker.reserve("groq", "model-a", est_tokens=1))
        edit_state(
            tracker._test_state_path,
            lambda payload: payload["lanes"][0][2].update(
                window_start=BASE + 10),
        )
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_initial_symlink_to_dangling_target_not_followed(self):
        tmp = tempfile.TemporaryDirectory()
        _TEST_TMPS.append(tmp)
        target = os.path.join(tmp.name, "target.json")
        link = os.path.join(tmp.name, "quota-state.json")
        os.symlink(target, link)
        tracker = new_tracker(state_path=link)
        with self.assertRaises(QuotaError):
            tracker.register("groq", "model-a", free_only=True,
                             limit_requests=3, window_seconds=60,
                             limit_tokens=100)
        self.assertFalse(os.path.exists(target))
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_fifo_state_path_denies_without_hanging(self):
        tmp = tempfile.TemporaryDirectory()
        _TEST_TMPS.append(tmp)
        fifo = os.path.join(tmp.name, "quota-state.json")
        os.mkfifo(fifo)
        tracker = new_tracker(state_path=fifo)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertFalse(tracker.snapshot()["state_ok"])

    def test_duplicate_json_keys_denied(self):
        tracker, _ = make()
        for _ in range(3):
            complete(tracker, tracker.reserve(
                "groq", "model-a", est_tokens=1), actual_tokens=1)
        with open(tracker._test_state_path, encoding="utf-8") as fh:
            text = fh.read()
        text = text.replace('"used_requests":3',
                            '"used_requests":3,"used_requests":0')
        text = text.replace('"used_tokens":3',
                            '"used_tokens":3,"used_tokens":0')
        with open(tracker._test_state_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_world_writable_and_hardlinked_state_denied(self):
        tracker, _ = make(limit_requests=1)
        os.chmod(tracker._test_state_path, 0o666)
        self.assertFalse(tracker.snapshot()["state_ok"])
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

        tracker, _ = make(limit_requests=1)
        os.link(tracker._test_state_path,
                tracker._test_state_path + ".hardlink")
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_snapshot_state_not_ok_when_lock_unavailable(self):
        tracker, _ = make()
        os.unlink(tracker._test_state_path + ".lock")
        os.mkdir(tracker._test_state_path + ".lock")
        snap = tracker.snapshot()
        self.assertFalse(snap["state_ok"])
        self.assertTrue(snap["clock_broken"])

    def test_lock_deleted_mid_reserve_denies(self):
        tracker, clock = make(limit_requests=1)
        real_now = clock.now

        def deleting_clock():
            try:
                os.unlink(tracker._test_state_path + ".lock")
            except FileNotFoundError:
                pass
            return real_now

        tracker._clock = deleting_clock
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_unavailable")
        self.assertFalse(tracker.snapshot()["state_ok"])

    def test_nul_in_state_path_refused_as_quota_error(self):
        with self.assertRaises(QuotaError):
            QuotaTracker(clock=FakeClock(), state_path="/tmp/bad\x00.json")

    def test_concurrent_construction_singleton_never_overspends(self):
        tmp = tempfile.TemporaryDirectory()
        _TEST_TMPS.append(tmp)
        path = os.path.join(tmp.name, "quota-state.json")
        clock = FakeClock()
        # Hold strong refs: the registry is a weakref, so a worker
        # that finishes and drops its tracker may legitimately be
        # followed by a fresh instance (state reloads from disk).
        # Keeping every tracker alive is what makes "one instance"
        # the correct assertion for concurrent construction.
        seen = []
        allowed = []
        guard = threading.Lock()
        barrier = threading.Barrier(10)

        def worker():
            barrier.wait(timeout=30)
            tracker = QuotaTracker(clock=clock, state_path=path)
            tracker.register("groq", "model-a", free_only=True,
                             limit_requests=3, window_seconds=60,
                             limit_tokens=100)
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
            with guard:
                seen.append(tracker)
                allowed.append(decision.allowed)

        threads = [threading.Thread(target=worker) for _ in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len({id(t) for t in seen}), 1)
        self.assertEqual(sum(allowed), 3)


class SlidingWindowTests(unittest.TestCase):
    """cycle1003: exact sliding window replaces fixed-window 2x burst.

    Every burst test below fails against the cycle0934 fixed-window
    module (see before/FAIL-BEFORE.log): it allowed a second full
    limit immediately after the fixed boundary.
    """

    def burst(self, tracker, count, est_tokens=1, actual_tokens=0):
        for _ in range(count):
            decision = tracker.reserve(
                "groq", "model-a", est_tokens=est_tokens)
            self.assertTrue(decision.allowed)
            complete(tracker, decision, actual_tokens=actual_tokens)

    def test_no_2x_request_burst_across_fixed_boundary(self):
        tracker, clock = make()  # limit 3 / 60s, registered at BASE
        clock.now = BASE + 59
        self.burst(tracker, 3)
        clock.now = BASE + 61  # fixed window would roll: 3 more
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "requests_exhausted")
        self.assertAlmostEqual(denied.retry_after_seconds, 58)
        clock.now = BASE + 118
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now = BASE + 119  # events exactly one window old
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_staggered_events_age_out_one_by_one(self):
        tracker, clock = make(limit_requests=2)
        self.burst(tracker, 1)
        clock.now = BASE + 30
        self.burst(tracker, 1)
        clock.now = BASE + 61  # only the first event has aged out
        self.burst(tracker, 1)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now = BASE + 91  # second event aged out, third remains
        self.burst(tracker, 1)
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_no_2x_token_burst_across_fixed_boundary(self):
        tracker, clock = make(limit_requests=10, limit_tokens=100)
        clock.now = BASE + 59
        self.burst(tracker, 1, est_tokens=60, actual_tokens=60)
        clock.now = BASE + 61
        denied = tracker.reserve("groq", "model-a", est_tokens=41)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "tokens_exhausted")
        self.assertAlmostEqual(denied.retry_after_seconds, 58)
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=40).allowed)

    def test_held_reservation_dispatched_late_cannot_burst(self):
        # Reserve the full limit, hold, dispatch at the last moment:
        # counting from reserve time would free a second full burst
        # one window after reserve, seconds after dispatch.
        tracker, clock = make(limit_requests=2)
        handles = [
            tracker.reserve("groq", "model-a", est_tokens=1).reservation
            for _ in range(2)
        ]
        clock.now = BASE + 59
        for handle in handles:
            tracker.mark_dispatched(handle)
            tracker.record_usage(handle, actual_tokens=0)
        clock.now = BASE + 61
        self.assertFalse(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now = BASE + 119  # one window after dispatch
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_exact_expiry_and_retry_after(self):
        tracker, clock = make(limit_requests=1)
        self.burst(tracker, 1)
        clock.now = BASE + 59
        denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertAlmostEqual(denied.retry_after_seconds, 1)
        clock.now = BASE + 60  # age == window: aged out
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_token_retry_after_is_exact_event_expiry(self):
        tracker, clock = make(limit_requests=10, limit_tokens=100)
        self.burst(tracker, 1, est_tokens=60, actual_tokens=60)
        clock.now = BASE + 30
        self.burst(tracker, 1, est_tokens=40, actual_tokens=40)
        clock.now = BASE + 40
        denied = tracker.reserve("groq", "model-a", est_tokens=41)
        self.assertFalse(denied.allowed)
        # Fits as soon as the t=BASE 60-token event ages out.
        self.assertAlmostEqual(denied.retry_after_seconds, 20)
        clock.now = BASE + 60
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=41).allowed)

    def test_snapshot_used_counts_slide_gradually(self):
        tracker, clock = make(limit_requests=10)
        self.burst(tracker, 1, est_tokens=5, actual_tokens=5)
        clock.now = BASE + 30
        self.burst(tracker, 1, est_tokens=7, actual_tokens=7)
        clock.now = BASE + 61
        lane = tracker.snapshot()["lanes"][0]
        self.assertEqual(lane["used_requests"], 1)
        self.assertEqual(lane["used_tokens"], 7)
        clock.now = BASE + 91
        lane = tracker.snapshot()["lanes"][0]
        self.assertEqual(lane["used_requests"], 0)
        self.assertEqual(lane["used_tokens"], 0)

    def test_sliding_window_survives_restart_across_boundary(self):
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        clock.now = BASE + 59
        self.burst(tracker, 3)
        del tracker
        gc.collect()
        clock.now = BASE + 61
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        restarted.register("groq", "model-a", free_only=True,
                           limit_requests=3, window_seconds=60,
                           limit_tokens=100)
        self.assertFalse(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)
        clock.now = BASE + 119
        self.assertTrue(
            restarted.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_no_interval_exceeds_limit_sweep(self):
        tracker, clock = make()  # limit 3 / 60s
        for offset in (0, 10, 20):
            clock.now = BASE + offset
            self.burst(tracker, 1)
        allowed_at = []
        for offset in range(21, 101):
            clock.now = BASE + offset
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
            if decision.allowed:
                allowed_at.append(offset)
                complete(tracker, decision)
        # Each admission exactly when an earlier event ages out.
        self.assertEqual(allowed_at, [60, 70, 80])

    def test_cancel_removes_event_no_phantom(self):
        tracker, clock = make(limit_requests=1)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        tracker.cancel(decision.reservation)
        self.burst(tracker, 1)
        clock.now = BASE + 61
        self.assertTrue(
            tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_tampered_event_log_denied_live(self):
        # Deleting a settled event (checksum recomputed, used_*
        # adjusted to match) must not mint quota under a live worker.
        tracker, _ = make()
        self.burst(tracker, 3, est_tokens=1, actual_tokens=1)

        def delete_event(payload):
            fields = payload["lanes"][0][2]
            fields["events"] = fields["events"][1:]
            fields["used_requests"] -= 1
            fields["used_tokens"] -= 1

        edit_state(tracker._test_state_path, delete_event)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

        # Lowering a settled event's tokens likewise.
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        self.burst(tracker, 1, est_tokens=100, actual_tokens=100)

        def lower_event_tokens(payload):
            fields = payload["lanes"][0][2]
            fields["events"][0][2] = 0
            fields["used_tokens"] = 0

        edit_state(tracker._test_state_path, lower_event_tokens)
        decision = tracker.reserve("groq", "model-a", est_tokens=100)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

        # Retiming a settled event into the past likewise.
        tracker, clock = make(limit_requests=1)
        clock.now = BASE + 59
        self.burst(tracker, 1)

        def retime_event(payload):
            payload["lanes"][0][2]["events"][0][1] = BASE

        edit_state(tracker._test_state_path, retime_event)
        clock.now = BASE + 61
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_tampered_pending_event_denied_after_restart(self):
        tracker, clock = make()
        path, tmp = tracker._test_state_path, tracker._test_tmp
        tracker.reserve("groq", "model-a", est_tokens=40)
        del tracker
        gc.collect()

        def delete_pending_event(payload):
            fields = payload["lanes"][0][2]
            fields["events"] = []
            fields["used_requests"] = 0
            fields["used_tokens"] = 0

        edit_state(path, delete_pending_event)
        restarted = new_tracker(clock, state_path=path)
        restarted._test_tmp = tmp
        decision = restarted.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")
        self.assertFalse(restarted.snapshot()["state_ok"])

    def test_rollback_cannot_resurrect_cancelled_or_burst(self):
        # Rollback to before a cancel: pending/event must not return.
        tracker, _ = make(limit_requests=1)
        handle = tracker.reserve("groq", "model-a", est_tokens=1).reservation
        with open(tracker._test_state_path, "rb") as fh:
            older = fh.read()
        tracker.cancel(handle)
        self.burst(tracker, 1)
        with open(tracker._test_state_path, "wb") as fh:
            fh.write(older)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

        # Rollback to before a boundary burst: burst stays spent.
        tracker, clock = make()
        with open(tracker._test_state_path, "rb") as fh:
            older = fh.read()
        clock.now = BASE + 59
        self.burst(tracker, 3)
        with open(tracker._test_state_path, "wb") as fh:
            fh.write(older)
        clock.now = BASE + 61
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")


    def test_v2_fixed_window_state_fails_closed(self):
        # Pre-ship format bump: a v2 (fixed-window) state file must
        # deny, never be interpreted as an empty sliding window.
        tracker, _ = make()
        self.burst(tracker, 1)
        edit_state(tracker._test_state_path,
                   lambda payload: payload.update(version=2))
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_event_log_cap_denies_rather_than_approximates(self):
        tracker, clock = make(limit_requests=10)
        real_cap = quota_module._MAX_EVENTS_PER_LANE
        quota_module._MAX_EVENTS_PER_LANE = 2
        try:
            self.burst(tracker, 2)
            denied = tracker.reserve("groq", "model-a", est_tokens=1)
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.reason, "too_many_events")
            clock.now = BASE + 61
            self.assertTrue(
                tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        finally:
            quota_module._MAX_EVENTS_PER_LANE = real_cap


class HostileH1H4Tests(unittest.TestCase):
    """cycle1024-laneH hostile findings H1-H4 (fail-open / poisoning)."""

    def test_h1_lock_deletion_must_not_overwrite_live_reservation(self):
        # A loses its lock mid-reserve; B enters via a fresh lock and
        # reserves the full token limit; A's stale persist must not
        # erase B (B + a later C must never exceed the limit).
        import subprocess
        import sys
        tmp = tempfile.TemporaryDirectory()
        _TEST_TMPS.append(tmp)
        path = os.path.join(tmp.name, "state", "quota-state.json")
        repo_root = os.path.dirname(
            os.path.dirname(os.path.abspath(__file__)))
        child = (
            "import sys; sys.path.insert(0, %r)\n"
            "from megacook.quota_tracker import QuotaTracker\n"
            "t = QuotaTracker(lambda: %r, state_path=%r)\n"
            "d = t.reserve('acme', 'm-a', est_tokens=%d)\n"
            "print(d.allowed, d.reason)\n"
        )

        def run_child(now, est):
            out = subprocess.run(
                [sys.executable, "-c", child % (repo_root, now, path, est)],
                capture_output=True, text=True, timeout=60)
            return out.stdout.strip()

        armed = {"on": False}

        def clock():
            if armed["on"]:
                armed["on"] = False
                os.unlink(path + ".lock")
                armed["b"] = run_child(BASE, 100)
            return BASE

        tracker_a = QuotaTracker(clock=clock, state_path=path)
        tracker_a.register("acme", "m-a", free_only=True,
                           limit_requests=10, window_seconds=60,
                           limit_tokens=100)
        armed["on"] = True
        decision_a = tracker_a.reserve("acme", "m-a", est_tokens=1)
        self.assertFalse(decision_a.allowed)
        self.assertTrue(armed["b"].startswith("True"), armed["b"])
        # B's 100 tokens are counted: C cannot also reserve 99.
        self.assertTrue(run_child(BASE + 1, 99).startswith("False"))

    def test_h2_nonprivate_parent_dir_fails_closed(self):
        for mode in (0o777, 0o755, 0o750):
            tmp = tempfile.TemporaryDirectory()
            _TEST_TMPS.append(tmp)
            parent = os.path.join(tmp.name, "shared")
            os.mkdir(parent)
            os.chmod(parent, mode)
            tracker = QuotaTracker(
                clock=FakeClock(),
                state_path=os.path.join(parent, "quota-state.json"))
            with self.assertRaises(QuotaError):
                tracker.register("acme", "m-a", free_only=True,
                                 limit_requests=10, window_seconds=60,
                                 limit_tokens=100)
            self.assertFalse(
                tracker.reserve("acme", "m-a", est_tokens=1).allowed)
        tmp = tempfile.TemporaryDirectory()
        _TEST_TMPS.append(tmp)
        parent = os.path.join(tmp.name, "private")
        os.mkdir(parent, 0o700)
        tracker = QuotaTracker(
            clock=FakeClock(),
            state_path=os.path.join(parent, "quota-state.json"))
        tracker.register("acme", "m-a", free_only=True,
                         limit_requests=10, window_seconds=60,
                         limit_tokens=100)
        self.assertTrue(tracker.reserve("acme", "m-a", est_tokens=1).allowed)

    def test_h3_bad_handle_before_registration_poison_is_bounded(self):
        clock = FakeClock()
        tracker = new_tracker(clock)
        with self.assertRaises(QuotaError):
            tracker.record_unknown_usage(None)
        tracker.register("acme", "m-a", free_only=True,
                         limit_requests=10, window_seconds=60,
                         limit_tokens=100)
        clock.now = BASE + 61
        self.assertFalse(tracker.reserve("acme", "m-a", est_tokens=1).allowed)
        clock.now = BASE + quota_module._MAX_COOLDOWN_SECONDS + 1
        self.assertTrue(tracker.reserve("acme", "m-a", est_tokens=1).allowed)

    def test_h3_forged_str_id_poison_is_bounded(self):
        clock = FakeClock()
        tracker = new_tracker(clock)
        tracker.register("acme", "m-a", free_only=True,
                         limit_requests=10, window_seconds=60,
                         limit_tokens=100)
        forged = Reservation(reservation_id="1", provider="acme",
                             model="m-a", est_tokens=1, generation=0,
                             expires_at=BASE + 60)
        with self.assertRaises(QuotaError):
            tracker.record_unknown_usage(forged)
        clock.now = BASE + 59
        self.assertFalse(tracker.reserve("acme", "m-a", est_tokens=1).allowed)
        clock.now = BASE + 61
        self.assertTrue(tracker.reserve("acme", "m-a", est_tokens=1).allowed)

    def test_h3_bad_handle_global_poison_recovers(self):
        clock = FakeClock()
        tracker = new_tracker(clock)
        tracker.register("acme", "m-a", free_only=True,
                         limit_requests=10, window_seconds=60,
                         limit_tokens=100)
        tracker.register("other", "m-b", free_only=True,
                         limit_requests=10, window_seconds=3600,
                         limit_tokens=100)
        with self.assertRaises(QuotaError):
            tracker.record_unknown_usage(None)
        clock.now = BASE + 61
        self.assertFalse(
            tracker.reserve("other", "m-b", est_tokens=1).allowed)
        clock.now = BASE + 3601
        self.assertTrue(tracker.reserve("other", "m-b", est_tokens=1).allowed)

    def test_h3_inf_poison_in_state_file_fails_closed(self):
        tracker, _ = make()
        edit_state(tracker._test_state_path,
                   lambda payload: payload.update(
                       global_poisoned_until="inf"))
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_h4_provider_poison_uses_longest_lane_window(self):
        clock = FakeClock()
        tracker = new_tracker(clock)
        tracker.register("acme", "m-a", free_only=True,
                         limit_requests=10, window_seconds=60,
                         limit_tokens=100)
        tracker.register("acme", "m-b", free_only=True,
                         limit_requests=10, window_seconds=3600,
                         limit_tokens=100)
        decision = tracker.reserve("acme", "m-a", est_tokens=10)
        tracker.mark_dispatched(decision.reservation)
        tracker.record_unknown_usage(decision.reservation)
        clock.now = BASE + 61
        self.assertFalse(tracker.reserve("acme", "m-b", est_tokens=1).allowed)
        clock.now = BASE + 3601
        self.assertTrue(tracker.reserve("acme", "m-b", est_tokens=1).allowed)


class HostileH6Tests(unittest.TestCase):
    """cycle1024-laneH H6: per-op O(n) reload/deepcopy/encode/fsync."""

    def test_h6_caps_bounded_to_benchmarked_values(self):
        # The 100k cap was unreachable: ~105ms/op at n~=1750, growing.
        self.assertLessEqual(quota_module._MAX_EVENTS_PER_LANE, 2000)
        self.assertLessEqual(quota_module._MAX_PENDING, 2000)
        self.assertLessEqual(quota_module._MAX_TOTAL_EVENTS, 2000)
        self.assertLessEqual(quota_module._MAX_STATE_BYTES, 4 * 1024 * 1024)

    def test_h6_total_event_cap_across_lanes_denies(self):
        clock = FakeClock()
        tracker = new_tracker(clock)
        for model in ("m-a", "m-b"):
            tracker.register("acme", model, free_only=True,
                             limit_requests=100, window_seconds=60,
                             limit_tokens=1000)
        saved = (quota_module._MAX_TOTAL_EVENTS,
                 quota_module._MAX_EVENTS_PER_LANE,
                 quota_module._MAX_PENDING)
        quota_module._MAX_TOTAL_EVENTS = 3
        quota_module._MAX_EVENTS_PER_LANE = 100
        quota_module._MAX_PENDING = 100
        try:
            for model in ("m-a", "m-a", "m-b"):
                decision = tracker.reserve("acme", model, est_tokens=1)
                self.assertTrue(decision.allowed)
                complete(tracker, decision)
            denied = tracker.reserve("acme", "m-b", est_tokens=1)
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.reason, "too_many_events")
            clock.now = BASE + 61  # aged out everywhere: slot frees
            self.assertTrue(tracker.reserve("acme", "m-b", est_tokens=1).allowed)
        finally:
            (quota_module._MAX_TOTAL_EVENTS,
             quota_module._MAX_EVENTS_PER_LANE,
             quota_module._MAX_PENDING) = saved

    def test_h6_lock_timeout_fails_closed(self):
        import fcntl
        import time as time_module
        self.assertTrue(hasattr(quota_module, "_LOCK_TIMEOUT_SECONDS"))
        tracker, _ = make()
        saved = quota_module._LOCK_TIMEOUT_SECONDS
        quota_module._LOCK_TIMEOUT_SECONDS = 0.2
        fd = os.open(tracker._test_state_path + ".lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            start = time_module.monotonic()
            decision = tracker.reserve("groq", "model-a", est_tokens=1)
            elapsed = time_module.monotonic() - start
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.reason, "state_unavailable")
            self.assertLess(elapsed, 2.0)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            quota_module._LOCK_TIMEOUT_SECONDS = saved
        # Lock released: tracker recovers (timeout did not brick it).
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)

    def test_h6_denied_reserve_skips_persist_and_fsync(self):
        from unittest import mock
        tracker, clock = make(limit_requests=10, limit_tokens=10)
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=10).allowed)
        clock.now = BASE + 0.5  # high-water only, below granularity
        with mock.patch("os.fsync") as fsync, \
                mock.patch("os.replace") as replace:
            denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertEqual(fsync.call_count, 0)
        self.assertEqual(replace.call_count, 0)
        # Past the granularity the high-water mark is persisted again.
        clock.now = BASE + 1.5
        with mock.patch("os.fsync", wraps=os.fsync) as fsync:
            denied = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(denied.allowed)
        self.assertGreater(fsync.call_count, 0)

    def test_h6_allowed_reserve_still_fsyncs(self):
        # Durability must not be weakened to buy speed.
        from unittest import mock
        tracker, _ = make()
        with mock.patch("os.fsync", wraps=os.fsync) as fsync:
            self.assertTrue(
                tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertGreaterEqual(fsync.call_count, 2)  # file + dir

    def test_h6_unchanged_state_reload_skips_decode(self):
        from unittest import mock
        tracker, _ = make()
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        with mock.patch.object(
                QuotaTracker, "_decode_state",
                wraps=tracker._decode_state) as decode:
            tracker.snapshot()
            tracker.snapshot()
        self.assertEqual(decode.call_count, 0)

    def test_h6_no_deepcopy_backup_per_op(self):
        import copy as copy_module
        from unittest import mock
        tracker, _ = make()
        with mock.patch.object(copy_module, "deepcopy",
                               wraps=copy_module.deepcopy) as deepcopy:
            self.assertTrue(
                tracker.reserve("groq", "model-a", est_tokens=1).allowed)
        self.assertEqual(deepcopy.call_count, 0)

    def test_h6_cache_still_catches_tamper_and_rollback(self):
        tracker, _ = make(limit_requests=10, limit_tokens=100)
        decision = tracker.reserve("groq", "model-a", est_tokens=50)
        self.assertTrue(decision.allowed)
        tracker.mark_dispatched(decision.reservation)
        tracker.snapshot()  # warm any cache
        # Roll the state file back to empty-ish (valid checksum):
        # regression checks must still run on changed bytes.
        def rollback(payload):
            payload["lanes"][0][2]["events"] = []
            payload["lanes"][0][2]["used_requests"] = 0
            payload["lanes"][0][2]["used_tokens"] = 0
            payload["pending"] = []
        edit_state(tracker._test_state_path, rollback)
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_corrupt")

    def test_h6_lock_deleted_on_denied_reserve_still_denies(self):
        # Skip-persist must not skip the H1 lock-identity check.
        tracker, clock = make(limit_requests=10, limit_tokens=10)
        self.assertTrue(tracker.reserve("groq", "model-a", est_tokens=10).allowed)
        real_now = clock.now

        def deleting_clock():
            try:
                os.unlink(tracker._test_state_path + ".lock")
            except FileNotFoundError:
                pass
            return real_now

        tracker._clock = deleting_clock
        decision = tracker.reserve("groq", "model-a", est_tokens=1)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "state_unavailable")


if __name__ == "__main__":
    unittest.main()
