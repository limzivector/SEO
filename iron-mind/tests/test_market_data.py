"""Free market-data layer (iron_mind_market_data) — the Finviz Elite replacement.

All network is mocked (hermetic): pins the drop-in contract callers depend on — quote() returns
Finviz-compatible keys, screen_universe() applies the same filter intents and returns only real
US common stock, mcap formatting/band parsing, and fail-safe when a source is down.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pytest

import iron_mind_market_data as M


@pytest.fixture(autouse=True)
def _bypass_disk_cache(monkeypatch):
    # keep these hermetic: never let the real 6h fundamentals cache satisfy a mocked call
    monkeypatch.setattr(M, "_cache_read", lambda *a, **k: None)
    monkeypatch.setattr(M, "_cache_write", lambda *a, **k: None)


def test_fmt_mcap():
    assert M._fmt_mcap(4.72e12) == "4.72T"
    assert M._fmt_mcap(9.6e9) == "9.60B"
    assert M._fmt_mcap(8.5e8) == "850.00M"
    assert M._fmt_mcap(None) == "" and M._fmt_mcap(0) == "" and M._fmt_mcap("x") == ""


def test_mcap_band_tokens_and_raw():
    assert M._mcap_band("midunder", None) == (0, 1e10)
    assert M._mcap_band("small", None) == (3e8, 2e9)
    lo, hi = M._mcap_band(1e9, 5e9)
    assert lo == 1e9 and hi == 5e9


def test_common_ticker_shape():
    assert M._COMMON_RE.fullmatch("NVDA") and M._COMMON_RE.fullmatch("F")
    for bad in ("GS-PD", "BRK.B", "WFC-PZ", "ABCDEF", "SPX7", ""):
        assert not M._COMMON_RE.fullmatch(bad), bad


def test_quote_is_finviz_compatible(monkeypatch):
    monkeypatch.setattr(M, "batch_quotes", lambda syms: {"NVDA": {
        "price": 194.83, "change_pct": -1.39, "market_cap": 4.72e12, "pe": 29.84,
        "shares": 2.4e10, "name": "NVIDIA", "volume": 1000, "avg_volume": 900, "_src": "yahoo_batch"}})
    q = M.quote("NVDA")
    assert q["Ticker"] == "NVDA" and q["Price"] == "194.83" and q["Change"] == "-1.39%"
    assert q["Market Cap"] == "4.72T" and q["P/E"] == "29.84"
    assert q["_market_cap_usd"] == 4.72e12


def test_quote_errors_when_unpriceable(monkeypatch):
    monkeypatch.setattr(M, "batch_quotes", lambda syms: {})
    assert "_error" in M.quote("ZZZZ")
    assert "_error" in M.quote("")


def test_screen_filters_common_stock_and_band(monkeypatch):
    # Universe: one real common (AGX), one preferred (GS-PD), one OTC foreign (RYLBF).
    monkeypatch.setattr(M, "get_universe", lambda force=False: [
        {"ticker": "AGX", "cik": 1, "title": "Argan"},
        {"ticker": "GS-PD", "cik": 2, "title": "GS pref"},
        {"ticker": "RYLBF", "cik": 3, "title": "Royal OTC"},
        {"ticker": "BIGCO", "cik": 4, "title": "Too Big"},
    ])
    # SEC frames: all pass the fundamental gate (empty filters -> no gate anyway)
    monkeypatch.setattr(M, "_latest_frame", lambda *a, **k: {})
    # Yahoo batch: AGX in-band EQUITY; BIGCO out of band; RYLBF OTC (excluded by shape anyway)
    monkeypatch.setattr(M, "batch_quotes", lambda syms: {
        "AGX": {"price": 90.0, "market_cap": 9.9e9, "pe": 62.1, "quote_type": "EQUITY",
                "exch": "NYSE", "name": "Argan"},
        "BIGCO": {"price": 500.0, "market_cap": 5e11, "pe": 30, "quote_type": "EQUITY",
                  "exch": "NasdaqGS", "name": "Too Big"},
    })
    r = M.screen_universe({"market_cap_min": "midunder"}, max_results=50)  # midunder = <=10B
    tks = [row["Ticker"] for row in r["tickers"]]
    assert "AGX" in tks                       # real mid-cap common -> kept
    assert "GS-PD" not in tks                 # preferred -> filtered by ticker shape
    assert "RYLBF" not in tks                 # OTC foreign -> shape/quote filtered
    assert "BIGCO" not in tks                 # $500B > 10B band -> filtered


def test_screen_fail_safe_when_universe_down(monkeypatch):
    monkeypatch.setattr(M, "get_universe", lambda force=False: [])
    r = M.screen_universe({}, max_results=10)
    assert "_error" in r and r["tickers"] == []


# ── Live fundamentals + dark-feed detection (2026-07-04 MU false-F fix) ─────────
def test_live_fundamentals_maps_yahoo_to_finviz_keys(monkeypatch):
    fixture = {
        "financialData": {"grossMargins": {"raw": 0.72}, "profitMargins": {"raw": 0.55},
                          "operatingMargins": {"raw": 0.40}, "returnOnEquity": {"raw": 0.66}},
        "earningsTrend": {"trend": [{"period": "+1y", "growth": {"raw": 1.04}},
                                     {"period": "0q", "growth": {"raw": 0.09}}]},
    }
    monkeypatch.setattr(M, "_yahoo_quote_summary", lambda t: fixture)
    lf = M.live_fundamentals("MU")
    assert lf["EPS Growth Next Year"] == "104.00%"        # the override's key forward gate
    assert lf["Gross Margin"] == "72.00%" and lf["Profit Margin"] == "55.00%"
    assert lf["Operating Margin"] == "40.00%"             # op<=gross -> passes sanity
    assert lf["Return on Invested Capital"] == "66.00%"   # ROE as ROIC proxy


def test_live_fundamentals_drops_impossible_operating_margin(monkeypatch):
    monkeypatch.setattr(M, "_yahoo_quote_summary", lambda t: {
        "financialData": {"grossMargins": {"raw": 0.72}, "operatingMargins": {"raw": 0.80}}})
    lf = M.live_fundamentals("X")
    assert "Operating Margin" not in lf                   # op(80) > gross(72) -> dropped as noise


def test_live_fundamentals_fail_open(monkeypatch):
    monkeypatch.setattr(M, "_yahoo_quote_summary", lambda t: None)
    assert M.live_fundamentals("X") == {}                 # feed dark -> {}, never fabricates


def test_quote_deep_merges_fundamentals(monkeypatch):
    monkeypatch.setattr(M, "batch_quotes", lambda syms: {"MU": {"price": 130.0, "market_cap": 1.4e11, "pe": 20, "name": "Micron"}})
    monkeypatch.setattr(M, "live_fundamentals", lambda t: {"EPS Growth Next Year": "104.00%", "Profit Margin": "55.00%"})
    q = M.quote("MU")
    assert q["Price"] == "130.00" and q["EPS Growth Next Year"] == "104.00%" and q["_live_fundamentals"] is True
    q2 = M.quote("MU", deep=False)
    assert "EPS Growth Next Year" not in q2               # deep=False skips the fundamentals call
