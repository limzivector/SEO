"""2026-06-17 -- HYBRID audit: code gathers grades (data), brain does the thinking.

Pure-brain grading the whole book blew the 1080s wall (18-min timeout); the parallel
grader does the same fresh grades in ~25s. _grade_book_for_audit() gathers them and
seeds the brain. Grading is DATA-gathering -- it decides nothing; the brain still owns
the verdict. These pin the seeding + the ungraded gate + the single weighted block.
"""
from __future__ import annotations
import os
import sys
import json

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


def _setup(monkeypatch, positions, raw_positions):
    import iron_mind_wealth as W
    import iron_mind_compounder as C
    monkeypatch.setattr(W, "get_portfolio", lambda: {"positions": positions})
    monkeypatch.setattr(C, "compounder_audit",
                        lambda holdings, **k: {"ok": True, "raw": {"positions": raw_positions}})
    # the reliability retry calls compounder_score on flaked names -- stub it so the
    # unit test never hits the network and a flaked name stays ungraded deterministically.
    monkeypatch.setattr(C, "compounder_score",
                        lambda t, **k: {"ticker": t, "composite": None, "grade": "N/A"})


def test_gathers_grades_and_weights(monkeypatch):
    _setup(monkeypatch,
           [{"ticker": "NVDA", "shares": 10, "market_value": 6000},
            {"ticker": "AMZN", "shares": 5, "market_value": 4000}],
           [{"ticker": "NVDA", "composite": 94.6, "grade": "A+"},
            {"ticker": "AMZN", "composite": 50.3, "grade": "D"}])
    grade_calls, ung_note, weights = T._grade_book_for_audit()
    seeded = {json.loads(c["result"])["ticker"]: json.loads(c["result"])["composite"]
              for c in grade_calls}
    assert seeded == {"NVDA": 94.6, "AMZN": 50.3}
    assert ung_note == ""
    assert "NVDA  60.0%  A+ 94.6" in weights and "AMZN  40.0%  D 50.3" in weights


def test_stale_name_is_gated_not_seeded(monkeypatch):
    _setup(monkeypatch,
           [{"ticker": "NVDA", "shares": 10, "market_value": 6000},
            {"ticker": "OGZPY", "shares": 5, "market_value": 4000}],
           [{"ticker": "NVDA", "composite": 94.6, "grade": "A+"},
            {"ticker": "OGZPY", "composite": None, "grade": "N/A", "stale": True}])
    grade_calls, ung_note, weights = T._grade_book_for_audit()
    seeded = {json.loads(c["result"])["ticker"] for c in grade_calls}
    assert "NVDA" in seeded and "OGZPY" not in seeded
    assert "OGZPY" in ung_note and "%" in ung_note
    assert "OGZPY  40.0%  (ungraded this turn)" in weights


def test_hybrid_live_foreign_filer_is_seeded(monkeypatch):
    # a hybrid-live foreign filer (TSM) is ACTIONABLE -> seed it, don't gate it
    _setup(monkeypatch,
           [{"ticker": "TSM", "shares": 10, "market_value": 10000}],
           [{"ticker": "TSM", "composite": 76.4, "grade": "B+", "stale": True,
             "grade_basis": "hybrid_live", "freshness_note": "live Finviz TTM"}])
    grade_calls, ung_note, weights = T._grade_book_for_audit()
    seeded = {json.loads(c["result"])["ticker"] for c in grade_calls}
    assert "TSM" in seeded and ung_note == ""
    assert "live Finviz TTM" in weights


def test_empty_book_returns_none(monkeypatch):
    import iron_mind_wealth as W
    monkeypatch.setattr(W, "get_portfolio", lambda: {"positions": []})
    assert T._grade_book_for_audit() is None


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
