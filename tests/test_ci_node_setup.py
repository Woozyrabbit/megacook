"""Proof test (Cookie): CI must install pinned Node and run JS tests.

Fails on main before the ci-node change: ci.yml had no setup-node step
(JS tests silently skipped) and no eval-js job. Passes with the change.
Text-level assertions (no PyYAML dependency), fail closed on absence.
"""
import re
from pathlib import Path

CI = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
NODE_VERSION = "24.22.1"


def _ci_text():
    assert CI.is_file(), "ci.yml missing"
    return CI.read_text(encoding="utf-8")


def _job_block(text, job):
    m = re.search(rf"^  {re.escape(job)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
                  text, re.M | re.S)
    assert m, f"job {job!r} missing from ci.yml"
    return m.group(1)


def test_setup_node_sha_pinned_everywhere():
    uses = re.findall(r"uses:\s*actions/setup-node@(\S+)", _ci_text())
    assert uses, "no actions/setup-node step in ci.yml"
    for ref in uses:
        assert re.fullmatch(r"[0-9a-f]{40}", ref), \
            f"setup-node not SHA-pinned: {ref}"


def test_node_version_exactly_pinned():
    versions = re.findall(r"node-version:\s*'?([^'\s]+)'?", _ci_text())
    assert versions, "no node-version pinned in ci.yml"
    assert all(v == NODE_VERSION for v in versions), versions
    # Both the python test job and eval-js install node.
    assert len(versions) >= 2, versions


def test_python_test_job_installs_node():
    block = _job_block(_ci_text(), "test")
    assert "actions/setup-node@" in block
    assert f"node-version: '{NODE_VERSION}'" in block


def test_eval_js_job_present_fail_closed():
    block = _job_block(_ci_text(), "eval-js")
    assert "actions/setup-node@" in block
    assert f"node-version: '{NODE_VERSION}'" in block
    assert "npm test" in block
    assert "eval/fixtures/habit-lib" in block
    assert "eval/selftest.py" in block
    # Fail closed: failures must fail the job, never be masked.
    code = "\n".join(l for l in block.splitlines()
                     if not l.lstrip().startswith("#"))
    assert "continue-on-error" not in code
    assert "|| true" not in code
