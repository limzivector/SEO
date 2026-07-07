"""2026-06-16 — live progress streaming (Alex: "lethal / like talking to you").

A turn used to be silent typing-dots for 20-30s. Now the brain's tool activity is
shown live in one edited Telegram message ("⚙️ grading AZO… checking macro…"), like
watching Claude Code call tools. We stream PROGRESS (tool activity), never
unverified answer text -- on a money agent no wrong grade flashes before the guard
clears it. Fail-open throughout.
"""
from __future__ import annotations
import os
import sys
import json
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


def _msg(name, inp):
    return json.dumps({"type": "assistant",
                       "message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}})


def _capture(monkeypatch):
    edits = []
    monkeypatch.setattr(T, "_tg",
                        lambda token, method, **p: (edits.append((method, p.get("text", "")))
                                                    or {"result": {"message_id": 1}}))
    return edits


def test_streams_tool_activity_with_labels(monkeypatch):
    edits = _capture(monkeypatch)
    on_line = T._progress_streamer("tok", 1, 1)
    on_line(_msg("mcp__ironmind__compounder_score", {"ticker": "AZO"}))
    time.sleep(1.7)   # clear the edit-rate throttle
    on_line(_msg("mcp__ironmind__macro_snapshot", {}))
    texts = [t for m, t in edits if m == "editMessageText"]
    assert any("grading AZO" in t for t in texts)
    assert any("macro" in t for t in texts)


def test_ignores_non_tool_output(monkeypatch):
    edits = _capture(monkeypatch)
    on_line = T._progress_streamer("tok", 1, 1)
    on_line(json.dumps({"type": "assistant",
                        "message": {"content": [{"type": "text", "text": "thinking"}]}}))
    on_line("not json at all")
    on_line(json.dumps({"type": "result", "result": "done"}))
    assert [t for m, t in edits if m == "editMessageText"] == []   # nothing streamed


def test_throttle_coalesces_rapid_calls(monkeypatch):
    edits = _capture(monkeypatch)
    on_line = T._progress_streamer("tok", 1, 1)
    # three tool calls within the throttle window -> at most one edit
    on_line(_msg("mcp__ironmind__compounder_score", {"ticker": "A"}))
    on_line(_msg("mcp__ironmind__compounder_score", {"ticker": "B"}))
    on_line(_msg("mcp__ironmind__compounder_score", {"ticker": "C"}))
    assert len([t for m, t in edits if m == "editMessageText"]) <= 1


def test_streamer_never_raises_on_bad_tg(monkeypatch):
    # a Telegram edit failure must be invisible (fail-open)
    def _boom(*a, **k):
        raise RuntimeError("429 too many requests")
    monkeypatch.setattr(T, "_tg", _boom)
    on_line = T._progress_streamer("tok", 1, 1)
    on_line(_msg("mcp__ironmind__compounder_score", {"ticker": "AZO"}))   # must not raise


def test_flag_present():
    assert isinstance(T.STREAM_PROGRESS, bool)


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
