"""2026-06-16 red-team: coverage-weight gate + cap (real money).

Marking a dimension "insufficient" DROPS it from the composite denominator, so a
name missing its WEAK dims could out-grade a name with complete-but-mediocre data
-- a partial-data A+ read identically to a clean 8/8 A+. Fixes:
  - refuse any grade below MIN_GRADE_WEIGHT covered weight (was: dim count > N/2,
    which let 4-of-8 insufficient emit a top-band grade on ~69% of weight and
    never blocked the highest-weight dim, reinvestment 0.30, going dark);
  - cap the grade (no A+) below FULL_COVERAGE_WEIGHT -- the top "buy and don't
    sell" band must be earned on near-complete evidence;
  - surface the uncovered dims as RISK in the inversion bear case (was blind to
    insufficient dims -> a name missing balance_sheet/cash_conversion could read
    as a flawless bull with "no structural weakness").
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C

W = C.WEIGHTS
_INS = {"insufficient_data": True}


def _sc(v):
    return {"score": v}


def test_full_coverage_allows_a_plus():
    scores = {k: _sc(95) for k in W}
    comp, integ = C._composite(scores)
    assert comp == 95.0 and not integ.get("coverage_capped")


def test_partial_coverage_caps_below_a_plus():
    # drop the 3 smallest (valuation .02 + capital_intensity .05 + cash_conversion
    # .08 = .15) -> 0.85 covered -> graded but capped at the A ceiling, no A+.
    scores = {k: _sc(95) for k in W}
    for k in ("valuation", "capital_intensity", "cash_conversion"):
        scores[k] = _INS
    comp, integ = C._composite(scores)
    assert comp == C.COVERAGE_CAP_COMPOSITE, comp
    assert C._grade(comp) == "A", C._grade(comp)
    assert integ.get("coverage_capped")


def test_thin_coverage_refuses_grade():
    # reinvestment alone is 0.30 -> dropping it leaves 0.70 covered < MIN_GRADE_WEIGHT.
    scores = {k: _sc(95) for k in W}
    scores["reinvestment"] = _INS
    comp, integ = C._composite(scores)
    assert comp is None
    assert "weight scoreable" in integ.get("composite_refused_reason", "")


def test_roic_still_mandatory():
    scores = {k: _sc(95) for k in W}
    scores["roic"] = _INS
    comp, integ = C._composite(scores)
    assert comp is None
    assert "ROIC" in integ.get("composite_refused_reason", "")


def test_constants_are_sane():
    # below the cap floor we still refuse; cap sits at the top of the A band.
    assert 0.5 < C.MIN_GRADE_WEIGHT < C.FULL_COVERAGE_WEIGHT <= 1.0
    assert C.COVERAGE_CAP_COMPOSITE == 89.0
    # ROIC weight is below the gate so a roic-only-missing name can't sneak through
    # the weight gate before the mandatory-roic guard catches it.
    assert W["roic"] < C.MIN_GRADE_WEIGHT


def test_bear_case_surfaces_uncovered_dims_as_risk():
    # an otherwise-strong grade missing two dims must NOT read "no weakness".
    result = {
        "composite": 89.0,
        "grade": "A",
        "scores": {k: _sc(95) for k in W if k not in ("balance_sheet", "cash_conversion")},
        "veto_flags": [],
        "integrity": {
            "insufficient_dimensions": ["balance_sheet", "cash_conversion"],
            "n_available": 6,
        },
    }
    frame = C._build_decision_frame(result)
    bear = " ".join(frame.get("bear_case", []))
    assert "balance_sheet" in bear and "cash_conversion" in bear, bear
    assert "no structural weakness" not in bear, bear


def test_gross_margin_filter_removed():
    # blank Finviz fa_grossmargin silently dropped Costco-class low-GM compounders.
    assert "gross_margin_min" not in C.DEFAULT_UNIVERSE_FILTERS
    assert "roic_min" not in C.DEFAULT_UNIVERSE_FILTERS
    assert "debt_eq_max" not in C.DEFAULT_UNIVERSE_FILTERS


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
