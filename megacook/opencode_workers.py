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
* Each job is checkpointed mid-task (:mod:`megacook.worker_checkpoint`): the
  opencode session id, steps and tokens are written as events stream in, and a
  crash or killed worker is resumed with ``opencode run --session <id>`` in the
  same conversation instead of restarting the task.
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
from .worker_checkpoint import (
    CheckpointError, CheckpointStore, ZERO_TOKENS, current_owner,
    kill_recorded_process, owner_alive, proc_start_time, same_process_alive,
)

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
RETRY_AFTER_RE = re.compile(r"(?i)retry[\s_-]?after[:\s=]+(\d+)")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

# Sent with ``--session <id>`` after a crash/restart or a killed worker:
# opencode keeps the whole conversation in the session, so the continuation
# only needs to say what happened and that the task is not finished.
CONTINUE_PROMPT = (
    "Your previous turn on this task was interrupted mid-run by a crash or restart. "
    "The conversation and every file you already changed are intact. "
    "Continue the task from where you stopped; do not start over or repeat steps "
    "that already succeeded. When the task is finished, give your final answer."
)

ANSWER_FILE = "opencode-answer.md"
JOBS_FILE = "opencode_jobs.jsonl"
STATE_FILE = "opencode_workers.json"
DESIRED_FILE = "opencode_workers.desired"
DEFAULT_QUEUE_FILE = "opencode_queue.jsonl"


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
    steps: int = 0
    resumed: bool = False

    def to_dict(self) -> dict:
        return {
            "model": self.model, "success": self.success, "rc": self.rc,
            "seconds": self.seconds, "text": self.text, "tokens": self.tokens,
            "cost": self.cost, "session_id": self.session_id, "error": self.error,
            "rate_limited": self.rate_limited, "retry_after": self.retry_after,
            "timed_out": self.timed_out, "started": self.started,
            "steps": self.steps, "resumed": self.resumed,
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
        if name.startswith("MEGACOOK_") or name == "OPENCODE_GO_API_KEY":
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
            err = event.get("error")
            if isinstance(err, dict):
                err = err.get("message") or err.get("name") or json.dumps(err)[:200]
            errors.append(str(err)[:400])
        if session is None and event.get("sessionID"):
            session = str(event["sessionID"])
    if tokens["total"] == 0 and (tokens["input"] or tokens["output"]):
        tokens["total"] = tokens["input"] + tokens["output"]
    return {"text": "\n".join(parts).strip(), "tokens": tokens, "cost": cost,
            "session_id": session, "errors": errors, "steps": steps}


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


def _parse_event_line(line: str) -> dict | None:
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        event = json.loads(text)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def run_worker(model: str, prompt: str, workdir, *, opencode_bin: str = "opencode",
               timeout: float = 900.0, env: dict | None = None,
               answer_file: str | None = None, clock=time.time, sandbox: bool = True,
               home=None, auth_file=None, bwrap: str = "bwrap",
               session_id: str | None = None, continue_prompt: str | None = None,
               event_log: str | None = None, on_event=None, on_spawn=None) -> WorkerResult:
    """Run one prompt as one ``opencode run`` worker process.

    ``session_id`` resumes an existing opencode session with ``--session <id>``
    (the continuation message is ``continue_prompt`` when given, else
    ``prompt``) instead of starting a new conversation; the worker pool passes
    the session recorded in a job checkpoint so a killed worker continues its
    own task.

    ``event_log`` receives every stdout line appended and flushed as it
    arrives; ``on_event(event, line)`` is called for each JSON event line while
    the worker runs (the pool checkpoints the session id and step count from
    these); ``on_spawn(pid)`` is called once right after the child starts.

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
    if session_id is not None:
        if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
            raise OpenCodeWorkerError(f"invalid opencode session id {session_id!r}")
    message = continue_prompt if (session_id and isinstance(continue_prompt, str)
                                  and continue_prompt.strip()) else prompt
    if len(message) > 100_000:
        raise OpenCodeWorkerError(f"prompt is {len(message)} chars; argv limit is 100000")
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
    args = [opencode_bin, "run", "--format", "json", "--model", model]
    if session_id:
        args += ["--session", session_id]
    args.append(message)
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
    if on_spawn is not None:
        try:
            on_spawn(proc.pid)
        except Exception:  # noqa: BLE001 - a progress callback must not orphan the worker
            log.warning("opencode on_spawn callback failed", exc_info=True)

    # Stream both pipes while the worker runs: every line is journaled and
    # every JSON event is handed to ``on_event`` immediately, so a crash of the
    # pool (or a kill of this worker) leaves an accurate checkpoint behind.
    out_lines: list[str] = []
    err_lines: list[str] = []
    log_fh = None
    if event_log:
        try:
            Path(event_log).parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(event_log, "a", encoding="utf-8")
        except OSError:
            log.warning("cannot open event log %s", event_log, exc_info=True)
            log_fh = None

    def _pump(stream, sink, callback):
        try:
            for line in stream:
                sink.append(line)
                if log_fh is not None:
                    try:
                        log_fh.write(line)
                        log_fh.flush()
                    except (OSError, ValueError):
                        pass
                if callback is not None:
                    event = _parse_event_line(line)
                    if event is not None:
                        try:
                            callback(event, line)
                        except Exception:  # noqa: BLE001 - callback errors never kill the worker
                            log.warning("opencode event callback failed", exc_info=True)
        except (OSError, ValueError):
            pass

    out_thread = threading.Thread(target=_pump, args=(proc.stdout, out_lines, on_event),
                                  name="opencode-stdout", daemon=True)
    err_thread = threading.Thread(target=_pump, args=(proc.stderr, err_lines, None),
                                  name="opencode-stderr", daemon=True)
    out_thread.start()
    err_thread.start()
    timed_out = False
    try:
        rc = proc.wait(timeout=max(0.0, timeout))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):  # pragma: no cover - defensive
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            pass
        rc = -9
    out_thread.join(timeout=10)
    err_thread.join(timeout=10)
    if log_fh is not None:
        try:
            log_fh.close()
        except OSError:
            pass
    for stream in (proc.stdout, proc.stderr):
        try:
            stream.close()
        except OSError:
            pass
    out = "".join(out_lines)
    err = "".join(err_lines)
    seconds = round(time.monotonic() - t0, 3)
    parsed = parse_events(out)
    text = parsed["text"]
    combined = f"{out or ''}\n{err or ''}"
    rate_limited = bool(RATE_LIMIT_RE.search(combined))
    match = RETRY_AFTER_RE.search(combined)
    retry_after = float(match.group(1)) if match else None
    error = parsed["errors"][0] if parsed["errors"] else None
    if timed_out:
        error = f"timeout after {timeout:g}s"
    elif rc != 0 and not error:
        error = ((err or "").strip() or (out or "").strip() or f"exit {rc}")[-400:]
    elif rc == 0 and not text and not error:
        error = "empty answer"
    success = (rc == 0 and not timed_out and bool(text))
    if answer_file:
        path = Path(answer_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if success else (error or ""), encoding="utf-8")
    return WorkerResult(
        model=model, success=success, rc=rc, seconds=seconds, text=text[:20000],
        tokens=parsed["tokens"], cost=parsed["cost"], session_id=parsed["session_id"],
        error=None if success and not parsed["errors"] else (error or (parsed["errors"][0] if parsed["errors"] else None)),
        rate_limited=rate_limited, retry_after=retry_after, timed_out=timed_out,
        started=started, steps=parsed["steps"], resumed=bool(session_id),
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
        self.jobs_file = self.state_dir / JOBS_FILE
        self.state_file = self.state_dir / STATE_FILE
        self.desired_file = self.state_dir / DESIRED_FILE
        self.bin = self.oc.get("bin") or "opencode"
        self.max_concurrency = int(self.oc.get("max_concurrency") or 8)
        self.job_timeout = float(self.oc.get("job_timeout_seconds") or 900)
        self.max_attempts = max(1, int(self.oc.get("max_attempts") or 2))
        self.checkpoint_dir = Path(
            self.oc.get("checkpoint_dir") or self.state_dir / "opencode-checkpoints"
        ).expanduser()
        self.checkpoints = CheckpointStore(self.checkpoint_dir)
        self.instance_id = uuid.uuid4().hex
        self._owner_info = current_owner(self.instance_id)
        self.backoff_base = float(self.oc.get("backoff_base_seconds") or 30)
        self.backoff_max = float(self.oc.get("backoff_max_seconds") or 600)
        self.poll_seconds = float(self.oc.get("poll_seconds") or 2)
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

    def enqueue(self, job: dict) -> dict:
        """Append one job to the queue file (the pool's only writer)."""
        if not isinstance(job, dict):
            raise OpenCodeWorkerError("job must be a JSON object")
        job = dict(job)
        job.setdefault("id", uuid.uuid4().hex[:12])
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.queue_file.with_suffix(self.queue_file.suffix + ".lock")
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with open(self.queue_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(job) + "\n")
            fcntl.flock(lock, fcntl.LOCK_UN)
        return job

    def queue_depth(self) -> int:
        try:
            with open(self.queue_file, encoding="utf-8") as fh:
                return sum(1 for line in fh if line.strip())
        except OSError:
            return 0

    def claim_job(self) -> dict | None:
        """Pop the first job (atomically, across threads and processes).

        The claim checkpoint is written *before* the queue line is removed,
        under the same queue lock: a crash between the two leaves both a queue
        line and a ``claimed`` checkpoint, and :meth:`recover` dedupes them.
        """
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.queue_file.with_suffix(self.queue_file.suffix + ".lock")
        job: dict | None = None
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    lines = self.queue_file.read_text(encoding="utf-8").splitlines(keepends=True)
                except FileNotFoundError:
                    return None
                index = next((i for i, line in enumerate(lines) if line.strip()), None)
                if index is None:
                    return None
                raw = lines.pop(index)
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("id") is not None:
                    job = parsed
                    try:
                        before = self.checkpoints.load_or_none(str(parsed["id"]))
                        self.checkpoints.claim(parsed, self._owner())
                        if before is not None and before.get("status") == "resumable":
                            # Recovered job whose queue line predates recovery:
                            # flag it so run_job continues the recorded session.
                            job["_resume"] = True
                    except Exception:  # noqa: BLE001 - never lose a claim to checkpoint I/O
                        log.warning("could not write claim checkpoint for %s",
                                    parsed.get("id"), exc_info=True)
                tmp = self.queue_file.with_name(
                    f".{self.queue_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text("".join(lines), encoding="utf-8")
                os.replace(tmp, self.queue_file)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
        if job is not None:
            return job
        return {"id": uuid.uuid4().hex[:12], "_invalid": raw[:200]}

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

    # -- checkpoints -------------------------------------------------------

    def _owner(self) -> dict:
        owner = dict(self._owner_info)
        owner["start"] = proc_start_time(owner.get("pid") or os.getpid())
        return owner

    def _queued_job_ids(self) -> set[str]:
        try:
            lines = self.queue_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return set()
        ids: set[str] = set()
        for line in lines:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("id") is not None:
                ids.add(str(obj["id"]))
        return ids

    def _prepend_job(self, job: dict) -> bool:
        """Put one job at the head of the queue (never duplicate a job id)."""
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.queue_file.with_suffix(self.queue_file.suffix + ".lock")
        with open(lock_path, "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                try:
                    lines = [line for line in
                             self.queue_file.read_text(encoding="utf-8").splitlines(keepends=True)
                             if line.strip()]
                except FileNotFoundError:
                    lines = []
                for line in lines:
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and str(obj.get("id")) == str(job.get("id")):
                        return False
                lines.insert(0, json.dumps(job) + "\n")
                tmp = self.queue_file.with_name(
                    f".{self.queue_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                tmp.write_text("".join(lines), encoding="utf-8")
                os.replace(tmp, self.queue_file)
                return True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def recover(self) -> list[dict]:
        """Re-queue jobs left mid-run by a pool process that is no longer alive.

        The checkpoint on disk is the source of truth (the Edge Engine restart
        model): a ``claimed``/``running`` checkpoint whose recorded owner
        process no longer exists is a crashed or stopped pool.  Its job spec
        goes back at the head of the queue flagged ``_resume`` so the next
        claim continues the same opencode session from the checkpoint instead
        of starting the task again.  Idempotent: only ``claimed``/``running``
        checkpoints are acted on and a job already queued is never duplicated.
        """
        recovered: list[dict] = []
        try:
            checkpoints = self.checkpoints.all_checkpoints()
        except OSError:  # pragma: no cover - defensive
            return recovered
        queued = self._queued_job_ids()
        for cp in checkpoints:
            if cp.get("status") not in ("claimed", "running"):
                continue
            job_id = str(cp.get("job_id") or "")
            if not job_id:
                continue
            owner = cp.get("owner")
            if job_id in self._inflight and isinstance(owner, dict) \
                    and owner.get("instance") == self.instance_id:
                continue  # this pool is running it right now
            if owner_alive(owner):
                continue  # another live pool process owns it
            # The pool that owned this job is gone; if its worker child is
            # somehow still running (non-sandbox mode), stop it before another
            # worker resumes the same job in the same workdir.
            if kill_recorded_process(cp.get("child_pid"), cp.get("child_start")):
                log.warning("killed orphaned worker child %s of job %s",
                            cp.get("child_pid"), job_id)
                try:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline and same_process_alive(
                            cp.get("child_pid"), cp.get("child_start")):
                        time.sleep(0.05)
                except Exception:  # noqa: BLE001 - best effort wait for the reaper
                    pass
            if job_id in queued:
                recovered.append(self.checkpoints.save(
                    {**cp, "status": "resumable", "heartbeat_at": time.time()}))
                continue
            spec = self.checkpoints.load_job(job_id)
            if not spec or not isinstance(spec.get("job"), dict):
                log.warning("checkpoint for %s has no job spec; cannot resume it", job_id)
                self.checkpoints.save({**cp, "status": "failed", "owner": None,
                                       "error": "checkpoint job spec missing"})
                continue
            job = dict(spec["job"])
            job["id"] = job_id
            job["_resume"] = True
            self._prepend_job(job)
            recovered.append(self.checkpoints.save(
                {**cp, "status": "resumable", "heartbeat_at": time.time()}))
        if recovered:
            log.info("opencode pool recovered %d checkpointed job(s): %s",
                     len(recovered), ", ".join(str(c.get("job_id")) for c in recovered))
        return recovered

    def _fail_checkpoint(self, job_id: str, error: str | None) -> None:
        try:
            cp = self.checkpoints.load_or_none(job_id)
            if cp is not None and cp.get("status") not in ("done", "failed"):
                self.checkpoints.save({**cp, "status": "failed", "error": error,
                                       "owner": None, "child_pid": None, "child_start": None})
        except Exception:  # noqa: BLE001 - a failed job must not fail on audit writes
            log.warning("could not finalize checkpoint for %s", job_id, exc_info=True)

    def _recorded(self, job_id: str) -> bool:
        """True if the jobs file already holds a record for this job id."""
        try:
            lines = self.jobs_file.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        for line in reversed(lines):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and str(obj.get("job_id")) == str(job_id):
                return True
        return False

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
            if result.rate_limited:
                self.store.record_rate_limit(PROVIDER, result.model[len(LOCAL_PREFIX):],
                                             result.retry_after)
                self.store.cool(PROVIDER, retry_after=result.retry_after)
        except Exception:  # noqa: BLE001 - accounting must never fail a completed job
            log.warning("opencode usage record failed", exc_info=True)

    def run_job(self, job: dict) -> dict:
        """Run one claimed job to a result record, resuming from its checkpoint.

        Every job gets a checkpoint (``status=running``) before the worker
        starts; the opencode session id, step count, tokens and child pid are
        updated as events arrive.  A job flagged ``_resume`` by :meth:`recover`
        -- or a retry after the worker child was killed mid-task -- continues
        the same opencode session (``--session <id>``) with the continuation
        prompt instead of starting the task over.
        """
        self._load_state()
        self.models  # resolve before any process starts
        job_id = str(job.get("id") or uuid.uuid4().hex[:12])
        started = self._clock()
        base = {"job_id": job_id, "started": started}
        resume = bool(job.get("_resume"))
        if job.get("_invalid") is not None:
            record = {**base, "success": False, "seconds": 0.0,
                      "error": "invalid queue line (not a JSON object)", "attempts": []}
            self._finish(record, {})
            return record
        pinned = job.get("model")
        if pinned is not None:
            if pinned not in self.models:
                record = {**base, "success": False, "seconds": 0.0, "attempts": [],
                          "error": f"pinned model {pinned!r} is not in the resolved Zen free list"}
                self._fail_checkpoint(job_id, record["error"])
                self._finish(record, {})
                return record
            models = [pinned]
            total_attempts = 1
        else:
            models = [None] * self.max_attempts
            total_attempts = self.max_attempts
        raw_workdir = Path(job.get("workdir") or (self.state_dir / "opencode-jobs" / job_id)).expanduser()
        try:
            from .selfbuild.sandbox import SandboxError, validate_workdir
            workdir = validate_workdir(raw_workdir)
        except SandboxError as e:
            record = {**base, "success": False, "seconds": 0.0, "attempts": [],
                      "error": f"invalid job workdir: {e}"}
            self._fail_checkpoint(job_id, record["error"])
            self._finish(record, {})
            return record
        try:
            prompt = self._job_prompt(job)
        except (OpenCodeWorkerError, OSError) as e:
            record = {**base, "success": False, "seconds": 0.0, "attempts": [],
                      "error": f"cannot read job prompt: {e}"}
            self._fail_checkpoint(job_id, record["error"])
            self._finish(record, {})
            return record
        prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]

        cp = self.checkpoints.load_or_none(job_id)
        same_generation = bool(
            cp is not None
            and cp.get("prompt_sha256") in (None, prompt_sha)
            and cp.get("status") not in ("done", "failed")
        )
        if resume and cp is not None and isinstance(cp.get("record"), dict) \
                and cp.get("prompt_sha256") in (None, prompt_sha):
            # The crashed run had already finished and saved its result; replay
            # it once (never twice) instead of running the task again.
            saved = dict(cp["record"])
            if not self._recorded(job_id):
                self._finish(saved, (saved.get("attempts") or [{}])[-1].get("tokens") or {})
            self.checkpoints.save({**cp, "status": "done", "owner": None,
                                   "child_pid": None, "child_start": None})
            return saved
        resume_session = None
        if resume and same_generation and cp.get("session_id"):
            resume_session = str(cp["session_id"])
        if same_generation:
            prior_attempts = list(cp.get("attempts") or [])
            resume_count = int(cp.get("resume_count") or 0)
            prior_model = cp.get("model") or (
                prior_attempts[-1].get("model") if prior_attempts else None)
            cp = {**cp, "prompt_sha256": prompt_sha, "workdir": str(workdir)}
            if resume_session:
                resume_count += 1
        else:
            prior_attempts = []
            resume_count = 0
            prior_model = None
            now = time.time()
            cp = {
                "version": 1, "job_id": job_id, "status": "claimed",
                "prompt_sha256": prompt_sha, "model": None, "workdir": str(workdir),
                "session_id": None, "steps": 0, "tokens": dict(ZERO_TOKENS),
                "attempt_index": 0, "attempts": [], "resume_count": 0,
                "resumed": False, "owner": None, "child_pid": None, "child_start": None,
                "created_at": now, "updated_at": now, "heartbeat_at": now,
                "answer": None, "record": None, "error": None,
            }
        self.checkpoints.save_job(job_id, {k: v for k, v in job.items() if k != "_resume"},
                                  prompt=prompt)
        cp = {**cp, "status": "running", "owner": self._owner(), "resume_count": resume_count,
              "attempts": prior_attempts, "resumed": bool(resume_session),
              "heartbeat_at": time.time(), "error": None, "child_pid": None,
              "child_start": None}
        self.checkpoints.save(cp)

        attempts: list[dict] = prior_attempts
        answer: str | None = None
        last_error = None
        chosen: str | None = prior_model if resume_session else None
        event_log = str(self.checkpoints.events_path(job_id))
        cp_lock = threading.RLock()

        def _run(model: str, session: str | None) -> WorkerResult:
            nonlocal cp

            def on_spawn(pid: int) -> None:
                nonlocal cp
                with cp_lock:
                    cp = {**cp, "child_pid": int(pid),
                          "child_start": proc_start_time(int(pid)),
                          "heartbeat_at": time.time()}
                    self.checkpoints.save(cp)

            def on_event(event: dict, _raw: str) -> None:
                nonlocal cp
                with cp_lock:
                    update: dict = {}
                    sid = event.get("sessionID") or event.get("session_id")
                    if isinstance(sid, str) and sid and sid != cp.get("session_id"):
                        update["session_id"] = sid
                    if event.get("type") == "step_finish":
                        part_raw = event.get("part")
                        part: dict = part_raw if isinstance(part_raw, dict) else {}
                        tok_raw = part.get("tokens")
                        tok: dict = tok_raw if isinstance(tok_raw, dict) else {}
                        tokens = dict(cp.get("tokens") or ZERO_TOKENS)
                        for key in ("total", "input", "output", "reasoning"):
                            value = tok.get(key)
                            if isinstance(value, (int, float)) and not isinstance(value, bool):
                                tokens[key] = int(tokens.get(key) or 0) + int(value)
                        cache_raw = tok.get("cache")
                        cache: dict = cache_raw if isinstance(cache_raw, dict) else {}
                        for key in ("read", "write"):
                            value = cache.get(key)
                            if isinstance(value, (int, float)) and not isinstance(value, bool):
                                tokens[f"cache_{key}"] = int(tokens.get(f"cache_{key}") or 0) + int(value)
                        update["tokens"] = tokens
                        update["steps"] = int(cp.get("steps") or 0) + 1
                    if update:
                        update["heartbeat_at"] = time.time()
                        cp = {**cp, **update}
                        self.checkpoints.save(cp)

            return self._runner(
                model, prompt, str(workdir),
                session_id=session,
                continue_prompt=CONTINUE_PROMPT if session else None,
                event_log=event_log, on_event=on_event, on_spawn=on_spawn,
            )

        with self._lock:
            self._inflight[job_id] = {"started": started}
        self._write_state()
        try:
            next_call: dict | None = None
            if resume_session:
                preferred = prior_model if prior_model in self.models else None
                next_call = {"session_id": resume_session,
                             "model": preferred or self._next_model()}
            while len(attempts) < total_attempts:
                attempt_index = len(attempts)
                if attempt_index:
                    self._sleep(self.retry_delay)
                wait = self._backoff_remaining()
                if wait > 0:
                    self._sleep(wait)
                if next_call is not None:
                    model = next_call["model"]
                    session = next_call["session_id"]
                    next_call = None
                    is_resumed = True
                else:
                    wanted = models[attempt_index] if attempt_index < len(models) else None
                    session = None
                    is_resumed = False
                    if wanted:
                        model = wanted
                    else:
                        model = self._next_model()
                        if attempts and model == attempts[-1].get("model") and len(self.models) > 1:
                            model = self._next_model()
                cp = {**cp, "model": model, "status": "running", "attempt_index": attempt_index,
                      "owner": self._owner(), "child_pid": None, "child_start": None,
                      "heartbeat_at": time.time()}
                if session:
                    cp["session_id"] = session
                self.checkpoints.save(cp)
                chosen = model
                result: WorkerResult = _run(model, session)
                self._record_attempt(result, job_id)
                attempts.append({
                    "model": model, "success": result.success, "rc": result.rc,
                    "seconds": result.seconds, "tokens": result.tokens,
                    "cost": result.cost, "session_id": result.session_id,
                    "error": result.error, "rate_limited": result.rate_limited,
                    "resumed": is_resumed, "steps": result.steps,
                })
                if result.success:
                    answer = result.text
                    last_error = None
                    with self._lock:
                        self._rate_limit_streak = 0
                    if result.session_id:
                        cp = {**cp, "session_id": result.session_id}
                    break
                last_error = result.error or "opencode worker failed"
                if result.rate_limited:
                    self._apply_backoff(result.retry_after)
                    next_call = None
                else:
                    known_session = result.session_id or cp.get("session_id")
                    progress_seen = bool(result.steps) or int(cp.get("steps") or 0) > 0
                    if known_session and (progress_seen or session is not None):
                        # The worker died with progress already in its opencode
                        # session (e.g. the child was killed mid-task): the
                        # retry continues that session instead of starting over.
                        next_call = {"session_id": str(known_session), "model": model}
                    else:
                        next_call = None
                cp = {**cp, "attempts": list(attempts)}
                self.checkpoints.save(cp)
        except BaseException as e:
            self._fail_checkpoint(job_id, f"worker crashed: {e}")
            raise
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
            "prompt_sha256": prompt_sha,
            "attempts": attempts,
            "resumed": bool(resume_session or any(a.get("resumed") for a in attempts)),
            "recovered_from_checkpoint": bool(resume),
            "resume_count": int(cp.get("resume_count") or 0),
            "session_id": cp.get("session_id"),
            "checkpoint": str(self.checkpoints.checkpoint_path(job_id)),
            "checkpoint_events": str(self.checkpoints.events_path(job_id)),
        }
        cp = {**cp, "attempts": list(attempts), "owner": self._owner(),
              "child_pid": None, "child_start": None}
        if success:
            cp = {**cp, "answer": answer, "record": record, "status": "running"}
        else:
            cp = {**cp, "error": last_error, "status": "running"}
        self.checkpoints.save(cp)
        self._finish(record, attempts[-1]["tokens"] if attempts else {})
        self.checkpoints.save({**cp, "status": "done" if success else "failed",
                               "owner": None, "child_pid": None, "child_start": None,
                               "heartbeat_at": time.time()})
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
            with open(self.jobs_file, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record) + "\n")
        self._write_state()

    # -- drain loops -------------------------------------------------------

    def run_once(self, max_jobs: int | None = None, desired: int | None = None) -> dict:
        """Drain what the queue holds right now with up to ``desired`` workers.

        Stops early when a rate-limit backoff is active and nothing is in
        flight; remaining jobs stay in the queue for the next tick.
        """
        self._load_state()
        self.models
        recovered = self.recover()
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
                    pending.append(pool.submit(self.run_job, job))
                if not pending:
                    break
                done, _ = concurrent.futures.wait(
                    pending, return_when=concurrent.futures.FIRST_COMPLETED)
                for future in done:
                    pending.remove(future)
                    try:
                        results.append(future.result())
                    except Exception as e:  # noqa: BLE001 - a worker crash is a failed job
                        log.warning("opencode worker crashed", exc_info=True)
                        results.append({"success": False, "error": f"worker crashed: {e}"})
        summary = self.summary()
        summary["ran"] = len(results)
        summary["succeeded"] = sum(1 for r in results if r.get("success"))
        summary["recovered"] = len(recovered)
        return summary

    def run_forever(self, max_jobs: int | None = None) -> None:  # pragma: no cover - service loop
        self._load_state()
        self.models
        ran = 0
        while True:
            # Re-queue anything a dead pool process left mid-run before
            # deciding there is nothing to do (Edge Engine restart model).
            self.recover()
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
        counts = self.checkpoints.summary()
        counts["recoverable"] = [
            cp["job_id"] for cp in self.checkpoints.all_checkpoints()
            if cp.get("status") == "resumable"
            or (cp.get("status") in ("claimed", "running")
                and not owner_alive(cp.get("owner")))
        ]
        with self._lock:
            return {
                "queue_file": str(self.queue_file),
                "queue_depth": self.queue_depth(),
                "desired": self._desired(),
                "running": len(self._inflight),
                "backoff_remaining": round(self._backoff_remaining(), 1),
                "jobs": dict(self._jobs),
                "tokens": dict(self._tokens),
                "by_model": {k: dict(v) for k, v in self._model_stats.items()},
                "models": list(self._models or []),
                "max_concurrency": self.max_concurrency,
                "checkpoint_dir": str(self.checkpoint_dir),
                "checkpoints": counts,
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

    def __init__(self, autoscaler_cfg: dict | None = None):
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
        if time.time() - float(state.get("updated") or 0) > self.stale_seconds:
            return 0
        try:
            return max(0, int(state.get("running") or 0))
        except (TypeError, ValueError):
            return 0

    def set_workers(self, n: int) -> None:
        n = max(0, min(int(n), self.max_workers))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.desired_file.with_suffix(".desired.tmp")
        tmp.write_text(json.dumps({"desired": n, "ts": time.time(), "pid": os.getpid()}),
                       encoding="utf-8")
        os.replace(tmp, self.desired_file)
