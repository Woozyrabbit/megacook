# Tool-result cache

`megacook/tool_cache.py` is an in-memory, per-process cache for read-only
tool results (for example GitHub GETs). It is a library only: the caller
supplies a `fetch` callable that performs the actual read, and the cache
decides whether that call can be skipped, must be made, or must not be
made at all because the provider has rate-limited the account.

There is no persistence, no ETag revalidation, no CLI and no config for
this cache yet; those are later slices. Entries live and die with the
process, so the cache dedupes repeated reads within a cycle. It is not
cross-agent rate protection: another process cannot see this process's
entries or its rate-limit cooldowns.

## Usage

```python
from megacook.tool_cache import (
    FetchResult, NotCacheable, RateLimited, ToolResultCache,
    auth_scope_hash,
)

cache = ToolResultCache()  # max_entries=256, max_bytes=8 MiB
auth_hash = auth_scope_hash("woozyrabbit123")  # account login, never a token

def fetch_pr():
    # Perform the real read here and report its HTTP status and headers.
    return FetchResult(value={"title": "..."}, status=200,
                       headers={"x-ratelimit-remaining": "4999"})

try:
    envelope = cache.get_or_fetch(
        "github.pr_view", {"number": 123}, fetch_pr,
        repo_scope="woozyrabbit123/megacook",
        auth_hash=auth_hash,
        agent="milk",
        trust="public",          # default
    )
except NotCacheable:
    # Op/args/identity may not be cached; fetch was not called.
    # The caller decides whether to call the provider uncached.
    ...
except RateLimited as exc:
    # Hard stop. Do not call the provider until exc.retry_at
    # (a clock timestamp, or None if the clock itself is broken).
    ...

if envelope.stale:
    # Data past its TTL, served only because fetching failed or is
    # currently forbidden. Check this before acting on the value.
    ...
value = envelope.value
```

`fetch` is a zero-argument callable returning a `FetchResult`:

- `value` — the result. It must be finite JSON data to be stored;
  anything else is returned to the caller but never cached.
- `status` — the HTTP status of the read (default 200). It drives the
  error, eviction and cooldown rules below, so report it honestly; a
  fetch that raises instead is treated as a network failure.
- `headers` — response headers, used for `retry-after` and
  `x-ratelimit-*` handling. Header names are matched case-insensitively.
- `complete` — set `False` for partial pagination. The value is
  returned but not stored.

Every call returns an `Envelope` with `value`, `fetched_at`,
`age_seconds`, `stale` and `source`, where `source` is one of `hit`
(fresh cached entry, fetch not called), `miss` (just fetched),
`stale_error` (expired entry served because the fetch failed) or
`cooldown_stale` (expired entry served because fetching is currently
forbidden by a rate-limit cooldown). Values served from the cache are
deep copies; mutating them does not poison the stored entry.

Other entry points:

- `cache.invalidate(repo_scope=..., op=...)` drops matching entries
  (either filter may be omitted; omitting both clears the cache) and
  returns how many were removed. Call it after a write that makes
  cached reads of that repo wrong.
- `cache.snapshot()` returns counts only — entries, bytes, limits,
  active cooldowns, last seen `x-ratelimit-remaining`/`reset` per
  resource, and hit/miss/stale/rate-limited/eviction/opt-out/
  not-cacheable/fetch-failure counters. It never contains cached
  values, identities or tokens.

Concurrent calls for the identical key coalesce: one leader calls
`fetch`, the others wait (up to `wait_timeout`, default 120s, then
`TimeoutError`) and receive a copy of the leader's envelope, or the
leader's exception.

## Allowlist, classes and TTLs

Only the ops in the module's `OP_CLASSES` table are cacheable. Anything
else raises `NotCacheable` before `fetch` is considered — the cache
never silently passes a call through and never guesses. Send tools are
never cacheable, even if one is added to the table by mistake; that is
checked at runtime on every call. Adding an op is a reviewed table edit
with a class justification.

Each op also has an allowlist of argument names and a set of required
arguments. An unknown argument raises `NotCacheable` rather than being
silently dropped, because dropping one could merge two different
requests into one cache key. Arguments must be finite JSON data. Note
that argument *values* are not otherwise validated: in particular the
cache does not check that a `sha` argument really is a full commit SHA.
The `immutable` class is only safe if the caller passes a full SHA, not
a branch name or a short prefix.

| Op | Class | TTL cap | Max stale | Stale-while-error | Args (required in bold) |
|---|---|---|---|---|---|
| `github.blob_at_sha` | immutable | 86 400s | 0 | no | **sha**, path |
| `github.commit_at_sha` | immutable | 86 400s | 0 | no | **sha** |
| `github.tree_at_sha` | immutable | 86 400s | 0 | no | **sha**, recursive |
| `github.pr_view` | metadata | 120s | 900s | yes | **number** |
| `github.issue_view` | metadata | 120s | 900s | yes | **number** |
| `github.repo_view` | metadata | 120s | 900s | yes | — |
| `github.pr_list` | volatile | 30s | 300s | yes | state, limit, page |
| `github.checks` | volatile | 30s | 300s | yes | **ref** |
| `github.search` | volatile | 30s | 300s | yes | **query**, limit, page |
| `github.mergeable` | decision | 15s | 0 | **never** | **number** |
| `github.approval_state` | decision | 15s | 0 | **never** | **number** |

A caller may shorten the TTL for one call with `ttl_seconds`, but never
lengthen it past the class cap: asking for more raises `ValueError`.
Expiry is per entry, from when it was fetched.

The cache is bounded by `max_entries` (default 256) and `max_bytes`
(default 8 MiB, counting the canonical JSON size of each value plus its
key), with least-recently-used eviction. A single value larger than
`max_bytes`, a non-JSON value, or a `complete=False` result is returned
to the caller but not stored — and storing nothing still supersedes any
older entry for that key, which is dropped.

## Stale rules

Stale-while-error is opt-in per class (metadata and volatile only),
hard-capped, and always flagged: a stale envelope has `stale=True` and
`source` of `stale_error` or `cooldown_stale`. The cap is measured from
expiry, so a metadata entry can be served stale until
`fetched_at + TTL + 900s` at the latest, and never after.

- `decision` class ops (mergeability, approval state) and `immutable`
  ops are **never** served stale. An expired decision entry means fetch
  again or fail. Callers merging or approving must use a decision op or
  a fresh fetch, and must check `envelope.stale` before acting on
  anything else.
- Stale is served only when fetching is impossible or failed in a
  transient way: during a rate-limit cooldown, on a 429/secondary-limit
  response, on a 5xx response, or when `fetch` raises.
- Stale is **never** served on 401, 403, 404 or 422, or any other
  non-5xx error. A 401, 403 or 404 also evicts any entry for the key:
  revoked or vanished access must not keep serving private data.
- Errors are never stored as values (no negative caching). A failed
  fetch leaves nothing behind, so the next call fetches again; a cached
  404 can never hide a just-created PR. An empty list or search result
  is a success value and caches normally.
- A fresh (unexpired) hit is served even during a rate-limit cooldown;
  only fetching is forbidden.

## 429 cooldown

All agents share one GitHub account, so a rate limit is a hard stop,
not a hint. When `fetch` returns 429 — or a 403 that is a secondary
rate limit (a `retry-after` header is present, or
`x-ratelimit-remaining` is 0) — the cache records a cooldown for that
auth scope and:

- never retries inside the cache; `fetch` is called exactly once;
- serves a stale entry if the op class allows it and one is inside its
  max-stale window, otherwise raises `RateLimited` with `retry_at`;
- while the cooldown lasts, does not call `fetch` at all for that auth
  scope — for any op, not just the one that was limited. Calls either
  get a fresh hit, an eligible stale entry, or `RateLimited`.

The cooldown ends at the latest of the `retry-after` header (seconds or
an HTTP date) and `x-ratelimit-reset`; if neither is usable it defaults
to 60 seconds, and it is capped at 3600 seconds however large the
headers claim. A later, shorter limit never shortens an existing
cooldown. A plain 403 (no `retry-after`, quota remaining) is not a rate
limit: it raises `FetchFailed`, evicts the entry, and sets no cooldown.

## Auth isolation

Cache keys are SHA-256 hashes of the op, canonicalised args, repo
scope, agent, trust level and an auth-scope hash, so entries cannot
leak across accounts, agents, trust levels or repos: the same op and
args under a different account, agent, trust or repo is a different key
and a miss. `repo_scope`, `agent` and `trust` must be non-empty strings
(there is no anonymous agent); surrounding whitespace is stripped.

`auth_hash` must come from `auth_scope_hash(identity)`, where
`identity` is an account identity such as a login — **never a token**.
`auth_scope_hash` refuses empty input, input containing whitespace or
control characters, and token-shaped input (known GitHub token
prefixes such as `ghp_` or `github_pat_`, or a long all-hex string), so
a credential can never become a key ingredient, land in a snapshot, or
be logged via a key. The identity is hashed exactly as given, so
callers must normalise it themselves (for example, always use the same
login casing); two spellings of one account are two scopes — a wasted
miss, never a leak.

Cooldowns are likewise scoped by auth hash: one account's rate limit
does not block another account's calls.

## Opt-out

Pass `opt_out=True`, or pass request `headers` carrying a whole-token
`Cache-Control: no-store`, `no-cache` or `max-age=0` directive, or an
`x-megacook-cache` header of `bypass`/`no`/`off`/`0`/`false`/
`no-store`/`no-cache` (lookalikes such as `x-no-cache` do not opt
out). Opting out bypasses the cache in both directions: no entry is
served, the fetched value is not stored, and no stale copy is served if
the fetch fails.

Opt-out does **not** bypass a rate-limit cooldown. During a cooldown an
opt-out call raises `RateLimited` without fetching: opting out of the
cache is not permission to burn the shared account's budget. If the
opt-out fetch itself returns 429, the cooldown is recorded as usual.
Note that a successful opt-out fetch does not evict or refresh any
existing entry for the key; use `invalidate()` for that.

If the cache's clock is broken (raises, or returns a non-finite or
non-numeric value), it can neither serve nor store: calls fetch and
return uncached, with `fetched_at` reported as `0.0`. The one exception
is a recorded cooldown, which cannot be shown to have expired with a
broken clock, so calls for that auth scope raise `RateLimited(None)`
instead of fetching.

## What it never does

- Never does network I/O, and never injects results into router
  messages. The caller's `fetch` is the only read that happens.
- Never caches a send tool, a mutating op, or any op absent from the
  allowlist table; never silently passes an uncacheable call through.
- Never retries a rate-limited request, and never calls `fetch` during
  a cooldown for that auth scope.
- Never serves stale data unflagged, past its max-stale cap, for
  decision/immutable ops, or on 401/403/404/422.
- Never stores errors, partial pagination, oversized or non-JSON
  values.
- Never lets an entry cross accounts, agents, trust levels or repo
  scopes, and never puts a token in a key or a snapshot.
- Never satisfies a safety check: nothing in this cache can stand in
  for the kill switch, the £0 wall, sendguard, leases or the yes-gate.
  Those checks must never read from this cache.
- Never persists anything to disk (in this slice), and never claims
  cross-process or cross-agent protection it does not have.
