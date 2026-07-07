"""2026-07-04 — doctrine into the CACHED system-prompt slot (the speed 'make them whole' pass).

The ~26k-token stable doctrine used to be re-baked into every per-turn stdin message and
re-prefilled UNCACHED on every reply. It now goes to a content-hashed file passed via
--append-system-prompt-file. These pin the helper: it writes the doctrine, is idempotent /
content-addressed, and FAILS SAFE to None (caller then bakes doctrine into stdin as before)
so the brain can never lose its instructions to a file hiccup.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG


def test_writes_doctrine_and_returns_path(tmp_path, monkeypatch):
    monkeypatch.setattr(TG.tempfile, "gettempdir", lambda: str(tmp_path))
    p = TG._doctrine_sysfile({"label": "Iron Mind", "system": "YOU ARE THE BRAIN. Never fabricate."})
    assert p and os.path.exists(p)
    assert open(p, encoding="utf-8").read() == "YOU ARE THE BRAIN. Never fabricate."


def test_content_addressed_and_idempotent(tmp_path, monkeypatch):
    monkeypatch.setattr(TG.tempfile, "gettempdir", lambda: str(tmp_path))
    cfg = {"label": "Iron Mind", "system": "doctrine v1"}
    p1 = TG._doctrine_sysfile(cfg)
    p2 = TG._doctrine_sysfile(cfg)                      # same content -> same path, reused
    assert p1 == p2
    # different doctrine -> different file (cache key changes, no stale reuse)
    p3 = TG._doctrine_sysfile({"label": "Iron Mind", "system": "doctrine v2 CHANGED"})
    assert p3 != p1


def test_per_bot_separation(tmp_path, monkeypatch):
    monkeypatch.setattr(TG.tempfile, "gettempdir", lambda: str(tmp_path))
    a = TG._doctrine_sysfile({"label": "Iron Mind", "system": "same text"})
    b = TG._doctrine_sysfile({"label": "Operations", "system": "same text"})
    assert a != b and "Iron_Mind" in os.path.basename(a) and "Operations" in os.path.basename(b)


def test_empty_or_missing_system_returns_none(tmp_path, monkeypatch):
    monkeypatch.setattr(TG.tempfile, "gettempdir", lambda: str(tmp_path))
    assert TG._doctrine_sysfile({"label": "x", "system": ""}) is None
    assert TG._doctrine_sysfile({"label": "x", "system": "   "}) is None
    assert TG._doctrine_sysfile({"label": "x"}) is None
    assert TG._doctrine_sysfile("not-a-dict") is None
    assert TG._doctrine_sysfile(None) is None


def test_fails_safe_to_none_on_write_error(tmp_path, monkeypatch):
    # If the temp dir is unwritable, the helper must return None (never raise) so the caller
    # falls back to the stdin-baked doctrine.
    monkeypatch.setattr(TG.tempfile, "gettempdir", lambda: os.path.join(str(tmp_path), "nope", "missing"))
    def _boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(TG.os, "replace", _boom)
    assert TG._doctrine_sysfile({"label": "x", "system": "real doctrine"}) is None
