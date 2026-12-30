"""Mid-task checkpoints for long worker jobs.

Edge Engine's ladder and staged-runner keep their state on disk so a restarted
process resumes from the point it reached instead of starting over
(``~/bigz-work/edge-engine/staged_run.py`` / ``ladder.py``).  The self-build
service does the same at build-stage granularity.  This module applies that
model one level lower, to a single long worker job (``opencode run`` in the
worker pool, :mod:`megacook.opencode_workers`):

* while a job runs, its checkpoint records the opencode ``sessionID``, the
  steps and tokens seen so far, the attempt list and the child pid, rewritten
  atomically (temp file + fsync + rename) as events arrive;
* every stdout line the worker emitted is appended to an event journal, so
  what the model already saw and did survives the process that watched it;
* the owner process is recorded with its ``/proc/<pid>/stat`` start time, so a
  pid recycled by an unrelated process is never mistaken for the owner and a
  dead owner is detected exactly.

Layout under ``<state_dir>/opencode-checkpoints/`` (or an explicit
``opencode_workers.checkpoint_dir``)::

    <key>.json          live checkpoint (status, session_id, steps, owner, ...)
    <key>.job.json      immutable job spec + resolved prompt (written once)
    <key>.events.jsonl  raw worker event stream, flushed line by line

Statuses: ``claimed`` (popped from the queue, not started), ``running``
(worker executing), ``resumable`` (owner died and the job was put back on the
queue), ``done`` / ``failed`` (terminal).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import tempfile
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

CHECKPOINT_DIR = "opencode-checkpoints"
VERSION = 1
ACTIVE_STATUSES = ("claimed", "running")
RESUMABLE_STATUSES = ("resumable",)
TERMINAL_STATUSES = ("done", "failed")
ZERO_TOKENS = {"total": 0, "input": 0, "output": 0, "reasoning": 0,
               "cache_read": 0, "cache_write": 0}


class CheckpointError(RuntimeError):
    """A checkpoint file is unreadable or malformed."""


def _safe_id(job_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(job_id))[:48].strip("._-")
    return cleaned or "job"


def checkpoint_key(job_id: str) -> str:
    """Filesystem-safe, collision-free key for one job id."""
    digest = hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()[:10]
    return f"{_safe_id(job_id)}-{digest}"


def _proc_stat(pid: int) -> tuple[str, int] | None:
    """``(state, starttime)`` from ``/proc/<pid>/stat``, or None if gone."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        fields = raw.rsplit(")", 1)[1].split()
        # fields[0] is field 3 (state); field 22 (starttime) is fields[19].
        return fields[0], int(fields[19])
    except (IndexError, ValueError):
        return None


def proc_start_time(pid: int) -> int | None:
    """Field 22 (starttime) from ``/proc/<pid>/stat``, or None if unavailable."""
    stat = _proc_stat(pid)
    return stat[1] if stat is not None else None


def owner_alive(owner) -> bool:
    """True only if the recorded owner process is still the same process.

    ``/proc/<pid>/stat`` start time defeats pid reuse; without ``/proc``
    (non-Linux) fall back to ``kill(pid, 0)``.
    """
    if not isinstance(owner, dict):
        return False
    pid = owner.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    stat = _proc_stat(pid)
    if stat is not None:
        state, start = stat
        if state in ("Z", "X", "x"):  # zombie/dead: killed, not yet reaped
            return False
        recorded = owner.get("start")
        if not isinstance(recorded, int) or isinstance(recorded, bool):
            return False if recorded is not None else True
        return start == recorded
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def same_process_alive(pid, start) -> bool:
    """True if ``pid`` is alive, not a zombie, and has the recorded start time."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if not isinstance(start, int) or isinstance(start, bool):
        return False
    stat = _proc_stat(pid)
    if stat is None:
        return False
    state, current = stat
    return state not in ("Z", "X", "x") and current == start


def kill_recorded_process(pid, start, sig=signal.SIGKILL) -> bool:
    """Kill a worker child recorded in a checkpoint, iff it is the same process.

    Worker children start as their own session/process-group leaders, so a
    group kill also reaches anything they spawned; the start time guards
    against pid reuse.  Used by the pool before resuming an orphaned job.
    """
    if not same_process_alive(pid, start):
        return False
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            return False
    return True


def current_owner(instance_id: str) -> dict:
    pid = os.getpid()
    return {"pid": pid, "start": proc_start_time(pid), "instance": str(instance_id)}


def _atomic_write(path: Path, text: str, *, durable: bool = False) -> None:
    """Write ``text`` so readers see either the old or the new file, never half.

    Flush + ``os.replace`` is enough to survive a killed process (the page
    cache outlives it); ``durable=True`` adds fsync for terminal checkpoints
    and anything that must survive a power cut.  Event-level rewrites skip
    fsync so checkpointing never slows the worker itself down.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if durable:
        try:  # make the rename durable too (best effort; directory fsync)
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


class CheckpointStore:
    """One directory of per-job checkpoints; safe to share between threads."""

    def __init__(self, root):
        self.root = Path(root).expanduser()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # -- paths -------------------------------------------------------------

    def checkpoint_path(self, job_id: str) -> Path:
        return self.root / (checkpoint_key(job_id) + ".json")

    def job_path(self, job_id: str) -> Path:
        return self.root / (checkpoint_key(job_id) + ".job.json")

    def events_path(self, job_id: str) -> Path:
        return self.root / (checkpoint_key(job_id) + ".events.jsonl")

    # -- read / write ------------------------------------------------------

    def load(self, job_id: str) -> dict | None:
        path = self.checkpoint_path(job_id)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as e:
            raise CheckpointError(f"cannot read checkpoint {path}: {e}") from e
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise CheckpointError(f"corrupt checkpoint {path}: {e}") from e
        if not isinstance(data, dict):
            raise CheckpointError(f"corrupt checkpoint {path}: not an object")
        return data

    def load_or_none(self, job_id: str) -> dict | None:
        try:
            return self.load(job_id)
        except CheckpointError:
            log.warning("ignoring unreadable checkpoint for %s", job_id, exc_info=True)
            return None

    def save(self, cp: dict, *, touch: bool = True, durable: bool | None = None) -> dict:
        record = dict(cp)
        record["version"] = VERSION
        if touch:
            record["updated_at"] = time.time()
        if durable is None:
            durable = record.get("status") in TERMINAL_STATUSES
        with self._lock:
            _atomic_write(self.checkpoint_path(str(record["job_id"])),
                          json.dumps(record, indent=1, sort_keys=True), durable=bool(durable))
        return record

    def save_job(self, job_id: str, job: dict, prompt: str | None = None) -> dict:
        """Store the immutable job spec (and resolved prompt) for a crash resume."""
        existing = self.load_job(job_id) or {}
        payload = {
            "job_id": job_id,
            "job": dict(job),
            "prompt": prompt if prompt is not None else existing.get("prompt"),
        }
        with self._lock:
            _atomic_write(self.job_path(job_id), json.dumps(payload, indent=1))
        return payload

    def load_job(self, job_id: str) -> dict | None:
        try:
            data = json.loads(self.job_path(job_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def claim(self, job: dict, owner: dict, *, now: float | None = None) -> dict:
        """Record a claimed job before it leaves the queue.

        Called under the queue lock, *before* the queue line is rewritten, so
        a crash between claim and start still leaves a durable job spec.  An
        existing active/resumable checkpoint (a ``_resume`` delivery) keeps its
        session and attempt history; a terminal or missing one starts a fresh
        generation.
        """
        job_id = str(job.get("id"))
        now = time.time() if now is None else now
        with self._lock:
            cp = None
            try:
                cp = self.load(job_id)
            except CheckpointError:
                cp = None
            if cp is None or cp.get("status") in TERMINAL_STATUSES:
                cp = {
                    "version": VERSION, "job_id": job_id, "status": "claimed",
                    "prompt_sha256": None, "model": None, "workdir": None,
                    "session_id": None, "steps": 0, "tokens": dict(ZERO_TOKENS),
                    "attempt_index": 0, "attempts": [], "resume_count": 0,
                    "resumed": False, "owner": dict(owner), "child_pid": None,
                    "child_start": None, "created_at": now, "updated_at": now,
                    "heartbeat_at": now, "answer": None, "record": None, "error": None,
                }
                self.save_job(job_id, {k: v for k, v in job.items() if k != "_resume"})
            else:
                cp = dict(cp)
                cp["owner"] = dict(owner)
                cp["heartbeat_at"] = now
                if cp.get("status") in RESUMABLE_STATUSES:
                    cp["status"] = "claimed"
            cp["updated_at"] = now
            _atomic_write(self.checkpoint_path(job_id),
                          json.dumps(cp, indent=1, sort_keys=True))
            return cp

    def all_checkpoints(self) -> list[dict]:
        """Every readable checkpoint, oldest first (corrupt files are skipped)."""
        items: list[dict] = []
        for path in self.root.glob("*.json"):
            if path.name.endswith(".job.json"):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.warning("skipping unreadable checkpoint %s", path)
                continue
            if isinstance(data, dict) and isinstance(data.get("job_id"), str):
                items.append(data)
        items.sort(key=lambda c: (float(c.get("created_at") or 0), c["job_id"]))
        return items

    def summary(self) -> dict:
        counts = {"claimed": 0, "running": 0, "resumable": 0, "done": 0, "failed": 0}
        for cp in self.all_checkpoints():
            status = cp.get("status")
            if status in counts:
                counts[status] += 1
        counts["total"] = sum(counts.values())
        return counts

    def prune(self, keep_terminal: int = 500) -> int:
        """Drop the oldest terminal checkpoints beyond ``keep_terminal``."""
        terminal = [cp for cp in self.all_checkpoints() if cp.get("status") in TERMINAL_STATUSES]
        excess = len(terminal) - max(0, int(keep_terminal))
        if excess <= 0:
            return 0
        removed = 0
        for cp in terminal[:excess]:
            job_id = cp["job_id"]
            for path in (self.checkpoint_path(job_id), self.job_path(job_id),
                         self.events_path(job_id)):
                try:
                    path.unlink()
                except OSError:
                    pass
            removed += 1
        return removed
