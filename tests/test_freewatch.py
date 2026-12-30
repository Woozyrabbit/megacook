"""Tests for the free-model catalogue watch (megacook.freewatch)."""
import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

from megacook import config, freewatch
from megacook.config import FREE_IDS, validate
from megacook.opencode_workers import DEFAULT_MODEL_PRIORITY

REPO = Path(__file__).resolve().parent.parent
OR = "recursive/flint-v1.1:free"


# ------------------------------------------------------------------ payloads


def payloads(or_ids=(), nv_ids=(), gem_ids=(), zen_ids=()):
    return {
        "openrouter": {"data": [
            {"id": i, "pricing": {"prompt": "0", "completion": "0"}} for i in or_ids]},
        "nvidia": {"data": [{"id": i, "object": "model"} for i in nv_ids]},
        "gemini": {"models": [
            {"name": "models/" + i, "supportedGenerationMethods": ["generateContent"]}
            for i in gem_ids]},
        "zen": {"data": [
            {"id": i, "type": "chat",
             "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}}
            for i in zen_ids]},
    }


def fake_fetch(data):
    def fetch(name, env=None, timeout=25.0):
        value = data[name]
        if isinstance(value, Exception):
            raise value
        return value
    return fetch


# ---------------------------------------------------------------- extraction


def test_openrouter_needs_free_suffix_valid_shape_and_zero_price():
    payload = {"data": [
        {"id": "a/b:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "a/paid:free", "pricing": {"prompt": "0.1", "completion": "0"}},
        {"id": "~a/latest:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "a/paid-model", "pricing": {"prompt": "1", "completion": "2"}},
        {"id": "a/no-price:free"},
    ]}
    ids, skipped = freewatch._extract_openrouter(payload)
    assert ids == ["a/b:free"]
    assert "pricing is not zero" in skipped["a/paid:free"]
    assert "not a valid openrouter allowlist id" in skipped["~a/latest:free"]
    assert "pricing is not zero" in skipped["a/no-price:free"]
    assert "a/paid-model" not in skipped


def test_nvidia_catalogue_carries_no_pricing_so_every_id_is_a_candidate():
    ids, skipped = freewatch._extract_nvidia({"data": [{"id": "x/y"}, {"id": "z/w"}, {}]})
    assert ids == ["x/y", "z/w"]
    assert skipped == {}


def test_gemini_keeps_generate_content_chat_models_and_drops_non_chat_families():
    payload = {"models": [
        {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-2.5-flash-preview-tts",
         "supportedGenerationMethods": ["countTokens", "generateContent"]},
        {"name": "models/gemini-embedding-001", "supportedGenerationMethods": ["embedContent"]},
        {"name": "models/gemini-nano-banana-3",
         "supportedGenerationMethods": ["generateContent"]},
        {"name": "models/gemini-2.5-pro",
         "supportedGenerationMethods": ["generateContent", "countTokens"]},
    ]}
    ids, skipped = freewatch._extract_gemini(payload)
    assert ids == ["gemini-2.5-flash", "gemini-2.5-pro"]
    assert set(skipped) == {"gemini-2.5-flash-preview-tts", "gemini-nano-banana-3"}


def test_zen_requires_zero_cost_and_chat_type():
    payload = {"data": [
        {"id": "free-chat", "type": "chat",
         "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}},
        {"id": "paid-chat", "type": "chat",
         "cost": {"text": {"input": {"price": 0.2}, "output": {"price": 0}}}},
        {"id": "free-decision", "type": "decision",
         "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}},
        {"id": "no-cost", "type": "chat"},
    ]}
    ids, skipped = freewatch._extract_zen(payload)
    assert ids == ["free-chat"]
    assert "not a chat model (type=decision)" in skipped["free-decision"]
    assert "paid-chat" not in skipped and "no-cost" not in skipped


# ----------------------------------------------------------------- allowlist


def test_allowlist_reads_template_free_ids_priority_and_live_config(tmp_path):
    live = tmp_path / "live.toml"
    live.write_text(
        "[providers.openrouter]\n"
        "[[providers.openrouter.models]]\n"
        'id = "live/only:free"\nfree = true\n', encoding="utf-8")
    allowed = freewatch.allowlist(repo_root=REPO, live_config=live)
    assert OR in allowed["openrouter"] and "live/only:free" in allowed["openrouter"]
    assert set(FREE_IDS["nvidia"]) <= allowed["nvidia"]
    assert "gemini-3.5-flash-lite" in allowed["gemini"]
    assert allowed["zen"] == set(DEFAULT_MODEL_PRIORITY)


def test_fetch_source_missing_key_is_a_watch_error_without_network():
    with pytest.raises(freewatch.WatchError, match="NVIDIA_API_KEY"):
        freewatch.fetch_source("nvidia", env={})
    with pytest.raises(freewatch.WatchError, match="GEMINI_API_KEY"):
        freewatch.fetch_source("gemini", env={})


# ------------------------------------------------------------- run + state


def test_first_run_records_baseline_then_proposes_only_appeared(tmp_path):
    baseline = payloads(or_ids=[OR], nv_ids=["nvidia/nemotron-3-ultra-550b-a55b"],
                        gem_ids=["gemini-3.5-flash-lite"], zen_ids=list(DEFAULT_MODEL_PRIORITY))
    r1 = freewatch.run(tmp_path, fetch=fake_fetch(baseline), repo_root=REPO, env={})
    assert r1["first_run"] is True
    assert r1["propose"] == {}
    assert r1["sources"]["openrouter"]["new"] == []
    assert (tmp_path / "state.json").is_file()
    assert (tmp_path / "last-report.txt").is_file()

    r2 = freewatch.run(tmp_path, fetch=fake_fetch(baseline), repo_root=REPO, env={})
    assert r2["first_run"] is False
    assert r2["propose"] == {}

    grown = payloads(or_ids=[OR, "new/model:free"], nv_ids=["nvidia/nemotron-3-ultra-550b-a55b"],
                     gem_ids=["gemini-3.5-flash-lite"], zen_ids=list(DEFAULT_MODEL_PRIORITY))
    r3 = freewatch.run(tmp_path, fetch=fake_fetch(grown), repo_root=REPO, env={})
    assert r3["propose"] == {"openrouter": ["new/model:free"]}
    assert r3["sources"]["openrouter"]["new"] == ["new/model:free"]

    # the id is proposed once: the next run has it in the snapshot
    r4 = freewatch.run(tmp_path, fetch=fake_fetch(grown), repo_root=REPO, env={})
    assert r4["propose"] == {}


def test_failed_fetch_fails_closed_and_keeps_the_previous_snapshot(tmp_path):
    good = payloads(or_ids=[OR], nv_ids=["a/b"], zen_ids=[DEFAULT_MODEL_PRIORITY[0]])
    freewatch.run(tmp_path, fetch=fake_fetch(good), repo_root=REPO, env={})
    bad = payloads(or_ids=[OR], nv_ids=["a/b"], zen_ids=[DEFAULT_MODEL_PRIORITY[0]])
    bad["nvidia"] = freewatch.WatchError("nvidia: catalogue fetch failed (URLError)")
    r = freewatch.run(tmp_path, fetch=fake_fetch(bad), repo_root=REPO, env={})
    assert r["sources"]["nvidia"]["ok"] is False
    assert "nvidia" not in r["propose"]
    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert state["seen"]["nvidia"] == ["a/b"]  # old snapshot kept, not emptied


def test_report_text_names_unavailable_sources_and_backlog(tmp_path):
    data = payloads(or_ids=[OR], nv_ids=["a/b"], gem_ids=["gemini-3.5-flash-lite"],
                    zen_ids=list(DEFAULT_MODEL_PRIORITY))
    data["gemini"] = freewatch.WatchError("gemini: GEMINI_API_KEY is not set")
    report = freewatch.run(tmp_path, fetch=fake_fetch(data), repo_root=REPO, env={})
    text = freewatch.render_report(report)
    assert "gemini      UNAVAILABLE  gemini: GEMINI_API_KEY is not set" in text
    assert "new (1)" in text and "a/b" in text


# --------------------------------------------------------- proposal edits


def test_render_proposal_adds_valid_config_blocks_for_openrouter_and_gemini():
    edits = freewatch.render_proposal(
        REPO, {"openrouter": ["new/model:free"], "gemini": ["gemini-9.9-flash"]})
    text = edits["megacook/config.toml"]
    cfg = validate(tomllib.loads(text))
    ors = {m["id"]: m for m in cfg["providers"]["openrouter"]["models"]}
    assert "new/model:free" in ors and ors["new/model:free"]["free"] is True
    assert ors["new/model:free"]["enabled"] is False
    assert ors["new/model:free"]["rpm"] == ors[OR]["rpm"]
    gems = [m["id"] for m in cfg["providers"]["gemini"]["models"]]
    assert gems[-1] == "gemini-9.9-flash"
    assert cfg["providers"]["gemini"]["models"][-1]["enabled"] is False


def test_render_proposal_nvidia_touches_free_ids_template_and_pinned_test(monkeypatch):
    new_id = "nvidia/new-model-1"
    edits = freewatch.render_proposal(REPO, {"nvidia": [new_id]})
    assert set(edits) == {"megacook/config.toml", "megacook/config.py",
                          "tests/test_nvidia_provider.py"}
    compile(edits["megacook/config.py"], "config.py", "exec")
    monkeypatch.setitem(config.FREE_IDS, "nvidia",
                        frozenset(set(FREE_IDS["nvidia"]) | {new_id}))
    cfg = validate(tomllib.loads(edits["megacook/config.toml"]))
    nv = [m["id"] for m in cfg["providers"]["nvidia"]["models"]]
    assert nv[-1] == new_id
    test_text = edits["tests/test_nvidia_provider.py"]
    assert f'    "{new_id}",\n)' in test_text


def test_render_proposal_zen_appends_to_the_priority_tuple():
    edits = freewatch.render_proposal(REPO, {"zen": ["brand-new-free"]})
    text = edits["megacook/opencode_workers.py"]
    compile(text, "opencode_workers.py", "exec")
    assert '    "brand-new-free",\n)' in text


# ------------------------------------------------------------------ open_pr


def _fake_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "megacook").mkdir(parents=True)
    (repo / "tests").mkdir(parents=True)
    for rel in ("megacook/config.toml", "megacook/config.py", "megacook/opencode_workers.py",
                "tests/test_nvidia_provider.py"):
        shutil.copy(REPO / rel, repo / rel)
    return repo


def _fake_cmd(calls, wt_src, pr_url="https://github.com/woozyrabbit123/megacook/pull/4242",
              test_rc=0):
    def cmd(argv, cwd, env=None, timeout=300.0):
        calls.append(argv)
        if argv[:3] == ["git", "worktree", "add"]:
            wt = Path(argv[5])
            (wt / "megacook").mkdir(parents=True)
            (wt / "tests").mkdir()
            for rel in ("megacook/config.toml", "megacook/config.py",
                        "megacook/opencode_workers.py", "tests/test_nvidia_provider.py"):
                shutil.copy(wt_src / rel, wt / rel)
                (wt / rel).chmod(0o644)  # the source config.toml is read-only by design
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[0] == "py" and "-m" in argv and "pytest" in argv:
            return subprocess.CompletedProcess(argv, test_rc, "", "1 failed")
        if len(argv) > 2 and argv[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, "[]", "")
        if len(argv) > 2 and argv[1:3] == ["pr", "create"]:
            return subprocess.CompletedProcess(argv, 0, pr_url + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")
    return cmd


def test_open_proposal_opens_a_draft_pr_and_never_merges(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    calls = []
    monkeypatch.setattr(freewatch, "_cmd", _fake_cmd(calls, repo))
    report = {"run": "2026-12-30T00:00:00Z", "sources": {
        "openrouter": {"verification": "price_zero"}}}
    url, err = freewatch.open_proposal(repo, {"openrouter": ["new/model:free"]}, report,
                                       branch="allowlist-watch-test", run_tests=False)
    assert err is None
    assert url == "https://github.com/woozyrabbit123/megacook/pull/4242"
    create = [c for c in calls if c[1:3] == ["pr", "create"]][0]
    assert "--draft" in create and "--head" in create
    assert create[create.index("--head") + 1] == "Woozyrabbit:allowlist-watch-test"
    push = [c for c in calls if "push" in c][0]
    assert "HEAD:refs/heads/allowlist-watch-test" in push
    flat = " ".join(" ".join(c) for c in calls)
    assert "merge" not in flat
    head_pos = push.index("HEAD:refs/heads/allowlist-watch-test")
    assert "main" not in push[head_pos]


def test_open_proposal_is_idempotent_when_the_branch_already_has_a_pr(tmp_path,
                                                                        monkeypatch):
    repo = _fake_repo(tmp_path)
    calls = []
    inner = _fake_cmd(calls, repo)

    def cmd(argv, cwd, env=None, timeout=300.0):
        calls.append(argv)
        if argv[1:3] == ["pr", "list"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"url": "https://x/1"}]), "")
        return inner(argv, cwd, env, timeout)

    monkeypatch.setattr(freewatch, "_cmd", cmd)
    url, err = freewatch.open_proposal(repo, {"openrouter": ["a/b:free"]}, {},
                                       branch="allowlist-watch-test", run_tests=False)
    assert (url, err) == ("https://x/1", None)
    assert not any(c[1:3] == ["pr", "create"] for c in calls)


def test_open_proposal_withholds_when_the_tests_fail(tmp_path, monkeypatch):
    repo = _fake_repo(tmp_path)
    calls = []
    monkeypatch.setattr(freewatch, "_cmd", _fake_cmd(calls, repo, test_rc=1))
    url, err = freewatch.open_proposal(repo, {"openrouter": ["a/b:free"]}, {},
                                       branch="allowlist-watch-test", test_python="py",
                                       run_tests=True)
    assert url is None and "withheld" in err
    assert not any(c[1:3] == ["pr", "create"] for c in calls)
    assert not any("push" in c for c in calls)


def test_include_backlog_proposes_the_whole_current_diff(tmp_path):
    data = payloads(or_ids=[OR, "new/model:free"], zen_ids=list(DEFAULT_MODEL_PRIORITY))
    report = freewatch.run(tmp_path, fetch=fake_fetch(data), repo_root=REPO, env={},
                           include_backlog=True)
    assert report["mode"] == "backlog"
    assert report["propose"] == {"openrouter": ["new/model:free"]}
