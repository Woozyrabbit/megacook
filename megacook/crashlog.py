from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import state_dir


def _journal_lines(unit: str, limit: int = 30) -> list[str]:
    try:
        proc = subprocess.run(
            ["journalctl", "--user", "-u", unit, "-n", str(limit), "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode:
        return []
    return [line for line in proc.stdout.splitlines() if line][-limit:]


def record_crash(cfg, unit, result=None, exit_code=None, exit_status=None,
                 log_lines=None, clock=time.time, env=None) -> Path:
    env = os.environ if env is None else env
    result = result if result is not None else env.get("SERVICE_RESULT", "unknown")
    exit_code = exit_code if exit_code is not None else env.get("EXIT_CODE", "")
    exit_status = exit_status if exit_status is not None else env.get("EXIT_STATUS", "")
    if log_lines is None:
        log_lines = _journal_lines(unit)
    directory = state_dir(cfg)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    stamp = datetime.fromtimestamp(clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {
        "timestamp": stamp,
        "unit": unit,
        "result": result,
        "exit_code": exit_code,
        "exit_status": exit_status,
        "log_lines": list(log_lines),
    }
    path = directory / "crash.log"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(path, 0o600)
    latest = directory / "crash-latest.json"
    latest.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
    os.chmod(latest, 0o600)
    return path
