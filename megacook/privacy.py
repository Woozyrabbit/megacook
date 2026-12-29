from __future__ import annotations

import os
import re
from pathlib import Path

from .sendguard import kill_switch_active

PRIVATE_VALUES = {"private", "1", "true", "yes"}


def header_map(headers) -> dict:
    if not headers:
        return {}
    if hasattr(headers, "items"):
        return {str(k).lower(): v for k, v in headers.items()}
    return {}


def load_denylist(cfg) -> list[str]:
    sec = cfg.get("security") or {}
    terms = []
    for item in sec.get("redact_denylist") or []:
        if isinstance(item, str) and item:
            terms.append(item)
    path = sec.get("redact_denylist_file") or ""
    if path:
        p = Path(path).expanduser()
        if p.is_file():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    terms.append(line)
    # Longest first so overlapping terms redact completely.
    return sorted(set(terms), key=lambda s: (-len(s), s))


def message_texts(messages) -> list[str]:
    texts = []
    if not isinstance(messages, list):
        return texts
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif isinstance(part, str):
                    texts.append(part)
    return texts


def tagged_private(body, headers) -> bool:
    h = header_map(headers)
    trust = str(h.get("x-megacook-trust") or "").strip().lower()
    private = str(h.get("x-megacook-private") or "").strip().lower()
    if trust == "private" or private in PRIVATE_VALUES:
        return True
    meta = body.get("metadata") if isinstance(body, dict) else None
    if isinstance(meta, dict):
        trust = str(meta.get("trust") or meta.get("classification") or "").strip().lower()
        if trust == "private" or meta.get("private") is True:
            return True
    return False


def content_private(body, cfg) -> bool:
    sec = cfg.get("security") or {}
    texts = message_texts(body.get("messages") if isinstance(body, dict) else None)
    blob = "\n".join(texts)
    lowered = blob.lower()
    for term in load_denylist(cfg):
        if term.lower() in lowered:
            return True
    for marker in sec.get("private_markers") or []:
        if isinstance(marker, str) and marker and marker.lower() in lowered:
            return True
    for pattern in sec.get("private_patterns") or []:
        if isinstance(pattern, str) and pattern and re.search(pattern, blob, re.I):
            return True
    return False


def classify_trust(body, headers, cfg) -> str:
    if tagged_private(body, headers) or content_private(body, cfg):
        return "private"
    return "public"


def agent_identity(body, headers) -> str:
    h = header_map(headers)
    value = h.get("x-megacook-agent")
    if isinstance(value, str) and value.strip():
        return value.strip()
    meta = body.get("metadata") if isinstance(body, dict) else None
    if isinstance(meta, dict):
        agent = meta.get("agent") or meta.get("agent_id")
        if isinstance(agent, str) and agent.strip():
            return agent.strip()
    return "anonymous"


def redact_text(text: str, terms: list[str]) -> str:
    if not isinstance(text, str) or not terms:
        return text
    out = text
    for term in terms:
        if not term:
            continue
        # Case-insensitive replace without importing re for each term.
        lower = out.lower()
        needle = term.lower()
        start = 0
        pieces = []
        while True:
            i = lower.find(needle, start)
            if i < 0:
                pieces.append(out[start:])
                break
            pieces.append(out[start:i])
            pieces.append("[REDACTED]")
            start = i + len(term)
            lower = out.lower()
        out = "".join(pieces)
    return out


def redact_patterns(text: str, patterns) -> str:
    if not isinstance(text, str):
        return text
    out = text
    for pattern in patterns or []:
        if isinstance(pattern, str) and pattern:
            out = re.sub(pattern, "[REDACTED]", out, flags=re.I)
    return out


def redact_messages(messages, terms, patterns=None):
    if (not terms and not patterns) or not isinstance(messages, list):
        return messages
    terms = terms or []
    out = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        item = dict(msg)
        content = item.get("content")
        if isinstance(content, str):
            item["content"] = redact_patterns(redact_text(content, terms), patterns)
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict):
                    p = dict(part)
                    if isinstance(p.get("text"), str):
                        p["text"] = redact_patterns(redact_text(p["text"], terms), patterns)
                    parts.append(p)
                elif isinstance(part, str):
                    parts.append(redact_patterns(redact_text(part, terms), patterns))
                else:
                    parts.append(part)
            item["content"] = parts
        out.append(item)
    return out


def kill_switch_on(cfg) -> bool:
    path = (cfg.get("security") or {}).get("kill_switch_path")
    env_flag = os.environ.get("MEGACOOK_KILL_SWITCH", "").strip().lower()
    if env_flag in PRIVATE_VALUES:
        return True
    return kill_switch_active(path)
