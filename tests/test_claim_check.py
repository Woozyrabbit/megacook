"""Proof-gate tests for megacook.claim_check (Tier 2 verifier slice 1)."""
import copy
import hashlib
import hmac
import json
import os
import subprocess
import sys

import pytest

from megacook.claim_check import (
    ClaimCheckError,
    exit_code,
    load_claims,
    load_evidence,
    main,
)
from megacook.claim_check import check_claims as _check_claims_raw

KEY = b"test-evidence-key-0123456789abcdef"
REPO_ID = "woozyrabbit123/megacook"
SNAP = "snap-2026-001"


def sign(ev):
    body = {k: v for k, v in ev.items() if k != "signature"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=True, allow_nan=False).encode()
    ev["signature"] = hmac.new(KEY, canonical, hashlib.sha256).hexdigest()
    return ev


def check_claims(claims, evidence, **kw):
    # Mutated fixtures are re-signed, as the collector would sign the
    # snapshot it actually produced; unsigned/tampered cases live in
    # test_claim_check_hostile.py.
    if isinstance(evidence, dict) \
            and evidence.get("schema") == "megacook.evidence/2":
        sign(evidence)
    kw.setdefault("evidence_key", KEY)
    return _check_claims_raw(claims, evidence, **kw)

NOW = 1_767_320_000
SHA = "a" * 40
SHA2 = "b" * 40
SECRET = "sk-planted-secret-value-1234567890"


def claims():
    return [
        {"schema": "megacook.claim/1", "claim_id": "c-1", "agent": "milk",
         "ts": NOW - 600, "kind": "pr_state", "pr": 470, "asserted": "merged"},
        {"schema": "megacook.claim/1", "claim_id": "c-2", "agent": "milk",
         "ts": NOW - 600, "kind": "commit_on_main", "sha": SHA},
        {"schema": "megacook.claim/1", "claim_id": "c-3", "agent": "milk",
         "ts": NOW - 600, "kind": "tests_pass", "sha": SHA,
         "passed": 4210, "failed": 0},
    ]


def _section(**kw):
    base = {"complete": True, "collected_at": NOW - 300,
            "snapshot_id": SNAP, "repo_id": REPO_ID}
    base.update(kw)
    return base


def evidence():
    return sign({
        "schema": "megacook.evidence/2",
        "generated_at": NOW - 300,
        "repo_id": REPO_ID, "collector": "collector-1",
        "snapshot_id": SNAP,
        "repo": _section(
            main_sha=SHA, history_stable_since=NOW - 86400,
            commits_on_main=[{"sha": SHA2, "landed_at": NOW - 7200},
                             {"sha": SHA, "landed_at": NOW - 3600}]),
        "prs": _section(
            covers_since=NOW - 86400,
            entries={"470": {"state": "merged", "head_sha": SHA2,
                             "merged_sha": SHA,
                             "state_since": NOW - 3600}}),
        "tests": _section(sha=SHA, passed=4210, failed=0,
                          finished_at=NOW - 400),
    })


def verdicts(report):
    return {r["claim_id"]: (r["verdict"], tuple(r["findings"]))
            for r in report["results"]}


def test_all_verified_exit_0():
    report = check_claims(claims(), evidence(), now=NOW)
    assert verdicts(report) == {
        "c-1": ("verified", ()), "c-2": ("verified", ()),
        "c-3": ("verified", ())}
    assert report["counts"] == {"total": 3, "verified": 3,
                                 "contradicted": 0, "unverifiable": 0}
    assert exit_code(report) == 0


@pytest.mark.parametrize("mutate", [
    lambda e: e["prs"]["entries"]["470"].update(state="open"),
    lambda e: e["tests"].update(failed=3),
    lambda e: e["tests"].update(passed=4209),
    lambda e: e["repo"].update(commits_on_main=[{"sha": SHA2, "landed_at": NOW - 7200}]),
])
def test_contradicted_exit_10(mutate):
    ev = evidence()
    mutate(ev)
    # Keep main_sha consistent when the commit list changes.
    if SHA not in [c["sha"] for c in ev["repo"]["commits_on_main"]]:
        ev["repo"]["main_sha"] = SHA2
    report = check_claims(claims(), ev, now=NOW)
    assert "contradicted" in [v for v, _ in verdicts(report).values()]
    assert exit_code(report) == 10


def test_tests_pass_claim_with_failures_is_contradicted():
    c = claims()[2:]
    c[0]["failed"] = 3
    ev = evidence()
    ev["tests"]["failed"] = 3
    report = check_claims(c, ev, now=NOW)
    assert verdicts(report)["c-3"][0] == "contradicted"


def test_zero_passed_run_verifies_nothing():
    c = claims()[2:]
    c[0]["passed"] = 0
    ev = evidence()
    ev["tests"]["passed"] = 0
    report = check_claims(c, ev, now=NOW)
    assert verdicts(report)["c-3"] == ("unverifiable",
                                       ("incomplete_snapshot",))


def test_stale_evidence_neither_acquits_nor_convicts():
    ev = evidence()
    ev["generated_at"] = NOW - 5401
    ev["prs"]["entries"]["470"]["state"] = "open"  # would contradict
    report = check_claims(claims(), ev, now=NOW)
    assert all(v == ("unverifiable", ("stale_evidence",))
               for v in verdicts(report).values())
    assert exit_code(report) == 20


def test_future_evidence_unverifiable():
    ev = evidence()
    ev["generated_at"] = NOW + 301
    report = check_claims(claims(), ev, now=NOW)
    assert all(v == ("unverifiable", ("evidence_from_future",))
               for v in verdicts(report).values())


@pytest.mark.parametrize("section", ["repo", "prs", "tests"])
def test_incomplete_section_never_verdicts(section):
    ev = evidence()
    del ev[section]["complete"]
    report = check_claims(claims(), ev, now=NOW)
    unverifiable = [v for v in verdicts(report).values()
                    if v[0] == "unverifiable"]
    assert len(unverifiable) == 1
    assert unverifiable[0][1] == ("incomplete_snapshot",)
    assert exit_code(report) == 20


def test_missing_subject_complete_vs_incomplete():
    c = claims()[:1]
    c[0]["pr"] = 999
    report = check_claims(c, evidence(), now=NOW)
    assert verdicts(report)["c-1"] == ("contradicted", ("missing_subject",))
    ev = evidence()
    ev["prs"]["complete"] = False
    report = check_claims(c, ev, now=NOW)
    assert verdicts(report)["c-1"] == ("unverifiable",
                                       ("incomplete_snapshot",))


def test_tests_sha_mismatch_unverifiable():
    ev = evidence()
    ev["tests"]["sha"] = SHA2
    report = check_claims(claims()[2:], ev, now=NOW)
    assert verdicts(report)["c-3"] == ("unverifiable", ("sha_mismatch",))


def test_claim_after_evidence_unverifiable():
    c = claims()[:1]
    c[0]["ts"] = NOW - 300 + 301
    report = check_claims(c, evidence(), now=NOW)
    assert verdicts(report)["c-1"] == ("unverifiable",
                                       ("claim_after_evidence",))


@pytest.mark.parametrize("mutate,code", [
    (lambda c: c.update(note=SECRET), "malformed_claim"),
    (lambda c: c.update(passed=True), "malformed_claim"),
    (lambda c: c.update(passed=-1), "malformed_claim"),
    (lambda c: c.update(sha="abc123"), "malformed_claim"),
    (lambda c: c.update(sha="z" * 40), "malformed_claim"),
    (lambda c: c.update(kind="pr_is_good"), "unknown_kind"),
    (lambda c: c.update(schema="other/1"), "malformed_claim"),
    (lambda c: c.update(ts=True), "malformed_claim"),
])
def test_malformed_claims_fail_closed(mutate, code):
    c = claims()[2:]
    mutate(c[0])
    report = check_claims(c, evidence(), now=NOW)
    assert report["results"][0]["verdict"] == "unverifiable"
    assert code in report["results"][0]["findings"]
    assert exit_code(report) == 20
    assert SECRET not in json.dumps(report)


def test_duplicate_claim_id_poisons_both():
    c = claims()[:2]
    c[1]["claim_id"] = "c-1"
    report = check_claims(c, evidence(), now=NOW)
    assert all(r["verdict"] == "unverifiable"
               and "duplicate_claim_id" in r["findings"]
               for r in report["results"])
    assert exit_code(report) == 20


def test_no_claims_and_malformed_evidence_fail_closed():
    report = check_claims([], evidence(), now=NOW)
    assert report["findings"] == ["no_claims"]
    assert exit_code(report) == 20
    for bad in (None, {}, {"schema": "x"}, dict(evidence(), extra=SECRET)):
        report = check_claims(claims(), bad, now=NOW)
        assert all(r["verdict"] == "unverifiable"
                   for r in report["results"])
        assert SECRET not in json.dumps(report)
        assert exit_code(report) == 20


def test_determinism_and_sorting():
    a = check_claims(claims(), evidence(), now=NOW)
    b = check_claims(list(reversed(claims())), evidence(), now=NOW)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert [r["claim_id"] for r in a["results"]] == ["c-1", "c-2", "c-3"]


def test_bad_now_or_age_rejected():
    with pytest.raises(ClaimCheckError):
        check_claims(claims(), evidence(), now=True)
    with pytest.raises(ClaimCheckError):
        check_claims(claims(), evidence(), now=NOW, max_evidence_age=-1)


def _write(tmp_path, claims_obj, evidence_obj):
    cp = tmp_path / "claims.jsonl"
    ep = tmp_path / "evidence.json"
    if isinstance(claims_obj, str):
        cp.write_text(claims_obj)
    else:
        cp.write_text("".join(json.dumps(c) + "\n" for c in claims_obj))
    if isinstance(evidence_obj, dict):
        sign(evidence_obj)
    ep.write_text(evidence_obj if isinstance(evidence_obj, str)
                  else json.dumps(evidence_obj))
    kp = tmp_path / "key"
    kp.write_bytes(KEY + b"\n")
    os.chmod(kp, 0o600)
    return str(cp), str(ep), str(kp)


def test_cli_json_and_exit_codes(tmp_path, capsys):
    cp, ep, kp = _write(tmp_path, claims(), evidence())
    assert main(["--claims", cp, "--evidence", ep, "--json",
                 "--now", str(NOW), "--allow-replay",
                 "--evidence-key-file", kp]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["counts"]["verified"] == 3
    ev = evidence()
    ev["prs"]["entries"]["470"]["state"] = "open"
    cp, ep, kp = _write(tmp_path, claims(), ev)
    assert main(["--claims", cp, "--evidence", ep,
                 "--now", str(NOW), "--allow-replay",
                 "--evidence-key-file", kp]) == 10
    assert "c-1 contradicted" in capsys.readouterr().out


def test_cli_malformed_no_echo(tmp_path, capsys):
    cp, ep, kp = _write(tmp_path, '{"note": "%s"}\n' % SECRET, evidence())
    assert main(["--claims", cp, "--evidence", ep, "--json",
                 "--now", str(NOW), "--allow-replay",
                 "--evidence-key-file", kp]) == 20
    out = capsys.readouterr().out
    assert SECRET not in out
    cp, ep, kp = _write(tmp_path, "not json\n", evidence())
    assert main(["--claims", cp, "--evidence", ep,
                 "--now", str(NOW), "--allow-replay",
                 "--evidence-key-file", kp]) == 20
    assert SECRET not in capsys.readouterr().out
    # Duplicate JSON keys are malformed, never last-wins.
    cp, ep, kp = _write(tmp_path, claims(),
                    '{"schema":"megacook.evidence/1","schema":"x"}')
    assert main(["--claims", cp, "--evidence", ep,
                 "--now", str(NOW), "--allow-replay",
                 "--evidence-key-file", kp]) == 20


def test_bounded_and_hostile_files(tmp_path):
    cp, ep, kp = _write(tmp_path, claims(), evidence())
    link = tmp_path / "link.json"
    link.symlink_to(ep)
    with pytest.raises(ClaimCheckError):
        load_evidence(str(link))
    fifo = tmp_path / "fifo.jsonl"
    os.mkfifo(fifo)
    with pytest.raises(ClaimCheckError):
        load_claims(str(fifo))
    big = tmp_path / "big.jsonl"
    big.write_text("x" * (2 * 1024 * 1024))
    with pytest.raises(ClaimCheckError):
        load_claims(str(big))
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 200 + "]" * 200)
    with pytest.raises(ClaimCheckError):
        load_evidence(str(deep))
    assert load_claims(cp)[0]["claim_id"] == "c-1"
    assert load_evidence(ep)["generated_at"] == NOW - 300


def test_module_cli_subprocess(tmp_path):
    cp, ep, kp = _write(tmp_path, claims(), evidence())
    proc = subprocess.run(
        [sys.executable, "-m", "megacook.claim_check", "--claims", cp,
         "--evidence", ep, "--now", str(NOW), "--allow-replay",
         "--evidence-key-file", kp],
        capture_output=True, text=True, timeout=30,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert proc.returncode == 0
    assert "verified=3" in proc.stdout
    assert copy.deepcopy(claims())  # fixtures stay independent
