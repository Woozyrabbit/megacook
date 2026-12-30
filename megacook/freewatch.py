"""Free-model catalogue watch: diff the free catalogues against the allowlist.

Run daily (``python3 -m megacook.freewatch --propose``).  It reads the four
catalogues megacook routes from, extracts the ids each one shows as free,
diffs them against megacook's free allowlist (the ``config.toml`` template,
``config.FREE_IDS``, ``opencode_workers.DEFAULT_MODEL_PRIORITY`` and an
optional deployed config) and writes a JSON + text report.

How "free" is decided per source (the catalogue must say so — a name is not
proof; Nous's ``:free`` ids billed a paid balance):

- ``openrouter``  id ends ``:free`` AND every pricing field is zero;
- ``nvidia``      the build.nvidia.com developer endpoint is the free trial
  tier (rate-limited only; its catalogue carries no pricing);
- ``gemini``      the catalogue carries no pricing: ``generateContent`` models
  outside non-chat families are reported *unverified*;
- ``zen``         ``type == "chat"`` AND text input/output price == 0.

A proposal is a **draft** pull request that adds ids to the allowlist.  It is
built only for ids that appeared in a catalogue since the previous snapshot
(the first run records a baseline) and are not allowlisted already.  Nothing
is ever merged: the branch is pushed and ``gh pr create --draft`` is called and
a reviewer decides.  Any fetch, parse, validation or test failure fails closed:
no proposal is opened and the report says why.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from . import config as _config
from . import opencode_workers

SCHEMA = "megacook.freewatch/1"

USER_AGENT = "megacook-freewatch/1 (catalogue diff)"

# openrouter ids the router accepts (same shape as config.check_free).
OR_ID = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:free")

# Gemini families that are not chat completions (images, speech, music, video,
# search, embeddings, robots, decisions).  Kept narrow: anything that passes is
# reported as an unverified candidate, never allowlisted automatically.
NON_CHAT_GEMINI = re.compile(
    r"(tts|image|transcribe|audio|live|lyria|nano-banana|robotics|antigravity|"
    r"deep-research|computer-use|embedding|decision)",
    re.IGNORECASE,
)

SOURCES = {
    "openrouter": {
        "provider": "openrouter",
        "url": "https://openrouter.ai/api/v1/models",
        "key_env": None,
        "auth": None,
        "free": "price_zero",
    },
    "nvidia": {
        "provider": "nvidia",
        "url": "https://integrate.api.nvidia.com/v1/models",
        "key_env": "NVIDIA_API_KEY",
        "auth": "bearer",
        "free": "provider_policy",
    },
    "gemini": {
        "provider": "gemini",
        "url": "https://generativelanguage.googleapis.com/v1beta/models",
        "key_env": "GEMINI_API_KEY",
        "auth": "x-goog-api-key",
        "free": "unverified",
    },
    "zen": {
        "provider": "zen",
        "url": "https://opencode.ai/zen/v1/models",
        "key_env": None,
        "auth": None,
        "free": "price_zero",
    },
}

# Provider name used by the config allowlist -> catalogue source name.
PROVIDER_SOURCE = {"openrouter": "openrouter", "nvidia": "nvidia",
                   "gemini": "gemini", "zen": "zen"}

DEFAULT_GIT_NAME = "woozyrabbit123"
DEFAULT_GIT_EMAIL = "199810671+woozyrabbit123@users.noreply.github.com"
DEFAULT_UPSTREAM = "woozyrabbit123/megacook"
DEFAULT_HEAD_OWNER = "Woozyrabbit"


class WatchError(RuntimeError):
    """A catalogue could not be read; that source fails closed for the run."""


# ------------------------------------------------------------------ fetching


def _headers(source, env):
    h = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    key_env = source.get("key_env")
    if key_env:
        key = str((env or {}).get(key_env) or "").strip()
        if not key:
            raise WatchError(f"{key_env} is not set")
        if source.get("auth") == "x-goog-api-key":
            h["x-goog-api-key"] = key
        else:
            h["Authorization"] = "Bearer " + key
    return h


def fetch_source(name, env=None, timeout=25.0):
    """GET one catalogue and return the parsed JSON body.

    Error messages never contain the URL query or the key.
    """
    source = SOURCES[name]
    try:
        req = urllib.request.Request(str(source["url"]), headers=_headers(source, env))
    except WatchError as exc:
        raise WatchError(f"{name}: {exc}") from exc
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise WatchError(f"{name}: catalogue fetch failed ({type(exc).__name__})") from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise WatchError(f"{name}: catalogue is not JSON") from exc


# ---------------------------------------------------------------- extraction


def _zero(pricing):
    """True when every price field present is zero and prompt/completion exist."""
    if not isinstance(pricing, dict) or "prompt" not in pricing or "completion" not in pricing:
        return False
    for value in pricing.values():
        try:
            if float(value) != 0:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _extract_openrouter(payload):
    ids, skipped = [], {}
    for m in payload.get("data") or []:
        mid = m.get("id") if isinstance(m, dict) else None
        if not isinstance(mid, str) or not mid.endswith(":free"):
            continue
        if not OR_ID.fullmatch(mid):
            skipped[mid] = "not a valid openrouter allowlist id (owner/name:free)"
        elif not _zero(m.get("pricing")):
            skipped[mid] = "pricing is not zero"
        else:
            ids.append(mid)
    return ids, skipped


def _extract_nvidia(payload):
    ids = []
    for m in payload.get("data") or []:
        mid = m.get("id") if isinstance(m, dict) else None
        if isinstance(mid, str) and mid:
            ids.append(mid)
    return ids, {}


def _extract_gemini(payload):
    ids, skipped = [], {}
    for m in payload.get("models") or []:
        if not isinstance(m, dict):
            continue
        name = m.get("name") or ""
        if not isinstance(name, str) or not name:
            continue
        mid = name[len("models/"):] if name.startswith("models/") else name
        methods = m.get("supportedGenerationMethods") or []
        if "generateContent" not in methods:
            continue
        if NON_CHAT_GEMINI.search(mid):
            skipped[mid] = "non-chat family"
            continue
        ids.append(mid)
    return ids, skipped


def _extract_zen(payload):
    ids, skipped = [], {}
    for m in payload.get("data") or []:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not isinstance(mid, str) or not mid:
            continue
        cost = m.get("cost")
        if not isinstance(cost, dict):
            cost = {}
        text = cost.get("text")
        if not isinstance(text, dict):
            text = {}
        ti = text.get("input")
        if not isinstance(ti, dict):
            ti = {}
        to = text.get("output")
        if not isinstance(to, dict):
            to = {}
        inp = ti.get("price")
        out = to.get("price")
        if inp != 0 or out != 0:
            continue  # metered (or price unknown): not free
        if m.get("type") != "chat":
            skipped[mid] = f"not a chat model (type={m.get('type')})"
            continue
        ids.append(mid)
    return ids, skipped


EXTRACTORS = {
    "openrouter": _extract_openrouter,
    "nvidia": _extract_nvidia,
    "gemini": _extract_gemini,
    "zen": _extract_zen,
}


# ----------------------------------------------------------------- allowlist


def allowlist(repo_root=None, live_config=None):
    """provider -> set of allowlisted ids.

    Reads the repo allowlist (config.toml template models, config.FREE_IDS, the
    opencode Zen priority order) and, when given, a deployed config.toml.
    """
    root = Path(repo_root).expanduser() if repo_root else Path(__file__).resolve().parent.parent
    out = {"openrouter": set(), "nvidia": set(), "gemini": set(), "zen": set()}
    with (root / "megacook" / "config.toml").open("rb") as fh:
        cfg = tomllib.load(fh)
    for name in ("openrouter", "nvidia", "gemini"):
        for m in (cfg.get("providers", {}).get(name, {}).get("models") or []):
            if isinstance(m, dict) and isinstance(m.get("id"), str):
                out[name].add(m["id"])
    for mid in _config.FREE_IDS.get("nvidia", ()):
        out["nvidia"].add(mid)
    out["zen"].update(opencode_workers.DEFAULT_MODEL_PRIORITY)
    if live_config:
        with Path(live_config).expanduser().open("rb") as fh:
            live = tomllib.load(fh)
        for name in ("openrouter", "nvidia", "gemini"):
            for m in (live.get("providers", {}).get(name, {}).get("models") or []):
                if isinstance(m, dict) and isinstance(m.get("id"), str):
                    out[name].add(m["id"])
    return out


# ------------------------------------------------------------ state + report


def load_state(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("seen"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"schema": SCHEMA, "seen": {}}


def run(state_dir, *, env=None, live_config=None, repo_root=None, timeout=25.0, fetch=None,
        include_backlog=False):
    """Fetch every catalogue, diff against the allowlist, save state + report.

    Fail-closed: a source that cannot be fetched keeps its previous snapshot
    (never treated as an empty catalogue).  Proposals default to ids that
    *appeared* since the previous snapshot; ``include_backlog=True`` proposes
    the whole current diff instead (every free id not yet allowlisted).
    """
    fetch = fetch or fetch_source
    env = _config.env_with_file(env)
    sd = Path(state_dir).expanduser()
    sd.mkdir(parents=True, exist_ok=True)
    prev = load_state(sd / "state.json")
    prev_seen = prev.get("seen") or {}
    allowed = allowlist(repo_root=repo_root, live_config=live_config)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    report = {"schema": SCHEMA, "run": now, "first_run": not bool(prev_seen),
              "mode": "backlog" if include_backlog else "appeared",
              "sources": {}, "propose": {}}
    seen = {}
    for name, ids in prev_seen.items():
        if isinstance(ids, list):
            seen[name] = ids
    for name, source in SOURCES.items():
        try:
            payload = fetch(name, env, timeout)
            ids, skipped = EXTRACTORS[name](payload)
        except WatchError as exc:
            report["sources"][name] = {"ok": False, "error": str(exc)}
            continue
        ids = sorted(set(ids))
        allowed_ids = allowed[source["provider"]]
        new = sorted(set(ids) - allowed_ids)
        gone = sorted(allowed_ids - set(ids))
        before = prev_seen.get(name)
        appeared = [] if not isinstance(before, list) else sorted(set(ids) - set(before))
        report["sources"][name] = {
            "ok": True, "verification": source["free"], "catalogue": len(ids),
            "allowlisted": len(allowed_ids), "new": new, "gone": gone,
            "skipped": skipped, "appeared": appeared,
        }
        seen[name] = ids
        fresh = new if include_backlog else sorted(set(appeared) & set(new))
        if fresh:
            report["propose"][name] = fresh
    state = {"schema": SCHEMA, "run": now, "seen": seen}
    (sd / "state.json").write_text(json.dumps(state, indent=1, sort_keys=True) + "\n",
                                  encoding="utf-8")
    (sd / "last-report.json").write_text(json.dumps(report, indent=1, sort_keys=True) + "\n",
                                         encoding="utf-8")
    (sd / "last-report.txt").write_text(render_report(report) + "\n", encoding="utf-8")
    return report


def _short(ids, limit=8):
    ids = list(ids)
    if len(ids) <= limit:
        return ", ".join(ids)
    return ", ".join(ids[:limit]) + f", ... (+{len(ids) - limit} more)"


def render_report(report):
    lines = [f"free-model catalogue diff  run={report['run']}  mode={report.get('mode', 'appeared')}"
             + ("  (first run: baseline recorded)" if report.get("first_run") else "")]
    for name in SOURCES:
        row = report["sources"].get(name) or {}
        if not row.get("ok"):
            lines.append(f"{name:<11} UNAVAILABLE  {row.get('error', 'no data')}")
            continue
        lines.append(
            f"{name:<11} ok  verification={row['verification']:<16} "
            f"catalogue={row['catalogue']:<3} allowlisted={row['allowlisted']:<3} "
            f"new={len(row['new']):<3} gone={len(row['gone']):<3} "
            f"skipped={len(row['skipped'])}")
        if row["new"]:
            lines.append(f"  new ({len(row['new'])}): {_short(row['new'], 40)}")
        if row["gone"]:
            lines.append(f"  gone ({len(row['gone'])}): {_short(row['gone'], 40)}")
        if row["skipped"]:
            lines.append("  skipped: " + "; ".join(
                f"{mid} ({why})" for mid, why in sorted(row["skipped"].items())))
        if row["appeared"]:
            lines.append(f"  appeared since last run ({len(row['appeared'])}): "
                         + _short(row["appeared"], 40))
    if report.get("propose"):
        lines.append("proposal: " + "; ".join(
            f"{name}: {_short(ids, 40)}" for name, ids in sorted(report["propose"].items())))
    else:
        lines.append("proposal: none (no newly appeared, not-allowlisted free id)")
    return "\n".join(lines)


# ----------------------------------------------------------- proposal edits


def _last_block(text, marker):
    pos = text.find(marker)
    if pos < 0:
        raise WatchError(f"template has no {marker} block")
    while True:
        nxt = text.find(marker, pos + 1)
        if nxt < 0:
            break
        pos = nxt
    blank = text.find("\n\n", pos)
    if blank < 0:
        raise WatchError(f"{marker} block is not terminated by a blank line")
    return text[pos:blank], blank


def _add_model_blocks(text, provider, ids):
    """Append one [[providers.<provider>.models]] block per id, copying the
    last block's limits (rpm/daily/min_output_tokens) from the template.

    The new entries are written ``enabled = false``: the proposal lists the
    model on the allowlist (free = true) without activating it, so the
    template's routing tests keep their pinned behaviour.  A reviewer flips
    ``enabled = true`` after confirming the free plan / live probe
    (PROVIDERS.md).
    """
    marker = f"[[providers.{provider}.models]]"
    block, at = _last_block(text, marker)
    add = []
    for mid in ids:
        new_block, n = re.subn(r'(?m)^id = "(.*)"$', f'id = "{mid}"\nenabled = false',
                               block, count=1)
        if n != 1:
            raise WatchError(f"{provider} block has no id line")
        add.append(new_block)
    return text[:at] + "\n\n" + "\n\n".join(add) + text[at:]


def _add_free_ids(text, provider, ids):
    """Add ids to a multi-line config.FREE_IDS frozenset literal."""
    anchor = f'    "{provider}": frozenset({{'
    pos = text.find(anchor)
    if pos < 0:
        raise WatchError(f"config.py has no FREE_IDS literal for {provider}")
    close = text.find("    }),", pos)
    if close < 0:
        raise WatchError(f"unexpected FREE_IDS literal for {provider}")
    add = "".join(f'        "{mid}",\n' for mid in ids)
    return text[:close] + add + text[close:]


def _add_tuple_items(text, anchor, ids):
    """Add one quoted line per id to a multi-line tuple literal (``anchor``
    is the opening line including its newline)."""
    pos = text.find(anchor)
    if pos < 0:
        raise WatchError(f"no tuple literal starting with {anchor.strip()!r}")
    close = text.find("\n)", pos)
    if close < 0:
        raise WatchError(f"tuple literal {anchor.strip()!r} is not closed")
    add = "".join(f'    "{mid}",\n' for mid in ids)
    return text[:close + 1] + add + text[close + 1:]


def render_proposal(repo_root, proposals):
    """Return {relative_path: new_text} for an allowlist proposal.

    ``proposals`` maps source name -> ids.  Touches the template config.toml
    for openrouter/nvidia/gemini, config.FREE_IDS + the pinned test tuple for
    nvidia, and the opencode Zen priority order for zen.
    """
    root = Path(repo_root)
    out = {}
    for provider in ("openrouter", "nvidia", "gemini"):
        ids = list(proposals.get(provider) or [])
        if ids:
            rel = "megacook/config.toml"
            text = out.get(rel) or (root / rel).read_text(encoding="utf-8")
            out[rel] = _add_model_blocks(text, provider, ids)
    nv_ids = list(proposals.get("nvidia") or [])
    if nv_ids:
        rel = "megacook/config.py"
        out[rel] = _add_free_ids((root / rel).read_text(encoding="utf-8"), "nvidia", nv_ids)
        rel = "tests/test_nvidia_provider.py"
        out[rel] = _add_tuple_items((root / rel).read_text(encoding="utf-8"),
                                    "NV_MODELS = (\n", nv_ids)
    zen_ids = list(proposals.get("zen") or [])
    if zen_ids:
        rel = "megacook/opencode_workers.py"
        out[rel] = _add_tuple_items((root / rel).read_text(encoding="utf-8"),
                                    "DEFAULT_MODEL_PRIORITY = (\n", zen_ids)
    return out


def proposal_body(proposals, report):
    lines = [
        "Proposal from the free-model catalogue watcher "
        "(`python3 -m megacook.freewatch --propose`).",
        "",
        f"Run: `{report.get('run', '')}` — new free ids seen since the previous snapshot.",
        "",
        "## Proposed allowlist additions",
        "",
        "| provider | id | free evidence |",
        "|---|---|---|",
    ]
    src_by_provider = {v: k for k, v in PROVIDER_SOURCE.items()}
    for provider in ("openrouter", "nvidia", "gemini", "zen"):
        for mid in proposals.get(provider) or []:
            name = src_by_provider.get(provider, provider)
            row = (report.get("sources") or {}).get(name) or {}
            lines.append(f"| {provider} | `{mid}` | {row.get('verification', 'n/a')} |")
    lines += [
        "",
        "## Review notes (fail-closed: proposal only, never auto-merged)",
        "",
        "- The watcher never merges. The owner decides.",
        "- New model blocks are written `enabled = false`: the id is on the allowlist "
        "(`free = true`) but not routable until a reviewer flips `enabled = true`, so "
        "the template's routing tests keep their pinned behaviour.",
        "- `openrouter` and `zen` ids were zero-priced in the catalogue.",
        "- `nvidia` ids are on the free-trial developer endpoint "
        "(build.nvidia.com: rate-limited only).",
        "- `gemini` ids are unverified: the Gemini catalogue carries no pricing. "
        "Confirm the model is on the AI Studio free plan (PROVIDERS.md) before merge.",
        "- Look at `megacook/config.toml` for the copied rpm/daily limits; adjust "
        "them if the new model's limits differ.",
    ]
    return "\n".join(lines) + "\n"


def _cmd(argv, cwd, env=None, timeout=300.0):
    return subprocess.run(argv, cwd=str(cwd), env=env, capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def open_proposal(repo, proposals, report, *, branch=None, base="main",
                  upstream=DEFAULT_UPSTREAM, head_owner=DEFAULT_HEAD_OWNER,
                  git_bin="git", gh_bin="gh", test_python=None, run_tests=True):
    """Open a DRAFT pull request proposing the ids.  Returns (url, error).

    Never merges and never pushes the base branch.  Idempotent per branch: an
    existing PR for the branch is returned instead of opening a second one.
    Any failure (fetch, validation, tests, push, gh) returns (None, reason).
    """
    root = Path(repo).expanduser()
    branch = branch or "allowlist-watch-" + time.strftime("%Y%m%d", time.gmtime())
    env = dict(os.environ)
    env["GH_ALLOW_MUTATIONS"] = "1"  # same override the repo's crew/selfbuild PR paths use

    res = _cmd([gh_bin, "pr", "list", "--repo", upstream, "--head",
                f"{head_owner}:{branch}", "--state", "all", "--json", "url"], root, env)
    if res.returncode == 0:
        try:
            rows = json.loads(res.stdout or "[]")
        except ValueError:
            rows = []
        if rows:
            return rows[0].get("url"), None

    res = _cmd([git_bin, "fetch", "upstream", base], root, env)
    if res.returncode != 0:
        return None, "git fetch upstream failed: " + (res.stderr or "")[-200:].strip()
    wt = Path(tempfile.mkdtemp(prefix="freewatch-wt-"))
    try:
        res = _cmd([git_bin, "worktree", "add", "-b", branch, str(wt), f"upstream/{base}"],
                   root, env)
        if res.returncode != 0:
            return None, "git worktree add failed: " + (res.stderr or "")[-200:].strip()
        edits = render_proposal(wt, proposals)
        for rel, text in edits.items():
            (wt / rel).write_text(text, encoding="utf-8")
        res = _cmd([git_bin, "add", "-A"], wt, env)
        if res.returncode != 0:
            return None, "git add failed: " + (res.stderr or "")[-200:].strip()
        total = sum(len(v) for v in proposals.values())
        title = f"allowlist: propose {total} new free model(s) from the catalogue watch"
        msg = (title + "\n\n" + "\n".join(
            f"- {p}: {mid}" for p in sorted(proposals) for mid in proposals[p]) + "\n")
        res = _cmd([git_bin, "-c", f"user.name={DEFAULT_GIT_NAME}",
                    "-c", f"user.email={DEFAULT_GIT_EMAIL}", "commit", "-m", msg], wt, env)
        if res.returncode != 0:
            return None, "git commit failed: " + (res.stderr or "")[-200:].strip()
        if run_tests:
            py = test_python or os.environ.get("MEGACOOK_TEST_PYTHON") or ""
            if not py:
                return None, "withheld: no test python configured (MEGACOOK_TEST_PYTHON)"
            run_env = {k: v for k, v in env.items() if k != "PYTHONPATH"}
            res = _cmd([py, "-m", "pytest", "-q"], wt, run_env)
            if res.returncode != 0:
                tail = ((res.stdout or "") + (res.stderr or ""))[-300:].strip()
                return None, "withheld: the proposed allowlist fails the test suite: " + tail
        res = _cmd([git_bin, "push", "-u", "origin", f"HEAD:refs/heads/{branch}"], wt, env)
        if res.returncode != 0:
            return None, "git push failed: " + (res.stderr or "")[-200:].strip()
        body_file = wt / ".pr-body.md"
        body_file.write_text(proposal_body(proposals, report), encoding="utf-8")
        res = _cmd([gh_bin, "pr", "create", "--repo", upstream, "--base", base,
                    "--head", f"{head_owner}:{branch}", "--draft", "--title", title,
                    "--body-file", str(body_file)], wt, env)
        if res.returncode != 0:
            return None, "gh pr create failed: " + (res.stderr or "")[-200:].strip()
        url = None
        for line in (res.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("http"):
                url = line
        if not url:
            return None, "gh pr create returned no URL"
        return url, None
    finally:
        _cmd([git_bin, "worktree", "remove", "--force", str(wt)], root, env)
        try:
            wt.rmdir()
        except OSError:
            pass


# ----------------------------------------------------------------------- CLI


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="python3 -m megacook.freewatch",
        description="Diff the free-model catalogues against the megacook allowlist.")
    ap.add_argument("--state-dir", default="~/.local/state/megacook/freewatch",
                    help="directory for state.json, last-report.json, last-report.txt")
    ap.add_argument("--live-config", default=None,
                    help="deployed config.toml to include in the allowlist")
    ap.add_argument("--repo", default=None,
                    help="repo checkout holding the allowlist template (default: this tree)")
    ap.add_argument("--timeout", type=float, default=25.0)
    ap.add_argument("--json", action="store_true", help="print the JSON report")
    ap.add_argument("--propose", action="store_true",
                    help="open a draft allowlist PR for newly appeared free ids")
    ap.add_argument("--backlog", action="store_true",
                    help="with --propose, propose every free id not yet allowlisted "
                         "(the whole current diff) instead of only newly appeared ones")
    ap.add_argument("--test-python", default=None,
                    help="python for the proposal's test gate (default: $MEGACOOK_TEST_PYTHON)")
    ap.add_argument("--no-tests", action="store_true",
                    help="skip the proposal's test gate (debug only)")
    args = ap.parse_args(argv)

    report = run(args.state_dir, live_config=args.live_config, repo_root=args.repo,
                 timeout=args.timeout, include_backlog=args.backlog)
    if args.json:
        print(json.dumps(report, indent=1, sort_keys=True))
    else:
        print(render_report(report))
    if args.propose and report.get("propose"):
        repo = args.repo or str(Path(__file__).resolve().parent.parent)
        url, err = open_proposal(
            repo, report["propose"], report,
            branch="allowlist-watch-backlog" if args.backlog else None,
            test_python=args.test_python, run_tests=not args.no_tests)
        if url:
            print("PROPOSAL_PR " + url)
        elif err:
            print("PROPOSAL_WITHHELD " + err)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
