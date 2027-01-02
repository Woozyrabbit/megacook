"""Screenshot-path hardening for vibe visual_review.

A SEE report is data, not trust: its screenshot paths must never let the
reviewer read (and base64-send to a model) an arbitrary local file.  Only
regular, single-link, size-capped, structurally real PNGs opened no-follow
may be loaded; anything else is refused and the review falls back to
structure-only evidence.
"""
from __future__ import annotations

import base64
import json
import os
import struct
import zlib

import pytest

from megacook.vibe import visual_review as vr

SECRET = b"SECRET-MARKER-visual-review-screenshot-paths"
VISION_TARGET = {"name": "stub-vision", "via": "stub",
                 "url": "http://127.0.0.1:9/v1/chat/completions", "model": "vm"}
TEXT_TARGET = {"name": "stub-text", "via": "stub",
               "url": "http://127.0.0.1:9/v1/chat/completions", "model": "tm"}


def _chunk(kind: bytes, body: bytes) -> bytes:
    return (struct.pack(">I", len(body)) + kind + body
            + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))


def _valid_png(pad: int = 0) -> bytes:
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if pad:
        parts.append(_chunk(b"tEXt", b"pad\x00" + b"x" * pad))
    parts.append(_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\x00")))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def _report(shots):
    return {"url": "http://127.0.0.1:8000/", "viewports": {},
            "screenshots": shots, "flow": {}, "console_errors": [],
            "page_errors": [], "failed_requests": [], "structure": {},
            "issues": [], "deterministic_verdict": "PASS"}


def _payload_text(images) -> str:
    return json.dumps(vr.build_messages(_report({}), "A1 heading", images))


def _assert_secret_absent(images):
    payload = _payload_text(images)
    assert SECRET.decode() not in payload
    assert base64.b64encode(SECRET).decode() not in payload
    # The whole secret file, however it was framed, must not ride along.
    for _label, b64 in images:
        assert SECRET not in base64.b64decode(b64)


def test_legit_valid_png_still_loads(tmp_path):
    png = _valid_png()
    shot = tmp_path / "desktop.png"
    shot.write_bytes(png)
    images = vr._load_images(_report({"desktop": str(shot)}))
    assert images == [("desktop (desktop.png)",
                       base64.b64encode(png).decode("ascii"))]
    assert base64.b64encode(png).decode() in _payload_text(images)


def test_symlink_to_secret_file_is_refused(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(SECRET)
    shot = tmp_path / "desktop.png"
    shot.symlink_to(secret)
    images = vr._load_images(_report({"desktop": str(shot)}))
    assert images == []
    _assert_secret_absent(images)


def test_symlink_to_legit_png_is_refused(tmp_path):
    real = tmp_path / "real.png"
    real.write_bytes(_valid_png())
    shot = tmp_path / "desktop.png"
    shot.symlink_to(real)
    assert vr._load_images(_report({"desktop": str(shot)})) == []


def test_non_png_secret_file_is_refused(tmp_path):
    shot = tmp_path / "desktop.png"
    shot.write_bytes(SECRET)
    images = vr._load_images(_report({"desktop": str(shot)}))
    assert images == []
    _assert_secret_absent(images)


def test_png_magic_with_trailing_secret_is_refused(tmp_path):
    shot = tmp_path / "desktop.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + SECRET)
    images = vr._load_images(_report({"desktop": str(shot)}))
    assert images == []
    _assert_secret_absent(images)


def test_valid_png_with_trailing_secret_is_refused(tmp_path):
    shot = tmp_path / "desktop.png"
    shot.write_bytes(_valid_png() + SECRET)
    images = vr._load_images(_report({"desktop": str(shot)}))
    assert images == []
    _assert_secret_absent(images)


def test_hardlinked_png_is_refused(tmp_path):
    real = tmp_path / "real.png"
    real.write_bytes(_valid_png())
    shot = tmp_path / "desktop.png"
    os.link(real, shot)
    assert vr._load_images(_report({"desktop": str(shot)})) == []


def test_oversized_valid_png_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(vr, "MAX_SCREENSHOT_BYTES", 1024, raising=False)
    shot = tmp_path / "desktop.png"
    shot.write_bytes(_valid_png(pad=4096))
    assert shot.stat().st_size > 1024
    assert vr._load_images(_report({"desktop": str(shot)})) == []


def test_directory_screenshot_path_is_refused(tmp_path):
    shot = tmp_path / "desktop.png"
    shot.mkdir()
    assert vr._load_images(_report({"desktop": str(shot)})) == []


def test_secret_screenshot_never_reaches_model_payload(tmp_path, monkeypatch):
    secret = tmp_path / "secret.txt"
    secret.write_bytes(SECRET)
    shot = tmp_path / "desktop.png"
    shot.symlink_to(secret)
    captured = []
    reply = {"verdict": "UNVERIFIED",
             "checks": [{"id": "A1", "check": "h", "verdict": "unknown",
                         "where": "n/a", "evidence": "requires vision"}],
             "issues": []}

    def fake_post(target, messages, timeout, max_tokens):
        captured.append((target["name"], json.dumps(messages)))
        return json.dumps(reply), target["model"]

    monkeypatch.setattr(vr, "_post_chat", fake_post)
    result = vr.review(_report({"desktop": str(shot)}), "A1 heading",
                       vision_targets=[VISION_TARGET],
                       text_targets=[TEXT_TARGET])
    # Refused screenshot => no vision call, structure fallback, no secret.
    assert [name for name, _ in captured] == ["stub-text"]
    assert result["mode"] == "structure" and result["vision"] is False
    for _name, payload in captured:
        assert SECRET.decode() not in payload
        assert base64.b64encode(SECRET).decode() not in payload


def test_exactly_at_cap_valid_png_still_loads(tmp_path, monkeypatch):
    png = _valid_png(pad=512)
    monkeypatch.setattr(vr, "MAX_SCREENSHOT_BYTES", len(png), raising=False)
    shot = tmp_path / "desktop.png"
    shot.write_bytes(png)
    assert len(vr._load_images(_report({"desktop": str(shot)}))) == 1


def test_mixed_valid_and_symlinked_shots_load_only_valid(tmp_path):
    good = tmp_path / "desktop.png"
    good.write_bytes(_valid_png())
    secret = tmp_path / "secret.txt"
    secret.write_bytes(SECRET)
    bad = tmp_path / "mobile.png"
    bad.symlink_to(secret)
    images = vr._load_images(_report({"desktop": str(good),
                                      "mobile": str(bad)}))
    assert [label for label, _ in images] == ["desktop (desktop.png)"]
    _assert_secret_absent(images)


def test_fifo_screenshot_path_is_refused(tmp_path):
    shot = tmp_path / "desktop.png"
    os.mkfifo(shot)
    assert vr._load_images(_report({"desktop": str(shot)})) == []


@pytest.mark.parametrize("bad", [123, None, ["desktop.png"], {"p": "x"},
                                 "desktop\x00.png"])
def test_non_string_screenshot_path_is_refused(bad):
    assert vr._load_images(_report({"desktop": bad})) == []


def test_non_dict_screenshots_is_refused():
    assert vr._load_images({"screenshots": ["desktop.png"]}) == []


@pytest.mark.parametrize("key", ["desktop", "mobile", "desktop_after",
                                 "mobile_after"])
def test_every_screenshot_slot_is_checked(tmp_path, key):
    shot = tmp_path / f"{key}.png"
    shot.write_bytes(SECRET)
    images = vr._load_images(_report({key: str(shot)}))
    assert images == []
    _assert_secret_absent(images)
