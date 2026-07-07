"""2026-06-19 — stress-round hardening regressions.

Pins the real defects found by the adversarial stress sweep so they can't silently
return. Each test maps to one fix:
  - Bloodhound: NaN cell no longer masks a bleeder to STABLE; ROIC-None stays finite;
    untagged-zero leading R&D can't fabricate an intensity-rise.
  - Tax rotation: date-only (naive) entry dates no longer mis-rate every winner UNKNOWN;
    UNKNOWN defaults to the conservative (higher) STCG drag.
  - Attribution: a correctly-bearish low grade that craters scores POSITIVE edge.
  - Add engine: a regime-gate failure FAILS CLOSED (selective bar), never normal.
  - Concentration: glitched/desynced values normalize (hhi<=1, eff_bets>=1).
  - Position sizer: a negative current weight can't inflate the add delta.
  - Telegram inflight: a corrupt-SHAPE file (list) coerces to {} so recovery survives.
"""
from __future__ import annotations
import json
import math
import os
import sys
import tempfile
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


# ── Bloodhound ────────────────────────────────────────────────────────────────
import iron_mind_bloodhound as B


def _sec(rows):
    return type("S", (), {"xbrl_capital_allocation": staticmethod(lambda t, years=6: {"years": rows})})


def _yr(fy, rev, cx, ocf, roic, rd=0):
    return {"fiscal_year": fy, "revenue": rev, "capex": cx,
            "operating_cash_flow": ocf, "roic": roic, "rd_expense": rd}


def test_bloodhound_nan_cell_does_not_mask_bleeder(monkeypatch):
    rows = [_yr(2020, 100, 8, 30, 40), _yr(2021, 120, 12, 32, 34), _yr(2022, 130, 16, 30, 28),
            _yr(2023, 134, 20, 28, 22), _yr(2024, 136, 24, 27, 16)]
    rows[0]["capex"] = float("nan")            # one bad cell
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("X")
    assert r["verdict"] != "STABLE"            # bleeder still caught, not masked
    assert 2020 not in r["years"]              # the NaN row was dropped


def test_bloodhound_roic_none_stays_finite(monkeypatch):
    rows = [_yr(2020, 100, 8, 30, None), _yr(2021, 120, 12, 32, None), _yr(2022, 130, 16, 30, 25),
            _yr(2023, 134, 20, 28, 22), _yr(2024, 136, 24, 27, 20)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("Y")
    assert math.isfinite(r["roic_fall_pp"])


def test_bloodhound_untagged_zero_rd_cannot_fabricate_rise(monkeypatch):
    # capex flat at 10% of rev; R&D tagged ONLY in the newest year (untagged-zero before).
    rows = [_yr(2020, 100, 10, 40, 30, rd=0), _yr(2021, 110, 11, 40, 30, rd=0),
            _yr(2022, 120, 12, 40, 30, rd=0), _yr(2023, 130, 13, 40, 30, rd=0),
            _yr(2024, 140, 14, 40, 30, rd=120)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("Z")
    assert r["intensity_rise_pp"] == 0.0       # capex-only slope, not a 0->huge R&D jump
    assert r["verdict"] == "STABLE"


# ── Tax rotation ──────────────────────────────────────────────────────────────
import iron_mind_tax_rotation as TX


def test_tax_naive_dateonly_entry_is_classified():
    # date-only string parses naive; must still classify, not fall to UNKNOWN
    t_old, _ = TX._treatment("2024-01-01", 366)
    t_new, _ = TX._treatment(datetime.now(TX.PACIFIC).strftime("%Y-%m-%d"), 366)
    assert t_old == "LTCG"
    assert t_new == "STCG"


# ── Attribution ───────────────────────────────────────────────────────────────
import iron_mind_attribution as A


def test_attribution_bearish_grade_that_craters_scores_positive():
    tmp = tempfile.mkdtemp()
    A.DATA_DIR = tmp
    ts = (datetime.now() - timedelta(days=5)).isoformat()
    with open(os.path.join(tmp, "grade_outcomes.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ts, "scored": True, "fwd_return_pct": -25, "alpha_pct": -25,
                            "composite": 30, "grade": "F", "ticker": "BAD", "horizon_days": 90}) + "\n")
    rows = A._grade_outcome_rows(datetime.now() - timedelta(days=30))
    assert rows[0]["stance"] == "avoid"
    assert rows[0]["edge_contribution_pct"] == 25   # correct bearish call = POSITIVE edge


def test_attribution_bullish_grade_keeps_long_sign():
    tmp = tempfile.mkdtemp()
    A.DATA_DIR = tmp
    ts = (datetime.now() - timedelta(days=5)).isoformat()
    with open(os.path.join(tmp, "grade_outcomes.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": ts, "scored": True, "fwd_return_pct": 12, "alpha_pct": 12,
                            "composite": 82, "grade": "A", "ticker": "GOOD", "horizon_days": 90}) + "\n")
    rows = A._grade_outcome_rows(datetime.now() - timedelta(days=30))
    assert rows[0]["stance"] == "long"
    assert rows[0]["edge_contribution_pct"] == 12


# ── Add engine ────────────────────────────────────────────────────────────────
import iron_mind_add_engine as AE


def test_add_engine_fails_closed_when_regime_gate_unhealthy(monkeypatch):
    monkeypatch.setattr(AE, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda t: {"composite": 70, "grade": "B",
                                                     "grade_basis": "hybrid_live"})}))
    monkeypatch.setattr(AE, "REGIME", type("R", (), {"regime_gate": staticmethod(lambda: {"ok": False})}))
    monkeypatch.setattr(AE, "_default_universe", lambda: ["NVDA"])
    monkeypatch.setattr(AE, "_drawdown_off_50d_high", lambda t: 10.0)
    monkeypatch.setattr(AE, "_thesis_state", lambda t: "intact")
    r = AE.scan_add_candidates()
    assert r["thresholds"]["min_drawdown_pct"] == 15.0   # selective, not normal 8
    assert r["thresholds"]["min_composite"] == 72.0      # selective, not normal 65
    assert (r["regime"] or {}).get("deploy_posture") == "selective"


# ── Concentration ─────────────────────────────────────────────────────────────
import iron_mind_concentration as C


def test_concentration_desynced_values_normalize(monkeypatch):
    # positions sum 160 but household figure says 100 -> must normalize, never hhi>1/eff<1
    monkeypatch.setattr(C, "WEALTH", type("W", (), {"get_household": staticmethod(lambda: {
        "ok": True, "household_invested_value": 100,
        "positions": [{"ticker": "NVDA", "value": 80}, {"ticker": "AMD", "value": 80}]})}))
    monkeypatch.setattr(C, "_theme_for", lambda t: "AI_SEMIS")
    cx = C.concentration_xray()
    assert cx["ok"] is True
    assert cx["hhi_theme"] <= 1.0
    assert cx["effective_bets"] >= 1.0


# ── Position sizer ────────────────────────────────────────────────────────────
import iron_mind_position_sizer as PS


def test_sizer_negative_weight_does_not_inflate_add(monkeypatch):
    monkeypatch.setattr(PS, "_current_weight", lambda t: -10.0)
    # Build a minimal score that clears the add bar; the negative weight must clamp to 0
    # so the add delta is bounded by the target zone, never inflated by the -10.
    monkeypatch.setattr(PS, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda t: {"composite": 90, "grade": "A",
                                                     "grade_basis": "hybrid_live"})}), raising=False)
    r = PS.position_sizing_guidance("NVDA")
    if r.get("suggested_add_pp") is not None:
        assert r["suggested_add_pp"] <= r["suggested_target_hi_pct"]


# ── Telegram inflight ─────────────────────────────────────────────────────────
import iron_mind_telegram as TG


def test_inflight_corrupt_shape_coerces_to_dict():
    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "inflight_turns.json")
    with open(p, "w", encoding="utf-8") as f:
        f.write("[1,2,3]")                      # valid JSON, wrong shape
    TG._INFLIGHT_PATH = p
    assert TG._inflight_load() == {}            # coerced -> recovery survives


# ── Hedge purge sanity ────────────────────────────────────────────────────────
def test_hedge_module_is_gone():
    import importlib
    try:
        importlib.import_module("iron_mind_hedge")
        assert False, "iron_mind_hedge should have been removed"
    except ModuleNotFoundError:
        pass


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
