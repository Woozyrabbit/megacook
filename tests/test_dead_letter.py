"""Dead-letter queue: failed opencode jobs retry up to max_retries, then park
with their failure reason; the parked list is exposed on GET /v1/status."""

import json
import threading
import tomllib
import urllib.error
import urllib.request

import pytest

from megacook.config import DEFAULT_TEMPLATE, ConfigError, validate
from megacook.opencode_workers import (
    DEFAULT_DEAD_LETTER_FILE, WorkerPool, WorkerResult, dead_letter_path, read_dead_letter,
)
from megacook.server import make_server

DISCOVERED = ["deepseek-v4.1-flash-free", "big-pickle", "flint-v1.1-free"]


class Ticker:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class ScriptedRunner:
    """Fails the first ``fail_first`` calls (None = always fails), succeeds after."""

    def __init__(self, fail_first=None, error="upstream exploded"):
        self.fail_first = fail_first
        self.error = error
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, model, prompt, workdir, **kw):
        with self.lock:
            self.calls.append(model)
            n = len(self.calls)
        if self.fail_first is None or n <= self.fail_first:
            return WorkerResult(model=model, success=False, rc=1, seconds=0.1, error=self.error)
        return WorkerResult(model=model, success=True, rc=0, seconds=0.1, text="OK",
                            tokens={"total": 5, "input": 3, "output": 2})


def make_pool(cfg, store=None, runner=None, clock=None):
    return WorkerPool(cfg, store, runner=runner or ScriptedRunner(),
                      discover=lambda b: list(DISCOVERED),
                      sleep=lambda s: None, clock=clock or Ticker())


def parked_entries(pool):
    if not pool.dead_letter_file.exists():
        return []
    return [json.loads(line) for line in pool.dead_letter_file.read_text().splitlines()
            if line.strip()]


def job_records(pool):
    path = pool.state_dir / "opencode_jobs.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_failed_job_retries_three_times_then_parks_with_reason(cfg, store):
    clock = Ticker(1000.0)
    runner = ScriptedRunner(fail_first=None)
    pool = make_pool(cfg, store, runner, clock)
    pool.enqueue({"id": "j1", "prompt": "the task"})
    assert pool.max_retries == 3

    # run 1 (initial): fails both models, re-queued as retry 1 and not due for 30s
    s = pool.run_once(desired=1)
    assert s["ran"] == 1 and s["succeeded"] == 0 and s["requeued"] == 1 and s["parked"] == 0
    assert pool.queue_depth() == 1
    assert parked_entries(pool) == []
    requeued = json.loads(pool.queue_file.read_text().splitlines()[0])
    assert requeued["_retries"] == 1 and requeued["_not_before"] == 1030.0
    assert requeued["_last_error"] == "upstream exploded"
    # the retry delay holds the job back: nothing is claimed before the clock passes it
    assert pool.run_once(desired=1)["ran"] == 0

    clock.t = 1030.0
    s = pool.run_once(desired=1)
    assert s["requeued"] == 1 and s["parked"] == 0
    requeued = json.loads(pool.queue_file.read_text().splitlines()[0])
    assert requeued["_retries"] == 2 and requeued["_not_before"] == 1090.0  # 60s backoff

    clock.t = 1090.0
    s = pool.run_once(desired=1)
    assert s["requeued"] == 1 and s["parked"] == 0
    requeued = json.loads(pool.queue_file.read_text().splitlines()[0])
    assert requeued["_retries"] == 3 and requeued["_not_before"] == 1210.0  # 120s backoff

    clock.t = 1210.0
    s = pool.run_once(desired=1)
    # the fourth failed run is not retried again: the job is parked, not dropped
    assert s["ran"] == 1 and s["succeeded"] == 0 and s["requeued"] == 0 and s["parked"] == 1
    assert pool.queue_depth() == 0
    assert len(runner.calls) == 8  # 4 runs x max_attempts=2
    entries = parked_entries(pool)
    assert len(entries) == 1
    e = entries[0]
    assert e["job_id"] == "j1" and e["retries"] == 3
    assert e["reason"] == "upstream exploded"
    assert e["failed_at"] == 1210.0
    assert len(e["attempts"]) == 2
    assert all(a["success"] is False and a["error"] == "upstream exploded" for a in e["attempts"])
    assert {a["model"] for a in e["attempts"]} <= {"opencode/" + m for m in DISCOVERED}
    assert e["job"]["prompt"] == "the task" and "_not_before" not in e["job"]

    records = job_records(pool)
    assert len(records) == 4
    assert [r.get("requeued") for r in records[:3]] == [True, True, True]
    assert [r.get("retries") for r in records[:3]] == [1, 2, 3]
    assert records[3].get("parked") is True and records[3].get("retries") == 3
    assert s["jobs"]["failed"] == 4 and s["dead_letter_count"] == 1
    state = json.loads((pool.state_dir / "opencode_workers.json").read_text())
    assert state["dead_letter_file"] == str(pool.dead_letter_file)


def test_retry_recovers_before_the_dead_letter(cfg, store):
    cfg["opencode_workers"]["retry_backoff_seconds"] = 10
    clock = Ticker(500.0)
    # run 1 fails both models (2 calls); run 2 fails one then succeeds
    runner = ScriptedRunner(fail_first=3)
    pool = make_pool(cfg, store, runner, clock)
    pool.enqueue({"id": "ok1", "prompt": "p"})
    s = pool.run_once(desired=1)
    assert s["requeued"] == 1 and s["parked"] == 0
    assert pool.queue_depth() == 1
    clock.t = 510.0
    s = pool.run_once(desired=1)
    assert s["ran"] == 1 and s["succeeded"] == 1
    assert s["requeued"] == 0 and s["parked"] == 0
    assert pool.queue_depth() == 0 and parked_entries(pool) == []
    assert len(runner.calls) == 4
    assert s["jobs"] == {"done": 1, "failed": 1}


def test_max_retries_zero_parks_on_first_failure(cfg):
    cfg["opencode_workers"]["max_retries"] = 0
    clock = Ticker(2000.0)
    runner = ScriptedRunner(fail_first=None)
    pool = make_pool(cfg, None, runner, clock)
    pool.enqueue({"id": "z1", "prompt": "p"})
    s = pool.run_once(desired=1)
    assert s["ran"] == 1 and s["requeued"] == 0 and s["parked"] == 1
    assert pool.queue_depth() == 0 and len(runner.calls) == 2  # no re-run
    e = parked_entries(pool)[0]
    assert e["job_id"] == "z1" and e["retries"] == 0 and e["failed_at"] == 2000.0


def test_permanent_failures_park_without_retrying(cfg, store):
    runner = ScriptedRunner(fail_first=None)
    pool = make_pool(cfg, store, runner, Ticker())
    # an unparseable queue line is claimed so it can be parked, never wedging the queue
    pool.queue_file.parent.mkdir(parents=True, exist_ok=True)
    pool.queue_file.write_text("not json at all\n")
    s = pool.run_once(desired=1)
    assert s["ran"] == 1 and s["parked"] == 1 and s["requeued"] == 0
    entries = parked_entries(pool)
    assert len(entries) == 1
    assert entries[0]["retries"] == 0 and entries[0]["reason"] == "invalid queue line (not a JSON object)"
    assert pool.queue_depth() == 0 and runner.calls == []

    # a job whose prompt cannot be read is parked, not retried
    pool.enqueue({"id": "noprompt"})
    # a pinned model outside the resolved free list is parked, not retried
    pool.enqueue({"id": "badpin", "prompt": "p", "model": "opencode-go/beam-contributor"})
    s = pool.run_once(desired=2)
    assert s["ran"] == 2 and s["parked"] == 2 and s["requeued"] == 0
    assert pool.queue_depth() == 0 and runner.calls == []
    reasons = {e["job_id"]: e["reason"] for e in parked_entries(pool)}
    assert reasons["noprompt"].startswith("cannot read job prompt:")
    assert "not in the resolved Zen free list" in reasons["badpin"]
    assert all(e["retries"] == 0 for e in parked_entries(pool))


def test_one_shot_cli_run_does_not_requeue_or_park(cfg):
    # `megacook opencode run` calls run_job directly and reports the failure itself
    runner = ScriptedRunner(fail_first=None)
    pool = make_pool(cfg, None, runner, Ticker())
    record = pool.run_job({"id": "cli-1", "prompt": "p"})
    assert record["success"] is False
    assert pool.queue_depth() == 0 and parked_entries(pool) == []
    assert "requeued" not in record and "parked" not in record


def test_parallel_failures_park_once_each_without_corrupting_the_file(cfg):
    cfg["opencode_workers"]["max_retries"] = 0
    runner = ScriptedRunner(fail_first=None)
    pool = make_pool(cfg, None, runner, Ticker())
    for i in range(8):
        pool.enqueue({"id": f"par-{i}", "prompt": f"p{i}"})
    s = pool.run_once(desired=8)
    assert s["ran"] == 8 and s["parked"] == 8 and s["requeued"] == 0
    entries = parked_entries(pool)
    assert len(entries) == 8 and {e["job_id"] for e in entries} == {f"par-{i}" for i in range(8)}
    assert pool.dead_letter_count() == 8


def test_claim_skips_jobs_waiting_out_their_retry_delay(cfg):
    clock = Ticker(100.0)
    pool = make_pool(cfg, None, ScriptedRunner(), clock)
    pool.enqueue({"id": "wait", "prompt": "a", "_not_before": 130.0, "_retries": 1})
    pool.enqueue({"id": "now", "prompt": "b"})
    job = pool.claim_job()
    assert job["id"] == "now"
    assert pool.claim_job() is None  # "wait" is still not due; it stays queued
    assert pool.queue_depth() == 1
    clock.t = 130.0
    assert pool.claim_job()["id"] == "wait"
    assert pool.queue_depth() == 0


def test_dead_letter_file_is_configurable(cfg, tmp_path):
    custom = tmp_path / "custom" / "parked.jsonl"
    cfg["opencode_workers"]["dead_letter_file"] = str(custom)
    cfg["opencode_workers"]["max_retries"] = 0
    pool = make_pool(cfg, None, ScriptedRunner(fail_first=None), Ticker())
    pool.enqueue({"id": "c1", "prompt": "p"})
    pool.run_once(desired=1)
    assert custom.exists() and len(custom.read_text().splitlines()) == 1
    assert dead_letter_path(cfg) == custom
    summary = read_dead_letter(cfg)
    assert summary["file"] == str(custom) and summary["count"] == 1


def test_read_dead_letter_is_newest_first_capped_and_tolerant(cfg, tmp_path):
    cfg["opencode_workers"]["dead_letter_file"] = str(tmp_path / "dl" / "parked.jsonl")
    path = dead_letter_path(cfg)
    # no file at all: an empty summary, never an exception
    assert read_dead_letter(cfg) == {"file": str(path), "count": 0, "items": []}
    path.parent.mkdir(parents=True)
    lines = []
    for i in range(25):
        lines.append(json.dumps({"job_id": f"j{i}", "failed_at": 1000 + i, "retries": 3,
                                 "reason": "boom", "attempts": [{"model": "opencode/a"},
                                                                {"model": "opencode/b"}],
                                 "job": {"prompt": f"secret-{i}"}}))
    path.write_text("\n".join(lines) + "\nnot json\n\n" + json.dumps([1, 2]) + "\n")
    summary = read_dead_letter(cfg, limit=20)
    assert summary["count"] == 25 and len(summary["items"]) == 20
    assert summary["items"][0]["job_id"] == "j24"  # newest first
    assert summary["items"][-1]["job_id"] == "j5"
    item = summary["items"][0]
    assert item == {"job_id": "j24", "retries": 3, "reason": "boom", "failed_at": 1024,
                    "attempts": 2, "models": ["opencode/a", "opencode/b"]}
    assert "secret" not in json.dumps(summary)


def http_get(base, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data,
                                 headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture
def live_server(router):
    server = make_server(router, port=0)
    t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()
    t.join()


def test_v1_status_exposes_the_parked_list_without_prompts(cfg, router, store, live_server):
    cfg["opencode_workers"]["max_retries"] = 0
    runner = ScriptedRunner(fail_first=None, error="model refused the job")
    pool = make_pool(cfg, store, runner, Ticker(4000.0))

    # nothing parked yet: the key is present with an empty list
    d = router.status_report()
    assert d["dead_letter"] == {"file": str(pool.state_dir / DEFAULT_DEAD_LETTER_FILE),
                                "count": 0, "items": []}

    pool.enqueue({"id": "park-me", "prompt": "PROMPT-MUST-NOT-LEAK"})
    s = pool.run_once(desired=1)
    assert s["parked"] == 1

    status, raw = http_get(live_server, "/v1/status")
    assert status == 200
    d = json.loads(raw)
    dl = d["dead_letter"]
    assert dl["file"] == str(pool.dead_letter_file)
    assert dl["count"] == 1 and len(dl["items"]) == 1
    item = dl["items"][0]
    assert item["job_id"] == "park-me"
    assert item["retries"] == 0
    assert item["reason"] == "model refused the job"
    assert item["failed_at"] == 4000.0
    assert item["attempts"] == 2 and all(m.startswith("opencode/") for m in item["models"])
    assert set(item) == {"job_id", "retries", "reason", "failed_at", "attempts", "models"}
    assert b"PROMPT-MUST-NOT-LEAK" not in raw
    # the status endpoint stays read-only: POST is still 404
    code, _ = http_get(live_server, "/v1/status", body={"x": 1})
    assert code == 404
    # and the router's own health is unaffected
    assert router.stats()["models"]


def test_config_defaults_and_validation():
    with DEFAULT_TEMPLATE.open("rb") as fh:
        cfg = validate(tomllib.load(fh))
    ow = cfg["opencode_workers"]
    assert ow["max_retries"] == 3
    assert ow["retry_backoff_seconds"] == 30
    assert ow["dead_letter_file"] == ""
    for bad, match in (
        ({"max_retries": 21}, "max_retries"),
        ({"max_retries": -1}, "max_retries"),
        ({"max_retries": True}, "max_retries"),
        ({"retry_backoff_seconds": -1}, "retry_backoff_seconds"),
        ({"dead_letter_file": 5}, "dead_letter_file"),
    ):
        with DEFAULT_TEMPLATE.open("rb") as fh:
            raw = tomllib.load(fh)
        raw["opencode_workers"] = {**raw.get("opencode_workers", {}), **bad}
        with pytest.raises(ConfigError, match=match):
            validate(raw)
