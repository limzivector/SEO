"""2026-06-14 -- the live portfolio total must not be moved by a Finviz glitch.

The wealth portfolio (the number Alex actually sees) priced each holding from a
bulk Finviz quote with NO cross-check -- even though the broker's own implied
price (rh_equity/shares, a genuinely independent source) was already in hand. A
single Finviz glitch (wrong symbol, missed split, decimal error) would move the
total unchecked. _reconcile_holding_price adds a conservative guard: trust the
fresher Finviz quote unless it's >35% off the broker, which is almost never a
real intraday move on a held name -- then trust the broker and flag it.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_wealth as W


def test_finviz_used_when_it_agrees_with_broker():
    px, src = W._reconcile_holding_price(105.0, 100.0)   # 5% drift, fine
    assert px == 105.0 and src == "finviz_live"
    print("PASS test_finviz_used_when_it_agrees_with_broker")


def test_broker_wins_on_large_divergence():
    # Finviz 2x the broker -> glitch; use the broker (executable truth)
    px, src = W._reconcile_holding_price(200.0, 100.0)
    assert px == 100.0 and src == "broker_finviz_divergence"
    # and the other direction (Finviz half the broker)
    px2, src2 = W._reconcile_holding_price(50.0, 100.0)
    assert px2 == 100.0 and src2 == "broker_finviz_divergence"
    print("PASS test_broker_wins_on_large_divergence")


def test_just_under_threshold_keeps_finviz():
    # 34% gap stays on Finviz; just over flips to broker
    px, src = W._reconcile_holding_price(134.0, 100.0)
    assert src == "finviz_live"
    px2, src2 = W._reconcile_holding_price(136.0, 100.0)
    assert src2 == "broker_finviz_divergence"
    print("PASS test_just_under_threshold_keeps_finviz")


def test_finviz_missing_falls_back_to_broker():
    px, src = W._reconcile_holding_price(None, 100.0)
    assert px == 100.0 and src == "robinhood_cache"
    px2, src2 = W._reconcile_holding_price(0, 100.0)
    assert px2 == 100.0 and src2 == "robinhood_cache"
    print("PASS test_finviz_missing_falls_back_to_broker")


def test_no_broker_uses_finviz_alone():
    px, src = W._reconcile_holding_price(100.0, None)
    assert px == 100.0 and src == "finviz_live"
    print("PASS test_no_broker_uses_finviz_alone")


def test_both_missing_is_zero():
    px, src = W._reconcile_holding_price(None, None)
    assert px == 0.0 and src == "robinhood_cache"
    print("PASS test_both_missing_is_zero")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
