"""2026-06-18 -- foreign filers (TSM/ASML) graded fully LIVE off Finviz Elite.

The hybrid override only swapped ROIC, leaving reinvestment on the stale FY2024 annual,
so the grade kept the 'stale / no fresh grade' asterisk. Now _score_reinvestment_from_
finviz() reads Finviz's 5Y growth (per-share-compounding proxy) so EVERY contributing
dim is current -> grade_basis 'live_finviz', stale cleared. Same bands as the annual
reinvestment scorer.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def test_reinvestment_from_finviz_bands():
    f = C._score_reinvestment_from_finviz
    assert f({"EPS Growth Past 5 Years": "30%"})["score"] == 100.0
    assert f({"EPS Growth Past 5 Years": "20%"})["score"] == 85.0
    assert f({"EPS Growth Past 5 Years": "13%"})["score"] == 70.0
    assert f({"EPS Growth Past 5 Years": "11%"})["score"] == 55.0
    assert f({"EPS Growth Past 5 Years": "7%"})["score"] == 30.0
    assert f({"EPS Growth Past 5 Years": "2%"})["score"] == 10.0
    assert f({"EPS Growth Past 5 Years": "-5%"})["score"] == 0.0


def test_falls_back_to_sales_growth_then_none():
    f = C._score_reinvestment_from_finviz
    # no EPS field -> use Sales 5Y
    r = f({"Sales Growth Past 5 Years": "22%"})
    assert r["score"] == 85.0 and "Sales 5Y" in r["evidence"]
    # neither field -> None (caller keeps the annual)
    assert f({}) is None
    assert f({"EPS Growth Past 5 Years": ""}) is None


def test_live_override_marks_live_and_clears_stale():
    r = C._score_reinvestment_from_finviz({"EPS Growth Past 5 Years": "25.7%"})
    assert r["live_override"] is True and "LIVE Finviz" in r["evidence"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
