"""2026-06-16 — Robinhood OAuth as the household source of truth.

apply_oauth_book() persists a live OAuth positions pull (all 3 accounts) to the
book cache (main+roth) + agentic sleeve; _sync_portfolio_from_rh prefers that fresh
cache over the legacy robin_stocks login. HARD-validated so a partial/empty pull
can never wipe the book. Fully isolated -- every file path is redirected to tmp,
the price overlay is stubbed; this test NEVER touches live data (incident lesson).
"""
from __future__ import annotations
import os
import sys
import json

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_wealth as W


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(W, "PORTFOLIO_F", str(tmp_path / "portfolio.json"))
    monkeypatch.setattr(W, "OAUTH_HOLDINGS_F", str(tmp_path / "oauth_holdings.json"))
    monkeypatch.setattr(W, "AGENTIC_SLEEVE_F", str(tmp_path / "agentic_sleeve.json"))
    if hasattr(W, "_finviz_bulk_prices"):
        monkeypatch.setattr(W, "_finviz_bulk_prices", lambda t: {})
    W._RH_SYNC_FAIL_TS = 0.0
    # Reset the 10s sync-dedup cache too -- otherwise a PRIOR test file's _sync
    # result (e.g. source='robinhood_live') leaks in and this test reads the cached
    # verdict instead of recomputing (cross-file ordering pollution, 2026-06-17).
    if hasattr(W, "_LAST_SYNC_TS"):
        W._LAST_SYNC_TS = 0.0
    if hasattr(W, "_LAST_SYNC_RESULT"):
        W._LAST_SYNC_RESULT = None
    yield


_PULL = {
    "accounts": [
        {"account_number": "5QV64666", "type": "individual", "buying_power": 6.83},
        {"account_number": "841606585", "type": "roth", "buying_power": 0.0},
        {"account_number": "440425833", "type": "agentic", "buying_power": 563.72},
    ],
    "positions": [
        {"ticker": "NVDA", "shares": 273.0, "account": "individual", "average_buy_price": 175.95, "market_value": 56000.0},
        {"ticker": "NVDA", "shares": 5.0, "account": "roth", "average_buy_price": 180.0, "market_value": 1037.0},
        {"ticker": "AMZN", "shares": 197.0, "account": "individual", "average_buy_price": 183.59, "market_value": 48000.0},
        {"ticker": "IBIT", "shares": 100.0, "account": "roth", "average_buy_price": 50.0, "market_value": 6000.0},
        {"ticker": "DECK", "shares": 300.0, "account": "agentic", "average_buy_price": 100.0, "market_value": 33000.0},
    ],
}


def test_apply_oauth_book_splits_and_aggregates():
    r = W.apply_oauth_book(_PULL)
    assert r["ok"] and r["agentic_tickers"] == 1
    # book cache has main+roth (NVDA aggregated across both accounts), NOT agentic
    cache = json.load(open(W.OAUTH_HOLDINGS_F))
    H = cache["holdings"]
    assert set(H) == {"NVDA", "AMZN", "IBIT"}
    assert round(H["NVDA"]["shares"], 0) == 278   # 273 + 5 across individual+roth
    assert {a["type"] for a in H["NVDA"]["accounts"]} == {"taxable", "roth_ira"}
    assert cache["source"] == "robinhood_oauth_mcp"
    # agentic went to the sleeve
    sleeve = json.load(open(W.AGENTIC_SLEEVE_F))
    assert [p["ticker"] for p in sleeve["positions"]] == ["DECK"]


def test_apply_oauth_book_refuses_empty():
    assert W.apply_oauth_book({"positions": []})["ok"] is False
    assert W.apply_oauth_book({})["ok"] is False
    # agentic-only (no main/roth) must refuse -- never wipe the book
    only_agentic = {"positions": [{"ticker": "X", "shares": 1, "account": "agentic"}]}
    assert W.apply_oauth_book(only_agentic)["ok"] is False


def test_read_fresh_oauth_holdings_age_gate():
    W.apply_oauth_book(_PULL)
    assert W._read_fresh_oauth_holdings(max_age_h=6) is not None
    # tamper the timestamp to be old -> rejected
    cache = json.load(open(W.OAUTH_HOLDINGS_F))
    cache["as_of"] = "2020-01-01T00:00:00-08:00"
    json.dump(cache, open(W.OAUTH_HOLDINGS_F, "w"))
    assert W._read_fresh_oauth_holdings(max_age_h=6) is None


def test_sync_prefers_oauth_over_robinstocks(monkeypatch):
    # populate the OAuth cache, then ensure _sync uses it and NEVER calls robin_stocks
    W.apply_oauth_book(_PULL)
    import types
    called = {"rh": 0}
    def _rh_holdings():
        called["rh"] += 1
        return {"ok": True, "holdings": {}}
    monkeypatch.setitem(sys.modules, "iron_mind_robinhood",
                        types.SimpleNamespace(rh_credentials_present=lambda: True,
                                              rh_holdings=_rh_holdings))
    r = W._sync_portfolio_from_rh()
    assert r["ok"] and r["source"] == "robinhood_oauth_mcp"
    assert called["rh"] == 0   # robin_stocks NOT touched -- OAuth is the source of truth
    book = json.load(open(W.PORTFOLIO_F))
    assert {p["ticker"] for p in book["positions"]} == {"NVDA", "AMZN", "IBIT"}


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
