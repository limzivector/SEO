"""Sizer velocity tilt (2026-07-01, max-growth-at-33). Locks: a fast compounder (high velocity
grade) is sized UP vs a durable-but-slow one at the SAME quality composite, and a slow name is
trimmed. Stubs the compounder so it's a pure test of the sizing logic.
"""
from __future__ import annotations
import iron_mind_position_sizer as S


class _FakeCompounder:
    def __init__(self, composite, velocity_grade, est=20.0):
        self._c, self._v, self._e = composite, velocity_grade, est
    def compounder_score(self, ticker):
        return {"composite": self._c, "grade": "A", "velocity_grade": self._v,
                "est_intrinsic_cagr_pct": self._e, "stale": False, "grade_basis": "fresh_annual"}


def _size(composite, vgrade):
    S.configure(compounder_module=_FakeCompounder(composite, vgrade),
                wealth_module=None, grade_tracker_module=None, concentration_module=None)
    r = S.position_sizing_guidance("TEST")
    return r["suggested_target_hi_pct"], r


def test_fast_compounder_sized_above_slow_at_same_quality():
    fast_hi, _ = _size(88, "A+")   # same A composite...
    slow_hi, _ = _size(88, "C")    # ...but slow velocity
    assert fast_hi > slow_hi       # max-growth presses the faster one


def test_velocity_grade_surfaced_in_output():
    _, r = _size(88, "A+")
    assert r["velocity_grade"] == "A+" and r["est_intrinsic_cagr_pct"] == 20.0


def test_never_exceeds_hard_cap():
    hi, r = _size(99, "A+")
    assert hi <= S.HARD_CAP_PCT


def test_below_bar_still_zero_regardless_of_velocity():
    hi, r = _size(50, "A+")   # quality below the add bar
    assert hi == 0.0          # velocity can't rescue a sub-bar quality name
