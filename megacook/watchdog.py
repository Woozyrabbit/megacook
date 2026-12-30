from __future__ import annotations

import logging
import os
import socket
import threading

log = logging.getLogger("megacook")


def notify(message: str, env=None) -> bool:
    env = os.environ if env is None else env
    addr = env.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.connect(addr)
        sock.sendall(message.encode())
        return True
    except OSError:
        return False
    finally:
        sock.close()


def watchdog_seconds(env=None):
    env = os.environ if env is None else env
    raw = env.get("WATCHDOG_USEC")
    if not raw:
        return None
    try:
        usec = int(raw)
    except ValueError:
        return None
    if usec <= 0:
        return None
    return usec / 2_000_000.0


def start_watchdog(check, interval=None, env=None, stop=None):
    """Ping systemd only while the local health check succeeds."""
    env = os.environ if env is None else env
    stop = stop or threading.Event()
    period = interval if interval is not None else (watchdog_seconds(env) or 10.0)

    def loop():
        notify("READY=1", env=env)
        while not stop.is_set():
            try:
                healthy = bool(check())
            except Exception:
                healthy = False
            if healthy:
                notify("WATCHDOG=1", env=env)
            else:
                log.warning("watchdog health check failed; withholding WATCHDOG=1")
            stop.wait(period)

    thread = threading.Thread(target=loop, name="megacook-watchdog", daemon=True)
    thread.start()
    return stop, thread
