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
        for needle in ("No sending to anyone except Zenith", "Never spend money",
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

    client = FakeClient()
    res = crew.run_crew("independence goal", client, cfg=cfg,
                        out_root=tmp_path / "runs", coord_dir=tmp_path / "coord",
                        run_id="crew-indep", now=T0)
    assert res["status"] == "complete"
    authors = {crew.model_family(c["model"]) for c in client.calls if c["role"] in ("helm", "forge")}
    for role in ("wraith", "receipt"):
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
    assert all(c["task_id"] == "crew-flow" for c in client.calls)
    for c in client.calls:
        if c["role"] in ("wraith", "breaker", "receipt"):
            assert "under 350 words" in c["user"], c["role"]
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
    assert claims[-1]["item"] == "crew-flow"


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
    for role in ("wraith", "receipt"):
        used = [c["model"] for c in res["calls"] if c["role"] == role and c["ok"]]
        assert used and all(crew.model_family(m) not in authors for m in used)


def test_claim_collision_refuses_to_run(cfg, tmp_path, keys):
    coord = tmp_path / "coord"
    assert zc.main(["--bot", "sentinel", "--dir", str(coord), "claim", "crew-busy",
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
