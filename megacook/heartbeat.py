from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .alert import clear_alert, raise_alert
from .hooks import run_command, secret_names

log = logging.getLogger("megacook")

MAX_BODY = 8192


class HeartbeatError(ValueError):
    pass


def canonical(payload: dict) -> bytes:
    body = {k: payload[k] for k in payload if k != "mac"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign_payload(payload: dict, secret: str) -> str:
    return hmac.new(secret.encode(), canonical(payload), hashlib.sha256).hexdigest()


def encode_message(node_id, ts, seq, status, secret) -> dict:
    payload = {"node_id": node_id, "ts": ts, "seq": seq, "status": status}
    payload["mac"] = sign_payload(payload, secret)
    return payload


def decode_message(message, secret, now, max_skew, expected_node) -> dict:
    if not isinstance(message, dict):
        raise HeartbeatError("heartbeat must be an object")
    mac = message.get("mac")
    if not isinstance(mac, str) or not mac:
        raise HeartbeatError("heartbeat mac missing")
    expected = sign_payload(message, secret)
    if not hmac.compare_digest(mac, expected):
        raise HeartbeatError("heartbeat mac mismatch")
    node_id = message.get("node_id")
    if node_id != expected_node:
        raise HeartbeatError("heartbeat node_id mismatch")
    try:
        ts = float(message["ts"])
        seq = int(message["seq"])
    except (KeyError, TypeError, ValueError) as e:
        raise HeartbeatError("heartbeat timestamp or sequence is invalid") from e
    if abs(now - ts) > max_skew:
        raise HeartbeatError("heartbeat timestamp outside allowed skew")
    if seq < 1:
        raise HeartbeatError("heartbeat sequence is invalid")
    status = message.get("status")
    if not isinstance(status, dict):
        raise HeartbeatError("heartbeat status must be an object")
    return {"node_id": node_id, "ts": ts, "seq": seq, "status": status, "mac": mac}


def classify_peer(last_ts, now, interval, miss_threshold, down_threshold) -> str:
    if last_ts is None:
        return "unknown"
    age = now - last_ts
    if age >= interval * down_threshold:
        return "down"
    if age >= interval * miss_threshold:
        return "degraded"
    return "healthy"


class FileTransport:
    def __init__(self, shared_dir, node_id, peer_id):
        self.dir = Path(shared_dir).expanduser()
        self.node_id = node_id
        self.peer_id = peer_id

    def _ensure(self):
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.dir, 0o700)

    def publish(self, message):
        self._ensure()
        path = self.dir / f"{self.node_id}.json"
        tmp = self.dir / f".{self.node_id}.tmp"
        tmp.write_text(json.dumps(message, sort_keys=True) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)

    def fetch_peer(self):
        path = self.dir / f"{self.peer_id}.json"
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None


class Heartbeat:
    def __init__(self, cfg, env=None, clock=time.time, health=None):
        self.cfg = cfg
        self.h = cfg["heartbeat"]
        self.env = os.environ if env is None else env
        self.clock = clock
        self.health = health or (lambda: {})
        self.seq = 0
        self.peer_status = "disabled" if not self.h.get("enabled") else "unknown"
        self.last_peer_ts = None
        self.last_peer_seq = 0
        self.last_peer_seen = None
        self.watch_started = None
        self.last_tick = None
        self.last_message = None
        self.server = None
        self.server_thread = None
        self.peer_url = self.h.get("peer_url", "")
        self._lock = threading.Lock()
        if self.h.get("enabled"):
            secret = (self.env.get(self.h["secret_env"]) or "").strip()
            if not secret:
                raise HeartbeatError(f"heartbeat secret environment variable {self.h['secret_env']} is missing")
            self.secret = secret
        else:
            self.secret = ""
        self.transport = FileTransport(self.h["shared_dir"], self.h["node_id"], self.h["peer_id"])

    @property
    def server_port(self):
        return None if self.server is None else self.server.server_address[1]

    def start_server(self):
        node = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _read_json(self):
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    return None
                if length <= 0 or length > MAX_BODY:
                    return None
                try:
                    return json.loads(self.rfile.read(length))
                except (ValueError, UnicodeDecodeError):
                    return None

            def _send(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if urlsplit(self.path).path != "/heartbeat":
                    self._send(404, {"error": "not found"})
                    return
                with node._lock:
                    message = node.last_message
                if not message:
                    self._send(503, {"error": "no heartbeat published yet"})
                    return
                self._send(200, message)

            def do_POST(self):
                if urlsplit(self.path).path != "/heartbeat":
                    self._send(404, {"error": "not found"})
                    return
                body = self._read_json()
                try:
                    decoded = decode_message(
                        body, node.secret, now=node.clock(),
                        max_skew=node.h["max_skew_seconds"], expected_node=node.h["peer_id"])
                except HeartbeatError:
                    self._send(401, {"error": "unauthenticated heartbeat"})
                    return
                node._accept_peer(decoded)
                self._send(200, {"status": "ok"})

        self.server = ThreadingHTTPServer((self.h["bind"], self.h["port"]), Handler)
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.server_thread.start()

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            if self.server_thread is not None:
                self.server_thread.join(timeout=2)
            self.server = None
            self.server_thread = None

    def _accept_peer(self, decoded):
        with self._lock:
            if self.last_peer_ts is not None:
                if decoded["ts"] < self.last_peer_ts:
                    return
                if decoded["ts"] == self.last_peer_ts and decoded["seq"] <= self.last_peer_seq:
                    return
            self.last_peer_seq = decoded["seq"]
            self.last_peer_ts = decoded["ts"]
            self.last_peer_seen = self.clock()

    def _fetch_http_peer(self):
        url = self.peer_url.rstrip("/") + "/heartbeat"
        req = urllib.request.Request(url, method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=min(5, self.h["interval_seconds"])) as resp:
                raw = json.loads(resp.read(MAX_BODY))
        except (OSError, ValueError, urllib.error.URLError):
            return None
        try:
            return decode_message(
                raw, self.secret, now=self.clock(),
                max_skew=self.h["max_skew_seconds"], expected_node=self.h["peer_id"])
        except HeartbeatError:
            log.warning("rejected peer heartbeat from %s", self.h["peer_id"])
            return None

    def _observe_peer(self):
        if self.h["transport"] == "file":
            raw = self.transport.fetch_peer()
            if raw is None:
                return
            try:
                decoded = decode_message(
                    raw, self.secret, now=self.clock(),
                    max_skew=self.h["max_skew_seconds"], expected_node=self.h["peer_id"])
            except HeartbeatError:
                log.warning("rejected peer heartbeat file for %s", self.h["peer_id"])
                return
            self._accept_peer(decoded)
            return
        decoded = self._fetch_http_peer()
        if decoded is not None:
            self._accept_peer(decoded)

    def _peer_age_status(self, now):
        if self.last_peer_seen is not None:
            return classify_peer(self.last_peer_seen, now, self.h["interval_seconds"],
                                 self.h["miss_threshold"], self.h["down_threshold"])
        if self.watch_started is None:
            return "unknown"
        status = classify_peer(self.watch_started, now, self.h["interval_seconds"],
                               self.h["miss_threshold"], self.h["down_threshold"])
        return "unknown" if status == "healthy" else status

    def _on_down(self):
        peer = self.h["peer_id"]
        raise_alert(self.cfg, f"peer-down:{peer}",
                    f"peer {peer} missed heartbeats; marked down", env=self.env, clock=self.clock)
        extra = {"MEGACOOK_PEER_ID": peer, "MEGACOOK_PEER_STATUS": "down"}
        hide = secret_names(self.cfg)
        timeout = self.h["hook_timeout_seconds"]
        for key in ("on_peer_down", "takeover_command"):
            command = self.h.get(key) or ""
            if not command:
                continue
            try:
                run_command(command, timeout, env=self.env, extra=extra, hide=hide)
            except Exception as e:
                log.error("heartbeat %s hook failed (%s)", key, type(e).__name__)

    def tick(self):
        if not self.h.get("enabled"):
            self.peer_status = "disabled"
            self.last_tick = self.clock()
            return {"enabled": False, "peer_status": self.peer_status}
        now = self.clock()
        if self.watch_started is None:
            self.watch_started = now
        self.seq += 1
        status = self.health() or {}
        message = encode_message(self.h["node_id"], now, self.seq, status, self.secret)
        with self._lock:
            self.last_message = message
        if self.h["transport"] == "file":
            self.transport.publish(message)
        elif self.server is None:
            self.start_server()
        self._observe_peer()
        previous = self.peer_status
        self.peer_status = self._peer_age_status(now)
        if self.peer_status != previous:
            log.warning("peer %s is %s", self.h["peer_id"], self.peer_status)
        if self.peer_status == "down" and previous != "down":
            # Local response only: mark down, alert once, optional local takeover.
            # Never kill, restart, or otherwise act on the peer.
            self._on_down()
        if self.peer_status == "healthy" and previous in ("degraded", "down", "unknown"):
            clear_alert(self.cfg, f"peer-down:{self.h['peer_id']}")
        self.last_tick = now
        return {
            "enabled": True,
            "node_id": self.h["node_id"],
            "peer_id": self.h["peer_id"],
            "peer_status": self.peer_status,
            "seq": self.seq,
        }

    def run(self):
        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        if self.h.get("enabled") and self.h["transport"] == "http":
            self.start_server()
        try:
            while not stop.is_set():
                try:
                    self.tick()
                except Exception as e:
                    log.error("heartbeat cycle failed (%s)", type(e).__name__)
                stop.wait(self.h["interval_seconds"] if self.h.get("enabled") else 30)
        finally:
            self.stop_server()
