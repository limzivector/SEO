"""2026-06-18 — advisory position sizer (the Druckenmiller 'how much').

Synthesizes grade × calibration × concentration × current weight into a suggested
target range. Pins: base tiers, calibration scale up/down, concentration note, the
add delta, stale suppression, the 60% hard ceiling, and below-bar rejection.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_position_sizer as PS


def _comp(scores):
    return type("C", (), {"compounder_score": staticmethod(
        lambda t: scores.get(t, {"_error": "no data"}))})


def _wealth(weights):
    return type("W", (), {"get_household": staticmethod(lambda: {
        "ok": True, "positions": [{"ticker": k, "weight_pct": v} for k, v in weights.items()]})})


def _gt(verdict):
    return type("G", (), {"grade_calibration": staticmethod(lambda: {"verdict": verdict})})


def _cx(theme, theme_weight, ai_pct=85.0, eff=2.6):
    mod = type("CX", (), {
        "_theme_for": staticmethod(lambda t: theme),
        "concentration_xray": staticmethod(lambda: {
            "ok": True, "ai_complex_pct": ai_pct, "effective_bets": eff,
            "by_theme": [{"theme": theme, "weight_pct": theme_weight,
                          "tickers": ["NVDA", "AVGO", "TSM"]}]})})
    return mod


def _setup(monkeypatch, comp, wealth=None, gt=None, cx=None):
    monkeypatch.setattr(PS, "COMPOUNDER", comp)
    monkeypatch.setattr(PS, "WEALTH", wealth)
    monkeypatch.setattr(PS, "GRADE_TRACKER", gt)
    monkeypatch.setattr(PS, "CONCENTRATION", cx)


def test_base_tiers():
    assert PS._base_tier(90)[:2] == (8.0, 15.0)
    assert PS._base_tier(80)[:2] == (5.0, 10.0)
    assert PS._base_tier(72)[:2] == (3.0, 6.0)
    assert PS._base_tier(63)[:2] == (1.5, 3.0)
    assert PS._base_tier(50)[:2] == (0.0, 0.0)


def test_a_grade_sizing_with_current_weight(monkeypatch):
    _setup(monkeypatch, _comp({"NVDA": {"composite": 92, "grade": "A+"}}),
           wealth=_wealth({"NVDA": 5.0}))
    r = PS.position_sizing_guidance("NVDA")
    assert r["ok"]
    assert r["suggested_target_lo_pct"] == 8.0 and r["suggested_target_hi_pct"] == 15.0
    assert r["current_weight_pct"] == 5.0
    # midpoint 11.5 - current 5 -> ~6.5pp room
    assert r["suggested_add_pp"] == 6.5


def test_calibration_edge_scales_up(monkeypatch):
    _setup(monkeypatch, _comp({"X": {"composite": 80, "grade": "A-"}}),
           gt=_gt("grade_has_edge"))
    r = PS.position_sizing_guidance("X")
    # 5-10 * 1.15 = 5.75 - 11.5 (hi capped at 60)
    assert r["suggested_target_hi_pct"] == 11.5
    assert any("edge" in n for n in r["notes"])


def test_calibration_inverted_haircuts(monkeypatch):
    _setup(monkeypatch, _comp({"X": {"composite": 90, "grade": "A+"}}),
           gt=_gt("grade_inverted"))
    r = PS.position_sizing_guidance("X")
    # 8-15 * 0.6 = 4.8 - 9.0
    assert r["suggested_target_lo_pct"] == 4.8 and r["suggested_target_hi_pct"] == 9.0
    assert any("UNDERPERFORMED" in n for n in r["notes"])


def test_concentration_note_when_cluster_dominant(monkeypatch):
    _setup(monkeypatch, _comp({"NVDA": {"composite": 90, "grade": "A+"}}),
           cx=_cx("AI_SEMIS", 54.0))
    r = PS.position_sizing_guidance("NVDA")
    assert r["concentration_note"] and "ALREADY 54.0%" in r["concentration_note"]
    assert r["cluster"]["theme"] == "AI_SEMIS"


def test_no_concentration_note_when_cluster_small(monkeypatch):
    _setup(monkeypatch, _comp({"LLY": {"composite": 88, "grade": "A"}}),
           cx=_cx("HEALTHCARE", 6.0))
    r = PS.position_sizing_guidance("LLY")
    assert r["concentration_note"] is None


def test_below_bar_is_not_a_position(monkeypatch):
    _setup(monkeypatch, _comp({"JUNK": {"composite": 45, "grade": "D"}}))
    r = PS.position_sizing_guidance("JUNK")
    assert r["suggested_target_hi_pct"] == 0.0
    assert "not a position" in r["verdict"]


def test_stale_grade_rejected(monkeypatch):
    _setup(monkeypatch, _comp({"OLD": {"composite": 85, "grade": "A",
                                       "stale": True, "grade_basis": "fresh_annual"}}))
    r = PS.position_sizing_guidance("OLD")
    assert r["ok"] is False and "stale" in r["error"]


def test_hybrid_live_allowed(monkeypatch):
    _setup(monkeypatch, _comp({"TSM": {"composite": 81, "grade": "B+",
                                       "stale": True, "grade_basis": "hybrid_live"}}))
    r = PS.position_sizing_guidance("TSM")
    assert r["ok"] and r["suggested_target_hi_pct"] > 0


def test_hard_cap_never_exceeded(monkeypatch):
    # absurd base * edge can't blow past 60
    monkeypatch.setattr(PS, "_base_tier", lambda c: (50.0, 80.0, "x"))
    _setup(monkeypatch, _comp({"X": {"composite": 99, "grade": "A+"}}),
           gt=_gt("grade_has_edge"))
    r = PS.position_sizing_guidance("X")
    assert r["suggested_target_hi_pct"] <= PS.HARD_CAP_PCT


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
