"""
tests/test_step25_data_source_priority.py -- Step 25 regression suite.

Locks in:
  - iron_mind_capital_alloc_cache.py disk cache: load/save/evict, TTL
    expiry, path injection for tests (F4 discipline).
  - fmp_capital_allocation reads disk cache when in-memory misses;
    writes disk cache after successful network fetch (XBRL or FMP).
  - The 2026-05-25 17:58 PT 17-of-15 INSUFFICIENT_DATA failure can't
    recur as long as the disk cache survives restart.

HONEST SCOPE NOTE (see 2026-05-25_step25_data_source_audit.md):
The spec asked for a Finviz-first source-priority refactor and 7
tests around it. The audit found the architecture is ALREADY
SEC-first FMP-fallback (Phase 2A.29.16), and Finviz Elite's CSV
export endpoint Iron Mind uses returns CURRENT snapshot only --
not 5-year historical fundamentals. The genuine root cause of
Alex's 429 cascade was the IN-MEMORY-ONLY cache evaporating on
restart plus burst parallelism, not source ordering. These tests
cover the actual fix shipped.

Tests (7):
  1. test_disk_cache_load_returns_none_for_miss
  2. test_disk_cache_save_then_load_round_trip
  3. test_disk_cache_expires_after_ttl
  4. test_disk_cache_isolated_path_for_tests
  5. test_fmp_capital_allocation_reads_disk_on_in_memory_miss
  6. test_fmp_capital_allocation_writes_disk_after_network_fetch
  7. test_disk_cache_evict_removes_file
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_capital_alloc_cache as CACHE


# ── helpers ───────────────────────────────────────────────────────────────────

def _isolate_cache_dir():
    """Redirect CACHE.CACHE_DIR to a tempdir. F4 discipline: tests must
    never write to data/cache/capital_allocation/ in production."""
    tmp = tempfile.mkdtemp(prefix="step25_cache_")
    orig = CACHE.CACHE_DIR
    CACHE.CACHE_DIR = tmp

    def restore():
        CACHE.CACHE_DIR = orig
        # Clean up tempdir contents
        try:
            for f in os.listdir(tmp):
                try:
                    os.unlink(os.path.join(tmp, f))
                except Exception:
                    pass
            os.rmdir(tmp)
        except Exception:
            pass
    return tmp, restore


def _sample_capital_allocation(ticker="NVDA"):
    """Plausible capital_allocation payload mirroring the real
    fmp_capital_allocation return shape (see iron_mind_finance.py:364)."""
    return {
        "ticker": ticker,
        "years": [
            {"fiscal_year": 2025, "date": "2025-01-26", "roic": 27.8,
             "fcf": 60_000_000_000, "net_income": 73_000_000_000,
             "revenue": 130_000_000_000, "capex": 3_000_000_000,
             "buybacks": 25_000_000_000, "dividends": 1_000_000_000,
             "m_and_a": 200_000_000, "diluted_shares": 24_500_000_000,
             "operating_cash_flow": 65_000_000_000,
             "rd_expense": 12_000_000_000, "stock_based_comp": 4_000_000_000,
             "rd_to_revenue_pct": 9.2, "fcf_margin_pct": 46.2,
             "buyback_to_fcf_pct": 41.7,
             "shareholder_return_to_fcf_pct": 43.3,
             "fcf_yield_pct": 2.1, "fcf_per_share": 2.45,
             "eps_diluted": 2.98, "goodwill": 4_000_000_000,
             "intangibles": 1_500_000_000, "tangible_roic_pct": 28.5},
        ],
        "totals": {
            "total_buybacks_5y": 100_000_000_000,
            "total_dividends_5y": 4_000_000_000,
            "total_returned_to_shareholders_5y": 104_000_000_000,
            "total_m_and_a_5y": 500_000_000,
            "total_fcf_5y": 220_000_000_000,
            "buyback_to_fcf_pct_5y": 45.5,
            "shareholder_return_to_fcf_pct_5y": 47.3,
        },
        "insights": ["High capital return discipline (stub for tests)"],
        "_fetched_at": "2026-05-25 18:00:00",
    }


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: load() returns None for a missing entry.
# ═════════════════════════════════════════════════════════════════════════════

def test_disk_cache_load_returns_none_for_miss():
    _tmp, restore = _isolate_cache_dir()
    try:
        result = CACHE.load("NEVER_FETCHED_NEW_TICKER", years=5)
        assert result is None, (
            f"Expected None for cache miss, got {result!r}"
        )
        print("PASS test_disk_cache_load_returns_none_for_miss")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: save() then load() returns the same payload (round-trip).
# ═════════════════════════════════════════════════════════════════════════════

def test_disk_cache_save_then_load_round_trip():
    _tmp, restore = _isolate_cache_dir()
    try:
        payload = _sample_capital_allocation("NVDA")
        ok = CACHE.save("NVDA", 5, payload)
        assert ok is True, "save() returned False on a healthy call"

        loaded = CACHE.load("NVDA", 5)
        assert loaded is not None, "load() returned None after save()"
        assert loaded["ticker"] == "NVDA"
        assert loaded["years"][0]["roic"] == 27.8
        assert loaded["totals"]["total_fcf_5y"] == 220_000_000_000
        print("PASS test_disk_cache_save_then_load_round_trip")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: TTL expiry -- a cache entry older than TTL_SECS returns None.
#         Test patches _cached_at_unix in the saved file rather than
#         actually waiting 7 days.
# ═════════════════════════════════════════════════════════════════════════════

def test_disk_cache_expires_after_ttl():
    _tmp, restore = _isolate_cache_dir()
    try:
        payload = _sample_capital_allocation("AVGO")
        CACHE.save("AVGO", 5, payload)
        # Manually age the file: rewrite envelope with old timestamp
        path = CACHE._ticker_path("AVGO", 5)
        with open(path, encoding="utf-8") as f:
            env = json.load(f)
        # Set the timestamp to 8 days ago (TTL is 7d)
        env["_cached_at_unix"] = time.time() - (8 * 86400)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(env, f)
        # load() must refuse the stale entry
        result = CACHE.load("AVGO", 5)
        assert result is None, (
            f"Expected None for expired entry, got {result!r}. "
            f"TTL_SECS = {CACHE.TTL_SECS}"
        )
        print("PASS test_disk_cache_expires_after_ttl")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: Path injection works -- tests must never touch production cache.
# ═════════════════════════════════════════════════════════════════════════════

def test_disk_cache_isolated_path_for_tests():
    # Snapshot production CACHE.CACHE_DIR
    prod_dir = CACHE.CACHE_DIR
    # Snapshot whether production cache had any files before the test
    prod_files_before = set()
    if os.path.isdir(prod_dir):
        prod_files_before = set(os.listdir(prod_dir))

    tmp, restore = _isolate_cache_dir()
    try:
        # Inside isolation, CACHE.CACHE_DIR must be the tempdir
        assert CACHE.CACHE_DIR == tmp, (
            f"Isolation failed: CACHE_DIR is {CACHE.CACHE_DIR}, expected {tmp}"
        )
        assert CACHE.CACHE_DIR != prod_dir
        # Write something to the tempdir
        CACHE.save("ISOLATION_TEST_TICKER", 5,
                    _sample_capital_allocation("ISOLATION_TEST_TICKER"))
        # File should exist in tempdir
        assert os.path.exists(
            os.path.join(tmp, "ISOLATION_TEST_TICKER_5y.json"))
    finally:
        restore()

    # After restore, CACHE_DIR is back to production AND production is
    # untouched -- no new files added that weren't there before.
    assert CACHE.CACHE_DIR == prod_dir, "CACHE_DIR not restored to production"
    prod_files_after = set()
    if os.path.isdir(prod_dir):
        prod_files_after = set(os.listdir(prod_dir))
    new_files = prod_files_after - prod_files_before
    assert "ISOLATION_TEST_TICKER_5y.json" not in new_files, (
        f"Test polluted production cache: ISOLATION_TEST_TICKER_5y.json "
        f"now exists in {prod_dir}"
    )
    print("PASS test_disk_cache_isolated_path_for_tests")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: fmp_capital_allocation reads disk cache when in-memory misses.
#         This is the load-bearing test for the restart-survival fix.
# ═════════════════════════════════════════════════════════════════════════════

def test_fmp_capital_allocation_reads_disk_on_in_memory_miss():
    import iron_mind_finance as FIN
    _tmp, restore = _isolate_cache_dir()
    try:
        # Pre-seed the disk cache with a known payload
        payload = _sample_capital_allocation("MSFT")
        CACHE.save("MSFT", 5, payload)

        # Make sure the in-memory cache is cold for this key
        cache_key = ("capital_allocation", "MSFT", 5)
        if cache_key in FIN._fmp_cache:
            del FIN._fmp_cache[cache_key]

        # Monkeypatch the XBRL fallback to assert it is NOT called -- a
        # cache hit must short-circuit before any network attempt.
        orig_xbrl = FIN._xbrl_fallback_capital_allocation

        def _no_call_xbrl(*a, **kw):
            raise AssertionError(
                "fmp_capital_allocation called XBRL fallback even though "
                "disk cache had a hit. Restart-survival fix is not wired."
            )
        FIN._xbrl_fallback_capital_allocation = _no_call_xbrl
        try:
            result = FIN.fmp_capital_allocation("MSFT", years=5)
            assert isinstance(result, dict), f"Expected dict, got {type(result)}"
            assert "_error" not in result, (
                f"Disk hit should have returned data, got error: {result}"
            )
            assert result.get("ticker") == "MSFT"
            assert result["totals"]["total_fcf_5y"] == 220_000_000_000
            # In-memory cache must now be populated too
            assert cache_key in FIN._fmp_cache, (
                "Disk hit didn't promote to in-memory cache"
            )
        finally:
            FIN._xbrl_fallback_capital_allocation = orig_xbrl
        print("PASS test_fmp_capital_allocation_reads_disk_on_in_memory_miss")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 6: fmp_capital_allocation writes disk cache after a successful
#         network fetch (XBRL path).
# ═════════════════════════════════════════════════════════════════════════════

def test_fmp_capital_allocation_writes_disk_after_network_fetch():
    import iron_mind_finance as FIN
    _tmp, restore = _isolate_cache_dir()
    try:
        # Empty in-memory cache for this key
        cache_key = ("capital_allocation", "GOOGL", 5)
        if cache_key in FIN._fmp_cache:
            del FIN._fmp_cache[cache_key]

        # Stub the XBRL fallback to return a known payload (simulates a
        # successful network fetch).
        orig_xbrl = FIN._xbrl_fallback_capital_allocation
        stub_payload = _sample_capital_allocation("GOOGL")

        def _stub_xbrl(ticker, years, _reason):
            return stub_payload
        FIN._xbrl_fallback_capital_allocation = _stub_xbrl
        try:
            result = FIN.fmp_capital_allocation("GOOGL", years=5)
            assert result.get("ticker") == "GOOGL"
        finally:
            FIN._xbrl_fallback_capital_allocation = orig_xbrl

        # The fetch should have written the result to disk cache.
        disk_hit = CACHE.load("GOOGL", 5)
        assert disk_hit is not None, (
            "fmp_capital_allocation didn't write through to disk cache "
            "after successful XBRL fetch. Restart-survival is broken."
        )
        assert disk_hit.get("ticker") == "GOOGL"
        assert disk_hit["totals"]["total_fcf_5y"] == 220_000_000_000
        print("PASS test_fmp_capital_allocation_writes_disk_after_network_fetch")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 7: evict() removes a cached file.
# ═════════════════════════════════════════════════════════════════════════════

def test_disk_cache_evict_removes_file():
    _tmp, restore = _isolate_cache_dir()
    try:
        CACHE.save("EVICT_TEST", 5, _sample_capital_allocation("EVICT_TEST"))
        path = CACHE._ticker_path("EVICT_TEST", 5)
        assert os.path.exists(path)
        # Evict
        removed = CACHE.evict("EVICT_TEST", 5)
        assert removed is True, "evict() returned False on a present file"
        assert not os.path.exists(path), "evict() did not remove the file"
        # Subsequent load should be a miss
        assert CACHE.load("EVICT_TEST", 5) is None
        # Second evict on the now-absent file returns False
        assert CACHE.evict("EVICT_TEST", 5) is False
        print("PASS test_disk_cache_evict_removes_file")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_disk_cache_load_returns_none_for_miss,
        test_disk_cache_save_then_load_round_trip,
        test_disk_cache_expires_after_ttl,
        test_disk_cache_isolated_path_for_tests,
        test_fmp_capital_allocation_reads_disk_on_in_memory_miss,
        test_fmp_capital_allocation_writes_disk_after_network_fetch,
        test_disk_cache_evict_removes_file,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            import traceback as _tb
            print(f"FAIL {t.__name__}: {e}")
            _tb.print_exc()
            failed += 1
    print(f"\nResults: {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
