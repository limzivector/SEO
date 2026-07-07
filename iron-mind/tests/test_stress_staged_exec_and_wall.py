"""2026-06-15 stress red-team (lane 3): two real-money holes.

1. DOUBLE-EXECUTION: execute_staged_trade read the staged batch and didn't clear
   it until after a minutes-long execution loop, with no serialization. Two
   concurrent consent messages ("execute" then "send it", or a double-tap) both
   ran the batch -> a 50%-equity buy could become ~100%, a full exit double-sell.
   No LLM misbehavior needed -- ordinary operator behavior on the armed sandbox.
   Fix: _STAGED_EXEC_LOCK serializes; the second caller waits then finds it gone.

2. ROBINHOOD ACCOUNT WALL: _submit_order_to_broker only checked the pinned account
   was non-EMPTY -- an env override (AGENTIC_ACCOUNT_NUMBER) could silently route
   to a REAL account. Now a hard literal pin: a non-sandbox value REFUSES.
"""
from __future__ import annotations
import os
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR
import iron_mind_robinhood as RH


def test_staged_execution_is_serialized(monkeypatch):
    seen = {"max": 0, "cur": 0}
    g = threading.Lock()

    def fake_locked(tid):
        with g:
            seen["cur"] += 1
            seen["max"] = max(seen["max"], seen["cur"])
        time.sleep(0.04)            # simulate the slow execution loop
        with g:
            seen["cur"] -= 1
        return {"ok": True}

    monkeypatch.setattr(TR, "_execute_staged_trade_locked", fake_locked)
    threads = [threading.Thread(target=TR.execute_staged_trade, args=("batch1",)) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert seen["max"] == 1, "staged execution must serialize -- never two batches placing at once"
    print("PASS test_staged_execution_is_serialized")


def test_robinhood_wall_refuses_non_sandbox_account(monkeypatch):
    monkeypatch.setattr(RH, "_execution_enabled", lambda: True)
    monkeypatch.setattr(RH, "_AGENTIC_ACCOUNT", "999999999")   # env override -> a non-sandbox acct
    r = RH._submit_order_to_broker({"ticker": "AAPL", "side": "buy", "notional": 10})
    assert not r.get("ok") and "wall" in r.get("error", "").lower(), \
        "an env-overridden account must REFUSE, never route to a real account"
    print("PASS test_robinhood_wall_refuses_non_sandbox_account")


def test_robinhood_wall_passes_sandbox_then_stops_safely(monkeypatch):
    # the sandbox literal passes the WALL, then halts at robin_stocks import (no live call)
    monkeypatch.setattr(RH, "_execution_enabled", lambda: True)
    monkeypatch.setattr(RH, "_AGENTIC_ACCOUNT", RH._SANDBOX_ACCOUNT_LITERAL)
    monkeypatch.setattr(RH, "_lazy_import_robin_stocks", lambda: None)
    r = RH._submit_order_to_broker({"ticker": "AAPL", "side": "buy", "notional": 10})
    assert not r.get("ok") and "robin_stocks" in r.get("error", ""), \
        "sandbox account clears the wall (then stops at the missing broker lib)"
    print("PASS test_robinhood_wall_passes_sandbox_then_stops_safely")


def test_sub_one_share_buy_places_fractional_market_not_fail():
    # $72.64 of a ~$104 name rounds to <1 WHOLE share. The old build_order_spec
    # returned None here -> execute_order failed "size rounds to <1 share" AFTER
    # Alex consented, silently killing every chat-staged micro-buy (the 2026-06-26
    # DECK/BKNG "send it did nothing" bug). It must now place a FRACTIONAL MARKET
    # buy instead -- the twin of the fractional full-exit sell.
    q = {"bid": 103.90, "ask": 104.00, "last": 103.95}
    spec = TR.build_order_spec({"side": "buy", "ticker": "DECK", "notional": 72.64},
                               TR.AGENTIC_ACCOUNT, "ref-1", q)
    assert spec is not None, "a sub-one-share buy must NOT fail -- it goes fractional"
    assert spec["type"] == "market", "sub-share buy must be a fractional MARKET order"
    assert "limit_price" not in spec, "a fractional market buy carries no limit price"
    frac = float(spec["quantity"])
    assert 0 < frac < 1, f"expected a fractional share qty, got {frac}"
    # Sized off the BUFFERED price so RH's buying-power collar clears on a 100%-of-cash
    # sweep (the actual use case): the order must cost <= the cash on hand, yet still
    # invest ~all of it (sub-$1 dust at most). A raw notional/ask sizing would tip over
    # buying power on the collar and reject -- the exact post-consent failure this fixes.
    cost = frac * q["ask"]
    assert cost <= 72.64, f"fractional buy must cost <= cash on hand, got ${cost:.2f}"
    assert cost >= 72.64 * 0.98, f"must still invest ~all the cash, got ${cost:.2f}"
    print("PASS test_sub_one_share_buy_places_fractional_market_not_fail")


def test_whole_share_buy_still_uses_marketable_limit():
    # A buy big enough for >=1 whole share stays a price-protected marketable LIMIT
    # -- the fractional path must not cannibalize the normal whole-share buy.
    q = {"bid": 103.90, "ask": 104.00, "last": 103.95}
    spec = TR.build_order_spec({"side": "buy", "ticker": "DECK", "notional": 250.00},
                               TR.AGENTIC_ACCOUNT, "ref-2", q)
    assert spec is not None and spec["type"] == "limit" and "limit_price" in spec, \
        "a >=1-share buy stays a marketable LIMIT (price-protected)"
    assert int(spec["quantity"]) == 2, "250 / ~104.4 marketable-limit = 2 whole shares"
    print("PASS test_whole_share_buy_still_uses_marketable_limit")


def test_dust_buy_below_one_dollar_still_refused():
    # Below RH's $1 fractional minimum it's dust -> still None, but now an honest
    # "too small" reject, not a surprise post-consent failure.
    q = {"bid": 103.90, "ask": 104.00, "last": 103.95}
    spec = TR.build_order_spec({"side": "buy", "ticker": "DECK", "notional": 0.50},
                               TR.AGENTIC_ACCOUNT, "ref-3", q)
    assert spec is None, "a sub-$1 dust notional is correctly refused"
    print("PASS test_dust_buy_below_one_dollar_still_refused")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
