"""megacook vibe INTAKE helpers: prompt building, normalisation, run loop."""
import copy
import json

import pytest

from megacook.vibe import (
    VibeError,
    normalise_intake,
    run_intake,
    stage_candidates,
    validate_intake,
)
from megacook.vibe.intake import INTAKE_SCHEMA, INTAKE_SYSTEM, build_intake_messages

INTAKE_OK = {
    "summary": "A habit tracker that stores daily ticks in the browser.",
    "assumptions": [
        {"text": "Where habits are stored", "default": "browser localStorage",
         "why": "no backend requested"},
    ],
    "questions": [],
}


class FakeClient:
    """Deterministic free-model stub that records every call."""

    def __init__(self, replies):
        self.replies = replies if isinstance(replies, list) else [replies]
        self.calls = []

    def complete(self, role, model, messages, task_id):
        self.calls.append({"stage": role, "model": model, "task_id": task_id,
                           "system": messages[0]["content"], "user": messages[1]["content"]})
        value = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if isinstance(value, Exception):
            raise value
        if isinstance(value, str):
            return value, model
        return json.dumps(value), model


# ---------------------------------------------------------------------------
# build_intake_messages
# ---------------------------------------------------------------------------

def test_build_intake_messages_has_system_and_user_with_request_and_schema():
    msgs = build_intake_messages("Build a habit tracker")
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[0]["content"] == INTAKE_SYSTEM
    assert "Build a habit tracker" in msgs[1]["content"]
    assert INTAKE_SCHEMA in msgs[1]["content"]
    assert "REJECTED" not in msgs[1]["content"]


def test_build_intake_messages_appends_repair_text_when_given():
    msgs = build_intake_messages("Build a habit tracker", "Your previous reply was REJECTED. Fix it.")
    assert len(msgs) == 2
    assert msgs[1]["content"].endswith("Your previous reply was REJECTED. Fix it.")
    assert "\n\nYour previous reply was REJECTED. Fix it." in msgs[1]["content"]


def test_build_intake_messages_ignores_empty_repair_text():
    base = build_intake_messages("Build a habit tracker")
    assert build_intake_messages("Build a habit tracker", "") == base
    assert build_intake_messages("Build a habit tracker", None) == base


# ---------------------------------------------------------------------------
# normalise_intake
# ---------------------------------------------------------------------------

def test_normalise_intake_assigns_ids_and_trims_whitespace():
    out = normalise_intake({
        "summary": "  Habit tracker.  ",
        "assumptions": [
            {"text": "  Storage  ", "default": " localStorage ", "why": "  no backend "},
            {"text": "Stack", "default": "HTML"},
        ],
        "questions": [
            {"question": "  Sync?  ", "changes_build": True, "why": " adds backend "},
        ],
    })
    assert out["summary"] == "Habit tracker."
    assert [a["id"] for a in out["assumptions"]] == ["A-1", "A-2"]
    assert out["assumptions"][0] == {
        "id": "A-1", "text": "Storage", "default": "localStorage", "why": "no backend"}
    assert out["assumptions"][1]["why"] == ""
    assert [q["id"] for q in out["questions"]] == ["Q-1"]
    assert out["questions"][0] == {
        "id": "Q-1", "question": "Sync?", "changes_build": True, "why": "adds backend"}
    assert out["dropped_questions"] == []
    assert out["status"] == "needs_input"


def test_normalise_intake_drops_non_build_changing_questions_without_ids():
    out = normalise_intake({
        "summary": "Habit tracker.",
        "assumptions": [],
        "questions": [
            {"question": "Sync?", "changes_build": True, "why": "adds backend"},
            {"question": "Dark mode?", "changes_build": False, "why": "preference"},
            {"question": "Colour?", "changes_build": False},
        ],
    })
    assert [q["id"] for q in out["questions"]] == ["Q-1"]
    assert [q["question"] for q in out["dropped_questions"]] == ["Dark mode?", "Colour?"]
    assert all("id" not in q for q in out["dropped_questions"])
    assert out["dropped_questions"][1]["why"] == ""
    assert out["dropped_questions"][1]["changes_build"] is False


def test_normalise_intake_status_ready_when_no_build_changing_questions():
    out = normalise_intake(copy.deepcopy(INTAKE_OK))
    assert out["status"] == "ready"
    assert out["questions"] == []
    assert out["dropped_questions"] == []


def test_normalise_intake_tolerates_missing_and_null_lists_and_non_string_why():
    out = normalise_intake({
        "summary": "Habit tracker.",
        "assumptions": [
            {"text": "Storage", "default": "localStorage", "why": 42},
            {"text": "Stack", "default": "HTML", "why": None},
        ],
        "questions": None,
    })
    assert out["assumptions"][0]["why"] == ""
    assert out["assumptions"][1]["why"] == ""
    assert out["questions"] == []
    assert out["status"] == "ready"

    no_lists = normalise_intake({"summary": "Habit tracker."})
    assert no_lists["assumptions"] == []
    assert no_lists["questions"] == []
    assert no_lists["dropped_questions"] == []
    assert no_lists["status"] == "ready"


def test_normalise_intake_coerces_truthiness_and_preserves_missing_flag_as_dropped():
    out = normalise_intake({
        "summary": "Habit tracker.",
        "assumptions": [],
        "questions": [
            {"question": "Sync?", "changes_build": "yes", "why": "adds backend"},
            {"question": "Maybe?", "why": "unspecified"},
        ],
    })
    assert [q["question"] for q in out["questions"]] == ["Sync?"]
    assert out["questions"][0]["changes_build"] is True
    assert [q["question"] for q in out["dropped_questions"]] == ["Maybe?"]
    assert out["dropped_questions"][0]["changes_build"] is False


# ---------------------------------------------------------------------------
# run_intake
# ---------------------------------------------------------------------------

def test_run_intake_rejects_empty_or_missing_request_without_calling_model(cfg):
    client = FakeClient(INTAKE_OK)
    calls = []
    for bad in ("", "   ", None):
        with pytest.raises(VibeError) as exc:
            run_intake(bad, client, cfg, calls=calls, task_id="run-1")
        assert "request is empty" in str(exc.value)
    assert client.calls == []
    assert calls == []


def test_run_intake_returns_normalised_intake_with_request_model_and_calls(cfg):
    client = FakeClient(copy.deepcopy(INTAKE_OK))
    calls = []
    out = run_intake("  Build a habit tracker  ", client, cfg, calls=calls, task_id="run-42")

    assert out["summary"] == INTAKE_OK["summary"]
    assert out["status"] == "ready"
    assert [a["id"] for a in out["assumptions"]] == ["A-1"]
    assert out["request"] == "Build a habit tracker"  # stripped
    assert out["model"]
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["stage"] == "intake"
    assert call["task_id"] == "run-42:intake:r1"
    assert "Build a habit tracker" in call["user"]
    assert call["system"] == INTAKE_SYSTEM
    assert calls and calls[0]["stage"] == "intake" and calls[0]["ok"] is True


def test_run_intake_sends_validation_errors_back_and_accepts_repaired_reply(cfg):
    broken = copy.deepcopy(INTAKE_OK)
    broken["summary"] = ""
    client = FakeClient([broken, INTAKE_OK])
    calls = []
    out = run_intake("Build a habit tracker", client, cfg, calls=calls, task_id="run-r")

    assert out["status"] == "ready"
    assert len(client.calls) == 2
    assert client.calls[1]["task_id"] == "run-r:intake:r2"
    assert "REJECTED" in client.calls[1]["user"]
    assert "summary" in client.calls[1]["user"]
    assert all(c["stage"] == "intake" for c in calls)


def test_run_intake_fails_closed_after_max_rounds_with_invalid_output(cfg):
    broken = copy.deepcopy(INTAKE_OK)
    broken["summary"] = ""
    client = FakeClient(broken)
    calls = []
    with pytest.raises(VibeError) as exc:
        run_intake("Build a habit tracker", client, cfg, calls=calls, task_id="run-bad",
                   max_rounds=2)
    msg = str(exc.value)
    assert "failed validation after 2 round" in msg
    assert "summary" in msg
    assert len(client.calls) == 2


def test_run_intake_repairs_unparseable_json_reply(cfg):
    client = FakeClient(["not json at all", INTAKE_OK])
    calls = []
    out = run_intake("Build a habit tracker", client, cfg, calls=calls, task_id="run-json")
    assert out["status"] == "ready"
    assert len(client.calls) == 2
    assert "not valid JSON" in client.calls[1]["user"]


def test_run_intake_fails_when_client_always_errors(cfg):
    client = FakeClient([VibeError("router unreachable for intake")])
    calls = []
    with pytest.raises(VibeError) as exc:
        run_intake("Build a habit tracker", client, cfg, calls=calls, task_id="run-err")
    assert "no free model answered for intake" in str(exc.value)
    # every free candidate is tried once, then the stage fails closed
    assert len(client.calls) == len(stage_candidates("intake", cfg)) >= 1
    assert all(c["stage"] == "intake" for c in client.calls)
    assert calls and all(c["ok"] is False for c in calls)


def test_run_intake_requires_a_configured_free_model(cfg):
    no_free = copy.deepcopy(cfg)
    for pcfg in (no_free.get("providers") or {}).values():
        if isinstance(pcfg, dict):
            for m in pcfg.get("models") or []:
                if isinstance(m, dict):
                    m["free"] = False
    client = FakeClient(INTAKE_OK)
    calls = []
    with pytest.raises(VibeError) as exc:
        run_intake("Build a habit tracker", client, no_free, calls=calls, task_id="run-none")
    assert "no configured free model" in str(exc.value)
    assert client.calls == []


def test_validate_intake_accepts_normalised_shape_and_rejects_non_object():
    assert validate_intake(INTAKE_OK) == []
    assert validate_intake(normalise_intake(INTAKE_OK)) == []
    assert validate_intake(["not", "an", "object"]) == ["top-level JSON must be an object"]
    assert validate_intake(None) == ["top-level JSON must be an object"]
