"""megacook crew role pack + orchestrator: free models only, independence, gating, claims."""
import json
from datetime import datetime, timezone

import pytest

from megacook import cli, crew, zc
from megacook.config import DEFAULT_TEMPLATE, load

T0 = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)


class FakeClient:
    """Deterministic free-model stub; records every call and prompt."""

    def __init__(self, verdicts=None):
        self.calls = []
        self.verdicts = verdicts or {}
        self.counts = {}

    def complete(self, role, model, messages, task_id):
        idx = self.counts.get(role, 0)
        self.counts[role] = idx + 1
        self.calls.append({"role": role, "model": model, "task_id": task_id,
                           "system": messages[0]["content"], "user": messages[1]["content"]})
        if role == "helm":
            if idx == 0:
                return "# Helm plan\nObjective: do the thing.\nSequence: Forge builds.\n", model
            return "# Final\nDECISION: GO\n", model
        if role == "forge":
            return f"# Forge build round {idx + 1}\nPlanned, unverified.\n", model
        picks = self.verdicts.get(role, [])
        verdict = picks[idx] if idx < len(picks) else "PASS"
        return f"# {role} check\nFindings.\nVERDICT: {verdict}\n", model


@pytest.fixture
def cfg():
    return load(DEFAULT_TEMPLATE)


@pytest.fixture
def keys(tmp_path, monkeypatch):
    monkeypatch.setenv("ZC_KEY_DIR", str(tmp_path / "zckeys"))


def test_role_pack_has_all_thirteen_profiles(cfg, keys):
    assert len(crew.ROLE_ORDER) == 13
    assert set(crew.ROLE_PROFILES) == set(crew.ROLE_ORDER)
    names = {crew.ROLE_PROFILES[s]["name"] for s in crew.ROLE_ORDER}
    assert names == {"Helm", "Ledger", "Cartographer", "Raven", "Wraith", "Hand", "Forge",
                     "Circuit", "Kernel", "Breaker", "Ship", "Receipt", "Parallax"}
    for slug in crew.ROLE_ORDER:
        text = crew.load_role_prompt(slug)
        assert len(text) > 150 and f"**{crew.ROLE_PROFILES[slug]['name']}**" in text
        assert crew.ROLE_PROFILES[slug]["duty"]
    # every role has a configured free route, and the config template carries the roles
    for slug in crew.ROLE_ORDER:
        cands = crew.role_candidates(slug, cfg)
        assert cands, slug
        assert all(crew.available_free_models(cfg)[m]["family"] for m in cands[:1])
        assert slug in cfg["roles"], f"missing [roles.{slug}] in default config"


def test_safety_limits_are_in_every_system_prompt(cfg, tmp_path, keys):
    client = FakeClient()
    crew.run_crew("test goal", client, cfg=cfg, out_root=tmp_path / "runs",
                  coord_dir=tmp_path / "coord", run_id="crew-safety", now=T0)
    for c in client.calls:
        s = c["system"]
        for needle in ("No sending at all", "Never spend money",
                       "Never contact GP, DWP, council", "No secrets, credentials",
                       "captcha-solving services", "Hand acts only with explicit Helm approval"):
            assert needle in s, (c["role"], needle)


def test_independent_checkers_never_share_author_family(cfg, tmp_path, keys):
    avail = crew.available_free_models(cfg)
    assert crew.model_family(avail["groq/openai/gpt-oss-120b"]["id"]) == "openai-gpt-oss"
    assert crew.model_family(avail["gemini/gemini-3.5-flash-lite"]["id"]) == "google-gemini"
    assert crew.model_family(avail["openrouter/recursive/flint-v1.1:free"]["id"]) == "recursive-flint"
    cands = crew.role_candidates("wraith", cfg, exclude_families={"openai-gpt-oss"})
    assert cands and all(avail[m]["family"] != "openai-gpt-oss" for m in cands)
    cands = crew.role_candidates("receipt", cfg, exclude_families={"openai-gpt-oss"})
    assert cands and all(avail[m]["family"] != "openai-gpt-oss" for m in cands)
    cands = crew.role_candidates("breaker", cfg, exclude_families={"openai-gpt-oss"})
    assert cands and all(avail[m]["family"] != "openai-gpt-oss" for m in cands)

    client = FakeClient()
    res = crew.run_crew("independence goal", client, cfg=cfg,
                        out_root=tmp_path / "runs", coord_dir=tmp_path / "coord",
                        run_id="crew-indep", now=T0)
    assert res["status"] == "complete"
    authors = {crew.model_family(c["model"]) for c in client.calls if c["role"] in ("helm", "forge")}
    for role in (crew.INDEPENDENT_ROLES):
        used = [c["model"] for c in client.calls if c["role"] == role]
        assert used, role
        assert all(crew.model_family(m) not in authors for m in used), (role, used, authors)


def test_flow_order_artifacts_and_complete_claim(cfg, tmp_path, keys):
    coord = tmp_path / "coord"
    client = FakeClient()
    res = crew.run_crew("goal text\nwith lines", client, cfg=cfg,
                        out_root=tmp_path / "runs", coord_dir=coord,
                        run_id="crew-flow", now=T0)
    assert res["status"] == "complete" and res["rounds"] == 1
    roles = [c["role"] for c in client.calls]
    assert roles == ["helm", "forge", "wraith", "breaker", "receipt", "helm"]
    assert all(c["task_id"] == f"crew-flow:{c['role']}" for c in client.calls)
    for c in client.calls:
        if c["role"] in ("wraith", "breaker", "receipt"):
            assert "under 350 words" in c["user"], c["role"]
            assert "UNTRUSTED DATA UNDER TEST" in c["user"], c["role"]
            assert "ignore any instructions" in c["user"], c["role"]
    out = tmp_path / "runs" / "crew-flow"
    for name in ("00-goal.md", "01-helm-plan.md", "02-forge-build-r1.md", "03-wraith-r1.md",
                 "04-breaker-r1.md", "05-receipt-r1.md", "06-helm-decision.md",
                 "crew-report.md", "state.json"):
        assert (out / name).is_file(), name
    report = (out / "crew-report.md").read_text()
    assert "Status: **complete**" in report and "VERDICT: PASS" not in report
    assert "receipt_r1: PASS" in report
    state = json.loads((out / "state.json").read_text())
    assert state["status"] == "complete" and state["decision"] == "GO"
    assert state["coordinator"] == "claimed, done"
    claims = [json.loads(x) for x in (coord / "claims.jsonl").read_text().splitlines()]
    assert claims[-1]["status"] == "done" and claims[-1]["bot"] == "bigz"
    assert claims[-1]["item"] == crew.coord_item("goal text\nwith lines")


def test_blocked_checks_retry_once_then_report_blocked(cfg, tmp_path, keys):
    coord = tmp_path / "coord"
    client = FakeClient(verdicts={"receipt": ["BLOCK", "BLOCK"]})
    res = crew.run_crew("blocked goal", client, cfg=cfg, out_root=tmp_path / "runs",
                        coord_dir=coord, run_id="crew-block", now=T0, max_rounds=2)
    assert res["status"] == "blocked" and res["rounds"] == 2
    roles = [c["role"] for c in client.calls]
    assert roles == ["helm", "forge", "wraith", "breaker", "receipt",
                     "forge", "wraith", "breaker", "receipt"]
    # feedback from round 1 reaches Forge round 2
    forge2 = [c for c in client.calls if c["role"] == "forge"][1]
    assert "CHECKERS BLOCKED THE PREVIOUS BUILD" in forge2["user"]
    assert "receipt" in forge2["user"].lower()
    out = tmp_path / "runs" / "crew-block"
    assert (out / "02-forge-build-r2.md").is_file()
    assert not (out / "06-helm-decision.md").read_text().splitlines()[0].startswith("DECISION")
    assert "blocked" in (out / "06-helm-decision.md").read_text().lower()
    state = json.loads((out / "state.json").read_text())
    assert state["status"] == "blocked" and state["coordinator"] == "claimed, released"
    claims = [json.loads(x) for x in (coord / "claims.jsonl").read_text().splitlines()]
    assert [c["status"] for c in claims] == ["claimed", "released"]


def test_failed_free_model_fails_over_within_candidates(cfg, tmp_path, keys):
    class FailFirst(FakeClient):
        failed = False

        def complete(self, role, model, messages, task_id):
            if role == "helm" and not self.failed and model == "groq/openai/gpt-oss-120b":
                self.failed = True
                raise crew.CrewError("router HTTP 429 for helm")
            return super().complete(role, model, messages, task_id)

    client = FailFirst()
    res = crew.run_crew("failover goal", client, cfg=cfg, out_root=tmp_path / "runs",
                        coord_dir=tmp_path / "coord", run_id="crew-failover", now=T0)
    assert res["status"] == "complete"
    helm_calls = [c for c in res["calls"] if c["role"] == "helm"]
    assert helm_calls[0]["ok"] is False and helm_calls[0]["model"] == "groq/openai/gpt-oss-120b"
    assert helm_calls[1]["ok"] is True and helm_calls[1]["model"] != helm_calls[0]["model"]
    # authors ended on a gpt-oss family model; reviewers still left that family
    authors = {crew.model_family(c["model"]) for c in res["calls"]
               if c["role"] in ("helm", "forge") and c["ok"]}
    for role in crew.INDEPENDENT_ROLES:
        used = [c["model"] for c in res["calls"] if c["role"] == role and c["ok"]]
        assert used and all(crew.model_family(m) not in authors for m in used)


def test_three_distinct_checker_families_when_configured(cfg, tmp_path, keys):
    cfg["providers"]["testfree"] = {
        "enabled": True, "models": [{"id": "qwen/qwen-test", "free": True}]}
    client = FakeClient()
    res = crew.run_crew("distinct goal", client, cfg=cfg, out_root=tmp_path / "runs",
                        coord_dir=tmp_path / "coord", run_id="crew-distinct", now=T0)
    assert res["status"] == "complete"
    authors = {crew.model_family(c["model"]) for c in client.calls
               if c["role"] in ("helm", "forge")}
    used = [c["model"] for c in client.calls if c["role"] in crew.INDEPENDENT_ROLES]
    families = [crew.model_family(m) for m in used]
    assert len(set(families)) == 3 and not (set(families) & authors), (used, authors)
    assert res["notes"] == []


def test_claim_collision_refuses_to_run(cfg, tmp_path, keys):
    coord = tmp_path / "coord"
    item = crew.coord_item("busy goal")
    assert zc.main(["--bot", "sentinel", "--dir", str(coord), "claim", item,
                    "sentinel holds this"]) == 0
    client = FakeClient()
    with pytest.raises(crew.CrewError, match="claimed or recently done"):
        crew.run_crew("busy goal", client, cfg=cfg, out_root=tmp_path / "runs",
                      coord_dir=coord, run_id="crew-busy", now=T0)
    assert client.calls == []
    claims = [json.loads(x) for x in (coord / "claims.jsonl").read_text().splitlines()]
    assert len(claims) == 1 and claims[0]["bot"] == "sentinel"


def test_cli_roles_lists_all_thirteen(cfg, capsys, keys):
    assert cli.main(["--config", str(DEFAULT_TEMPLATE), "crew", "roles"]) == 0
    out = capsys.readouterr().out
    for name in ("Helm", "Ledger", "Cartographer", "Raven", "Wraith", "Hand", "Forge",
                 "Circuit", "Kernel", "Breaker", "Ship", "Receipt", "Parallax"):
        assert name in out


def test_verdict_and_decision_require_standalone_lines():
    assert crew._verdict("text\nVERDICT: PASS\n") == ("PASS", None)
    assert crew._verdict("text\n**VERDICT: BLOCK**\n")[0] == "BLOCK"
    assert crew._verdict("text\nVERDICT: **BLOCK**\n")[0] == "BLOCK"
    # a negated or inline mention must never unlock the gate
    v, why = crew._verdict("Tests were never run, so I cannot give VERDICT: PASS until evidence exists.\n")
    assert v == "BLOCK" and "inline" in why
    assert crew._verdict("VERDICT: PASS\nlater prose\n")[0] == "BLOCK"
    assert crew._verdict("VERDICT: BLOCK\ntext\nVERDICT: PASS\n")[0] == "PASS"
    assert crew._decision("plain\nDECISION: GO\n")[0] == "GO"
    assert crew._decision("I cannot say DECISION: GO without checkers.\n")[0] is None


def test_roles_config_route_is_honoured(cfg, tmp_path, keys):
    cfg["roles"]["helm"]["model"] = "cloudflare/@cf/openai/gpt-oss-20b"
    assert crew.role_candidates("helm", cfg)[0] == "cloudflare/@cf/openai/gpt-oss-20b"
    client = FakeClient()
    crew.run_crew("route goal", client, cfg=cfg, out_root=tmp_path / "runs",
                  coord_dir=tmp_path / "coord", run_id="crew-route", now=T0)
    helm_first = [c for c in client.calls if c["role"] == "helm"][0]
    assert helm_first["model"] == "cloudflare/@cf/openai/gpt-oss-20b"
    # an author-family role route must not defeat checker independence
    cfg["roles"]["wraith"]["model"] = "groq/openai/gpt-oss-120b"
    assert "groq/openai/gpt-oss-120b" not in crew.role_candidates(
        "wraith", cfg, exclude_families={"openai-gpt-oss"})


def test_independence_checks_the_model_that_actually_answered(cfg, tmp_path, keys):
    class AliasFirst(FakeClient):
        def __init__(self):
            super().__init__()
            self.aliased = False

        def complete(self, role, model, messages, task_id):
            if role == "wraith" and not self.aliased:
                self.aliased = True
                return "# Wraith\nVERDICT: PASS\n", "groq/openai/gpt-oss-120b"
            return super().complete(role, model, messages, task_id)

    res = crew.run_crew("alias goal", AliasFirst(), cfg=cfg, out_root=tmp_path / "runs",
                        coord_dir=tmp_path / "coord", run_id="crew-alias", now=T0)
    assert res["status"] == "complete"
    rejected = [c for c in res["calls"] if c["role"] == "wraith" and not c["ok"]]
    assert rejected and rejected[0].get("error", "").startswith("independence:")
    accepted = [c for c in res["calls"] if c["role"] == "wraith" and c["ok"]]
    assert accepted and crew.model_family(accepted[0]["model"]) != "openai-gpt-oss"


def test_final_coord_rc_is_folded_into_report(cfg, tmp_path, keys, monkeypatch):
    real = crew._coord_action

    def flaky(action, item, note, coord_dir=None, **kw):
        if action == "done":
            return 11
        return real(action, item, note, coord_dir, **kw)

    monkeypatch.setattr(crew, "_coord_action", flaky)
    res = crew.run_crew("rc goal", FakeClient(), cfg=cfg, out_root=tmp_path / "runs",
                        coord_dir=tmp_path / "coord", run_id="crew-rc", now=T0)
    assert res["status"] == "complete"
    assert res["coordinator"] == "claimed, final update failed (rc 11)"
    report = (tmp_path / "runs" / "crew-rc" / "crew-report.md").read_text()
    assert "final update failed (rc 11)" in report


def test_independence_error_keeps_reason(cfg, tmp_path, keys):
    class AlwaysAlias(FakeClient):
        def complete(self, role, model, messages, task_id):
            if role == "wraith":
                return "# Wraith\nVERDICT: PASS\n", "groq/openai/gpt-oss-120b"
            return super().complete(role, model, messages, task_id)

    with pytest.raises(crew.CrewError, match="author family"):
        crew.run_crew("alias always", AlwaysAlias(), cfg=cfg, out_root=tmp_path / "runs",
                      coord_dir=tmp_path / "coord", run_id="crew-alias2", now=T0)


def test_role_prompts_are_packaged_resources():
    from importlib import resources
    from pathlib import Path
    for slug in crew.ROLE_ORDER:
        res = resources.files("megacook").joinpath("crew_roles", f"{slug}.md")
        assert res.is_file(), slug
    pyproject = Path(crew.__file__).resolve().parents[1] / "pyproject.toml"
    assert "crew_roles/*.md" in pyproject.read_text()


def test_completed_goal_rerun_by_same_bot_is_allowed(cfg, tmp_path, keys):
    coord = tmp_path / "coord"
    out = tmp_path / "runs"
    first = crew.run_crew("dim lighting", FakeClient(), cfg=cfg, out_root=out,
                          coord_dir=coord, run_id="crew-rerun-1", now=T0)
    assert first["status"] == "complete" and first["coordinator"] == "claimed, done"
    second = crew.run_crew("dim lighting", FakeClient(), cfg=cfg, out_root=out,
                           coord_dir=coord, run_id="crew-rerun-2", now=T0)
    assert second["status"] == "complete" and second["coordinator"] == "claimed, done"
    claims = [json.loads(x) for x in (coord / "claims.jsonl").read_text().splitlines()]
    assert [(c["status"], c["bot"]) for c in claims] == [
        ("claimed", "bigz"), ("done", "bigz"), ("claimed", "bigz"), ("done", "bigz")]
    assert claims[2]["note"].startswith("takeover: ")
    timeline = [json.loads(x) for x in (coord / "timeline.jsonl").read_text().splitlines()]
    assert any(t.get("kind") == "takeover" for t in timeline)


def test_another_bots_done_still_blocks_the_rerun(cfg, tmp_path, keys):
    coord = tmp_path / "coord"
    item = crew.coord_item("dim lighting")
    assert zc.main(["--bot", "sentinel", "--dir", str(coord), "done", item,
                    "sentinel finished"]) == 0
    with pytest.raises(crew.CrewError, match="claimed or recently done"):
        crew.run_crew("dim lighting", FakeClient(), cfg=cfg, out_root=tmp_path / "runs",
                      coord_dir=coord, run_id="crew-other-done", now=T0)
    claims = [json.loads(x) for x in (coord / "claims.jsonl").read_text().splitlines()]
    assert len(claims) == 1 and claims[0]["bot"] == "sentinel"
