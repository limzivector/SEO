"""2026-06-14 -- auto-load Iron Mind's own book memory into a decision turn.

The live brain decided on ~10 recent chat turns and only recalled its own prior
theses/decisions if it remembered to call a tool. Now, when a wealth turn names a
ticker, claude_mcp auto-injects that name's STORED THESIS (conviction / sell-rule
/ never-sell-below) + recent research-ledger notes -- LOCAL reads only (no
network/LLM, zero 600s-wall risk) -- so it decides from the book's history, not a
blank slate. Ticker-gated and non-fatal.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG
import iron_mind_wealth as W
import iron_mind_thesis_ledger as TL


def _patch(thesis_for, notes_for):
    saved = (W.get_thesis, TL.format_for_prompt)
    W.get_thesis = thesis_for
    TL.format_for_prompt = notes_for
    return saved


def _restore(saved):
    W.get_thesis, TL.format_for_prompt = saved


def test_non_wealth_lane_never_injects():
    assert TG._recall_book_context("what about NVDA and AVGO?", False) == ""
    print("PASS test_non_wealth_lane_never_injects")


def test_junk_caps_and_no_tickers_return_empty():
    saved = _patch(lambda t: None, lambda ts, **k: "")
    try:
        assert TG._recall_book_context("ok the CEO said AI is the future", True) == ""
        assert TG._recall_book_context("how's it going", True) == ""
    finally:
        _restore(saved)
    print("PASS test_junk_caps_and_no_tickers_return_empty")


def test_stored_thesis_is_injected():
    th = {"conviction": "maximum", "theme": "AI compute",
          "one_line": "the toll road", "sell_rule": "thesis break only",
          "never_sell_below": 80}
    saved = _patch(lambda t: th if t == "NVDA" else None, lambda ts, **k: "")
    try:
        ctx = TG._recall_book_context("should I add more NVDA here?", True)
        assert "NVDA" in ctx and "STORED THESIS" in ctx
        assert "maximum" in ctx and "SELL RULE" in ctx and "80" in ctx
        assert "REVERSING" in ctx   # the reconcile-or-explain instruction
    finally:
        _restore(saved)
    print("PASS test_stored_thesis_is_injected")


def test_ledger_notes_injected_even_without_stored_thesis():
    saved = _patch(lambda t: None,
                   lambda ts, **k: "  [TSM RESEARCH NOTES]\n  2026-06-01 (dive): foundry moat intact")
    try:
        ctx = TG._recall_book_context("thoughts on TSM?", True)
        assert "RESEARCH NOTES" in ctx and "foundry moat" in ctx
    finally:
        _restore(saved)
    print("PASS test_ledger_notes_injected_even_without_stored_thesis")


def test_non_fatal_on_errors():
    def boom(*a, **k):
        raise RuntimeError("disk gone")
    saved = _patch(boom, boom)
    try:
        # must swallow and return "" -- never break the reply path
        assert TG._recall_book_context("NVDA?", True) == ""
    finally:
        _restore(saved)
    print("PASS test_non_fatal_on_errors")


def test_get_thesis_getter_graceful():
    assert W.get_thesis("") is None
    r = W.get_thesis("ZZZZNOPE")
    assert r is None
    print("PASS test_get_thesis_getter_graceful")


def test_claude_mcp_wires_the_autoload():
    import inspect
    src = inspect.getsource(TG.claude_mcp)
    assert "_recall_book_context" in src and "YOUR BOOK MEMORY" in src
    print("PASS test_claude_mcp_wires_the_autoload")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
