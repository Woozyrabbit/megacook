from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import config_path, state_dir
from .store import MARKER


class BackupError(RuntimeError):
    pass


SYSTEMD_MARKERS = ("INVOCATION_ID", "JOURNAL_STREAM", "NOTIFY_SOCKET")


def _owned_by(path: Path, uid: int) -> bool:
    return path.exists() and path.stat().st_uid == uid


def assert_owner_restore(cfg, i_am_owner, env=None, uid=None) -> None:
    """Refuse live restore unless the owner asked for it interactively.

    Restore rolls quota counters back to an earlier snapshot. An agent, a
    systemd unit, or a process that does not own the backups and database
    must not be able to rewind today's free-tier usage.
    """
    env = os.environ if env is None else env
    uid = os.getuid() if uid is None else uid
    if not i_am_owner:
        raise BackupError(
            "restore rolls back quota counters; re-run interactively as the owner with --i-am-owner")
    if env.get("MEGACOOK_AGENT"):
        raise BackupError("restore refused: MEGACOOK_AGENT is set")
    if any(env.get(name) for name in SYSTEMD_MARKERS):
        raise BackupError("restore refused: systemd or agent context")
    root = backup_dir(cfg)
    if not _owned_by(root, uid):
        raise BackupError("restore refused: backups directory is missing or not owned by the running user")
    state = state_dir(cfg)
    db = state / "megacook.sqlite3"
    target = db if db.exists() else state
    if target.exists() and not _owned_by(target, uid):
        raise BackupError("restore refused: quota database is not owned by the running user")


TABLES = ("buckets", "minute_events", "cooldowns", "events", "state")


def backup_dir(cfg) -> Path:
    return Path(cfg["backup"]["dir"]).expanduser()


def list_backups(cfg) -> list[Path]:
    root = backup_dir(cfg)
    if not root.exists():
        return []
    snaps = [p for p in root.iterdir() if p.is_dir() and (p / "megacook.sqlite3").is_file()]
    return sorted(snaps, key=lambda p: p.name)


def _chmod_file(path: Path) -> None:
    os.chmod(path, 0o600)


def sqlite_backup(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest.exists():
        dest.unlink()
    source = sqlite3.connect(src, timeout=30)
    target = sqlite3.connect(dest, timeout=30)
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()
    _chmod_file(dest)


def _stamp(clock) -> str:
    return datetime.fromtimestamp(clock(), timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def prune(cfg) -> None:
    keep = cfg["backup"]["keep"]
    snaps = list_backups(cfg)
    for old in snaps[:-keep]:
        shutil.rmtree(old)


def backup(cfg, config_file=None, clock=time.time) -> Path:
    state = state_dir(cfg)
    live = state / "megacook.sqlite3"
    if not live.exists() or live.stat().st_size <= 0:
        raise BackupError(f"quota database {live} is missing or empty")
    root = backup_dir(cfg)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    snap = root / _stamp(clock)
    if snap.exists():
        snap = root / f"{_stamp(clock)}-{int(clock() * 1000) % 1000:03d}"
    snap.mkdir(mode=0o700)
    os.chmod(snap, 0o700)
    sqlite_backup(live, snap / "megacook.sqlite3")
    marker = state / MARKER
    if marker.exists():
        shutil.copy2(marker, snap / MARKER)
        _chmod_file(snap / MARKER)
    src_cfg = Path(config_file) if config_file else config_path()
    if not src_cfg.is_file():
        raise BackupError(f"configuration file {src_cfg} is missing")
    shutil.copy2(src_cfg, snap / "config.toml")
    _chmod_file(snap / "config.toml")
    prune(cfg)
    return snap


def _open_checked(path: Path) -> sqlite3.Connection:
    if not path.is_file() or path.stat().st_size <= 0:
        raise BackupError(f"backup database {path} is missing or empty")
    db = sqlite3.connect(path, timeout=30)
    try:
        row = db.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as e:
        db.close()
        raise BackupError(f"backup database is unreadable: {e}") from e
    if not row or row[0] != "ok":
        db.close()
        raise BackupError("backup database failed integrity_check")
    return db


def table_rows(path: Path) -> dict:
    db = sqlite3.connect(path)
    try:
        names = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {name: list(db.execute(f"SELECT * FROM {name} ORDER BY rowid")) for name in names}
    finally:
        db.close()


def restore(cfg, snap, config_dest=None, state_dest=None) -> Path:
    snap = Path(snap)
    src_db = snap / "megacook.sqlite3"
    src_cfg = snap / "config.toml"
    db = _open_checked(src_db)
    db.close()
    if not src_cfg.is_file():
        raise BackupError(f"backup config {src_cfg} is missing")
    state = Path(state_dest) if state_dest else state_dir(cfg)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(state, 0o700)
    live = state / "megacook.sqlite3"
    sqlite_backup(src_db, live)
    marker_src = snap / MARKER
    marker = state / MARKER
    if marker_src.exists():
        shutil.copy2(marker_src, marker)
    else:
        fd = os.open(marker, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    _chmod_file(marker)
    if config_dest is not None:
        dest = Path(config_dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_cfg, dest)
        _chmod_file(dest)
    return live


def verify(cfg, snap=None, dest_dir=None) -> dict:
    snaps = list_backups(cfg)
    if snap is None:
        if not snaps:
            raise BackupError("no backups available to verify")
        snap = snaps[-1]
    snap = Path(snap)
    src_db = snap / "megacook.sqlite3"
    db = _open_checked(src_db)
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    db.close()
    cleanup = dest_dir is None
    dest = Path(dest_dir) if dest_dir else Path(tempfile.mkdtemp(prefix="megacook-verify-"))
    try:
        restore(cfg, snap, config_dest=dest / "config.toml", state_dest=dest)
        restored = dest / "megacook.sqlite3"
        check = sqlite3.connect(restored)
        try:
            restored_integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if restored_integrity != "ok":
            raise BackupError("restored database failed integrity_check")
        if table_rows(src_db) != table_rows(restored):
            raise BackupError("restored rows do not match the backup")
        return {
            "ok": True,
            "integrity": integrity,
            "snapshot": str(snap),
            "restored": str(restored),
        }
    finally:
        if cleanup:
            shutil.rmtree(dest, ignore_errors=True)
