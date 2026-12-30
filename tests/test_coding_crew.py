"""Tests for scripts/coding_crew (sandboxed coding crew + Goal 9 scoreboard).

Run from the repo root:  env -u PYTHONPATH .venv/bin/python -m pytest -q tests/test_coding_crew.py
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

CREW = Path(__file__).resolve().parents[1] / "scripts" / "coding_crew"
sys.path.insert(0, str(CREW))

import crew_worker  # noqa: E402
import goal9_scoreboard  # noqa: E402


# --- engine_spec -----------------------------------------------------------

def test_opencode_model_gets_provider_prefix():
    cmd, env, allow, oc_auth = crew_worker.engine_spec(
        "opencode", "deepseek-v4.1-flash", "do it", "sess-1")
    assert "opencode-go/deepseek-v4.1-flash" in cmd
    assert oc_auth is True
    assert "opencode.ai:443" in allow
    # already-qualified ids are left alone
    cmd2, *_ = crew_worker.engine_spec("opencode", "opencode-go/beam-contributor", "x", "s")
    assert "opencode-go/beam-contributor" in cmd2


def test_goose_uses_go_endpoint_with_session_header(monkeypatch):
    monkeypatch.setattr(crew_worker, "read_env_file_key", lambda name: "k")
    cmd, env, allow, oc_auth = crew_worker.engine_spec(
        "goose", "deepseek-v4.1-flash", "do it", "sess-9")
    assert env["OPENAI_HOST"] == "https://opencode.ai/zen/go"
    assert env["OPENAI_CUSTOM_HEADERS"] == "x-opencode-session=sess-9"
    assert env["GOOSE_MODEL"] == "deepseek-v4.1-flash"
    assert allow == ["opencode.ai:443"] and oc_auth is False


def test_openhands_env_overrides(monkeypatch):
    monkeypatch.setattr(crew_worker, "read_env_file_key", lambda name: "k")
    cmd, env, allow, oc_auth = crew_worker.engine_spec(
        "openhands", "deepseek-v4.1-flash", "do it", "sess-7")
    assert "--headless" in cmd and "--override-with-envs" in cmd
    assert env["LLM_BASE_URL"] == "https://opencode.ai/zen/go/v1"
    assert env["LLM_MODEL"] == "openai/deepseek-v4.1-flash"
    assert env["LLM_API_KEY"] == "k"
    assert json.loads(env["OPENHANDS_EXTRA_HEADERS"]) == {"x-opencode-session": "sess-7"}
    assert allow == ["opencode.ai:443"]


# --- netbridge allowlist ----------------------------------------------------

def test_netbridge_refuses_target_not_in_allowlist():
    # AF_UNIX paths are limited to ~104 bytes, so not under pytest's long tmp_path
    d = Path(tempfile.mkdtemp(prefix="nb-", dir="/tmp"))
    sock = d / "b.sock"
    log = d / "b.log"
    p = subprocess.Popen(
        [sys.executable, str(CREW / "netbridge.py"), "--sock", str(sock),
         "--allow", "127.0.0.1:9", "--log", str(log)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.time() + 5
        while time.time() < deadline and not sock.exists():
            time.sleep(0.05)
        assert sock.exists(), "netbridge did not create its socket"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(str(sock))
        s.sendall(b'{"host": "127.0.0.1", "port": 9222}\n')
        resp = json.loads(s.recv(512).decode().splitlines()[0])
        s.close()
        assert resp == {"ok": False, "error": "not allowed"}
        assert "DENY 127.0.0.1:9222" in log.read_text(encoding="utf-8")
    finally:
        p.terminate()
        p.wait(timeout=5)
        shutil.rmtree(d, ignore_errors=True)


# --- goal9_scoreboard -------------------------------------------------------

def _row(task_id, kind, run_id, engine, passed, time_s):
    return {
        "ts": "2026-12-30T05:51:58Z", "run_id": run_id, "task_id": task_id, "kind": kind,
        "builder": f"/usr/bin/python3 crew_worker.py --engine {engine} --model m",
        "pass": passed, "pass_rate": 1.0 if passed else 0.5,
        "checks": {"passed": 3 if passed else 1, "total": 3},
        "tests": {"passed": 7 if passed else 2, "total": 7},
        "time_s": time_s, "tokens": None, "failing_checks": [] if passed else ["c2"],
        "errors": [], "builder_meta": {"engine": engine},
    }


def test_scoreboard_rows_and_rollup(tmp_path):
    tasks = tmp_path / "tasks" / "a01-demo"
    tasks.mkdir(parents=True)
    (tasks / "task.json").write_text(json.dumps(
        {"id": "a01-demo", "title": "Demo app", "kind": "app", "checks": [{}, {}, {}],
         "prompt": "Build a demo app"}))
    rows = [
        _row("a01-demo", "app", "opencode-deepseek-v4.1-flash", "opencode", True, 12.0),
        _row("a01-demo", "app", "goose-deepseek-v4.1-flash", "goose", False, 20.0),
        _row("a01-demo", "app", "openhands-deepseek-v4.1-flash", "openhands", True, 30.0),
    ]
    res = tmp_path / "rows.jsonl"
    res.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    md = tmp_path / "score.md"
    out = tmp_path / "score.jsonl"
    proc = subprocess.run(
        [sys.executable, str(CREW / "goal9_scoreboard.py"), "--tasks-dir", str(tmp_path / "tasks"),
         "--results", str(res), "--out-md", str(md), "--out-jsonl", str(out)],
        capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    text = md.read_text()
    assert "| opencode run --auto (sandboxed) | PASS | 3/3 | 7/7 | 12.0 |" in text
    assert "| goose run --no-session (sandboxed) | FAIL | 1/3 | 2/7 | 20.0 |" in text
    assert "disagree on goose" in text
    assert "**Winner:** opencode (12.0s)" in text
    assert "| opencode | 1 | 1 | 1.0 | 12.0 | 0 |" in text
    rec = json.loads(out.read_text().splitlines()[0])
    assert rec["task_id"] == "a01-demo" and rec["winner"].startswith("opencode")
    assert set(rec["arms"]) == {"opencode", "goose", "openhands"}


def test_engine_key_handles_full_builder_command():
    assert goal9_scoreboard.engine_key(
        {"run_id": "goose-deepseek-v4.1-flash",
         "builder": "/usr/bin/python3 /x/crew_worker.py --engine goose --model m"}) == "goose"
    assert goal9_scoreboard.engine_key(
        {"run_id": "whatever",
         "builder": "/usr/bin/python3 /x/crew_worker.py --engine openhands --model m"}) == "openhands"
    assert goal9_scoreboard.engine_key("opencode-deepseek-v4.1-flash") == "opencode"


@pytest.mark.parametrize("name", ["sandbox_run.py", "crew.py", "crew_worker.py",
                                  "netbridge.py", "netrelay.py", "patch_openhands.py",
                                  "goal9_scoreboard.py"])
def test_scripts_compile(name):
    src = (CREW / name).read_text(encoding="utf-8")
    compile(src, str(CREW / name), "exec")


def test_crew_cli_parses_run_subcommand():
    # regression: the subcommand parser must consume the "run" token itself
    p = subprocess.run([sys.executable, str(CREW / "crew.py"), "run", "--help"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    assert "--jobs" in p.stdout and "--parallel" in p.stdout
