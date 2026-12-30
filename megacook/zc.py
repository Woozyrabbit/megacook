"""zc — shared-awareness CLI for the Jarvis bots (atlas, sentinel, bigz).

State lives in a coordination directory (default ``~/zenith-coord``, override
``ZC_DIR`` or ``--dir``):

  active.json     token: {"holder","since","expires","channel"}
  claims.jsonl    {"ts","bot","item","status","note"}    claimed | done | released
  board.json      {"schema":1,"bots":{bot:{"doing","since","next","last_seen"}}}
  timeline.jsonl  {"ts","bot","kind","text"}             kind: event | token | handoff
  reviews.jsonl   {"ts","bot","date","did","failed","improvement"}

Every mutation takes an exclusive flock on ``.claims.lock`` (shared with the other bots' helpers) and JSON files are replaced
atomically.  Nothing here stores secrets: callers must keep keys, codes and personal
identifiers (NI, NHS numbers) out of note/text arguments.

Identity comes from ``--bot NAME`` or ``ZC_BOT`` (atlas | sentinel | bigz); the
``active`` and ``status`` commands take the bot as an argument instead.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

BOTS = ("atlas", "sentinel", "bigz")
TOKEN_TTL_SECONDS = 1200       # 20-minute token, renewed while the chat continues
STALE_AFTER_SECONDS = 2 * 3600  # a bot not seen for 2h is flagged in the brief
CLAIM_WINDOW_SECONDS = 48 * 3600
MAX_TEXT = 400
# Fail-closed filter for free text written to the shared files: a note/text that
# looks like a password, API key, bearer token or card number is refused.
SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|api[_ -]?key|bearer|token\s*[:=]|sk-[a-z0-9]{8,}|"
    r"ghp_[a-z0-9]{10,})\b|\b(?:\d[ -]?){13,19}\b")


def _clean_text(field, value, allow_empty=False):
    """One line, <=400 chars, no secret-looking content. Returns '' when allowed to be empty."""
    text = " ".join(str(value or "").split())
    if not text:
        if allow_empty:
            return ""
        raise Usage(f"{field} must not be empty", 2)
    if len(text) > MAX_TEXT:
        raise Usage(f"{field} is longer than {MAX_TEXT} chars", 2)
    if SECRET_RE.search(text):
        raise Usage(f"{field} looks like a secret (password/key/card) — refused", 2)
    return text


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts):
    if not isinstance(ts, str):
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None


def default_dir():
    return os.environ.get("ZC_DIR") or os.path.expanduser("~/zenith-coord")


def _path(d, name):
    return os.path.join(d, name)


@contextmanager
def _lock(d, exclusive=True, create=True):
    if create:
        os.makedirs(d, exist_ok=True)
    fd = os.open(_path(d, ".claims.lock"), os.O_CREAT | os.O_RDWR, 0o664)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except ValueError:
        return default


def _write_json(path, obj):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_jsonl(path):
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return out


def _append_jsonl(path, obj):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _board(d):
    b = _read_json(_path(d, "board.json"), None)
    if not isinstance(b, dict) or not isinstance(b.get("bots"), dict):
        b = {"schema": 1, "bots": {}}
    return b


def _touch(board, bot, now):
    e = board["bots"].setdefault(bot, {"doing": None, "since": None, "next": None,
                                       "last_seen": None})
    e["last_seen"] = _iso(now)


def _bot_from(value=None):
    b = (value or os.environ.get("ZC_BOT") or os.environ.get("ZC_WHO") or "").strip().lower()
    if not b:
        raise Usage("set ZC_BOT=<atlas|sentinel|bigz> or pass --bot", 2)
    if b not in BOTS:
        raise Usage(f"unknown bot {b!r}; expected one of {', '.join(BOTS)}", 2)
    return b


class Usage(Exception):
    def __init__(self, message, code=2):
        self.code = code
        super().__init__(message)


def _trim_handoff(text):
    lines = [ln.strip() for ln in str(text).strip().splitlines() if ln.strip()]
    return "\n".join(lines[:5])


def _clean_handoff(text):
    lines = [ln for ln in str(text).strip().splitlines() if ln.strip()]
    if not lines:
        raise Usage("handoff note must not be empty", 2)
    return "\n".join(_clean_text("handoff", ln) for ln in lines[:5])


def _age(seconds):
    if seconds < 120:
        return f"{int(seconds)}s"
    if seconds < 7200:
        return f"{seconds / 60:.0f}m"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _hhmm(ts):
    dt = _parse(ts) if isinstance(ts, str) else ts
    return dt.strftime("%H:%M") if dt else "--:--"


def _one_line(text, limit=110):
    return " / ".join(str(text).replace("\r", "").splitlines()).strip()[:limit]


# ---------------------------------------------------------------- commands

def cmd_active(d, bot, channel=None, handoff=None):
    now = _now()
    with _lock(d):
        act = _read_json(_path(d, "active.json"), {}) or {}
        holder = act.get("holder")
        exp = _parse(act.get("expires"))
        live = bool(holder in BOTS and exp and exp > now)
        if live and holder != bot:
            print(f"refused: token held by {holder} until {_iso(exp)}", file=sys.stderr)
            return 3
        prev = holder if holder in BOTS and holder != bot else None
        if prev:
            if handoff:
                _append_jsonl(_path(d, "timeline.jsonl"), {
                    "ts": _iso(now), "bot": prev, "kind": "handoff",
                    "text": _clean_handoff(handoff)})
            _append_jsonl(_path(d, "timeline.jsonl"), {
                "ts": _iso(now), "bot": bot, "kind": "token",
                "text": f"token {prev} -> {bot}"})
        elif handoff:
            _append_jsonl(_path(d, "timeline.jsonl"), {
                "ts": _iso(now), "bot": bot, "kind": "handoff",
                "text": _clean_handoff(handoff)})
        since = act.get("since") if (holder == bot and act.get("since")) else _iso(now)
        chan = channel or (act.get("channel") if holder == bot else None) or "shell"
        until = now + timedelta(seconds=TOKEN_TTL_SECONDS)
        _write_json(_path(d, "active.json"), {
            "holder": bot, "since": since, "expires": _iso(until), "channel": chan})
        board = _board(d)
        _touch(board, bot, now)
        _write_json(_path(d, "board.json"), board)
    print(f"active: {bot} until {_iso(until)}")
    return 0


def cmd_claim(d, status, item, note, bot_arg=None, force=False, on_behalf=False):
    bot = _bot_from(bot_arg)
    now = _now()
    note = _clean_text("note", " ".join(note) if isinstance(note, (list, tuple)) else note,
                       allow_empty=True)
    if not item or any(ch.isspace() for ch in item):
        raise Usage("item must be one non-empty token (no spaces)", 2)
    with _lock(d):
        if status == "claimed":
            if on_behalf:
                holder, exp, live = _token_state(d, now)
                if live and holder != bot:
                    print(f"refused: token held by {holder} until {_iso(exp)}", file=sys.stderr)
                    return 11
            c, why = _guard_block(_read_jsonl(_path(d, "claims.jsonl")), item, bot, now)
            if c and not force:
                print(f"refused: {item} is {why} ({c.get('bot')} {c.get('status')} at "
                      f"{c.get('ts')}): {c.get('note', '')[:160]}", file=sys.stderr)
                return 10
            if c and force:
                note = _clean_text("note", f"takeover: {note}" if note else "takeover")
                _append_jsonl(_path(d, "timeline.jsonl"), {
                    "ts": _iso(now), "bot": bot, "kind": "takeover",
                    "text": f"takeover: {bot} claimed {item} over {c.get('bot')} "
                            f"{c.get('status')} — {note}"})
        _append_jsonl(_path(d, "claims.jsonl"), {
            "ts": _iso(now), "bot": bot, "item": item, "status": status, "note": note})
        board = _board(d)
        _touch(board, bot, now)
        _write_json(_path(d, "board.json"), board)
    print(f"{status} {item}")
    return 0


def _optional_bot(value=None):
    raw = (value or os.environ.get("ZC_BOT") or os.environ.get("ZC_WHO") or "").strip().lower()
    return raw if raw in BOTS else None


def _token_state(d, now):
    act = _read_json(_path(d, "active.json"), {}) or {}
    holder = act.get("holder")
    exp = _parse(act.get("expires"))
    live = bool(holder in BOTS and exp and exp > now)
    return holder, exp, live


def cmd_token_check(d, bot_arg=None):
    """rc 0 when no live token or the caller holds it; rc 11 when another bot holds it."""
    bot = _optional_bot(bot_arg)
    holder, exp, live = _token_state(d, _now())
    if live and holder != bot:
        print(f"refused: token held by {holder} until {_iso(exp)}", file=sys.stderr)
        return 11
    print("ok: " + (f"token held by {holder} until {_iso(exp)}" if live else "no live token"))
    return 0


def _guard_block(claims, item, bot, now):
    """Any done in the 48h window blocks (sticky — a later release does not erase it); then the
    latest line per bot: a claimed by another bot (or any claimed when the caller has no
    identity) blocks; the caller's own live claim does not."""
    cutoff = now.timestamp() - CLAIM_WINDOW_SECONDS
    latest = {}
    for c in claims:
        if c.get("item") != item:
            continue
        t = _parse(c.get("ts"))
        if not t or t.timestamp() < cutoff:
            continue
        if c.get("status") == "done":
            return c, "done"
        latest[c.get("bot")] = c
    for c in latest.values():
        if c.get("status") == "claimed" and c.get("bot") != bot:
            return c, "claimed by another bot" if bot else "claimed"
    return None, ""


def cmd_guard(d, item, bot_arg=None, on_behalf=False):
    now = _now()
    if on_behalf:
        rc = cmd_token_check(d, bot_arg)
        if rc:
            return rc
    if os.path.isdir(d):
        with _lock(d, exclusive=False, create=False):
            claims = _read_jsonl(_path(d, "claims.jsonl"))
    else:
        claims = []
    c, why = _guard_block(claims, item, _optional_bot(bot_arg), now)
    if c:
        print(f"refused: {item} is {why} ({c.get('bot')} {c.get('status')} at {c.get('ts')}): "
              f"{c.get('note', '')[:160]}", file=sys.stderr)
        return 10
    print("ok")
    return 0


class _null:
    def __enter__(self):
        return None

    def __exit__(self, *a):
        return False


def cmd_status(d, bot, doing, next_=None):
    if bot not in BOTS:
        raise Usage(f"unknown bot {bot!r}; expected one of {', '.join(BOTS)}", 2)
    now = _now()
    doing = _clean_text("doing", doing)
    if next_ is not None:
        next_ = _clean_text("next", next_)
    with _lock(d):
        board = _board(d)
        e = board["bots"].get(bot) or {}
        same = e.get("doing") == doing
        since = e.get("since") if (same and e.get("since")) else _iso(now)
        entry = {"doing": doing, "since": since,
                 "next": next_ if next_ is not None else e.get("next"),
                 "last_seen": _iso(now)}
        board["bots"][bot] = entry
        _write_json(_path(d, "board.json"), board)
    print(f"status: {bot} doing={doing!r}" + (f" next={entry['next']!r}" if entry["next"] else ""))
    return 0


def cmd_event(d, text, bot_arg=None):
    bot = _bot_from(bot_arg)
    text = _clean_text("event", " ".join(text) if isinstance(text, (list, tuple)) else text)
    now = _now()
    with _lock(d):
        _append_jsonl(_path(d, "timeline.jsonl"), {
            "ts": _iso(now), "bot": bot, "kind": "event", "text": text})
        board = _board(d)
        _touch(board, bot, now)
        _write_json(_path(d, "board.json"), board)
    print("event logged")
    return 0


def cmd_handoff(d, text, bot_arg=None):
    bot = _bot_from(bot_arg)
    note = _clean_handoff(" ".join(text) if isinstance(text, (list, tuple)) else text)
    now = _now()
    with _lock(d):
        _append_jsonl(_path(d, "timeline.jsonl"), {
            "ts": _iso(now), "bot": bot, "kind": "handoff", "text": note})
        board = _board(d)
        _touch(board, bot, now)
        _write_json(_path(d, "board.json"), board)
    print("handoff noted")
    return 0


def cmd_review(d, did, failed, improvement, bot_arg=None):
    bot = _bot_from(bot_arg)
    did = _clean_text("did", did)
    failed = _clean_text("failed", failed)
    improvement = _clean_text("improvement", improvement)
    now = _now()
    with _lock(d):
        _append_jsonl(_path(d, "reviews.jsonl"), {
            "ts": _iso(now), "bot": bot, "date": now.strftime("%Y-%m-%d"),
            "did": did, "failed": failed, "improvement": improvement})
        board = _board(d)
        _touch(board, bot, now)
        _write_json(_path(d, "board.json"), board)
    print("review logged")
    return 0


def _open_claims(claims, now):
    """Items whose most recent line in the last 48h is still 'claimed'."""
    cutoff = now.timestamp() - CLAIM_WINDOW_SECONDS
    latest = {}
    order = []
    for c in claims:
        t = _parse(c.get("ts"))
        if not t or t.timestamp() < cutoff:
            continue
        item = c.get("item")
        if item not in latest:
            order.append(item)
        latest[item] = c
    return [latest[i] for i in order if latest[i].get("status") == "claimed"]


def _compose_brief(d, now):
    act = _read_json(_path(d, "active.json"), {}) or {}
    holder = act.get("holder")
    exp = _parse(act.get("expires"))
    if holder in BOTS and exp and exp > now:
        mins = round((exp - now).total_seconds() / 60)
        token = f"token: {holder} exp {exp.strftime('%H:%M')}Z ({mins}m left)"
    elif holder in BOTS and exp:
        token = f"token: {holder} EXPIRED {exp.strftime('%H:%M')}Z"
    else:
        token = "token: none"
    board = _board(d)["bots"]
    claims = _read_jsonl(_path(d, "claims.jsonl"))
    timeline = _read_jsonl(_path(d, "timeline.jsonl"))
    today = now.strftime("%Y-%m-%d")

    stale = []
    board_lines = []
    for bot in BOTS:
        if bot not in board:
            continue
        e = board[bot] or {}
        seen = _parse(e.get("last_seen"))
        age = (now - seen).total_seconds() if seen else None
        is_stale = age is not None and age > STALE_AFTER_SECONDS
        if is_stale:
            stale.append(bot)
        board_lines.append(
            f"{bot} | doing: {str(e.get('doing') or '-')[:48]} | since {_hhmm(e.get('since'))} | "
            f"next: {str(e.get('next') or '-')[:30]} | seen "
            f"{_age(age) + ' ago' if age is not None else 'never'}"
            f"{' | STALE' if is_stale else ''}")
    lines = [f"Jarvis brief {today} {now.strftime('%H:%M')}Z | {token} | stale: "
             f"{', '.join(stale) or 'none'}"]
    lines += board_lines
    open_items = _open_claims(claims, now)
    if open_items:
        shown = ", ".join(f"{c['item']} ({c.get('bot')} {_hhmm(c.get('ts'))})"
                          for c in open_items[:4])
        more = f" +{len(open_items) - 4} more" if len(open_items) > 4 else ""
        lines.append(f"open claims: {shown}{more}")
    else:
        lines.append("open claims: none")
    # Last 10 events, but never more lines than the 15-line brief allows.
    events = timeline[-10:]
    room = max(0, 15 - len(lines))
    for ev in events[-room:] if room else []:
        kind = ev.get("kind", "event")
        tag = "" if kind == "event" else f"[{kind}] "
        lines.append(f"{_hhmm(ev.get('ts'))} {ev.get('bot', 'system')}: {tag}"
                     f"{_one_line(ev.get('text', ''), 100)}")
    return lines


def cmd_brief(d, bot_arg=None):
    now = _now()
    touch = None
    try:
        touch = _bot_from(bot_arg) if (bot_arg or os.environ.get("ZC_BOT") or os.environ.get("ZC_WHO")) else None
    except Usage:
        touch = None
    if touch and os.path.isdir(d):
        with _lock(d):
            board = _board(d)
            _touch(board, touch, now)
            _write_json(_path(d, "board.json"), board)
    if os.path.isdir(d):
        with _lock(d, exclusive=False, create=False):
            lines = _compose_brief(d, now)
    else:
        lines = [f"Jarvis brief {now.strftime('%Y-%m-%d')} {now.strftime('%H:%M')}Z | "
                 f"token: none | stale: none", "open claims: none"]
    print("\n".join(lines))
    return 0


def snapshot(directory=None):
    """Read-only board summary for /stats. Returns None when there is no directory."""
    d = directory or os.environ.get("MEGACOOK_ZC_DIR") or default_dir()
    if not os.path.isdir(d):
        return None
    try:
        with _lock(d, exclusive=False, create=False):
            act = _read_json(_path(d, "active.json"), None)
            board = _board(d)["bots"]
            claims = _read_jsonl(_path(d, "claims.jsonl"))
            timeline = _read_jsonl(_path(d, "timeline.jsonl"))
    except OSError:
        return None
    now = _now()
    exp = _parse((act or {}).get("expires"))
    active = bool((act or {}).get("holder") in BOTS and exp and exp > now)
    stale = []
    for bot, e in board.items():
        seen = _parse((e or {}).get("last_seen"))
        if seen and (now - seen).total_seconds() > STALE_AFTER_SECONDS:
            stale.append(bot)
    cutoff = now.timestamp() - CLAIM_WINDOW_SECONDS
    recent_claims = []
    for c in claims:
        t = _parse(c.get("ts"))
        if t and t.timestamp() >= cutoff:
            recent_claims.append(c)
    return {
        "dir": d,
        "active": active,
        "token": act,
        "board": board,
        "stale": stale,
        "open_claims": _open_claims(claims, now),
        "claims_last_48h": len(recent_claims),
        "events": timeline[-10:],
    }


# ---------------------------------------------------------------- CLI

def _build_parser():
    p = argparse.ArgumentParser(prog="zc", description="Jarvis shared-awareness CLI")
    p.add_argument("--dir", default=None, help="coordination directory (default ~/zenith-coord or ZC_DIR)")
    p.add_argument("--bot", default=None, help="bot identity (default ZC_BOT): atlas | sentinel | bigz")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("active", help="take or renew the 20-minute token")
    a.add_argument("bot", choices=BOTS)
    a.add_argument("--channel", default=None)
    a.add_argument("--handoff", default=None, help="5-line note from the outgoing holder")

    for name in ("claim", "done", "release"):
        c = sub.add_parser(name, help=f"write a {name} line to claims.jsonl")
        c.add_argument("item")
        c.add_argument("note", nargs="*")
        if name == "claim":
            c.add_argument("--force", action="store_true",
                           help="deliberate takeover of a guarded item; records a takeover note")
            c.add_argument("--on-behalf", action="store_true",
                           help="also require the token (exit 11 when another bot holds it)")

    s = sub.add_parser("status", help="update board.json: what a bot is doing and next")
    s.add_argument("bot", choices=BOTS)
    s.add_argument("doing")
    s.add_argument("next", nargs="?", default=None)

    e = sub.add_parser("event", help="append an event to timeline.jsonl")
    e.add_argument("text", nargs="+")

    h = sub.add_parser("handoff", help="append a handoff note to timeline.jsonl")
    h.add_argument("text", nargs="+")

    g = sub.add_parser("guard", help="exit 10 if item is claimed by another bot or done in 48h")
    g.add_argument("item")
    g.add_argument("--on-behalf", action="store_true",
                   help="also refuse (exit 11) when another bot holds a live token")

    sub.add_parser("token-check", help="exit 11 when another bot holds a live token")

    r = sub.add_parser("review", help="append a daily self-review line")
    r.add_argument("did")
    r.add_argument("failed")
    r.add_argument("improvement")

    sub.add_parser("brief", help="print the 15-line summary")
    return p


def main(argv=None):
    p = _build_parser()
    args = p.parse_args(argv)
    d = args.dir or default_dir()
    try:
        if args.cmd == "active":
            return cmd_active(d, args.bot, channel=args.channel, handoff=args.handoff)
        if args.cmd in ("claim", "done", "release"):
            status = {"claim": "claimed", "done": "done", "release": "released"}[args.cmd]
            return cmd_claim(d, status, args.item, args.note, bot_arg=args.bot,
                             force=getattr(args, "force", False),
                             on_behalf=getattr(args, "on_behalf", False))
        if args.cmd == "status":
            return cmd_status(d, args.bot, args.doing, args.next)
        if args.cmd == "event":
            return cmd_event(d, args.text, bot_arg=args.bot)
        if args.cmd == "handoff":
            return cmd_handoff(d, args.text, bot_arg=args.bot)
        if args.cmd == "guard":
            return cmd_guard(d, args.item, bot_arg=args.bot, on_behalf=args.on_behalf)
        if args.cmd == "token-check":
            return cmd_token_check(d, bot_arg=args.bot)
        if args.cmd == "review":
            return cmd_review(d, args.did, args.failed, args.improvement, bot_arg=args.bot)
        if args.cmd == "brief":
            return cmd_brief(d, bot_arg=args.bot)
    except Usage as e:
        print(f"zc: {e}", file=sys.stderr)
        return e.code
    return 2


if __name__ == "__main__":
    sys.exit(main())
