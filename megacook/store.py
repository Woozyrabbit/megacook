from __future__ import annotations

import math
import json
import logging
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("megacook")

MARKER = "quota.initialized"


class QuotaStateError(RuntimeError):
    """The persisted quota database is missing, empty or unreadable after it was initialised."""


def day_window(now: float, tz: str = "UTC", reset: str = "00:00") -> tuple[float, float]:
    zone = ZoneInfo(tz)
    today = datetime.fromtimestamp(now, zone).date()
    hh, mm = map(int, reset.split(":"))

    def boundary(d):
        return datetime(d.year, d.month, d.day, hh, mm, tzinfo=zone).timestamp()

    if now < boundary(today):
        today -= timedelta(days=1)
    return boundary(today), boundary(today + timedelta(days=1))


def month_window(now: float, tz: str = "UTC") -> tuple[float, float]:
    zone = ZoneInfo(tz)
    current = datetime.fromtimestamp(now, zone)
    start = datetime(current.year, current.month, 1, tzinfo=zone)
    if current.month == 12:
        end = datetime(current.year + 1, 1, 1, tzinfo=zone)
    else:
        end = datetime(current.year, current.month + 1, 1, tzinfo=zone)
    return start.timestamp(), end.timestamp()


def parse_retry_after(value, now: float) -> float:
    if value is None:
        return 0.0
    value = str(value).strip()
    try:
        n = float(value)
        if math.isfinite(n):
            return max(0.0, n)
        return 0.0
    except ValueError:
        pass
    try:
        d = parsedate_to_datetime(value)
        if d.tzinfo is None:
            d = d.replace(tzinfo=ZoneInfo("UTC"))
        return max(0.0, d.timestamp() - now)
    except (TypeError, ValueError, OverflowError):
        return 0.0


def model_key(provider: str, mid: str) -> str:
    return f"{provider}/{mid}"


class Store:
    def __init__(self, cfg, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        directory = Path(cfg["server"]["state_dir"]).expanduser()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)  # tighten a pre-existing state directory too
        self.path = directory / "megacook.sqlite3"
        marker = directory / MARKER
        # A missing or zero-length database after initialisation means the quota
        # counters were lost. Recreating it would silently reset today's usage,
        # so refuse instead. SQLite itself treats a zero-length file as new.
        initialised = marker.exists()
        present = self.path.exists() and self.path.stat().st_size > 0
        if initialised and not present:
            raise QuotaStateError(
                f"quota database {self.path} is missing or empty but {marker} exists; "
                "refusing to reset quota counters. Restore the database from backup, or "
                f"delete {marker} only if you intentionally want to start new counters")
        if not initialised and present:
            # Upgrade from a version without the marker: adopt the existing database.
            self._write_marker(marker)
            initialised = True
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(self.path, 0o600)
        with self.tx() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS buckets (
                key TEXT PRIMARY KEY, tokens REAL NOT NULL, updated REAL NOT NULL,
                day_start REAL NOT NULL, daily_used REAL NOT NULL)""")
            db.execute("CREATE TABLE IF NOT EXISTS minute_events (bucket TEXT NOT NULL, ts REAL NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS minute_idx ON minute_events(bucket, ts)")
            db.execute("""CREATE TABLE IF NOT EXISTS cooldowns (
                provider TEXT PRIMARY KEY, until REAL NOT NULL, failures INTEGER NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, model TEXT NOT NULL,
                ts REAL NOT NULL, success INTEGER NOT NULL, latency REAL NOT NULL, error TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS events_model ON events(model, id)")
            db.execute("""CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT, model TEXT NOT NULL, ts REAL NOT NULL,
                success INTEGER NOT NULL, prompt_tokens INTEGER, completion_tokens INTEGER,
                total_tokens INTEGER, reasoning_tokens INTEGER, cached_tokens INTEGER,
                task_id TEXT, role TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS usage_model ON usage(model, id)")
            columns = {r[1] for r in db.execute("PRAGMA table_info(usage)")}
            for name in ("task_id", "role"):
                if name not in columns:
                    db.execute(f"ALTER TABLE usage ADD COLUMN {name} TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY, ts REAL NOT NULL, success INTEGER NOT NULL, role TEXT)
                """)
            db.execute("""CREATE TABLE IF NOT EXISTS task_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                task_id TEXT NOT NULL, req_hash TEXT NOT NULL)
                """)
            db.execute("""CREATE TABLE IF NOT EXISTS prefix_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                scope TEXT NOT NULL, reasons TEXT NOT NULL)
                """)
            db.execute("CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS rate_limits (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                provider TEXT NOT NULL, model TEXT NOT NULL, retry_after TEXT)""")
        if not initialised:
            self._write_marker(marker)

    @staticmethod
    def _write_marker(marker):
        fd = os.open(marker, os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(marker, 0o600)

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def bucket_specs(self, provider, mid=None, neurons=0):
        p = self.cfg["providers"][provider]
        specs = [(f"provider:{provider}", p["rpm"], p["daily"], 1)]
        if mid is not None:
            m = next(m for m in p["models"] if m["id"] == mid)
            specs.append((f"model:{model_key(provider, mid)}", m["rpm"], m["daily"], 1))
        if "neurons_daily" in p:
            specs.append((f"neurons:{provider}", None, p["neurons_daily"], neurons))
        if "monthly" in p:
            specs.append((f"monthly:{provider}", None, p["monthly"], 1))
        return specs

    def _bucket(self, db, provider, spec, now):
        key, rpm, daily, cost = spec
        p = self.cfg["providers"][provider]
        if key.startswith("monthly:"):
            start, end = month_window(now, "UTC")
        else:
            start, end = day_window(now, p["reset_timezone"], p["reset_time"])
        row = db.execute("SELECT * FROM buckets WHERE key=?", (key,)).fetchone()
        cap = float(rpm or 0)
        if row is None:
            tokens, used, updated = cap, 0.0, now
        else:
            updated = max(now, row["updated"])
            tokens = row["tokens"] + max(0.0, now - row["updated"]) * cap / 60.0
            tokens = min(cap, tokens)
            used = row["daily_used"]
            if start > row["day_start"]:
                used = 0.0
            else:
                start = row["day_start"]
        recent = 0
        if rpm is not None:
            recent = db.execute(
                "SELECT COUNT(*) FROM minute_events WHERE bucket=? AND ts>?", (key, now - 60)
            ).fetchone()[0]
        minute_available = True
        minute_remaining = None
        if rpm is not None:
            minute_remaining = max(0, min(int(tokens + 1e-9), rpm - recent))
            minute_available = minute_remaining >= 1
        daily_remaining = max(0.0, daily - used)
        return {
            "key": key, "tokens": tokens, "updated": updated, "day_start": start,
            "daily_used": used, "rpm": rpm, "daily_limit": daily,
            "minute_remaining": minute_remaining, "daily_remaining": daily_remaining,
            "next_daily_reset": end,
            "available": minute_available and daily_remaining + 1e-9 >= cost and daily_remaining > 0,
            "cost": cost,
        }

    def _cooldown(self, db, provider, now):
        row = db.execute("SELECT * FROM cooldowns WHERE provider=?", (provider,)).fetchone()
        if row and row["until"] > now:
            return row["until"]
        return 0.0

    def status(self, provider, mid, neurons=0):
        now = self.clock()
        with self.tx() as db:
            bs = [self._bucket(db, provider, s, now) for s in self.bucket_specs(provider, mid, neurons)]
            cool = max(self._cooldown(db, provider, now), self._cooldown(db, model_key(provider, mid), now))
        return {"available": not cool and all(b["available"] for b in bs), "cooling_until": cool or None}

    def consume(self, provider, mid, neurons=0) -> bool:
        """Atomically reserve one upstream attempt across provider and model buckets."""
        now = self.clock()
        with self.tx() as db:
            if self._cooldown(db, provider, now) or self._cooldown(db, model_key(provider, mid), now):
                return False
            bs = [self._bucket(db, provider, s, now) for s in self.bucket_specs(provider, mid, neurons)]
            if not all(b["available"] for b in bs):
                return False
            db.execute("DELETE FROM minute_events WHERE ts<=?", (now - 60,))
            for b in bs:
                minute = b["rpm"] is not None
                db.execute("""INSERT INTO buckets(key,tokens,updated,day_start,daily_used)
                    VALUES(?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET
                    tokens=excluded.tokens, updated=excluded.updated,
                    day_start=excluded.day_start, daily_used=excluded.daily_used""",
                    (b["key"], b["tokens"] - (1 if minute else 0), b["updated"],
                     b["day_start"], b["daily_used"] + b["cost"]))
                if minute:
                    db.execute("INSERT INTO minute_events(bucket,ts) VALUES(?,?)", (b["key"], now))
            return True

    def cool(self, target, retry_after=None, random_value=0.5, minimum=0):
        now = self.clock()
        s = self.cfg["server"]
        with self.tx() as db:
            row = db.execute("SELECT * FROM cooldowns WHERE provider=?", (target,)).fetchone()
            failures = (row["failures"] if row else 0) + 1
            base = min(s["backoff_max_seconds"], s["backoff_base_seconds"] * (2 ** min(failures - 1, 20)))
            delay = min(s["backoff_max_seconds"], base * (0.75 + 0.5 * random_value))
            delay = max(delay, minimum, parse_retry_after(retry_after, now))
            until = max(now + delay, row["until"] if row else 0)
            db.execute("""INSERT INTO cooldowns(provider,until,failures) VALUES(?,?,?)
                ON CONFLICT(provider) DO UPDATE SET until=excluded.until, failures=excluded.failures""",
                (target, until, failures))
        return until - now

    def record(self, provider, mid, success, latency, error=None, usage=None,
               task_id=None, role=None):
        key = model_key(provider, mid)
        with self.tx() as db:
            db.execute("INSERT INTO events(model,ts,success,latency,error) VALUES(?,?,?,?,?)",
                       (key, self.clock(), int(success), max(0.0, latency), error))
            db.execute("""DELETE FROM events WHERE model=? AND id NOT IN
                (SELECT id FROM events WHERE model=? ORDER BY id DESC LIMIT 200)""", (key, key))
            if usage is not None or task_id is not None:
                try:
                    db.execute("""INSERT INTO usage(model,ts,success,prompt_tokens,completion_tokens,
                        total_tokens,reasoning_tokens,cached_tokens,task_id,role)
                        VALUES(?,?,?,?,?,?,?,?,?,?)""",
                               (key, self.clock(), int(success),
                                (usage or {}).get("prompt_tokens"), (usage or {}).get("completion_tokens"),
                                (usage or {}).get("total_tokens"), (usage or {}).get("reasoning_tokens"),
                                (usage or {}).get("cached_tokens"), task_id, role))
                    # Keep the table bounded; aggregates cover the retained window.
                    db.execute("DELETE FROM usage WHERE id <= (SELECT MAX(id) FROM usage) - 50000")
                except Exception:  # noqa: BLE001 - usage is best-effort, never fails a completion
                    log.warning("usage row not recorded", exc_info=True)
            if success:
                # A concurrent success must not clear an active cooldown imposed by another request.
                db.execute("DELETE FROM cooldowns WHERE provider IN (?,?) AND until<=?",
                           (provider, key, self.clock()))

    def record_rate_limit(self, provider, mid, retry_after=None):
        """Count a 429 for the metrics; the model cooldown itself is in `cooldowns`."""
        with self.tx() as db:
            db.execute("INSERT INTO rate_limits(ts,provider,model,retry_after) VALUES(?,?,?,?)",
                       (self.clock(), provider, mid,
                        str(retry_after) if retry_after is not None else None))
            db.execute("DELETE FROM rate_limits WHERE id <= (SELECT MAX(id) FROM rate_limits) - 10000")

    def recent_rate_limits(self, seconds):
        """Number of 429s recorded in the last `seconds` (for the autoscaler brake)."""
        since = self.clock() - seconds
        with self.tx() as db:
            return db.execute("SELECT COUNT(*) FROM rate_limits WHERE ts>=?", (since,)).fetchone()[0]

    def rate_limit_summary(self):
        now = self.clock()
        day_start, _ = day_window(now, "UTC", "00:00")
        with self.tx() as db:
            rows = db.execute("""SELECT provider, model, COUNT(*) AS n, MAX(ts) AS last,
                    SUM(CASE WHEN ts>=? THEN 1 ELSE 0 END) AS today
                FROM rate_limits GROUP BY provider, model ORDER BY n DESC LIMIT 50""",
                              (day_start,)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM rate_limits").fetchone()[0]
            today = db.execute("SELECT COUNT(*) FROM rate_limits WHERE ts>=?",
                               (day_start,)).fetchone()[0]
        return {"total": total, "today": today, "by_model": {
            model_key(r["provider"], r["model"]): {"count": r["n"], "today": r["today"],
                                                   "last_at": r["last"]} for r in rows}}

    def last_errors(self, limit=20):
        """Most recent failed attempts (model, time, message), newest first."""
        with self.tx() as db:
            rows = db.execute("""SELECT model, ts, error FROM events
                WHERE success=0 AND error IS NOT NULL ORDER BY id DESC LIMIT ?""",
                              (limit,)).fetchall()
        return [{"model": r["model"], "at": r["ts"], "error": (r["error"] or "")[:300]}
                for r in rows]

    def ranking(self, models):
        now = self.clock()
        r = self.cfg["ranking"]
        out = []
        with self.tx() as db:
            for provider, mid in models:
                key = model_key(provider, mid)
                rows = db.execute("SELECT * FROM events WHERE model=? ORDER BY id", (key,)).fetchall()
                weight = success_weight = latency_weight = 0.0
                for e in rows:
                    w = 0.5 ** (max(0.0, now - e["ts"]) / r["half_life_seconds"])
                    weight += w
                    if e["success"]:
                        success_weight += w
                        latency_weight += w * e["latency"]
                # Prior of one pseudo-observation; old observations decay toward it.
                success = (success_weight + 0.8) / (weight + 1.0)
                latency = latency_weight / success_weight if success_weight > 1e-12 else 0.0
                penalty = r["latency_penalty"] * latency / (latency + r["latency_scale_seconds"])
                score = success * (1.0 - penalty)
                latencies = sorted(e["latency"] for e in rows)

                def pct(q):
                    if not latencies:
                        return None
                    return round(latencies[max(0, math.ceil(q * len(latencies)) - 1)], 4)

                last = db.execute(
                    "SELECT ts,error FROM events WHERE model=? AND error IS NOT NULL ORDER BY id DESC LIMIT 1",
                    (key,)).fetchone()
                out.append({
                    "model": key, "provider": provider, "id": mid,
                    "requests": len(rows),
                    "success_rate": round(sum(e["success"] for e in rows) / len(rows), 4) if rows else None,
                    "p50_latency_seconds": pct(0.50), "p95_latency_seconds": pct(0.95),
                    "last_error": ({"at": last["ts"], "error": last["error"]} if last else None),
                    "score": round(score, 6),
                })
        return sorted(out, key=lambda x: -x["score"])

    def quota_snapshot(self):
        now = self.clock()
        result = {}
        with self.tx() as db:
            for provider, p in self.cfg["providers"].items():
                ids = [None] + [m["id"] for m in p.get("models", [])]
                buckets = {}
                for mid in ids:
                    for spec in self.bucket_specs(provider, mid):
                        if spec[0] not in buckets:
                            b = self._bucket(db, provider, spec, now)
                            buckets[spec[0]] = {k: b[k] for k in (
                                "rpm", "minute_remaining", "daily_limit", "daily_used",
                                "daily_remaining", "next_daily_reset")}
                cooldowns = {}
                for row in db.execute("SELECT * FROM cooldowns WHERE until>?", (now,)):
                    if row["provider"] == provider or any(
                        row["provider"] == model_key(provider, m["id"]) for m in p.get("models", [])
                    ):
                        cooldowns[row["provider"]] = {"until": row["until"], "failures": row["failures"]}
                result[provider] = {"buckets": buckets, "cooldowns": cooldowns}
        return result

    def usage_summary(self):
        """Aggregate upstream-reported token usage (all retained rows).

        Rows with no usage block (a stream that did not ask for include_usage)
        are counted in requests and no_usage, and excluded from the
        tokens_per_success denominator so they do not silently dilute it.
        no_usage counts every recorded row with NULL total_tokens, including
        failed upstream attempts, not only successful calls.
        """
        fields = ("prompt_tokens", "completion_tokens", "total_tokens",
                  "reasoning_tokens", "cached_tokens")
        sums = ", ".join(
            f"COALESCE(SUM(CASE WHEN success=1 THEN {f} ELSE 0 END),0) AS {f}" for f in fields)
        extras = (", COALESCE(SUM(CASE WHEN total_tokens IS NULL THEN 1 ELSE 0 END),0) AS no_usage, "
                  "COALESCE(SUM(CASE WHEN success=1 AND total_tokens IS NOT NULL THEN 1 ELSE 0 "
                  "END),0) AS measured_success")
        query = ("SELECT COUNT(*) AS requests, COALESCE(SUM(success),0) AS successful, "
                 + sums + extras + " FROM usage")
        grouped = ("SELECT model, COUNT(*) AS requests, COALESCE(SUM(success),0) AS successful, "
                   + sums + extras + " FROM usage GROUP BY model ORDER BY model")
        with self.tx() as db:
            total = db.execute(query).fetchone()
            models = {}
            for r in db.execute(grouped).fetchall():
                models[r["model"]] = self._usage_row(r, fields)
        out = self._usage_row(total, fields)
        out["by_model"] = models
        return out

    @staticmethod
    def _usage_row(row, fields):
        out = {"requests": int(row["requests"]), "successful": int(row["successful"]),
               "no_usage": int(row["no_usage"])}
        for f in fields:
            out[f] = int(row[f])
        measured = int(row["measured_success"])
        out["tokens_per_success"] = (round(out["total_tokens"] / measured, 1)
                                     if measured else None)
        return out

    def record_task(self, task_id, success, role=None):
        """Record a client-reported task outcome (POST /v1/megacook/task)."""
        with self.tx() as db:
            db.execute("""INSERT INTO tasks(task_id,ts,success,role) VALUES(?,?,?,?)
                ON CONFLICT(task_id) DO UPDATE SET
                    ts=excluded.ts, success=excluded.success,
                    role=COALESCE(excluded.role, tasks.role)""",
                       (task_id, self.clock(), int(success), role))
            # Keep the table bounded like usage/task_requests/prefix_changes.
            db.execute("DELETE FROM tasks WHERE rowid <= (SELECT MAX(rowid) FROM tasks) - 50000")

    def task_summary(self):
        """Success and cost per reported task, overall and by role.

        Requests count every upstream attempt carrying a task id (including
        failed attempts); retries = requests / successful tasks - 1.
        """
        fields = ("prompt_tokens", "completion_tokens", "total_tokens")
        sums = ", ".join(f"COALESCE(SUM(u.{f}),0) AS {f}" for f in fields)

        def merge(tasks, successful, row):
            out = {"tasks": int(tasks), "successful": int(successful),
                   "requests": int(row["requests"]) if row else 0}
            for f in fields:
                out[f] = int(row[f]) if row else 0
            if out["successful"]:
                out["requests_per_successful_task"] = round(out["requests"] / out["successful"], 2)
                out["retries_per_successful_task"] = round(
                    max(0.0, out["requests"] / out["successful"] - 1), 2)
            else:
                out["requests_per_successful_task"] = None
                out["retries_per_successful_task"] = None
            return out

        with self.tx() as db:
            total_t = db.execute(
                "SELECT COUNT(*) AS tasks, COALESCE(SUM(success),0) AS successful FROM tasks"
            ).fetchone()
            total_u = db.execute(
                "SELECT COUNT(*) AS requests, " + sums + " FROM usage u WHERE u.task_id IS NOT NULL"
            ).fetchone()
            merged = {}
            for r in db.execute(
                    "SELECT COALESCE(role,'') AS role, COUNT(*) AS tasks, "
                    "COALESCE(SUM(success),0) AS successful FROM tasks GROUP BY 1").fetchall():
                merged[r["role"]] = {"tasks": r["tasks"], "successful": r["successful"]}
            for r in db.execute(
                    "SELECT COALESCE(t.role,'') AS role, COUNT(*) AS requests, " + sums +
                    " FROM usage u JOIN tasks t ON t.task_id = u.task_id GROUP BY 1").fetchall():
                merged.setdefault(r["role"], {"tasks": 0, "successful": 0})["usage"] = r
        out = merge(total_t["tasks"], total_t["successful"], total_u)
        out["by_role"] = {name or "(none)": merge(m["tasks"], m["successful"], m.get("usage"))
                          for name, m in sorted(merged.items())}
        return out

    def task_attempts(self, task_id):
        """Failed upstream attempts recorded so far for a task id.

        Only rows with success=0 count: successful calls are not attempts
        against the breaker, otherwise a task doing N good calls would trip
        max_attempts_per_task on call N+1.
        """
        with self.tx() as db:
            return int(db.execute("SELECT COUNT(*) FROM usage WHERE task_id=? AND success=0",
                                  (task_id,)).fetchone()[0])

    def record_task_request(self, task_id, req_hash):
        """Remember one client request (one hash per /v1/chat/completions call)."""
        with self.tx() as db:
            db.execute("INSERT INTO task_requests(ts,task_id,req_hash) VALUES(?,?,?)",
                       (self.clock(), task_id, req_hash))
            db.execute("DELETE FROM task_requests WHERE task_id=? AND id NOT IN "
                       "(SELECT id FROM task_requests WHERE task_id=? ORDER BY id DESC LIMIT 500)",
                       (task_id, task_id))

    def task_identical(self, task_id, req_hash):
        """Times this exact client request hash has been sent under the task id."""
        with self.tx() as db:
            return int(db.execute("SELECT COUNT(*) FROM task_requests WHERE task_id=? AND req_hash=?",
                                  (task_id, req_hash)).fetchone()[0])

    def record_prefix_change(self, scope, reasons):
        """Log a change of the cacheable prefix (system message + tools) for a scope."""
        with self.tx() as db:
            db.execute("INSERT INTO prefix_changes(ts,scope,reasons) VALUES(?,?,?)",
                       (self.clock(), scope, ",".join(reasons)))
            db.execute("DELETE FROM prefix_changes WHERE id <= "
                       "(SELECT MAX(id) FROM prefix_changes) - 1000")

    def prefix_summary(self, recent=10):
        """Prefix-change report: total, counts by reason, latest rows."""
        with self.tx() as db:
            total = db.execute("SELECT COUNT(*) FROM prefix_changes").fetchone()[0]
            by_reason = {}
            for r in db.execute("SELECT reasons FROM prefix_changes").fetchall():
                for reason in r["reasons"].split(","):
                    by_reason[reason] = by_reason.get(reason, 0) + 1
            rows = db.execute("SELECT ts, scope, reasons FROM prefix_changes "
                              "ORDER BY id DESC LIMIT ?", (recent,)).fetchall()
        return {"changes": int(total), "by_reason": by_reason,
                "recent": [{"ts": r["ts"], "scope": r["scope"],
                            "reasons": r["reasons"].split(",")} for r in rows]}

    def set_state(self, key, value):
        with self.tx() as db:
            db.execute("INSERT INTO state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, value))

    def get_state(self, key):
        with self.tx() as db:
            row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def mark_unavailable(self, key, ttl_seconds):
        """Record a temporary unavailable marker that expires after ttl_seconds."""
        until = self.clock() + max(0.0, float(ttl_seconds))
        self.set_state(key, json.dumps({"until": until}))

    def unavailable(self, key) -> bool:
        """True while a mark_unavailable marker is still live (expired markers clear)."""
        raw = self.get_state(key)
        if not raw:
            return False
        if raw == "1":  # bare marker written without an expiry: treat as live
            return True
        try:
            until = float(json.loads(raw)["until"])
        except (ValueError, KeyError, TypeError):
            return True
        if self.clock() < until:
            return True
        self.set_state(key, "")
        return False
