"""Offline tests for `megacook batch list` (#248): read-only checkpoint
discovery. Fake clients only; no network."""
import json
import os

import pytest

from megacook import batch, cli
from megacook.batch import BatchError


class FakeClient:
    def __call__(self, prompt, task_id):
        return f"answer:{prompt}", "fake/free-1"


def make_batch(tmp_path, name, records=2):
    inp = tmp_path / f"{name}.jsonl"
    inp.write_text("".join(
        json.dumps({"id": i, "text": f"SECRET-{name}-{i}"}) + "\n"
        for i in range(records)))
    prompt = tmp_path / f"{name}.prompt"
    prompt.write_text("Say {text}")
    out = tmp_path / f"{name}.out.jsonl"
    batch.run_records(inp, prompt, out, FakeClient(), concurrency=1)
    return out


def test_list_discovers_batches_sorted_without_contents(tmp_path, capsys):
    make_batch(tmp_path, "zeta", records=2)
    out_a = make_batch(tmp_path, "alpha", records=3)
    batch.cancel_batch(batch.default_state_dir(out_a))  # complete stays complete
    (tmp_path / "unrelated").mkdir()
    (tmp_path / "notes.txt").write_text("hi")

    rows = batch.list_batches(tmp_path)
    assert [r["state_dir"] for r in rows] == [
        str(tmp_path / "alpha.out.jsonl.megacook-batch"),
        str(tmp_path / "zeta.out.jsonl.megacook-batch")]
    assert rows[0]["status"] == "complete" and rows[0]["completed"] == 3
    assert rows[0]["total"] == 3 and rows[0]["pending"] == 0
    assert rows[1]["completed"] == 2 and rows[1]["kind"] == "run"
    dumped = json.dumps(rows)
    assert "SECRET" not in dumped and "answer:" not in dumped

    assert cli.main(["batch", "list", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == rows


def test_list_reports_corrupt_and_planted_without_hiding_good(tmp_path, capsys):
    make_batch(tmp_path, "good", records=1)

    corrupt = tmp_path / "bad.out.jsonl.megacook-batch"
    corrupt.mkdir()
    (corrupt / "manifest.json").write_text('{"version": 1, "kind": "SECRET",,,}')

    dup = tmp_path / "dup.out.jsonl.megacook-batch"
    dup.mkdir()
    (dup / "manifest.json").write_text(
        '{"version": 1, "version": 1, "kind": "run", "order": [],'
        ' "results": {}, "status": "complete"}')

    outside = tmp_path / "outside.json"
    outside.write_text('{"version": 1, "kind": "run", "order": [],'
                       ' "results": {}, "status": "complete", "out": "SECRET"}')
    linked = tmp_path / "linked.out.jsonl.megacook-batch"
    linked.mkdir()
    (linked / "manifest.json").symlink_to(outside)

    real = tmp_path / "real-state"
    real.mkdir()
    (real / "manifest.json").write_text(outside.read_text())
    (tmp_path / "dirlink.out.jsonl.megacook-batch").symlink_to(
        real, target_is_directory=True)

    os.mkfifo(tmp_path / "fifo.out.jsonl.megacook-batch")

    rows = batch.list_batches(tmp_path)
    by_name = {os.path.basename(r["state_dir"]): r for r in rows}
    assert by_name["good.out.jsonl.megacook-batch"]["status"] == "complete"
    for name in ("bad.out.jsonl.megacook-batch", "dup.out.jsonl.megacook-batch",
                 "linked.out.jsonl.megacook-batch",
                 "dirlink.out.jsonl.megacook-batch",
                 "fifo.out.jsonl.megacook-batch"):
        assert by_name[name]["status"] == "corrupt", name
        assert by_name[name]["error"]
    assert "SECRET" not in json.dumps(rows)

    # Corrupt entries are visible to scripts via the exit code, not hidden.
    assert cli.main(["batch", "list", str(tmp_path)]) == 1
    assert json.loads(capsys.readouterr().out) == rows


def test_list_root_validation_empty_and_self(tmp_path, capsys):
    assert batch.list_batches(tmp_path) == []
    assert cli.main(["batch", "list", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == []

    with pytest.raises(BatchError):
        batch.list_batches(tmp_path / "missing")
    plain = tmp_path / "plain.txt"
    plain.write_text("x")
    with pytest.raises(BatchError):
        batch.list_batches(plain)
    link = tmp_path / "linkdir"
    link.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(BatchError):
        batch.list_batches(link)
    assert cli.main(["batch", "list", str(tmp_path / "missing")]) == 2
    capsys.readouterr()

    # A custom --state-dir is listable by pointing list at it directly.
    out = make_batch(tmp_path, "solo", records=1)
    state = batch.default_state_dir(out)
    rows = batch.list_batches(state)
    assert len(rows) == 1 and rows[0]["state_dir"] == str(state)
    assert rows[0]["status"] == "complete"


def test_list_is_read_only_and_bounds_manifest_read(tmp_path, monkeypatch):
    make_batch(tmp_path, "keep", records=1)
    before = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    batch.list_batches(tmp_path)
    after = {str(p): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after

    monkeypatch.setattr(batch, "MAX_LIST_MANIFEST_BYTES", 16)
    rows = batch.list_batches(tmp_path)
    assert rows[0]["status"] == "corrupt"
    assert "too large" in rows[0]["error"]


def _write_manifest(tmp_path, name, manifest):
    state = tmp_path / f"{name}.megacook-batch"
    state.mkdir()
    (state / "manifest.json").write_text(
        manifest if isinstance(manifest, str) else json.dumps(manifest))
    return state


def test_list_corrupt_counts_and_real_error_status(tmp_path, capsys):
    base = {"version": 1, "kind": "run", "status": "complete",
            "order": ["a"], "results": {"a": {"status": "ok", "result": "x"}},
            "calls_made": 1, "max_calls": 10}
    # A document batch that failed persists status "error"; it is a real
    # checkpoint, not corruption.
    _write_manifest(tmp_path, "docerr", {**base, "kind": "document",
                                         "status": "error"})
    # A regular cancel marker still reports cancelled...
    cancelling = _write_manifest(tmp_path, "cancelling",
                                 {**base, "status": "running"})
    (cancelling / "cancel").write_text("cancel\n")
    # ...but a planted dangling symlink named "cancel" fabricates nothing.
    planted = _write_manifest(tmp_path, "planted", {**base, "status": "running"})
    (planted / "cancel").symlink_to(tmp_path / "missing-target")

    corrupt = {
        # version must be the int load_manifest requires, not 1.0 == 1.
        "floatver": {**base, "version": 1.0},
        # Results for ids outside the order fabricate completed totals.
        "ghost": {**base, "results": {f"g{i}": {"status": "ok", "result": "x"}
                                      for i in range(5)}},
        "duporder": {**base, "order": ["a", "a", "a"]},
        "badrow": {**base, "results": {"a": {"status": "SECRET"}}},
        "badorder": {**base, "order": [123, {"x": 1}], "results": {}},
        "hugecalls": {**base, "calls_made": 10 ** 30},
        "zeromax": {**base, "max_calls": 0},
        # 1e999 overflows to inf; strict manifest parsing refuses it.
        "overflow": '{"version": 1, "kind": "run", "status": "complete",'
                    ' "order": [], "results": {}, "pad": 1e999}',
    }
    for name, manifest in corrupt.items():
        _write_manifest(tmp_path, name, manifest)
    # A hardlinked manifest is a link to a file outside the checkpoint.
    hard = _write_manifest(tmp_path, "hardlink", base)
    outside = tmp_path / "outside-manifest.json"
    outside.write_text(json.dumps(base))
    (hard / "manifest.json").unlink()
    os.link(outside, hard / "manifest.json")

    rows = batch.list_batches(tmp_path)
    by_name = {os.path.basename(r["state_dir"]): r for r in rows}
    assert by_name["docerr.megacook-batch"]["status"] == "error"
    assert by_name["cancelling.megacook-batch"]["status"] == "cancelled"
    assert by_name["planted.megacook-batch"]["status"] == "running"
    for name in list(corrupt) + ["hardlink"]:
        assert by_name[f"{name}.megacook-batch"]["status"] == "corrupt", name
    assert "SECRET" not in json.dumps(rows)
    assert cli.main(["batch", "list", str(tmp_path)]) == 1
    capsys.readouterr()

    # Pointing list at an empty state dir reports it corrupt, not empty.
    empty = tmp_path / "empty.megacook-batch"
    empty.mkdir()
    rows = batch.list_batches(empty)
    assert len(rows) == 1 and rows[0]["status"] == "corrupt"

    # Hostile scan roots fail closed as BatchError (CLI exit 2), never a
    # raw TypeError/ValueError traceback or a silent scan of ".".
    for bad in (None, 123, b"/tmp", "", "a\x00b"):
        with pytest.raises(BatchError):
            batch.list_batches(bad)
    assert cli.main(["batch", "list", "a\x00b"]) == 2
    capsys.readouterr()
