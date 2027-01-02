"""Fail-closed JobStore checkpoints: planted links, corrupt JSON, escaping ids.

A checkpoint is the self-build source of truth, so anything this store could
not have written itself must be refused (load) or skipped (all) rather than
followed, blocked on, read unbounded or silently trusted -- and save must
never persist a checkpoint that load would then reject.  Everything runs
against tmp_path; nothing touches git, the network or a model.
"""
import json
import math
import os
import threading

import pytest

from megacook.selfbuild.checkpoint import CheckpointError, JobStore


def make_store(tmp_path):
    return JobStore(tmp_path / "state")


def write_raw(store, name, text):
    path = store.jobs_dir / f"{name}.json"
    path.write_text(text, encoding="utf-8")
    return path


def valid_text(job_id, **extra):
    job = {"id": job_id, "stage": "queued", "status": "active", "events": []}
    job.update(extra)
    return json.dumps(job)


def call_without_hanging(fn):
    """Run fn in a daemon thread so a blocking read fails instead of hanging.

    On code that opens a FIFO with a plain read, the thread blocks forever;
    the join timeout turns that into a test failure and the daemon thread
    does not keep the test process alive.
    """
    box = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as e:  # noqa: BLE001 - re-raised in the test thread
            box["error"] = e

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "checkpoint read blocked (planted FIFO?)"
    if "error" in box:
        raise box["error"]
    return box.get("value")


def test_load_and_all_refuse_planted_symlink_and_dangling_link(tmp_path):
    store = make_store(tmp_path)
    good = store.create("Real job", now="2026-01-01T00:00:00Z")
    outside = tmp_path / "outside.json"
    outside.write_text(valid_text("sb-link"), encoding="utf-8")
    (store.jobs_dir / "sb-link.json").symlink_to(outside)
    (store.jobs_dir / "sb-dangling.json").symlink_to(tmp_path / "missing.json")

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-link")
    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-dangling")
    assert [j["id"] for j in store.all()] == [good["id"]]
    # Guards: missing is still None and a valid checkpoint still loads.
    assert store.load("sb-absent") is None
    assert store.require(good["id"])["request"] == "Real job"
    # Saving over a planted link replaces the link itself, never its target.
    store.save({"id": "sb-link", "stage": "queued", "status": "active",
                "request": "linked job", "events": []})
    assert not (store.jobs_dir / "sb-link.json").is_symlink()
    assert json.loads(outside.read_text(encoding="utf-8"))["id"] == "sb-link"
    assert store.load("sb-link")["stage"] == "queued"


def test_load_and_all_refuse_planted_fifo_without_blocking(tmp_path):
    store = make_store(tmp_path)
    good = store.create("Real job", now="2026-01-01T00:00:00Z")
    os.mkfifo(store.jobs_dir / "sb-fifo.json")

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        call_without_hanging(lambda: store.load("sb-fifo"))
    jobs = call_without_hanging(store.all)
    assert [j["id"] for j in jobs] == [good["id"]]


def test_load_and_all_refuse_hardlinked_checkpoint(tmp_path):
    store = make_store(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text(valid_text("sb-hard"), encoding="utf-8")
    os.link(outside, store.jobs_dir / "sb-hard.json")

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-hard")
    assert store.all() == []


def test_load_and_all_refuse_oversized_checkpoint(tmp_path):
    store = make_store(tmp_path)
    write_raw(store, "sb-big", valid_text("sb-big", request="x" * 5_000_000))

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-big")
    assert store.all() == []


@pytest.mark.parametrize("text", [
    '{"id": "sb-dup", "id": "sb-dup", "stage": "queued"}',
    '{"id": "sb-dup", "stage": "queued", "gates": {"a": 1, "a": 2}}',
])
def test_load_and_all_refuse_duplicate_json_keys(tmp_path, text):
    store = make_store(tmp_path)
    write_raw(store, "sb-dup", text)

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-dup")
    assert store.all() == []


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_load_and_all_refuse_non_finite_numbers(tmp_path, literal):
    store = make_store(tmp_path)
    write_raw(store, "sb-nan",
              '{"id": "sb-nan", "stage": "queued", "rounds": %s}' % literal)

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-nan")
    assert store.all() == []


def test_load_and_all_refuse_deeply_nested_json(tmp_path):
    store = make_store(tmp_path)
    deep = "[" * 5000 + "]" * 5000
    write_raw(store, "sb-deep",
              '{"id": "sb-deep", "stage": "queued", "x": %s}' % deep)

    with pytest.raises(CheckpointError, match="cannot read checkpoint"):
        store.load("sb-deep")
    assert store.all() == []


@pytest.mark.parametrize("text", [
    valid_text("sb-shape", events="not-a-list"),
    valid_text("sb-shape", events=["not-a-row"]),
    valid_text("sb-shape", status="invented"),
])
def test_load_and_all_refuse_unusable_job_shape(tmp_path, text):
    store = make_store(tmp_path)
    write_raw(store, "sb-shape", text)

    with pytest.raises(CheckpointError):
        store.load("sb-shape")
    assert store.all() == []


def test_all_skips_files_whose_stem_is_not_a_job_id(tmp_path):
    store = make_store(tmp_path)
    good = store.create("Real job", now="2026-01-01T00:00:00Z")
    write_raw(store, "evil", valid_text("evil"))
    write_raw(store, ".hidden", valid_text(".hidden"))

    assert [j["id"] for j in store.all()] == [good["id"]]


@pytest.mark.parametrize("bad_id", [
    "../escape", "sb-../escape", "sb-a/b", "sb-a\\b", "/abs", "", "sb-",
    "evil", ".sb-x", "sb-.hidden", "sb-a.json", "sb-x\x00y", "sb-" + "a" * 100,
    None, 123, b"sb-x",
])
def test_job_id_cannot_escape_jobs_dir(tmp_path, bad_id):
    store = make_store(tmp_path)

    with pytest.raises(CheckpointError):
        store.path(bad_id)
    with pytest.raises(CheckpointError):
        store.load(bad_id)
    with pytest.raises(CheckpointError):
        store.save({"id": bad_id, "stage": "queued", "status": "active",
                    "events": []})
    # Nothing was written outside (or inside) jobs/ under an escaped name.
    assert list(store.jobs_dir.glob("*.json")) == []
    assert not (tmp_path / "escape.json").exists()
    assert not (store.root / "escape.json").exists()


@pytest.mark.parametrize("mutate", [
    {"stage": "invented"},
    {"stage": None},
    {"status": "invented"},
    {"events": "not-a-list"},
    {"events": ["not-a-row"]},
    {"events": None},
])
def test_save_refuses_unloadable_shape_and_keeps_previous(tmp_path, mutate):
    store = make_store(tmp_path)
    job = store.create("Build the thing", now="2026-01-01T00:00:00Z")
    path = store.path(job["id"])
    before = path.read_bytes()
    job.update(mutate)

    with pytest.raises(CheckpointError):
        store.save(job)

    assert path.read_bytes() == before
    assert store.require(job["id"])["stage"] == "queued"


@pytest.mark.parametrize("value", [
    math.nan, math.inf, -math.inf, {"a", "b"}, b"bytes", ("tuple",),
    {1: "int key"}, object(),
])
def test_save_refuses_non_json_values_and_keeps_previous(tmp_path, value):
    store = make_store(tmp_path)
    job = store.create("Build the thing", now="2026-01-01T00:00:00Z")
    path = store.path(job["id"])
    before = path.read_bytes()
    job["x"] = value

    with pytest.raises(CheckpointError):
        store.save(job)

    assert path.read_bytes() == before


def test_save_refuses_circular_deep_and_oversized_jobs(tmp_path):
    store = make_store(tmp_path)
    job = store.create("Build the thing", now="2026-01-01T00:00:00Z")
    path = store.path(job["id"])
    before = path.read_bytes()

    circular = dict(job)
    circular["self"] = circular
    with pytest.raises(CheckpointError):
        store.save(circular)

    nested = []
    for _ in range(5000):
        nested = [nested]
    with pytest.raises(CheckpointError):
        store.save(dict(job, x=nested))

    with pytest.raises(CheckpointError):
        store.save(dict(job, request="x" * 5_000_000))

    assert path.read_bytes() == before


def test_update_and_event_refusals_leave_job_and_file_unchanged(tmp_path):
    store = make_store(tmp_path)
    job = store.create("Build the thing", now="2026-01-01T00:00:00Z")
    path = store.path(job["id"])
    before = path.read_bytes()

    with pytest.raises(CheckpointError):
        store.update(job, stage="invented")
    assert job["stage"] == "queued"

    with pytest.raises(CheckpointError):
        store.event(job, "note", value=math.nan)
    assert job["events"] == []

    corrupt = dict(job, events="not-a-list")
    with pytest.raises(CheckpointError):
        store.event(corrupt, "note")
    assert corrupt["events"] == "not-a-list"

    assert path.read_bytes() == before


def test_jobs_dir_symlink_is_refused(tmp_path):
    root = tmp_path / "state"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "jobs").symlink_to(outside, target_is_directory=True)

    with pytest.raises(CheckpointError):
        JobStore(root)
    assert list(outside.iterdir()) == []

    # Same refusal if jobs/ is swapped for a link after the store opened.
    store = make_store(tmp_path / "other")
    job = store.create("Real job", now="2026-01-01T00:00:00Z")
    store.jobs_dir.rename(tmp_path / "moved-jobs")
    store.jobs_dir.symlink_to(outside, target_is_directory=True)
    with pytest.raises(CheckpointError):
        store.load(job["id"])
    with pytest.raises(CheckpointError):
        store.all()
    with pytest.raises(CheckpointError):
        store.save(job)
    assert list(outside.iterdir()) == []


def test_create_collision_is_loud_never_adoption(tmp_path):
    """#603: same id, different request -> refuse; same request -> resume."""
    from megacook.selfbuild.checkpoint import job_id_for
    store = make_store(tmp_path)
    jid = job_id_for("Original request")
    write_raw(store, jid, valid_text(jid, request="Original request"))
    assert store.create("Original request")["id"] == jid
    # Plant a colliding checkpoint: id of one request, body of another.
    write_raw(store, jid, valid_text(jid, request="A different request"))
    with pytest.raises(CheckpointError, match="different request"):
        store.create("Original request")


@pytest.mark.parametrize("mutate", [
    {"status": None}, {"request": ""}, {"request": 123},
    {"rounds": -1}, {"rounds": True}, {"max_rounds": "3"},
    {"pushed": "yes"}, {"commit": 123}, {"created_at": 123},
])
def test_save_and_load_refuse_invalid_field_types(tmp_path, mutate):
    store = make_store(tmp_path)
    job = store.create("Build the thing", now="2026-01-01T00:00:00Z")
    path = store.path(job["id"])
    before = path.read_bytes()
    bad = dict(job)
    bad.update(mutate)
    if mutate.get("status", "x") is None:
        bad.pop("status")
    with pytest.raises(CheckpointError):
        store.save(bad)
    assert path.read_bytes() == before
    # The same shape planted on disk is refused on load (all() keeps
    # listing-level tolerance for some of these; load/save are strict).
    planted = {"id": "sb-planted", "stage": "queued", "status": "active",
               "request": "planted", "events": []}
    planted.update(mutate)
    if mutate.get("status", "x") is None:
        planted.pop("status")
    write_raw(store, "sb-planted", json.dumps(planted))
    with pytest.raises(CheckpointError):
        store.load("sb-planted")


def test_update_cannot_change_id_and_event_cannot_forge(tmp_path):
    store = make_store(tmp_path)
    job = store.create("Build the thing", now="2026-01-01T00:00:00Z")
    before = store.path(job["id"]).read_bytes()
    with pytest.raises(CheckpointError):
        store.update(job, id="sb-other")
    assert job["id"] != "sb-other"
    with pytest.raises(CheckpointError):
        store.event(job, "note", ts="1970-01-01T00:00:00Z")
    with pytest.raises(CheckpointError):
        store.event(job, "x" * 129)
    with pytest.raises(CheckpointError):
        store.event(job, "   ")
    assert job["events"] == []
    assert store.path(job["id"]).read_bytes() == before


def test_all_caps_checkpoint_count(tmp_path, monkeypatch):
    import megacook.selfbuild.checkpoint as checkpoint
    store = make_store(tmp_path)
    store.create("One job", now="2026-01-01T00:00:00Z")
    store.create("Two job", now="2026-01-01T00:00:00Z")
    monkeypatch.setattr(checkpoint, "MAX_JOBS", 1)
    with pytest.raises(CheckpointError, match="too many checkpoints"):
        store.all()


def test_report_inventories_corrupt_fields_load_refuses(tmp_path):
    """Union with main's report(): corrupt field types are issue codes in
    the payload-free inventory, never readable jobs for load()/all()."""
    store = make_store(tmp_path)
    write_raw(store, "sb-legacy", json.dumps({
        "id": "sb-legacy", "stage": "queued", "rounds": -1,
        "pushed": "yes", "request": 123, "events": []}))
    with pytest.raises(CheckpointError):
        store.load("sb-legacy")
    assert store.all() == []
    report = store.report(now="2026-01-01T00:00:00Z")
    assert report["counts"]["readable"] == 1
    assert report["counts"]["unreadable"] == 0
    row = report["jobs"][0]
    assert row["id"] == "sb-legacy" and row["status"] is None
    assert {"missing_status", "bad_rounds", "bad_pushed"} <= set(row["issues"])
    assert "123" not in json.dumps(report)


def test_inventory_jobs_sanitises_corrupt_fields_load_all_refuse(tmp_path):
    """Report-only rows: corrupt job surfaced sanitised + flagged, while
    load()/all()/active() still refuse it and no corrupt value is copied."""
    store = make_store(tmp_path)
    good = store.create("Good job", now="2026-01-01T00:00:00Z")
    write_raw(store, "sb-odd", json.dumps({
        "id": "sb-odd", "stage": "queued", "status": "active",
        "request": "Odd job", "rounds": "SECRET-ROUNDS",
        "updated_at": "SECRET-TIME",
        "created_at": "2026-01-02T00:00:00Z", "events": []}))
    rows = store.inventory_jobs()
    assert rows == [
        {"id": good["id"], "status": "active", "stage": "queued",
         "rounds": 0, "updated_at": "2026-01-01T00:00:00Z",
         "corrupt": False},
        {"id": "sb-odd", "status": "active", "stage": "queued",
         "rounds": None, "updated_at": None, "corrupt": True},
    ]
    assert "SECRET" not in json.dumps(rows)
    with pytest.raises(CheckpointError):
        store.load("sb-odd")
    assert [j["id"] for j in store.all()] == [good["id"]]
    assert [j["id"] for j in store.active()] == [good["id"]]


def test_all_tolerates_missing_jobs_dir(tmp_path):
    store = make_store(tmp_path)
    store.create("One job", now="2026-01-01T00:00:00Z")
    for path in store.jobs_dir.iterdir():
        path.unlink()
    store.jobs_dir.rmdir()
    assert store.all() == []
