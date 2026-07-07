"""Law 18 tiered price exception (2026-07-01, max-growth-at-33). Locks: an EXTREME-valued
ELITE-tier name (A+/A quality AND A+/A velocity) is KEPT+flagged, not blocked; a non-elite
EXTREME name is still blocked; the exception is toggleable; cyclicals + sells unchanged.
val_fn + _compounder_score stubbed -> pure gate-logic test.
"""
from __future__ import annotations
import iron_mind_trader as T


def _extreme(_tk):
    return {"verdict": "EXTREME OVERVALUATION", "implied_fcf_cagr_pct": ">40", "evidence": "prices in >40%/yr"}


def _order(tk, side="buy", lens="compounder"):
    return {"ticker": tk, "side": side, "lens": lens}


def test_elite_extreme_is_kept_and_flagged(monkeypatch):
    monkeypatch.setattr(T, "VALUATION_ELITE_TIER_EXCEPTION", True)
    monkeypatch.setattr(T, "_compounder_score",
                        lambda tk: {"grade": "A+", "velocity_grade": "A+", "est_intrinsic_cagr_pct": 55})
    kept, killed, flagged = T.valuation_gate([_order("NVDA")], val_fn=_extreme)
    assert any(o["ticker"] == "NVDA" for o in kept)
    assert not killed and flagged and "ELITE" in flagged[0][1].upper()


def test_nonelite_extreme_is_blocked(monkeypatch):
    monkeypatch.setattr(T, "VALUATION_ELITE_TIER_EXCEPTION", True)
    monkeypatch.setattr(T, "_compounder_score",
                        lambda tk: {"grade": "B", "velocity_grade": "A", "est_intrinsic_cagr_pct": 20})
    kept, killed, flagged = T.valuation_gate([_order("XYZ")], val_fn=_extreme)
    assert killed and not any(o["ticker"] == "XYZ" for o in kept)


def test_high_quality_but_slow_velocity_is_blocked(monkeypatch):
    # elite quality but only B velocity -> NOT elite tier -> still blocked (both must be top)
    monkeypatch.setattr(T, "VALUATION_ELITE_TIER_EXCEPTION", True)
    monkeypatch.setattr(T, "_compounder_score",
                        lambda tk: {"grade": "A+", "velocity_grade": "B"})
    kept, killed, _ = T.valuation_gate([_order("SLOW")], val_fn=_extreme)
    assert killed


def test_exception_toggle_off_blocks_even_elite(monkeypatch):
    monkeypatch.setattr(T, "VALUATION_ELITE_TIER_EXCEPTION", False)
    monkeypatch.setattr(T, "_compounder_score",
                        lambda tk: {"grade": "A+", "velocity_grade": "A+"})
    kept, killed, _ = T.valuation_gate([_order("NVDA")], val_fn=_extreme)
    assert killed


def test_cyclical_extreme_still_flagged_not_blocked(monkeypatch):
    kept, killed, flagged = T.valuation_gate([_order("MU", lens="cyclical")], val_fn=_extreme)
    assert any(o["ticker"] == "MU" for o in kept) and not killed


def test_sells_never_price_gated():
    kept, killed, _ = T.valuation_gate([_order("NVDA", side="sell")], val_fn=_extreme)
    assert any(o["ticker"] == "NVDA" for o in kept) and not killed
