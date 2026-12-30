"""Unit and control tests for the council scoreboard (no network)."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from council import common, rollup, run_council, verify  # noqa: E402

HAS_NODE = shutil.which("node") is not None


def _task(tid):
    return common.load_task(tid)


# --------------------------------------------------------------------------
# helpers


def test_parse_json_answer_handles_fences_prose_and_garbage():
    obj, err = common.parse_json_answer('```json\n{"line": 3, "new": "x"}\n```')
    assert err is None and obj == {"line": 3, "new": "x"}

    obj, err = common.parse_json_answer('Sure! Here is the JSON: {"a": 1} hope that helps.')
    assert err is None and obj == {"a": 1}

    obj, err = common.parse_json_answer('{"a": 1}', required_keys=("a", "b"))
    assert obj == {"a": 1} and err and "missing keys" in err

    obj, err = common.parse_json_answer("no json at all here")
    assert obj is None and err

    obj, err = common.parse_json_answer("[1, 2, 3]")
    assert obj is None and err


def test_apply_line_edit_accepts_line_number_and_indents():
    lines = ["def f():", "    x = 1", "    return x"]
    out, info = verify.apply_line_edit(lines, 2, None, "x = 2")
    assert out[1] == "    x = 2" and info["line_number"] == 2

    out, info = verify.apply_line_edit(lines, 3, "    x = 1", "    x = 5")
    assert info["matched_by"] == "old_text" and out[1] == "    x = 5"


def test_apply_line_edit_rejects_bad_input():
    lines = ["a", "b"]
    with pytest.raises(ValueError):
        verify.apply_line_edit(lines, 9, None, "x")
    with pytest.raises(ValueError):
        verify.apply_line_edit(lines, 1, None, "   ")
    with pytest.raises(ValueError):
        verify.apply_line_edit(lines, 1, "zzz", "x")


# --------------------------------------------------------------------------
# blind mapping


def test_blind_map_is_deterministic_bijective_and_varies():
    m = run_council.blind_map("2026-12-30-run", "b02-day-window-flipped-guard")
    assert m == run_council.blind_map("2026-12-30-run", "b02-day-window-flipped-guard")
    assert sorted(m.values()) == ["council", "solo"]
    orders = {json.dumps(run_council.blind_map(f"r{i}", "t"), sort_keys=True) for i in range(30)}
    assert len(orders) == 2


def test_grader_prompt_is_blind_to_arm_names():
    task = _task("d01-free-provider-config")
    msgs = run_council.grader_messages(task, {"X": task["oracle"], "Y": task["wrong"]})
    text = msgs[0]["content"]
    assert "ANSWER X:" in text and "ANSWER Y:" in text
    # the grader prompt never tells the grader which arm produced which answer
    assert "solo" not in text.lower()
    assert "council" not in text.lower()


# --------------------------------------------------------------------------
# verifiers on oracle / wrong / empty answers


@pytest.mark.parametrize("tid", ["b02-day-window-flipped-guard", "d01-free-provider-config",
                                 "d02-config-edge-cases", "r01-ranking-score", "r02-providers-doc-facts"])
def test_oracle_answer_scores_full_and_wrong_scores_less(tid):
    task = _task(tid)
    ok = verify.verify(task, task["oracle"])
    bad = verify.verify(task, task["wrong"])
    empty = verify.verify(task, {})
    assert ok["ok"] and ok["score"] == 1.0, ok
    assert bad["ok"] and bad["score"] < 1.0
    assert empty["score"] == 0.0
    assert verify.answer_key(task, task["oracle"]) != verify.answer_key(task, task["wrong"])


@pytest.mark.skipif(not HAS_NODE, reason="node is required for the JS grade tests")
def test_b01_oracle_and_wrong_answers_with_node():
    task = _task("b01-habit-tick-idempotent")
    ok = verify.verify(task, task["oracle"])
    bad = verify.verify(task, task["wrong"])
    assert ok["ok"] and ok["score"] == 1.0, ok
    assert bad["ok"] and bad["score"] < 1.0


def test_d01_keyword_is_enforced_not_only_the_boolean():
    task = _task("d01-free-provider-config")
    answer = json.loads(json.dumps(task["oracle"]))
    answer["B"]["keyword"] = "forbidden"
    res = verify.verify(task, answer)
    assert res["score"] < 1.0
    assert any(c["claim"].startswith("B:") and not c["survived"] for c in res["claims"])


def test_b02_boundary_mutant_is_penalised():
    task = _task("b02-day-window-flipped-guard")
    res = verify.verify(task, task["wrong"])
    assert 0.0 < res["score"] < 1.0


def test_r01_scores_within_tolerance_of_executed_truth():
    task = _task("r01-ranking-score")
    near = {"alpha": 0.6352, "beta": 0.8321, "winner": "beta"}
    assert verify.verify(task, near)["score"] == 1.0
    off = {"alpha": 0.6402, "beta": 0.8321, "winner": "beta"}  # 0.005 off
    assert verify.verify(task, off)["score"] < 1.0


# --------------------------------------------------------------------------
# harness controls with a fake client


class FakeClient:
    def __init__(self, contents):
        self.contents = list(contents)
        self.calls = []

    def chat(self, model, messages, max_tokens=900, temperature=0, task_id=None):
        self.calls.append(model)
        content = self.contents.pop(0) if self.contents else ""
        return {"ok": True, "model": model, "served_by": model, "content": content,
                "finish_reason": "stop", "usage": {}, "seconds": 0.01, "attempts": 1,
                "error": None}


def _sequence(task, solo, proposal, falsifier, arbiter, grader):
    return [json.dumps(solo), json.dumps(proposal), json.dumps(falsifier),
            json.dumps(arbiter), json.dumps(grader)]


def _grader(winner_label):
    return {"X": {"score": 0.0, "claims_survived": []}, "Y": {"score": 0.0, "claims_survived": []},
            "winner": winner_label, "why": "test"}


def test_run_task_council_wins_and_grader_cannot_flip_it():
    task = _task("d01-free-provider-config")
    rid = "unit-run"
    bmap = run_council.blind_map(rid, task["id"])
    council_label = "X" if bmap["X"] == "council" else "Y"
    solo_label = "Y" if council_label == "X" else "X"

    seq = _sequence(task, task["wrong"], task["oracle"],
                    {"verdict": "SOUND", "issues": [], "suggested_answer": None},
                    task["oracle"], _grader(council_label))
    row = run_council.run_task(task, FakeClient(seq), run_id=rid, verbose=False)
    assert row["winner"] == "council"
    assert row["score"]["council"] == 1.0 and row["score"]["solo"] < 1.0
    assert row["grader"]["blind"] == bmap
    assert row["grader"]["agrees_with_evidence"] is True
    assert row["calls_used"] == {"solo": 1, "council": 3, "grader": 1, "total": 5}
    assert row["agree"] is False

    # grader picks the wrong arm: evidence verdict must not move
    seq = _sequence(task, task["wrong"], task["oracle"],
                    {"verdict": "SOUND", "issues": [], "suggested_answer": None},
                    task["oracle"], _grader(solo_label))
    row2 = run_council.run_task(task, FakeClient(seq), run_id=rid, verbose=False)
    assert row2["winner"] == "council"
    assert row2["grader"]["agrees_with_evidence"] is False


def test_run_task_tie_and_unparseable_answer():
    task = _task("r02-providers-doc-facts")
    rid = "unit-run-2"
    seq = _sequence(task, task["oracle"], task["oracle"],
                    {"verdict": "SOUND", "issues": [], "suggested_answer": None},
                    task["oracle"], _grader("TIE"))
    row = run_council.run_task(task, FakeClient(seq), run_id=rid, verbose=False)
    assert row["winner"] == "tie" and row["agree"] is True
    assert row["grader"]["agrees_with_evidence"] is True

    bad = FakeClient(["I refuse to answer in JSON.", json.dumps(task["oracle"]),
                      json.dumps({"verdict": "SOUND"}), json.dumps(task["oracle"]),
                      json.dumps(_grader("TIE"))])
    row2 = run_council.run_task(task, bad, run_id=rid, verbose=False)
    assert row2["answers"]["solo"] is None
    assert row2["score"]["solo"] == 0.0
    assert row2["parse_errors"]["solo"]


# --------------------------------------------------------------------------
# roll-up arithmetic


def _row(tid, ttype, solo, council, winner, changed=False, fals="SOUND", ga=True,
         prop=None, agree=False):
    return {
        "task_id": tid, "task_type": ttype, "ts": "2026-12-30T06:00:00Z",
        "winner": winner, "agree": agree,
        "score": {"solo": solo, "council": council},
        "calls_used": {"solo": 1, "council": 3, "grader": 1, "total": 5},
        "time_s": {"solo": 2.0, "council": 6.0, "grader": 1.0, "total": 9.0},
        "verification": {"proposal": {"score": prop if prop is not None else council}},
        "council": {"falsifier": {"verdict": fals}, "arbiter_changed": changed},
        "grader": {"agrees_with_evidence": ga},
        "models": {"solo": "A", "proposer": "A", "falsifier": "B", "arbiter": "C", "grader": "D"},
    }


def test_rollup_arithmetic_and_recommendations():
    rows = [
        _row("t1", "bug", 0.5, 1.0, "council", changed=True, fals="FLAWED", prop=0.5),
        _row("t2", "bug", 0.75, 0.75, "tie", agree=True),
        _row("t3", "design", 1.0, 0.75, "solo", ga=False),
    ]
    r = rollup.build_rollup(rows)
    assert (r["totals"]["council_wins"], r["totals"]["solo_wins"], r["totals"]["ties"]) == (1, 1, 1)
    assert r["totals"]["council_win_rate_all_tasks"] == 0.3333
    assert r["totals"]["council_win_rate_decisive"] == 0.5
    assert r["cost"]["calls_per_win"] == {"solo": 3.0, "council": 9.0}
    assert r["cost"]["seconds_per_win"] == {"solo": 6.0, "council": 18.0}
    assert r["routing"]["bug"]["recommend"] == "council"
    assert r["routing"]["design"]["recommend"] == "solo"
    assert r["roles"]["falsifier_flagged_then_improved"] == 1
    assert any(s.startswith("blind grader:") for s in r["drop"])
    assert "Council win rate" in rollup.render_md(r)


def test_rollup_drops_an_idle_arbiter():
    r = rollup.build_rollup([_row("u1", "bug", 1.0, 1.0, "tie")])
    assert any(s.startswith("arbiter:") for s in r["drop"])


def test_rollup_uses_latest_row_per_task():
    rows = [_row("t1", "bug", 1.0, 0.0, "solo"), dict(_row("t1", "bug", 0.0, 1.0, "council"),
                                                       ts="2026-12-31T00:00:00Z")]
    r = rollup.build_rollup(rows)
    assert r["tasks_scored"] == 1 and r["totals"]["council_wins"] == 1
    assert r["rows_total"] == 2


# --------------------------------------------------------------------------
# repo hygiene: tasks and scoreboard carry no personal data


def test_tasks_are_wellformed_and_have_no_personal_paths():
    tasks = common.load_tasks()
    assert len(tasks) >= 5
    assert {t["type"] for t in tasks} == {"bug", "design", "research"}
    ids = [t["id"] for t in tasks]
    assert len(set(ids)) == len(ids)
    for t in tasks:
        for key in ("id", "type", "title", "prompt", "answer_hint", "ground_truth",
                    "oracle", "verify", "evidence_kind"):
            assert t.get(key), f"{t['id']} missing {key}"
        blob = json.dumps(t)
        assert "/home/" not in blob and "big-zenith" not in blob
        assert t["verify"]["kind"] in verify.VERIFIERS


def test_committed_scoreboard_rows_are_valid_and_have_no_personal_data():
    path = common.SCOREBOARD
    if not path.exists():
        pytest.skip("scoreboard not generated yet")
    text = path.read_text(encoding="utf-8")
    assert "/home/" not in text and "big-zenith" not in text
    rows = common.read_rows(path)
    assert rows, "scoreboard is empty"
    required = ("schema", "ts", "task_id", "task_type", "models", "answers", "agree",
                "verification", "grader", "score", "calls_used", "time_s", "winner")
    for r in rows:
        for key in required:
            assert key in r, f"row missing {key}"
        assert r["schema"] == common.SCHEMA
        assert r["winner"] in ("council", "solo", "tie")
        assert set(r["answers"]) == {"solo", "council"}
        for arm in ("solo", "council"):
            assert "score" in r["verification"][arm]
            assert "claims" in r["verification"][arm]
        assert r["grader"]["blind"] in ({"X": "solo", "Y": "council"},
                                        {"X": "council", "Y": "solo"})
        assert r["score"]["solo"] == r["verification"]["solo"]["score"]
        assert r["score"]["council"] == r["verification"]["council"]["score"]
    assert len({r["task_id"] for r in rows}) >= 5
