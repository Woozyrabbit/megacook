"""Free-quota tracker support module (Tier 3, Milk cycle1003-laneB).

It supersedes the cycle0934 fixed-window version, replacing its
fixed windows (up to 2x limit straddling a boundary) with an exact
sliding window over a persisted per-lane
event log (below); the cycle0934 hostile-persistence fixes are kept
and extended to the event log.  Earlier, hostile review of the
cycle0828 P0-5 persistence found that a state file
rolled back to a copy taken moments earlier (same reservation ids,
same high-water) could clear a dispatched flag, clear poison, or
resurrect a recorded pending handle, and that valid-JSON tampering,
an initial symlinked state path, a FIFO state path, duplicate JSON
keys, a world-writable state file, a stale ``state_ok`` snapshot and
deleting the lock file mid-operation all failed open or hung.  Those
are fixed below (state format v3 with checksum, monotonic regression
checks, cross-field invariants); P0-1..P0-5 semantics are unchanged.

Purpose
-------
Track *free* provider quota locally so callers can stop before they
exhaust a free lane and -- critically -- never fall through to a paid
lane.  This module only ever *narrows* what a caller may do:

* It does not authorise a provider/model.  Callers must still pass the
  existing £0 wall (``config.check_free``), kill switch, sendguard,
  leases and yes-gate, and must reserve *last*, after those gates.
  A tracker ``allowed=True`` is necessary, never sufficient.
* Registration requires ``free_only is True`` exactly.  Anything else
  (``False``, ``1``, ``"yes"``, missing/``None``) is refused.  There
  is deliberately no paid-lane mode.
* Unknown lanes, unknown usage, malformed recording input, a broken
  or backwards clock and rate-limit cooldowns all fail closed
  (deny/poison), never open.
* No network, no secrets, no provider responses are stored.  State
  is persisted to a caller-supplied private file (below); snapshots
  contain counts and bounded reason slugs only.

Reservation lifecycle (P0-1)
---------------------------
``reserve()`` atomically checks and counts one request plus the
estimated token cost, and returns an opaque ``Reservation`` handle in
the decision.  The caller must, in order:

1. ``mark_dispatched(handle)`` immediately before the provider call
   (revalidates that the handle is still inside its sliding window;
   a stale handle raises and poisons, it must not be dispatched);
2. exactly one of ``record_usage(handle, actual_tokens=...)``,
   ``record_unknown_usage(handle)`` or
   ``record_rate_limited(handle, retry_after_seconds=...)`` after
   the call; or ``cancel(handle)`` *instead of* dispatching.

Recording consumes the handle exactly once and reconciles against the
estimate stored at reserve time, never a caller-supplied estimate.
Unknown, duplicate, forged or expired handles raise *and poison* the
provider (or the whole tracker if unattributable): replaying a
recording can no longer mint quota.  A handle that is never recorded
or cancelled poisons its provider when its sliding window expires
(one window after it was reserved), because a forgotten/crashed
call is unknown usage.  ``cancel`` after dispatch
and recording before dispatch are refused.

Scope (P0-4)
------------
Poison and 429 cooldown are *provider*-scoped: unknown usage or a
rate limit on one model denies every model of that provider (free
quotas and 429s are commonly per account/key), while other providers
are unaffected.  Request/token limits remain per registered lane, so
an account-wide limit must be registered as one lane per provider,
not summed over models.

Windows and poison (P0-2)
-------------------------
Exact sliding window per lane: every admitted reservation appends a
persisted event ``(reservation_id, at, tokens)`` and counts toward the
request/token limits while ``now - at < window_seconds``; at
exactly ``at + window_seconds`` it ages out.  ``at`` starts at the
reserve time and moves forward to the dispatch time at
``mark_dispatched`` (never backwards), so holding a reservation and
dispatching late cannot straddle the provider's window either.  There is no fixed boundary to straddle, so no interval
of length ``window_seconds`` can contain more than the limit (the
cycle0934 2x boundary burst is gone, not approximated: no weighted
previous-window counter).  ``tokens`` is the estimate while pending
(and after unknown/429/bad recording) and the reported actual after
``record_usage``; recording never moves the event timestamp (reserve
time, advanced to dispatch time by ``mark_dispatched``), so a late
recording reconciles the original event in place, and a
late refund after the handle expired poisons instead of subtracting
from newer usage.  ``cancel`` (pre-dispatch only) removes the event.
Every mutator reads the clock inside the lock and prunes aged-out
events before acting.  Poison is a timestamp (``poisoned_until``)
set one full window after the bad news (``now + window_seconds``;
provider poison uses the provider's longest lane window; poison is
always finite -- never ``inf`` -- bounded by the longest window or
the 24h cooldown cap when no lane is registered), so usage
recorded late -- after its event aged out -- still poisons for a
full window instead of being forgiven.  The exact log is capped at
``_MAX_EVENTS_PER_LANE`` events per lane (reserve then denies,
fail-closed, until events age out); state size is likewise capped.

Malformed recording (P0-3)
--------------------------
A recording with malformed usage (float/string/negative/bool/huge
actual tokens), an unknown/forged handle, or a broken/backwards
clock poisons before raising.  Unattributable bad news (no valid
provider identity) poisons the whole tracker.

Persistence and singleton (P0-5)
---------------------------------
``state_path`` is a required keyword: an absolute path to a private
state file (created ``0600``; parent dirs created ``0700`` and an
 existing parent with any group/world bits is refused).  There
is deliberately no in-memory mode: a fresh tracker per request, a
restart, or a second worker/process must not resurrect spent quota.

* Wiring must give every worker the *same* state path (never a
  per-worker/per-request path, e.g. containing a pid): the path is
  the identity of the shared quota.
* In-process, construction is a singleton per canonical state path:
  a second ``QuotaTracker`` for the same path returns the same
  object (the first clock wins; pass the same clock).  Even if the
  state file is deleted underneath a live singleton, the next
  operation sees it missing-after-seen and fails closed instead of
  starting empty.
* Every mutating operation runs under an inter-process ``flock`` on
  ``<state_path>.lock`` (bounded 5s wait; timeout denies/raises
  ``state_unavailable``, never allows), reloads the persisted state
  (exact-bytes cache: unchanged state skips decode/regression, any
  changed byte takes the full check), mutates, then persists
  atomically (temp file + fsync + ``os.replace`` + dir fsync)
  before returning -- unless nothing durable changed except a
  sub-second high-water advance, which skips the rewrite (H1
  identity checks still run; the persisted high-water may then lag
  by <1s across a restart).  A reservation is only allowed once it is
  durable; if persisting fails the mutation is rolled back and the
  operation denies/raises ``state_unavailable``.  Concurrent workers
  sharing one state path therefore share one quota, and pending
  reservations (with their dispatched flag and stored estimate)
  survive restart and stay counted until recorded or expired.
* Re-registering a lane with the *identical* config after a restart
  is idempotent and preserves spent quota; a different config for an
  existing lane is refused, so re-registration cannot reset or raise
  a limit.  A corrupt, truncated, symlinked (including at first
  construction: only the parent directory is canonicalised, never
  the final component), wrong-owner, group/world-writable,
  hardlinked, non-regular (FIFO/device/directory) or schema-invalid
  state file fails closed: ``reserve`` denies
  ``state_corrupt``/``state_unavailable``, ``register``/recording
  raise, ``snapshot`` reports ``state_ok=False``, and the bad file
  is never overwritten.  The state payload (format v3; a v2 file
  reads ``state_corrupt``) carries a
  sha256 checksum over its canonical JSON and is decoded with
  duplicate-key rejection and cross-field invariants (pending
  ``used_*`` must equal the event-log sums; a provider entry must
  exist for every lane; every pending handle must match its event
  and expire one window after it), so
  accidental corruption that stays valid JSON is still detected.
  The checksum is not a secret: a deliberate writer who recomputes
  it is instead caught, under a live worker, by monotonic regression
  checks on reload -- poison/cooldown timestamps, dispatched flags,
  registration time and event-log entries may only move the way
  legitimate cooperating workers move them (an event may vanish only
  by pre-dispatch cancel or by ageing out, its tokens may change
  only when its pending handle leaves via recording, and no event or
  pending id this worker has seen leave may reappear).  Deleting or
  replacing the lock file mid-operation is likewise detected: lock
  identity and the reloaded state file's identity are re-verified
  immediately before ``os.replace``, so a stale operation aborts
  without overwriting a reservation another worker persisted via a
  fresh lock, and denies rather than double-reserving (a same-uid
  actor racing the final check-to-replace instant remains a trust
  boundary).  The parent directory itself must be private (owned by
  the service user, no group/world bits) or every operation fails
  closed.  Operator recovery is to stop all workers, inspect, and
  only then remove the file -- that is a deliberate quota reset.  Deleting the file while no worker
  is running is indistinguishable from first install and remains an
  operator trust boundary, not something this module can detect;
  the same applies to a deliberate state rewrite, with recomputed
  checksum, while no worker is running.
* The clock must be wall-clock epoch seconds (default
  ``time.time``): persisted windows/poison must mean the same thing
  after a restart, so monotonic clocks are refused by a minimum
  epoch bound (values before 2001-09-09 are ``clock_broken``).  A
  wall clock set backwards across a restart hits the persisted
  high-water mark and poisons, as before.

Token limits are mandatory: ``register`` requires an exact-int
``limit_tokens`` (``None`` is refused -- there is no counted-but-
unenforced mode) and ``reserve`` requires an explicit worst-case
``est_tokens >= 1``.  Caller-reported actuals are still trusted
input; under-reporting cannot be detected locally, so the estimate
must be worst-case (prompt + max output).

Known limits, still ship-gating
-------------------------------
* The sliding window is exact against reserve/dispatch timestamps
  and the local wall clock; it is not aligned to the provider's
  real reset (which may use a different window shape), so register
  at or below the provider limit and align conservatively.  A
  reservation held undispatched counts from reserve time and the
  handle expires one window after reserve, so dispatch promptly.
* Exactness costs state: one persisted event per admitted call in
  the window, capped at 2,000 events per lane and in total (and
  2,000 pending, 4MiB state) -- the H6 benchmarked caps.  At the
  cap a mutating op is one encode + write + 2 fsyncs (~20-25
  mutators/sec on the measured btrfs VM, fsync-bound); denied and
  snapshot ops need no fsync.  Lanes needing more than the cap in
  one window deny fail-closed rather than approximating, so wiring
  must not register a lane whose legitimate window volume exceeds
  2,000 calls.  The flock wait is bounded (above), so overload
  denies instead of queueing past handle expiry.
* Model identity is case-folded; aliases (``-latest`` vs dated ids)
  are the caller's canonicalisation responsibility at wiring.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import stat
import threading
import time
import weakref
from dataclasses import dataclass

__all__ = ["QuotaDecision", "QuotaError", "QuotaTracker", "Reservation"]

_MAX_LANES = 256
# H6 benchmarked caps (cycle1203-laneA): at n=2000 on the target
# btrfs VM the old code cost ~105ms/reserve (decode 30ms + deepcopy
# backup 37ms + encode 15ms + write/2xfsync 20ms) and grew without
# bound to the old 100k cap.  With the reload cache, raw-bytes
# backup, single-dumps encode and skip-persist below, a mutating op
# at the cap is bounded by one encode + one write + 2 fsyncs
# (fsync floor ~12-20ms here): ~20-25 mutators/sec sustainable,
# denied/snapshot ops need no fsync.  Reserve denies fail-closed
# beyond these caps rather than approximating or slowing unboundedly.
_MAX_PENDING = 2_000
_MAX_EVENTS_PER_LANE = 2_000  # exact log cap; reserve denies beyond
_MAX_TOTAL_EVENTS = 2_000  # across all lanes; bounds state/op cost
_MAX_LIMIT = 10_000_000
_MAX_WINDOW_SECONDS = 31 * 24 * 3600
_MAX_COOLDOWN_SECONDS = 24 * 3600  # assumed when Retry-After unusable
_MIN_WINDOW_SECONDS = 1
_MIN_COOLDOWN_SECONDS = 1
_MAX_CLOCK_MAGNITUDE = float(2**53)
_MIN_WALL_TIME = 1_000_000_000.0  # 2001-09-09; refuses monotonic clocks
_STATE_VERSION = 3  # v3: exact sliding-window event log (v2 corrupt)
_MAX_STATE_BYTES = 4 * 1024 * 1024  # >> capped legit state (~0.4MB)
_LOCK_TIMEOUT_SECONDS = 5.0  # flock wait bound; timeout fails closed
_LOCK_POLL_SECONDS = 0.005
# A mutation that changes nothing but the high-water mark by less
# than this is not persisted (denied-reserve floods must not fsync).
# Residual: after a crash/restart the persisted high-water may lag
# the in-memory one by <1s, so a backwards clock step smaller than
# that across a restart may go unpoisoned; event timestamps (the
# quota itself) are always persisted before an allow returns.
_HIGH_WATER_PERSIST_GRANULARITY = 1.0
_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")


class QuotaError(ValueError):
    """Malformed registration / recording input.  Message is a slug."""


@dataclass(frozen=True)
class Reservation:
    """Opaque handle for one reserved call; pass back exactly once.

    Fields are informational only: the tracker trusts its own stored
    copy, and a handle whose fields do not match the stored copy is
    treated as forged (consumed + provider poisoned).
    """

    reservation_id: int
    provider: str
    model: str
    est_tokens: int
    generation: int
    expires_at: float


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reason: str  # bounded slug, never provider/exception text
    remaining_requests: int | None = None
    remaining_tokens: int | None = None
    retry_after_seconds: float | None = None
    reservation: Reservation | None = None


@dataclass
class _Event:
    """One admitted reservation in a lane's sliding window."""

    at: float  # reserve time, moved forward to dispatch time
    tokens: int  # estimate while pending; reported actual after record


@dataclass
class _Lane:
    limit_requests: int
    limit_tokens: int
    window_seconds: float
    window_start: float  # registration time; immutable (no fixed window)
    # Derived cache of the stored event log (kept in state so decode
    # can cross-check it); sliding usage at a given ``now`` excludes
    # events aged out by then, pruned on the next mutator touch.
    used_requests: int = 0
    used_tokens: int = 0
    generation: int = 0  # retained for handle/state shape; always 0
    cooldown_until: float | None = None
    poisoned_until: float | None = None
    events: dict[int, _Event] = None  # reservation_id -> event

    def __post_init__(self):
        if self.events is None:
            self.events = {}


@dataclass
class _ProviderState:
    cooldown_until: float | None = None
    poisoned_until: float | None = None


@dataclass
class _Pending:
    key: tuple[str, str]
    est_tokens: int
    generation: int
    expires_at: float  # reserved_at + lane window_seconds
    dispatched: bool = False
    reserved_at: float = 0.0


def _is_int(value: object) -> bool:
    # Exact type: bool and int subclasses (evil __eq__ etc.) refused.
    return type(value) is int


def _is_number(value: object) -> bool:
    return type(value) is int or type(value) is float


def _retry_after(until: float, now: float) -> float:
    """Finite, capped, non-negative retry hint."""
    delta = until - now
    if delta != delta or delta <= 0:
        return 0.0
    return min(delta, float(_MAX_WINDOW_SECONDS))


class QuotaTracker:
    """Thread/process-safe, persistent, fail-closed free-quota tracker.

    ``state_path`` (required, absolute) is the durable state file;
    construction is a singleton per canonical path in this process.
    The clock must be wall-clock epoch seconds, pure, and must not
    re-enter the tracker: it is called with locks held (P1-1).
    """

    _registry: dict[str, "weakref.ReferenceType[QuotaTracker]"] = {}
    _registry_lock = threading.RLock()

    def __new__(cls, clock=time.time, *, state_path: str):
        if not callable(clock):
            raise QuotaError("clock_not_callable")
        if (
            type(state_path) is not str
            or not os.path.isabs(state_path)
            or "\x00" in state_path
        ):
            raise QuotaError("bad_state_path")
        # Canonicalise the parent directory only, never the final
        # component: realpath(state_path) would silently follow a
        # symlinked state file to its target (writing state outside
        # the intended path), defeating the O_NOFOLLOW reload check.
        parent, basename = os.path.split(state_path)
        if basename in ("", ".", ".."):
            raise QuotaError("bad_state_path")
        canonical = os.path.join(os.path.realpath(parent), basename)
        with cls._registry_lock:
            existing_ref = cls._registry.get(canonical)
            existing = existing_ref() if existing_ref is not None else None
            if existing is not None:
                return existing
            instance = super().__new__(cls)
            instance._canonical_path = canonical
            instance._initialised = False
            instance._init_lock = threading.Lock()

            def _forget(_ref, key=canonical):
                with cls._registry_lock:
                    if cls._registry.get(key) is _ref:
                        del cls._registry[key]

            cls._registry[canonical] = weakref.ref(instance, _forget)
            return instance

    def __init__(self, clock=time.time, *, state_path: str) -> None:
        # Serialise first construction: a second thread constructing
        # the same path must not return (and be used) before the
        # first thread has finished initialising the singleton.
        with self._init_lock:
            if self._initialised:
                return  # singleton hit: first clock/path win
            self._initialised = True
            self._clock = clock
            self._state_path = self._canonical_path
            self._lock = threading.RLock()
            self._lanes: dict[tuple[str, str], _Lane] = {}
            self._providers: dict[str, _ProviderState] = {}
            self._pending: dict[int, _Pending] = {}
            self._next_reservation_id = 1
            self._global_poisoned_until: float | None = None
            self._high_water: float | None = None
            self._state_broken = False
            self._state_error = "state_unavailable"
            self._state_file_seen = False
            self._state_identity = None  # (dev,ino,size,mtime,ctime) at reload
            self._state_raw = None  # exact persisted bytes last seen/written
            self._persisted_high_water = None
            self._initialise_state()

    # -- persistence (P0-5) ----------------------------------------------
    def _lock_identity_ok(self, fd: int) -> bool:
        """True if the lock path still names the inode we flocked.

        Deleting/replacing the lock file lets a second process flock
        a fresh inode and enter concurrently; identity is checked
        after acquiring the flock and again before returning, so the
        operation that lost its lock denies instead of
        double-reserving (the other process's reservation stands).
        """
        try:
            path_info = os.lstat(self._state_path + ".lock")
            fd_info = os.fstat(fd)
        except OSError:
            return False
        return (
            stat.S_ISREG(path_info.st_mode)
            and path_info.st_dev == fd_info.st_dev
            and path_info.st_ino == fd_info.st_ino
            and path_info.st_ctime_ns == fd_info.st_ctime_ns
        )

    @contextlib.contextmanager
    def _file_lock(self):
        """Exclusive inter-process lock; raises OSError if unavailable.

        Yields the lock fd so callers can re-verify lock identity
        before returning (see ``_lock_identity_ok``).
        """
        parent = os.path.dirname(self._state_path) or "/"
        os.makedirs(parent, mode=0o700, exist_ok=True)
        # H2: the parent directory is part of the trust boundary --
        # write access to it deletes/replaces state+lock without
        # touching the 0600 files.  Require a private directory
        # owned by us (no group/world bits at all), fail closed.
        parent_info = os.lstat(parent)
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or parent_info.st_mode & 0o077
        ):
            raise OSError("bad_state_parent_dir")
        flags = (
            os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(self._state_path + ".lock", flags, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or info.st_mode & 0o022  # group/world-writable lock
            ):
                raise OSError("bad_lock_file")
            if info.st_mode & 0o077:
                os.fchmod(fd, 0o600)
            # H6: bounded wait, fail closed.  An unbounded flock let
            # one slow/hung worker (or a re-entrant clock) queue every
            # other worker past handle expiry into a poison cascade.
            deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise OSError("lock_timeout") from None
                    time.sleep(min(_LOCK_POLL_SECONDS, remaining))
                except InterruptedError:
                    if time.monotonic() >= deadline:
                        raise OSError("lock_timeout") from None
            if not self._lock_identity_ok(fd):
                raise OSError("lock_replaced")
            yield fd
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _initialise_state(self) -> None:
        try:
            with self._file_lock() as lock_fd:
                status = self._reload_locked(initial=True)
                if status == "missing":
                    if not self._persist_locked(lock_fd):
                        self._mark_broken("state_unavailable")
                elif status != "ok":
                    self._mark_broken(
                        "state_corrupt" if status == "corrupt"
                        else "state_unavailable"
                    )
        except OSError:
            self._mark_broken("state_unavailable")

    def _mark_broken(self, slug: str) -> None:
        self._state_broken = True
        self._state_error = slug

    @staticmethod
    def _encode_until(value: float | None):
        if value is None:
            return None
        if value != value or value in (float("inf"), float("-inf")):
            # H3: poison is always bounded; never persist inf.
            raise ValueError("unbounded_until")
        return value

    def _encode_state(self) -> bytes:
        payload = {
            "version": _STATE_VERSION,
            "next_reservation_id": self._next_reservation_id,
            "global_poisoned_until": self._encode_until(
                self._global_poisoned_until
            ),
            "high_water": self._high_water,
            "lanes": [
                [provider, model, {
                    "limit_requests": lane.limit_requests,
                    "limit_tokens": lane.limit_tokens,
                    "window_seconds": lane.window_seconds,
                    "window_start": lane.window_start,
                    "used_requests": lane.used_requests,
                    "used_tokens": lane.used_tokens,
                    "generation": lane.generation,
                    "cooldown_until": self._encode_until(lane.cooldown_until),
                    "poisoned_until": self._encode_until(lane.poisoned_until),
                    "events": [
                        [rid, event.at, event.tokens]
                        for rid, event in sorted(lane.events.items())
                    ],
                }]
                for (provider, model), lane in sorted(self._lanes.items())
            ],
            "providers": [
                [name, {
                    "cooldown_until": self._encode_until(state.cooldown_until),
                    "poisoned_until": self._encode_until(state.poisoned_until),
                }]
                for name, state in sorted(self._providers.items())
            ],
            "pending": [
                [rid, {
                    "provider": pending.key[0],
                    "model": pending.key[1],
                    "est_tokens": pending.est_tokens,
                    "generation": pending.generation,
                    "expires_at": pending.expires_at,
                    "dispatched": pending.dispatched,
                    "reserved_at": pending.reserved_at,
                }]
                for rid, pending in sorted(self._pending.items())
            ],
        }
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        # H6: one dumps, not two.  Decode pops the checksum and
        # re-canonicalises, so the checksum field may sit first.
        checksum = hashlib.sha256(canonical).hexdigest()
        return b'{"checksum":"' + checksum.encode("ascii") + b'",' \
            + canonical[1:]

    @staticmethod
    def _decode_until(value, *, allow_none=True):
        if value is None and allow_none:
            return None
        if not _is_number(value):
            raise ValueError("bad_until")
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            raise ValueError("bad_until")
        if not _MIN_WALL_TIME <= result <= _MAX_CLOCK_MAGNITUDE:
            raise ValueError("bad_until")
        return result

    @staticmethod
    def _decode_wall(value) -> float:
        result = QuotaTracker._decode_until(value, allow_none=False)
        assert result is not None
        return result

    def _decode_state(self, raw: bytes) -> None:
        """Strictly validate persisted state; ValueError if bad."""
        def _reject_constant(name):
            raise ValueError("bad_constant")

        def _reject_duplicates(pairs):
            obj = {}
            for key, value in pairs:
                if key in obj:
                    raise ValueError("duplicate_key")
                obj[key] = value
            return obj

        payload = json.loads(
            raw.decode("utf-8"),
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicates,
        )
        if type(payload) is not dict or set(payload) != {
            "version", "next_reservation_id", "global_poisoned_until",
            "high_water", "lanes", "providers", "pending", "checksum",
        }:
            raise ValueError("bad_schema")
        checksum = payload.pop("checksum")
        if type(checksum) is not str or not re.fullmatch(
            r"[0-9a-f]{64}", checksum
        ):
            raise ValueError("bad_checksum")
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if not hmac.compare_digest(
            checksum, hashlib.sha256(canonical).hexdigest()
        ):
            raise ValueError("bad_checksum")
        if payload["version"] is not _STATE_VERSION and not (
            type(payload["version"]) is int
            and payload["version"] == _STATE_VERSION
        ):
            raise ValueError("bad_version")
        next_id = payload["next_reservation_id"]
        if not _is_int(next_id) or not 1 <= next_id <= 2**53:
            raise ValueError("bad_next_id")
        global_poison = self._decode_until(payload["global_poisoned_until"])
        high_water = (
            None if payload["high_water"] is None
            else self._decode_wall(payload["high_water"])
        )
        if type(payload["lanes"]) is not list or len(payload["lanes"]) > _MAX_LANES:
            raise ValueError("bad_lanes")
        lanes: dict[tuple[str, str], _Lane] = {}
        total_events = 0
        for entry in payload["lanes"]:
            if type(entry) is not list or len(entry) != 3:
                raise ValueError("bad_lane")
            provider, model, fields = entry
            key = self._key(provider, model)
            if key is None or key[1] != model or key in lanes:
                raise ValueError("bad_lane_key")
            if type(fields) is not dict or set(fields) != {
                "limit_requests", "limit_tokens", "window_seconds",
                "window_start", "used_requests", "used_tokens",
                "generation", "cooldown_until", "poisoned_until",
                "events",
            }:
                raise ValueError("bad_lane_fields")
            if not _is_int(fields["limit_requests"]) or not (
                1 <= fields["limit_requests"] <= _MAX_LIMIT
            ):
                raise ValueError("bad_lane_limit")
            if not _is_int(fields["limit_tokens"]) or not (
                1 <= fields["limit_tokens"] <= _MAX_LIMIT
            ):
                raise ValueError("bad_lane_limit")
            if not _is_number(fields["window_seconds"]) or not (
                _MIN_WINDOW_SECONDS
                <= fields["window_seconds"]
                <= _MAX_WINDOW_SECONDS
            ):
                raise ValueError("bad_lane_window")
            if not _is_int(fields["used_requests"]) or not (
                0 <= fields["used_requests"] <= fields["limit_requests"]
            ):
                raise ValueError("bad_lane_used")
            if not _is_int(fields["used_tokens"]) or not (
                0 <= fields["used_tokens"]
                <= fields["used_requests"] * _MAX_LIMIT
            ):
                raise ValueError("bad_lane_used")
            if not _is_int(fields["generation"]) or fields["generation"] != 0:
                raise ValueError("bad_lane_generation")
            if type(fields["events"]) is not list or len(
                fields["events"]
            ) > min(fields["limit_requests"], _MAX_EVENTS_PER_LANE):
                raise ValueError("bad_lane_events")
            events: dict[int, _Event] = {}
            last_rid = 0
            # Event times are not rid-monotonic: a held reservation
            # dispatched late moves its event time past younger ids.
            for event_entry in fields["events"]:
                if type(event_entry) is not list or len(event_entry) != 3:
                    raise ValueError("bad_lane_event")
                event_rid, event_ts, event_tokens = event_entry
                if (
                    not _is_int(event_rid)
                    or not 1 <= event_rid < next_id
                    or event_rid <= last_rid
                    or not _is_int(event_tokens)
                    or not 0 <= event_tokens <= _MAX_LIMIT
                ):
                    raise ValueError("bad_lane_event")
                last_rid = event_rid
                events[event_rid] = _Event(
                    at=self._decode_wall(event_ts), tokens=event_tokens
                )
            total_events += len(events)
            if total_events > _MAX_TOTAL_EVENTS:
                raise ValueError("bad_lane_events")
            # used_* is a redundant cache of the event log; any
            # disagreement is corruption/tampering, checksum or not.
            if fields["used_requests"] != len(events) or fields[
                "used_tokens"
            ] != sum(event.tokens for event in events.values()):
                raise ValueError("bad_lane_used")
            lanes[key] = _Lane(
                limit_requests=fields["limit_requests"],
                limit_tokens=fields["limit_tokens"],
                window_seconds=float(fields["window_seconds"]),
                window_start=self._decode_wall(fields["window_start"]),
                used_requests=fields["used_requests"],
                used_tokens=fields["used_tokens"],
                generation=fields["generation"],
                cooldown_until=self._decode_until(fields["cooldown_until"]),
                poisoned_until=self._decode_until(fields["poisoned_until"]),
                events=events,
            )
        if type(payload["providers"]) is not list or len(
            payload["providers"]
        ) > _MAX_LANES:
            raise ValueError("bad_providers")
        providers: dict[str, _ProviderState] = {}
        for entry in payload["providers"]:
            if type(entry) is not list or len(entry) != 2:
                raise ValueError("bad_provider")
            name, fields = entry
            if type(name) is not str or not _SLUG.fullmatch(name):
                raise ValueError("bad_provider_name")
            if (
                name in providers
                or name not in {prov for prov, _m in lanes}
                or type(fields) is not dict or set(fields) != {
                    "cooldown_until", "poisoned_until"
                }
            ):
                raise ValueError("bad_provider_fields")
            providers[name] = _ProviderState(
                cooldown_until=self._decode_until(fields["cooldown_until"]),
                poisoned_until=self._decode_until(fields["poisoned_until"]),
            )
        if type(payload["pending"]) is not list or len(
            payload["pending"]
        ) > _MAX_PENDING:
            raise ValueError("bad_pending")
        pending_map: dict[int, _Pending] = {}
        for entry in payload["pending"]:
            if type(entry) is not list or len(entry) != 2:
                raise ValueError("bad_pending_entry")
            rid, fields = entry
            if not _is_int(rid) or not 1 <= rid < next_id or rid in pending_map:
                raise ValueError("bad_pending_id")
            if type(fields) is not dict or set(fields) != {
                "provider", "model", "est_tokens", "generation",
                "expires_at", "dispatched", "reserved_at",
            }:
                raise ValueError("bad_pending_fields")
            key = self._key(fields["provider"], fields["model"])
            if key is None or key[1] != fields["model"] or key not in lanes:
                raise ValueError("bad_pending_lane")
            lane = lanes[key]
            if not _is_int(fields["est_tokens"]) or not (
                1 <= fields["est_tokens"] <= lane.limit_tokens
            ):
                raise ValueError("bad_pending_est")
            if not _is_int(fields["generation"]) or fields["generation"] != 0:
                raise ValueError("bad_pending_generation")
            if type(fields["dispatched"]) is not bool:
                raise ValueError("bad_pending_dispatched")
            pending_map[rid] = _Pending(
                key=key,
                est_tokens=fields["est_tokens"],
                generation=fields["generation"],
                expires_at=self._decode_wall(fields["expires_at"]),
                dispatched=fields["dispatched"],
                reserved_at=self._decode_wall(fields["reserved_at"]),
            )
        # Cross-field invariants: state this module writes always
        # satisfies them, so a violation is corruption/tampering even
        # if every field is individually in range (and even if the
        # checksum was recomputed).
        if set(providers) != {prov for prov, _m in lanes}:
            # Deleting a provider entry must not clear its poison.
            raise ValueError("bad_providers")
        if lanes and high_water is None:
            raise ValueError("bad_high_water")
        seen_event_ids: set[int] = set()
        for lane in lanes.values():
            if high_water is not None and lane.window_start > high_water:
                raise ValueError("bad_window_start")
            for rid, event in lane.events.items():
                if rid in seen_event_ids:
                    raise ValueError("bad_lane_event")
                seen_event_ids.add(rid)
                if event.at < lane.window_start or (
                    high_water is not None
                    and event.at > high_water
                ):
                    raise ValueError("bad_lane_event")
        for rid, pending in pending_map.items():
            lane = lanes[pending.key]
            # A pending handle must match its sliding-window event
            # exactly: same reserve time, estimate still counted, and
            # expiry one window after reserve.  Deleting/retiming the
            # event to free quota is corruption even after a restart.
            event = lane.events.get(rid)
            if (
                event is None
                or not pending.reserved_at <= event.at < pending.expires_at
                or (not pending.dispatched and event.at != pending.reserved_at)
                or event.tokens != pending.est_tokens
                or pending.expires_at
                != pending.reserved_at + lane.window_seconds
                or pending.reserved_at < lane.window_start
                or (
                    high_water is not None
                    and pending.reserved_at > high_water
                )
            ):
                raise ValueError("bad_pending_event")
        return (lanes, providers, pending_map, next_id,
                global_poison, high_water)

    def _reload_locked(self, *, initial: bool = False) -> str:
        """Reload state from disk (file lock held).

        Returns ok / missing / corrupt / unavailable.  Missing after
        the file has been seen is corruption (deletion must not
        resurrect quota under a live worker), not a fresh start.
        """
        try:
            fd = os.open(
                self._state_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                # O_NONBLOCK: a FIFO/device at the state path must
                # fail the regular-file check below, not hang open().
                | getattr(os, "O_NONBLOCK", 0),
            )
        except FileNotFoundError:
            if initial and not self._state_file_seen:
                self._state_identity = None
                return "missing"
            return "corrupt"
        except OSError:
            return "unavailable"
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or info.st_mode & 0o022  # group/world-writable state
            ):
                return "corrupt"
            if info.st_size > _MAX_STATE_BYTES:
                return "corrupt"
            if info.st_mode & 0o077:
                try:
                    os.fchmod(fd, 0o600)
                except OSError:
                    return "unavailable"
            chunks = []
            remaining = _MAX_STATE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(1024 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > _MAX_STATE_BYTES:
                return "corrupt"
            # H1: identity of the exact file we read (after any
            # fchmod above); persist refuses to overwrite if the
            # path no longer names this file.
            info = os.fstat(fd)
            identity = (
                info.st_dev, info.st_ino, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns,
            )
        except OSError:
            return "unavailable"
        finally:
            os.close(fd)
        if self._state_raw is not None and raw == self._state_raw:
            # H6 cache: the file still holds the exact bytes this
            # worker last decoded/persisted (metadata checks above
            # still ran), so decode + regression would be identity
            # work.  Any changed byte -- tamper, rollback, another
            # worker's persist -- misses and takes the full path.
            # In-memory state may legitimately be ahead of these
            # bytes only in the high-water mark (skip-persist).
            self._state_file_seen = True
            self._state_identity = identity
            return "ok"
        try:
            decoded = self._decode_state(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return "corrupt"
        lanes, providers, pending, next_id, global_poison, high_water = (
            decoded
        )
        # Regression check: replacing the state file with an older
        # valid copy (or a fresh empty one) must not resurrect quota
        # under a live worker.  Legitimate cross-process state only
        # ever advances the way cooperating workers advance it, so
        # every check below is a move no legitimate worker makes:
        # ids/high-water backwards, lanes/providers vanishing, lane
        # config or registration time changing, poison/cooldown
        # timestamps shrinking (they only extend; expiry is by clock,
        # not by clearing), a sliding-window event vanishing other
        # than by pre-dispatch cancel or ageing out, an event's
        # timestamp moving or its tokens changing other than by
        # recording its pending handle, a dispatched flag clearing,
        # or a reservation id this worker has seen leave reappearing
        # as pending or as an event.  A copy taken moments earlier --
        # same next id, same high-water -- is caught by these even
        # though the id/high-water checks alone miss it.
        def _rank(until):
            return float("-inf") if until is None else until

        if next_id < self._next_reservation_id:
            return "corrupt"
        if self._high_water is not None and (
            high_water is None or high_water < self._high_water
        ):
            return "corrupt"
        if _rank(global_poison) < _rank(self._global_poisoned_until):
            return "corrupt"
        for name, state in self._providers.items():
            reloaded_state = providers.get(name)
            if reloaded_state is None or (
                _rank(reloaded_state.poisoned_until)
                < _rank(state.poisoned_until)
                or _rank(reloaded_state.cooldown_until)
                < _rank(state.cooldown_until)
            ):
                return "corrupt"
        for key, lane in self._lanes.items():
            reloaded = lanes.get(key)
            if reloaded is None or (
                reloaded.limit_requests != lane.limit_requests
                or reloaded.limit_tokens != lane.limit_tokens
                or reloaded.window_seconds != lane.window_seconds
                or reloaded.window_start != lane.window_start
                or _rank(reloaded.poisoned_until)
                < _rank(lane.poisoned_until)
                or _rank(reloaded.cooldown_until)
                < _rank(lane.cooldown_until)
            ):
                return "corrupt"
            # Event-log regression: the only legitimate moves are a
            # new event from another worker (rid >= our next id), a
            # pre-dispatch cancel removing its event with its pending
            # handle, ageing-out pruning (only once the persisted
            # high-water proves the event is a full window old), and
            # recording changing a pending event's tokens as its
            # handle leaves.  Deleting/lowering a settled event to
            # mint quota, or resurrecting a cancelled/pruned event,
            # is none of those.
            for rid, event in lane.events.items():
                reloaded_event = reloaded.events.get(rid)
                held = self._pending.get(rid)
                if reloaded_event is None:
                    cancelled = (
                        held is not None
                        and held.key == key
                        and not held.dispatched
                        and rid not in pending
                    )
                    aged_out = (
                        high_water is not None
                        and event.at + lane.window_seconds
                        <= high_water
                        and rid not in pending
                    )
                    if not (cancelled or aged_out):
                        return "corrupt"
                elif reloaded_event.at < event.at or (
                    # Event time only moves forward (reserve ->
                    # dispatch); that extends counting, never mints.
                    reloaded_event.tokens != event.tokens
                    and not (
                        held is not None
                        and held.key == key
                        and rid not in pending
                    )
                ):
                    return "corrupt"
            for rid in reloaded.events:
                if rid not in lane.events and rid < self._next_reservation_id:
                    # An event id we have already seen leave (cancelled
                    # or pruned) must not reappear; new ids from other
                    # workers are >= our next id.
                    return "corrupt"
        for rid, held in self._pending.items():
            reloaded_held = pending.get(rid)
            if reloaded_held is not None and (
                reloaded_held.key != held.key
                or reloaded_held.est_tokens != held.est_tokens
                or reloaded_held.generation != held.generation
                or reloaded_held.expires_at != held.expires_at
                or reloaded_held.reserved_at != held.reserved_at
                or (held.dispatched and not reloaded_held.dispatched)
            ):
                return "corrupt"
        for rid in pending:
            if rid not in self._pending and rid < self._next_reservation_id:
                # A pending id this worker has already seen leave
                # (recorded/cancelled/swept) must not reappear; new
                # ids from other workers are >= our next id.
                return "corrupt"
        (
            self._lanes, self._providers, self._pending,
            self._next_reservation_id, self._global_poisoned_until,
            self._high_water,
        ) = decoded
        self._state_file_seen = True
        self._state_identity = identity
        self._state_raw = raw
        self._persisted_high_water = high_water
        return "ok"

    def _verify_unchanged_locked(self, lock_fd) -> None:
        """H1: raise OSError if lock/state identity changed mid-op."""
        if lock_fd is not None and not self._lock_identity_ok(lock_fd):
            raise OSError("lock_replaced_before_persist")
        try:
            current = os.lstat(self._state_path)
            current_identity = (
                current.st_dev, current.st_ino, current.st_size,
                current.st_mtime_ns, current.st_ctime_ns,
            )
        except FileNotFoundError:
            current_identity = None
        if current_identity != self._state_identity:
            raise OSError("state_changed_before_persist")

    def _persist_locked(self, lock_fd: int | None = None) -> bool:
        """Atomically persist state (file lock held); False on failure."""
        tmp_path = f"{self._state_path}.tmp.{os.getpid()}"
        try:
            raw = self._encode_state()
            if len(raw) > _MAX_STATE_BYTES:
                return False
            if self._state_raw is not None and (
                raw == self._state_raw
                or self._high_water_only_change(raw)
            ):
                # H6: nothing durable changed (denied reserves and
                # idempotent re-registers used to rewrite+2xfsync
                # the whole state).  The H1 identity checks still
                # run, so a lost lock still denies.
                self._verify_unchanged_locked(lock_fd)
                return True
            try:
                os.unlink(tmp_path)  # stale temp; flock held, safe
            except FileNotFoundError:
                pass
            fd = os.open(
                tmp_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            try:
                view = memoryview(raw)
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
                tmp_info = os.fstat(fd)
            finally:
                os.close(fd)
            # H1: if the lock was deleted/replaced mid-operation, a
            # second worker may have entered via a fresh lock and
            # persisted a live reservation.  Verify lock identity
            # AND that the state path still names the file we
            # reloaded, immediately before replacing it; on any
            # change abort without overwriting (caller restores and
            # denies) so the other worker's reservation stands.
            self._verify_unchanged_locked(lock_fd)
            os.replace(tmp_path, self._state_path)
            self._state_file_seen = True
            dir_fd = os.open(
                os.path.dirname(self._state_path) or "/",
                os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
            )
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            # The state path must still name the file we just
            # persisted; a swap after replace means our mutation is
            # not the durable state, so report failure (caller rolls
            # back and denies) instead of allowing on a lost write.
            state_info = os.lstat(self._state_path)
            if (
                not stat.S_ISREG(state_info.st_mode)
                or state_info.st_dev != tmp_info.st_dev
                or state_info.st_ino != tmp_info.st_ino
            ):
                return False
            self._state_identity = (
                state_info.st_dev, state_info.st_ino,
                state_info.st_size, state_info.st_mtime_ns,
                state_info.st_ctime_ns,
            )
            self._state_raw = raw
            self._persisted_high_water = self._high_water
            return True
        except (OSError, ValueError):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return False

    def _high_water_only_change(self, raw: bytes) -> bool:
        """True if ``raw`` differs from persisted bytes only by a
        high-water advance below the persist granularity."""
        if (
            self._state_raw is None
            or self._persisted_high_water is None
            or self._high_water is None
        ):
            return False
        delta = self._high_water - self._persisted_high_water
        if not 0 <= delta < _HIGH_WATER_PERSIST_GRANULARITY:
            return False

        def _normalise(blob: bytes) -> bytes:
            blob = re.sub(rb'"checksum":"[0-9a-f]{64}"',
                          b'"checksum":""', blob, count=1)
            return re.sub(rb'"high_water":[^,}]+',
                          b'"high_water":', blob, count=1)

        return _normalise(raw) == _normalise(self._state_raw)

    def _backup_state(self):
        # H6: no per-op deepcopy of the whole event log.  Before an
        # op, in-memory state equals the persisted bytes except
        # possibly the high-water mark (skip-persist), so the exact
        # persisted bytes are the backup; restore decodes them on
        # the rare failure path only.
        return (self._state_raw, self._high_water,
                self._state_identity, self._persisted_high_water)

    def _restore_state(self, backup) -> None:
        raw, high_water, identity, persisted_high_water = backup
        if raw is None:
            self._lanes, self._providers, self._pending = {}, {}, {}
            self._next_reservation_id = 1
            self._global_poisoned_until = None
            self._high_water = high_water
        else:
            try:
                (
                    self._lanes, self._providers, self._pending,
                    self._next_reservation_id,
                    self._global_poisoned_until, decoded_high_water,
                ) = self._decode_state(raw)
            except (ValueError, UnicodeDecodeError, RecursionError):
                # Backup bytes were valid when persisted; if they no
                # longer decode (e.g. caps lowered), fail closed
                # rather than raise out of a deny path.
                self._lanes, self._providers, self._pending = {}, {}, {}
                self._next_reservation_id = 1
                self._global_poisoned_until = None
                decoded_high_water = None
                self._mark_broken("state_corrupt")
            # High-water never moves backwards, even on rollback.
            self._high_water = max(
                (value for value in (decoded_high_water, high_water)
                 if value is not None),
                default=None,
            )
        self._state_raw = raw
        self._state_identity = identity
        self._persisted_high_water = persisted_high_water

    def _run(self, fn, *, write: bool = True, deny_on_failure: bool = False,
             allow_broken: bool = False):
        """Reload -> mutate -> persist transaction (P0-5).

        ``deny_on_failure`` (reserve) converts state failures into a
        denied decision; other operations raise QuotaError.  Poison
        raised by ``fn`` is persisted before propagating; if that
        persist fails the mutation rolls back and the caller gets
        ``state_unavailable`` instead (still fail-closed: a dispatched
        call whose recording could not persist stays pending on disk
        and poisons at expiry).
        """
        with self._lock:
            if self._state_broken and not allow_broken:
                if deny_on_failure:
                    return QuotaDecision(False, self._state_error)
                raise QuotaError(self._state_error)
            try:
                with self._file_lock() as lock_fd:
                    if not self._state_broken:
                        status = self._reload_locked()
                        if status != "ok":
                            self._mark_broken(
                                "state_corrupt" if status == "corrupt"
                                else "state_unavailable"
                            )
                            if deny_on_failure:
                                return QuotaDecision(False, self._state_error)
                            if not allow_broken:
                                raise QuotaError(self._state_error)
                    backup = self._backup_state() if write else None
                    try:
                        result = fn()
                    except QuotaError:
                        if write and not self._state_broken:
                            if not self._persist_locked(lock_fd):
                                self._restore_state(backup)
                                raise QuotaError("state_unavailable") from None
                        if not self._lock_identity_ok(lock_fd):
                            self._mark_broken("state_unavailable")
                            raise QuotaError("state_unavailable") from None
                        raise
                    except BaseException:
                        if write:
                            self._restore_state(backup)
                        raise
                    if write and not self._state_broken:
                        if not self._persist_locked(lock_fd):
                            self._restore_state(backup)
                            if deny_on_failure:
                                return QuotaDecision(
                                    False, "state_unavailable"
                                )
                            raise QuotaError("state_unavailable")
                    if not self._lock_identity_ok(lock_fd):
                        # Lock deleted/replaced mid-operation: another
                        # process may have entered concurrently, so
                        # this operation must not be the one that
                        # also succeeds.  Deny/raise and stay broken;
                        # the persisted pending (if any) stays counted
                        # and poisons at expiry.
                        self._mark_broken("state_unavailable")
                        if allow_broken:
                            return fn()  # recompute with state_ok=False
                        if deny_on_failure:
                            return QuotaDecision(
                                False, "state_unavailable"
                            )
                        raise QuotaError("state_unavailable")
                    return result
            except OSError:
                if allow_broken:
                    # Snapshot must never report stale state_ok=True
                    # when the lock/state could not be verified.
                    self._mark_broken("state_unavailable")
                    return fn()
                if deny_on_failure:
                    return QuotaDecision(False, "state_unavailable")
                raise QuotaError("state_unavailable") from None

    # -- public API (transaction wrappers over *_locked bodies) ----------
    def register(self, provider: str, model: str, *, free_only: bool,
                 limit_requests: int, window_seconds: float,
                 limit_tokens: int) -> None:
        return self._run(lambda: self._register_locked(
            provider, model, free_only=free_only,
            limit_requests=limit_requests, window_seconds=window_seconds,
            limit_tokens=limit_tokens,
        ))

    def reserve(self, provider: str, model: str, *,
                est_tokens: int) -> QuotaDecision:
        return self._run(
            lambda: self._reserve_locked(
                provider, model, est_tokens=est_tokens
            ),
            deny_on_failure=True,
        )

    def mark_dispatched(self, handle: Reservation) -> None:
        return self._run(lambda: self._mark_dispatched_locked(handle))

    def cancel(self, handle: Reservation) -> None:
        return self._run(lambda: self._cancel_locked(handle))

    def record_usage(self, handle: Reservation, *,
                     actual_tokens: int) -> None:
        return self._run(lambda: self._record_usage_locked(
            handle, actual_tokens=actual_tokens
        ))

    def record_unknown_usage(self, handle: Reservation) -> None:
        return self._run(lambda: self._record_unknown_usage_locked(handle))

    def record_rate_limited(self, handle: Reservation, *,
                            retry_after_seconds: float) -> None:
        return self._run(lambda: self._record_rate_limited_locked(
            handle, retry_after_seconds=retry_after_seconds
        ))

    def snapshot(self) -> dict:
        return self._run(
            self._snapshot_locked, write=False, allow_broken=True
        )


    # -- internal helpers (lock held unless stated) -----------------------
    def _now_locked(self, *, update_high_water: bool = True):
        """Return (now, status); status ok / broken / backwards."""
        try:
            raw = self._clock()
            if not _is_number(raw):
                return None, "broken"
            now = float(raw)
        except Exception:
            return None, "broken"
        if (
            now != now
            or now in (float("inf"), float("-inf"))
            or abs(now) > _MAX_CLOCK_MAGNITUDE
            or now < _MIN_WALL_TIME
        ):
            return None, "broken"
        if self._high_water is not None and now < self._high_water:
            return now, "backwards"
        if update_high_water:
            self._high_water = now
        return now, "ok"

    @staticmethod
    def _key(provider: object, model: object) -> tuple[str, str] | None:
        if type(provider) is not str or not _SLUG.fullmatch(provider):
            return None
        if type(model) is not str or not _MODEL.fullmatch(model):
            return None
        return (provider, model.casefold())

    @staticmethod
    def _sync_used(lane: _Lane) -> None:
        lane.used_requests = len(lane.events)
        lane.used_tokens = sum(event.tokens for event in lane.events.values())

    def _refresh(self, lane: _Lane, now: float) -> None:
        """Prune events aged out of the exact sliding window.

        An event counts while ``now - at < window_seconds`` and
        ages out at exactly ``at + window_seconds``.
        Registration time/generation never move: there is no fixed
        boundary whose rollover could mint a second burst.
        """
        cutoff = now - lane.window_seconds
        aged = [
            rid for rid, event in lane.events.items()
            if event.at <= cutoff
        ]
        for rid in aged:
            del lane.events[rid]
        if aged:
            self._sync_used(lane)

    @staticmethod
    def _sliding_used(lane: _Lane, now: float) -> tuple[int, int]:
        cutoff = now - lane.window_seconds
        live = [
            event for event in lane.events.values()
            if event.at > cutoff
        ]
        return len(live), sum(event.tokens for event in live)

    @staticmethod
    def _retry_after_fits(
        lane: _Lane, now: float, est_tokens: int
    ) -> float:
        """Exact wait until enough oldest events age out to fit."""
        events = sorted(
            lane.events.values(), key=lambda event: event.at
        )
        used_requests = len(events)
        used_tokens = sum(event.tokens for event in events)
        for event in events:
            if (
                used_requests < lane.limit_requests
                and used_tokens + est_tokens <= lane.limit_tokens
            ):
                break
            used_requests -= 1
            used_tokens -= event.tokens
            until = event.at + lane.window_seconds
            if (
                used_requests < lane.limit_requests
                and used_tokens + est_tokens <= lane.limit_tokens
            ):
                return _retry_after(until, now)
        return _retry_after(now + lane.window_seconds, now)

    def _provider_state(self, provider: str) -> _ProviderState:
        return self._providers.setdefault(provider, _ProviderState())

    def _poison_provider(self, provider: str, until: float) -> None:
        state = self._provider_state(provider)
        if state.poisoned_until is None or until > state.poisoned_until:
            state.poisoned_until = until

    def _longest_window(self, provider: str | None = None) -> float:
        """Longest lane window (one provider, or all); bounded."""
        windows = [
            lane.window_seconds
            for (prov, _model), lane in self._lanes.items()
            if provider is None or prov == provider
        ]
        return max(windows) if windows else float(_MAX_COOLDOWN_SECONDS)

    def _bounded_until(self, provider: str | None = None,
                       now: float | None = None) -> float:
        """H3/H4: poison expiry, always finite, longest window.

        Base is ``now`` if usable, else the persisted high-water;
        with neither (broken clock before any lane/op) the expiry
        is nominal -- reserves deny on the broken clock anyway and
        the pending-expiry sweep covers real lost handles.
        """
        base = now if now is not None else self._high_water
        if base is None:
            base = _MIN_WALL_TIME
        return base + self._longest_window(provider)

    def _poison_global(self, until: float | None = None) -> None:
        if until is None:
            now, status = self._now_locked(update_high_water=False)
            until = self._bounded_until(
                None, now if status == "ok" else None)
        if (
            self._global_poisoned_until is None
            or until > self._global_poisoned_until
        ):
            self._global_poisoned_until = until

    def _provider_poison_until(self, provider: str, now: float) -> float:
        """One full window after ``now`` (longest lane window, H4)."""
        for (prov, _model), lane in self._lanes.items():
            if prov == provider:
                self._refresh(lane, now)
        return now + self._longest_window(provider)

    def _sweep_expired_pending(
        self, provider: str, now: float, *, exclude_id: int | None = None
    ) -> None:
        """Expired unrecorded handles poison their provider (P0-1)."""
        expired = [
            rid
            for rid, pending in self._pending.items()
            if pending.key[0] == provider
            and rid != exclude_id
            and now >= pending.expires_at
        ]
        if not expired:
            return
        for rid in expired:
            del self._pending[rid]
        self._poison_provider(
            provider, self._provider_poison_until(provider, now)
        )

    def _poison_until_for(self, key: tuple[str, str], now: float) -> float:
        return self._provider_poison_until(key[0], now)

    def _lookup_pending(self, handle: object) -> tuple[int, _Pending]:
        """Validate a handle against the stored copy.

        Unknown/forged handles poison (provider if attributable, else
        global) before raising (P0-1/P0-3).  Does not consume a valid
        handle; callers consume explicitly.
        """
        if type(handle) is not Reservation:
            self._poison_global()
            raise QuotaError("bad_reservation")
        provider = handle.provider
        if not _is_int(handle.reservation_id):
            if (
                type(provider) is str and _SLUG.fullmatch(provider)
                and any(prov == provider for prov, _m in self._lanes)
            ):
                now, status = self._now_locked()
                self._poison_provider(
                    provider,
                    self._bounded_until(
                        provider, now if status == "ok" else None))
            else:
                self._poison_global()
            raise QuotaError("bad_reservation")
        pending = self._pending.get(handle.reservation_id)
        if pending is None:
            # Duplicate / replayed / never-issued handle.  A provider
            # with no registered lane is unattributable: global poison
            # (also bounds persisted provider entries to registered
            # lanes, so forged handles cannot grow the state file).
            if (
                type(provider) is str and _SLUG.fullmatch(provider)
                and any(prov == provider for prov, _m in self._lanes)
            ):
                now, status = self._now_locked()
                until = (
                    self._provider_poison_until(provider, now)
                    if status == "ok" and now is not None
                    else self._bounded_until(provider)
                )
                self._poison_provider(provider, until)
            else:
                self._poison_global()
            raise QuotaError("unknown_reservation")
        if (
            handle.provider != pending.key[0]
            or handle.model != pending.key[1]
            or handle.est_tokens != pending.est_tokens
            or handle.generation != pending.generation
            or handle.expires_at != pending.expires_at
        ):
            del self._pending[handle.reservation_id]
            now, status = self._now_locked()
            until = (
                self._poison_until_for(pending.key, now)
                if status == "ok" and now is not None
                else self._bounded_until(pending.key[0])
            )
            self._poison_provider(pending.key[0], until)
            raise QuotaError("bad_reservation")
        return handle.reservation_id, pending

    def _checked_pending(
        self, handle: object, *, require_dispatched: bool
    ) -> tuple[int, _Pending, _Lane, float]:
        """Common gate for record/cancel/mark; lock held.

        On stale/expired handle or broken/backwards clock during a
        recording: consume + poison + raise (P0-2/P0-3).  Recording
        before dispatch / cancelling after dispatch raise without
        consuming, leaving the estimate counted (fail closed, and the
        caller can still complete the lifecycle correctly).
        """
        rid, pending = self._lookup_pending(handle)
        provider = pending.key[0]
        lane = self._lanes.get(pending.key)
        now, status = self._now_locked()
        if lane is None:  # cannot happen: lanes are never removed
            del self._pending[rid]
            self._poison_provider(
                provider, self._bounded_until(provider))
            raise QuotaError("unknown_lane")
        if status != "ok" or now is None:
            if require_dispatched:
                del self._pending[rid]
                until = self._bounded_until(provider)
                self._poison_provider(provider, until)
            raise QuotaError("clock_broken")
        self._refresh(lane, now)
        self._sweep_expired_pending(provider, now, exclude_id=rid)
        if now >= pending.expires_at:
            del self._pending[rid]
            self._poison_provider(
                provider, self._provider_poison_until(provider, now))
            raise QuotaError("stale_reservation")
        if require_dispatched and not pending.dispatched:
            raise QuotaError("not_dispatched")
        return rid, pending, lane, now

    # -- registration -----------------------------------------------------
    def _register_locked(
        self,
        provider: str,
        model: str,
        *,
        free_only: bool,
        limit_requests: int,
        window_seconds: float,
        limit_tokens: int,
    ) -> None:
        """Register a free lane.  Raises QuotaError on any bad input.

        ``free_only`` must be exactly ``True`` -- this is the £0 wall
        at this layer; there is deliberately no paid-lane mode.
        Re-registering an existing lane is refused (it could otherwise
        be used to reset spent quota).
        """
        if free_only is not True:
            raise QuotaError("free_only_not_true")
        key = self._key(provider, model)
        if key is None:
            raise QuotaError("bad_lane_identity")
        if not _is_int(limit_requests) or not 1 <= limit_requests <= _MAX_LIMIT:
            raise QuotaError("bad_limit_requests")
        if not _is_int(limit_tokens) or not 1 <= limit_tokens <= _MAX_LIMIT:
            raise QuotaError("bad_limit_tokens")
        if not _is_number(window_seconds) or not (
            _MIN_WINDOW_SECONDS <= window_seconds <= _MAX_WINDOW_SECONDS
        ):
            raise QuotaError("bad_window_seconds")
        with self._lock:
            now, status = self._now_locked()
            if status != "ok" or now is None:
                raise QuotaError("clock_broken")
            existing = self._lanes.get(key)
            if existing is not None:
                if (
                    existing.limit_requests == limit_requests
                    and existing.limit_tokens == limit_tokens
                    and existing.window_seconds == float(window_seconds)
                ):
                    return  # restart re-registration; quota preserved
                raise QuotaError("lane_already_registered")
            if len(self._lanes) >= _MAX_LANES:
                raise QuotaError("too_many_lanes")
            self._provider_state(key[0])
            self._lanes[key] = _Lane(
                limit_requests=limit_requests,
                limit_tokens=limit_tokens,
                window_seconds=float(window_seconds),
                window_start=now,
            )

    # -- reservation ------------------------------------------------------
    def _reserve_locked(
        self, provider: str, model: str, *, est_tokens: int
    ) -> QuotaDecision:
        """Atomically check + count one request.  Deny = do not call.

        On allow, ``decision.reservation`` is the handle that must be
        marked dispatched and then recorded/cancelled exactly once.
        Bad identity/estimate here is pre-call (nothing spent), so it
        denies without poisoning.
        """
        key = self._key(provider, model)
        if key is None:
            return QuotaDecision(False, "bad_lane_identity")
        if not _is_int(est_tokens) or not 0 <= est_tokens <= _MAX_LIMIT:
            return QuotaDecision(False, "bad_est_tokens")
        with self._lock:
            now, status = self._now_locked()
            lane = self._lanes.get(key)
            if status == "broken" or now is None:
                return QuotaDecision(False, "clock_broken")
            if lane is None:
                if status == "backwards":
                    self._poison_global(
                        (self._high_water or now) + _MAX_COOLDOWN_SECONDS
                    )
                return QuotaDecision(False, "unknown_lane")
            if status == "backwards":
                until = self._bounded_until(key[0], self._high_water or now)
                self._poison_provider(key[0], until)
                return QuotaDecision(
                    False, "usage_unknown",
                    max(0, lane.limit_requests - lane.used_requests),
                    max(0, lane.limit_tokens - lane.used_tokens),
                    retry_after_seconds=_retry_after(until, now),
                )
            self._refresh(lane, now)
            self._sweep_expired_pending(key[0], now)
            remaining_req = max(0, lane.limit_requests - lane.used_requests)
            remaining_tok = max(0, lane.limit_tokens - lane.used_tokens)
            provider_state = self._provider_state(key[0])
            poisoned_until = max(
                (
                    until
                    for until in (
                        self._global_poisoned_until,
                        provider_state.poisoned_until,
                        lane.poisoned_until,
                    )
                    if until is not None
                ),
                default=None,
            )
            if poisoned_until is not None and now < poisoned_until:
                return QuotaDecision(
                    False, "usage_unknown", remaining_req, remaining_tok,
                    retry_after_seconds=_retry_after(poisoned_until, now),
                )
            cooldown_until = max(
                (
                    until
                    for until in (
                        provider_state.cooldown_until,
                        lane.cooldown_until,
                    )
                    if until is not None
                ),
                default=None,
            )
            if cooldown_until is not None and now < cooldown_until:
                return QuotaDecision(
                    False, "rate_limited", remaining_req, remaining_tok,
                    retry_after_seconds=_retry_after(cooldown_until, now),
                )
            if est_tokens < 1:
                return QuotaDecision(
                    False, "bad_est_tokens", remaining_req, remaining_tok
                )
            if est_tokens > lane.limit_tokens:
                # Permanent: retrying in a later window cannot help.
                return QuotaDecision(
                    False, "est_exceeds_limit", remaining_req, remaining_tok
                )
            if remaining_req < 1:
                return QuotaDecision(
                    False, "requests_exhausted", 0, remaining_tok,
                    retry_after_seconds=self._retry_after_fits(
                        lane, now, est_tokens
                    ),
                )
            if est_tokens > remaining_tok:
                return QuotaDecision(
                    False, "tokens_exhausted", remaining_req, remaining_tok,
                    retry_after_seconds=self._retry_after_fits(
                        lane, now, est_tokens
                    ),
                )
            if len(self._pending) >= _MAX_PENDING:
                return QuotaDecision(
                    False, "too_many_pending", remaining_req, remaining_tok
                )
            if len(lane.events) >= _MAX_EVENTS_PER_LANE:
                # Exact log cap: deny rather than approximate.  The
                # oldest event ageing out frees a slot.
                oldest = min(
                    event.at for event in lane.events.values()
                )
                return QuotaDecision(
                    False, "too_many_events", remaining_req, remaining_tok,
                    retry_after_seconds=_retry_after(
                        oldest + lane.window_seconds, now
                    ),
                )
            if sum(len(other.events) for other in self._lanes.values()) \
                    >= _MAX_TOTAL_EVENTS:
                # Other lanes may hold aged-out events not yet
                # pruned; refresh them before denying on the total.
                for other in self._lanes.values():
                    self._refresh(other, now)
                if sum(len(other.events)
                       for other in self._lanes.values()) \
                        >= _MAX_TOTAL_EVENTS:
                    oldest_expiry = min(
                        min(event.at for event in other.events.values())
                        + other.window_seconds
                        for other in self._lanes.values() if other.events
                    )
                    return QuotaDecision(
                        False, "too_many_events",
                        remaining_req, remaining_tok,
                        retry_after_seconds=_retry_after(
                            oldest_expiry, now
                        ),
                    )
            rid = self._next_reservation_id
            self._next_reservation_id += 1
            expires_at = now + lane.window_seconds
            lane.events[rid] = _Event(at=now, tokens=est_tokens)
            self._sync_used(lane)
            self._pending[rid] = _Pending(
                key=key,
                est_tokens=est_tokens,
                generation=lane.generation,
                expires_at=expires_at,
                reserved_at=now,
            )
            return QuotaDecision(
                True,
                "ok",
                lane.limit_requests - lane.used_requests,
                lane.limit_tokens - lane.used_tokens,
                reservation=Reservation(
                    reservation_id=rid,
                    provider=key[0],
                    model=key[1],
                    est_tokens=est_tokens,
                    generation=lane.generation,
                    expires_at=expires_at,
                ),
            )

    # -- dispatch / cancel --------------------------------------------------
    def _mark_dispatched_locked(self, handle: Reservation) -> None:
        """Revalidate + mark a handle dispatched, just before calling.

        Raises (and poisons, for stale handles) if the reservation is
        no longer inside its sliding window: do not dispatch then.
        Idempotent for an already-dispatched live handle.
        """
        with self._lock:
            # Always revalidate, even if already marked: a second
            # mark after window expiry must raise + poison, never
            # green-light a late dispatch.  require_dispatched=False:
            # clock failure keeps the handle unmarked (fail closed).
            rid, pending, lane, now = self._checked_pending(
                handle, require_dispatched=False
            )
            event = lane.events.get(rid)
            if event is None:  # invariant; fail closed, do not dispatch
                self._poison_provider(
                    pending.key[0],
                    self._provider_poison_until(pending.key[0], now)
                )
                raise QuotaError("state_corrupt")
            pending.dispatched = True
            # Count from dispatch time, not reserve time: holding a
            # reservation then dispatching late must not let a second
            # full burst follow one window after reserve.  The handle
            # still expires one window after reserve (record by then;
            # the event itself may outlive the handle).
            if now > event.at:
                event.at = now

    def _cancel_locked(self, handle: Reservation) -> None:
        """Release a reservation that will not be dispatched.

        Refunds the request and stored estimate.  After dispatch this
        raises and keeps the handle: record the usage instead.
        """
        with self._lock:
            rid, pending, lane, _now = self._checked_pending(
                handle, require_dispatched=False
            )
            if pending.dispatched:
                raise QuotaError("already_dispatched")
            del self._pending[rid]
            if lane.events.pop(rid, None) is None:  # invariant; fail closed
                self._poison_provider(
                    pending.key[0],
                    self._provider_poison_until(pending.key[0], _now)
                )
                raise QuotaError("state_corrupt")
            self._sync_used(lane)

    # -- post-call recording ----------------------------------------------
    def _record_usage_locked(
        self, handle: Reservation, *, actual_tokens: int
    ) -> None:
        """Reconcile actual tokens for a dispatched reservation.

        Consumes the handle exactly once, against the stored
        estimate.  Malformed actuals and over-limit usage poison the
        provider before raising / returning (P0-3).
        """
        with self._lock:
            rid, pending, lane, now = self._checked_pending(
                handle, require_dispatched=True
            )
            del self._pending[rid]
            event = lane.events.get(rid)
            if event is None:  # invariant; fail closed
                self._poison_provider(
                    pending.key[0],
                    self._provider_poison_until(pending.key[0], now)
                )
                raise QuotaError("state_corrupt")
            if not _is_int(actual_tokens) or not (
                0 <= actual_tokens <= _MAX_LIMIT
            ):
                # Estimate stays counted in the event; poison a window.
                self._poison_provider(
                    pending.key[0],
                    self._provider_poison_until(pending.key[0], now)
                )
                raise QuotaError("bad_actual_tokens")
            # Reconcile the original event in place: its timestamp
            # (reserve, advanced at dispatch) does not move, so recording late cannot extend
            # or shorten the sliding window the call counts against.
            event.tokens = actual_tokens
            self._sync_used(lane)
            if (
                actual_tokens > lane.limit_tokens
                or lane.used_tokens > lane.limit_tokens
            ):
                self._poison_provider(
                    pending.key[0],
                    self._provider_poison_until(pending.key[0], now)
                )

    def _record_unknown_usage_locked(self, handle: Reservation) -> None:
        """A dispatched call's cost is unknown: fail closed."""
        with self._lock:
            rid, pending, lane, now = self._checked_pending(
                handle, require_dispatched=True
            )
            del self._pending[rid]
            self._poison_provider(pending.key[0],
                    self._provider_poison_until(pending.key[0], now))

    def _record_rate_limited_locked(
        self, handle: Reservation, *, retry_after_seconds: float
    ) -> None:
        """Record a 429 for a dispatched call: provider cooldown.

        The estimate stays counted (no refund on a 429).  A usable
        Retry-After is never shortened: values above the window cap
        cool down for the cap and poison the provider; unusable
        values assume the bounded worst-case cooldown rather than
        retrying into a rate limit.  Cooldown only ever extends.
        """
        with self._lock:
            rid, pending, lane, now = self._checked_pending(
                handle, require_dispatched=True
            )
            del self._pending[rid]
            poison = False
            if not _is_number(retry_after_seconds) or not (
                retry_after_seconds > 0
            ):
                cooldown = float(_MAX_COOLDOWN_SECONDS)
            elif retry_after_seconds > _MAX_WINDOW_SECONDS:
                cooldown = float(_MAX_WINDOW_SECONDS)
                poison = True
            else:
                cooldown = max(
                    float(_MIN_COOLDOWN_SECONDS), float(retry_after_seconds)
                )
            until = now + cooldown
            state = self._provider_state(pending.key[0])
            if state.cooldown_until is None or until > state.cooldown_until:
                state.cooldown_until = until
            if lane.cooldown_until is None or until > lane.cooldown_until:
                lane.cooldown_until = until
            if poison:
                self._poison_provider(
                    pending.key[0],
                    self._provider_poison_until(pending.key[0], now)
                )

    # -- reporting ----------------------------------------------------------
    def _snapshot_locked(self) -> dict:
        """Counts/slugs only: no model ids, no values, no secrets.

        Non-mutating (P1-2): effective state is computed on the fly,
        so reporting can neither clear poison nor start a window.
        With a broken/backwards clock it says so and reports lanes
        conservatively (cooling_down/poisoned True), never False.
        """
        with self._lock:
            now, status = self._now_locked(update_high_water=False)
            clock_broken = status != "ok" or now is None or self._state_broken
            lanes = []
            per_provider_index: dict[str, int] = {}
            for (provider, _model), lane in sorted(self._lanes.items()):
                index = per_provider_index.get(provider, 0)
                per_provider_index[provider] = index + 1
                state = self._providers.get(provider, _ProviderState())
                if clock_broken:
                    used_requests = lane.used_requests
                    used_tokens = lane.used_tokens
                    poisoned = True
                    cooling_down = True
                else:
                    assert now is not None
                    used_requests, used_tokens = self._sliding_used(
                        lane, now
                    )
                # Display cap only (over-reported actuals are stored
                # exactly in the event log and still block reserves).
                used_tokens = min(used_tokens, lane.limit_tokens + 1)
                if not clock_broken:
                    expired_pending = any(
                        pending.key[0] == provider
                        and now >= pending.expires_at
                        for pending in self._pending.values()
                    )
                    poisoned = expired_pending or any(
                        until is not None and now < until
                        for until in (
                            self._global_poisoned_until,
                            state.poisoned_until,
                            lane.poisoned_until,
                        )
                    )
                    cooling_down = any(
                        until is not None and now < until
                        for until in (state.cooldown_until, lane.cooldown_until)
                    )
                lanes.append(
                    {
                        "provider": provider,
                        "lane": index,
                        "used_requests": used_requests,
                        "limit_requests": lane.limit_requests,
                        "used_tokens": used_tokens,
                        "limit_tokens": lane.limit_tokens,
                        "poisoned": poisoned,
                        "cooling_down": cooling_down,
                    }
                )
            return {
                "lanes": lanes,
                "lane_count": len(lanes),
                "clock_broken": clock_broken,
                "state_ok": not self._state_broken,
                "pending": len(self._pending),
            }
