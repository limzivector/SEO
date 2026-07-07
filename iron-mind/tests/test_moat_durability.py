"""Third track: moat durability (2026-07-01, will it LAST 20yr). Locks: wide+widening high-ROIC
fortress -> durable; eroding margin -> penalized + flagged; cyclical/commodity -> less durable;
unproven history -> penalized; missing ROIC -> None. Pure unit test."""
from __future__ import annotations
import iron_mind_compounder as C


def _s(gm=60, slope=0.5, roic=40, band="fortress"):
    return {
        "pricing_power": {"value": {"gm_current_pct": gm, "slope_pp_per_yr": slope}},
        "roic": {"value": roic},
        "balance_sheet": {"value": {"band": band}},
    }


def test_wide_widening_fortress_is_durable():
    d = C.moat_durability(_s(gm=70, slope=0.9, roic=50, band="fortress"))
    assert d and d["grade"] in ("A+", "A", "B+") and "moat widening" in d["flags"]


def test_eroding_margin_penalized_and_flagged():
    hi = C.moat_durability(_s(slope=1.0))["score"]
    lo = C.moat_durability(_s(slope=-1.0))
    assert lo["score"] < hi and any("eroding" in f for f in lo["flags"])


def test_cyclical_is_less_durable():
    base = C.moat_durability(_s(), ticker="AAA")["score"]
    cyc = C.moat_durability(_s(), ticker="MU")   # MU in CYCLICAL_NAMES
    assert cyc["score"] < base and any("cyclical" in f for f in cyc["flags"])


def test_unproven_history_penalized():
    proven = C.moat_durability(_s(), integrity={"min_history_years": 8})["score"]
    green = C.moat_durability(_s(), integrity={"min_history_years": 2})
    assert green["score"] < proven and any("unproven" in f for f in green["flags"])


def test_leverage_trap_band_penalized_and_flagged():
    # 2026-07-02: the leverage penalty was DEAD — it checked for "strained"/"levered"/"weak",
    # words balance_sheet NEVER emits. Its real weak bands are stretched/dangerous/leverage trap/
    # negative FCF. A debt-trap name must now take the durability hit.
    fort = C.moat_durability(_s(band="fortress"))["score"]
    for weak in ("leverage trap (>5y FCF to repay)", "dangerous (≤5y)",
                 "stretched (≤4y)", "net debt with negative FCF"):
        d = C.moat_durability(_s(band=weak))
        assert d["score"] < fort, f"{weak!r} must penalize durability"
        assert any("leveraged" in f for f in d["flags"]), f"{weak!r} must flag leveraged"


def test_dead_vocab_does_not_fire():
    # Guard against silent regression back to the dead vocabulary: a band using ONLY the
    # old words must NOT trigger the leverage flag (proves we key off real vocab now).
    d = C.moat_durability(_s(band="strained and levered and weak"))
    assert not any("leveraged" in f for f in d["flags"])


def test_net_cash_gets_fortress_bonus():
    # "net cash" is a real strong band the old code ignored (only matched "fortress").
    d = C.moat_durability(_s(band="net cash (cash-flow basis)"))
    assert any("fortress balance sheet" in f for f in d["flags"])


def test_missing_roic_returns_none():
    assert C.moat_durability({"pricing_power": {"value": {"gm_current_pct": 60}}}) is None


def test_float_dim_value_does_not_crash():
    # 2026-07-01 regression: a dim's "value" can be a bare float (MU's pricing_power),
    # not a dict — moat_durability must coerce, not AttributeError on .get().
    scores = {"pricing_power": {"value": 62.0},          # float, not dict
              "roic": {"value": 30}, "balance_sheet": {"value": 71.0}}   # bs float too
    d = C.moat_durability(scores, ticker="MU")
    assert d and isinstance(d["score"], float) and d["grade"]
