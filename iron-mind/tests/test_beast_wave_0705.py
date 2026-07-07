"""2026-07-05 — Beast Wave upgrades on the trader decision cycle (owner-approved, two-key).

Pins the five new code paths in iron_mind_trader.py:
  1. sizing_gate           — clamp-not-reject measured-sizing rail (+ deviation escape,
                             FAIL-OPEN on sizer failure, up-clamp cash guard)
  2. _rotation_radar_block — held-velocity drift vs an unowned elite-velocity board name
  3. _calibration_weaponized — haircut instruction when stated probs run hot + per-lens record
  4. _regime_shift_block   — rebalancing prompt on a regime flip, persisted in state
  5. _edge_signal_block    — once-daily leading-indicator routing, cached in state

All hermetic: injected guidance_fn/score_fn/scan_fn, no network, no live data files.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR


def _buy(ticker, notional, thesis="solid thesis", side="buy"):
    return {"ticker": ticker, "side": side, "notional": notional, "thesis": thesis}


def _guidance(lo, hi, ok=True):
    return lambda tk: {"ok": ok, "ticker": tk,
                       "suggested_target_lo_pct": lo, "suggested_target_hi_pct": hi}


# --------------------------------------------------------------------------
# 1. SIZING CODE GATE — clamp-not-reject, FAIL-OPEN
# --------------------------------------------------------------------------
def test_sizing_clamp_above_band():
    """$5,000 vs a 5-10% band on a $20k book (dollar band $800-$2,400) -> clamped DOWN
    to $2,400, annotated, never rejected."""
    o = _buy("NVDA", 5000)
    kept, clamped = TR.sizing_gate([o], equity=20000, guidance_fn=_guidance(5.0, 10.0))
    assert len(kept) == 1 and kept[0] is o          # never dropped
    assert o["notional"] == 2400.0
    assert "clamped" in o["_sizing_clamped"]
    assert clamped and clamped[0][0] == "NVDA"
    print("PASS test_sizing_clamp_above_band")


def test_sizing_clamp_below_band():
    """$100 vs the same band -> clamped UP to the $800 floor (cash ample)."""
    o = _buy("NVDA", 100)
    kept, clamped = TR.sizing_gate([o], equity=20000, guidance_fn=_guidance(5.0, 10.0),
                                   cash=10000)
    assert o["notional"] == 800.0 and clamped
    print("PASS test_sizing_clamp_below_band")


def test_sizing_in_band_untouched():
    o = _buy("NVDA", 1500)
    kept, clamped = TR.sizing_gate([o], equity=20000, guidance_fn=_guidance(5.0, 10.0))
    assert o["notional"] == 1500 and "_sizing_clamped" not in o and not clamped
    print("PASS test_sizing_in_band_untouched")


def test_sizing_deviation_escape():
    """A thesis that declares 'SIZING DEVIATION:' stands the gate down — the brain
    overrode on purpose and documented it."""
    o = _buy("NVDA", 5000, thesis="SIZING DEVIATION: pressing the fastest compounder on a dislocation")
    kept, clamped = TR.sizing_gate([o], equity=20000, guidance_fn=_guidance(5.0, 10.0))
    assert o["notional"] == 5000 and not clamped and "_sizing_clamped" not in o
    print("PASS test_sizing_deviation_escape")


def test_sizing_failopen_on_sizer_failure():
    """A raising / not-ok / None sizer NEVER blocks or mutates the buy (fail-open)."""
    def _raises(tk):
        raise RuntimeError("sizer exploded")
    for fn in (_raises, lambda tk: {"ok": False, "error": "no score"}, lambda tk: None):
        o = _buy("NVDA", 5000)
        kept, clamped = TR.sizing_gate([o], equity=20000, guidance_fn=fn)
        assert len(kept) == 1 and o["notional"] == 5000 and not clamped
    # degenerate range (below-the-bar 0-0) is also no clamp — the quality gate's job
    o = _buy("NVDA", 5000)
    kept, clamped = TR.sizing_gate([o], equity=20000, guidance_fn=_guidance(0.0, 0.0))
    assert o["notional"] == 5000 and not clamped
    print("PASS test_sizing_failopen_on_sizer_failure")


def test_sizing_upclamp_never_makes_batch_unfundable_and_sells_untouched():
    """An UP-clamp that would push the batch past spendable cash is skipped; sells
    pass through untouched."""
    o = _buy("NVDA", 100)
    s = {"ticker": "MSFT", "side": "sell", "shares": 3}
    kept, clamped = TR.sizing_gate([o, s], equity=20000,
                                   guidance_fn=_guidance(5.0, 10.0), cash=500)
    assert o["notional"] == 100 and not clamped      # +$700 up-clamp > $500 cash -> keep original
    assert s == {"ticker": "MSFT", "side": "sell", "shares": 3}
    print("PASS test_sizing_upclamp_never_makes_batch_unfundable_and_sells_untouched")


# --------------------------------------------------------------------------
# 2. ROTATION RADAR
# --------------------------------------------------------------------------
def _snap(held):
    return {"positions": {t: {"shares": sh} for t, sh in held.items()}}


def test_rotation_block_on_velocity_drift():
    scores = {"MSFT": {"velocity_grade": "C"}, "CRWD": {"velocity_grade": "A+"}}
    blk = TR._rotation_radar_block(_snap({"MSFT": 5}), [{"ticker": "CRWD"}],
                                   score_fn=lambda t: scores.get(t))
    assert "ROTATION RADAR: MSFT velocity has drifted to C while CRWD is A+" in blk
    assert "NEVER full exit" in blk and "discipline, not nerves" in blk
    print("PASS test_rotation_block_on_velocity_drift")


def test_rotation_absent_without_drift_or_elite_candidate():
    # held name still fast -> no block
    scores = {"MSFT": {"velocity_grade": "A"}, "CRWD": {"velocity_grade": "A+"}}
    assert TR._rotation_radar_block(_snap({"MSFT": 5}), [{"ticker": "CRWD"}],
                                    score_fn=lambda t: scores.get(t)) == ""
    # drift but no unowned A+/A board name -> no block
    scores = {"MSFT": {"velocity_grade": "D"}, "SLOW": {"velocity_grade": "B"}}
    assert TR._rotation_radar_block(_snap({"MSFT": 5}), [{"ticker": "SLOW"}],
                                    score_fn=lambda t: scores.get(t)) == ""
    # a raising score_fn fails OPEN to ""
    def _boom(t):
        raise RuntimeError("scorer down")
    assert TR._rotation_radar_block(_snap({"MSFT": 5}), [{"ticker": "CRWD"}],
                                    score_fn=_boom) == ""
    print("PASS test_rotation_absent_without_drift_or_elite_candidate")


# --------------------------------------------------------------------------
# 3. WEAPONIZED CALIBRATION
# --------------------------------------------------------------------------
def _cal_rec(p, ret, lens=None):
    return {"predicted_outperform_prob": p, "raw_return": ret,
            "entry_date": "2026-01-02", "exit_date": "2026-03-02", "lens": lens}


def test_calibration_haircut_math(monkeypatch):
    """12 resolved forecasts, all stated at 0.9, half hit -> 40pp overconfident ->
    an explicit 40pp haircut instruction."""
    monkeypatch.setattr(TR, "_spy_history", lambda: {})     # hermetic: absolute fallback
    state = {"calibration_log": [_cal_rec(0.9, 0.10) for _ in range(6)]
                               + [_cal_rec(0.9, -0.10) for _ in range(6)]}
    cal = TR.compute_calibration(state)
    assert cal["n"] == 12 and cal["overconfidence_pp"] == 40.0
    extra = TR._calibration_weaponized(state, cal)
    assert "CALIBRATION HAIRCUT" in extra
    assert "40pp hot over the last 12 trades" in extra and "shave it by 40pp" in extra
    print("PASS test_calibration_haircut_math")


def test_calibration_haircut_skipped_below_threshold(monkeypatch):
    monkeypatch.setattr(TR, "_spy_history", lambda: {})
    # under 10 resolved -> no weaponized output at all
    state = {"calibration_log": [_cal_rec(0.9, -0.1) for _ in range(9)]}
    assert TR._calibration_weaponized(state, TR.compute_calibration(state)) == ""
    # 12 resolved but well calibrated (stated 0.5, half hit -> 0pp) -> no haircut
    state = {"calibration_log": [_cal_rec(0.5, 0.1) for _ in range(6)]
                              + [_cal_rec(0.5, -0.1) for _ in range(6)]}
    extra = TR._calibration_weaponized(state, TR.compute_calibration(state))
    assert "CALIBRATION HAIRCUT" not in extra
    print("PASS test_calibration_haircut_skipped_below_threshold")


def test_calibration_per_lens_record(monkeypatch):
    monkeypatch.setattr(TR, "_spy_history", lambda: {})
    log = ([_cal_rec(0.8, 0.2, lens="compounder") for _ in range(3)]
           + [_cal_rec(0.8, -0.2, lens="compounder")]
           + [_cal_rec(0.7, -0.1, lens="microcap") for _ in range(3)]
           + [_cal_rec(0.6, 0.1, lens="smart_money") for _ in range(2)]   # n=2 -> too thin
           + [_cal_rec(0.9, 0.1) for _ in range(3)])                       # no lens -> skipped
    state = {"calibration_log": log}
    extra = TR._calibration_weaponized(state, TR.compute_calibration(state))
    assert "PER-LENS RECORD" in extra
    assert "compounder 75% hit vs 80% stated (n=4)" in extra
    assert "microcap 0% hit vs 70% stated (n=3)" in extra
    assert "smart_money" not in extra                       # below min_lens_n
    print("PASS test_calibration_per_lens_record")


# --------------------------------------------------------------------------
# 4. REGIME-SHIFT RESPONSE
# --------------------------------------------------------------------------
def test_regime_shift_block_on_change_and_absent_when_unchanged():
    state = {"last_regime": "easing"}
    blk = TR._regime_shift_block(state, {"regime": "tightening"})
    assert "REGIME SHIFT easing->tightening" in blk
    assert "rebalancing assessment" in blk
    assert state["last_regime"] == "tightening"             # persisted after the compare
    # unchanged -> no block
    assert TR._regime_shift_block(state, {"regime": "tightening"}) == ""
    # first-ever read -> record baseline, no block (nothing to compare against)
    fresh = {}
    assert TR._regime_shift_block(fresh, {"regime": "neutral"}) == ""
    assert fresh["last_regime"] == "neutral"
    # no read this cycle -> nothing compared, last_regime untouched
    assert TR._regime_shift_block(fresh, None) == "" and fresh["last_regime"] == "neutral"
    print("PASS test_regime_shift_block_on_change_and_absent_when_unchanged")


# --------------------------------------------------------------------------
# 5. EDGE SIGNAL ROUTING
# --------------------------------------------------------------------------
def _urgent_scan(tk):
    return {"ok": True, "fragility_level": "HIGH", "bloodhound_verdict": "BLEEDING_MOAT",
            "observed_signals": [{"detail": "gross margin eroding (-1.2pp/yr)"}]}


def test_edge_signal_block_injects_urgent_hits_and_caches_for_the_day():
    state = {}
    snap = _snap({"NVDA": 10, "ZERO": 0})                    # zero-share name never scanned
    blk = TR._edge_signal_block(state, snap, scan_fn=_urgent_scan, today="2026-07-05")
    assert "EDGE SIGNALS (act, don't just note)" in blk
    assert "NVDA: fragility HIGH, Bloodhound BLEEDING_MOAT" in blk
    assert "gross margin eroding" in blk
    assert state["edge_signals_date"] == "2026-07-05" and state["edge_signals_cache"]
    # same day -> served from cache, the scanner is NOT called again
    calls = {"n": 0}
    def _counting(tk):
        calls["n"] += 1
        return _urgent_scan(tk)
    blk2 = TR._edge_signal_block(state, snap, scan_fn=_counting, today="2026-07-05")
    assert calls["n"] == 0 and "NVDA" in blk2
    print("PASS test_edge_signal_block_injects_urgent_hits_and_caches_for_the_day")


def test_edge_signal_block_silent_on_benign_or_broken_scan():
    # benign read -> no injection, but the day is still stamped (no rescan storm)
    state = {}
    benign = lambda tk: {"ok": True, "fragility_level": "NONE", "bloodhound_verdict": "STABLE",
                         "observed_signals": []}
    assert TR._edge_signal_block(state, _snap({"NVDA": 10}), scan_fn=benign,
                                 today="2026-07-05") == ""
    assert state["edge_signals_date"] == "2026-07-05"
    # a raising scanner fails OPEN to "" -- never blocks the cycle
    state2 = {}
    def _boom(tk):
        raise RuntimeError("scan down")
    assert TR._edge_signal_block(state2, _snap({"NVDA": 10}), scan_fn=_boom,
                                 today="2026-07-05") == ""
    print("PASS test_edge_signal_block_silent_on_benign_or_broken_scan")
