"""Hostile-review proof tests (cycle0545 lane F: H1-H4, M1, M5).

Each test fails against slice-1 ``a89c23a`` and passes after hardening.
Signature is computed here with stdlib hmac over canonical JSON so the
tests do not depend on a helper that only exists after the fix.
"""
import hashlib
import hmac
import json
import os

import pytest

from megacook.claim_check import ClaimCheckError, check_claims, exit_code, main

NOW = 1_767_320_000
SHA = "a" * 40
SHA2 = "b" * 40
KEY = b"test-evidence-key-0123456789abcdef"
REPO_ID = "woozyrabbit123/megacook"
SNAP = "snap-2026-001"


def sign(ev, key=KEY):
    body = {k: v for k, v in ev.items() if k != "signature"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True, allow_nan=False).encode()
    ev["signature"] = hmac.new(key, canonical, hashlib.sha256).hexdigest()
    return ev


def section(**kw):
    base = {"complete": True, "collected_at": NOW - 300,
            "snapshot_id": SNAP, "repo_id": REPO_ID}
    base.update(kw)
    return base


def evidence():
    return sign({
        "schema": "megacook.evidence/2",
        "generated_at": NOW - 300,
        "repo_id": REPO_ID,
        "collector": "collector-1",
        "snapshot_id": SNAP,
        "repo": section(
            main_sha=SHA, history_stable_since=NOW - 86400,
            commits_on_main=[{"sha": SHA2, "landed_at": NOW - 7200},
                             {"sha": SHA, "landed_at": NOW - 3600}]),
        "prs": section(
            covers_since=NOW - 86400,
            entries={"470": {"state": "merged", "head_sha": SHA2,
                             "merged_sha": SHA,
                             "state_since": NOW - 3600}}),
        "tests": section(sha=SHA, passed=4210, failed=0,
                         finished_at=NOW - 400),
    })


def claim(**kw):
    base = {"schema": "megacook.claim/1", "claim_id": "c-1",
            "agent": "milk", "ts": NOW - 600, "kind": "pr_state",
            "pr": 470, "asserted": "merged"}
    base.update(kw)
    return base


def check(claims, ev, **kw):
    kw.setdefault("now", NOW)
    kw.setdefault("evidence_key", KEY)
    return check_claims(claims, ev, **kw)


def verdicts(report):
    return {r["claim_id"]: (r["verdict"], tuple(r["findings"]))
            for r in report["results"]}


def test_baseline_verified_and_report_provenance():
    report = check([claim()], evidence())
    assert verdicts(report)["c-1"] == ("verified", ())
    assert report["evidence_authenticated"] is True
    assert report["repo_id"] == REPO_ID
    assert report["snapshot_id"] == SNAP
    assert report["collector"] == "collector-1"
    assert report["checked_at"] == NOW
    assert len(report["evidence_sha256"]) == 64


# --- H1: unauthenticated / forged evidence never verdicts ----------------

def test_no_key_or_wrong_key_or_tampered_never_verdicts():
    for kw in ({"evidence_key": None},
               {"evidence_key": b"wrong-key-0123456789abcdef00"}):
        report = check([claim()], evidence(), **kw)
        assert verdicts(report)["c-1"] == (
            "unverifiable", ("unauthenticated_evidence",))
        assert exit_code(report) == 20
    ev = evidence()
    ev["prs"]["entries"]["470"]["state"] = "open"  # tamper after signing
    report = check([claim()], ev)
    assert verdicts(report)["c-1"][0] == "unverifiable"
    assert "unauthenticated_evidence" in verdicts(report)["c-1"][1]
    ev = evidence()
    del ev["signature"]
    assert verdicts(check([claim()], ev))["c-1"][0] == "unverifiable"
    # Old slice-1 schema is refused outright.
    ev = evidence()
    ev["schema"] = "megacook.evidence/1"
    sign(ev)
    assert verdicts(check([claim()], ev))["c-1"] == (
        "unverifiable", ("malformed_evidence",))


def test_max_evidence_age_cannot_be_widened_to_a_day():
    with pytest.raises(ClaimCheckError):
        check([claim()], evidence(), max_evidence_age=86400)


# --- H2: as-of-time semantics ---------------------------------------------

def test_claim_before_state_change_neither_acquits_nor_convicts():
    # "merged" claimed before the merge happened: not verified.
    early = claim(ts=NOW - 7200)
    assert verdicts(check([early], evidence()))["c-1"] == (
        "unverifiable", ("claim_before_evidence",))
    # "open" true when made, merged since: not contradicted.
    early_open = claim(ts=NOW - 7200, asserted="open")
    assert verdicts(check([early_open], evidence()))["c-1"] == (
        "unverifiable", ("claim_before_evidence",))
    # After the state began, the same claims do verdict.
    assert verdicts(check([claim(asserted="open")], evidence()))["c-1"] == (
        "contradicted", ("state_mismatch",))


def test_commit_landed_after_claim_not_verified():
    c = claim(kind="commit_on_main", sha=SHA)
    del c["pr"], c["asserted"]
    c["ts"] = NOW - 7200  # SHA landed at NOW-3600
    assert verdicts(check([c], evidence()))["c-1"] == (
        "unverifiable", ("claim_before_evidence",))
    c["ts"] = NOW - 600
    assert verdicts(check([c], evidence()))["c-1"] == ("verified", ())


def test_tests_claim_before_run_finished_unverifiable():
    c = claim(kind="tests_pass", sha=SHA, passed=4210, failed=0,
              ts=NOW - 1000)  # run finished NOW-400
    del c["pr"], c["asserted"]
    assert verdicts(check([c], evidence()))["c-1"] == (
        "unverifiable", ("claim_before_evidence",))


def test_future_and_ancient_claims_unverifiable():
    future = claim(ts=NOW + 301)
    assert verdicts(check([future], evidence()))["c-1"] == (
        "unverifiable", ("claim_from_future",))
    ancient = claim(ts=NOW - 30 * 86400)
    assert verdicts(check([ancient], evidence()))["c-1"][0] == "unverifiable"
    assert "stale_claim" in verdicts(check([ancient], evidence()))["c-1"][1]


def test_missing_subject_needs_coverage_of_claim_time():
    c = claim(pr=999)
    assert verdicts(check([c], evidence()))["c-1"] == (
        "contradicted", ("missing_subject",))
    ev = evidence()
    ev["prs"]["covers_since"] = NOW - 60  # does not cover claim ts
    sign(ev)
    assert verdicts(check([c], ev))["c-1"] == (
        "unverifiable", ("incomplete_snapshot",))
    c2 = claim(kind="commit_on_main", sha="c" * 40)
    del c2["pr"], c2["asserted"]
    ev = evidence()
    ev["repo"]["history_stable_since"] = NOW - 60
    sign(ev)
    assert verdicts(check([c2], ev))["c-1"] == (
        "unverifiable", ("incomplete_snapshot",))


# --- H3: per-section freshness and binding --------------------------------

def test_stale_section_in_fresh_envelope_is_stale():
    ev = evidence()
    ev["prs"]["collected_at"] = NOW - 5401
    sign(ev)
    assert verdicts(check([claim()], ev))["c-1"] == (
        "unverifiable", ("stale_evidence",))


def test_ancient_test_run_repackaged_is_stale():
    c = claim(kind="tests_pass", sha=SHA, passed=4210, failed=0)
    del c["pr"], c["asserted"]
    ev = evidence()
    ev["tests"]["finished_at"] = NOW - 86400
    sign(ev)
    assert verdicts(check([c], ev))["c-1"] == (
        "unverifiable", ("stale_evidence",))


def test_franken_sections_mismatched_binding_malformed():
    for mutate in (
            lambda e: e["prs"].update(snapshot_id="snap-other"),
            lambda e: e["prs"].update(repo_id="other/repo"),
            lambda e: e["repo"].update(snapshot_id="snap-other"),
            lambda e: e["tests"].update(repo_id="other/repo"),
            lambda e: e["prs"].pop("collected_at"),
            lambda e: e["prs"].update(collected_at=NOW + 10000)):
        ev = evidence()
        mutate(ev)
        sign(ev)
        assert verdicts(check([claim()], ev))["c-1"][0] == "unverifiable", mutate


# --- H4: suppression resistance --------------------------------------------

def test_contradicted_plus_junk_exit_is_distinct_not_masked():
    junk = {"schema": "megacook.claim/1", "claim_id": "c-9",
            "agent": "milk", "ts": NOW - 600, "kind": "nope"}
    report = check([claim(asserted="open"), junk], evidence())
    assert report["counts"]["contradicted"] == 1
    assert report["counts"]["unverifiable"] == 1
    assert exit_code(report) == 30  # neither 10 nor 20: both facts visible
    assert exit_code({"counts": {"total": 2, "verified": 0,
                                  "contradicted": 1, "unverifiable": 1},
                      "findings": []}) == 30
    assert exit_code({"garbage": True}) == 20  # forged report fails closed


def test_duplicate_id_scoped_by_agent_and_valid_rows_only():
    other_agent = claim(agent="cookie")  # same claim_id, different agent
    report = check([claim(), other_agent], evidence())
    assert [r["verdict"] for r in report["results"]] == [
        "verified", "verified"]
    # A malformed row carrying a victim's id+agent does not poison it.
    poison = claim(kind="pr_state", pr="not-an-int")
    report = check([claim(asserted="open"), poison], evidence())
    by_verdict = sorted(r["verdict"] for r in report["results"])
    assert by_verdict == ["contradicted", "unverifiable"]
    # Two valid rows, same agent+id: still poisoned (ambiguous).
    report = check([claim(), claim()], evidence())
    assert all(r["verdict"] == "unverifiable"
               and "duplicate_claim_id" in r["findings"]
               for r in report["results"])


def test_malformed_evidence_file_keeps_claim_rows(tmp_path, capsys):
    cp = tmp_path / "claims.jsonl"
    cp.write_text(json.dumps(claim()) + "\n")
    ep = tmp_path / "evidence.json"
    ep.write_text("{not json")
    kp = tmp_path / "key"
    kp.write_bytes(KEY + b"\n")
    os.chmod(kp, 0o600)
    rc = main(["--claims", str(cp), "--evidence", str(ep), "--json",
               "--now", str(NOW), "--allow-replay",
               "--evidence-key-file", str(kp)])
    assert rc == 20
    out = json.loads(capsys.readouterr().out)
    assert out["counts"]["total"] == 1
    assert out["results"][0]["verdict"] == "unverifiable"


def test_cli_now_replay_requires_explicit_flag(tmp_path, capsys):
    cp = tmp_path / "claims.jsonl"
    cp.write_text(json.dumps(claim()) + "\n")
    ep = tmp_path / "evidence.json"
    ep.write_text(json.dumps(evidence()))
    kp = tmp_path / "key"
    kp.write_bytes(KEY + b"\n")
    os.chmod(kp, 0o600)
    # --now far from wall clock without --allow-replay: refused.
    rc = main(["--claims", str(cp), "--evidence", str(ep), "--json",
               "--now", str(NOW), "--evidence-key-file", str(kp)])
    assert rc == 20
    capsys.readouterr()
    rc = main(["--claims", str(cp), "--evidence", str(ep), "--json",
               "--now", str(NOW), "--allow-replay",
               "--evidence-key-file", str(kp)])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["replay"] is True
    assert out["checked_at"] == NOW


def test_cli_world_writable_or_hardlinked_input_refused(tmp_path):
    cp = tmp_path / "claims.jsonl"
    cp.write_text(json.dumps(claim()) + "\n")
    ep = tmp_path / "evidence.json"
    ep.write_text(json.dumps(evidence()))
    os.chmod(ep, 0o666)
    rc = main(["--claims", str(cp), "--evidence", str(ep),
               "--now", str(NOW), "--allow-replay"])
    assert rc == 20
    os.chmod(ep, 0o644)
    link = tmp_path / "hardlink.json"
    os.link(ep, link)
    rc = main(["--claims", str(cp), "--evidence", str(ep),
               "--now", str(NOW), "--allow-replay"])
    assert rc == 20


# --- M1: trailing newline in identifiers -----------------------------------

def test_trailing_newline_identifiers_rejected():
    for mutate in (lambda c: c.update(claim_id="c-1\n"),
                   lambda c: c.update(agent="milk\n")):
        c = claim()
        mutate(c)
        report = check([c], evidence())
        assert report["results"][0]["verdict"] == "unverifiable"
        assert "malformed_claim" in report["results"][0]["findings"]
    c = claim(kind="commit_on_main", sha=SHA + "\n")
    del c["pr"], c["asserted"]
    report = check([c], evidence())
    assert "malformed_claim" in report["results"][0]["findings"]
    # Evidence PR key with newline: malformed, never last-wins.
    ev = evidence()
    ev["prs"]["entries"]["470\n"] = {"state": "open",
                                     "state_since": NOW - 3600}
    sign(ev)
    assert verdicts(check([claim()], ev))["c-1"] == (
        "unverifiable", ("malformed_evidence",))
    # Sha with newline inside evidence commits: malformed.
    ev = evidence()
    ev["repo"]["commits_on_main"].append(
        {"sha": SHA + "\n", "landed_at": NOW - 60})
    sign(ev)
    c2 = claim(kind="commit_on_main", sha=SHA)
    del c2["pr"], c2["asserted"]
    assert verdicts(check([c2], ev))["c-1"] == (
        "unverifiable", ("malformed_evidence",))


# --- M5: library API never raises on malformed shapes ----------------------

def test_api_non_string_keys_and_hostile_shapes_never_raise():
    ev = evidence()
    ev["prs"]["entries"] = {470: {"state": "merged",
                                  "state_since": NOW - 3600}}
    sign(ev)
    assert verdicts(check([claim()], ev))["c-1"][0] == "unverifiable"
    ev = evidence()
    ev["prs"] = {470: {}, "complete": True}
    assert verdicts(check([claim()], ev))["c-1"][0] == "unverifiable"
    for bad_claim in ({"claim_id": ["x"]}, {"kind": ["pr_state"]},
                      claim(asserted=["merged"]), None, 42, "x" * 100000):
        report = check([bad_claim], evidence())
        assert report["results"][0]["verdict"] == "unverifiable"
    for bad_ev in ({"prs": {1: 2}}, [], "x", 42,
                   dict(evidence(), generated_at=float("nan"))):
        report = check([claim()], bad_ev)
        assert report["results"][0]["verdict"] == "unverifiable"
