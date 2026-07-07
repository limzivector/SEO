"""2026-06-11 stress round 4 -- staged-batch integrity, grade-pipeline
NaN-proofing, freshness chokepoint, sell-reason normalizer.

Found live this round (fixed before pinning):
  - execute_staged_trade SILENTLY STRIPPED the buys from a chat-staged batch
    under a daily-loss pause and executed the sells alone -- a different
    trade than the one Alex consented to (two-key violation). Now refuses
    the whole batch with an explanation.
  - a NaN dimension score poisoned the weighted composite into NaN, and
    _grade(NaN) fell through every band to F -- a data glitch reading as an
    EXIT signal. NaN dimensions now count as insufficient; _grade of a
    non-finite composite is "?".
Pure functions, no network, no orders.
"""
from __future__ import annotations
import os
import sys
from datetime import date, datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as CP
import iron_mind_freshness as FR
import iron_mind_thesis as TH
import iron_mind_trader as TR


# ──────────────────────────────────────────────────────────────────────────────
# 1. Staged batch is ALL-OR-NOTHING at execution (two-key integrity)
# ──────────────────────────────────────────────────────────────────────────────
def test_blocked_batch_refuses_whole_never_subsets(monkeypatch):
    # The all-or-nothing guarantee: when a circuit breaker blocks trading, a chat-staged
    # buy+sell batch must refuse ENTIRELY -- never execute the sells alone (a different
    # trade Alex never approved). 2026-06-18: the daily-loss buy-pause is removed (pig
    # mode), so the breaker that triggers this is now the HALT latch, not -8% day.
    staged = {"id": "111111", "ts": datetime.now(TR.PACIFIC).isoformat(),
              "orders": [
                  {"side": "sell", "ticker": "AVGO", "shares": 2, "reason": "thesis_break"},
                  {"side": "buy", "ticker": "DECK", "notional": 1000,
                   "thesis": "t", "sector": "consumer",
                   "outperform_prob": 0.6, "horizon_days": 180}]}
    # account HALTED -> trading blocked -> the WHOLE batch is refused, sells never fire alone
    state = {"staged_chat_trade": staged, "high_water": 0, "day_open_equity": 30000,
             "halted": True, "halt_reason": "test", "theses": {}}
    monkeypatch.setattr(TR, "_cycle_inflight", lambda: False)
    monkeypatch.setattr(TR, "load_state", lambda: dict(state))
    monkeypatch.setattr(TR, "save_state", lambda s: None)
    monkeypatch.setattr(TR, "market_open_now", lambda: True)
    monkeypatch.setattr(TR, "read_agentic_snapshot", lambda st: {
        "ok": True, "account_number": TR.AGENTIC_ACCOUNT,
        "total_equity": 20000.0, "cash": 5000.0,
        "positions": {"AVGO": {"shares": 5, "price": 1000}}})

    def _no_exec(*a, **k):
        raise AssertionError("nothing may execute from a blocked batch")
    monkeypatch.setattr(TR, "execute_order", _no_exec)
    r = TR.execute_staged_trade("111111")
    assert not r.get("ok"), "blocked batch must refuse the whole thing, never silently subset"


# ──────────────────────────────────────────────────────────────────────────────
# 2. Grade pipeline: NaN can never become an F/exit signal
# ──────────────────────────────────────────────────────────────────────────────
def _dims(**over):
    base = {k: {"score": 80.0} for k in CP.WEIGHTS}
    for k, v in over.items():
        base[k] = v
    return base


def test_nan_dimension_counts_as_insufficient_not_poison():
    comp, integ = CP._composite(_dims(pricing_power={"score": float("nan")}))
    assert comp is not None and 79.0 <= comp <= 81.0, \
        f"NaN dim must drop out, composite from the rest: {comp}"
    assert "pricing_power" in integ["insufficient_dimensions"]
    # inf in a SMALL dim (valuation 0.02) drops out and grades from the rest --
    # the poison-protection: NaN/inf -> insufficient, NEVER an F-poisoned sum.
    comp2, integ2 = CP._composite(_dims(valuation={"score": float("inf")}))
    assert comp2 is not None and 79.0 <= comp2 <= 81.0
    assert "valuation" in integ2["insufficient_dimensions"]
    # inf in reinvestment (0.30) still becomes insufficient (not F-poison), but now
    # the covered-weight gate REFUSES rather than grading on the thin 0.70 leftover
    # (2026-06-16 coverage gate -- the highest-weight dim going dark is not a grade).
    comp3, integ3 = CP._composite(_dims(reinvestment={"score": float("inf")}))
    assert comp3 is None and CP._grade(comp3) != "F"
    assert "reinvestment" in integ3["insufficient_dimensions"]


def test_nan_roic_means_unscoreable_not_graded():
    comp, integ = CP._composite(_dims(roic={"score": float("nan")}))
    assert comp is None, "ROIC NaN == ROIC unscoreable == no composite at all"
    assert "ROIC" in integ.get("composite_refused_reason", "")


def test_grade_of_non_finite_is_unknown_never_f():
    assert CP._grade(float("nan")) == "?"
    assert CP._grade(float("inf")) == "?"
    assert CP._grade(None) == "?"


def test_grade_band_edges_exact():
    for comp, want in ((90.0, "A+"), (89.9, "A"), (85.0, "A"), (84.9, "B+"),
                       (75.0, "B+"), (74.9, "B"), (65.0, "B"), (64.9, "C"),
                       (55.0, "C"), (54.9, "D"), (40.0, "D"), (39.9, "F"),
                       (0.0, "F"), (100.0, "A+")):
        assert CP._grade(comp) == want, f"_grade({comp}) != {want}"


# ──────────────────────────────────────────────────────────────────────────────
# 3. Freshness chokepoint: fail-closed, exact boundaries (the MU 33-month class)
# ──────────────────────────────────────────────────────────────────────────────
def test_unparseable_as_of_is_stale():
    for bad in (None, "", "garbage", "13/45/2026", 12345, {}):
        a = FR.assess(bad, 456)
        assert a["stale"] and a["data_age_days"] is None, \
            f"unparseable as-of {bad!r} must be STALE (fail-closed)"


def test_age_boundary_exact():
    today = date(2026, 6, 11)
    at_limit = FR.assess(date(2025, 3, 12), 456, today=today)      # exactly 456d
    assert not at_limit["stale"], "age == limit is the last fresh day"
    over = FR.assess(date(2025, 3, 11), 456, today=today)          # 457d
    assert over["stale"]


def test_mu_class_33_month_fiscal_is_stale():
    a = FR.assess_class("2023-08-31", "fiscal_annual", today=date(2026, 6, 3))
    assert a["stale"], "the exact MU miss: 33-month-old fiscal data must flag STALE"


def test_unknown_class_fails_loud():
    try:
        FR.assess_class("2026-01-01", "no_such_class")
        assert False, "unknown class must raise, never pick a silent default"
    except KeyError:
        pass


def test_future_dated_not_stale():
    assert not FR.assess("2027-01-01", 10, today=date(2026, 6, 11))["stale"], \
        "clock skew is not staleness"


# ──────────────────────────────────────────────────────────────────────────────
# 4. Sell-reason normalizer: prohibited classes catch variants, prose passes
# ──────────────────────────────────────────────────────────────────────────────
def test_prohibited_classes_catch_case_and_separator_variants():
    prohibited = TH.get_ips().get("prohibited_sell_reasons") or []
    assert "drawdown" in prohibited, "IPS must prohibit drawdown sells"
    # the round-4 finding: "Draw-Down" normalized to "draw_down", which was
    # NOT on the prohibited list -- a hyphen walked past the panic-gate
    for variant, canon in (("DRAWDOWN", "drawdown"), (" drawdown ", "drawdown"),
                           ("Draw-Down", "drawdown"), ("draw down", "drawdown"),
                           ("Panic Selling", "panic"), ("panic-sell", "panic"),
                           ("capitulation", "panic"), ("stop loss", "drawdown"),
                           ("FOMO", "fomo_into_other_name")):
        got = TH._normalize_sell_reason(variant)
        assert got == canon, f"{variant!r} -> {got!r}, want {canon!r}"
        assert canon in prohibited or canon == "fomo_into_other_name" and \
            "fomo_into_other_name" in prohibited, f"{canon} missing from IPS list"


def test_free_prose_thesis_reason_stays_prose():
    n = TH._normalize_sell_reason("kill trigger fired: HBM pricing power lost")
    assert n not in (TH.get_ips().get("prohibited_sell_reasons") or []), \
        "a real thesis-break reason must never normalize into a blocked class"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
