#!/usr/bin/env python3
"""crew.py — up to 5 parallel sandboxed coding workers, one git worktree each.

Each job runs one coding engine (openhands | opencode | goose) inside the
bubblewrap sandbox from sandbox_run.py, in its own git worktree on its own
branch, with only its model endpoint reachable.  After the engine stops the crew
runs the job's `done_check` (a shell command, e.g. the test suite), commits the
worktree, and optionally pushes + opens a DRAFT PR for Sentinel review.

Usage:
  crew.py run --jobs jobs.json [--parallel 5] [--out results.json] [--no-pr]

jobs.json:
{
  "jobs": [
    {
      "id": "expense-splitter",
      "engine": "opencode",                  # opencode | goose | openhands
      "model": "deepseek-v4.1-flash",        # engine default if omitted
      "repo": "/abs/path/to/repo",           # required (or --repo)
      "base": "main",
      "branch": "crew/expense-splitter",     # default crew/<id>
      "prompt_file": "prompts/expense.md",   # or "prompt": "...."
      "timeout": 900,
      "done_check": "node --test tests",
      "open_pr": true,
      "pr_title": "Expense splitter demo (draft)",
      "pr_body": "Opened by the sandboxed coding crew; please review."
    }
  ]
}

PRs are opened as drafts against --upstream (default woozyrabbit123/megacook)
from the fork owner --head-owner (default Woozyrabbit).  Nothing is merged.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CREW = Path(__file__).resolve().parent
sys.path.insert(0, str(CREW))
from sandbox_run import run_sandbox  # noqa: E402
from crew_worker import engine_spec  # noqa: E402


def sh(cmd, cwd=None, env=None, timeout=120, check=False):
    e = None
    if env:
        import os
        e = dict(os.environ)
        e.update(env)
    p = subprocess.run(cmd, cwd=cwd, env=e, shell=isinstance(cmd, str),
                       capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"{cmd!r} failed rc={p.returncode}: {p.stderr[-500:]}")
    return p


def run_job(job: dict, args) -> dict:
    jid = job["id"]
    repo = str(Path(job.get("repo") or args.repo).resolve())
    base = job.get("base", "main")
    branch = job.get("branch", f"crew/{jid}")
    engine = job["engine"]
    model = job.get("model")
    timeout = job.get("timeout", args.timeout)
    res = {"id": jid, "engine": engine, "model": model, "branch": branch, "repo": repo,
           "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    wt = Path(args.worktree_root) / jid
    if wt.exists():
        res["error"] = f"worktree dir exists: {wt}"
        return res
    wt.parent.mkdir(parents=True, exist_ok=True)
    p = sh(["git", "-C", repo, "worktree", "add", "-B", branch, str(wt), base], timeout=120)
    if p.returncode != 0:
        res["error"] = f"git worktree add failed: {p.stderr[-500:]}"
        return res
    res["worktree"] = str(wt)

    if job.get("prompt_file"):
        prompt = Path(job["prompt_file"]).read_text(encoding="utf-8")
    else:
        prompt = job.get("prompt", "")
    session = f"crew-{jid}"
    cmd, env, allow, oc_auth = engine_spec(engine, model, prompt, session)
    log_path = str(Path(args.log_dir) / f"{jid}.log")
    Path(args.log_dir).mkdir(parents=True, exist_ok=True)
    meta = run_sandbox(wt, cmd, allow=allow, env=env, opencode_auth=oc_auth,
                       timeout=timeout, job_id=f"crew-{jid}", quiet=True, log_path=log_path)
    res.update({"rc": meta["rc"], "timed_out": meta["timed_out"], "seconds": meta["seconds"],
                "log": log_path, "sandbox_run": meta["run_dir"], "allowed": allow})

    # done check on the host worktree
    dc = job.get("done_check")
    if dc:
        d = sh(dc, cwd=str(wt), timeout=job.get("done_check_timeout", 300))
        res["done_check"] = {"cmd": dc, "rc": d.returncode,
                             "tail": ((d.stdout or "") + "\n" + (d.stderr or ""))[-800:]}
    else:
        res["done_check"] = None

    # commit whatever the worker changed
    st = sh(["git", "-C", str(wt), "status", "--porcelain"], timeout=60)
    changed = bool(st.stdout.strip())
    res["changed"] = changed
    committed = False
    if changed:
        sh(["git", "-C", str(wt), "add", "-A"], timeout=60)
        title = job.get("pr_title") or f"crew({engine}): {jid}"
        c = sh(["git", "-C", str(wt), "-c", "user.name=megacook crew",
                "-c", "user.email=crew@localhost", "commit", "-m", f"{title}\n\nsandboxed {engine} worker ({model or 'default'})"],
               timeout=120)
        committed = c.returncode == 0
        if not committed:
            res["commit_error"] = (c.stderr or "")[-400:]
    res["committed"] = committed
    ds = sh(["git", "-C", str(wt), "diff", "--stat", f"{base}..HEAD"], timeout=60)
    res["diffstat"] = (ds.stdout or "").strip()[-800:]

    if changed and committed and job.get("open_pr", args.pr):
        head = f"{args.head_owner}:{branch}"
        push = sh(["git", "-C", str(wt), "push", "-u", "origin", branch],
                  timeout=180, env={"GH_ALLOW_MUTATIONS": "1"})
        res["pushed"] = push.returncode == 0
        if not res["pushed"]:
            res["push_error"] = (push.stderr or "")[-400:]
        else:
            title = job.get("pr_title") or f"[crew] {jid}"
            body = job.get("pr_body") or (
                f"Opened by the sandboxed coding crew (bubblewrap + allowlisted bridge).\n\n"
                f"- engine: `{engine}` model `{model or 'default'}`\n"
                f"- done_check: `{dc or 'n/a'}` rc={res.get('done_check', {}).get('rc') if dc else 'n/a'}\n"
                f"- sandbox log: `{log_path}`\n\nDraft for Sentinel review; not merged."
            )
            pr = sh(["gh", "pr", "create", "--repo", args.upstream, "--base", base,
                     "--head", head, "--draft", "--title", title, "--body", body], timeout=120)
            res["pr_url"] = (pr.stdout or "").strip().splitlines()[-1] if pr.returncode == 0 else None
            if pr.returncode != 0:
                res["pr_error"] = (pr.stderr or "")[-400:]
    res["finished"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return res


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--jobs", required=True)
    r.add_argument("--repo", default=None)
    r.add_argument("--parallel", type=int, default=5, help="max concurrent workers (default 5)")
    r.add_argument("--timeout", type=int, default=900)
    r.add_argument("--worktree-root", default=str(CREW / "worktrees"))
    r.add_argument("--log-dir", default=str(CREW / "runs"))
    r.add_argument("--out", default=str(CREW / "crew-results.json"))
    r.add_argument("--no-pr", dest="pr", action="store_false", default=False)
    r.add_argument("--pr", dest="pr", action="store_true", default=False, help="open draft PRs for jobs that set open_pr")
    r.add_argument("--upstream", default="woozyrabbit123/megacook")
    r.add_argument("--head-owner", default="Woozyrabbit")
    a = ap.parse_args()

    jobs = json.loads(Path(a.jobs).read_text(encoding="utf-8"))["jobs"]
    n = min(a.parallel, 5, len(jobs))
    print(f"crew: {len(jobs)} job(s), {n} parallel sandboxed worker(s)", flush=True)
    results = []
    with ThreadPoolExecutor(max_workers=n) as ex:
        futs = {ex.submit(run_job, j, a): j for j in jobs}
        for f in as_completed(futs):
            j = futs[f]
            try:
                res = f.result()
            except Exception as e:  # noqa: BLE001
                res = {"id": j["id"], "error": f"{type(e).__name__}: {e}"}
            results.append(res)
            print(f"  [{res['id']}] engine={res.get('engine')} rc={res.get('rc')} "
                  f"seconds={res.get('seconds')} done_check={((res.get('done_check') or {}).get('rc'))} "
                  f"changed={res.get('changed')} pr={res.get('pr_url')} err={res.get('error')}", flush=True)
    Path(a.out).write_text(json.dumps({"results": results}, indent=2) + "\n", encoding="utf-8")
    bad = [r for r in results if r.get("error")]
    print(f"crew: wrote {a.out} ({len(results)} results, {len(bad)} error(s))", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
