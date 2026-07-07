"""2026-06-14 -- reconcile_price must cross-check GENUINELY INDEPENDENT sources.

The bug: reconcile_price's two legs were Finviz real-time and "FMP" EOD, but
fmp_historical_prices is Finviz-PRIMARY, so both legs were Finviz. "AGREE" meant
"Finviz agrees with Finviz" -- always true, zero information. On 2026-06-13 that
false confidence let the contradiction oracle try to "correct" a correct,
broker-confirmed MU quote (~$985) with a memorized real-world level (~$100).

The fix: leg B is now the Robinhood broker (independent of Finviz/FMP); FMP-direct
is a last-ditch filler only. These pins lock the independence in.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as F


def _patch(monkey_finviz, monkey_broker, monkey_fmp):
    """Replace the three leg-fetchers with deterministic stubs."""
    F.finviz_quote = lambda t: ({"Price": str(monkey_finviz)}
                                if monkey_finviz is not None else {"_error": "down"})
    F._broker_price = lambda t: monkey_broker
    F._fmp_eod_price = lambda t: monkey_fmp


def _restore(saved):
    F.finviz_quote, F._broker_price, F._fmp_eod_price = saved


def _save():
    return (F.finviz_quote, F._broker_price, F._fmp_eod_price)


def test_agree_uses_two_independent_legs():
    saved = _save()
    try:
        _patch(981.61, 989.46, None)        # finviz vs broker, ~0.79% apart
        rc = F.reconcile_price("MU", max_delta_pct=1.0)
        assert rc["verdict"] == "AGREE"
        # the decisive pin: the two legs are NOT both Finviz
        assert {rc["source_a"], rc["source_b"]} == {"finviz", "broker"}
        assert abs(rc["agreed_price"] - 985.535) < 0.1
        assert rc["broker_price"] == 989.46
    finally:
        _restore(saved)
    print("PASS test_agree_uses_two_independent_legs")


def test_disagree_flags_non_broker_and_keeps_broker_truth():
    saved = _save()
    try:
        _patch(100.0, 985.0, None)          # finviz wildly off, broker is truth
        rc = F.reconcile_price("MU", max_delta_pct=1.0)
        assert rc["verdict"] == "DISAGREE"
        assert rc["agreed_price"] is None           # no blended mid on disagree
        assert rc["stale_source"] == "finviz"       # broker is the executable truth
        # live_price (which calls the real reconcile) must still surface the
        # broker's executable price rather than a None/blended value.
        px, src = F.live_price("MU")
        assert px == 985.0 and src == "robinhood"
    finally:
        _restore(saved)
    print("PASS test_disagree_flags_non_broker_and_keeps_broker_truth")


def test_only_finviz_is_one_source_not_false_agree():
    saved = _save()
    try:
        _patch(205.19, None, None)          # broker + fmp down
        rc = F.reconcile_price("NVDA")
        assert rc["verdict"] == "ONE_SOURCE_ONLY"
        assert rc["agreed_price"] == 205.19
        assert rc["source_a"] == "finviz"
    finally:
        _restore(saved)
    print("PASS test_only_finviz_is_one_source_not_false_agree")


def test_fmp_fills_in_as_independent_leg_when_broker_down():
    saved = _save()
    try:
        _patch(291.13, None, 291.50)        # broker down, FMP-direct fills leg B
        rc = F.reconcile_price("AAPL", max_delta_pct=1.0)
        assert rc["verdict"] == "AGREE"
        assert {rc["source_a"], rc["source_b"]} == {"finviz", "fmp"}
        assert rc["fmp_price"] == 291.50
    finally:
        _restore(saved)
    print("PASS test_fmp_fills_in_as_independent_leg_when_broker_down")


def test_all_sources_down_is_no_data():
    saved = _save()
    try:
        _patch(None, None, None)
        rc = F.reconcile_price("ZZZZ")
        assert rc["verdict"] == "NO_DATA"
        assert rc["agreed_price"] is None
        px, src = F.live_price("ZZZZ")
        assert px is None and src is None
    finally:
        _restore(saved)
    print("PASS test_all_sources_down_is_no_data")


def test_broker_only_survives():
    saved = _save()
    try:
        _patch(None, 989.46, None)          # only the broker answers
        rc = F.reconcile_price("MU")
        assert rc["verdict"] == "ONE_SOURCE_ONLY"
        assert rc["agreed_price"] == 989.46
        assert rc["broker_price"] == 989.46
    finally:
        _restore(saved)
    print("PASS test_broker_only_survives")


def test_stale_finviz_quote_is_flagged_not_passed_as_current():
    # 2026-06-15: QC31 returns a 429-fallback quote marked stale=True. It must
    # NOT be reconciled as a current leg; only as a FLAGGED last-ditch fallback.
    saved = (F.finviz_quote, F._broker_price, F._fmp_eod_price)
    try:
        F.finviz_quote = lambda t: {"Price": "100.00", "stale": True}
        F._broker_price = lambda t: None
        F._fmp_eod_price = lambda t: None
        rc = F.reconcile_price("X")
        assert rc["stale"] is True and rc["source_a"] == "finviz_stale"
        px, src = F.live_price("X")
        assert px == 100.0 and src.endswith(":STALE"), \
            "a stale fallback price must be flagged STALE, never sold as current"
    finally:
        F.finviz_quote, F._broker_price, F._fmp_eod_price = saved
    print("PASS test_stale_finviz_quote_is_flagged_not_passed_as_current")


def test_fresh_broker_beats_a_stale_finviz_leg():
    saved = (F.finviz_quote, F._broker_price, F._fmp_eod_price)
    try:
        F.finviz_quote = lambda t: {"Price": "100.00", "stale": True}
        F._broker_price = lambda t: 99.0       # fresh, independent
        F._fmp_eod_price = lambda t: None
        rc = F.reconcile_price("X")
        assert rc["stale"] is False and rc["agreed_price"] == 99.0, \
            "a stale finviz quote must never blend into the price; broker wins"
    finally:
        F.finviz_quote, F._broker_price, F._fmp_eod_price = saved
    print("PASS test_fresh_broker_beats_a_stale_finviz_leg")


def test_nan_inf_negative_never_become_a_price():
    # 2026-06-15 red-team: a non-finite/<=0 leg must be rejected, never returned
    # as a confident agreed_price on the ONE_SOURCE_ONLY path.
    assert F._finite_pos("nan") is None
    assert F._finite_pos("inf") is None
    assert F._finite_pos(float("nan")) is None
    assert F._finite_pos(-5.0) is None and F._finite_pos(0) is None
    assert F._finite_pos("205.19") == 205.19
    print("PASS test_nan_inf_negative_never_become_a_price")


def test_lone_nan_finviz_is_no_data_not_a_confident_price():
    saved = (F.finviz_quote, F._broker_price, F._fmp_eod_price)
    try:
        F.finviz_quote = lambda t: {"Price": "nan"}    # garbage, all else down
        F._broker_price = lambda t: None
        F._fmp_eod_price = lambda t: None
        rc = F.reconcile_price("X")
        assert rc["verdict"] == "NO_DATA" and rc["agreed_price"] is None, \
            "a NaN-only leg must be NO_DATA, never a confident NaN price"
        px, src = F.live_price("X")
        assert px is None and src is None
    finally:
        F.finviz_quote, F._broker_price, F._fmp_eod_price = saved
    print("PASS test_lone_nan_finviz_is_no_data_not_a_confident_price")


def test_negative_broker_price_rejected():
    saved = (F.finviz_quote, F._broker_price, F._fmp_eod_price)
    try:
        F.finviz_quote = lambda t: {"_error": "down"}
        F._broker_price = lambda t: -12.0             # garbage broker read
        F._fmp_eod_price = lambda t: None
        rc = F.reconcile_price("X")
        assert rc["verdict"] == "NO_DATA" and rc["agreed_price"] is None
    finally:
        F.finviz_quote, F._broker_price, F._fmp_eod_price = saved
    print("PASS test_negative_broker_price_rejected")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
