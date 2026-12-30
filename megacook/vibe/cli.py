"""``megacook vibe plan`` / ``megacook vibe check`` handlers."""
from __future__ import annotations

import json
import sys

from .client import RouterClient, VibeError
from .plan import check_run_dir, plan_request, validate_run_id


def vibe_command(args) -> int:
    if args.vibe_command == "check":
        errs = check_run_dir(args.dir)
        if errs:
            for e in errs:
                print(f"FAIL: {e}")
            return 1
        print(f"OK: {args.dir}: acceptance checks all map to tests and the DAG waves "
              "have no file conflicts")
        return 0

    if args.vibe_command == "plan":
        if getattr(args, "run_id", None) is not None:
            try:
                validate_run_id(args.run_id)
            except VibeError as e:
                print(f"megacook vibe: {e}", file=sys.stderr)
                return 2
        from ..config import load
        try:
            cfg = load(args.config)
        except Exception as e:
            print(f"megacook: cannot load config: {e}", file=sys.stderr)
            return 2
        client = RouterClient(base_url=f"http://127.0.0.1:{cfg['server']['port']}")
        try:
            res = plan_request(args.request, client, cfg=cfg,
                               out_root=args.out, run_id=args.run_id)
        except VibeError as e:
            print(f"megacook vibe: {e}", file=sys.stderr)
            return 2
        summary = {k: res.get(k) for k in (
            "run_id", "status", "out_dir", "title", "acceptance_checks",
            "mapped_tests", "tasks", "waves", "models") if k in res}
        if res["status"] == "needs_input":
            summary["questions"] = res.get("questions", [])
        print(json.dumps(summary, indent=2))
        if res["status"] == "needs_input":
            for q in res.get("questions", []):
                print(f"QUESTION {q.get('id', '')}: {q['question']} ({q.get('why', '')})",
                      file=sys.stderr)
            return 3
        return 0

    print("megacook vibe: unknown command", file=sys.stderr)
    return 2
