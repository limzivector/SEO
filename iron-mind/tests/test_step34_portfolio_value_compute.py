"""
tests/test_step34_portfolio_value_compute.py -- Step 34 regression suite.

Locks the /portfolio listing value compute against the 2026-05-26
11:02 PT zero-everything bug:
  - All-known prices -> all positions show real market_value
  - One missing price -> that position shows "no quote", others show real
  - String price -> coerced to float
  - 0 shares -> $0 (truly zero); no shares + no quote -> "no quote"
  - Total = sum of known position values + cash
  - Replay of 11:02 incident produces useful output, not all zeros
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_commands as CMD
import iron_mind_quote_cache_31 as QC


# ─── Per-test isolation: tempdir portfolio.json + quote cache ──────────────

class _IsolatedFixture:
    """Redirect portfolio.json + Step 31 quote cache to tempdir. Restores
    on exit. Allows seeding portfolio.json + cache with controlled data."""

    def __init__(self, portfolio_data, cache_data=None):
        self.portfolio_data = portfolio_data
        self.cache_data = cache_data or {}
        self._tmp = None
        self._orig_cache_path = None
        self._orig_rl_dir = None
        self._orig_memo = None
        self._orig_memo_ts = None
        self.portfolio_path = None

    def __enter__(self):
        self._tmp = tempfile.mkdtemp(prefix="step34_pl_")
        # Portfolio.json
        self.portfolio_path = os.path.join(self._tmp, "portfolio.json")
        with open(self.portfolio_path, "w", encoding="utf-8") as fh:
            json.dump(self.portfolio_data, fh)
        # Step 31 quote cache
        self._orig_cache_path = QC.CACHE_PATH
        self._orig_rl_dir = QC.RATE_LIMIT_LOG_DIR
        self._orig_memo = QC._DISK_MEMO
        self._orig_memo_ts = QC._DISK_MEMO_TS
        QC.CACHE_PATH = os.path.join(self._tmp, "quote_cache.json")
        QC.RATE_LIMIT_LOG_DIR = os.path.join(self._tmp, "rate_limits")
        QC._DISK_MEMO = {}
        QC._DISK_MEMO_TS = 0.0
        # 2026-06-09: the Step-0 in-memory fast cache leaked quotes from earlier
        # tests/real fetches into the fixture -- prices came from the warm memo
        # instead of the seeded cache (the step34 failure cluster).
        QC._finviz_cache.clear()
        # Seed cache entries (each must be a quote dict)
        for ticker, quote in self.cache_data.items():
            QC.set_cached_quote(ticker, quote)
        return self

    def __exit__(self, *_exc):
        QC.CACHE_PATH = self._orig_cache_path
        QC.RATE_LIMIT_LOG_DIR = self._orig_rl_dir
        QC._DISK_MEMO = self._orig_memo
        QC._DISK_MEMO_TS = self._orig_memo_ts
        QC._finviz_cache.clear()
        try:
            for root, dirs, files in os.walk(self._tmp, topdown=False):
                for f in files:
                    os.unlink(os.path.join(root, f))
                for d in dirs:
                    os.rmdir(os.path.join(root, d))
            os.rmdir(self._tmp)
        except Exception:
            pass


def _portfolio(positions, *, cash=1193):
    """Build a portfolio.json-shaped dict from a positions list."""
    return {
        "_meta": {"last_updated": "2026-05-26",
                   "note": "shares + avg_cost only; market_value runtime"},
        "summary": {
            "total_value": 0,  # not used by Step 34 (handler recomputes)
            "buying_power": cash,
            "cost_basis_total": 0,
            "unrealized_gain_total": 0,
            "unrealized_return_pct": 0,
        },
        "positions": positions,
        "trade_history": [],
        "market_notes": {},
    }


def _pos(ticker, shares, *, avg_cost=100.0, account="taxable"):
    return {
        "ticker": ticker, "shares": shares, "avg_cost": avg_cost,
        "current_price": None, "market_value": None,
        "account": account, "last_updated": "2026-05-26",
    }


# ═════════════════════════════════════════════════════════════════════════════
# 1. All-known prices: positions show real values, no zeros
# ═════════════════════════════════════════════════════════════════════════════

def test_portfolio_value_with_all_prices_known():
    portfolio = _portfolio([
        _pos("NVDA", 272.88, avg_cost=169.18),
        _pos("AMZN", 188.25, avg_cost=181.38),
        _pos("TSM", 109.78, avg_cost=337.49),
    ])
    cache = {
        "NVDA": {"Price": "215.33"},
        "AMZN": {"Price": "240.50"},
        "TSM":  {"Price": "200.00"},
    }
    with _IsolatedFixture(portfolio, cache) as fx:
        result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    assert result["positions_without_quote"] == 0, (
        f"all quotes known, but some marked no_quote: {result!r}"
    )
    assert result["positions_with_quote"] == 3
    # Total equity = 272.88*215.33 + 188.25*240.50 + 109.78*200.00
    expected = round(272.88 * 215.33 + 188.25 * 240.50
                     + 109.78 * 200.00, 2)
    assert abs(result["total_equity"] - expected) < 0.5, (
        f"total_equity off: got {result['total_equity']}, expected {expected}"
    )
    # No position has $0 market_value
    for p in result["positions"]:
        assert p["market_value"] > 0, (
            f"{p['ticker']} has zero market_value despite known price"
        )
    print(f"PASS test_portfolio_value_with_all_prices_known "
          f"(equity=${result['total_equity']:,.2f})")


# ═════════════════════════════════════════════════════════════════════════════
# 2. One missing price: surfaces "no quote", others compute fine
# ═════════════════════════════════════════════════════════════════════════════

def test_portfolio_value_with_one_price_missing():
    portfolio = _portfolio([
        _pos("NVDA", 272.88),
        _pos("AMZN", 188.25),
        _pos("TSM", 109.78),
        _pos("AVGO", 95.44),
    ])
    # Only 3 of 4 in cache; AVGO missing
    cache = {
        "NVDA": {"Price": "215.33"},
        "AMZN": {"Price": "240.50"},
        "TSM":  {"Price": "200.00"},
    }
    # Override finviz call to also fail for AVGO to prevent live fetch
    def fake_fetch(ticker, max_age_sec=300, _finviz_fn=None):
        # Use the cache only; don't fall through to live finviz
        cached = QC.get_cached_quote(ticker, max_age_sec=max_age_sec)
        return cached  # returns None for AVGO

    # Monkey-patch the cache fetch
    orig = QC.fetch_quote_cached
    QC.fetch_quote_cached = fake_fetch
    try:
        with _IsolatedFixture(portfolio, cache) as fx:
            result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    finally:
        QC.fetch_quote_cached = orig

    assert result["positions_with_quote"] == 3
    assert result["positions_without_quote"] == 1
    # Find AVGO
    avgo = next(p for p in result["positions"] if p["ticker"] == "AVGO")
    assert not avgo["has_quote"]
    assert avgo["market_value"] is None, (
        f"AVGO market_value should be None (no quote), got "
        f"{avgo['market_value']}"
    )
    assert avgo["no_quote_reason"] is not None
    # The other 3 have real values
    for tk in ("NVDA", "AMZN", "TSM"):
        p = next(p for p in result["positions"] if p["ticker"] == tk)
        assert p["has_quote"]
        assert p["market_value"] > 0
    # Total = sum of 3 known, not zero
    assert result["total_equity"] > 0
    print(f"PASS test_portfolio_value_with_one_price_missing "
          f"(equity=${result['total_equity']:,.2f} from 3 of 4)")


# ═════════════════════════════════════════════════════════════════════════════
# 3. String price coerced to float
# ═════════════════════════════════════════════════════════════════════════════

def test_portfolio_value_handles_string_price():
    portfolio = _portfolio([_pos("NVDA", 100)])
    cache = {"NVDA": {"Price": "216.82"}}  # explicit string
    with _IsolatedFixture(portfolio, cache) as fx:
        result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    nvda = next(p for p in result["positions"] if p["ticker"] == "NVDA")
    assert nvda["has_quote"]
    assert abs(nvda["market_value"] - 21682.0) < 0.5, (
        f"100 * 216.82 should be ~21682, got {nvda['market_value']}"
    )
    print("PASS test_portfolio_value_handles_string_price")


# ═════════════════════════════════════════════════════════════════════════════
# 4. Listing uses same compute as audit pipeline (Step 31 cache)
# ═════════════════════════════════════════════════════════════════════════════

def test_listing_uses_step31_quote_cache():
    """Both paths share the Step 31 cache. If cache is warm, both
    produce the same prices for the same tickers."""
    portfolio = _portfolio([_pos("NVDA", 100)])
    cache = {"NVDA": {"Price": "215.33"}}
    with _IsolatedFixture(portfolio, cache) as fx:
        listing = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
        # Both call QC.get_cached_quote("NVDA")
        cached_direct = QC.get_cached_quote("NVDA")
    nvda_listing = next(p for p in listing["positions"]
                         if p["ticker"] == "NVDA")
    # Listing's price came from the same cache
    assert cached_direct["Price"] == "215.33"
    assert nvda_listing["current_price"] == 215.33
    print("PASS test_listing_uses_step31_quote_cache")


# ═════════════════════════════════════════════════════════════════════════════
# 5. Zero shares → $0; missing quote → "no quote"
# ═════════════════════════════════════════════════════════════════════════════

def test_zero_shares_excluded_from_listing():
    """Positions with 0 shares are filtered out (not displayed). Only
    real positions appear -- avoids confusing operator with 0-share rows."""
    portfolio = _portfolio([
        _pos("NVDA", 100),
        _pos("DELETED_TICKER", 0),  # 0 shares
    ])
    cache = {"NVDA": {"Price": "215.33"}}
    with _IsolatedFixture(portfolio, cache) as fx:
        result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    tickers = [p["ticker"] for p in result["positions"]]
    assert "NVDA" in tickers
    assert "DELETED_TICKER" not in tickers, (
        "0-share positions should be excluded from listing"
    )
    print("PASS test_zero_shares_excluded_from_listing")


# ═════════════════════════════════════════════════════════════════════════════
# 6. Total = sum(positions) + cash within rounding
# ═════════════════════════════════════════════════════════════════════════════

def test_total_value_matches_position_sum_plus_cash():
    portfolio = _portfolio([
        _pos("NVDA", 100),
        _pos("AMZN", 50),
    ], cash=1193)
    cache = {
        "NVDA": {"Price": "200.00"},
        "AMZN": {"Price": "100.00"},
    }
    with _IsolatedFixture(portfolio, cache) as fx:
        result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    expected_equity = 100 * 200 + 50 * 100
    expected_total = expected_equity + 1193
    assert abs(result["total_equity"] - expected_equity) < 0.5
    assert abs(result["total_value"] - expected_total) < 0.5
    assert abs(result["total_cash"] - 1193) < 0.5
    # Sum of position market values matches total_equity
    sum_mv = sum(p["market_value"] for p in result["positions"]
                  if p["has_quote"])
    assert abs(sum_mv - result["total_equity"]) < 0.5
    print(f"PASS test_total_value_matches_position_sum_plus_cash "
          f"(equity=${result['total_equity']:,.0f} cash=${result['total_cash']:,.0f})")


# ═════════════════════════════════════════════════════════════════════════════
# 7. No silent None propagation: missing price never becomes $0
# ═════════════════════════════════════════════════════════════════════════════

def test_no_silent_zero_on_missing_price():
    """The pre-Step-34 bug: None price * shares silently evaluated to 0
    via 'or 0' fallback. Now missing prices must surface as 'no quote',
    never as $0 market_value."""
    portfolio = _portfolio([
        _pos("NVDA", 100),
        _pos("AMZN", 100),
    ])
    cache = {"NVDA": {"Price": "215.33"}}  # AMZN missing
    def fake_fetch(ticker, max_age_sec=300, _finviz_fn=None):
        return QC.get_cached_quote(ticker, max_age_sec=max_age_sec)
    orig = QC.fetch_quote_cached
    QC.fetch_quote_cached = fake_fetch
    try:
        with _IsolatedFixture(portfolio, cache) as fx:
            result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    finally:
        QC.fetch_quote_cached = orig

    amzn = next(p for p in result["positions"] if p["ticker"] == "AMZN")
    assert amzn["market_value"] is None, (
        f"AMZN with no quote must have market_value=None, "
        f"got {amzn['market_value']} (silent zero bug)"
    )
    assert amzn["market_value"] != 0, (
        "AMZN must NOT have market_value=0 when quote is missing -- "
        "that's the 11:02 incident bug"
    )
    print("PASS test_no_silent_zero_on_missing_price")


# ═════════════════════════════════════════════════════════════════════════════
# 8. Replay 2026-05-26 11:02 PT incident: empty cache → useful output
# ═════════════════════════════════════════════════════════════════════════════

def test_replays_2026_05_26_11_02_incident():
    """The reported failure: portfolio.json loads, quotes are all
    unavailable (cold cache or rate-limited), pre-Step-34 handler
    showed all $0. Post-Step-34: positions show 'no quote' marker,
    operator can distinguish from real zero values."""
    portfolio = _portfolio([
        _pos("BTC", 0.2230988, avg_cost=59479.86),
        _pos("NVDA", 272.88, avg_cost=169.18),
        _pos("AMZN", 188.25, avg_cost=181.38),
    ])
    # Empty cache: NO quotes available
    def empty_fetch(ticker, max_age_sec=300, _finviz_fn=None):
        return None
    orig = QC.fetch_quote_cached
    QC.fetch_quote_cached = empty_fetch
    # Also stub the BTC spot helper to return None
    try:
        import iron_mind_compounder as _CMP
        orig_btc = _CMP._get_btc_spot_price_28d
        _CMP._get_btc_spot_price_28d = lambda: None
    except Exception:
        orig_btc = None
    try:
        with _IsolatedFixture(portfolio) as fx:
            result = CMD._compute_portfolio_listing_34(path=fx.portfolio_path)
    finally:
        QC.fetch_quote_cached = orig
        if orig_btc is not None:
            _CMP._get_btc_spot_price_28d = orig_btc

    # All 3 positions should be marked no_quote
    assert result["positions_without_quote"] == 3
    assert result["positions_with_quote"] == 0
    # total_equity is 0 because nothing has a quote, but no SHARES
    # are dropped to zero -- operator can see them
    for p in result["positions"]:
        assert not p["has_quote"]
        assert p["market_value"] is None, (
            f"{p['ticker']} should have market_value=None, "
            f"got {p['market_value']}"
        )
        assert p["shares"] > 0  # share counts preserved
        assert p["no_quote_reason"] is not None
    # Total equity is 0 (genuinely no value computable), but cash is real
    assert result["total_cash"] > 0  # buying_power = 1193 from fixture
    print("PASS test_replays_2026_05_26_11_02_incident "
          f"(3 no-quote positions, share counts preserved)")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_portfolio_value_with_all_prices_known,
        test_portfolio_value_with_one_price_missing,
        test_portfolio_value_handles_string_price,
        test_listing_uses_step31_quote_cache,
        test_zero_shares_excluded_from_listing,
        test_total_value_matches_position_sum_plus_cash,
        test_no_silent_zero_on_missing_price,
        test_replays_2026_05_26_11_02_incident,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            failed += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
            failed += 1
    print(f"\nTotal: {passed} passed, {failed} failed (of {len(tests)})")
    sys.exit(0 if failed == 0 else 1)
