"""In-memory cache for read-only tool results (Milk milestone 2, slice M2a).

Library only: the caller supplies a ``fetch`` callable that performs the
actual read (e.g. a GitHub GET); this module never does network I/O and
never injects results into router messages. Only allowlisted read-only
ops are cacheable -- anything else raises :class:`NotCacheable` before
``fetch`` is considered, so the caller decides whether to call uncached.
Send tools are never cacheable, even if added to the table by mistake,
but that check is only defence in depth: ``is_send_tool`` does not
recognise mutating ops such as merge/close/approve, so the allowlist
table is the only real gate and adding an op needs review.

Safety rules (fail closed):

- A 429 (or secondary-limit 403) records a cooldown for that auth scope
  and resource; while it lasts, ``fetch`` is not called at all. The
  cache never retries. All agents share one GitHub account, so a retry
  loop here would burn everyone's budget.
- Stale-while-error is opt-in per op class, hard-capped by ``max_stale``,
  and always flagged ``stale=True`` in the envelope. ``decision`` class
  ops (mergeability, approval state) are never served stale: callers
  merging or approving must use a decision op or a fresh fetch, and must
  check ``envelope.stale`` before acting on anything else.
- Errors are never stored as values (no negative caching). A 401 or
  plain 403 evicts any entry for the key and serves no stale copy:
  revoked access must not keep serving private data.
- Keys include a hash of the account identity (never a token), the
  agent, trust level and repo scope, so entries cannot leak across
  accounts, agents or trust levels.
- Opt-out bypasses the cache, never the cooldown: during a 429
  cooldown an opt-out call raises :class:`RateLimited` without fetching.
  Stale is never served on 404/422 either, only on 429/5xx/network
  failure for stale-eligible classes.
- Nothing here can satisfy the kill switch, the GBP 0 wall, sendguard,
  leases or the yes-gate; those checks must never read from this cache.

Fetch contract: return a :class:`FetchResult` for every HTTP response,
including errors, so 429/401 handling and cooldowns apply; raise only
for network-level failure. ``headers`` on ``get_or_fetch`` are caller
request headers (opt-out directives); response headers travel on the
FetchResult, and a response ``Cache-Control: private/no-store/no-cache``
is never stored. On a broken clock ``fetched_at`` is 0.0 (unknown).

Persistence, ETag revalidation and a CLI are later slices (M2b/M2c).
This slice is per-process memory only, so it dedupes within a cycle; it
is not cross-agent rate protection until the cooldown is persisted.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import threading
import time
from collections import OrderedDict
from types import MappingProxyType
from dataclasses import dataclass, field

from .cache import Inflight, cache_opt_out
from .sendtools import is_send_tool

SCHEMA = 1

# op -> (class, ttl_cap_seconds, max_stale_seconds, stale_while_error,
#        allowed arg names, required arg names)
# Adding an op is a reviewed table edit with a class justification;
# absence from this table means not cacheable.
OP_CLASSES = MappingProxyType({
    "github.blob_at_sha": ("immutable", 86400.0, 0.0, False,
                           frozenset({"sha", "path"}), frozenset({"sha"})),
    "github.commit_at_sha": ("immutable", 86400.0, 0.0, False,
                             frozenset({"sha"}), frozenset({"sha"})),
    "github.tree_at_sha": ("immutable", 86400.0, 0.0, False,
                           frozenset({"sha", "recursive"}), frozenset({"sha"})),
    "github.pr_view": ("metadata", 120.0, 900.0, True,
                       frozenset({"number"}), frozenset({"number"})),
    "github.issue_view": ("metadata", 120.0, 900.0, True,
                          frozenset({"number"}), frozenset({"number"})),
    "github.repo_view": ("metadata", 120.0, 900.0, True,
                         frozenset(), frozenset()),
    "github.pr_list": ("volatile", 30.0, 300.0, True,
                       frozenset({"state", "limit", "page"}), frozenset()),
    "github.checks": ("volatile", 30.0, 300.0, True,
                      frozenset({"ref"}), frozenset({"ref"})),
    "github.search": ("volatile", 30.0, 300.0, True,
                      frozenset({"query", "limit", "page"}), frozenset({"query"})),
    "github.mergeable": ("decision", 15.0, 0.0, False,
                         frozenset({"number"}), frozenset({"number"})),
    "github.approval_state": ("decision", 15.0, 0.0, False,
                              frozenset({"number"}), frozenset({"number"})),
})

_TOKEN_PREFIXES = ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_")
_DEFAULT_COOLDOWN = 60.0
_MAX_COOLDOWN = 3600.0
_HEX = frozenset("0123456789abcdef")
_RATE_RESOURCES = frozenset({
    "core", "search", "graphql", "code_search", "integration_manifest",
    "source_import", "code_scanning_upload", "actions_runner_registration",
    "scim", "audit_log", "dependency_snapshots", "code_scanning_autofix"})
_OP_RESOURCE = {"github.search": "search"}  # all other allowlisted ops: core


class NotCacheable(ValueError):
    """The op/args/identity may not be cached; fetch was not called."""


class RateLimited(Exception):
    """Hard stop: do not call the provider until ``retry_at``.

    ``retry_at`` is a clock timestamp, or None when the clock itself is
    broken and no trustworthy timestamp exists.
    """

    def __init__(self, retry_at, resource=None):
        super().__init__(f"rate limited until {retry_at!r}")
        self.retry_at = retry_at
        self.resource = resource


class FetchFailed(Exception):
    """The fetch failed (or returned an unusable result); nothing stored."""

    def __init__(self, status=None):
        super().__init__(f"fetch failed (status={status!r})")
        self.status = status


@dataclass(frozen=True)
class FetchResult:
    """What the caller's fetch returns. ``value`` must be JSON data."""

    value: object
    status: int = 200
    headers: object = field(default_factory=dict)
    complete: bool = True  # False = partial pagination: return, don't store


@dataclass(frozen=True)
class Envelope:
    """What the caller always gets back. Check ``stale`` before acting."""

    value: object
    fetched_at: float
    age_seconds: float
    stale: bool
    source: str  # hit | miss | stale_error | cooldown_stale


def auth_scope_hash(identity: str) -> str:
    """SHA-256 of an account identity (e.g. a login), for use in keys.

    Refuses empty and token-shaped input so a credential can never
    become a key ingredient, land in a snapshot, or be logged via a key.
    """
    if not isinstance(identity, str) or not identity.strip():
        raise NotCacheable("auth identity must be a non-empty string")
    text = identity.strip()
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in text):
        raise NotCacheable("auth identity must not contain whitespace/control")
    if text.lower().startswith(_TOKEN_PREFIXES):
        raise NotCacheable("auth identity looks like a token, not a login")
    if len(text) > 64 and all(c in _HEX for c in text.lower()):
        raise NotCacheable("auth identity looks like a token, not a login")
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _validate_args(op, args):
    _cls, _ttl, _stale, _ok, allowed, required = OP_CLASSES[op]
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise NotCacheable("args must be a dict")
    for name in args:
        if not isinstance(name, str) or name not in allowed:
            # Unknown/volatile args are rejected, never silently dropped:
            # dropping one could merge two different requests into one key.
            raise NotCacheable(f"arg {name!r} is not allowed for {op}")
    missing = required - set(args)
    if missing:
        raise NotCacheable(f"missing required args for {op}: {sorted(missing)}")
    if not _strict_json(args):
        raise NotCacheable("args must be finite JSON data")
    try:
        _canonical(args)
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise NotCacheable("args must be finite JSON data") from None
    _validate_arg_values(op, args)
    return dict(args)


def _strict_json(value, depth=0):
    """True only for plain JSON data that round-trips unchanged.

    Tuples and non-string dict keys change type between miss and hit,
    NaN/inf are not JSON, and deep nesting must not crash the caller.
    """
    if depth > 100:
        return False
    if value is None or isinstance(value, (bool, str)):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, list):
        return all(_strict_json(v, depth + 1) for v in value)
    if isinstance(value, dict):
        return all(isinstance(k, str) and _strict_json(v, depth + 1)
                   for k, v in value.items())
    return False


def _validate_arg_values(op, args):
    for name, value in args.items():
        if name == "sha":
            ok = (isinstance(value, str) and len(value) in (40, 64)
                  and all(c in _HEX for c in value.lower()))
        elif name in ("number", "limit", "page"):
            ok = isinstance(value, int) and not isinstance(value, bool) and value > 0
        elif name == "state":
            ok = value in ("open", "closed", "all")
        elif name in ("query", "ref", "path"):
            ok = isinstance(value, str) and bool(value.strip())
        elif name == "recursive":
            ok = isinstance(value, bool)
        else:
            ok = _strict_json(value)
        if not ok:
            raise NotCacheable(f"arg {name!r} has an invalid value for {op}")


def tool_cache_key(op, args, *, repo_scope, auth_hash, agent, trust) -> str:
    """SHA-256 of the canonical key payload; contains no raw identity."""
    payload = {"v": SCHEMA, "op": op, "args": args, "repo_scope": repo_scope,
               "auth_hash": auth_hash, "agent": agent, "trust": trust}
    return hashlib.sha256(_canonical(payload).encode()).hexdigest()


def _positive_int(value, name, maximum):
    if isinstance(value, bool) or not isinstance(value, int) \
            or not 0 < value <= maximum:
        raise ValueError(f"{name} must be a positive int <= {maximum}")
    return value


def _headers_dict(headers):
    if not headers or not hasattr(headers, "items"):
        return {}
    try:
        return {str(k).lower(): v for k, v in headers.items()}
    except Exception:
        return {}


def _parse_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


class _Entry:
    __slots__ = ("value", "fetched_at", "expires", "stale_until", "size",
                 "op", "repo_scope", "auth_hash")

    def __init__(self, value, fetched_at, expires, stale_until, size, op,
                 repo_scope, auth_hash=""):
        self.value = value
        self.fetched_at = fetched_at
        self.expires = expires
        self.stale_until = stale_until
        self.size = size
        self.op = op
        self.repo_scope = repo_scope
        self.auth_hash = auth_hash


class ToolResultCache:
    """Allowlisted, caller-fetched, in-memory tool-result cache."""

    def __init__(self, *, max_entries=256, max_bytes=8 * 1024 * 1024,
                 clock=time.time, wait_timeout=120.0):
        self.max_entries = _positive_int(max_entries, "max_entries", 1_000_000)
        self.max_bytes = _positive_int(max_bytes, "max_bytes", 2**31)
        if not callable(clock):
            raise ValueError("clock must be callable")
        if isinstance(wait_timeout, bool):
            raise ValueError("wait_timeout must be a finite number > 0")
        try:
            wait = float(wait_timeout)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("wait_timeout must be a finite number > 0") from None
        if not math.isfinite(wait) or wait <= 0:
            raise ValueError("wait_timeout must be a finite number > 0")
        self._clock = clock
        self._wait_timeout = wait
        self._lock = threading.Lock()
        self._items = OrderedDict()  # key -> _Entry, LRU order
        self._bytes = 0
        self._cooldowns = {}  # (auth_hash, resource) -> retry_at
        self._broken_cooldowns = set()  # (auth_hash, resource) 429s seen on a broken clock
        self._rate = {}  # resource -> {"remaining": int, "reset": float}
        self._inflight = Inflight()
        self._generation = 0
        self._counts = {"hits": 0, "misses": 0, "stale_served": 0,
                        "rate_limited": 0, "evictions": 0, "opt_outs": 0,
                        "not_cacheable": 0, "fetch_failures": 0}

    # -- internals -----------------------------------------------------

    def _now(self):
        """Finite clock reading, or None when the clock is broken."""
        try:
            now = self._clock()
        except Exception:
            return None
        if isinstance(now, bool):
            return None
        try:
            now = float(now)
        except (TypeError, ValueError, OverflowError):
            return None
        return now if math.isfinite(now) else None

    def _record_rate_headers(self, headers, resource_hint="core"):
        parsed = _headers_dict(headers)
        resource = parsed.get("x-ratelimit-resource")
        resource = resource.strip().lower() if isinstance(resource, str) else ""
        if resource not in _RATE_RESOURCES:
            resource = resource_hint  # never echo a header-controlled string
        remaining = _parse_number(parsed.get("x-ratelimit-remaining"))
        reset = _parse_number(parsed.get("x-ratelimit-reset"))
        with self._lock:
            if resource not in self._rate and len(self._rate) >= 32:
                return resource, parsed  # bound state from hostile headers
            slot = self._rate.setdefault(resource, {})
            if remaining is not None and remaining >= 0 and remaining == int(remaining):
                slot["remaining"] = int(remaining)
            if reset is not None and reset > 0:
                slot["reset"] = reset
        return resource, parsed

    def _cooldown_until(self, auth_hash, now, resource="core"):
        """Latest active cooldown for this auth scope, or None."""
        latest = None
        with self._lock:
            for (scope, _resource), retry_at in list(self._cooldowns.items()):
                if retry_at <= now:
                    del self._cooldowns[(scope, _resource)]
                elif scope == auth_hash and _resource == resource and (latest is None or retry_at > latest):
                    latest = retry_at
        return latest

    def _set_cooldown(self, auth_hash, resource, headers, now):
        parsed = _headers_dict(headers)
        candidates = []
        retry_after = _parse_number(parsed.get("retry-after"))
        if retry_after is not None and retry_after > 0:
            candidates.append(now + retry_after)
        elif isinstance(parsed.get("retry-after"), str):
            try:
                from email.utils import parsedate_to_datetime
                when = parsedate_to_datetime(parsed["retry-after"])
                if when is not None and when.timestamp() > now:
                    candidates.append(when.timestamp())
            except Exception:
                pass
        reset = _parse_number(parsed.get("x-ratelimit-reset"))
        if reset is not None and reset > now:
            candidates.append(reset)
        retry_at = max(candidates) if candidates else now + _DEFAULT_COOLDOWN
        retry_at = min(retry_at, now + _MAX_COOLDOWN)
        with self._lock:
            key = (auth_hash, resource)
            if retry_at > self._cooldowns.get(key, 0.0):
                self._cooldowns[key] = retry_at
            else:
                retry_at = self._cooldowns[key]
        return retry_at

    def _drop(self, key):
        with self._lock:
            entry = self._items.pop(key, None)
            if entry is not None:
                self._bytes -= entry.size
            return entry

    def _store(self, key, entry):
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._bytes -= old.size
            self._items[key] = entry
            self._bytes += entry.size
            while (len(self._items) > self.max_entries
                   or self._bytes > self.max_bytes):
                _k, evicted = self._items.popitem(last=False)
                self._bytes -= evicted.size
                self._counts["evictions"] += 1

    def _fresh_envelope(self, key, now, max_age=None):
        with self._lock:
            entry = self._items.get(key)
            if entry is None or now < entry.fetched_at or now >= entry.expires:
                return None
            if max_age is not None and now - entry.fetched_at >= max_age:
                return None
            self._items.move_to_end(key)
            self._counts["hits"] += 1
            return Envelope(copy.deepcopy(entry.value), entry.fetched_at,
                            max(0.0, now - entry.fetched_at), False, "hit")

    def _stale_envelope(self, key, now, source, stale_ok):
        if not stale_ok:
            return None
        with self._lock:
            entry = self._items.get(key)
            if entry is None or now < entry.fetched_at:
                return None
            if now >= entry.stale_until:
                del self._items[key]  # past max_stale: evict, never resurrect
                self._bytes -= entry.size
                return None
            self._items.move_to_end(key)
            self._counts["stale_served"] += 1
            return Envelope(copy.deepcopy(entry.value), entry.fetched_at,
                            max(0.0, now - entry.fetched_at), True, source)

    # -- public API ----------------------------------------------------

    def get_or_fetch(self, op, args, fetch, *, repo_scope, auth_hash,
                     agent, trust="public", ttl_seconds=None,
                     opt_out=False, headers=None) -> Envelope:
        # 1. Validate everything before fetch is considered (fail closed).
        try:
            if not isinstance(op, str) or op not in OP_CLASSES or is_send_tool(op):
                raise NotCacheable(f"op {op!r} is not cacheable")
            clean_args = _validate_args(op, args)
            for name, value in (("repo_scope", repo_scope), ("agent", agent),
                                ("trust", trust)):
                if not isinstance(value, str) or not value.strip():
                    raise NotCacheable(f"{name} must be a non-empty string")
            if (not isinstance(auth_hash, str) or len(auth_hash) != 64
                    or any(c not in _HEX for c in auth_hash)):
                raise NotCacheable("auth_hash must come from auth_scope_hash()")
        except NotCacheable:
            with self._lock:
                self._counts["not_cacheable"] += 1
            raise
        if not callable(fetch):
            raise TypeError("fetch must be callable")
        _cls, ttl_cap, max_stale, stale_ok, _allowed, _req = OP_CLASSES[op]
        if ttl_seconds is None:
            ttl = ttl_cap
        else:
            if isinstance(ttl_seconds, (bool, str)):
                raise ValueError("ttl_seconds must be a finite number > 0")
            try:
                ttl = float(ttl_seconds)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("ttl_seconds must be a finite number > 0") from None
            if not math.isfinite(ttl) or ttl <= 0:
                raise ValueError("ttl_seconds must be a finite number > 0")
            if ttl > ttl_cap:
                raise ValueError(f"ttl_seconds exceeds the {op} class cap")
        if headers is not None and not hasattr(headers, "items"):
            raise ValueError("headers must be a mapping or None")
        key = tool_cache_key(op, clean_args, repo_scope=repo_scope.strip(),
                             auth_hash=auth_hash, agent=agent.strip(),
                             trust=trust.strip())
        now = self._now()
        resource = _OP_RESOURCE.get(op, "core")
        bypass = bool(opt_out) or cache_opt_out(None, headers)
        if bypass:
            with self._lock:
                self._counts["opt_outs"] += 1
        if bypass or now is None:
            # Opt-out bypasses read and write; a broken clock can neither
            # serve nor store. Neither bypasses a 429 cooldown: opt-out
            # is not permission to burn the shared account's budget, and
            # with a broken clock a recorded cooldown cannot be shown to
            # have expired, so fail closed. A 429 here still records the
            # cooldown when the clock works.
            if now is None:
                with self._lock:
                    cooling = any(scope == auth_hash and _r == resource
                                  for scope, _r in self._cooldowns) \
                        or (auth_hash, resource) in self._broken_cooldowns
                if cooling:
                    with self._lock:
                        self._counts["rate_limited"] += 1
                    raise RateLimited(None)
            else:
                retry_at = self._cooldown_until(auth_hash, now, resource)
                if retry_at is not None:
                    with self._lock:
                        self._counts["rate_limited"] += 1
                    raise RateLimited(retry_at)
            return self._fetch_once(op, fetch, key=key, auth_hash=auth_hash,
                                    now=now, ttl=ttl, max_stale=max_stale,
                                    stale_ok=False, store=False,
                                    repo_scope=repo_scope.strip())
        with self._lock:
            broken = (auth_hash, resource) in self._broken_cooldowns
            if broken:
                self._broken_cooldowns.discard((auth_hash, resource))
                self._cooldowns[(auth_hash, resource)] = max(
                    now + _DEFAULT_COOLDOWN,
                    self._cooldowns.get((auth_hash, resource), 0.0))
        # 2. Fresh hit.
        hit = self._fresh_envelope(key, now, ttl if ttl_seconds is not None else None)
        if hit is not None:
            return hit
        # 3. Cooldown hard stop: fetch is not called.
        retry_at = self._cooldown_until(auth_hash, now, resource)
        if retry_at is not None:
            stale = self._stale_envelope(key, now, "cooldown_stale", stale_ok)
            if stale is not None:
                return stale
            with self._lock:
                self._counts["rate_limited"] += 1
            raise RateLimited(retry_at)
        # 4. Coalesce identical in-flight calls on the full key.
        leader, slot = self._inflight.lead(key)
        if not leader:
            return self._inflight.wait(slot, self._wait_timeout)
        try:
            # Re-check: another leader may have filled/cooled this key
            # between our fresh check and acquiring leadership.
            now = self._now()
            if now is None:
                result = self._fetch_once(
                    op, fetch, key=key, auth_hash=auth_hash, now=None,
                    ttl=ttl, max_stale=max_stale, stale_ok=False,
                    store=False, repo_scope=repo_scope.strip())
            else:
                hit = self._fresh_envelope(key, now, ttl if ttl_seconds is not None else None)
                if hit is not None:
                    result = hit
                else:
                    retry_at = self._cooldown_until(auth_hash, now, resource)
                    if retry_at is not None:
                        stale = self._stale_envelope(
                            key, now, "cooldown_stale", stale_ok)
                        if stale is None:
                            with self._lock:
                                self._counts["rate_limited"] += 1
                            raise RateLimited(retry_at)
                        result = stale
                    else:
                        with self._lock:
                            generation = self._generation
                        result = self._fetch_once(
                            op, fetch, key=key, auth_hash=auth_hash, now=now,
                            ttl=ttl, max_stale=max_stale, stale_ok=stale_ok,
                            store=True, repo_scope=repo_scope.strip(),
                            generation=generation)
        except BaseException as exc:
            self._inflight.finish(key, slot, error=exc)
            raise
        self._inflight.finish(key, slot, result=result)
        return result

    def _fetch_once(self, op, fetch, *, key, auth_hash, now, ttl,
                    max_stale, stale_ok, store, repo_scope, generation=None):
        with self._lock:
            self._counts["misses"] += 1
        try:
            result = fetch()
        except Exception as exc:
            with self._lock:
                self._counts["fetch_failures"] += 1
            if now is not None:
                stale = self._stale_envelope(key, now, "stale_error", stale_ok)
                if stale is not None:
                    return stale
            raise FetchFailed(None) from exc
        if not isinstance(result, FetchResult):
            with self._lock:
                self._counts["fetch_failures"] += 1
            raise FetchFailed(None)
        status = result.status
        if isinstance(status, bool) or not isinstance(status, int) \
                or not 100 <= status <= 599:
            with self._lock:
                self._counts["fetch_failures"] += 1
            raise FetchFailed(None)
        resource, parsed = self._record_rate_headers(result.headers, _OP_RESOURCE.get(op, "core"))
        remaining = _parse_number(parsed.get("x-ratelimit-remaining"))
        secondary = status == 403 and ("retry-after" in parsed
                                       or remaining == 0)
        if status == 429 or secondary:
            with self._lock:
                self._counts["rate_limited"] += 1
            if now is None:
                with self._lock:
                    self._broken_cooldowns.add((auth_hash, resource))
                raise RateLimited(None, resource)
            retry_at = self._set_cooldown(auth_hash, resource,
                                          result.headers, now)
            stale = self._stale_envelope(key, now, "cooldown_stale", stale_ok)
            if stale is not None:
                return stale
            raise RateLimited(retry_at, resource)
        if status in (401, 403, 404, 422):
            # Revoked/forbidden/gone: evict, serve no stale, store
            # nothing. 401/403 may mean revoked access, so every entry
            # for this auth scope goes, not just this key.
            self._drop(key)
            if status in (401, 403):
                with self._lock:
                    for k, entry in list(self._items.items()):
                        if entry.auth_hash == auth_hash:
                            del self._items[k]
                            self._bytes -= entry.size
            with self._lock:
                self._counts["fetch_failures"] += 1
            raise FetchFailed(status)
        if not 200 <= status <= 299:
            with self._lock:
                self._counts["fetch_failures"] += 1
            if status >= 500 and now is not None:
                stale = self._stale_envelope(key, now, "stale_error", stale_ok)
                if stale is not None:
                    return stale
            raise FetchFailed(status)
        if remaining == 0 and now is not None:
            # Budget exhausted even on success: cool down until reset.
            self._set_cooldown(auth_hash, resource, result.headers, now)
        # Success. Store only complete, serialisable, in-cap values.
        fetched_at = now if now is not None else 0.0
        envelope = Envelope(result.value, fetched_at, 0.0, False, "miss")
        if not store:
            return envelope
        with self._lock:
            invalidated = generation is not None and generation != self._generation
        if invalidated:
            # An invalidate landed mid-fetch: this result may predate the
            # write that caused it, so return it but do not resurrect it.
            return envelope
        response_cc = str(parsed.get("cache-control", "")).lower()
        directives = {d.strip().partition("=")[0] for d in response_cc.split(",")}
        if directives & {"private", "no-store", "no-cache"}:
            self._drop(key)
            return envelope
        if not _strict_json(result.value):
            size = None
        else:
            try:
                size = len(_canonical(result.value).encode()) + len(key)
            except (TypeError, ValueError, OverflowError, RecursionError):
                size = None
        if size is None or size > self.max_bytes or result.complete is not True:
            # A successful fetch supersedes any older entry even when the
            # new value itself must not be stored.
            self._drop(key)
            return envelope
        expires = now + ttl
        self._store(key, _Entry(copy.deepcopy(result.value), now, expires,
                                expires + max_stale, size, op, repo_scope, auth_hash))
        return envelope

    def invalidate(self, *, repo_scope=None, op=None) -> int:
        """Drop entries matching the given scope/op; returns the count."""
        for name, value in (("repo_scope", repo_scope), ("op", op)):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or None")
        removed = 0
        with self._lock:
            self._generation += 1  # never clears cooldowns
            for key, entry in list(self._items.items()):
                if repo_scope is not None and entry.repo_scope != repo_scope.strip():
                    continue
                if op is not None and entry.op != op:
                    continue
                del self._items[key]
                self._bytes -= entry.size
                removed += 1
        return removed

    def snapshot(self) -> dict:
        """Counts and rate state only: no values, identities or tokens."""
        now = self._now()
        with self._lock:
            cooldowns = sum(1 for retry_at in self._cooldowns.values()
                            if now is None or retry_at > now)
            return {"schema": SCHEMA, "entries": len(self._items),
                    "bytes": self._bytes, "max_entries": self.max_entries,
                    "max_bytes": self.max_bytes, "cooldowns": cooldowns,
                    "rate": copy.deepcopy(self._rate),
                    **self._counts}
