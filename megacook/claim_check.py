"""Tier 2 verifier checker: structured claims vs an evidence snapshot.

Agents assert things like "PR merged", "commit is on main" and "tests pass
(N passed)". This module is the deterministic comparison: no LLM judge, no
free-text parsing, no network, no GitHub, no email, no writes. Both inputs
are caller-supplied; producing the evidence snapshot (collector + timer)
and delivering flags are later slices.

Hardening (cycle0545 lane F hostile review, H1-H4/M1/M5). A verdict
(``verified``/``contradicted``) now requires *all* of:

- H1 authenticated evidence: the snapshot (schema ``megacook.evidence/2``)
  carries ``repo_id``, ``collector``, ``snapshot_id`` and an HMAC-SHA256
  ``signature`` over the canonical JSON of everything else, keyed with a
  secret the checked agent must not hold (``evidence_key`` /
  ``--evidence-key-file`` / ``MEGACOOK_EVIDENCE_KEY``). No key, a wrong
  key or any tampering is ``unverifiable/unauthenticated_evidence`` --
  never a verdict. ``verified`` therefore means "consistent with a
  snapshot the key-holder signed", not "consistent with a JSON file
  someone handed us". The report records repo/collector/snapshot id,
  ``checked_at``, the age limits and the evidence digest, and CLI replay
  (``--now`` far from wall clock) is refused unless ``--allow-replay``
  is given, in which case the report is marked ``"replay": true`` so
  flag delivery can reject it. Input files that are symlinks, FIFOs,
  hardlinks (``nlink > 1``) or world-writable are refused; the key
  file must additionally be owner-only (mode & 0o077 == 0). Deployment
  must still keep the key and the evidence/claims paths unwritable by
  the checked agent -- a signature cannot help if it holds the key.
- H2 as-of-time semantics: evidence carries per-subject event times
  (PR ``state_since``, commit ``landed_at``, tests ``finished_at``) and a
  claim is only judged when that state already held at ``claim.ts``
  (5 min skew); otherwise ``unverifiable/claim_before_evidence`` -- a
  claim true when made is not convicted by a later merge, and a claim
  false when made is not acquitted by one. Absence verdicts
  (``missing_subject``) additionally require the section to cover the
  claim time (``covers_since`` / ``history_stable_since``). Claims from
  the future (``claim_from_future``) or older than ``max_claim_age``
  (default 7 days, ``stale_claim``) are unverifiable.
- H3 per-section freshness and binding: every section echoes the
  envelope ``snapshot_id``/``repo_id`` and carries ``collected_at``
  within the freshness window; spliced or rewrapped sections are
  ``malformed_evidence``/``stale_evidence``. A test run must also have
  *finished* within the window, so an ancient run repackaged in a fresh
  envelope verifies nothing.
- H4 suppression resistance: duplicate ``claim_id`` poisoning is scoped
  to (agent, claim_id) and only among otherwise-valid rows, so a
  malformed row (or another agent reusing an id) cannot suppress a
  legitimate verdict. Exit codes distinguish every combination: 0 all
  verified, 10 contradicted only, 20 unverifiable/malformed only, 30
  contradicted *and* unverifiable -- one junk row can no longer mask a
  contradiction (consumers must still scan ``results``). An unparseable
  evidence file no longer discards the claim rows: each is reported
  ``unverifiable``.
- M1 identifiers are matched with ``\\A...\\Z``: a trailing newline in a
  claim_id, agent, sha or PR key is malformed, never a lookalike or a
  last-wins overwrite. M5 the library API never raises on malformed
  claim/evidence shapes (including non-string dict keys); only invalid
  checker options or inputs beyond the documented bounds (more than
  ``MAX_CLAIM_LINES`` claims) raise :class:`ClaimCheckError`.

Claims (JSONL, one structured assertion per line)::

    {"schema":"megacook.claim/1","claim_id":"c-1042","agent":"milk",
     "ts":1767312000,"kind":"pr_state","pr":470,"asserted":"merged"}
    {"schema":"megacook.claim/1","claim_id":"c-1043","agent":"milk",
     "ts":1767312000,"kind":"commit_on_main","sha":"<40 hex>"}
    {"schema":"megacook.claim/1","claim_id":"c-1044","agent":"milk",
     "ts":1767312000,"kind":"tests_pass","sha":"<40 hex>",
     "passed":4210,"failed":0}

Evidence snapshot (one JSON object, signed by the collector)::

    {"schema":"megacook.evidence/2","generated_at":1767315600,
     "repo_id":"owner/repo","collector":"collector-1",
     "snapshot_id":"snap-1","signature":"<hmac-sha256 hex>",
     "repo":{"complete":true,"collected_at":1767315600,
             "snapshot_id":"snap-1","repo_id":"owner/repo",
             "main_sha":"<40 hex>","history_stable_since":1767229200,
             "commits_on_main":[{"sha":"<40 hex>","landed_at":1767312000}]},
     "prs":{"complete":true,"collected_at":1767315600,
            "snapshot_id":"snap-1","repo_id":"owner/repo",
            "covers_since":1767229200,
            "entries":{"470":{"state":"merged","head_sha":"<40 hex>",
                              "merged_sha":"<40 hex>",
                              "state_since":1767312000}}},
     "tests":{"complete":true,"collected_at":1767315600,
              "snapshot_id":"snap-1","repo_id":"owner/repo",
              "sha":"<40 hex>","passed":4210,"failed":0,
              "finished_at":1767315000}}

The report carries claim ids, agent labels, kinds, verdicts, finding
codes, counts and the provenance fields above only -- never asserted
values, shas, notes or any other input text. File reads are bounded
(size/line/depth caps) and refuse symlinks and non-regular files.

CLI (exit 0/10/20/30 as above)::

    python3 -m megacook.claim_check --claims claims.jsonl \
        --evidence evidence.json --evidence-key-file key \
        [--json] [--max-evidence-age 5400] [--max-claim-age 604800] \
        [--now EPOCH [--allow-replay]]

Stdout only; there is no ``--out`` and no state file.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import stat
import sys
import time

CLAIM_SCHEMA = "megacook.claim/1"
EVIDENCE_SCHEMA = "megacook.evidence/2"
REPORT_SCHEMA = "megacook.claim_check/2"

DEFAULT_MAX_EVIDENCE_AGE = 5400
# Hourly cadence + slack; a caller may not widen freshness to a day (H1).
MAX_EVIDENCE_AGE_LIMIT = 7200
DEFAULT_MAX_CLAIM_AGE = 7 * 86400
MAX_CLAIM_AGE_LIMIT = 30 * 86400
SKEW_SECONDS = 300
MIN_KEY_BYTES = 16

MAX_CLAIMS_BYTES = 1024 * 1024
MAX_EVIDENCE_BYTES = 4 * 1024 * 1024
MAX_KEY_BYTES = 4096
MAX_CLAIM_LINES = 10000
MAX_LINE_BYTES = 4096
MAX_JSON_DEPTH = 32
MAX_COMMITS = 100000
MAX_PRS = 10000
MAX_COUNT = 10 ** 9

# \A...\Z, never $: $ matches before a trailing newline (M1).
_CLAIM_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_AGENT_RE = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,63}\Z")
_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z")
_PR_KEY_RE = re.compile(r"\A[1-9][0-9]{0,9}\Z")
_REPO_ID_RE = re.compile(
    r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
_SIGNATURE_RE = re.compile(r"\A[0-9a-f]{64}\Z")

_KINDS = ("pr_state", "commit_on_main", "tests_pass")
_PR_STATES = ("open", "merged", "closed")
_COMMON_KEYS = {"schema", "claim_id", "agent", "ts", "kind"}
_KIND_KEYS = {
    "pr_state": {"pr", "asserted"},
    "commit_on_main": {"sha"},
    "tests_pass": {"sha", "passed", "failed"},
}
_SECTION_KEYS = {"complete", "collected_at", "snapshot_id", "repo_id"}


class ClaimCheckError(ValueError):
    """Raised for unreadable input files or invalid checker options.

    Messages are fixed codes only; they never echo input content or paths
    supplied inside the documents being checked.
    """


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_count(value):
    return _is_int(value) and 0 <= value <= MAX_COUNT


def _sha(value):
    """Normalised lowercase sha, or None if not exactly 40 hex chars."""
    if isinstance(value, str) and _SHA_RE.match(value):
        return value.lower()
    return None


def _safe_id(value):
    return value if isinstance(value, str) and _CLAIM_ID_RE.match(value) \
        else None


def _safe_agent(value):
    return value if isinstance(value, str) and _AGENT_RE.match(value) \
        else None


def _safe_repo_id(value):
    if isinstance(value, str) and _REPO_ID_RE.match(value) \
            and ".." not in value:
        return value
    return None


# --------------------------------------------------------------------------
# Evidence authentication (H1)
# --------------------------------------------------------------------------

def _key_bytes(key):
    """Normalise an evidence key, or None. Short/wrong-typed keys are a
    caller configuration error, not evidence to judge."""
    if key is None:
        return None
    if isinstance(key, str):
        key = key.encode("utf-8")
    if not isinstance(key, (bytes, bytearray)) \
            or len(key) < MIN_KEY_BYTES:
        raise ClaimCheckError("evidence_key too short or wrong type")
    return bytes(key)


def _canonical(evidence):
    """Canonical JSON bytes of the snapshot without its signature, or
    None if it is not JSON-serialisable (library-API hostile shapes)."""
    if not isinstance(evidence, dict):
        return None
    body = {k: v for k, v in evidence.items() if k != "signature"}
    try:
        return json.dumps(body, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True,
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        return None


def sign_evidence(evidence, key):
    """HMAC-SHA256 signature hex for a snapshot (collector side)."""
    canonical = _canonical(evidence)
    if canonical is None:
        raise ClaimCheckError("evidence not serialisable")
    return hmac.new(_key_bytes(key), canonical,
                    hashlib.sha256).hexdigest()


def _authenticated(evidence, key):
    if key is None:
        return False
    signature = evidence.get("signature") if isinstance(evidence, dict) \
        else None
    if not isinstance(signature, str) \
            or not _SIGNATURE_RE.match(signature):
        return False
    canonical = _canonical(evidence)
    if canonical is None:
        return False
    expected = hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


# --------------------------------------------------------------------------
# Claim validation
# --------------------------------------------------------------------------

def _validate_claim(raw):
    """Return (normalised claim or None, finding codes, report identity).

    Identity (claim_id/agent/kind) is only carried into the report when it
    is identifier-shaped, so a malformed row cannot smuggle text out.
    Never raises on hostile shapes (M5): membership tests are against
    tuples, and every regex is fed only strings.
    """
    identity = {"claim_id": None, "agent": None, "kind": None}
    if not isinstance(raw, dict):
        return None, ["malformed_claim"], identity
    identity["claim_id"] = _safe_id(raw.get("claim_id"))
    identity["agent"] = _safe_agent(raw.get("agent"))
    kind = raw.get("kind")
    if kind in _KINDS:
        identity["kind"] = kind
    if raw.get("schema") != CLAIM_SCHEMA or identity["claim_id"] is None \
            or identity["agent"] is None \
            or not _is_int(raw.get("ts")) or raw["ts"] < 0:
        return None, ["malformed_claim"], identity
    if kind not in _KINDS:
        if not isinstance(kind, str) or not _COMMON_KEYS <= set(raw):
            return None, ["malformed_claim"], identity
        return None, ["unknown_kind"], identity
    if set(raw) != _COMMON_KEYS | _KIND_KEYS[kind]:
        return None, ["malformed_claim"], identity
    claim = {"claim_id": identity["claim_id"], "agent": identity["agent"],
             "ts": raw["ts"], "kind": kind}
    if kind == "pr_state":
        if not _is_int(raw["pr"]) or not 1 <= raw["pr"] <= 9999999999 \
                or raw["asserted"] not in _PR_STATES:
            return None, ["malformed_claim"], identity
        claim["pr"] = raw["pr"]
        claim["asserted"] = raw["asserted"]
    elif kind == "commit_on_main":
        claim["sha"] = _sha(raw["sha"])
        if claim["sha"] is None:
            return None, ["malformed_claim"], identity
    else:  # tests_pass
        claim["sha"] = _sha(raw["sha"])
        if claim["sha"] is None or not _is_count(raw["passed"]) \
                or not _is_count(raw["failed"]):
            return None, ["malformed_claim"], identity
        claim["passed"] = raw["passed"]
        claim["failed"] = raw["failed"]
    return claim, [], identity


# --------------------------------------------------------------------------
# Evidence validation
# --------------------------------------------------------------------------

def _section_common(section, allowed_keys, envelope, now, max_age):
    """(state, collected_at) for a section's binding/freshness (H3).

    State is 'absent' / 'incomplete' / 'complete' / 'stale' / 'future' /
    'malformed'. A present section must echo the envelope snapshot/repo
    binding and carry collected_at, complete or not: an unbound section
    is Franken-evidence, reported malformed rather than incomplete.
    Freshness is only judged for complete sections (an incomplete one
    already yields no verdict).
    """
    if section is None:
        return "absent", None
    if not isinstance(section, dict) \
            or not set(section) <= allowed_keys \
            or section.get("snapshot_id") != envelope["snapshot_id"] \
            or section.get("repo_id") != envelope["repo_id"] \
            or not _is_int(section.get("collected_at")) \
            or section["collected_at"] < 0 \
            or ("complete" in section
                and not isinstance(section["complete"], bool)):
        return "malformed", None
    collected_at = section["collected_at"]
    if collected_at > envelope["generated_at"] + SKEW_SECONDS:
        return "malformed", None
    if section.get("complete") is not True:
        return "incomplete", collected_at
    if collected_at > now + SKEW_SECONDS:
        return "future", collected_at
    if now - collected_at > max_age:
        return "stale", collected_at
    return "complete", collected_at


def _repo_evidence(section, envelope, now, max_age):
    """(state, {sha: landed_at} or None, history_stable_since)."""
    state, collected_at = _section_common(
        section,
        _SECTION_KEYS | {"main_sha", "history_stable_since",
                         "commits_on_main"},
        envelope, now, max_age)
    if state != "complete":
        return state, None, None
    commits = section.get("commits_on_main")
    main_sha = _sha(section.get("main_sha"))
    stable_since = section.get("history_stable_since")
    if not isinstance(commits, list) or len(commits) > MAX_COMMITS \
            or main_sha is None or not _is_int(stable_since) \
            or not 0 <= stable_since <= collected_at + SKEW_SECONDS:
        return "malformed", None, None
    landed = {}
    for entry in commits:
        if not isinstance(entry, dict) \
                or set(entry) != {"sha", "landed_at"}:
            return "malformed", None, None
        sha = _sha(entry["sha"])
        if sha is None or sha in landed \
                or not _is_int(entry["landed_at"]) \
                or not 0 <= entry["landed_at"] \
                <= collected_at + SKEW_SECONDS:
            return "malformed", None, None
        landed[sha] = entry["landed_at"]
    if main_sha not in landed:
        return "malformed", None, None
    return "complete", landed, stable_since


def _prs_evidence(section, envelope, now, max_age):
    """(state, {pr: (state, state_since)} or None, covers_since)."""
    state, collected_at = _section_common(
        section, _SECTION_KEYS | {"covers_since", "entries"},
        envelope, now, max_age)
    entries = section.get("entries") if isinstance(section, dict) else None
    if entries is not None:
        # Structurally hostile keys are malformed even in an incomplete
        # section, so garbage is reported as garbage. Non-string keys
        # (library API, M5) must not reach the regex.
        if not isinstance(entries, dict) or len(entries) > MAX_PRS \
                or any(not isinstance(k, str) or not _PR_KEY_RE.match(k)
                       for k in entries):
            return "malformed", None, None
    if state != "complete":
        return state, None, None
    covers_since = section.get("covers_since")
    if entries is None or not _is_int(covers_since) \
            or not 0 <= covers_since <= collected_at + SKEW_SECONDS:
        return "malformed", None, None
    prs = {}
    for key, entry in entries.items():
        if not isinstance(entry, dict) \
                or not {"state", "state_since"} <= set(entry) \
                <= {"state", "state_since", "head_sha", "merged_sha"} \
                or entry.get("state") not in _PR_STATES \
                or not _is_int(entry.get("state_since")) \
                or not 0 <= entry["state_since"] \
                <= collected_at + SKEW_SECONDS:
            return "malformed", None, None
        for field in ("head_sha", "merged_sha"):
            if field in entry and entry[field] is not None \
                    and _sha(entry[field]) is None:
                return "malformed", None, None
        prs[int(key)] = (entry["state"], entry["state_since"])
    return "complete", prs, covers_since


def _tests_evidence(section, envelope, now, max_age):
    """(state, normalised tests dict or None)."""
    state, collected_at = _section_common(
        section,
        _SECTION_KEYS | {"sha", "passed", "failed", "finished_at"},
        envelope, now, max_age)
    if state != "complete":
        return state, None
    sha = _sha(section.get("sha"))
    finished_at = section.get("finished_at")
    if sha is None or not _is_count(section.get("passed")) \
            or not _is_count(section.get("failed")) \
            or not _is_int(finished_at) or finished_at < 0 \
            or finished_at > collected_at + SKEW_SECONDS:
        return "malformed", None
    if now - finished_at > max_age:
        # An ancient run repackaged in a fresh envelope is stale (H3).
        return "stale", None
    return "complete", {"sha": sha, "passed": section["passed"],
                        "failed": section["failed"],
                        "finished_at": finished_at}


def _evidence_view(evidence, now, max_age, key):
    """Validate the snapshot envelope; return a view dict or None.

    A malformed envelope (schema, generated_at, provenance ids, unknown
    top-level keys) poisons the whole run. A malformed *section* only
    blocks claims that need that section. A missing/bad signature is
    not malformed but unauthenticated: still no verdict (H1).
    """
    if not isinstance(evidence, dict) \
            or evidence.get("schema") != EVIDENCE_SCHEMA \
            or not _is_int(evidence.get("generated_at")) \
            or evidence["generated_at"] < 0 \
            or _safe_repo_id(evidence.get("repo_id")) is None \
            or _safe_id(evidence.get("collector")) is None \
            or _safe_id(evidence.get("snapshot_id")) is None \
            or not {"schema", "generated_at", "repo_id", "collector",
                    "snapshot_id"} <= set(evidence) \
            <= {"schema", "generated_at", "repo_id", "collector",
                "snapshot_id", "signature", "repo", "prs", "tests"}:
        return None
    envelope = {"generated_at": evidence["generated_at"],
                "repo_id": evidence["repo_id"],
                "collector": evidence["collector"],
                "snapshot_id": evidence["snapshot_id"]}
    # A binding mismatch in any present section means the snapshot is
    # spliced/incoherent (H3): poison the whole run, not just that
    # section's claims.
    for name in ("repo", "prs", "tests"):
        section = evidence.get(name)
        if section is not None and (
                not isinstance(section, dict)
                or section.get("snapshot_id") != envelope["snapshot_id"]
                or section.get("repo_id") != envelope["repo_id"]):
            return None
    canonical = _canonical(evidence)
    return {
        **envelope,
        "authenticated": _authenticated(evidence, key),
        "sha256": hashlib.sha256(canonical).hexdigest()
        if canonical is not None else None,
        "repo": _repo_evidence(evidence.get("repo"), envelope, now,
                               max_age),
        "prs": _prs_evidence(evidence.get("prs"), envelope, now, max_age),
        "tests": _tests_evidence(evidence.get("tests"), envelope, now,
                                 max_age),
    }


# --------------------------------------------------------------------------
# Checking
# --------------------------------------------------------------------------

def _section_block(state):
    """Finding for a non-complete section state, or None if complete."""
    return {"malformed": "malformed_evidence",
            "stale": "stale_evidence",
            "future": "evidence_from_future"}.get(
                state, None if state == "complete"
                else "incomplete_snapshot")


def _judge(claim, view):
    """(verdict, findings) for one valid claim against fresh, signed
    evidence, judged as of the claim's own timestamp (H2)."""
    ts = claim["ts"]
    kind = claim["kind"]
    if kind == "pr_state":
        state, prs, covers_since = view["prs"]
        if _section_block(state):
            return "unverifiable", [_section_block(state)]
        actual = prs.get(claim["pr"])
        if actual is None:
            if covers_since > ts + SKEW_SECONDS:
                return "unverifiable", ["incomplete_snapshot"]
            return "contradicted", ["missing_subject"]
        actual_state, state_since = actual
        if state_since > ts + SKEW_SECONDS:
            return "unverifiable", ["claim_before_evidence"]
        if actual_state == claim["asserted"]:
            return "verified", []
        return "contradicted", ["state_mismatch"]
    if kind == "commit_on_main":
        state, landed, stable_since = view["repo"]
        if _section_block(state):
            return "unverifiable", [_section_block(state)]
        landed_at = landed.get(claim["sha"])
        if landed_at is None:
            if stable_since > ts + SKEW_SECONDS:
                return "unverifiable", ["incomplete_snapshot"]
            return "contradicted", ["missing_subject"]
        if landed_at > ts + SKEW_SECONDS:
            return "unverifiable", ["claim_before_evidence"]
        return "verified", []
    # tests_pass
    state, tests = view["tests"]
    if _section_block(state):
        return "unverifiable", [_section_block(state)]
    if tests["sha"] != claim["sha"]:
        return "unverifiable", ["sha_mismatch"]
    if tests["finished_at"] > ts + SKEW_SECONDS:
        return "unverifiable", ["claim_before_evidence"]
    if tests["passed"] == 0:
        # A run in which nothing passed is not evidence tests pass,
        # however well the counts agree.
        return "unverifiable", ["incomplete_snapshot"]
    if claim["passed"] == tests["passed"] \
            and claim["failed"] == tests["failed"] \
            and tests["failed"] == 0:
        return "verified", []
    return "contradicted", ["count_mismatch"]


def check_claims(claims, evidence, *, now,
                 max_evidence_age=DEFAULT_MAX_EVIDENCE_AGE,
                 max_claim_age=DEFAULT_MAX_CLAIM_AGE,
                 evidence_key=None):
    """Check structured ``claims`` against a signed ``evidence`` snapshot.

    Pure and offline: no I/O, no writes, no clock of its own (``now`` is
    caller-supplied epoch seconds). Returns the report dict described in
    the module docstring. Malformed claims or evidence degrade to
    ``unverifiable`` rows, never raise (M5); only invalid checker
    options, a too-short ``evidence_key``, a non-list ``claims`` or more
    than ``MAX_CLAIM_LINES`` claims raise :class:`ClaimCheckError`.
    Without a valid ``evidence_key`` signature match, every row is
    ``unverifiable/unauthenticated_evidence`` (H1).
    """
    if not _is_int(now) or now < 0:
        raise ClaimCheckError("now must be non-negative epoch seconds")
    if not _is_int(max_evidence_age) \
            or not 0 <= max_evidence_age <= MAX_EVIDENCE_AGE_LIMIT:
        raise ClaimCheckError("max_evidence_age out of range")
    if not _is_int(max_claim_age) \
            or not 0 <= max_claim_age <= MAX_CLAIM_AGE_LIMIT:
        raise ClaimCheckError("max_claim_age out of range")
    if not isinstance(claims, (list, tuple)):
        raise ClaimCheckError("claims must be a list")
    if len(claims) > MAX_CLAIM_LINES:
        raise ClaimCheckError("too many claims")
    key = _key_bytes(evidence_key)

    rows = []
    for raw in claims:
        claim, findings, identity = _validate_claim(raw)
        rows.append({"claim": claim, "findings": list(findings),
                     **identity})
    # Duplicate poisoning is scoped to (agent, claim_id) among valid
    # rows only (H4): another agent's id, or a malformed row carrying a
    # victim's id, cannot suppress a legitimate verdict.
    seen = {}
    for row in rows:
        if row["claim"] is not None:
            scope = (row["agent"], row["claim_id"])
            seen[scope] = seen.get(scope, 0) + 1
    for row in rows:
        if row["claim"] is not None \
                and seen[(row["agent"], row["claim_id"])] > 1:
            row["claim"] = None
            row["findings"].append("duplicate_claim_id")

    view = _evidence_view(evidence, now, max_evidence_age, key)
    top_findings = []
    if not rows:
        top_findings.append("no_claims")

    results = []
    for row in rows:
        result = {"claim_id": row["claim_id"], "agent": row["agent"],
                  "kind": row["kind"], "verdict": "unverifiable",
                  "findings": list(row["findings"])}
        if row["claim"] is not None:
            ts = row["claim"]["ts"]
            if view is None:
                result["findings"] = ["malformed_evidence"]
            elif not view["authenticated"]:
                result["findings"] = ["unauthenticated_evidence"]
            elif view["generated_at"] > now + SKEW_SECONDS:
                result["findings"] = ["evidence_from_future"]
            elif now - view["generated_at"] > max_evidence_age:
                result["findings"] = ["stale_evidence"]
            elif ts > now + SKEW_SECONDS:
                result["findings"] = ["claim_from_future"]
            elif now - ts > max_claim_age:
                result["findings"] = ["stale_claim"]
            elif ts > view["generated_at"] + SKEW_SECONDS:
                result["findings"] = ["claim_after_evidence"]
            else:
                verdict, findings = _judge(row["claim"], view)
                result["verdict"] = verdict
                result["findings"] = findings
        results.append(result)
    results.sort(key=lambda r: (r["claim_id"] or "", r["agent"] or "",
                                r["kind"] or "", r["verdict"],
                                tuple(r["findings"])))

    counts = {"total": len(results), "verified": 0, "contradicted": 0,
              "unverifiable": 0}
    for result in results:
        counts[result["verdict"]] += 1
    return {"schema": REPORT_SCHEMA,
            "checked_at": now,
            "replay": False,
            "max_evidence_age": max_evidence_age,
            "max_claim_age": max_claim_age,
            "evidence_generated_at":
                view["generated_at"] if view is not None else None,
            "evidence_authenticated":
                bool(view and view["authenticated"]),
            "evidence_sha256": view["sha256"] if view is not None else None,
            "repo_id": view["repo_id"] if view is not None else None,
            "collector": view["collector"] if view is not None else None,
            "snapshot_id": view["snapshot_id"] if view is not None else None,
            "counts": counts,
            "findings": top_findings,
            "results": results}


def exit_code(report):
    """0 all verified; 10 contradicted only; 30 contradicted and
    unverifiable/malformed (neither masks the other, H4); else 20.
    A forged/truncated report dict fails closed at 20."""
    try:
        counts = report["counts"]
        total = counts["total"]
        verified = counts["verified"]
        contradicted = counts["contradicted"]
        unverifiable = counts["unverifiable"]
        findings = report["findings"]
        if not all(_is_int(v) and v >= 0 for v in
                   (total, verified, contradicted, unverifiable)) \
                or not isinstance(findings, list):
            return 20
    except (KeyError, TypeError, AttributeError):
        return 20
    if total and verified == total and not findings:
        return 0
    if contradicted and (unverifiable or findings):
        return 30
    if contradicted:
        return 10
    return 20


# --------------------------------------------------------------------------
# Bounded file reads
# --------------------------------------------------------------------------

def _read_bounded(path, max_bytes, private=False):
    """Read a regular file with O_NOFOLLOW and a hard size cap.

    Refuses symlinks, non-regular files, hardlinks (a second name for
    the same inode is a second writer's handle, H1), world-writable
    files, and -- for the key file -- any group/world access. Group-
    writable inputs are allowed (umask 002/007 deployments are normal);
    the signature, not the mode, is the evidence-integrity control.
    """
    try:
        # O_NONBLOCK so opening a FIFO cannot hang before the fstat
        # regular-file check below refuses it; harmless for regular files.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ClaimCheckError("unreadable_input") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes \
                or info.st_nlink > 1 or info.st_mode & 0o002 \
                or (private and info.st_mode & 0o077):
            raise ClaimCheckError("unreadable_input")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        raise ClaimCheckError("unreadable_input") from None
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise ClaimCheckError("unreadable_input")
    return data


def _check_depth(data):
    """Reject JSON nested deeper than MAX_JSON_DEPTH before parsing."""
    depth = 0
    in_string = False
    escaped = False
    for byte in data:
        char = chr(byte)
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_JSON_DEPTH:
                raise ClaimCheckError("malformed_input")
        elif char in "]}":
            depth -= 1


def _parse_json(data):
    _check_depth(data)

    def no_duplicates(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ClaimCheckError("malformed_input")
            obj[key] = value
        return obj

    def no_constants(_name):
        raise ClaimCheckError("malformed_input")

    try:
        return json.loads(data.decode("utf-8"),
                          object_pairs_hook=no_duplicates,
                          parse_constant=no_constants)
    except ClaimCheckError:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ClaimCheckError("malformed_input") from None


def load_claims(path):
    """Load claims JSONL. A non-JSON or blank line becomes a malformed
    row (``None``) rather than aborting the run, so it is reported as
    ``unverifiable/malformed_claim`` and never silently skipped; only
    unreadable/oversized files raise."""
    data = _read_bounded(path, MAX_CLAIMS_BYTES)
    if not data.strip():
        return []
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()  # single trailing newline
    if len(lines) > MAX_CLAIM_LINES:
        raise ClaimCheckError("malformed_input")
    claims = []
    for line in lines:
        if len(line) > MAX_LINE_BYTES or not line.strip():
            claims.append(None)
            continue
        try:
            claims.append(_parse_json(line))
        except ClaimCheckError:
            claims.append(None)
    return claims


def load_evidence(path):
    """Load the evidence snapshot JSON object (bounded, no symlinks)."""
    return _parse_json(_read_bounded(path, MAX_EVIDENCE_BYTES))


def _load_key_file(path):
    data = _read_bounded(path, MAX_KEY_BYTES, private=True)
    if data.endswith(b"\n"):
        data = data[:-1]
    return _key_bytes(data)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

class _Parser(argparse.ArgumentParser):
    def error(self, _message):
        # Malformed invocation fails closed with the malformed-input
        # exit code and no echo of the offending arguments.
        print("malformed_input")
        raise SystemExit(20)


def _malformed_report():
    return {"schema": REPORT_SCHEMA, "checked_at": None, "replay": False,
            "max_evidence_age": None, "max_claim_age": None,
            "evidence_generated_at": None,
            "evidence_authenticated": False, "evidence_sha256": None,
            "repo_id": None, "collector": None, "snapshot_id": None,
            "counts": {"total": 0, "verified": 0, "contradicted": 0,
                       "unverifiable": 0},
            "findings": ["malformed_input"], "results": []}


def _print_report(report, as_json):
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    for result in report["results"]:
        line = f"{result['claim_id'] or '-'} {result['verdict']}"
        if result["findings"]:
            line += " " + ",".join(result["findings"])
        print(line)
    for finding in report["findings"]:
        print(f"- unverifiable {finding}")
    counts = report["counts"]
    print(f"total={counts['total']} verified={counts['verified']} "
          f"contradicted={counts['contradicted']} "
          f"unverifiable={counts['unverifiable']}")


def main(argv=None):
    parser = _Parser(prog="megacook.claim_check", allow_abbrev=False,
                     description="Check structured claims against a "
                                 "signed evidence snapshot (offline, "
                                 "read-only).")
    parser.add_argument("--claims", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument("--evidence-key-file", default=None,
                        help="owner-only file holding the evidence HMAC "
                             "key (default: $MEGACOOK_EVIDENCE_KEY)")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--max-evidence-age", type=int,
                        default=DEFAULT_MAX_EVIDENCE_AGE)
    parser.add_argument("--max-claim-age", type=int,
                        default=DEFAULT_MAX_CLAIM_AGE)
    parser.add_argument("--now", type=int, default=None,
                        help="epoch seconds (default: current time); a "
                             "value far from wall clock is replay and "
                             "needs --allow-replay")
    parser.add_argument("--allow-replay", action="store_true",
                        help="allow --now replay; the report is marked "
                             "replay=true and must not drive flag delivery")
    args = parser.parse_args(argv)
    wall_now = int(time.time())
    now = args.now if args.now is not None else wall_now
    replay = args.now is not None \
        and abs(args.now - wall_now) > SKEW_SECONDS
    if replay and not args.allow_replay:
        _print_report(_malformed_report(), args.json)
        return 20
    try:
        claims = load_claims(args.claims)
    except ClaimCheckError:
        _print_report(_malformed_report(), args.json)
        return 20
    # An unreadable/unparseable evidence file or key must not discard
    # the claim rows (H4): every row is reported unverifiable instead.
    evidence = None
    evidence_ok = True
    try:
        evidence = load_evidence(args.evidence)
    except ClaimCheckError:
        evidence_ok = False
    key = None
    if args.evidence_key_file is not None:
        try:
            key = _load_key_file(args.evidence_key_file)
        except ClaimCheckError:
            key = None
    elif os.environ.get("MEGACOOK_EVIDENCE_KEY"):
        try:
            key = _key_bytes(os.environ["MEGACOOK_EVIDENCE_KEY"])
        except ClaimCheckError:
            key = None
    try:
        report = check_claims(claims, evidence, now=now,
                              max_evidence_age=args.max_evidence_age,
                              max_claim_age=args.max_claim_age,
                              evidence_key=key)
    except ClaimCheckError:
        _print_report(_malformed_report(), args.json)
        return 20
    if not evidence_ok and "malformed_input" not in report["findings"]:
        report["findings"].append("malformed_input")
    report["replay"] = replay
    _print_report(report, args.json)
    return exit_code(report)


if __name__ == "__main__":
    sys.exit(main())
