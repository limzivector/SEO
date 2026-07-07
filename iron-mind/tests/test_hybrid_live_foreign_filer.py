"""2026-06-17 -- foreign-filer (20-F) hybrid-live grading.

TSM/ASML file annually; SEC's XBRL companyfacts lags ~18mo, so the engine's newest
fiscal record is FY2024 (>456d) and the audit routed them to STALE_DATA ("too old to
grade") even though the current-level dims (ROIC/margins/balance/valuation) were
overridden with LIVE Finviz Elite TTM. Alex approved grading foreign filers off the
Elite TTM we already pay for. Fix: a stale row with grade_basis == "hybrid_live"
flows to the NORMAL verdict (actionable) with a freshness note, instead of STALE_DATA.
A dead-feed stale_annual row (no live data) still routes to STALE_DATA.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def _score(ticker, *, grade_basis, composite=76.4, grade="B+"):
    """A minimal compounder_score-shaped result for the audit row builder."""
    return {
        "ticker": ticker,
        "composite": composite,
        "grade": grade,
        "classification": "compounder",
        "scores": {"roic": {"score": 90}, "reinvestment": {"score": 70}},
        "data_source": "sec_xbrl",
        "data_as_of": "2024-12-31",
        "data_age_days": 533,
        "stale": True,                 # annual XBRL is >456d old
        "grade_basis": grade_basis,
        "integrity": {"stale_data": True},
        "insider_discretionary_m": 0,
        "sector": "Technology",
    }


def test_hybrid_live_is_actionable(monkeypatch):
    monkeypatch.setattr(C, "compounder_score",
                        lambda t, **k: _score(t, grade_basis="hybrid_live"))
    r = C.compounder_audit({"TSM": 100.0}, include_add_candidates=False,
                           include_macro=False, fresh=True)
    pos = {p["ticker"]: p for p in (r.get("raw") or {}).get("positions", [])}
    tsm = pos["TSM"]
    assert tsm["verdict"] != "STALE_DATA", tsm["verdict"]
    assert tsm["composite"] == 76.4 and tsm["grade"] == "B+"
    assert "Finviz TTM" in (tsm.get("freshness_note") or ""), tsm.get("freshness_note")


def test_dead_feed_stale_annual_still_blocked(monkeypatch):
    monkeypatch.setattr(C, "compounder_score",
                        lambda t, **k: _score(t, grade_basis="stale_annual"))
    r = C.compounder_audit({"ZZZ": 100.0}, include_add_candidates=False,
                           include_macro=False, fresh=True)
    pos = {p["ticker"]: p for p in (r.get("raw") or {}).get("positions", [])}
    assert pos["ZZZ"]["verdict"] == "STALE_DATA", pos["ZZZ"]["verdict"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
