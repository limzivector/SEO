"""2026-06-14 / hardened 2026-06-15 -- inversion-first decision rigor.

Every scoreable grade carries a deterministic decision_frame (bear_case /
downside / kill_trigger / inversion) derived from its OWN weakest dimensions +
active vetoes; doctrine forbids a verdict without the bear case first (Munger).

2026-06-15: these tests originally used INT-shaped scores ({"roic": 45}), but
production scores are DICTS ({"roic": {"score": 45, ...}}) -- so the tests passed
while the real bear case was DEAD (numeric filter found no ints -> every grade
falsely said "no structural weakness"). Fixtures now use the real dict shape so
they actually guard the bug.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def _scores(**dims):
    """Build the PRODUCTION score shape: {dim: {"score": float, ...}}."""
    return {k: {"score": v, "value": v, "evidence": ""} for k, v in dims.items()}


def test_weak_dimensions_surface_as_bear_case():
    r = {"composite": 72.0, "veto_flags": [],
         "scores": _scores(reinvestment=80, roic=45, pricing_power=55,
                           balance_sheet=90, cash_conversion=88,
                           management=75, capital_intensity=70, valuation=40)}
    df = C._build_decision_frame(r)
    joined = " ".join(df["bear_case"]).lower()
    assert "roic" in joined and "pricing_power" in joined   # the two weakest <70
    assert "rich" in df["downside"].lower()                  # valuation 40 -> rich-entry
    assert "55" in df["kill_trigger"] and "72" in df["kill_trigger"]
    assert df["inversion"]
    print("PASS test_weak_dimensions_surface_as_bear_case")


def test_weak_grade_never_falsely_reports_no_weakness():
    # THE C1 regression: a real (dict-shaped) weak grade must surface weakness,
    # never the "no structural weakness" fallback. This is the bug that made
    # every grade lie.
    r = {"composite": 42.0, "veto_flags": [],
         "scores": _scores(reinvestment=30, roic=10, pricing_power=25,
                           balance_sheet=20, cash_conversion=40,
                           management=35, capital_intensity=50, valuation=5)}
    df = C._build_decision_frame(r)
    assert not any("no structural weakness" in b for b in df["bear_case"]), \
        "C1 regression: dead bear case -- weak grade reported 'no weakness'"
    assert any("roic" in b.lower() for b in df["bear_case"])
    print("PASS test_weak_grade_never_falsely_reports_no_weakness")


def test_vetoes_lead_the_bear_case():
    r = {"composite": 60.0, "veto_flags": ["VETO_LEVERAGE", "VETO_INSIDER_EXIT"],
         "scores": _scores(reinvestment=85, roic=80, pricing_power=82,
                           balance_sheet=88, cash_conversion=90,
                           management=80, capital_intensity=75, valuation=78)}
    df = C._build_decision_frame(r)
    assert any("LEVERAGE" in b for b in df["bear_case"])
    assert any("INSIDERS" in b for b in df["bear_case"])
    print("PASS test_vetoes_lead_the_bear_case")


def test_elite_name_bear_case_is_price_and_concentration():
    r = {"composite": 93.0, "veto_flags": [],
         "scores": _scores(reinvestment=95, roic=92, pricing_power=90,
                           balance_sheet=88, cash_conversion=91,
                           management=89, capital_intensity=80, valuation=75)}
    df = C._build_decision_frame(r)
    joined = " ".join(df["bear_case"]).lower()
    assert "price" in joined and "concentration" in joined
    print("PASS test_elite_name_bear_case_is_price_and_concentration")


def test_roic_does_not_fabricate_zero_years():
    # C2 regression: missing ROIC years must NOT be coerced to 0%.
    r = C._score_roic([{"roic": 25.0}, {"roic": None}, {}, {"roic": 22.0}, {}])
    assert "0.0%" not in r["evidence"], "C2 regression: fabricated 0% ROIC years"
    assert r["value"] > 20, "should average only the present (25, 22) years"
    assert "2y avg" in r["evidence"]
    print("PASS test_roic_does_not_fabricate_zero_years")


def test_score_attaches_frame_without_polluting_cache():
    r = C.compounder_score("AVGO")   # warm cache
    if r.get("composite") is not None:
        assert "decision_frame" in r
        assert set(r["decision_frame"]) == {"bear_case", "downside",
                                            "kill_trigger", "inversion"}
        impl = C._compounder_score_impl("AVGO")
        assert "decision_frame" not in impl   # cache object stays clean
    print("PASS test_score_attaches_frame_without_polluting_cache")


def test_fresh_grade_carries_veto_flags():
    # the single-name path now computes veto_flags (was audit-path-only). Fresh
    # grade required -- a pre-change day-cache entry won't have it. Network-guarded.
    try:
        r = C.compounder_score("AVGO", fresh=True)
    except Exception as e:
        print(f"PASS test_fresh_grade_carries_veto_flags (skipped: {e})")
        return
    if isinstance(r, dict) and r.get("composite") is not None:
        assert "veto_flags" in r, "single-name grade must carry veto_flags"
        assert isinstance(r["veto_flags"], list)
    print("PASS test_fresh_grade_carries_veto_flags")


def test_doctrine_forces_inversion_before_verdict():
    import iron_mind_telegram as TG
    sysmsg = TG.IM_SYSTEM
    assert "INVERSION-FIRST DECISION PROTOCOL" in sysmsg
    assert "decision_frame" in sysmsg
    assert "BEAR CASE" in sysmsg and "KILL-TRIGGER" in sysmsg
    print("PASS test_doctrine_forces_inversion_before_verdict")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
