import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from megacook.remote_queue import (
    QueueClient, QueueClientError, QueueError, QueueHTTPServer, QueueStore,
    RemoteQueueWorker, handle_store_request, main as rq_main,
)


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_store(tmp_path, clock=None, **caps):
    base = {"max_active": 8, "per_node": {"laptop": 4, "rig": 4, "oracle-micro": 2},
            "per_worker": 2}
    base.update(caps)
    return QueueStore(tmp_path / "queue.json", caps=base, clock=clock or Clock())


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store(tmp_path, clock):
    return QueueStore(tmp_path / "queue.json",
                      caps={"max_active": 8, "per_node": {"laptop": 4, "rig": 4,
                                                          "oracle-micro": 2},
                            "per_worker": 2},
                      clock=clock, lease_seconds=120.0)


@pytest.fixture
def hub(store):
    server = QueueHTTPServer(("127.0.0.1", 0), store, "s3cret-queue-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = "http://127.0.0.1:%d" % server.server_address[1]
    yield url, QueueClient(url, "s3cret-queue-token")
    server.shutdown()
    server.server_close()


def llm_server(answer="finish the job", fail=False, delay=0.0,
               model="openrouter/test/model-x", prompt_tokens=11, completion_tokens=7):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            seen.append({"path": self.path, "body": body,
                         "auth": self.headers.get("Authorization")})
            if delay:
                time.sleep(delay)
            if fail:
                raw = b'{"error": {"message": "upstream boom"}}'
                self.send_response(500)
            else:
                raw = json.dumps({
                    "id": "chatcmpl-1", "object": "chat.completion", "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant",
                                                         "content": answer}}],
                    "usage": {"prompt_tokens": prompt_tokens,
                              "completion_tokens": completion_tokens,
                              "total_tokens": prompt_tokens + completion_tokens},
                }).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen, "http://127.0.0.1:%d" % server.server_address[1]


# ------------------------------------------------------------------ store
def test_enqueue_claim_finish_roundtrip(store):
    added = store.enqueue("summarise the outage notes", kind="document")
    job_id = added["job"]["id"]
    assert added["job"]["state"] == "pending"

    claim = store.claim("laptop", "laptop-1")
    job = claim["job"]
    assert job["id"] == job_id and job["prompt"] == "summarise the outage notes"
    assert job["attempts"] == 1 and job["lease_id"] and job["lease_seconds"] == 120.0
    assert claim["queue"]["leased"] == 1 and claim["queue"]["pending"] == 0

    done = store.finish(job["lease_id"], outcome="done", answer="notes ok",
                        model="openrouter/test/model-x", provider="openrouter",
                        tokens_in=11, tokens_out=7, duration_s=4)
    assert done == {"ok": True, "id": job_id, "state": "done"}

    status = store.status()
    assert status["counts"]["done"] == 1 and status["counts"]["leased"] == 0
    full = store.job(job_id)["job"]
    assert full["result"]["answer"] == "notes ok"
    assert full["result"]["tokens_in"] == 11 and full["result"]["tokens_out"] == 7
    assert full["result"]["node"] == "laptop" and full["result"]["worker_id"] == "laptop-1"
    assert [e["event"] for e in full["history"]] == ["enqueued", "claimed", "finished"]


def test_duplicate_job_id_is_idempotent(store):
    first = store.enqueue("one", job_id="j-fixed")
    second = store.enqueue("two", job_id="j-fixed")
    assert first["duplicate"] is False and second["duplicate"] is True
    assert store.status()["counts"]["total"] == 1


def test_claim_empty_queue_reports_reason(store):
    claim = store.claim("laptop", "laptop-1")
    assert claim["job"] is None and claim["reason"] == "empty"


def test_enqueue_validation(store):
    with pytest.raises(QueueError) as err:
        store.enqueue("")
    assert err.value.code == "bad_request"
    with pytest.raises(QueueError):
        store.enqueue("x", max_attempts=0)
    with pytest.raises(QueueError) as err:
        store.enqueue("x" * (40 * 1024))
    assert err.value.code == "bad_request"


def test_heartbeat_extends_lease_and_rejects_unknown(store, clock):
    job_id = store.enqueue("work")["job"]["id"]
    lease = store.claim("laptop", "laptop-1")["job"]["lease_id"]
    before = store.job(job_id)["job"]["lease"]["lease_until_ts"]
    clock.advance(60)
    beat = store.heartbeat(lease)
    assert beat["ok"] is True and beat["heartbeats"] == 1
    after = store.job(job_id)["job"]["lease"]["lease_until_ts"]
    assert after == pytest.approx(before + 60)
    with pytest.raises(QueueError) as err:
        store.heartbeat("l-nope")
    assert err.value.code == "lease_lost" and err.value.http_status == 409


def test_expired_lease_is_requeued_and_claimable_by_another_node(store, clock):
    job_id = store.enqueue("work")["job"]["id"]
    assert store.claim("laptop", "laptop-1")["job"]["id"] == job_id
    clock.advance(121)
    claim = store.claim("oracle-micro", "micro-1")
    assert claim["job"]["id"] == job_id and claim["job"]["attempts"] == 2
    history = store.job(job_id)["job"]["history"]
    assert any(e["event"] == "lease_expired" for e in history)


def test_expired_lease_fails_when_attempts_are_spent(tmp_path, clock):
    store = QueueStore(tmp_path / "q.json", clock=clock, lease_seconds=30.0,
                       max_attempts=2)
    job_id = store.enqueue("fragile")["job"]["id"]
    store.claim("laptop", "laptop-1")
    clock.advance(31)
    store.claim("laptop", "laptop-1")
    clock.advance(31)
    status = store.status()
    assert status["counts"]["failed"] == 1 and status["counts"]["leased"] == 0
    full = store.job(job_id)["job"]
    assert full["state"] == "failed" and full["result"]["error"] == "lease_expired"
    assert store.claim("laptop", "laptop-1")["job"] is None


def test_finish_after_expiry_is_lease_lost(store, clock):
    store.enqueue("slow work")
    lease = store.claim("laptop", "laptop-1")["job"]["lease_id"]
    clock.advance(121)
    with pytest.raises(QueueError) as err:
        store.finish(lease, outcome="done", answer="late")
    assert err.value.code == "lease_lost" and err.value.http_status == 409
    assert store.status()["counts"]["pending"] == 1


def test_abandon_requeues_then_fails(tmp_path, clock):
    store = QueueStore(tmp_path / "q.json", clock=clock, max_attempts=2)
    job_id = store.enqueue("flaky")["job"]["id"]
    lease = store.claim("laptop", "laptop-1")["job"]["lease_id"]
    assert store.abandon(lease, reason="llm boom") == {
        "ok": True, "id": job_id, "requeued": True, "state": "pending"}
    lease = store.claim("rig", "rig-1")["job"]["lease_id"]
    assert store.abandon(lease, reason="llm boom again")["requeued"] is False
    full = store.job(job_id)["job"]
    assert full["state"] == "failed" and full["result"]["error"] == "llm boom again"


def test_global_node_and_worker_caps(store, clock):
    store.caps["max_active"] = 2
    for i in range(3):
        store.enqueue("job %d" % i)
    first = store.claim("laptop", "laptop-1")["job"]
    assert first is not None
    blocked = store.claim("laptop", "laptop-1")
    assert blocked["job"] is None and blocked["reason"] == "at_cap"
    assert blocked["scope"] in ("worker", "node")
    second = store.claim("rig", "rig-1")["job"]
    assert second is not None
    third = store.claim("oracle-micro", "micro-1")
    assert third["job"] is None and third["scope"] == "global"
    store.finish(second["lease_id"], outcome="done", answer="ok")
    third = store.claim("oracle-micro", "micro-1")
    assert third["job"] is not None
    assert store.status()["active"][0]["node"] in ("laptop", "oracle-micro")


def test_node_cap_and_worker_cap_argument(tmp_path, clock):
    store = QueueStore(tmp_path / "q.json", clock=clock,
                       caps={"max_active": 6, "per_node": {"laptop": 1}, "per_worker": 2,
                             "default_per_node": 1})
    for i in range(3):
        store.enqueue("job %d" % i)
    assert store.claim("laptop", "laptop-1")["job"] is not None
    by_node = store.claim("laptop", "laptop-2")
    assert by_node["job"] is None and by_node["scope"] == "node"
    # default_per_node=1 stops the second worker on the micro too, even with cap=2
    assert store.claim("oracle-micro", "micro-1", cap=2)["job"] is not None
    assert store.claim("oracle-micro", "micro-2")["scope"] == "node"


def test_claim_accept_models_filters_jobs(store):
    a = store.enqueue("for auto", model="auto")["job"]["id"]
    b = store.enqueue("for router model", model="router/free")["job"]["id"]
    c = store.enqueue("any model")["job"]["id"]
    pick = store.claim("laptop", "laptop-1", accept_models=["router/free"])
    assert pick["job"]["id"] == b
    # a job without a model hint is claimable by any worker
    pick = store.claim("laptop", "laptop-1", cap=2, accept_models=["other/model"])
    assert pick["job"]["id"] == c
    assert store.claim("laptop", "laptop-2", accept_models=["other/model"])["reason"] == "no_matching_job"
    assert store.claim("laptop", "laptop-2")["job"]["id"] == a


def test_cap_argument_limits_one_worker(tmp_path, clock):
    store = QueueStore(tmp_path / "q.json", clock=clock,
                       caps={"max_active": 6, "per_node": {"laptop": 4}, "per_worker": 3})
    for i in range(3):
        store.enqueue("job %d" % i)
    assert store.claim("laptop", "laptop-1", cap=1)["job"] is not None
    blocked = store.claim("laptop", "laptop-1", cap=1)
    assert blocked["job"] is None and blocked["scope"] == "worker"
    assert store.claim("laptop", "laptop-1", cap=2)["job"] is not None


# ------------------------------------------------------------------- HTTP
def test_http_dispatch_auth_and_errors(hub, clock):
    url, client = hub
    good = client.enqueue("do the thing", kind="document")
    assert good["ok"] is True

    bad = QueueClient(url, "wrong-token")
    with pytest.raises(QueueClientError) as err:
        bad.status()
    assert err.value.status == 401

    claim = client.claim("laptop", "laptop-1")
    job = claim["job"]
    assert job["id"] == good["job"]["id"]
    clock.advance(30)
    assert client.heartbeat(job["lease_id"])["ok"] is True
    done = client.finish(job["lease_id"], outcome="done", answer="answer text",
                         model="test/model", provider="test", tokens_in=3, tokens_out=4,
                         duration_s=2)
    assert done["ok"] is True
    status = client.status()
    assert status["counts"]["done"] == 1
    full = client.job(job["id"])["job"]
    assert full["result"]["answer"] == "answer text"

    with pytest.raises(QueueClientError) as err:
        client.request("GET", "/nope")
    assert err.value.status == 404
    with pytest.raises(QueueClientError) as err:
        client.request("POST", "/enqueue", {})
    assert err.value.status == 400 and err.value.payload["error"] == "bad_request"
    with pytest.raises(QueueClientError) as err:
        client.request("GET", "/job?id=missing")
    assert err.value.status == 404


def test_handle_store_request_accepts_prefix_or_bare_path(store):
    store.enqueue("x")
    for path in ("/queue/status", "/status"):
        code, payload = handle_store_request(store, "GET", path)
        assert code == 200 and payload["counts"]["pending"] == 1
    code, payload = handle_store_request(store, "GET", "/queue/job", {})
    assert code == 400 and payload["error"] == "bad_request"
    code, payload = handle_store_request(store, "POST", "/queue/unknown", {})
    assert code == 404
    code, payload = handle_store_request(store, "PUT", "/queue/status", {})
    assert code == 405


# ------------------------------------------------------------------ worker
def test_worker_end_to_end_against_queue_and_llm(tmp_path, hub):
    url, client = hub
    server, seen, llm_url = llm_server(answer="the answer", delay=0.05)
    try:
        queued = client.enqueue("write the note")
        out_dir = tmp_path / "out"
        worker = RemoteQueueWorker(client, node="laptop", worker_id="laptop-1",
                                   llm_url=llm_url, model="auto", out_dir=str(out_dir))
        records = worker.run(once=True)
        assert len(records) == 1 and records[0]["outcome"] == "done"
        record = records[0]
        assert record["tokens_in"] == 11 and record["tokens_out"] == 7
        assert record["model"] == "openrouter/test/model-x"
        assert record["provider"] == "openrouter"
        assert record["answer"] == "the answer"

        assert seen and seen[0]["path"] == "/chat/completions"
        assert seen[0]["body"]["model"] == "auto"
        assert seen[0]["body"]["messages"] == [{"role": "user", "content": "write the note"}]

        full = client.job(queued["job"]["id"])["job"]
        assert full["state"] == "done" and full["result"]["answer"] == "the answer"
        assert full["result"]["worker_id"] == "laptop-1"
        saved = json.loads((out_dir / (queued["job"]["id"] + ".json")).read_text())
        assert saved["outcome"] == "done" and saved["answer"] == "the answer"
    finally:
        server.shutdown()
        server.server_close()


def test_worker_llm_failure_abandons_job_for_retry(tmp_path, hub):
    url, client = hub
    server, seen, llm_url = llm_server(fail=True)
    try:
        queued = client.enqueue("work")
        worker = RemoteQueueWorker(client, node="oracle-micro", worker_id="micro-1",
                                   llm_url=llm_url, model="auto")
        records = worker.run(once=True)
        assert records[0]["outcome"] == "failed"
        assert "llm HTTP 500" in records[0]["error"]
        status = client.status()
        assert status["counts"]["pending"] == 1 and status["counts"]["failed"] == 0
        full = client.job(queued["job"]["id"])["job"]
        assert full["attempts"] == 1 and full["state"] == "pending"
    finally:
        server.shutdown()
        server.server_close()


def test_worker_discards_result_when_lease_is_lost(tmp_path):
    # A lease shorter than the heartbeat interval, and a model call slower than
    # the lease: the heartbeat gets 409 mid-call and the result is discarded.
    store = QueueStore(tmp_path / "q.json",
                       caps={"max_active": 4, "per_node": {"laptop": 2}, "per_worker": 1},
                       lease_seconds=0.2)
    server = QueueHTTPServer(("127.0.0.1", 0), store, "tok")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    llm, seen, llm_url = llm_server(delay=1.5)
    try:
        url = "http://127.0.0.1:%d" % server.server_address[1]
        client = QueueClient(url, "tok")
        queued = client.enqueue("slow")
        worker = RemoteQueueWorker(client, node="laptop", worker_id="laptop-1",
                                   llm_url=llm_url, model="auto")
        records = worker.run(once=True)
        assert records[0]["outcome"] == "lease_lost"
        full = client.job(queued["job"]["id"])["job"]
        assert full["state"] == "pending" and full["result"] is None
    finally:
        llm.shutdown()
        llm.server_close()
        server.shutdown()
        server.server_close()


def test_cli_status_and_submit(hub, capsys):
    url, client = hub
    assert rq_main(["submit", "--url", url, "--token", "s3cret-queue-token",
                    "--kind", "document", "hello queue"]) == 0
    job_id = capsys.readouterr().out.strip()
    assert job_id.startswith("j-")
    assert rq_main(["status", "--url", url, "--token", "s3cret-queue-token", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["counts"]["pending"] == 1
    assert rq_main(["status", "--url", url, "--token", "bad"]) == 1
    assert "401" in capsys.readouterr().err
