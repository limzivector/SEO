"""2026-06-16 — "nothing stale": the portfolio audit drives real-money SELL/HOLD
verdicts, so it must grade off CURRENT filings + live price, never a cached grade.
compounder_audit now defaults fresh=True and propagates it to compounder_score.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def test_audit_grades_fresh_by_default(monkeypatch):
    seen = {}

    def _fake_score(ticker, use_cache=True, fresh=False):
        seen[ticker] = fresh
        return {"ticker": ticker, "composite": 80.0, "grade": "B+",
                "scores": {}, "integrity": {}, "scoreable": True}

    monkeypatch.setattr(C, "compounder_score", _fake_score)
    # neutralize the optional SEC/FRED/thesis enrichment so the test is hermetic
    C.compounder_audit({"NVDA": 50.0, "AZO": 50.0}, include_add_candidates=False,
                       include_macro=False)
    assert seen.get("NVDA") is True and seen.get("AZO") is True   # fresh by default


def test_audit_can_be_told_to_use_cache(monkeypatch):
    seen = {}

    def _fake_score(ticker, use_cache=True, fresh=False):
        seen[ticker] = fresh
        return {"ticker": ticker, "composite": 80.0, "grade": "B+",
                "scores": {}, "integrity": {}, "scoreable": True}

    monkeypatch.setattr(C, "compounder_score", _fake_score)
    C.compounder_audit({"NVDA": 100.0}, include_add_candidates=False,
                       include_macro=False, fresh=False)
    assert seen.get("NVDA") is False


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
