from __future__ import annotations

import os
import signal
import subprocess


def secret_names(cfg) -> list[str]:
    names = set()
    heartbeat = cfg.get("heartbeat") or {}
    if heartbeat.get("secret_env"):
        names.add(heartbeat["secret_env"])
    for provider in cfg.get("providers", {}).values():
        names.update(provider[k] for k in ("api_key_env", "account_id_env") if k in provider)
    return sorted(names)


def run_command(command, timeout, env=None, extra=None, hide=None):
    """Run a local hook. Secrets listed in hide are stripped from the child environment."""
    if command in ("", None, []):
        return None
    child = os.environ.copy() if env is None else dict(env)
    for name in hide or ():
        child.pop(name, None)
    if extra:
        child.update({k: str(v) for k, v in extra.items()})
    if isinstance(command, str):
        args = ["/bin/sh", "-c", command]
    elif isinstance(command, list) and command and all(isinstance(x, str) for x in command):
        args = list(command)
    else:
        raise ValueError("hook command must be a shell string or an argument array")
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=child, start_new_session=True)
    try:
        proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise RuntimeError("hook timed out") from None
    if proc.returncode:
        raise RuntimeError(f"hook exited with status {proc.returncode}")
    return proc.returncode
