"""Two-track grading: compounding-velocity score (2026-07-01, max-growth-at-33 upgrade).
Locks: velocity rewards fast+durable compounders, doesn't understate asset-light names
(the NVDA 5% bug), penalizes slow ones, and fails safe when core inputs are missing.
Pure unit test of compounding_velocity().
"""
from __future__ import annotations
import iron_mind_compounder as C


def _scores(roic=None, growth=None, capint=None, pp=60.0):
    d = {}
    if roic is not None: d["roic"] = {"value": roic, "score": 100}
    if growth is not None: d["reinvestment"] = {"value": growth, "score": 100}
    if capint is not None: d["capital_intensity"] = {"value": capint, "score": 80}
    d["pricing_power"] = {"value": {}, "score": pp}
    return d


def test_fast_durable_compounder_scores_high():
    v = C.compounding_velocity(_scores(roic=50, growth=40, capint=60, pp=90))
    assert v is not None and v["grade"] in ("A", "A+") and v["est_intrinsic_cagr_pct"] >= 25


def test_asset_light_not_understated():
    # low capex (10%) but high ROIC + high realized growth -> implied reinvestment must
    # carry it, NOT the ~5% the capex-only proxy produced (the NVDA bug).
    v = C.compounding_velocity(_scores(roic=90, growth=45, capint=10))
    assert v["est_intrinsic_cagr_pct"] >= 30   # implied reinv (45/90=0.5) x 90 = 45%, not ~9%


def test_capex_heavy_engine_captured():
    # TSM-shape: heavy capex into high ROIC -> real reinvestment estimate
    v = C.compounding_velocity(_scores(roic=48, growth=26, capint=66))
    assert v["est_intrinsic_cagr_pct"] >= 25


def test_slow_compounder_scores_low():
    v = C.compounding_velocity(_scores(roic=20, growth=4, capint=15))
    assert v["grade"] in ("D", "F") and v["est_intrinsic_cagr_pct"] < 10


def test_durability_tilt_moves_score():
    strong = C.compounding_velocity(_scores(roic=40, growth=18, capint=40, pp=95))
    weak = C.compounding_velocity(_scores(roic=40, growth=18, capint=40, pp=20))
    assert strong["score"] > weak["score"]


def test_missing_core_inputs_returns_none():
    assert C.compounding_velocity(_scores(roic=50)) is None      # no growth
    assert C.compounding_velocity(_scores(growth=30)) is None    # no roic
    assert C.compounding_velocity({}) is None


def test_cagr_clamped_against_noise():
    v = C.compounding_velocity(_scores(roic=120, growth=200, capint=90))
    assert v["est_intrinsic_cagr_pct"] <= 75


# ── Forward-truth override for cyclicals / inflections (2026-07-01) ──────────
def test_cyclical_trough_uses_forward_truth():
    # MU-shape: trailing ROIC 8% (trough) -> would be a misleading velocity D; live ROIC 47%
    # + fwd EPS +109% -> forward override grades the true current compounding SPEED. Durability
    # is conveyed by the separate quality grade (which caps cyclicals); velocity shows speed.
    v = C.compounding_velocity(_scores(roic=8, growth=8, capint=60), ticker="MU",
                               live_snapshot={"roic": 47, "eps_growth_next_5y": 109})
    assert v["grade"] not in ("D", "F")            # no longer a misleading trough D
    assert v["est_intrinsic_cagr_pct"] >= 25        # forward ROIC drives a real estimate
    assert "FORWARD" in v["evidence"]               # flagged as a forward read


def test_secular_inflection_uses_forward_uncapped():
    # PLTR-shape: 5y ROIC ~0 (loss years) -> would be D; live ROIC 26% + fwd EPS +60%, NOT on
    # the cyclical allowlist -> forward override, no cap (genuine secular inflection).
    v = C.compounding_velocity(_scores(roic=0.06, growth=0, capint=12), ticker="PLTR",
                               live_snapshot={"roic": 26, "eps_growth_next_5y": 60})
    assert v["grade"] not in ("D", "F") and v["est_intrinsic_cagr_pct"] >= 15


def test_peak_or_declining_gets_no_forward_rescue():
    # forward EPS falling -> a peak/declining name must NOT be rescued by a high live ROIC.
    v = C.compounding_velocity(_scores(roic=8, growth=8, capint=60), ticker="MU",
                               live_snapshot={"roic": 47, "eps_growth_next_5y": -15})
    assert v["grade"] in ("D", "F")                # stays on the trailing trough read


def test_no_snapshot_unchanged():
    a = C.compounding_velocity(_scores(roic=50, growth=40, capint=60, pp=90))
    b = C.compounding_velocity(_scores(roic=50, growth=40, capint=60, pp=90), ticker="NVDA")
    assert a["score"] == b["score"]                # no live snapshot -> identical, no override
