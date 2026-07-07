"""2026-06-17 -- a price quoted from memory must RETRY (force a live quote), not punt.

The tax-harvest turn drafted an answer quoting a price with no price tool -> the
guard punted 'ask again' and Alex had to say 'fix yourself'. _retry_price_from_memory
re-runs once forcing a live price tool so a price/tax question never bounces.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


def test_no_price_assertion_is_noop(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(T, "claude_mcp", lambda *a, **k: called.__setitem__("n", called["n"] + 1) or "x")
    r, tc = T._retry_price_from_memory({"label": "x"}, "hi", [], "your book is concentrated in AI", [])
    assert called["n"] == 0 and r == "your book is concentrated in AI"


def test_price_with_tool_already_is_noop(monkeypatch):
    called = {"n": 0}
    monkeypatch.setattr(T, "claude_mcp", lambda *a, **k: called.__setitem__("n", called["n"] + 1) or "x")
    gp = [{"name": "mcp__ironmind__get_portfolio", "result": "{}"}]
    r, tc = T._retry_price_from_memory({"label": "x"}, "q", [], "NVDA is trading at $207 now", gp)
    assert called["n"] == 0   # already price-backed -> no retry


def test_price_from_memory_retries_and_ships_live(monkeypatch):
    # draft quotes a price, NO price tool -> must retry; retry calls a price tool -> ship it
    def _fake_mcp(cfg, directive, hist, tool_calls_out=None, **k):
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "mcp__ironmind__get_portfolio", "result": "{}"})
        return "Live: NVDA $207.17 this turn."
    monkeypatch.setattr(T, "claude_mcp", _fake_mcp)
    r, tc = T._retry_price_from_memory({"label": "x"}, "price of NVDA?", [],
                                       "NVDA is around $207", [])
    assert "this turn" in r and any("get_portfolio" in c["name"] for c in tc)


def test_retry_without_price_tool_keeps_original(monkeypatch):
    # retry still calls no price tool -> keep original so the guard fires (fail-safe)
    monkeypatch.setattr(T, "claude_mcp",
                        lambda cfg, d, h, tool_calls_out=None, **k: "still no quote")
    orig = "NVDA is around $207"
    r, tc = T._retry_price_from_memory({"label": "x"}, "q", [], orig, [])
    assert r == orig and tc == []


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
