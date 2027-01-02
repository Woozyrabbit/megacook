from __future__ import annotations

import importlib
import json
import logging
import math
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from .router import NoRedirect, remaining_capacity

log = logging.getLogger("megacook")

# Bounded grace for reaping a killed adapter command / draining its pipe
# after the leader exits (a pipe-holding grandchild gets no longer).
_REAP_TIMEOUT_SECONDS = 5.0

# Adapter output is a single count (optionally wrapped in JSON): anything
# beyond this is not a count, it is a flood. The HTTP transport already
# capped reads at 1 MiB; the command transport and parse_count now refuse
# the same bound instead of buffering/parsing unbounded output.
MAX_ADAPTER_OUTPUT_BYTES = 1024 * 1024
# Workers are capped at 32 by config; a queue/current count beyond this is
# not a measurement, and letting it through would fabricate demand and
# poison the persisted decision. Generous enough for any real queue.
MAX_ADAPTER_COUNT = 10_000_000
# /proc/meminfo is a few KiB; a larger "meminfo" is planted, not read.
_MAX_MEMINFO_BYTES = 1024 * 1024


class WorkerAdapter(Protocol):
    def queue_depth(self) -> int: ...
    def current_workers(self) -> int: ...
    def set_workers(self, n: int) -> None: ...


class AdapterNotConfigured(RuntimeError):
    pass


def _strict_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"adapter JSON has duplicate key {key!r}")
        obj[key] = value
    return obj


def _reject_constant(name):
    raise ValueError(f"adapter JSON constant {name} is not a count")


def parse_count(raw: str, path: str = ""):
    if not isinstance(raw, str) or len(raw) > MAX_ADAPTER_OUTPUT_BYTES:
        raise ValueError("adapter output exceeds the maximum size")
    # Strict JSON: duplicate keys must not let a later value silently win,
    # and NaN/Infinity are not counts. Deep nesting under the size cap
    # must surface as the documented ValueError, not a raw RecursionError
    # for queue_depth()/current_workers() callers outside tick().
    try:
        value = json.loads(raw.strip(), object_pairs_hook=_strict_object,
                           parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError("adapter JSON is nested too deeply") from None
    if path:
        for part in path.split("."):
            if not part:
                raise ValueError("adapter json_path has an empty part")
            if isinstance(value, list):
                if not part.isascii() or not part.isdigit():
                    raise ValueError("adapter json_path list index must be a plain index")
                index = int(part)
                if index >= len(value):
                    raise ValueError("adapter json_path index out of range")
                value = value[index]
            elif isinstance(value, dict):
                if part not in value:
                    raise ValueError("adapter json_path key missing")
                value = value[part]
            else:
                raise ValueError("adapter json_path traverses a scalar")
    if (isinstance(value, bool) or not isinstance(value, int)
            or not 0 <= value <= MAX_ADAPTER_COUNT):
        raise ValueError("adapter must return a non-negative integer within bounds")
    return value


def _kill_adapter_group(proc) -> None:
    """SIGKILL the adapter's process group and reap the leader, bounded.

    Deliberately not hooks.kill_and_reap: that communicate()s, which would
    buffer the very stdout flood the caller is refusing. Our stdout pipe
    is closed here instead; buffered-but-unread output is discarded.
    """
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=_REAP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=_REAP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass


def _run_adapter_command(args, env, name, timeout) -> str:
    """Run an adapter command with bounded capture, fail closed.

    stdin/stderr are DEVNULL (stderr was captured-then-discarded before,
    so discarding it in the kernel changes nothing observable except that
    a stderr flood can no longer be buffered in our memory or fill a
    pipe). Stdout is read at most cap+1 bytes: overflow, timeout, and
    leader-exit-with-a-pipe-holding-grandchild all kill the process
    group instead of buffering/stalling unbounded. Strict UTF-8, like
    the HTTP transport.
    """
    # Deadline first: an unusable timeout must fail before anything spawns.
    deadline = None if timeout is None else time.monotonic() + timeout
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env=env, start_new_session=True)
    cap = MAX_ADAPTER_OUTPUT_BYTES
    chunks, total = [], 0
    drain_deadline = None
    fd = proc.stdout.fileno()
    os.set_blocking(fd, False)
    selector = selectors.DefaultSelector()
    selector.register(fd, selectors.EVENT_READ)
    try:
        while True:
            now = time.monotonic()
            limit = deadline
            if drain_deadline is not None:
                limit = drain_deadline if limit is None else min(limit, drain_deadline)
            wait = 0.05 if limit is None else min(0.05, max(0.0, limit - now))
            if selector.select(wait):
                try:
                    chunk = os.read(fd, min(65536, cap + 1 - total))
                except BlockingIOError:
                    chunk = None
                if chunk == b"":
                    break  # EOF: every writer is gone
                if chunk:
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > cap:
                        _kill_adapter_group(proc)
                        raise RuntimeError(
                            f"adapter {name} output exceeds the maximum size")
                    continue
            if drain_deadline is None and proc.poll() is not None:
                # Leader exited: the command is done, so anything still
                # holding the pipe is a grandchild that must not stall
                # the cycle to the timeout. Kill the group, then drain
                # what is already buffered within a bounded grace (a
                # setsid-escaped holder that never closes the pipe is
                # refused, not waited on: a truncated count must not
                # parse as a smaller one).
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                drain_deadline = time.monotonic() + _REAP_TIMEOUT_SECONDS
                continue
            if limit is not None and not limit > time.monotonic():
                _kill_adapter_group(proc)
                raise RuntimeError(f"adapter {name} timed out")
    finally:
        selector.close()
    # EOF only means stdout is closed; the leader may still be working
    # (set_workers). It keeps the rest of its adapter timeout, not just
    # the reap grace.
    if deadline is None or not math.isfinite(deadline):
        wait_timeout = None
    else:
        wait_timeout = max(0.0, deadline - time.monotonic())
    try:
        returncode = proc.wait(timeout=wait_timeout)
    except subprocess.TimeoutExpired:
        _kill_adapter_group(proc)
        raise RuntimeError(f"adapter {name} timed out") from None
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    if returncode:
        raise RuntimeError(f"adapter {name} exited with status {returncode}")
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError(f"adapter {name} output is not UTF-8") from None


class GenericAdapter:
    """TODO: configure the real Hermes commands or API. None are assumed here."""

    def __init__(self, cfg):
        self.cfg = cfg["adapter"]
        self.kind = self.cfg["type"]
        self.timeout = cfg.get("adapter_timeout_seconds", 15)
        self.secret_names = cfg.get("_secret_names", [])
        # The adapter never sets more workers than the configured ceiling: a
        # hardcoded 8 here silently capped configs that legitimately ask for more.
        self.max_workers = cfg.get("_max_workers", 8)

    def validate(self):
        field = "command" if self.kind == "command" else "url"
        missing = [name for name in ("queue_depth", "current_workers", "set_workers")
                   if not self.cfg.get(name, {}).get(field)]
        for name in ("queue_depth", "current_workers", "set_workers"):
            value = str(self.cfg.get(name, {}).get(field, ""))
            if "TODO" in value:
                missing.append(name)
        if missing:
            raise AdapterNotConfigured(
                "TODO: configure autoscaler.adapter for Hermes: " + ", ".join(sorted(set(missing))))

    def _call(self, name, n=None):
        spec = self.cfg[name]
        if self.kind == "command":
            command = spec["command"]
            env = os.environ.copy()
            for secret_name in self.secret_names:
                env.pop(secret_name, None)
            if n is not None:
                env["MEGACOOK_WORKERS"] = str(n)
            if isinstance(command, str):
                args = ["/bin/sh", "-c", command.replace("{n}", str(n)) if n is not None else command]
            elif isinstance(command, list) and command and all(isinstance(x, str) for x in command):
                args = [x.replace("{n}", str(n)) if n is not None else x for x in command]
            else:
                raise ValueError(f"{name}.command must be a shell string or an argument array")
            return _run_adapter_command(args, env, name, self.timeout)

        if self.kind == "http":
            url = spec["url"]
            parsed = urlsplit(url)
            if parsed.username or parsed.password or (
                parsed.scheme != "https" and not (
                    parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"))
            ):
                raise ValueError("adapter URL must use HTTPS or loopback HTTP")
            headers = {"Accept": "application/json"}
            if spec.get("token_env"):
                token = os.environ.get(spec["token_env"])
                if not token:
                    raise RuntimeError(f"adapter token environment variable {spec['token_env']} is missing")
                headers["Authorization"] = f"Bearer {token}"
            data = None
            if n is not None:
                data = json.dumps({spec.get("body_field") or "workers": n}).encode()
                headers["Content-Type"] = "application/json"
            method = (spec.get("method") or ("POST" if n is not None else "GET")).upper()
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
            with opener.open(req, timeout=self.timeout) as resp:
                # Read cap + 1 and refuse beyond it: silently truncating at
                # the cap could turn a flood into a plausible count.
                body = resp.read(MAX_ADAPTER_OUTPUT_BYTES + 1)
            if len(body) > MAX_ADAPTER_OUTPUT_BYTES:
                raise RuntimeError(f"adapter {name} output exceeds the maximum size")
            try:
                return body.decode("utf-8")
            except UnicodeDecodeError:
                raise RuntimeError(f"adapter {name} output is not UTF-8") from None
        raise ValueError(f"unsupported adapter type {self.kind}")

    def queue_depth(self):
        return parse_count(self._call("queue_depth"), self.cfg["queue_depth"].get("json_path", ""))

    def current_workers(self):
        return parse_count(self._call("current_workers"), self.cfg["current_workers"].get("json_path", ""))

    def set_workers(self, n):
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= self.max_workers:
            raise ValueError(f"worker count must be an integer between 0 and {self.max_workers}")
        self._call("set_workers", n)


def make_adapter(cfg) -> WorkerAdapter:
    a = cfg["autoscaler"]
    if a["adapter"]["type"] == "plugin":
        module, sep, name = a["adapter"].get("plugin", "").partition(":")
        if not sep or not module or not name:
            raise AdapterNotConfigured("TODO: set autoscaler.adapter.plugin to module:Class")
        return getattr(importlib.import_module(module), name)(a)
    hidden = set()
    for p in cfg.get("providers", {}).values():
        hidden.update(p[k] for k in ("api_key_env", "account_id_env") if k in p)
    heartbeat = cfg.get("heartbeat") or {}
    if heartbeat.get("secret_env"):
        hidden.add(heartbeat["secret_env"])
    hidden.add("MEGACOOK_HEARTBEAT_SECRET")
    adapter = GenericAdapter({**a, "_secret_names": sorted(hidden),
                              "_max_workers": a["max_workers"]})
    adapter.validate()
    return adapter


def _macos_run(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=10)


def _is_finite_non_negative(value) -> bool:
    """True only for a real, finite, non-negative measurement.

    Bool, non-numeric, nan/inf, negative and overflowing (e.g. 10**400)
    values are not measurements: comparisons against them are silently
    False, which would disable the RAM/load brakes instead of engaging
    them.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and number >= 0


def _parse_size_mb(raw: str):
    """'2048.00M' / '512K' / '2G' (sysctl vm.swapusage units) -> MiB."""
    raw = raw.strip()
    scale = {"K": 1 / 1024.0, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024.0}
    result = None
    for suffix in ("T", "G", "M", "K"):
        if raw.endswith(suffix):
            try:
                result = float(raw[:-1]) * scale[suffix]
            except ValueError:
                return None
            break
    else:
        try:
            result = float(raw) / (1024.0 * 1024.0)  # bare bytes
        except ValueError:
            return None
    # 'infM' / 'nanM' / '1e999M' parse as floats but are not sizes.
    return result if math.isfinite(result) else None


def read_memory_darwin(run=None):
    """macOS memory figures in the same shape as read_memory().

    Total from ``sysctl hw.memsize``; swap from ``sysctl vm.swapusage``;
    "available" approximates Linux MemAvailable as free + inactive +
    speculative + purgeable pages reported by ``vm_stat``.
    """
    run = run or _macos_run
    try:
        total = run(["sysctl", "-n", "hw.memsize"])
        if total.returncode != 0:
            raise RuntimeError("sysctl hw.memsize failed")
        total_mb = int((total.stdout or "").strip()) / (1024.0 * 1024.0)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError(f"cannot read macOS memory: {exc}") from None
    swap_total = swap_free = 0.0
    try:
        swap = run(["sysctl", "-n", "vm.swapusage"])
        body = swap.stdout or ""
        m = re.search(r"total\s*=\s*(\S+)", body)
        if m and _parse_size_mb(m.group(1)) is not None:
            swap_total = _parse_size_mb(m.group(1))
        m = re.search(r"free\s*=\s*(\S+)", body)
        if m and _parse_size_mb(m.group(1)) is not None:
            swap_free = _parse_size_mb(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    available = None
    try:
        stats = run(["vm_stat"])
        text = stats.stdout or ""
        page = re.search(r"page size of (\d+) bytes", text)
        page_size = int(page.group(1)) if page else 16384
        wanted = ("Pages free", "Pages inactive", "Pages speculative", "Pages purgeable")
        pages = 0
        seen = 0
        for line in text.splitlines():
            key, _, rest = line.partition(":")
            if key.strip() in wanted:
                digits = "".join(ch for ch in rest if ch.isdigit())
                if digits:
                    pages += int(digits)
                    seen += 1
        if stats.returncode == 0 and seen:
            available = pages * page_size / (1024.0 * 1024.0)
    except (OSError, subprocess.SubprocessError):
        available = None
    if available is None:
        available = max(0.0, total_mb - 2048.0)
    return {"available_mb": available, "total_mb": total_mb,
            "swap_total_mb": swap_total, "swap_free_mb": swap_free}


def read_memory(path="/proc/meminfo"):
    if path == "/proc/meminfo" and not Path(path).exists() and sys.platform == "darwin":
        return read_memory_darwin()
    # Bounded, strict read: a planted meminfo must not flood memory, smuggle
    # non-UTF-8, repeat a figure so the last line wins, use a unit other
    # than kB (dividing it by 1024 would fabricate RAM), or report figures
    # that cannot coexist (available > total, swap_free > swap_total) --
    # each of those silently disables the RAM/swap brakes instead of
    # engaging them.
    # No-follow, non-blocking open of a regular single-link file only:
    # a planted symlink/hardlink must not redirect the read, and a FIFO
    # must refuse instead of blocking the cycle on open(). /proc/meminfo
    # itself is a regular single-link file, so the default is unaffected.
    flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise RuntimeError(f"cannot read memory file {path}: {exc}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError(
                f"memory file {path} is not a regular single-link file")
        chunks, total = [], 0
        while total <= _MAX_MEMINFO_BYTES:
            chunk = os.read(fd, min(65536, _MAX_MEMINFO_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        raw = b"".join(chunks)
    except OSError as exc:
        raise RuntimeError(f"cannot read memory file {path}: {exc}") from None
    finally:
        os.close(fd)
    if len(raw) > _MAX_MEMINFO_BYTES:
        raise RuntimeError(f"memory file {path} exceeds the maximum size")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError(f"invalid memory figure in {path}") from None
    relevant = ("MemAvailable", "MemTotal", "SwapTotal", "SwapFree")
    values = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        parts = rest.split()
        if not sep or not parts:
            continue
        if key in relevant:
            if key in values:
                raise RuntimeError(f"duplicate memory figure {key} in {path}")
            if len(parts) != 2 or parts[1] != "kB":
                raise RuntimeError(f"invalid memory figure in {path}")
        try:
            number = int(parts[0])
        except ValueError:
            raise RuntimeError(f"invalid memory figure in {path}") from None
        if key in relevant and number < 0:
            raise RuntimeError(f"invalid memory figure in {path}")
        try:
            values[key] = number / 1024.0
        except OverflowError:
            raise RuntimeError(f"invalid memory figure in {path}") from None
        if not math.isfinite(values[key]):
            raise RuntimeError(f"invalid memory figure in {path}")
    if "MemAvailable" not in values:
        raise RuntimeError("MemAvailable missing from /proc/meminfo")
    if values.get("MemTotal", 0.0) > 0 and values["MemAvailable"] > values["MemTotal"]:
        raise RuntimeError("MemAvailable exceeds MemTotal")
    if values.get("SwapFree", 0.0) > values.get("SwapTotal", 0.0):
        raise RuntimeError("SwapFree exceeds SwapTotal")
    return {
        "available_mb": values["MemAvailable"],
        "total_mb": values.get("MemTotal", 0.0),
        "swap_total_mb": values.get("SwapTotal", 0.0),
        "swap_free_mb": values.get("SwapFree", 0.0),
    }


def read_loadavg(path="/proc/loadavg"):
    """One-minute load average, or None when the host does not expose it."""
    try:
        load = float(Path(path).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    # A nan/inf/negative reading is not a measurement; reporting it would
    # make `load > max_load` False and silently disable the load brake.
    return load if _is_finite_non_negative(load) else None


class Autoscaler:
    def __init__(self, cfg, store, adapter=None, memory=read_memory, env=None, ramp_on_start=False,
                 loadavg=read_loadavg):
        self.cfg = cfg
        self.a = cfg["autoscaler"]
        self.store = store
        self.adapter = adapter
        self.memory = memory
        self.env = env
        self.loadavg = loadavg
        self.pending_direction = 0
        self.pending_count = 0
        self.ramp_pending = bool(ramp_on_start)

    def reset(self):
        self.pending_direction = 0
        self.pending_count = 0

    def tick(self):
        a = self.a
        dry = a.get("dry_run", True) is not False
        try:
            if self.adapter is None:
                self.adapter = make_adapter(self.cfg)
            depth = self.adapter.queue_depth()
            current = self.adapter.current_workers()
            for value in (depth, current):
                if (isinstance(value, bool) or not isinstance(value, int)
                        or not 0 <= value <= MAX_ADAPTER_COUNT):
                    raise ValueError("adapter returned an invalid count")
            mem = self.memory()
            # Validate the memory figures like the adapter counts: a
            # non-finite/bool/negative figure must fail closed (no scaling
            # this cycle), not crash math.floor mid-tick or make the RAM
            # brake / swap-pressure comparisons silently False.
            # total_mb is optional (older callers omit it); the rest are not.
            if not isinstance(mem, dict):
                raise ValueError("memory reader returned an invalid result")
            for key in ("available_mb", "total_mb", "swap_total_mb", "swap_free_mb"):
                if key == "total_mb" and key not in mem:
                    continue
                if not _is_finite_non_negative(mem.get(key)):
                    raise ValueError(f"memory figure {key} is invalid")
            # Internally inconsistent figures fail closed too: available
            # beyond total makes the RAM-brake fraction negative (brake
            # never engages) and swap_free beyond swap_total hides swap
            # pressure. total_mb == 0/absent stays "unknown" as before.
            if mem.get("total_mb") and mem["available_mb"] > mem["total_mb"]:
                raise ValueError("memory figure available_mb exceeds total_mb")
            if mem["swap_free_mb"] > mem["swap_total_mb"]:
                raise ValueError("memory figure swap_free_mb exceeds swap_total_mb")
        except Exception:
            self.reset()
            raise

        swap_total = mem["swap_total_mb"]
        swap_pressure = swap_total > 0 and (
            (swap_total - mem["swap_free_mb"]) / swap_total >= a["swap_pressure_fraction"])
        reserve = a["reserve_mb"] + (a["swap_extra_reserve_mb"] if swap_pressure else 0)
        # MemAvailable already excludes memory used by existing workers.
        ram_cap = max(0, current + math.floor((mem["available_mb"] - reserve) / a["worker_mb"]))

        pools = remaining_capacity(self.cfg, self.store, self.env)
        remaining = sum(p["remaining"] for p in pools)
        tasks = sum(p["remaining"] * p["pacing_factor"] for p in pools)
        tasks = tasks * a["quota_safety_fraction"] / a["requests_per_task"]
        quota_cap = math.floor(tasks)
        if quota_cap == 0 and remaining >= a["requests_per_task"]:
            # Let one worker make progress when a full task is affordable.
            quota_cap = 1

        # Worker-node registry capacity: connected nodes' advertised
        # cpu/ram counts toward cluster capacity (and the demand they
        # could absorb), stale/malformed nodes count zero.  There is no
        # remote dispatch yet, so node capacity must NOT raise the local
        # target -- those workers would run on this machine's RAM.  A
        # registry read failure counts zero, never crashes the tick.
        try:
            nodes_cfg = self.cfg.get("nodes")
            if not isinstance(nodes_cfg, dict):
                nodes_cfg = {}
            node_cap = self.store.node_capacity(
                stale_after=nodes_cfg.get("stale_after_seconds", 90),
                worker_mb=a["worker_mb"], reserve_mb=a["reserve_mb"])
            # A malformed registry summary must not inflate cluster cap or
            # poison the JSON decision: counts are bounded plain ints.
            for key in ("connected_nodes", "stale_nodes", "malformed_nodes",
                        "node_workers"):
                value = node_cap[key]
                if (isinstance(value, bool) or not isinstance(value, int)
                        or not 0 <= value <= 512 * 32):
                    raise ValueError(f"node capacity {key} is invalid")
            node_workers = node_cap["node_workers"]
            node_capacity_error = None
        except Exception as exc:  # noqa: BLE001 - fail closed, keep scaling locally
            node_cap = {"connected_nodes": 0, "stale_nodes": 0, "malformed_nodes": 0}
            node_workers = 0
            node_capacity_error = type(exc).__name__
        cluster_cap = min(a["max_workers"] + node_workers,
                          ram_cap + node_workers, quota_cap)

        safety = min(a["max_workers"], ram_cap, quota_cap)
        demand = math.ceil(depth / a["tasks_per_worker"])
        desired = max(a["min_workers"], min(a["max_workers"], demand))
        target = min(desired, safety)

        # Optional automatic back-off brakes. Each key is opt-in: absent means
        # the brake is disabled, so older configs keep their exact behaviour.
        brakes = []
        ram_used_fraction = None
        if mem.get("total_mb"):
            ram_used_fraction = 1.0 - mem["available_mb"] / mem["total_mb"]
            if a.get("ram_brake_fraction") is not None and ram_used_fraction >= a["ram_brake_fraction"]:
                brakes.append("ram")
        load1 = None
        if a.get("max_load") is not None:
            raw_load = self.loadavg()
            if raw_load is not None:
                if not _is_finite_non_negative(raw_load):
                    # Fail closed: an unreadable-as-a-number load (nan/inf/
                    # negative/bool) engages the brake instead of disabling
                    # it. load1 stays None so the decision stays valid JSON.
                    brakes.append("load")
                else:
                    load1 = raw_load
                    if load1 > a["max_load"]:
                        brakes.append("load")
        recent_rate_limits = None
        if a.get("rate_limit_brake") is not None:
            recent_rate_limits = self.store.recent_rate_limits(
                a.get("rate_limit_window_seconds", 600))
            if recent_rate_limits >= a["rate_limit_brake"]:
                brakes.append("rate_limits")
        if brakes:
            # At most halve the pool, never below one worker, and cut now
            # instead of waiting out the scale-down hysteresis.
            target = min(target, max(1, current // 2))

        apply = False
        reason = "unchanged"
        restart_ramp = False
        if self.ramp_pending:
            # After a process restart, start at the floor and ramp up later so a
            # restart storm cannot immediately restore a large worker pool.
            restart_ramp = True
            target = min(target, a["min_workers"])
            self.ramp_pending = False
            if target != current:
                apply, reason = True, "restart ramp: start low"
            else:
                reason = "restart ramp: already low"
            self.reset()
        elif target == current:
            self.reset()
        elif target < current and (current > safety or brakes):
            apply, reason = True, ("immediate brake: " + ",".join(brakes)) if brakes else (
                "immediate safety or ceiling reduction")
            self.reset()
        else:
            direction = 1 if target > current else -1
            if direction == self.pending_direction:
                self.pending_count += 1
            else:
                self.pending_direction, self.pending_count = direction, 1
            required = a["scale_up_cycles"] if direction > 0 else a["scale_down_cycles"]
            if self.pending_count >= required:
                apply, reason = True, "hysteresis satisfied"
                self.reset()
            else:
                reason = f"waiting for hysteresis ({self.pending_count}/{required})"

        decision = {
            "timestamp": self.store.clock(), "dry_run": dry,
            "queue_depth": depth, "current_workers": current, "target_workers": target,
            "ram_cap": ram_cap, "quota_cap": quota_cap,
            "remaining_daily_requests": remaining, "swap_pressure": swap_pressure,
            "reserve_mb": reserve, "apply": apply, "applied": False, "reason": reason,
            "restart_ramp": restart_ramp,
            "brakes": brakes, "ram_used_fraction": (
                round(ram_used_fraction, 4) if ram_used_fraction is not None else None),
            "load1": round(load1, 2) if load1 is not None else None,
            "recent_rate_limits": recent_rate_limits,
            "connected_nodes": node_cap["connected_nodes"],
            "stale_nodes": node_cap["stale_nodes"],
            "malformed_nodes": node_cap["malformed_nodes"],
            "node_workers": node_workers,
            "cluster_capacity_workers": cluster_cap,
            # Unmet demand connected nodes could absorb once dispatch
            # lands; counted now so status/doctor show real headroom.
            "node_absorbable_workers": min(
                node_workers, max(0, desired - target),
                max(0, cluster_cap - target)),
            "node_capacity_error": node_capacity_error,
        }
        if apply and not dry:
            self.adapter.set_workers(target)
            decision["applied"] = True
        self.store.set_state("autoscaler", json.dumps(decision))
        log.info("autoscaler %s", json.dumps(decision, sort_keys=True))
        return decision

    def run(self):
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        while not stop.is_set():
            try:
                self.tick()
            except AdapterNotConfigured as e:
                log.warning("%s", e)
                self.store.set_state("autoscaler", json.dumps({
                    "timestamp": self.store.clock(), "dry_run": self.a.get("dry_run", True),
                    "status": "adapter_not_configured", "message": str(e)}))
                if self.a.get("dry_run") is False:
                    # Live mode with no verified adapter: exit rather than silently doing nothing.
                    raise SystemExit(2)
            except Exception as e:
                log.error("autoscaler cycle failed (%s); no further action this cycle: %s",
                          type(e).__name__, e if isinstance(e, (ValueError, RuntimeError)) else "")
            stop.wait(self.a["interval_seconds"])


# ---------------------------------------------------------- offline explain
# tick() can only be observed by running it against a live adapter, store
# and host memory. explain_decision() is the same arithmetic as a pure
# what-if: given the autoscaler config section and hypothetical readings it
# reports the target, which constraint binds, and whether this tick would
# apply, hold, or wait out hysteresis. It builds no adapter, opens no
# store, reads no host state and sends nothing; unknown config keys are
# never echoed. Parity with tick() is pinned by tests.
_EXPLAIN_MAX_COUNT = 10 ** 9


def _explain_int(name, value, minimum, maximum=_EXPLAIN_MAX_COUNT):
    if isinstance(value, bool) or not isinstance(value, int) \
            or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def _explain_num(name, value, minimum=0.0, maximum=None):
    if not _is_finite_non_negative(value) or float(value) < minimum \
            or (maximum is not None and float(value) > maximum):
        bound = f"between {minimum} and {maximum}" if maximum is not None \
            else f">= {minimum}"
        raise ValueError(f"{name} must be a finite number {bound}")
    return float(value)


def explain_decision(cfg, *, queue_depth, current_workers, available_mb,
                     total_mb=None, swap_total_mb=0.0, swap_free_mb=0.0,
                     remaining_daily_requests=0, pacing_factor=1.0,
                     load1=None, recent_rate_limits=None, pending_count=0,
                     restart_ramp=False) -> dict:
    """Offline what-if of one Autoscaler.tick(); see module note above.

    ``cfg`` is the full config dict or just its ``autoscaler`` section.
    ``pending_count`` is prior consecutive ticks already waiting in the
    same direction; this tick is the next one. Invalid readings/config
    raise ValueError (fail closed) except ``load1``: like tick(), a
    non-finite/negative load reading engages the load brake instead of
    disabling it, while ``load1=None`` (no reading, as read_loadavg()
    returns for an unreadable /proc/loadavg) leaves it not evaluated.
    """
    a = cfg.get("autoscaler") if isinstance(cfg, dict) else None
    if not isinstance(a, dict):
        a = cfg if isinstance(cfg, dict) else None
    if a is None:
        raise ValueError("cfg must be a config dict or autoscaler section")
    max_workers = _explain_int("max_workers", a.get("max_workers"), 1)
    min_workers = _explain_int("min_workers", a.get("min_workers"), 0, max_workers)
    tasks_per_worker = _explain_int("tasks_per_worker", a.get("tasks_per_worker"), 1)
    worker_mb = _explain_num("worker_mb", a.get("worker_mb"),
                             minimum=0.001, maximum=10 ** 9)
    reserve_base = _explain_num("reserve_mb", a.get("reserve_mb"), maximum=10 ** 9)
    swap_extra = _explain_num("swap_extra_reserve_mb",
                              a.get("swap_extra_reserve_mb"), maximum=10 ** 9)
    swap_fraction = _explain_num("swap_pressure_fraction",
                                 a.get("swap_pressure_fraction"), maximum=1.0)
    requests_per_task = _explain_int("requests_per_task",
                                     a.get("requests_per_task"), 1)
    quota_fraction = _explain_num("quota_safety_fraction",
                                  a.get("quota_safety_fraction"), maximum=1.0)
    scale_up = _explain_int("scale_up_cycles", a.get("scale_up_cycles"), 1)
    scale_down = _explain_int("scale_down_cycles", a.get("scale_down_cycles"), 1)
    ram_brake = a.get("ram_brake_fraction")
    if ram_brake is not None:
        ram_brake = _explain_num("ram_brake_fraction", ram_brake, maximum=1.0)
    max_load = a.get("max_load")
    if max_load is not None:
        max_load = _explain_num("max_load", max_load, maximum=10 ** 6)
    rate_brake = a.get("rate_limit_brake")
    if rate_brake is not None:
        rate_brake = _explain_int("rate_limit_brake", rate_brake, 1)

    depth = _explain_int("queue_depth", queue_depth, 0)
    current = _explain_int("current_workers", current_workers, 0)
    available = _explain_num("available_mb", available_mb, maximum=10 ** 9)
    total = None if total_mb is None else _explain_num(
        "total_mb", total_mb, maximum=10 ** 9)
    swap_total = _explain_num("swap_total_mb", swap_total_mb, maximum=10 ** 9)
    swap_free = _explain_num("swap_free_mb", swap_free_mb, maximum=10 ** 9)
    remaining = _explain_int("remaining_daily_requests",
                             remaining_daily_requests, 0, 10 ** 12)
    pacing = _explain_num("pacing_factor", pacing_factor, maximum=1.0)
    pending = _explain_int("pending_count", pending_count, 0, 10 ** 6)
    if recent_rate_limits is not None:
        recent_rate_limits = _explain_int("recent_rate_limits",
                                          recent_rate_limits, 0)
    if not isinstance(restart_ramp, bool):
        raise ValueError("restart_ramp must be true or false")
    dry = a.get("dry_run", True) is not False

    swap_pressure = swap_total > 0 and (
        (swap_total - swap_free) / swap_total >= swap_fraction)
    reserve = reserve_base + (swap_extra if swap_pressure else 0)
    ram_cap = max(0, current + math.floor((available - reserve) / worker_mb))
    quota_tasks = remaining * pacing * quota_fraction / requests_per_task
    quota_cap = math.floor(quota_tasks)
    if quota_cap == 0 and remaining >= requests_per_task:
        quota_cap = 1  # one worker may progress on an affordable task
    safety = min(max_workers, ram_cap, quota_cap)
    demand = math.ceil(depth / tasks_per_worker)
    desired = max(min_workers, min(max_workers, demand))
    target = min(desired, safety)
    pre_brake_target = target

    brakes, not_evaluated = [], []
    ram_used = None
    if total:
        ram_used = 1.0 - available / total
        if ram_brake is not None and ram_used >= ram_brake:
            brakes.append("ram")
    elif ram_brake is not None:
        not_evaluated.append("ram")
    load_value = None
    if max_load is not None:
        if load1 is None:
            not_evaluated.append("load")
        elif not _is_finite_non_negative(load1):
            brakes.append("load")  # fail closed, as in tick()
        else:
            load_value = float(load1)
            if load_value > max_load:
                brakes.append("load")
    rate_value = None
    if rate_brake is not None:
        if recent_rate_limits is None:
            not_evaluated.append("rate_limits")
        else:
            rate_value = recent_rate_limits
            if rate_value >= rate_brake:
                brakes.append("rate_limits")
    if brakes:
        target = min(target, max(1, current // 2))
    post_brake_target = target

    apply, required, pending_after = False, None, 0
    if restart_ramp:
        target = min(target, min_workers)
        if target != current:
            apply, reason = True, "restart ramp: start low"
        else:
            reason = "restart ramp: already low"
    elif target == current:
        reason = "unchanged"
    elif target < current and (current > safety or brakes):
        apply = True
        reason = ("immediate brake: " + ",".join(brakes)) if brakes else \
            "immediate safety or ceiling reduction"
    else:
        required = scale_up if target > current else scale_down
        pending_after = pending + 1
        if pending_after >= required:
            apply, reason = True, "hysteresis satisfied"
        else:
            reason = f"waiting for hysteresis ({pending_after}/{required})"
    action = "apply_now" if apply else (
        "wait_hysteresis" if required is not None else "hold")

    if restart_ramp and target == min_workers and post_brake_target > min_workers:
        binding = ["restart_ramp"]
    elif brakes and target < pre_brake_target:
        binding = ["brake:" + name for name in brakes]
    elif target < desired:
        binding = [name for name, cap in (("max_workers", max_workers),
                                          ("ram_cap", ram_cap),
                                          ("quota_cap", quota_cap))
                   if cap == safety]
    else:
        if demand < min_workers:
            binding = ["min_workers"]
        elif demand > max_workers:
            binding = ["max_workers"]
        else:
            binding = ["demand"]
        # A cap sitting exactly at the target co-binds: it blocks +1 worker.
        binding += [name for name, cap in (("ram_cap", ram_cap),
                                           ("quota_cap", quota_cap))
                    if cap == target]

    explanation = [
        f"queue {depth} at {tasks_per_worker} tasks/worker demands {demand} "
        f"worker(s); min/max clamp desired to {desired}",
        f"caps: ram {ram_cap} (available {available:g}MB, reserve "
        f"{reserve:g}MB{' incl. swap-pressure extra' if swap_pressure else ''}), "
        f"quota {quota_cap} ({remaining} requests left, "
        f"{quota_tasks:.2f} affordable tasks), max {max_workers}; "
        f"safety cap {safety}",
    ]
    if brakes:
        explanation.append(
            f"brake(s) {','.join(brakes)} engaged: target cut to at most "
            f"half of current ({max(1, current // 2)}), immediately")
    if not_evaluated:
        explanation.append("brake(s) not evaluated (no reading supplied): "
                           + ",".join(not_evaluated))
    if target < min_workers:
        explanation.append(
            f"safety cap {safety} is below min_workers {min_workers}: "
            "safety wins, pool runs under the floor")
    explanation.append(
        f"target {target} vs current {current}: {action} ({reason})"
        + ("; dry_run is on, so nothing would be set" if apply and dry else ""))

    return {
        "dry_run": dry, "queue_depth": depth, "current_workers": current,
        "demand_workers": demand, "desired_workers": desired,
        "target_workers": target, "safety_cap": safety, "ram_cap": ram_cap,
        "quota_cap": quota_cap, "min_workers": min_workers,
        "max_workers": max_workers,
        "remaining_daily_requests": remaining,
        "quota_tasks_estimate": round(quota_tasks, 4),
        "swap_pressure": swap_pressure, "reserve_mb": reserve,
        "brakes": brakes, "brakes_not_evaluated": not_evaluated,
        "ram_used_fraction": round(ram_used, 4) if ram_used is not None else None,
        "load1": round(load_value, 2) if load_value is not None else None,
        "recent_rate_limits": rate_value, "restart_ramp": restart_ramp,
        "binding_constraints": binding, "action": action, "apply": apply,
        "would_set_workers": bool(apply and not dry), "reason": reason,
        "required_cycles": required, "pending_count_after_tick": pending_after,
        "explanation": explanation,
    }


def main(argv=None) -> int:
    """python3 -m megacook.autoscaler explain ... (offline what-if)"""
    import argparse

    parser = argparse.ArgumentParser(
        prog="megacook autoscaler",
        description="Offline autoscaler decision explanation (sets nothing)")
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("explain",
                         help="explain one hypothetical tick from given readings")
    exp.add_argument("--config", default=None)
    exp.add_argument("--queue-depth", type=int, required=True)
    exp.add_argument("--current-workers", type=int, required=True)
    exp.add_argument("--available-mb", type=float, required=True)
    exp.add_argument("--total-mb", type=float, default=None)
    exp.add_argument("--swap-total-mb", type=float, default=0.0)
    exp.add_argument("--swap-free-mb", type=float, default=0.0)
    exp.add_argument("--remaining-daily-requests", type=int, default=0)
    exp.add_argument("--pacing-factor", type=float, default=1.0)
    exp.add_argument("--load1", type=float, default=None)
    exp.add_argument("--recent-rate-limits", type=int, default=None)
    exp.add_argument("--pending-count", type=int, default=0)
    exp.add_argument("--restart-ramp", action="store_true")
    exp.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        from .config import load
        result = explain_decision(
            load(args.config), queue_depth=args.queue_depth,
            current_workers=args.current_workers, available_mb=args.available_mb,
            total_mb=args.total_mb, swap_total_mb=args.swap_total_mb,
            swap_free_mb=args.swap_free_mb,
            remaining_daily_requests=args.remaining_daily_requests,
            pacing_factor=args.pacing_factor, load1=args.load1,
            recent_rate_limits=args.recent_rate_limits,
            pending_count=args.pending_count, restart_ramp=args.restart_ramp)
    except Exception as exc:  # config load / validation: fail closed, no traceback
        # Bounded, control-free: a config error must not echo unbounded or
        # terminal-escaping text picked up from the config file.
        msg = "".join(c if c.isprintable() else "?"
                      for c in str(exc))[:300]
        print(f"autoscaler explain: {type(exc).__name__}: {msg}",
              file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(f"target_workers={result['target_workers']} "
              f"current_workers={result['current_workers']} "
              f"action={result['action']} "
              f"binding={','.join(result['binding_constraints'])} "
              f"dry_run={result['dry_run']}")
        for line in result["explanation"]:
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
