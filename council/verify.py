"""Programmatic, evidence-based verifiers for the council scoreboard tasks.

Every verifier takes (task, answer) and returns:

    {
      "ok": bool,            # the verifier itself ran
      "error": str | None,
      "score": float,        # survived claims / total claims, 0..1
      "passed": bool,        # score == 1.0
      "claims": [{"claim": str, "survived": bool, "evidence": str}, ...],
      "evidence_summary": str,
    }

The evidence is real: Node test output (b01), executed function behaviour
(b02), the live config validator (d01), the live router ranking code (r01),
and anchors re-checked in the source document (r02). Nothing here asks a
model for an opinion.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import common


class VerifyError(RuntimeError):
    """The grader could not run (never silently scored as a failed answer)."""


# --------------------------------------------------------------------------
# single-line edit (b01, b02)


def apply_line_edit(lines, line_no, old, new):
    """Apply one-line repair. Returns (new_lines, info). Raises ValueError."""
    lines = [ln.rstrip("\n") for ln in lines]
    if not isinstance(line_no, int) or isinstance(line_no, bool) or not (1 <= line_no <= len(lines)):
        raise ValueError(f"line {line_no!r} is outside 1..{len(lines)}")
    if not isinstance(new, str) or not new.strip():
        raise ValueError("'new' must be a non-empty string")

    old_s = old.strip() if isinstance(old, str) else ""
    target = line_no - 1
    matched = "line_number"
    if old_s:
        if lines[target].strip() != old_s:
            hits = [i for i, ln in enumerate(lines) if ln.strip() == old_s]
            if len(hits) == 1:
                target = hits[0]
                matched = "old_text"
            else:
                raise ValueError(
                    f"line {line_no} is {lines[target].strip()!r}, which does not match "
                    f"the supplied 'old' text, and 'old' matches {len(hits)} line(s) in the file")
    repl = new.rstrip("\n").rstrip()
    orig_ws = lines[target][: len(lines[target]) - len(lines[target].lstrip())]
    if repl and orig_ws and not repl[0].isspace():
        repl = orig_ws + repl
    out = list(lines)
    out[target] = repl
    return out, {"target_index": target, "line_number": target + 1, "matched_by": matched}


def _tap_summary(stdout):
    """Parse node TAP output: returns (tests, ok_names, not_ok_names)."""
    tests = None
    ok, bad = [], []
    for raw in stdout.splitlines():
        line = raw.strip()
        m = re.match(r"^#\s*tests\s+(\d+)$", line)
        if m:
            tests = int(m.group(1))
        m = re.match(r"^(ok|not ok)\s+\d+\s+-\s+(.*)$", line)
        if m:
            name = m.group(2).strip()
            (ok if m.group(1) == "ok" else bad).append(name)
    return tests, ok, bad


# --------------------------------------------------------------------------
# b01: JavaScript habit-lib bug, verified by running the hidden tests


def verify_bug_js_tests(task, answer):
    p = task["verify"]["params"]
    fixture = common.REPO_ROOT / p["fixture"]
    grade = common.REPO_ROOT / p["grade_test"]
    node = shutil.which("node")
    if not node:
        raise VerifyError("node is not installed; cannot run the JS grade tests")
    if not fixture.is_dir() or not grade.is_file():
        raise VerifyError(f"missing fixture ({fixture}) or grade test ({grade})")

    with tempfile.TemporaryDirectory(prefix="council-b01-") as tmp:
        wd = Path(tmp) / "habit-lib"
        shutil.copytree(fixture, wd)
        src = wd / "src" / "habits.js"
        lines = src.read_text(encoding="utf-8").splitlines()
        try:
            new_lines, info = apply_line_edit(lines, answer.get("line"), answer.get("old"), answer.get("new"))
        except ValueError as e:
            claims = [{"claim": c["claim"], "survived": False, "evidence": f"edit rejected: {e}"}
                      for c in p["claims"]]
            return _result(claims, f"edit rejected: {e}")
        src.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.update(p.get("env") or {})
        env["EVAL_WORKDIR"] = str(wd)

        base = subprocess.run([node, "--test", "--test-reporter=tap", "tests"], cwd=wd, env=env,
                              capture_output=True, text=True, timeout=120)
        _bt, bok, bbad = _tap_summary(base.stdout + "\n" + base.stderr)
        baseline_ok = base.returncode == 0 and not bbad and bool(bok)

        gr = subprocess.run([node, "--test", "--test-reporter=tap", str(grade)], cwd=wd, env=env,
                            capture_output=True, text=True, timeout=120)
        gtests, gok, gbad = _tap_summary(gr.stdout + "\n" + gr.stderr)
        passed = set(gok)

        claims = []
        for c in p["claims"]:
            names = c.get("tests") or []
            ok = bool(names) and all(n in passed for n in names) and not gbad
            detail = "ok" if ok else ("missing/failed: " + ", ".join(
                n for n in names if n not in passed) or "test output")
            claims.append({
                "claim": c["claim"],
                "survived": ok,
                "evidence": f"node --test {p['grade_test']}: {detail}"
                            + (f" (tap tests={gtests})" if gtests is not None else ""),
            })
        base_claim_ok = baseline_ok
        claims.append({
            "claim": p["baseline_claim"],
            "survived": base_claim_ok,
            "evidence": f"node --test tests/: exit={base.returncode}, ok={len(bok)}, failed={len(bbad)}",
        })
        summary = (f"edited line {info['line_number']} ({info['matched_by']}); "
                   f"grade passed {len(gok)}/{gtests if gtests is not None else '?'}, "
                   f"baseline {'green' if baseline_ok else 'RED'}")
        return _result(claims, summary)


# --------------------------------------------------------------------------
# b02: Python day_window bug, verified by executing the repaired function


def _day_window_checks(fn, checks):
    out = []
    for ch in checks:
        now = datetime.fromisoformat(ch["now"]).timestamp()
        try:
            start, end = fn(now, ch["tz"], ch["reset"])
            err = None
        except Exception as e:  # noqa: BLE001 - the candidate repair may crash
            start = end = None
            err = f"{type(e).__name__}: {e}"
        ok = True
        detail = []
        if err:
            ok = False
            detail.append(err)
        else:
            if "start_iso" in ch:
                want = datetime.fromisoformat(ch["start_iso"]).timestamp()
                if abs(start - want) > 1:
                    ok = False
                    detail.append(f"start={datetime.fromtimestamp(start, timezone.utc).isoformat()} "
                                  f"want {ch['start_iso']}")
            if "duration_s" in ch and abs((end - start) - ch["duration_s"]) > 1:
                ok = False
                detail.append(f"duration={end - start:.0f}s want {ch['duration_s']}s")
            if ch.get("contains_now") and not (start <= now < end):
                ok = False
                detail.append("window does not contain now")
        out.append((ch, ok, "; ".join(detail) if detail else "ok"))
    return out


def verify_bug_py_behaviour(task, answer):
    p = task["verify"]["params"]
    snippet = p["snippet"].splitlines()
    try:
        new_lines, info = apply_line_edit(snippet, answer.get("line"), answer.get("old"), answer.get("new"))
    except ValueError as e:
        claims = [{"claim": c["claim"], "survived": False, "evidence": f"edit rejected: {e}"}
                  for c in p["checks"]]
        return _result(claims, f"edit rejected: {e}")

    ns = {"datetime": datetime, "timedelta": timedelta, "ZoneInfo": ZoneInfo, "timezone": timezone}
    try:
        exec("\n".join(new_lines) + "\n", ns)  # noqa: S102 - repairing a pure stdlib function
        fn = ns["day_window"]
        if not callable(fn):
            raise TypeError("day_window is not callable")
        results = _day_window_checks(fn, p["checks"])
    except Exception as e:  # noqa: BLE001
        claims = [{"claim": c["claim"], "survived": False,
                   "evidence": f"edited function failed to load: {type(e).__name__}: {e}"}
                  for c in p["checks"]]
        return _result(claims, f"edited function failed to load: {type(e).__name__}: {e}")

    claims = [{"claim": ch["claim"], "survived": ok,
               "evidence": f"{ch['desc']}: {detail}"} for ch, ok, detail in results]
    green = sum(1 for _, ok, _ in results if ok)
    return _result(claims, f"edited line {info['line_number']} ({info['matched_by']}); "
                           f"{green}/{len(results)} behavioural checks pass")


# --------------------------------------------------------------------------
# d01: free-only config validation predictions, verified by the live validator


def _validate_config_text(text):
    common.ensure_repo_on_path()
    from megacook import config as cfgmod  # noqa: WPS433 - repo code under test
    try:
        cfgmod.validate(tomllib.loads(text))
        return True, ""
    except Exception as e:  # ConfigError or TOMLDecodeError
        return False, f"{type(e).__name__}: {e}"


def verify_config_predictions(task, answer):
    p = task["verify"]["params"]
    base = (common.REPO_ROOT / p["base_template"]).read_text(encoding="utf-8")
    ok_base, base_err = _validate_config_text(base)
    if not ok_base:
        raise VerifyError(f"base template does not validate: {base_err}")

    claims = []
    outcomes = {}
    for case, extra in p["cases"].items():
        accepted, err = _validate_config_text(base + extra)
        outcomes[case] = accepted
        got = answer.get(case) if isinstance(answer, dict) else None
        if not isinstance(got, dict):
            claims.append({"claim": f"{case}: predicted outcome", "survived": False,
                           "evidence": f"missing object for case {case}"})
            continue
        pred = got.get("accepted")
        kw = got.get("keyword") or ""
        if not isinstance(pred, bool):
            claims.append({"claim": f"{case}: predicted outcome", "survived": False,
                           "evidence": f"accepted={pred!r} is not a boolean"})
            continue
        if accepted:
            good = pred is True
            ev = "live config.validate(): ACCEPTED"
            if not good:
                ev += "; answer predicted refused"
        else:
            kw_ok = isinstance(kw, str) and len(kw.strip()) >= 3 and kw.strip().lower() in err.lower()
            good = pred is False and kw_ok
            ev = f"live config.validate(): REFUSED ({err})"
            if pred is not False:
                ev += "; answer predicted accepted"
            elif not kw_ok:
                ev += f"; keyword {kw!r} not found in the raised error"
        claims.append({
            "claim": f"{case}: accepted={pred} keyword={kw!r}",
            "survived": bool(good),
            "evidence": ev,
        })
    green = sum(1 for c in claims if c["survived"])
    return _result(claims, f"{green}/{len(claims)} config predictions match the live validator "
                           f"(actual: {json.dumps(outcomes, sort_keys=True)})")


# --------------------------------------------------------------------------
# r01: ranking score executed with the real Store.ranking() code


def compute_ranking_truth(p):
    common.ensure_repo_on_path()
    from megacook.store import Store  # noqa: WPS433 - repo code under test
    now = 1_800_000_000.0
    with tempfile.TemporaryDirectory(prefix="council-r01-") as tmp:
        cfg = {
            "server": {"state_dir": tmp},
            "ranking": dict(p["ranking"]),
            "providers": {},
        }
        store = Store(cfg, clock=lambda: now)
        db = sqlite3.connect(store.path)
        for mid, events in p["events"].items():
            for age, success, latency in events:
                db.execute(
                    "INSERT INTO events(model,ts,success,latency,error) VALUES(?,?,?,?,?)",
                    (f"p/{mid}", now - age, int(success), float(latency),
                     None if success else "HTTP 500"))
        db.commit()
        db.close()
        rows = store.ranking([("p", mid) for mid in p["events"]])
    return {r["id"]: r["score"] for r in rows}


def verify_ranking_scores(task, answer):
    p = task["verify"]["params"]
    truth = compute_ranking_truth(p)
    tol = float(p.get("tolerance", 0.0015))
    claims = []
    for mid in p["events"]:
        got = answer.get(mid) if isinstance(answer, dict) else None
        try:
            got_f = float(got)
            ok = abs(got_f - truth[mid]) <= tol
        except (TypeError, ValueError):
            got_f, ok = None, False
        claims.append({
            "claim": f"{mid} score = {got!r}",
            "survived": bool(ok),
            "evidence": f"Store.ranking() on a temp store: {mid}={truth[mid]:.6f} (tolerance {tol})",
        })
    want_winner = max(truth, key=lambda k: truth[k])
    got_winner = answer.get("winner") if isinstance(answer, dict) else None
    claims.append({
        "claim": f"winner = {got_winner!r}",
        "survived": got_winner == want_winner,
        "evidence": f"Store.ranking() order: {json.dumps({k: round(v, 6) for k, v in truth.items()})}",
    })
    green = sum(1 for c in claims if c["survived"])
    return _result(claims, f"{green}/{len(claims)} ranking values match live Store.ranking()")


# --------------------------------------------------------------------------
# r02: facts checked against the source document (anchors re-read every run)


def _dig(obj, dotted):
    cur = obj
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _norm_set(value):
    if isinstance(value, str):
        value = [x.strip() for x in re.split(r"[,\n/]| and ", value) if x.strip()]
    if not isinstance(value, list):
        return None
    return {re.sub(r"[^a-z0-9]", "", str(x).lower()) for x in value if str(x).strip()}


def verify_doc_facts(task, answer):
    p = task["verify"]["params"]
    doc_path = common.REPO_ROOT / p["doc"]
    if not doc_path.is_file():
        raise VerifyError(f"source document missing: {doc_path}")
    doc = doc_path.read_text(encoding="utf-8")
    missing = [a for a in p["anchors"] if a not in doc]
    if missing:
        raise VerifyError(f"source document changed: anchors missing {missing}")

    claims = []
    for fact in p["facts"]:
        got = _dig(answer, fact["key"]) if isinstance(answer, dict) else None
        op = fact["op"]
        if op == "eq_int":
            try:
                ok = int(str(got).strip().replace(",", "").replace("_", "")) == fact["expect"]
            except (TypeError, ValueError):
                ok = False
        elif op == "contains_ci":
            ok = isinstance(got, str) and fact["expect"].lower() in got.lower()
        elif op == "set_eq":
            got_set = _norm_set(got)
            ok = got_set == _norm_set(fact["expect"])
        else:
            raise VerifyError(f"unknown fact op {op}")
        claims.append({
            "claim": f"{fact['key']} = {got!r}",
            "survived": bool(ok),
            "evidence": f"{p['doc']}: anchor {fact['anchor']!r} present; expected {fact['expect']!r}",
        })
    green = sum(1 for c in claims if c["survived"])
    return _result(claims, f"{green}/{len(claims)} facts match {p['doc']} (anchors verified)")


# --------------------------------------------------------------------------


VERIFIERS = {
    "bug_js_tests": verify_bug_js_tests,
    "bug_py_behaviour": verify_bug_py_behaviour,
    "config_predictions": verify_config_predictions,
    "ranking_scores": verify_ranking_scores,
    "doc_facts": verify_doc_facts,
}


def _result(claims, summary):
    total = len(claims)
    survived = sum(1 for c in claims if c["survived"])
    score = round(survived / total, 4) if total else 0.0
    return {
        "ok": True,
        "error": None,
        "score": score,
        "passed": total > 0 and survived == total,
        "claims": claims,
        "evidence_summary": summary,
    }


def verify(task, answer):
    """Run the task's programmatic verifier. Never raises for a bad answer."""
    if answer is None:
        fn = VERIFIERS[task["verify"]["kind"]]
        # still run the verifier: it reports each claim as failed against an empty answer
        try:
            return fn(task, {})
        except VerifyError as e:
            return {"ok": False, "error": str(e), "score": 0.0, "passed": False,
                    "claims": [], "evidence_summary": ""}
    fn = VERIFIERS[task["verify"]["kind"]]
    try:
        return fn(task, answer)
    except VerifyError as e:
        return {"ok": False, "error": str(e), "score": 0.0, "passed": False,
                "claims": [], "evidence_summary": ""}
    except Exception as e:  # noqa: BLE001 - verifier crash is a grader error, never a pass
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "score": 0.0, "passed": False,
                "claims": [], "evidence_summary": ""}


# --------------------------------------------------------------------------
# agreement between the two arms (same answer or not)


def answer_key(task, answer):
    """Canonical comparison key for 'did the two arms agree?' (None if invalid)."""
    if not isinstance(answer, dict):
        return None
    kind = task["verify"]["kind"]
    try:
        if kind in ("bug_js_tests", "bug_py_behaviour"):
            line = answer.get("line")
            new = answer.get("new")
            if not isinstance(line, int) or isinstance(line, bool) or not isinstance(new, str):
                return None
            return ("edit", line, re.sub(r"\s+", " ", new.strip()))
        if kind == "config_predictions":
            cases = task["verify"]["params"]["cases"]
            return ("cfg",) + tuple(
                (c, bool((answer.get(c) or {}).get("accepted")),
                 str((answer.get(c) or {}).get("keyword", "")).strip().lower())
                for c in sorted(cases))
        if kind == "ranking_scores":
            models = sorted(task["verify"]["params"]["events"])
            return ("rank",) + tuple(
                round(float(answer.get(m)), 3) for m in models) + (str(answer.get("winner")),)
        if kind == "doc_facts":
            parts = []
            for f in task["verify"]["params"]["facts"]:
                v = _dig(answer, f["key"])
                if isinstance(v, list):
                    v = sorted(str(x).lower() for x in v)
                parts.append((f["key"], str(v).lower().strip()))
            return ("facts",) + tuple(parts)
    except Exception:  # noqa: BLE001
        return None
    return None
