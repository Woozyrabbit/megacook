"""Self-healing watchdog rules (Tier 2).

Deviation note for the board: ``megacook/watchdog.py`` already exists
(systemd sd_notify pinger), so this lives in ``watchdog_rules.py`` and
does not overwrite it. No wiring into router/CLI/health/autoscaler:
checks, actions, kill switch and clock are all injected.

Fail closed throughout: a kill switch that is on, raises, or returns a
non-bool refuses every heal; malformed/hostile timestamps are refused,
never guessed; attempts, backoff and cooldown are hard-bounded; a
poisoned worker is evicted exactly once and never healed again.
Stats are counts only -- target ids and action results never echo.
Linux only, £0: pure stdlib, no I/O of its own.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field

MAX_TARGETS = 1024
MAX_ID_LEN = 128
MAX_ATTEMPTS_CAP = 16
MAX_BACKOFF_CAP = 3600.0
MAX_STALE_CAP = 86400.0
_FUTURE_SKEW = 5.0


def _valid_ts(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and 0 <= value <= 4102444800.0)  # <=2100


def _valid_id(value) -> bool:
    return isinstance(value, str) and 0 < len(value) <= MAX_ID_LEN \
        and value.isprintable() and "\x00" not in value


@dataclass(frozen=True)
class WatchdogConfig:
    stale_after: float = 30.0
    max_attempts: int = 3
    base_backoff: float = 1.0
    max_backoff: float = 60.0
    cooldown: float = 10.0

    def __post_init__(self):
        for name, cap in (("stale_after", MAX_STALE_CAP),
                          ("base_backoff", MAX_BACKOFF_CAP),
                          ("max_backoff", MAX_BACKOFF_CAP),
                          ("cooldown", MAX_BACKOFF_CAP)):
            v = getattr(self, name)
            if not _valid_ts(v) or v <= 0 or v > cap:
                raise ValueError(f"{name} out of bounds")
        if isinstance(self.max_attempts, bool) \
                or not isinstance(self.max_attempts, int) \
                or not 1 <= self.max_attempts <= MAX_ATTEMPTS_CAP:
            raise ValueError("max_attempts out of bounds")
        if self.max_backoff < self.base_backoff:
            raise ValueError("max_backoff below base_backoff")


@dataclass
class _Target:
    heal: object
    evict: object = None
    last_heartbeat: float | None = None
    attempts: int = 0
    next_allowed: float = 0.0
    evicted: bool = False


@dataclass(frozen=True)
class Decision:
    action: str  # healed|heal_failed|evicted|cooldown|healthy|refused
    count: int = 1


class WatchdogRules:
    """Bounded self-healing over injected heal/evict actions."""

    def __init__(self, config=None, *, kill_switch=None, clock=None):
        self._cfg = config if config is not None else WatchdogConfig()
        if not isinstance(self._cfg, WatchdogConfig):
            raise ValueError("config must be WatchdogConfig")
        if kill_switch is not None and not callable(kill_switch):
            raise ValueError("kill_switch must be callable")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        self._kill = kill_switch
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._targets: dict[str, _Target] = {}
        self._stats = {k: 0 for k in (
            "registered", "heartbeats", "refused_heartbeats", "healed",
            "heal_failed", "evicted", "cooldown_skips", "healthy",
            "refused_kill_switch", "refused_clock")}

    # -- internals -----------------------------------------------------
    def _now(self, now):
        if now is None:
            try:
                now = self._clock()
            except Exception:
                return None
        return float(now) if _valid_ts(now) else None

    def _killed(self) -> bool:
        if self._kill is None:
            return False
        try:
            verdict = self._kill()
        except Exception:
            return True  # broken kill switch = killed, fail closed
        return verdict is not False  # only explicit False means alive

    # -- API -----------------------------------------------------------
    def register(self, target_id, heal, evict=None) -> bool:
        if not _valid_id(target_id) or not callable(heal):
            return False
        if evict is not None and not callable(evict):
            return False
        with self._lock:
            if target_id in self._targets:
                return False
            if len(self._targets) >= MAX_TARGETS:
                return False
            self._targets[target_id] = _Target(heal=heal, evict=evict)
            self._stats["registered"] += 1
            return True

    def heartbeat(self, target_id, ts=None) -> bool:
        now = self._now(ts)
        with self._lock:
            target = self._targets.get(target_id) \
                if _valid_id(target_id) else None
            if target is None or target.evicted or now is None:
                self._stats["refused_heartbeats"] += 1
                return False
            # Hostile future heartbeat would mask staleness forever.
            wall = self._now(None)
            if wall is not None and now > wall + _FUTURE_SKEW:
                self._stats["refused_heartbeats"] += 1
                return False
            if target.last_heartbeat is not None \
                    and now < target.last_heartbeat:
                self._stats["refused_heartbeats"] += 1
                return False  # time travel never rewinds staleness
            target.last_heartbeat = now
            target.attempts = 0
            self._stats["heartbeats"] += 1
            return True

    def poison(self, target_id) -> bool:
        """Evict a poisoned worker now, exactly once, never heal it."""
        with self._lock:
            target = self._targets.get(target_id) \
                if _valid_id(target_id) else None
            if target is None or target.evicted:
                return False
            if self._killed():
                self._stats["refused_kill_switch"] += 1
                return False
            return self._evict_locked(target_id, target)

    def _evict_locked(self, target_id, target) -> bool:
        target.evicted = True
        self._stats["evicted"] += 1
        if target.evict is not None:
            try:
                target.evict(target_id)
            except Exception:
                pass  # eviction stands even if the hook fails
        return True

    def evaluate(self, now=None) -> list[Decision]:
        """One bounded pass. Returns counts-only decisions."""
        moment = self._now(now)
        counts: dict[str, int] = {}
        with self._lock:
            if moment is None:
                self._stats["refused_clock"] += 1
                return [Decision("refused")]
            if self._killed():
                self._stats["refused_kill_switch"] += 1
                return [Decision("refused")]
            cfg = self._cfg
            for target_id, target in list(self._targets.items()):
                if target.evicted:
                    continue
                last = target.last_heartbeat
                if last is not None and moment - last <= cfg.stale_after:
                    counts["healthy"] = counts.get("healthy", 0) + 1
                    self._stats["healthy"] += 1
                    continue
                # Stale (or never seen): bounded heal, then evict.
                if target.attempts >= cfg.max_attempts:
                    self._evict_locked(target_id, target)
                    counts["evicted"] = counts.get("evicted", 0) + 1
                    continue
                if moment < target.next_allowed:
                    counts["cooldown"] = counts.get("cooldown", 0) + 1
                    self._stats["cooldown_skips"] += 1
                    continue
                target.attempts += 1
                backoff = min(cfg.max_backoff,
                              cfg.base_backoff * 2 ** (target.attempts - 1))
                target.next_allowed = moment + max(backoff, cfg.cooldown)
                try:
                    ok = target.heal(target_id) is True
                except Exception:
                    ok = False
                if ok:
                    target.attempts = 0
                    target.last_heartbeat = moment
                    counts["healed"] = counts.get("healed", 0) + 1
                    self._stats["healed"] += 1
                else:
                    counts["heal_failed"] = counts.get("heal_failed", 0) + 1
                    self._stats["heal_failed"] += 1
                    if target.attempts >= cfg.max_attempts:
                        self._evict_locked(target_id, target)
                        counts["evicted"] = counts.get("evicted", 0) + 1
            return [Decision(k, v) for k, v in sorted(counts.items())]

    def stats(self) -> dict:
        with self._lock:
            out = dict(self._stats)
            out["targets"] = len(self._targets)
            out["evicted_targets"] = sum(
                1 for t in self._targets.values() if t.evicted)
            return out
