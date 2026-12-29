from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import re
import time
import urllib.error
import urllib.request

from .config import ConfigError, check_free, env_with_file
from .config import check_paid, provider_allowed
from .config import PAID_PROVIDER
from .store import day_window, model_key
from . import zc as jarvis_zc

log = logging.getLogger("megacook")

# Only forward ordinary chat parameters. Routing controls such as models, route,
# provider, plugins and provider-hosted tools can bypass the free-only allowlist.
ALLOWED = {
    "messages", "temperature", "top_p", "stop", "seed", "tools", "tool_choice",
    "parallel_tool_calls", "response_format", "frequency_penalty", "presence_penalty",
    "stream", "stream_options", "n", "reasoning_effort", "max_tokens", "max_completion_tokens",
}
IGNORED = {"model", "user", "metadata", "store"}


class RequestError(Exception):
    def __init__(self, status, message, code="invalid_request"):
        super().__init__(message)
        self.status = status
        self.code = code


class UpstreamError(Exception):
    def __init__(self, status, retry_after=None, message=None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(message or (f"HTTP {status}" if status else "upstream connection error"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_transport(provider, url, payload, headers, timeout):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        return opener.open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        retry = e.headers.get("Retry-After") if e.headers else None
        e.close()
        raise UpstreamError(e.code, retry) from None


def header(resp, name):
    h = getattr(resp, "headers", None) or {}
    return h.get(name)


def sse_events(resp):
    lines = []
    size = 0
    while True:
        line = resp.readline(1024 * 1024 + 1)
        if not line:
            if lines:
                yield b"".join(lines) + bytes([10])
            return
        size += len(line)
        if size > 1024 * 1024:
            raise UpstreamError(502, message="upstream stream event too large")
        lines.append(line)
        if line.strip() == b"":
            yield b"".join(lines)
            lines, size = [], 0


def inspect_event(event):
    """Return (done, finished, has_data), raising on embedded upstream errors."""
    data = []
    for line in event.decode("utf-8").splitlines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
    if not data:
        return False, False, False
    text = chr(10).join(data)
    if text.strip() == "[DONE]":
        return True, True, True
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise UpstreamError(502, message="invalid upstream stream")
    raise_embedded(obj)
    choices = obj.get("choices", [])
    finished = isinstance(choices, list) and any(
        isinstance(c, dict) and c.get("finish_reason") is not None for c in choices
    )
    return False, finished, True


MAX_TOKENS = 2 ** 63 - 1


def extract_usage(obj):
    """Normalise a chat-completion `usage` block into integer token counts, or None.

    Non-finite (NaN/Infinity), negative or out-of-int64 values are dropped, so a
    malformed usage block can never fail an already-received completion.
    """
    if not isinstance(obj, dict):
        return None
    u = obj.get("usage")
    if not isinstance(u, dict):
        return None

    def num(v):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        if isinstance(v, float):
            if not math.isfinite(v):
                return None
            v = int(v)
        if v < 0 or v > MAX_TOKENS:
            return None
        return v

    prompt = num(u.get("prompt_tokens"))
    completion = num(u.get("completion_tokens"))
    total = num(u.get("total_tokens"))
    if prompt is None and completion is None and total is None:
        return None
    if total is None:
        total = min(MAX_TOKENS, (prompt or 0) + (completion or 0))
    cdetails = u.get("completion_tokens_details")
    pdetails = u.get("prompt_tokens_details")
    reasoning = num(cdetails.get("reasoning_tokens")) if isinstance(cdetails, dict) else None
    cached = num(pdetails.get("cached_tokens")) if isinstance(pdetails, dict) else None
    if reasoning is None:
        reasoning = num(u.get("reasoning_tokens"))
    if cached is None:
        cached = num(u.get("cached_tokens"))
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": total,
            "reasoning_tokens": reasoning, "cached_tokens": cached}


def safe_usage(obj):
    """Best-effort extract_usage for the response path: never raises."""
    try:
        return extract_usage(obj)
    except Exception:  # noqa: BLE001 - usage must never fail a delivered completion
        log.debug("usage extraction failed", exc_info=True)
        return None


def event_usage(event):
    """Usage from one SSE event (final stream chunk), or None. Never raises."""
    if b'"usage"' not in event:
        return None
    try:
        data = []
        for line in event.decode("utf-8").splitlines():
            if line.startswith("data:"):
                data.append(line[5:].lstrip())
        if not data:
            return None
        text = chr(10).join(data)
        if text.strip() == "[DONE]":
            return None
        return extract_usage(json.loads(text))
    except Exception:  # noqa: BLE001 - usage must never abort the stream
        log.debug("stream usage extraction failed", exc_info=True)
        return None


def task_hash(body):
    """Stable hash of a client request for repeated-call detection (ignores stream fields)."""
    probe = {k: v for k, v in body.items() if k not in ("stream", "stream_options")}
    encoded = json.dumps(probe, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:24]


NORMALISED_MARKER = "[megacook: tool result compacted"


def normalise_tool_result(content, opts):
    """Deterministic, idempotent tool-result compaction with optional field projection.

    Only JSON strings over compact_over_chars are touched: they are re-serialised
    compactly, optionally projected to keep_fields, and a note is appended. A result
    already normalised on an earlier turn is returned unchanged (byte-identical prefix).
    The appended note means the rewritten content is no longer strict JSON.
    """
    if not isinstance(content, str) or NORMALISED_MARKER in content:
        return content
    limit = opts.get("compact_over_chars", 4000)
    if len(content) <= limit:
        return content
    try:
        obj = json.loads(content.strip())
    except ValueError:
        return content
    if not isinstance(obj, (dict, list)):
        return content
    fields = opts.get("keep_fields") or []
    if fields:
        if isinstance(obj, dict):
            projected = {k: obj[k] for k in fields if k in obj}
            if projected:
                obj = projected
        elif obj and all(isinstance(x, dict) for x in obj):
            obj = [{k: x[k] for k in fields if k in x} for x in obj]
    compact = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    if len(compact) >= len(content):
        return content
    return f"{compact}\n{NORMALISED_MARKER} JSON {len(content)}->{len(compact)} chars]"


def normalise_messages(messages, opts):
    """Apply normalise_tool_result to role=tool messages; returns a new list only if changed."""
    out = None
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") != "tool":
            continue
        content = m.get("content")
        new = normalise_tool_result(content, opts)
        if new != content:
            if out is None:
                out = list(messages)
            out[i] = {**m, "content": new}
    return messages if out is None else out


UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def prefix_fingerprint(body):
    """Fingerprint the cacheable prefix: leading system/developer messages + tools."""
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    head = []
    for m in messages:
        if isinstance(m, dict) and m.get("role") in ("system", "developer"):
            head.append(m)
        else:
            break
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    raw = json.dumps({"system": head, "tools": tools}, ensure_ascii=False)
    canonical = json.dumps({"system": head, "tools": tools}, sort_keys=True,
                           ensure_ascii=False, separators=(",", ":"))
    text = json.dumps(head, ensure_ascii=False)
    volatile = []
    if TIMESTAMP_RE.search(text):
        volatile.append("system_timestamp")
    if UUID_RE.search(text):
        volatile.append("system_uuid")
    names = [(t.get("function", {}).get("name") if isinstance(t.get("function"), dict) else None)
             if isinstance(t, dict) else None for t in tools]
    return {"hash": hashlib.sha256(raw.encode()).hexdigest()[:24],
            "canonical": hashlib.sha256(canonical.encode()).hexdigest()[:24],
            "tool_names": names, "volatile": volatile}


def raise_embedded(obj):
    if obj.get("error"):
        err = obj["error"]
        code = err.get("code") if isinstance(err, dict) else None
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = 502
        if not 400 <= code <= 599:
            code = 502
        raise UpstreamError(code, message=f"upstream embedded error {code}")


class Stream:
    def __init__(self, resp, events, prefix, finish):
        self.resp = resp
        self.events = events
        self.prefix = prefix
        self.finish = finish
        self.closed = False
        self.usage = None

    def __iter__(self):
        done = self.done
        try:
            for event in self.prefix:
                yield event
            if not done:
                for event in self.events:
                    d, f, _ = inspect_event(event)
                    self.finished = self.finished or f
                    u = event_usage(event)
                    if u is not None:
                        self.usage = u
                    yield event
                    if d:
                        done = True
                        break
            if not done and not self.finished:
                raise UpstreamError(502, message="upstream stream ended prematurely")
        except (BrokenPipeError, ConnectionResetError):
            self.close()
            raise
        except GeneratorExit:
            self.close()
            raise
        except Exception as e:
            self.fail(e)
            raise
        else:
            self.finish(True, None, usage=self.usage)
            self.close()

    def fail(self, e):
        self.finish(False, e)
        self.close()

    def close(self):
        if not self.closed:
            self.closed = True
            self.resp.close()
            self.resp = None


class Router:
    def __init__(self, cfg, store, transport=None, env=None, rand=random.random):
        self.cfg = cfg
        self.store = store
        self.transport = transport or http_transport
        # Explicit env is used as-is; otherwise the environment is filled from
        # ~/.config/megacook/env for keys that are missing or empty.
        self.env = env_with_file(env) if env is None else env
        self.rand = rand

    def credentials(self, provider):
        return credentials(self.cfg, provider, self.env)

    def models(self):
        out = []
        for name, p in self.cfg["providers"].items():
            if not p.get("enabled", True):
                continue
            if not provider_allowed(name):
                continue  # hard free allowlist — never list or route anything else
            if not self.credentials(name)[0]:
                continue  # key not present in the environment/key file: skip this provider
            for m in p.get("models") or []:
                if m.get("enabled", True) and m.get("paid") is not True:
                    check_free(name, m)
                    out.append((name, m["id"]))
        return out

    def paid_model(self):
        """(provider, model) for the single allowlisted paid model, or None."""
        for name, p in self.cfg["providers"].items():
            if not p.get("enabled", True) or name != PAID_PROVIDER:
                continue
            for m in p.get("models") or []:
                if m.get("paid") is True and m.get("enabled", True):
                    return name, m
        return None

    def model_entry(self, provider, mid):
        for m in (self.cfg["providers"].get(provider) or {}).get("models") or []:
            if m.get("id") == mid:
                return m
        return None

    def resolve(self, requested):
        models = self.models()
        if requested == "auto":
            ranking = self.store.ranking(models)
            return [(r["provider"], r["id"]) for r in ranking]
        if isinstance(requested, str):
            pm = self.paid_model()
            if pm is not None:
                pp, m = pm
                if requested in (model_key(pp, m["id"]), m["id"]):
                    return [(pp, m["id"])]
            qualified = [(p, m) for p, m in models if model_key(p, m) == requested]
            if qualified:
                return qualified
            bare = [(p, m) for p, m in models if m == requested]
            if len(bare) == 1:
                return bare
            if len(bare) > 1:
                raise RequestError(400, "ambiguous model id; use provider/model-id", "model_not_allowed")
        raise RequestError(400, "model refused: not an explicitly configured free model", "model_not_allowed")

    def list_models(self):
        ids = ["auto"] + [model_key(p, m) for p, m in self.models()]
        return {"object": "list", "data": [
            {"id": x, "object": "model", "created": 0,
             "owned_by": "megacook" if x == "auto" else x.split("/", 1)[0]} for x in ids
        ]}

    def prepare(self, body, provider, mid, role=None):
        p = self.cfg["providers"][provider]
        m = next((m for m in p.get("models", []) if m["id"] == mid), None)
        if m is None or (m.get("paid") is not True and (provider, mid) not in self.models()):
            raise RequestError(400, "model refused", "model_not_allowed")
        if m.get("paid") is True:
            check_paid(provider, m)
        else:
            check_free(provider, m)
        payload = {k: v for k, v in body.items() if k in ALLOWED}
        payload["model"] = mid
        cap = m["max_output_tokens"]
        requested = [body[k] for k in ("max_tokens", "max_completion_tokens") if body.get(k) is not None]
        for v in requested:
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                raise RequestError(400, "token limits must be positive integers")
        output = min([cap] + requested)
        if m.get("paid") is True:
            paid_cap = (self.cfg.get("paid") or {}).get("max_output_tokens")
            if isinstance(paid_cap, int) and paid_cap > 0:
                output = min(output, paid_cap)
        role_cfg = (self.cfg.get("roles") or {}).get(role) if role else None
        if isinstance(role_cfg, dict):
            role_cap = role_cfg.get("max_output_tokens")
            if isinstance(role_cap, int) and role_cap > 0:
                output = min(output, role_cap)
            effort = role_cfg.get("reasoning_effort")
            if effort and "reasoning_effort" not in payload:
                payload["reasoning_effort"] = effort
        payload.pop("max_completion_tokens", None)
        payload["max_tokens"] = output
        opts = self.cfg.get("tool_results") or {}
        if opts.get("enabled") and isinstance(payload.get("messages"), list):
            payload["messages"] = normalise_messages(payload["messages"], opts)
        encoded = json.dumps(payload, ensure_ascii=False).encode()
        if m.get("max_request_bytes") and len(encoded) > m["max_request_bytes"]:
            return None
        neurons = 0
        if provider == "cloudflare":
            # Conservative text estimate: one input token per two UTF-8 bytes.
            input_estimate = math.ceil(len(encoded) / 2) + 64
            neurons = math.ceil(
                (input_estimate * m["input_neurons_per_million"]
                 + output * m["output_neurons_per_million"]) / 1_000_000
            )
        return payload, neurons

    def complete(self, body, task_id=None, role=None, session=None):
        if not isinstance(body, dict):
            raise RequestError(400, "request body must be a JSON object")
        requested = body.get("model", "auto")
        candidates = self.resolve(requested)
        if requested == "auto" and role:
            role_model = ((self.cfg.get("roles") or {}).get(role) or {}).get("model")
            if role_model:
                try:
                    preferred = self.resolve(role_model)
                except RequestError:
                    preferred = []
                if preferred:
                    candidates = preferred + [c for c in candidates if c not in preferred]
        pm = self.paid_model()
        if pm is not None:
            paid_key = (pm[0], pm[1]["id"])
            if paid_key in candidates:
                paid_roles = (self.cfg.get("paid") or {}).get("roles") or []
                if role not in paid_roles:
                    if requested != "auto":
                        raise RequestError(
                            403, f"paid model {model_key(*paid_key)} is limited to roles: "
                            + ", ".join(paid_roles), "paid_role_required")
                    candidates = [c for c in candidates if c != paid_key]
        if not isinstance(body.get("messages"), list) or not body["messages"]:
            raise RequestError(400, "messages must be a non-empty array")
        unknown = set(body) - ALLOWED - IGNORED
        if unknown:
            raise RequestError(400, "unsupported request fields: " + ", ".join(sorted(unknown)))
        if "stream" in body and not isinstance(body["stream"], bool):
            raise RequestError(400, "stream must be boolean")
        if body.get("n", 1) != 1:
            raise RequestError(400, "only n=1 is supported")
        tools = body.get("tools")
        if tools is not None:
            if not isinstance(tools, list) or any(
                not isinstance(t, dict) or t.get("type") != "function" for t in tools
            ):
                raise RequestError(400, "only client-side function tools are allowed")

        if (self.cfg.get("prefix_guard") or {}).get("enabled", True):
            scope = session or task_id
            if scope:  # unscoped requests have no conversation to compare against
                self._check_prefix(body, scope)

        limits = self.cfg.get("limits") or {}
        max_attempts = int(limits.get("max_attempts_per_task", 6))
        max_identical = int(limits.get("max_identical_requests_per_task", 3))
        req_hash = task_hash(body) if task_id else None
        if task_id:
            if self.store.task_identical(task_id, req_hash) >= max_identical:
                raise RequestError(429, f"task {task_id}: identical request repeated {max_identical} "
                                        "times; stopping to protect quota", "task_identical_loop")
            self.store.record_task_request(task_id, req_hash)

        streaming = body.get("stream", False)
        errors = []
        for provider, mid in candidates:
            if task_id and self.store.task_attempts(task_id) >= max_attempts:
                last = ("; last error: " + errors[-1]) if errors else ""
                raise RequestError(429, f"task {task_id}: attempt budget exhausted "
                                        f"({max_attempts} failed upstream attempts){last}",
                                   "task_attempt_limit")
            key, base = self.credentials(provider)
            if not key:
                continue
            prepared = self.prepare(body, provider, mid, role=role)
            if prepared is None:
                errors.append(f"{model_key(provider, mid)}: request too large")
                continue
            payload, neurons = prepared
            paid_price = None
            reservation = None
            me = self.model_entry(provider, mid)
            if me is not None and me.get("paid") is True:
                reservation = self._paid_reserve(provider, me, payload)
                paid_price = (float(me["input_usd_per_mtok"]), float(me["output_usd_per_mtok"]))
            if not self.store.consume(provider, mid, neurons):
                continue
            started = time.monotonic()
            resp = None
            try:
                headers = {
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream" if streaming else "application/json",
                    "User-Agent": "megacook/0.2.0",
                }
                resp = self.transport(provider, base + "/chat/completions", payload, headers,
                                      self.cfg["server"]["timeout_seconds"])
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise UpstreamError(status, header(resp, "Retry-After"))

                record_state = {"done": False}

                def finish(success, error, provider=provider, mid=mid, started=started,
                           record_state=record_state, usage=None,
                           task_id=task_id, role=role):
                    if record_state["done"]:
                        return
                    record_state["done"] = True
                    latency = time.monotonic() - started
                    if success:
                        self.store.record(provider, mid, True, latency, usage=usage,
                                          task_id=task_id, role=role)
                        if paid_price is not None:
                            u = usage if isinstance(usage, dict) else {}
                            if u.get("prompt_tokens") is not None or u.get("completion_tokens") is not None:
                                usd = ((u.get("prompt_tokens") or 0) * paid_price[0]
                                       + (u.get("completion_tokens") or 0) * paid_price[1]) / 1_000_000
                            else:
                                usd = reservation or 0.0
                            self.store.add_paid_spend(provider, mid, usd,
                                                      u.get("prompt_tokens"), u.get("completion_tokens"))
                    else:
                        self._failure(provider, mid, latency, error, task_id=task_id, role=role)

                if not streaming:
                    raw = resp.read(16 * 1024 * 1024 + 1)
                    if len(raw) > 16 * 1024 * 1024:
                        raise UpstreamError(502, message="upstream response too large")
                    obj = json.loads(raw)
                    if not isinstance(obj, dict):
                        raise UpstreamError(502, message="invalid upstream response")
                    raise_embedded(obj)
                    if not isinstance(obj.get("choices"), list) or not obj["choices"]:
                        raise UpstreamError(502, message="upstream response has no choices")
                    finish(True, None, usage=safe_usage(obj))
                    resp.close()
                    return model_key(provider, mid), obj

                if "text/event-stream" not in (header(resp, "Content-Type") or "").lower():
                    raise UpstreamError(502, message="upstream did not return an event stream")
                events = sse_events(resp)
                prefix = []
                done = finished = False
                prefix_usage = None
                for event in events:
                    prefix.append(event)
                    done, finished, has_data = inspect_event(event)
                    u = event_usage(event)
                    if u is not None:
                        prefix_usage = u
                    if has_data:
                        break
                    if len(prefix) > 100:
                        raise UpstreamError(502, message="upstream stream had no data")
                else:
                    raise UpstreamError(502, message="empty upstream stream")
                stream = Stream(resp, events, prefix, finish)
                stream.finished = finished
                stream.done = done
                stream.usage = prefix_usage
                return model_key(provider, mid), stream
            except RequestError:
                if resp is not None:
                    resp.close()
                raise
            except Exception as e:
                if resp is not None:
                    resp.close()
                latency = time.monotonic() - started
                errors.append(f"{model_key(provider, mid)}: {self._failure(provider, mid, latency, e, task_id=task_id, role=role)}")

        status = 503
        message = "no free model is currently available (missing credentials, quota, cooldown, or upstream failure)"
        if errors:
            message += "; " + "; ".join(errors)
        raise RequestError(status, message, "no_free_model_available")

    def _paid_reserve(self, provider, model, payload):
        """Fail-closed paid cap check; returns the worst-case USD this call can cost.

        The spend recorded for the call is actual usage when the response carries
        it, otherwise this worst-case figure. Either way it never exceeds the
        reservation, so recorded spend cannot cross a cap.
        """
        cfg_paid = self.cfg.get("paid")
        if not isinstance(cfg_paid, dict):
            raise RequestError(503, "paid route has no [paid] budget; refusing", "paid_cap_reached")
        daily = float(cfg_paid["daily_usd"])
        lifetime = float(cfg_paid["lifetime_usd"])
        now = self.store.clock()
        day_start, _ = day_window(now, "UTC", "00:00")
        spent_day = self.store.paid_spent_since(day_start)
        spent_all = self.store.paid_spent_total()
        if spent_day >= daily:
            raise RequestError(402, f"paid daily cap reached (${spent_day:.4f} of ${daily:.2f})",
                               "paid_cap_reached")
        if spent_all >= lifetime:
            raise RequestError(402, f"paid lifetime cap reached (${spent_all:.4f} of ${lifetime:.2f})",
                               "paid_cap_reached")
        # Conservative token upper bound: one token per UTF-8 byte of the payload,
        # plus the full max_tokens for the completion.
        prompt_tokens_ub = len(json.dumps(payload, ensure_ascii=False).encode())
        max_out = int(payload.get("max_tokens") or model.get("max_output_tokens") or 0)
        worst = (prompt_tokens_ub * float(model["input_usd_per_mtok"])
                 + max_out * float(model["output_usd_per_mtok"])) / 1_000_000
        if spent_day + worst > daily:
            raise RequestError(
                402, f"paid daily cap would be exceeded: spent ${spent_day:.4f}, worst-case call "
                     f"${worst:.4f}, cap ${daily:.2f}", "paid_cap_reached")
        if spent_all + worst > lifetime:
            raise RequestError(
                402, f"paid lifetime cap would be exceeded: spent ${spent_all:.4f}, worst-case call "
                     f"${worst:.4f}, cap ${lifetime:.2f}", "paid_cap_reached")
        return worst

    def _check_prefix(self, body, scope):
        """Report-only stable-prefix guard: log when system+tools prefix changes per scope."""
        cur = prefix_fingerprint(body)
        key = f"prefix:{scope}"
        prev_raw = self.store.get_state(key)
        if prev_raw:
            try:
                prev = json.loads(prev_raw)
            except ValueError:
                prev = None
            if isinstance(prev, dict) and prev.get("hash") != cur["hash"]:
                reasons = []
                if prev.get("canonical") != cur["canonical"]:
                    if prev.get("tool_names") != cur["tool_names"]:
                        same = sorted(prev.get("tool_names") or []) == sorted(cur["tool_names"])
                        reasons.append("tool_order_change" if same else "tools_changed")
                    else:
                        reasons.append("system_changed")
                    reasons.extend(cur["volatile"])
                else:
                    reasons.append("whitespace_or_key_order")
                if not reasons:
                    reasons = ["prefix_changed"]
                self.store.record_prefix_change(scope, reasons)
                log.info("prefix change scope=%s reasons=%s", scope, ",".join(reasons))
        self.store.set_state(key, json.dumps({"hash": cur["hash"], "canonical": cur["canonical"],
                                              "tool_names": cur["tool_names"]}))

    def _failure(self, provider, mid, latency, error, task_id=None, role=None):
        if isinstance(error, UpstreamError):
            status = error.status
            message = str(error)
            retry = error.retry_after
        elif isinstance(error, (json.JSONDecodeError, UnicodeDecodeError)):
            status, message, retry = 502, "invalid upstream response", None
        else:
            status, message, retry = 0, f"upstream connection error ({type(error).__name__})", None
        self.store.record(provider, mid, False, latency, message, task_id=task_id, role=role)
        target = provider
        minimum = 0
        if status == 429:
            # Rate limits are per model on free tiers: cool just this model and
            # let the loop rotate to the next free one.
            target = model_key(provider, mid)
            self.store.record_rate_limit(provider, mid, retry)
        elif status in (401, 402, 403):
            minimum = self.cfg["server"]["backoff_max_seconds"]
        elif status in (400, 404, 409, 413, 422):
            # Request/model-specific rejection: don't cool other models on this provider.
            target = model_key(provider, mid)
            if status in (400, 413, 422):
                log.warning("%s failed: %s", model_key(provider, mid), message)
                return message
        delay = self.store.cool(target, retry, self.rand(), minimum)
        log.warning("%s failed: %s; %s cooling for %.1fs", model_key(provider, mid), message, target, delay)
        return message

    def stats(self):
        ranking = self.store.ranking(self.models())
        for r in ranking:
            configured = bool(self.credentials(r["provider"])[0])
            status = self.store.status(r["provider"], r["id"])
            r.update(configured=configured, available=configured and status["available"],
                     cooling_until=status["cooling_until"])
        auto = self.store.get_state("autoscaler")
        paid_info = None
        pcfg = self.cfg.get("paid")
        if isinstance(pcfg, dict):
            pm = self.paid_model()
            day_start, _ = day_window(self.store.clock(), "UTC", "00:00")
            paid_info = {
                "model": model_key(pm[0], pm[1]["id"]) if pm else None,
                "daily_usd": pcfg.get("daily_usd"),
                "lifetime_usd": pcfg.get("lifetime_usd"),
                "spent_today_usd": round(self.store.paid_spent_since(day_start), 6),
                "spent_lifetime_usd": round(self.store.paid_spent_total(), 6),
                "roles": pcfg.get("roles"),
            }
        return {
            "free_only": True,
            "paid": paid_info,
            "models": ranking,
            "providers": self.store.quota_snapshot(),
            "autoscaler": json.loads(auto) if auto else None,
            "usage": self.store.usage_summary(),
            "tasks": self.store.task_summary(),
            "rate_limits": self.store.rate_limit_summary(),
            "prefix": self.store.prefix_summary(),
            "jarvis": jarvis_zc.snapshot(),
        }

    def status_report(self):
        """Compact read-only summary for dashboards (no credentials, no prompts)."""
        now = self.store.clock()
        snap = self.store.quota_snapshot()
        rl = self.store.rate_limit_summary()
        ranking = self.store.ranking(self.models())
        for row in ranking:
            row["configured"] = bool(self.credentials(row["provider"])[0])
            st = self.store.status(row["provider"], row["id"])
            row["available"] = row["configured"] and st["available"]
            row["cooling_until"] = st["cooling_until"]
        auto_raw = self.store.get_state("autoscaler")
        try:
            auto = json.loads(auto_raw) if auto_raw else None
        except ValueError:
            auto = {"status": "unreadable"}
        cooldowns = {}
        providers = {}
        for name, p in self.cfg["providers"].items():
            if not p.get("enabled", True):
                providers[name] = {"enabled": False}
                continue
            buckets = snap.get(name, {}).get("buckets", {})
            cools = snap.get(name, {}).get("cooldowns", {})
            cooldowns.update({k: v["until"] for k, v in cools.items()})
            mine = [k for k in rl["by_model"] if k.startswith(name + "/")]
            providers[name] = {
                "enabled": True,
                "configured": bool(self.credentials(name)[0]),
                "models": [model_key(pp, mid) for pp, mid in self.models() if pp == name],
                "buckets": buckets,
                "rate_limits_today": sum(rl["by_model"][k]["today"] for k in mine),
                "last_rate_limited_at": max((rl["by_model"][k]["last_at"] for k in mine),
                                            default=None),
            }
        workers = {
            "current": auto.get("current_workers") if auto else None,
            "target": auto.get("target_workers") if auto else None,
            "queue_depth": auto.get("queue_depth") if auto else None,
            "dry_run": auto.get("dry_run") if auto else None,
            "status": auto.get("status") if auto else "autoscaler_not_ticked",
            "last_tick": auto.get("timestamp") if auto else None,
        }
        pm = self.paid_model()
        paid = None
        if pm:
            pcfg = self.cfg.get("paid") or {}
            day_start, _ = day_window(now, "UTC", "00:00")
            paid = {
                "model": model_key(pm[0], pm[1]["id"]),
                "daily_usd": pcfg.get("daily_usd"),
                "lifetime_usd": pcfg.get("lifetime_usd"),
                "spent_today_usd": round(self.store.paid_spent_since(day_start), 6),
                "spent_lifetime_usd": round(self.store.paid_spent_total(), 6),
                "roles": pcfg.get("roles"),
            }
        return {
            "object": "megacook.status",
            "time": now,
            "free_only": True,
            "providers": providers,
            "models": ranking,
            "workers": workers,
            "queue_depth": workers["queue_depth"],
            "cooldowns": cooldowns,
            "rate_limits": rl,
            "last_errors": self.store.last_errors(20),
            "paid": paid,
        }


def credentials(cfg, provider, env=None):
    env = os.environ if env is None else env
    p = cfg["providers"][provider]
    key = env.get(p["api_key_env"], "").strip()
    base = p["base_url"]
    if provider == "cloudflare":
        account = env.get(p["account_id_env"], "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", account):
            return "", base
        base = base.replace("{account_id}", account)
    if not key or chr(13) in key or chr(10) in key:
        return "", base
    return key, base


def remaining_capacity(cfg, store, env=None):
    """Estimate remaining daily requests, counting shared provider pools only once."""
    snap = store.quota_snapshot()
    now = store.clock()
    pools = []
    a = cfg["autoscaler"]
    for provider, p in cfg["providers"].items():
        if not p.get("enabled", True) or not credentials(cfg, provider, env)[0]:
            continue
        bs = snap[provider]["buckets"]
        shared = bs[f"provider:{provider}"]
        per_model = sum(bs[f"model:{model_key(provider, m['id'])}"]["daily_remaining"]
                        for m in p.get("models", []) if m.get("enabled", True))
        remaining = min(shared["daily_remaining"], per_model)
        if f"neurons:{provider}" in bs:
            # Estimate a typical Cloudflare request at 150 Neurons.
            remaining = min(remaining, math.floor(bs[f"neurons:{provider}"]["daily_remaining"] / 150))
        factor = 1.0
        if a["pacing_minutes"] > 0:
            seconds_left = max(60.0, shared["next_daily_reset"] - now)
            factor = min(1.0, a["pacing_minutes"] * 60.0 / seconds_left)
        pools.append({"provider": provider, "remaining": int(remaining), "pacing_factor": factor})
    return pools
