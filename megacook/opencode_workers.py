"""OpenCode CLI worker adapter — Zen free models as megacook workers.

The ``opencode/*`` models (DeepSeek V4.1 Flash Free, Big Pickle, Flint 1.1
Free, Iceman Free, Hy4.1 Flash Free, Nemotron 3.5 Lightning / Super VL, MiMo,
Muse Ember) are free only through the OpenCode client/CLI; the raw Zen API
answers 403 FreeTierError for them.  So megacook cannot route them through
``/v1/chat/completions`` — it runs them as ``opencode run`` worker processes
instead.  That is what this module is:

* :func:`run_worker` runs one prompt on one model as
  ``opencode run --format json --model opencode/<id>`` in a work directory and
  parses the JSON event stream for the answer, the session id, the token
  counts and the cost (0 on the free tier).
* :class:`WorkerPool` drains a JSONL job queue with up to
  ``max_concurrency`` workers at once, rotates across the Zen free models,
  backs the whole pool off on a rate limit (the free tier is a per-IP limit
  shared by every worker on the rig, not a per-model limit), retries a failed
  attempt on the next model, and records every attempt as a usage row in the
  router's own :class:`~megacook.store.Store` so ``megacook usage`` and
  ``/stats`` count the opencode workers alongside router calls.
* :class:`OpenCodeWorkerAdapter` implements the autoscaler's WorkerAdapter
  protocol (``queue_depth`` / ``current_workers`` / ``set_workers``) as an
  autoscaler plugin::

      [autoscaler.adapter]
      type = "plugin"
      plugin = "megacook.opencode_workers:OpenCodeWorkerAdapter"

  The pool reads the desired concurrency the adapter writes, so the autoscaler
  can grow and shrink the opencode swarm like any other worker fleet.

Queue format (one JSON object per line in ``opencode_workers.queue_file``,
default ``<state_dir>/opencode_queue.jsonl``)::

    {"id": "job-1", "prompt": "Reply with exactly: OK"}
    {"id": "job-2", "prompt_file": "prompts/task.md", "workdir": "/tmp/w"}
    {"id": "job-3", "prompt": "...", "model": "opencode/big-pickle", "out": "/tmp/a.md"}

``prompt_file`` is resolved relative to the queue file; ``workdir`` defaults to
``<state_dir>/opencode-jobs/<job-id>``; the answer is written to
``<workdir>/opencode-answer.md`` (and to ``out`` if given).

Dead-letter policy: a job whose run fails is re-queued (with ``_retries``
incremented and, after the first failure, a ``_not_before`` time so it is not
re-claimed before ``retry_backoff_seconds * 2**(retry-1)``, capped at
``backoff_max_seconds``) up to ``max_retries`` times.  The failure after the
last retry — or any permanent failure such as an unparseable queue line — is
*parked*: appended with its reason and attempt summary to
``dead_letter_file`` (default ``<state_dir>/opencode_dead_letter.jsonl``), never
dropped.  ``read_dead_letter()`` exposes the parked list (no prompts) on the
router's ``GET /v1/status``; a corrupt or unreadable dead-letter file is
reported as a :class:`DeadLetterError` (the status endpoint surfaces it under
``dead_letter.error``) instead of looking like an empty queue.
``requeue_dead_letter(job_id)`` moves one parked job back onto the queue with
its retry state reset.
"""

from __future__ import annotations

import concurrent.futures
import fcntl
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .store import Store

log = logging.getLogger(__name__)

PROVIDER = "opencode"
LOCAL_PREFIX = "opencode/"

# The named free families first (Jarvis Calls 30 Dec: "DeepSeek Flash Free,
# Big Pickle, Flint, Iceman, Hy4.1, Nemotron"), then the rest of the live
# Zen free list in `opencode models`.  Slugs are verified against the live
# list at startup; this is a priority order, never a hardcoded allowlist.
DEFAULT_MODEL_PRIORITY = (
    "deepseek-v4.1-flash-free",
    "big-pickle",
    "flint-v1.1-free",
    "iceman-free",
    "hy4-flash-free",
    "nemotron-3.5-lightning-free",
    "nemotron-3.5-super-vl-free",
    "mimo-v2.6-flash-free",
    "muse-ember-1.1-free",
)

# A rate limit anywhere in the run (stdout events or stderr) means the shared
# per-IP Zen free bucket is exhausted: every model, not just this one, waits.
RATE_LIMIT_RE = re.compile(
    r"(?i)(\b429\b|rate[\s_-]?limit|too many requests|free[\s_-]?tier|quota exceeded|"
    r"usage limit|limit reached|try again later)"
)
# Terminal refusal text: opencode logs it and can then hang forever.  Only
# this text aborts a worker; transient lines like "ERROR 429 rate limit;
# retrying" are left to opencode's own retry loop (bounded by job timeout).
TERMINAL_QUOTA_RE = re.compile(
    r"(?i)(free[\s_-]?usage\s+limit|free[\s_-]?tier|quota\s+exceeded|usage\s+limit\s+reached|limit\s+reached)"
)
RETRY_AFTER_RE = re.compile(r"(?i)retry[\s_-]?after[:\s=]+(\d+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

ANSWER_FILE = "opencode-answer.md"
JOBS_FILE = "opencode_jobs.jsonl"
STATE_FILE = "opencode_workers.json"
DESIRED_FILE = "opencode_workers.desired"
DEFAULT_QUEUE_FILE = "opencode_queue.jsonl"
DEFAULT_DEAD_LETTER_FILE = "opencode_dead_letter.jsonl"
DEAD_LETTER_REASON_CHARS = 300


class DeadLetterError(RuntimeError):
    """The dead-letter file cannot be read, is corrupt, or a settle/requeue failed."""


def dead_letter_path(cfg: dict) -> Path:
    """Resolve the dead-letter JSONL path from the config (same default as the pool)."""
    oc = cfg.get("opencode_workers") or {}
    raw = oc.get("dead_letter_file")
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    state_dir = (cfg.get("server") or {}).get("state_dir") or "~/.local/state/megacook"
    return Path(state_dir).expanduser() / DEFAULT_DEAD_LETTER_FILE


def public_dead_letter_item(entry: dict) -> dict:
    """Dashboard-safe view of one parked job: no prompt, no job payload."""
    raw_attempts = entry.get("attempts")
    attempts: list = raw_attempts if isinstance(raw_attempts, list) else []
    models = []
    for attempt in attempts:
        if isinstance(attempt, dict) and isinstance(attempt.get("model"), str):
            models.append(attempt["model"])
    retries = entry.get("retries")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        retries = 0
    failed_at = entry.get("failed_at")
    if isinstance(failed_at, bool) or not isinstance(failed_at, (int, float)):
        failed_at = None
    return {
        "job_id": str(entry.get("job_id") or ""),
        "retries": retries,
        "reason": str(entry.get("reason") or "")[:DEAD_LETTER_REASON_CHARS],
        "failed_at": failed_at,
        "attempts": len(attempts),
        "models": models[:20],
    }


def _read_dead_letter_entries(path: Path) -> list[dict]:
    """Parse every entry in the dead-letter JSONL, raising on any unreadable/corrupt line.

    A missing file is an empty dead-letter queue; any other I/O error or a line
    that is not a JSON object raises :class:`DeadLetterError` so an unreadable
    dead-letter file is never mistaken for an empty one.  Bytes that are not
    valid UTF-8 are decoded with replacement so they surface as corrupt JSON
    rather than a bare ``UnicodeDecodeError``.
    """
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            lines = list(fh)
    except FileNotFoundError:
        return []
    except OSError as e:
        raise DeadLetterError(f"cannot read dead-letter file {path}: {e}") from e
    entries: list[dict] = []
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError as e:
            raise DeadLetterError(
                f"dead-letter file {path} is corrupt at line {lineno}: invalid JSON") from e
        if not isinstance(entry, dict):
            raise DeadLetterError(
                f"dead-letter file {path} is corrupt at line {lineno}: expected a JSON object")
        entries.append(entry)
    return entries


def read_dead_letter(cfg: dict, limit: int = 20) -> dict:
    """Read-only dead-letter summary for the status endpoint, newest first.

    A missing file is reported as an empty summary; an unreadable or corrupt
    file raises :class:`DeadLetterError` instead of masquerading as empty.  The
    count is the number of entries and the items are capped at ``limit``.
    """
    path = dead_letter_path(cfg)
    entries = _read_dead_letter_entries(path)
    recent = entries[-max(0, int(limit)):] if limit else []
    items = [public_dead_letter_item(e) for e in reversed(recent)]
    return {"file": str(path), "count": len(entries), "items": items}


class OpenCodeWorkerError(ValueError):
    """Configuration or environment problem with the opencode worker adapter."""


@dataclass
class WorkerResult:
    model: str
    success: bool
    rc: int | None
    seconds: float
    text: str = ""
    tokens: dict = field(default_factory=dict)
    cost: float = 0.0
    session_id: str | None = None
    error: str | None = None
    rate_limited: bool = False
    retry_after: float | None = None
    timed_out: bool = False
    started: float = 0.0

    def to_dict(self) -> dict:
        return {
            "model": self.model, "success": self.success, "rc": self.rc,
            "seconds": self.seconds, "text": self.text, "tokens": self.tokens,
            "cost": self.cost, "session_id": self.session_id, "error": self.error,
            "rate_limited": self.rate_limited, "retry_after": self.retry_after,
            "timed_out": self.timed_out, "started": self.started,
        }


# --------------------------------------------------------------------------- models

def discover_models(opencode_bin: str = "opencode", *, timeout: float = 30.0,
                    env: dict | None = None) -> list[str]:
    """Return the live ``opencode/<id>`` (Zen free) model slugs, without prefix."""
    try:
        proc = subprocess.run(
            [opencode_bin, "models"], capture_output=True, text=True, timeout=timeout,
            env=_clean_env(env),
        )
    except FileNotFoundError as e:
        raise OpenCodeWorkerError(f"opencode binary not found: {opencode_bin!r}") from e
    except (OSError, subprocess.TimeoutExpired) as e:
        raise OpenCodeWorkerError(f"cannot run `{opencode_bin} models`: {e}") from e
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise OpenCodeWorkerError(f"`{opencode_bin} models` exited {proc.returncode}: {detail}")
    slugs: list[str] = []
    for raw in proc.stdout.splitlines():
        line = ANSI_RE.sub("", raw).strip()
        if line.startswith(LOCAL_PREFIX) and len(line) > len(LOCAL_PREFIX):
            slug = line[len(LOCAL_PREFIX):].strip()
            if slug and slug not in slugs:
                slugs.append(slug)
    return slugs


def resolve_models(configured=(), discovered: list[str] | None = None,
                   opencode_bin: str = "opencode") -> list[str]:
    """Resolve the Zen free model list.

    ``configured`` (``[opencode_workers] models``) must name only live
    ``opencode/*`` models that ``opencode models`` actually lists.  Anything
    else — including an ``opencode-go/*`` id, which is metered against the
    subscription — is refused: this adapter runs the Zen free tier only.
    """
    if discovered is None:
        discovered = discover_models(opencode_bin)
    if not discovered:
        raise OpenCodeWorkerError(
            "`opencode models` listed no opencode/* (Zen free) models; refusing to start workers")
    if configured:
        picked: list[str] = []
        for raw in configured:
            if not isinstance(raw, str) or not raw.startswith(LOCAL_PREFIX) \
                    or len(raw) <= len(LOCAL_PREFIX) or "/" in raw[len(LOCAL_PREFIX):]:
                raise OpenCodeWorkerError(
                    f"model {raw!r} must be an 'opencode/<id>' Zen free model id "
                    "(this adapter never runs metered opencode-go models)")
            slug = raw[len(LOCAL_PREFIX):]
            if slug not in discovered:
                raise OpenCodeWorkerError(
                    f"model {raw!r} is not in the live `opencode models` Zen free list "
                    f"({', '.join(discovered[:12])})")
            if raw not in picked:
                picked.append(raw)
        return picked
    ordered = [LOCAL_PREFIX + s for s in DEFAULT_MODEL_PRIORITY if s in discovered]
    ordered += [LOCAL_PREFIX + s for s in discovered if LOCAL_PREFIX + s not in ordered]
    return ordered


# --------------------------------------------------------------------------- one run

def _clean_env(env: dict | None = None) -> dict:
    base = dict(os.environ if env is None else env)
    # The Hermes agent shell exports a PYTHONPATH that breaks venvs and is not
    # needed by the CLI; never hand it (or router provider secrets) to a worker.
    base.pop("PYTHONPATH", None)
    for name in list(base):
        if name.startswith(("MEGACOOK_", "HERMES_", "BIGZ_", "GH_", "GITHUB_", "ZENITH_")) \
                or name == "OPENCODE_GO_API_KEY":
            base.pop(name, None)
    return base


def parse_events(stdout: str) -> dict:
    """Parse ``opencode run --format json`` output into answer/tokens/cost."""
    parts: list[str] = []
    tokens = {"total": 0, "input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
    cost = 0.0
    session = None
    errors: list[str] = []
    steps = 0
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):  # pragma: no cover - defensive
            continue
        kind = event.get("type")
        part_raw = event.get("part")
        part: dict = part_raw if isinstance(part_raw, dict) else {}
        if kind == "text":
            text = part.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        elif kind == "step_finish":
            steps += 1
            tok_raw = part.get("tokens")
            tok: dict = tok_raw if isinstance(tok_raw, dict) else {}
            for key in ("total", "input", "output", "reasoning"):
                value = tok.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    tokens[key] += int(value)
            cache_raw = tok.get("cache")
            cache: dict = cache_raw if isinstance(cache_raw, dict) else {}
            for key in ("read", "write"):
                value = cache.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    tokens[f"cache_{key}"] += int(value)
            value = part.get("cost")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cost += float(value)
        elif kind == "error":
            err_raw = event.get("error")
            if isinstance(err_raw, dict):
                data = err_raw.get("data") if isinstance(err_raw.get("data"), dict) else {}
                err = err_raw.get("message") or data.get("message") \
                    or err_raw.get("name") or json.dumps(err_raw)[:200]
            else:
                err = err_raw
            errors.append(str(err)[:400])
        if session is None and event.get("sessionID"):
            session = str(event["sessionID"])
    if tokens["total"] == 0 and (tokens["input"] or tokens["output"]):
        tokens["total"] = tokens["input"] + tokens["output"]
    return {"text": "\n".join(parts).strip(), "tokens": tokens, "cost": cost,
            "session_id": session, "errors": errors, "steps": steps}


def _rate_limit_line(line: str) -> str | None:
    """Return the error text if one streamed output line reports a rate limit.

    ``opencode run --format json`` emits one JSON event per stdout line; only
    ``error`` events are inspected there, because a successful answer may
    legitimately mention "usage limit" in its text and must not be aborted.
    Non-JSON lines (opencode's stderr log lines, plain CLI errors) are matched
    directly.
    """
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            event = json.loads(stripped)
        except ValueError:
            event = None
        if isinstance(event, dict):
            if event.get("type") != "error":
                return None
            blob = json.dumps(event)
            return blob[:400] if RATE_LIMIT_RE.search(blob) else None
    return stripped[:400] if RATE_LIMIT_RE.search(stripped) else None


def _is_terminal_quota(text: str) -> bool:
    """True for a terminal quota refusal that warrants aborting the worker.

    Transient retry-in-progress lines (``429 rate limit; retrying``) and bare
    ``429`` errors are NOT terminal: opencode backs off and finishes on its
    own, so killing the worker then would discard a valid answer.
    """
    return bool(TERMINAL_QUOTA_RE.search(text))


def _has_rate_limit(out: str, err: str) -> bool:
    """True if any completed stream line (or stderr) reports a rate limit."""
    for chunk in (out, err):
        for line in (chunk or "").splitlines():
            if _rate_limit_line(line) is not None:
                return True
    return False


def _kill_group(proc: subprocess.Popen) -> None:
    """SIGKILL a worker process and every child in its process group."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except OSError:  # pragma: no cover - already gone
            pass


def sandbox_argv(opencode_bin: str, inner: list[str], workdir, *, home=None,
                 auth_file=None, bwrap: str = "bwrap", env: dict | None = None) -> list[str]:
    """Wrap a worker command in the bubblewrap sandbox used by selfbuild workers.

    The worker is an LLM agent with tool access, so it must not run same-UID
    with the rig's home directory visible: ``$HOME`` is masked by a tmpfs
    (no ``~/.hermes/.env``, ``~/.ssh``, ``~/.config/megacook/env``), ``/run``
    is masked (no user D-Bus), the environment is cleared, and only the job
    workdir is writable.  The worker binary, its ``auth.json`` and any explicit
    ``env`` values are rebound after the masks because the model call needs them.
    """
    from .selfbuild.sandbox import (
        SandboxError, bwrap_argv, default_auth_file, opencode_realpath,
        resolve_home, sandbox_available, validate_workdir,
    )

    home_path = resolve_home(home)
    try:
        work = validate_workdir(workdir, home=home_path)
    except SandboxError as e:
        raise OpenCodeWorkerError(str(e)) from e
    if not sandbox_available(bwrap):
        raise OpenCodeWorkerError(
            "bwrap is not installed; refusing to run an unsandboxed opencode worker "
            "(pass sandbox=False to override)")
    try:
        binary = opencode_realpath(opencode_bin)
    except SandboxError as e:  # binary missing: let the caller report it
        raise OpenCodeWorkerError(str(e)) from e
    auth = Path(auth_file).expanduser() if auth_file else default_auth_file(home_path)
    ro_files = [(str(binary), str(binary))]
    if auth.exists():
        ro_files.append((str(auth), str(auth)))
    # Only an explicit caller-supplied mapping is forwarded (via --setenv); with
    # env=None the child sees just PATH/HOME/TMPDIR/LANG, never the host env.
    forwarded = {str(k): str(v) for k, v in (env or {}).items()
                 if k not in ("PATH", "HOME", "TMPDIR", "LANG")}
    return bwrap_argv([str(binary)] + list(inner[1:]), workdir=str(work), home=str(home_path),
                      ro_files=ro_files, bwrap=bwrap, env=forwarded)


def run_worker(model: str, prompt: str, workdir, *, opencode_bin: str = "opencode",
               timeout: float = 900.0, env: dict | None = None,
               answer_file: str | None = None, clock=time.time, sandbox: bool = True,
               home=None, auth_file=None, bwrap: str = "bwrap") -> WorkerResult:
    """Run one prompt as one ``opencode run`` worker process.

    ``sandbox`` (default on) runs the worker inside bubblewrap with a masked
    ``$HOME`` and a cleared environment; if bwrap is unavailable the job fails
    closed instead of running with the host home directory readable.
    """
    if not model.startswith(LOCAL_PREFIX) or "/" in model[len(LOCAL_PREFIX):]:
        raise OpenCodeWorkerError(f"model {model!r} is not an 'opencode/<id>' Zen free model id")
    if not isinstance(prompt, str) or not prompt.strip():
        raise OpenCodeWorkerError("prompt must be a non-empty string")
    if len(prompt) > 100_000:
        raise OpenCodeWorkerError(f"prompt is {len(prompt)} chars; argv limit is 100000")
    workdir = Path(workdir).expanduser()
    started = clock()
    t0 = time.monotonic()
    if sandbox:
        try:
            from .selfbuild.sandbox import SandboxError, validate_workdir
            workdir = validate_workdir(workdir, home=home)
        except SandboxError as e:
            return WorkerResult(model=model, success=False, rc=None,
                                seconds=round(time.monotonic() - t0, 3), error=str(e),
                                started=started)
    workdir.mkdir(parents=True, exist_ok=True)
    child_env = _clean_env(env)
    args = [opencode_bin, "run", "--format", "json", "--model", model, prompt]
    if sandbox:
        try:
            # env=None means "no explicit mapping": forward NOTHING via
            # --setenv.  Forwarding child_env (a copy of the host environment)
            # would undo bwrap's --clearenv and leak every host secret.
            forwarded = None if env is None else _clean_env(env)
            args = sandbox_argv(opencode_bin, args, workdir, home=home, auth_file=auth_file,
                                bwrap=bwrap, env=forwarded)
        except OpenCodeWorkerError as e:
            return WorkerResult(model=model, success=False, rc=None,
                                seconds=round(time.monotonic() - t0, 3), error=str(e),
                                started=started)
        # bwrap itself needs no host environment; keep its own env minimal too.
        child_env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    try:
        proc = subprocess.Popen(
            args, cwd=str(workdir), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL, text=True, env=child_env, start_new_session=True,
        )
    except FileNotFoundError as e:
        return WorkerResult(model=model, success=False, rc=None,
                            seconds=round(time.monotonic() - t0, 3),
                            error=f"opencode binary not found: {opencode_bin!r}", started=started)
    except OSError as e:  # pragma: no cover - defensive
        return WorkerResult(model=model, success=False, rc=None,
                            seconds=round(time.monotonic() - t0, 3),
                            error=f"cannot start opencode: {e}", started=started)
    timed_out = False
    rate_limit_abort = False
    abort_state: dict[str, str | None] = {"error": None}
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    watch = threading.Event()

    def _pump(stream, chunks: list[str]) -> None:
        try:
            for line in iter(stream.readline, ""):
                chunks.append(line)
                if not watch.is_set():
                    hit = _rate_limit_line(line)
                    if (hit is not None and _is_terminal_quota(hit)
                            and abort_state["error"] is None):
                        abort_state["error"] = hit
                        watch.set()
        except (OSError, ValueError):  # stream closed during shutdown
            pass
        finally:
            try:
                stream.close()
            except OSError:  # pragma: no cover - defensive
                pass

    # Pipeline stdout/stderr live instead of waiting for process exit: on a
    # "Free usage limit reached" refusal opencode logs the error (stderr) and
    # emits an error event (stdout), then can hang forever.  The pool must see
    # the rate limit immediately to cool down, not after job_timeout_seconds.
    readers = [
        threading.Thread(target=_pump, args=(proc.stdout, out_chunks), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, err_chunks), daemon=True),
    ]
    for reader in readers:
        reader.start()
    deadline = time.monotonic() + max(0.0, timeout)
    rc: int | None = None
    try:
        while True:
            # Poll first: a child that already exited produced a completed
            # result, even if it logged a transient "429 rate limit; retrying"
            # line along the way.  Killing it would discard the answer.
            rc = proc.poll()
            if rc is not None:
                break
            if watch.is_set():
                # A terminal quota refusal was logged; opencode may hang after
                # it, so give the child a brief moment to exit cleanly before
                # killing it.  Transient "429 ... retrying" lines never set
                # watch: the child is left alone to finish its retry backoff
                # (bounded by job timeout).
                grace_until = min(deadline, time.monotonic() + 0.25)
                while rc is None and time.monotonic() < grace_until:
                    time.sleep(0.01)
                    rc = proc.poll()
                if rc is not None:
                    break
                _kill_group(proc)
                try:
                    rc = proc.wait(timeout=5)
                except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                    rc = -9
                # Only a child that did not finish successfully is aborted;
                # one that exited 0 in the race window keeps its success.
                if rc != 0:
                    rate_limit_abort = True
                    rc = -9
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                _kill_group(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:  # pragma: no cover - defensive
                    pass
                rc = -9
                break
            # short wait so a streamed error aborts the child promptly
            watch.wait(min(remaining, 0.05))
    finally:
        join_deadline = time.monotonic() + 5.0
        for reader in readers:
            reader.join(timeout=max(0.0, join_deadline - time.monotonic()))
    out = "".join(out_chunks)
    err = "".join(err_chunks)
    seconds = round(time.monotonic() - t0, 3)
    parsed = parse_events(out)
    text = parsed["text"]
    combined = f"{out or ''}\n{err or ''}"
    success = (rc == 0 and not timed_out and bool(text))
    # A completed, successful job is never rate-limited for pool purposes: the
    # retry log line it emitted is historical, and cooling the provider would
    # stall the queue over a job that already succeeded.
    rate_limited = bool(not success and (rate_limit_abort or _has_rate_limit(out, err)))
    match = RETRY_AFTER_RE.search(combined)
    retry_after = float(match.group(1)) if match else None
    error = parsed["errors"][0] if parsed["errors"] else None
    if rate_limit_abort and not error:
        error = abort_state["error"]
    if timed_out:
        error = f"timeout after {timeout:g}s"
    elif rc != 0 and not error:
        error = ((err or "").strip() or (out or "").strip() or f"exit {rc}")[-400:]
    elif rc == 0 and not text and not error:
        error = "empty answer"
    if answer_file:
        path = Path(answer_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if success else (error or ""), encoding="utf-8")
    return WorkerResult(
        model=model, success=success, rc=rc, seconds=seconds, text=text[:20000],
        tokens=parsed["tokens"], cost=parsed["cost"], session_id=parsed["session_id"],
        error=None if success and not parsed["errors"] else (error or (parsed["errors"][0] if parsed["errors"] else None)),
        rate_limited=rate_limited, retry_after=retry_after, timed_out=timed_out,
        started=started,
    )


# --------------------------------------------------------------------------- pool

class WorkerPool:
    """Drain a JSONL job queue with ``opencode run`` workers on Zen free models.

    ``runner``, ``sleep`` and ``clock`` are injectable so the tests can prove
    rotation, backoff and concurrency without touching the network.
    """

    def __init__(self, cfg: dict, store: Store | None = None, *, runner=None,
                 discover=discover_models, sleep=time.sleep, clock=time.time,
                 env: dict | None = None):
        self.cfg = cfg
        self.store = store
        self.oc = cfg.get("opencode_workers") or {}
        self.state_dir = Path(cfg["server"]["state_dir"]).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.queue_file = Path(self.oc.get("queue_file") or self.state_dir / DEFAULT_QUEUE_FILE).expanduser()
        self.dead_letter_file = dead_letter_path(cfg)
        self.jobs_file = self.state_dir / JOBS_FILE
        self.state_file = self.state_dir / STATE_FILE
        self.desired_file = self.state_dir / DESIRED_FILE
        self.bin = self.oc.get("bin") or "opencode"
        self.max_concurrency = int(self.oc.get("max_concurrency") or 8)
        self.job_timeout = float(self.oc.get("job_timeout_seconds") or 900)
        self.max_attempts = max(1, int(self.oc.get("max_attempts") or 2))
        raw_retries = self.oc.get("max_retries", 3)
        self.max_retries = max(0, int(3 if raw_retries is None else raw_retries))
        raw_retry_backoff = self.oc.get("retry_backoff_seconds", 30)
        self.retry_backoff = max(0.0, float(30 if raw_retry_backoff is None else raw_retry_backoff))
        self.backoff_base = float(self.oc.get("backoff_base_seconds") or 30)
        self.backoff_max = float(self.oc.get("backoff_max_seconds") or 600)
        self.poll_seconds = float(self.oc.get("poll_seconds") or 2)
        # How often the in-flight wait loop rewrites the state snapshot so its
        # `updated` timestamp never goes stale during a long job (the adapter
        # treats a snapshot older than 180 s as zero live workers).
        self.state_refresh = float(self.oc.get("state_refresh_seconds") or 5.0)
        self.retry_delay = float(self.oc.get("retry_delay_seconds") or 1)
        self._runner = runner or (lambda model, prompt, workdir, **kw: run_worker(
            model, prompt, workdir, opencode_bin=self.bin, timeout=self.job_timeout,
            env=env, **kw))
        self._discover = discover
        self._sleep = sleep
        self._clock = clock
        self.env = env
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()  # serialises snapshot/jobs file writes across worker threads
        self._models: list[str] | None = None
        self._rr = 0
        self._backoff_until = 0.0
        self._rate_limit_streak = 0
        self._inflight: dict[str, dict] = {}
        self._tokens = {"prompt": 0, "completion": 0, "total": 0, "reasoning": 0, "cached": 0}
        self._jobs = {"done": 0, "failed": 0}
        self._model_stats: dict[str, dict] = {}
        self._loaded_state = False

    # -- state files -------------------------------------------------------

    @property
    def models(self) -> list[str]:
        if self._models is None:
            with self._lock:
                if self._models is None:
                    discovered = self._discover(self.bin)
                    self._models = resolve_models(self.oc.get("models") or (), discovered)
        return self._models

    def _load_state(self) -> None:
        if self._loaded_state:
            return
        self._loaded_state = True
        try:
            state = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        self._backoff_until = float(state.get("backoff_until") or 0)
        self._rate_limit_streak = int(state.get("rate_limit_streak") or 0)
        self._jobs = {"done": int((state.get("jobs") or {}).get("done") or 0),
                      "failed": int((state.get("jobs") or {}).get("failed") or 0)}
        self._tokens = {k: int(v) for k, v in (state.get("tokens") or {}).items()
                        if k in self._tokens and isinstance(v, (int, float))}
        self._model_stats = dict(state.get("by_model") or {})

    def _desired(self) -> int:
        """Desired concurrency: the adapter's desired file if fresh, else the config."""
        try:
            raw = json.loads(self.desired_file.read_text())
            value = raw.get("desired") if isinstance(raw, dict) else raw
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                ts = raw.get("ts", self._clock()) if isinstance(raw, dict) else self._clock()
                if self._clock() - float(ts) <= 3600:
                    return max(0, min(int(value), self.max_concurrency))
        except (OSError, ValueError, TypeError):
            pass
        return self.max_concurrency

    def _write_state(self) -> None:
        with self._lock:
            snapshot = {
                "updated": self._clock(),
                "pid": os.getpid(),
                "desired": self._desired(),
                "running": len(self._inflight),
                "in_flight": sorted(self._inflight.keys()),
                "queue_depth": self.queue_depth(),
                "dead_letter_file": str(self.dead_letter_file),
                "backoff_until": self._backoff_until,
                "rate_limit_streak": self._rate_limit_streak,
                "jobs": dict(self._jobs),
                "tokens": dict(self._tokens),
                "by_model": {k: dict(v) for k, v in self._model_stats.items()},
                "models": list(self._models or []),
            }
        tmp = self.state_file.with_name(
            f".{STATE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp")
        with self._state_lock:
            tmp.write_text(json.dumps(snapshot, indent=1), encoding="utf-8")
            os.replace(tmp, self.state_file)

    # -- queue -------------------------------------------------------------

    @staticmethod
    def _open_private_append(path: Path):
        """Open a JSONL file for append with 0600 permissions (prompts/errors are private)."""
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.chmod(path, 0o600)  # tighten a pre-existing file too
        except OSError:
            os.close(fd)
            raise
        return os.fdopen(fd, "a", encoding="utf-8")

    @staticmethod
    def _append_jsonl(path: Path, obj: dict) -> None:
        """Append one JSON line under an exclusive flock (shared by queue and dead-letter)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        with open(lock_path, "a+") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                with WorkerPool._open_private_append(path) as fh:
                    fh.write(json.dumps(obj) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def enqueue(self, job: dict) -> dict:
        """Append one job to the queue file (the pool's only writer)."""
        if not isinstance(job, dict):
            raise OpenCodeWorkerError("job must be a JSON object")
        job = dict(job)
        job.setdefault("id", uuid.uuid4().hex[:12])
        self._append_jsonl(self.queue_file, job)
        return job

    def queue_depth(self) -> int:
        try:
            with open(self.queue_file, encoding="utf-8") as fh:
                return sum(1 for line in fh if line.strip())
        except OSError:
            return 0

    def _due(self, job) -> bool:
        """A re-queued job carries ``_not_before``; skip it until that time."""
        if not isinstance(job, dict):
            return True
        not_before = job.get("_not_before")
        if isinstance(not_before, bool) or not isinstance(not_before, (int, float)):
            return True
        return float(not_before) <= self._clock()

    def claim_job(self) -> dict | None:
        """Pop the first due job (atomically, across threads and processes).

        Jobs waiting out their retry delay stay queued; an unparseable line is
        claimed so it can be parked with its reason instead of wedging the queue.
        """
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.queue_file.with_suffix(self.queue_file.suffix + ".lock")
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    lines = self.queue_file.read_text(encoding="utf-8").splitlines(keepends=True)
                except FileNotFoundError:
                    return None
                index = None
                raw = ""
                for i, line in enumerate(lines):
                    if not line.strip():
                        continue
                    try:
                        candidate = json.loads(line)
                    except ValueError:
                        index, raw = i, line
                        break
                    if self._due(candidate):
                        index, raw = i, line
                        break
                if index is None:
                    return None
                lines.pop(index)
                tmp = self.queue_file.with_name(
                    f".{self.queue_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.chmod(tmp, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("".join(lines))
                os.replace(tmp, self.queue_file)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        try:
            job = json.loads(raw)
        except ValueError:
            return {"id": uuid.uuid4().hex[:12], "_invalid": raw[:200]}
        if not isinstance(job, dict):
            return {"id": uuid.uuid4().hex[:12], "_invalid": raw[:200]}
        return job

    # -- dead-letter -------------------------------------------------------

    def dead_letter_count(self) -> int:
        """Number of parked jobs; raises DeadLetterError if the file is unreadable/corrupt."""
        return len(_read_dead_letter_entries(self.dead_letter_file))

    @staticmethod
    def _queued_ids(path: Path) -> set[str]:
        """Job ids currently present in the queue file (best-effort, skips bad lines)."""
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return set()
        ids: set[str] = set()
        for line in lines:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                ids.add(item["id"])
        return ids

    def requeue_dead_letter(self, job_id: str) -> dict | None:
        """Move one parked job back onto the queue with its retry state reset.

        Removes the matching dead-letter entry (under the dead-letter flock so
        two workers racing on the same job only one wins) and appends the job
        to the queue without ``_retries`` / ``_not_before`` / ``_last_error``.
        If the id is already queued (e.g. a crash between the queue append and
        the dead-letter replace, then a retry), the stale parked entry is dropped
        without appending the job a second time.  Returns the requeued job, or
        ``None`` when no parked entry has that id.
        """
        if not isinstance(job_id, str) or not job_id:
            raise OpenCodeWorkerError("job_id must be a non-empty string")
        path = self.dead_letter_file
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(path.suffix + ".lock")
        with open(lock_path, "a+") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                if not path.exists():
                    return None
                entries = _read_dead_letter_entries(path)
                matches = [e for e in entries if str(e.get("job_id") or "") == job_id]
                if not matches:
                    return None
                entry = matches[-1]
                raw_job = entry.get("job")
                if not isinstance(raw_job, dict):
                    raise DeadLetterError(
                        f"dead-letter entry for {job_id!r} has no job payload to requeue")
                job = {k: v for k, v in raw_job.items()
                       if k not in ("_retries", "_not_before", "_last_error")}
                job["id"] = job_id
                remaining = [e for e in entries
                             if str(e.get("job_id") or "") != job_id]
                tmp = path.with_name(
                    f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                try:
                    os.chmod(tmp, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fd = -1
                        fh.write("".join(json.dumps(e) + "\n" for e in remaining))
                        fh.flush()
                        os.fsync(fh.fileno())
                    # Append to the queue before dropping the parked entry: a
                    # crash leaves a duplicate, never a lost job.  Re-running
                    # requeue is idempotent: an id already in the queue is not
                    # appended again, the stale parked entry is just dropped.
                    if job_id not in self._queued_ids(self.queue_file):
                        self._append_jsonl(self.queue_file, job)
                    os.replace(tmp, path)
                except Exception:
                    if fd >= 0:
                        os.close(fd)
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
                    raise
                return job
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _park(self, job: dict, record: dict, job_id: str, reason: str, retries: int) -> None:
        attempts = []
        for attempt in record.get("attempts") or []:
            if not isinstance(attempt, dict):
                continue
            attempts.append({
                "model": attempt.get("model"),
                "success": attempt.get("success"),
                "rc": attempt.get("rc"),
                "error": None if attempt.get("error") is None
                else str(attempt["error"])[:DEAD_LETTER_REASON_CHARS],
                "rate_limited": attempt.get("rate_limited"),
            })
        entry = {
            "job_id": job_id,
            "failed_at": self._clock(),
            "retries": retries,
            "reason": reason,
            "attempts": attempts,
            "job": {k: v for k, v in job.items() if k != "_not_before"},
        }
        self._append_jsonl(self.dead_letter_file, entry)
        record["retries"] = retries
        record["parked"] = True
        record["dead_letter_file"] = str(self.dead_letter_file)
        log.warning("opencode job %s parked in dead-letter after %d retries: %s",
                    job_id, retries, reason)

    def settle_failure(self, job: dict, record: dict) -> dict:
        """Re-queue a failed job up to ``max_retries`` times, then park it.

        The failure reason is carried in ``record["error"]``; a permanent failure
        (``record["retryable"] is False``) is parked without retrying.
        """
        job_id = str(record.get("job_id") or job.get("id") or "")
        reason = str(record.get("error") or "opencode worker failed")[:DEAD_LETTER_REASON_CHARS]
        retries = job.get("_retries")
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            retries = 0
        retryable = record.get("retryable") is not False
        if retryable and retries < self.max_retries:
            retry_no = retries + 1
            retry_job = {k: v for k, v in job.items() if k != "_not_before"}
            retry_job["_retries"] = retry_no
            retry_job["_last_error"] = reason
            delay = 0.0
            if self.retry_backoff > 0:
                delay = min(self.backoff_max, self.retry_backoff * (2 ** (retry_no - 1)))
            if delay > 0:
                retry_job["_not_before"] = self._clock() + delay
            self._append_jsonl(self.queue_file, retry_job)
            record["retries"] = retry_no
            record["requeued"] = True
            if delay > 0:
                record["next_attempt_at"] = retry_job["_not_before"]
            log.warning("opencode job %s failed (%s); re-queued for retry %d/%d",
                        job_id, reason, retry_no, self.max_retries)
            return record
        self._park(job, record, job_id, reason, retries)
        return record

    def _settle_and_finish(self, job: dict, record: dict, tokens: dict) -> None:
        """Settle a popped job's failure, then write its result record.

        Settling runs after the job has been popped from the queue, so a failed
        append (read-only dir, full disk) must not be swallowed: the failed
        record is still written to ``opencode_jobs.jsonl`` when possible and a
        :class:`DeadLetterError` propagates loudly to the pool caller.
        """
        job_id = str(record.get("job_id") or job.get("id") or "")
        try:
            self.settle_failure(job, record)
        except Exception as e:  # noqa: BLE001 - re-raised as DeadLetterError below
            try:
                self._finish(record, tokens)
            except Exception:  # noqa: BLE001 - keep the original settle failure loud
                log.error("could not record unsettled opencode job %s", job_id, exc_info=True)
            log.error("opencode dead-letter settle failed for job %s", job_id, exc_info=True)
            raise DeadLetterError(
                f"cannot settle failed opencode job {job_id}: {e}") from e
        self._finish(record, tokens)

    def _run_claimed(self, job: dict) -> dict:
        """Run a job claimed from the queue and settle any failure."""
        try:
            return self.run_job(job, settle=True)
        except DeadLetterError:
            raise
        except Exception as e:  # noqa: BLE001 - a worker crash is a failed job
            log.warning("opencode worker crashed", exc_info=True)
            record = {"job_id": str(job.get("id") or ""), "success": False,
                      "seconds": 0.0, "error": f"worker crashed: {e}", "attempts": []}
            self._settle_and_finish(job, record, {})
            return record

    # -- backoff -----------------------------------------------------------

    def _backoff_remaining(self) -> float:
        return max(0.0, self._backoff_until - self._clock())

    def _apply_backoff(self, retry_after: float | None = None) -> float:
        with self._lock:
            self._rate_limit_streak += 1
            delay = min(self.backoff_max, self.backoff_base * (2 ** min(self._rate_limit_streak - 1, 10)))
            if retry_after:
                delay = max(delay, float(retry_after))
            self._backoff_until = max(self._backoff_until, self._clock() + delay)
            remaining = self._backoff_until - self._clock()
        log.warning("opencode free tier rate limited; backing off %.1fs", remaining)
        return remaining

    def _next_model(self) -> str:
        with self._lock:
            model = self.models[self._rr % len(self.models)]
            self._rr += 1
        return model

    # -- one job -----------------------------------------------------------

    def _job_prompt(self, job: dict) -> str:
        prompt = job.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            return prompt
        prompt_file = job.get("prompt_file")
        if isinstance(prompt_file, str) and prompt_file:
            path = Path(prompt_file).expanduser()
            if not path.is_absolute():
                path = self.queue_file.parent / path
            return path.read_text(encoding="utf-8")
        raise OpenCodeWorkerError("job has neither prompt nor prompt_file")

    def _record_attempt(self, result: WorkerResult, job_id: str) -> None:
        if self.store is None:
            return
        tok = result.tokens or {}
        usage = None
        if any(tok.get(k) for k in ("input", "output", "total", "reasoning", "cache_read")):
            usage = {
                "prompt_tokens": tok.get("input"),
                "completion_tokens": tok.get("output"),
                "total_tokens": tok.get("total"),
                "reasoning_tokens": tok.get("reasoning"),
                "cached_tokens": tok.get("cache_read"),
            }
        error = None
        if not result.success:
            error = (result.error or "opencode worker failed")[:400]
        try:
            self.store.record(
                PROVIDER, result.model[len(LOCAL_PREFIX):], result.success, result.seconds,
                error=error, usage=usage, task_id=job_id, role="opencode-worker",
            )
            if result.rate_limited and not result.success:
                self.store.record_rate_limit(PROVIDER, result.model[len(LOCAL_PREFIX):],
                                             result.retry_after)
                self.store.cool(PROVIDER, retry_after=result.retry_after)
        except Exception:  # noqa: BLE001 - accounting must never fail a completed job
            log.warning("opencode usage record failed", exc_info=True)

    def run_job(self, job: dict, *, settle: bool = False) -> dict:
        """Run one claimed job to a result record (with retry on another model).

        ``settle=True`` (the queue drain path) also re-queues or parks a failed
        job via :meth:`settle_failure` before the record is written to the jobs
        log.  A direct one-shot run (the CLI) leaves that to its caller.
        """
        self._load_state()
        self.models  # resolve before any process starts
        job_id = str(job.get("id") or uuid.uuid4().hex[:12])
        started = self._clock()
        base = {"job_id": job_id, "started": started}
        if job.get("_invalid") is not None:
            record = {**base, "success": False, "seconds": 0.0, "retryable": False,
                      "error": "invalid queue line (not a JSON object)", "attempts": []}
            if settle:
                self._settle_and_finish(job, record, {})
            else:
                self._finish(record, {})
            return record
        pinned = job.get("model")
        if pinned is not None:
            if pinned not in self.models:
                record = {**base, "success": False, "seconds": 0.0, "attempts": [],
                          "retryable": False,
                          "error": f"pinned model {pinned!r} is not in the resolved Zen free list"}
                if settle:
                    self._settle_and_finish(job, record, {})
                else:
                    self._finish(record, {})
                return record
            models = [pinned]
        else:
            models = [None] * self.max_attempts
        raw_workdir = Path(job.get("workdir") or (self.state_dir / "opencode-jobs" / job_id)).expanduser()
        try:
            from .selfbuild.sandbox import SandboxError, validate_workdir
            workdir = validate_workdir(raw_workdir)
        except SandboxError as e:
            record = {**base, "success": False, "seconds": 0.0, "attempts": [],
                      "retryable": False, "error": f"invalid job workdir: {e}"}
            if settle:
                self._settle_and_finish(job, record, {})
            else:
                self._finish(record, {})
            return record
        try:
            prompt = self._job_prompt(job)
        except (OpenCodeWorkerError, OSError) as e:
            record = {**base, "success": False, "seconds": 0.0, "attempts": [],
                      "retryable": False, "error": f"cannot read job prompt: {e}"}
            if settle:
                self._settle_and_finish(job, record, {})
            else:
                self._finish(record, {})
            return record
        attempts: list[dict] = []
        answer: str | None = None
        last_error = None
        chosen: str | None = None
        with self._lock:
            self._inflight[job_id] = {"started": started}
        self._write_state()
        try:
            for attempt_index, wanted in enumerate(models):
                if attempt_index:
                    self._sleep(self.retry_delay)
                wait = self._backoff_remaining()
                if wait > 0:
                    self._sleep(wait)
                model = wanted or self._next_model()
                result: WorkerResult = self._runner(model, prompt, str(workdir))
                chosen = model
                self._record_attempt(result, job_id)
                attempts.append({
                    "model": model, "success": result.success, "rc": result.rc,
                    "seconds": result.seconds, "tokens": result.tokens,
                    "cost": result.cost, "session_id": result.session_id,
                    "error": result.error, "rate_limited": result.rate_limited,
                })
                if result.success:
                    answer = result.text
                    last_error = None
                    with self._lock:
                        self._rate_limit_streak = 0
                    break
                last_error = result.error or "opencode worker failed"
                if result.rate_limited:
                    self._apply_backoff(result.retry_after)
        finally:
            with self._lock:
                self._inflight.pop(job_id, None)

        success = answer is not None
        if success:
            workdir.mkdir(parents=True, exist_ok=True)
            (workdir / ANSWER_FILE).write_text(answer, encoding="utf-8")
            out = job.get("out")
            if isinstance(out, str) and out:
                out_path = Path(out).expanduser()
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(answer, encoding="utf-8")
        record = {
            **base, "job_id": job_id, "model": chosen, "success": success,
            "seconds": round(self._clock() - started, 3), "error": last_error,
            "answer_file": str(workdir / ANSWER_FILE) if success else None,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16],
            "attempts": attempts,
        }
        tokens = attempts[-1]["tokens"] if attempts else {}
        if not success and settle:
            self._settle_and_finish(job, record, tokens)
        else:
            self._finish(record, tokens)
        return record

    def _finish(self, record: dict, tokens: dict) -> None:
        with self._lock:
            if record.get("success"):
                self._jobs["done"] += 1
            else:
                self._jobs["failed"] += 1
            if tokens:
                for src, dst in (("input", "prompt"), ("output", "completion"), ("total", "total"),
                                 ("reasoning", "reasoning"), ("cache_read", "cached")):
                    value = tokens.get(src)
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        self._tokens[dst] += int(value)
            for attempt in record.get("attempts") or []:
                stats = self._model_stats.setdefault(
                    attempt["model"], {"ok": 0, "failed": 0, "rate_limited": 0, "tokens": 0})
                if attempt["success"]:
                    stats["ok"] += 1
                else:
                    stats["failed"] += 1
                if attempt.get("rate_limited"):
                    stats["rate_limited"] += 1
                stats["tokens"] += int((attempt.get("tokens") or {}).get("total") or 0)
        self.jobs_file.parent.mkdir(parents=True, exist_ok=True)
        with self._state_lock:
            with self._open_private_append(self.jobs_file) as fh:
                fh.write(json.dumps(record) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        self._write_state()

    # -- drain loops -------------------------------------------------------

    def run_once(self, max_jobs: int | None = None, desired: int | None = None) -> dict:
        """Drain what the queue holds right now with up to ``desired`` workers.

        Stops early when a rate-limit backoff is active and nothing is in
        flight; remaining jobs stay in the queue for the next tick.
        """
        self._load_state()
        self.models
        limit = self._desired() if desired is None else max(0, min(int(desired), self.max_concurrency))
        limit = max(1, limit)  # a run_once() call always makes progress on at least one job
        results: list[dict] = []
        pending: list[concurrent.futures.Future] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, self.max_concurrency)) as pool:
            while True:
                while len(pending) < limit and (max_jobs is None or len(results) + len(pending) < max_jobs):
                    if self._backoff_remaining() > 0:
                        break
                    job = self.claim_job()
                    if job is None:
                        break
                    pending.append(pool.submit(self._run_claimed, job))
                if not pending:
                    break
                done, _ = concurrent.futures.wait(
                    pending, timeout=self.state_refresh,
                    return_when=concurrent.futures.FIRST_COMPLETED)
                if not done:
                    # Heartbeat: refresh the state snapshot while jobs are in
                    # flight so `updated` never freezes and the autoscaler /
                    # /v1/status keep seeing the live workers past 180 s.
                    self._write_state()
                    continue
                for future in done:
                    pending.remove(future)
                    try:
                        results.append(future.result())
                    except DeadLetterError:
                        raise
                    except Exception as e:  # noqa: BLE001 - a worker crash is a failed job
                        log.warning("opencode worker crashed", exc_info=True)
                        results.append({"success": False, "error": f"worker crashed: {e}"})
        summary = self.summary()
        summary["ran"] = len(results)
        summary["succeeded"] = sum(1 for r in results if r.get("success"))
        summary["requeued"] = sum(1 for r in results if r.get("requeued"))
        summary["parked"] = sum(1 for r in results if r.get("parked"))
        return summary

    def run_forever(self, max_jobs: int | None = None) -> None:  # pragma: no cover - service loop
        self._load_state()
        self.models
        ran = 0
        while True:
            desired = self._desired()
            if desired <= 0:
                self._write_state()
                self._sleep(self.poll_seconds)
                continue
            if self._backoff_remaining() > 0 or self.queue_depth() == 0:
                self._write_state()
                self._sleep(self.poll_seconds)
                continue
            remaining = None if max_jobs is None else max(0, max_jobs - ran)
            if remaining == 0:
                return
            summary = self.run_once(max_jobs=remaining, desired=desired)
            ran += summary.get("ran", 0)
            if summary.get("ran", 0) == 0 and self.queue_depth() > 0:
                self._sleep(self.poll_seconds)

    # -- inspection --------------------------------------------------------

    def summary(self) -> dict:
        self._load_state()
        with self._lock:
            return {
                "queue_file": str(self.queue_file),
                "queue_depth": self.queue_depth(),
                "dead_letter_file": str(self.dead_letter_file),
                "dead_letter_count": self.dead_letter_count(),
                "desired": self._desired(),
                "running": len(self._inflight),
                "backoff_remaining": round(self._backoff_remaining(), 1),
                "jobs": dict(self._jobs),
                "tokens": dict(self._tokens),
                "by_model": {k: dict(v) for k, v in self._model_stats.items()},
                "models": list(self._models or []),
                "max_concurrency": self.max_concurrency,
                "max_retries": self.max_retries,
            }


# --------------------------------------------------------------------------- adapter

class OpenCodeWorkerAdapter:
    """Autoscaler plugin adapter for the opencode CLI worker pool.

    The autoscaler instantiates plugins as ``Cls(cfg["autoscaler"])``, so this
    reads the state directory from ``autoscaler.state_dir`` if set, else
    ``MEGACOOK_STATE_DIR``, else the standard ``~/.local/state/megacook``.
    The pool service (:class:`WorkerPool`) writes the state snapshot and reads
    the desired-concurrency file this adapter writes.
    """

    def __init__(self, autoscaler_cfg: dict | None = None, *, clock=time.time):
        self._clock = clock
        a = autoscaler_cfg or {}
        base = (a.get("state_dir") or os.environ.get("MEGACOOK_STATE_DIR")
                or "~/.local/state/megacook")
        self.state_dir = Path(base).expanduser()
        self.queue_file = Path(a.get("opencode_queue_file") or self.state_dir / DEFAULT_QUEUE_FILE).expanduser()
        self.desired_file = self.state_dir / DESIRED_FILE
        self.state_file = self.state_dir / STATE_FILE
        self.max_workers = int(a.get("max_workers") or 8)
        self.stale_seconds = 180.0

    def queue_depth(self) -> int:
        try:
            with open(self.queue_file, encoding="utf-8") as fh:
                return sum(1 for line in fh if line.strip())
        except OSError:
            return 0

    def current_workers(self) -> int:
        try:
            state = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return 0
        if not isinstance(state, dict):
            return 0
        if self._clock() - float(state.get("updated") or 0) > self.stale_seconds:
            return 0
        try:
            return max(0, int(state.get("running") or 0))
        except (TypeError, ValueError):
            return 0

    def set_workers(self, n: int) -> None:
        n = max(0, min(int(n), self.max_workers))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.desired_file.with_suffix(".desired.tmp")
        tmp.write_text(json.dumps({"desired": n, "ts": self._clock(), "pid": os.getpid()}),
                       encoding="utf-8")
        os.replace(tmp, self.desired_file)
