"""zc CLI: token, claims, board, timeline, stale detection, handoff, guard, review."""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

from megacook import zc

T0 = datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)


def isot(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def zcenv(tmp_path, monkeypatch):
    d = tmp_path / "coord"
    clock = {"t": T0}
    monkeypatch.setenv("ZC_DIR", str(d))
    monkeypatch.delenv("ZC_BOT", raising=False)
    monkeypatch.delenv("ZC_WHO", raising=False)
    monkeypatch.delenv("MEGACOOK_ZC_DIR", raising=False)
    monkeypatch.setattr(zc, "_now", lambda: clock["t"])
    return d, clock


def jl(path):
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def test_active_take_renew_refuse_and_handoff(zcenv, monkeypatch):
    d, clock = zcenv
    assert zc.main(["--dir", str(d), "active", "bigz"]) == 0
    act = json.loads((d / "active.json").read_text())
    assert act == {"holder": "bigz", "since": isot(T0), "expires": isot(T0 + timedelta(minutes=20)),
                   "channel": "shell"}

    # Another bot is refused while the token is live.
    assert zc.main(["--dir", str(d), "active", "sentinel"]) == 3
    assert json.loads((d / "active.json").read_text())["holder"] == "bigz"

    # Same holder renews: since stays, expiry moves.
    clock["t"] = T0 + timedelta(minutes=10)
    assert zc.main(["--dir", str(d), "active", "bigz"]) == 0
    act = json.loads((d / "active.json").read_text())
    assert act["since"] == isot(T0) and act["expires"] == isot(T0 + timedelta(minutes=30))

    # Expired: another bot takes over and the outgoing holder's note goes on the timeline.
    clock["t"] = T0 + timedelta(minutes=31)
    handoff = "in the middle of the GP SAR\nwatch for reply\nnext: megacook queue"
    assert zc.main(["--dir", str(d), "active", "sentinel", "--channel", "telegram",
                    "--handoff", handoff]) == 0
    act = json.loads((d / "active.json").read_text())
    assert act["holder"] == "sentinel" and act["channel"] == "telegram"
    tl = jl(d / "timeline.jsonl")
    assert tl[-2] == {"ts": isot(clock["t"]), "bot": "bigz", "kind": "handoff", "text": handoff}
    assert tl[-1]["kind"] == "token" and tl[-1]["text"] == "token bigz -> sentinel"


def test_claim_done_release_and_guard(zcenv, monkeypatch):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "bigz")
    assert zc.main(["--dir", str(d), "claim", "uc-journal-2026-12-29", "draft", "ready"]) == 0
    c = jl(d / "claims.jsonl")[-1]
    assert c == {"ts": isot(T0), "bot": "bigz", "item": "uc-journal-2026-12-29",
                 "status": "claimed", "note": "draft ready"}
    assert json.loads((d / "board.json").read_text())["bots"]["bigz"]["last_seen"] == isot(T0)

    # guard only trips on done lines
    assert zc.main(["--dir", str(d), "guard", "uc-journal-2026-12-29"]) == 0
    assert zc.main(["--dir", str(d), "done", "uc-journal-2026-12-29", "posted shot x"]) == 0
    assert zc.main(["--dir", str(d), "guard", "uc-journal-2026-12-29"]) == 10
    assert zc.main(["--dir", str(d), "guard", "something-else"]) == 0

    clock["t"] = T0 + timedelta(hours=49)
    assert zc.main(["--dir", str(d), "guard", "uc-journal-2026-12-29"]) == 0

    # release is a claim line too
    assert zc.main(["--dir", str(d), "release", "gp-sar", "dropped"]) == 0
    assert jl(d / "claims.jsonl")[-1]["status"] == "released"

    # unknown identity is refused with code 2
    monkeypatch.delenv("ZC_BOT")
    assert zc.main(["--dir", str(d), "claim", "x", "y"]) == 2


def test_status_updates_board_and_keeps_since_while_doing_is_same(zcenv):
    d, clock = zcenv
    assert zc.main(["--dir", str(d), "status", "atlas", "watching mail", "10:45 sweep"]) == 0
    b = json.loads((d / "board.json").read_text())["bots"]["atlas"]
    assert b == {"doing": "watching mail", "since": isot(T0), "next": "10:45 sweep",
                 "last_seen": isot(T0)}

    clock["t"] = T0 + timedelta(minutes=5)
    assert zc.main(["--dir", str(d), "status", "atlas", "watching mail"]) == 0
    b = json.loads((d / "board.json").read_text())["bots"]["atlas"]
    assert b["since"] == isot(T0) and b["last_seen"] == isot(clock["t"])
    assert b["next"] == "10:45 sweep"  # kept when omitted

    clock["t"] = T0 + timedelta(minutes=6)
    assert zc.main(["--dir", str(d), "status", "atlas", "building zc", "PR 13"]) == 0
    b = json.loads((d / "board.json").read_text())["bots"]["atlas"]
    assert b["doing"] == "building zc" and b["since"] == isot(clock["t"])
    assert b["next"] == "PR 13"


def test_event_and_handoff_lines(zcenv, monkeypatch):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "event", "wired", "the", "check"]) == 0
    tl = jl(d / "timeline.jsonl")
    assert tl[-1] == {"ts": isot(T0), "bot": "sentinel", "kind": "event",
                      "text": "wired the check"}
    # handoff keeps at most 5 lines
    six = "\n".join(f"line {i}" for i in range(1, 7))
    assert zc.main(["--dir", str(d), "handoff", six]) == 0
    h = jl(d / "timeline.jsonl")[-1]
    assert h["kind"] == "handoff" and h["bot"] == "sentinel"
    assert h["text"] == "\n".join(f"line {i}" for i in range(1, 6))


def test_brief_has_at_most_15_lines_and_flags_stale_bots(zcenv, monkeypatch, capsys):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "bigz")
    zc.main(["--dir", str(d), "active", "bigz"])
    zc.main(["--dir", str(d), "status", "bigz", "building zc", "PR 13"])
    zc.main(["--dir", str(d), "status", "sentinel", "mail round", "next tick"])
    zc.main(["--dir", str(d), "status", "atlas", "chatting to Zenith", "11:00"])
    for i in range(12):
        clock["t"] = T0 + timedelta(seconds=30 * i)
        zc.main(["--dir", str(d), "event", f"event number {i}"])
    zc.main(["--dir", str(d), "claim", "open-item", "started"])
    zc.main(["--dir", str(d), "claim", "finished-item", "ok"])
    zc.main(["--dir", str(d), "done", "finished-item", "done"])
    # make sentinel stale (3h since last_seen)
    b = json.loads((d / "board.json").read_text())
    b["bots"]["sentinel"]["last_seen"] = isot(T0 - timedelta(hours=3))
    (d / "board.json").write_text(json.dumps(b))
    capsys.readouterr()
    assert zc.main(["--dir", str(d), "brief"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) <= 15
    assert "token: bigz" in out[0] and "stale: sentinel" in out[0]
    assert any(ln.startswith("sentinel") and "STALE" in ln for ln in out)
    assert any(ln.startswith("open claims:") and "open-item" in ln and "finished-item" not in ln
               for ln in out)
    assert any("event number 11" in ln for ln in out)
    assert not any("event number 0" in ln for ln in out)


def test_review_and_snapshot_for_stats(zcenv, monkeypatch, router):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "bigz")
    assert zc.main(["--dir", str(d), "review", "did a", "failed b", "improve c"]) == 0
    r = jl(d / "reviews.jsonl")[-1]
    assert r == {"ts": isot(T0), "bot": "bigz", "date": "2026-12-29",
                 "did": "did a", "failed": "failed b", "improvement": "improve c"}

    zc.main(["--dir", str(d), "active", "bigz"])
    zc.main(["--dir", str(d), "claim", "open-x", "note"])
    snap = zc.snapshot(d)
    assert snap["active"] is True and snap["token"]["holder"] == "bigz"
    assert snap["board"]["bigz"]["last_seen"] == isot(T0)
    assert [c["item"] for c in snap["open_claims"]] == ["open-x"]
    assert snap["claims_last_48h"] == 1

    stats = router.stats()
    assert stats["jarvis"]["token"]["holder"] == "bigz"

    monkeypatch.setenv("ZC_DIR", str(d.parent / "missing"))
    assert router.stats()["jarvis"] is None


def test_parallel_claims_are_serialized(zcenv, monkeypatch):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "bigz")
    codes = []

    def worker(i):
        codes.append(zc.main(["--dir", str(d), "claim", f"item-{i}", "note"]))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert codes == [0] * 12
    lines = jl(d / "claims.jsonl")
    assert len(lines) == 12
    assert sorted(x["item"] for x in lines) == sorted(f"item-{i}" for i in range(12))
    # board.json was rewritten atomically each time and stays valid JSON
    assert json.loads((d / "board.json").read_text())["bots"]["bigz"]["last_seen"]


def test_guard_blocks_another_bots_open_claim_but_not_own(zcenv, monkeypatch, capsys):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "bigz")
    assert zc.main(["--dir", str(d), "claim", "lift-item", "mine"]) == 0
    # own live claim does not block the claimer
    assert zc.main(["--dir", str(d), "guard", "lift-item"]) == 0
    # another bot's claim in the window does
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "guard", "lift-item"]) == 10
    # after the claimer releases, it is clear again
    monkeypatch.setenv("ZC_BOT", "bigz")
    assert zc.main(["--dir", str(d), "release", "lift-item", "dropped"]) == 0
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "guard", "lift-item"]) == 0
    # without an identity any live claim blocks (fail closed)
    monkeypatch.delenv("ZC_BOT")
    assert zc.main(["--dir", str(d), "claim", "other-item", "x"]) == 2
    assert zc.main(["--dir", str(d), "claim", "other-item", "x"]) == 2


def test_token_check_and_on_behalf_guard(zcenv, monkeypatch):
    d, clock = zcenv
    assert zc.main(["--dir", str(d), "active", "atlas"]) == 0
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "token-check"]) == 11
    # even a clear item is refused on-behalf while another bot holds the token
    assert zc.main(["--dir", str(d), "guard", "fresh-item", "--on-behalf"]) == 11
    monkeypatch.setenv("ZC_BOT", "atlas")
    assert zc.main(["--dir", str(d), "token-check"]) == 0
    assert zc.main(["--dir", str(d), "guard", "fresh-item", "--on-behalf"]) == 0
    # once the token expires, anyone passes
    clock["t"] = T0 + timedelta(minutes=21)
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "token-check"]) == 0
    assert zc.main(["--dir", str(d), "guard", "fresh-item", "--on-behalf"]) == 0


def test_secret_shaped_text_is_refused_everywhere(zcenv, monkeypatch, capsys):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "bigz")
    assert zc.main(["--dir", str(d), "claim", "card-item", "card 4111111111111111 ready"]) == 2
    assert zc.main(["--dir", str(d), "claim", "pw-item", "password is hunter2"]) == 2
    assert zc.main(["--dir", str(d), "event", "token=abcdef123"]) == 2
    assert zc.main(["--dir", str(d), "handoff", "sk-test12345678 leaked"]) == 2
    assert zc.main(["--dir", str(d), "review", "did", "failed", "api key in log"]) == 2
    assert not (d / "claims.jsonl").exists()
    assert not (d / "timeline.jsonl").exists()
    assert not (d / "reviews.jsonl").exists()
    # ordinary notes still pass, and an empty note is allowed
    assert zc.main(["--dir", str(d), "claim", "ok-item", "ordinary note"]) == 0
    assert zc.main(["--dir", str(d), "claim", "ok-item2"]) == 0
    # over-long text is refused
    assert zc.main(["--dir", str(d), "claim", "long-item", "x" * 401]) == 2


def test_claim_enforces_guard_atomically_and_force_takes_over(zcenv, monkeypatch):
    d, clock = zcenv
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "claim", "shared-item", "sentinel first"]) == 0
    monkeypatch.setenv("ZC_BOT", "bigz")
    n0 = len(jl(d / "claims.jsonl"))
    assert zc.main(["--dir", str(d), "claim", "shared-item", "bigz sneaks in"]) == 10
    assert len(jl(d / "claims.jsonl")) == n0          # nothing written on refusal
    assert zc.main(["--dir", str(d), "claim", "--force", "shared-item", "deliberate"]) == 0
    last = jl(d / "claims.jsonl")[-1]
    assert last["note"].startswith("takeover: ") and "deliberate" in last["note"]
    assert jl(d / "timeline.jsonl")[-1]["kind"] == "takeover"

    # a done blocks everyone, including the bot that did it, and stays sticky
    assert zc.main(["--dir", str(d), "done", "done-item", "finished"]) == 0
    assert zc.main(["--dir", str(d), "claim", "done-item", "again"]) == 10
    assert zc.main(["--dir", str(d), "release", "done-item", "oops"]) == 0
    assert zc.main(["--dir", str(d), "claim", "done-item", "again"]) == 10
    clock["t"] = T0 + timedelta(hours=49)
    assert zc.main(["--dir", str(d), "claim", "done-item", "next window"]) == 0


def test_claim_on_behalf_requires_the_token(zcenv, monkeypatch):
    d, clock = zcenv
    assert zc.main(["--dir", str(d), "active", "atlas"]) == 0
    monkeypatch.setenv("ZC_BOT", "sentinel")
    assert zc.main(["--dir", str(d), "claim", "--on-behalf", "job-a", "send"]) == 11
    assert not (d / "claims.jsonl").exists()
    monkeypatch.setenv("ZC_BOT", "atlas")
    assert zc.main(["--dir", str(d), "claim", "--on-behalf", "job-a", "send"]) == 0
