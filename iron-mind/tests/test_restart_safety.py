"""2026-06-18 — restart-safety: never orphan an in-flight turn (the lockout fix).

A process restart (deploy/crash) used to kill an in-flight brain turn and leave the
operator staring at a dead 'thinking' indicator forever. Now each turn is marked
in-flight on disk; on boot, markers left by the killed process trigger a one-time
'I was restarted, re-send it' notice. Pins: mark/clear, boot recovery notifies the
right chat, the file is cleared so it never double-notifies, and a completed turn
leaves no marker.
"""
from __future__ import annotations
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(T, "_INFLIGHT_PATH", str(tmp_path / "inflight.json"))


def test_mark_then_clear_leaves_nothing(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    T._inflight_mark("iron_mind", 123, "pressure-test the rotation")
    assert "iron_mind:123" in T._inflight_load()
    T._inflight_clear("iron_mind", 123)
    assert T._inflight_load() == {}


def test_recover_notifies_only_interrupted(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    T._inflight_mark("iron_mind", 123, "the rotation review")
    T._inflight_mark("ops", 456, "draft invoice")
    T._inflight_clear("ops", 456)  # ops turn finished cleanly -> no marker
    sent = []
    monkeypatch.setattr(T, "BOTS", {"iron_mind": {"token": "tok", "label": "Iron Mind"}})
    monkeypatch.setattr(T, "send", lambda token, chat_id, text: sent.append((chat_id, text)))
    T.recover_interrupted_turns()
    assert len(sent) == 1 and sent[0][0] == 123
    assert "restart" in sent[0][1].lower()
    # marker file cleared after recovery
    assert T._inflight_load() == {}


def test_recover_never_double_notifies(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    T._inflight_mark("iron_mind", 123, "x")
    sent = []
    monkeypatch.setattr(T, "BOTS", {"iron_mind": {"token": "tok", "label": "Iron Mind"}})
    monkeypatch.setattr(T, "send", lambda *a: sent.append(a))
    T.recover_interrupted_turns()
    T.recover_interrupted_turns()  # second boot must be a no-op
    assert len(sent) == 1


def test_recover_empty_is_noop(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    sent = []
    monkeypatch.setattr(T, "send", lambda *a: sent.append(a))
    T.recover_interrupted_turns()
    assert sent == []


def test_recover_survives_unknown_bot(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    T._inflight_mark("ghost_bot", 999, "x")  # bot no longer in BOTS
    monkeypatch.setattr(T, "BOTS", {"iron_mind": {"token": "t", "label": "IM"}})
    monkeypatch.setattr(T, "send", lambda *a: None)
    T.recover_interrupted_turns()  # must not raise
    assert T._inflight_load() == {}


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
