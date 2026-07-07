"""
tests/test_step31_shared_quote_cache.py -- Step 31 regression suite.

Locks the shared finviz quote cache:
  - Disk persistence across process restart
  - 5-min TTL with override
  - Cache hit / miss / fresh / stale paths
  - 429 graceful degradation to stale cache
  - Rate-limit event logging
  - Burst-zero-finviz-calls when cache is warm

All tests run against a tempdir cache path -- production cache file
is never touched (F4 isolation discipline).
"""
from __future__ import annotations

import os
import sys
import json
import time
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_quote_cache_31 as QC


# ─── Per-test isolation: redirect cache + rate-limit log into tempdir ──────

class _IsolatedCache:
    """Context manager that points the cache module at a tempdir and
    resets the in-process memo. Restores everything on exit."""
    def __init__(self):
        self._tmp = None
        self._orig_path = None
        self._orig_rl_dir = None
        self._orig_memo = None
        self._orig_memo_ts = None

    def __enter__(self):
        self._tmp = tempfile.mkdtemp(prefix="step31_qc_")
        self._orig_path = QC.CACHE_PATH
        self._orig_rl_dir = QC.RATE_LIMIT_LOG_DIR
        self._orig_memo = QC._DISK_MEMO
        self._orig_memo_ts = QC._DISK_MEMO_TS
        QC.CACHE_PATH = os.path.join(self._tmp, "quote_cache.json")
        QC.RATE_LIMIT_LOG_DIR = os.path.join(self._tmp, "rate_limits")
        QC._DISK_MEMO = {}
        QC._DISK_MEMO_TS = 0.0
        # 2026-06-09: the Step-0 in-memory fast cache (Unified Cache Front Door)
        # leaked warm quotes across tests -- the root cause of the step31/step34
        # failure cluster. Reset it on entry and exit like everything else.
        QC._finviz_cache.clear()
        return self

    def __exit__(self, *_exc):
        QC.CACHE_PATH = self._orig_path
        QC.RATE_LIMIT_LOG_DIR = self._orig_rl_dir
        QC._DISK_MEMO = self._orig_memo
        QC._DISK_MEMO_TS = self._orig_memo_ts
        QC._finviz_cache.clear()
        # Clean up tempdir
        try:
            for root, dirs, files in os.walk(self._tmp, topdown=False):
                for f in files:
                    os.unlink(os.path.join(root, f))
                for d in dirs:
                    os.rmdir(os.path.join(root, d))
            os.rmdir(self._tmp)
        except Exception:
            pass


# ═════════════════════════════════════════════════════════════════════════════
# 1. Miss + round-trip
# ═════════════════════════════════════════════════════════════════════════════

def test_cache_returns_none_on_miss():
    with _IsolatedCache():
        result = QC.get_cached_quote("NVDA")
        assert result is None
    print("PASS test_cache_returns_none_on_miss")


def test_cache_round_trip():
    with _IsolatedCache():
        ok = QC.set_cached_quote("NVDA", {"Price": "215.33", "P/E": "32.98"})
        assert ok is True
        result = QC.get_cached_quote("NVDA")
        assert result is not None
        assert result["Price"] == "215.33"
        assert result["P/E"] == "32.98"
    print("PASS test_cache_round_trip")


# ═════════════════════════════════════════════════════════════════════════════
# 2. TTL expiry
# ═════════════════════════════════════════════════════════════════════════════

def test_cache_expires_after_ttl():
    """Write an entry with an old timestamp and confirm the read
    returns None when max_age_sec is below the entry age."""
    with _IsolatedCache():
        QC.set_cached_quote("NVDA", {"Price": "215.33"})
        # Manually rewrite the disk entry with an old timestamp
        old_ts = time.time() - 600  # 10 minutes ago
        with open(QC.CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["NVDA"]["ts"] = old_ts
        with open(QC.CACHE_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        QC._clear_memory_cache()  # force re-read
        # max_age_sec=300 -> 10-min-old entry should be stale
        result = QC.get_cached_quote("NVDA", max_age_sec=300)
        assert result is None, (
            f"10-min-old entry should be stale at max_age_sec=300, "
            f"got {result!r}"
        )
        # But max_age_sec=1200 -> fresh enough
        result2 = QC.get_cached_quote("NVDA", max_age_sec=1200)
        assert result2 is not None
        assert result2["Price"] == "215.33"
    print("PASS test_cache_expires_after_ttl")


# ═════════════════════════════════════════════════════════════════════════════
# 3. fetch_quote_cached behavior on cache hit
# ═════════════════════════════════════════════════════════════════════════════

def test_fetch_cached_returns_cache_on_hit_without_calling_finviz():
    with _IsolatedCache():
        QC.set_cached_quote("NVDA", {"Price": "215.33"})
        call_count = [0]
        def should_not_be_called(ticker):
            call_count[0] += 1
            return {"Price": "999.99"}  # would replace cache if called
        result = QC.fetch_quote_cached(
            "NVDA", max_age_sec=300, _finviz_fn=should_not_be_called)
        assert result["Price"] == "215.33"
        assert call_count[0] == 0, (
            "finviz should not be invoked when cache is fresh"
        )
    print("PASS test_fetch_cached_returns_cache_on_hit_without_calling_finviz")


# ═════════════════════════════════════════════════════════════════════════════
# 4. fetch_quote_cached calls finviz on miss + persists result
# ═════════════════════════════════════════════════════════════════════════════

def test_fetch_cached_calls_finviz_on_miss_and_persists():
    with _IsolatedCache():
        call_count = [0]
        def fake_finviz(ticker):
            call_count[0] += 1
            return {"Price": "216.0", "_ticker": ticker}
        result = QC.fetch_quote_cached(
            "NVDA", max_age_sec=300, _finviz_fn=fake_finviz)
        assert result["Price"] == "216.0"
        assert call_count[0] == 1
        # Verify persisted -- second call hits cache, no finviz
        result2 = QC.fetch_quote_cached(
            "NVDA", max_age_sec=300, _finviz_fn=fake_finviz)
        assert result2["Price"] == "216.0"
        assert call_count[0] == 1, "second call should hit cache"
    print("PASS test_fetch_cached_calls_finviz_on_miss_and_persists")


# ═════════════════════════════════════════════════════════════════════════════
# 5. 429 -> stale cache fallback with stale marker
# ═════════════════════════════════════════════════════════════════════════════

def test_fetch_cached_returns_stale_on_429():
    with _IsolatedCache():
        # Pre-warm the cache
        QC.set_cached_quote("NVDA", {"Price": "215.33"})
        # Age the entry beyond max_age_sec
        with open(QC.CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        data["NVDA"]["ts"] = time.time() - 1000  # well past 5-min TTL
        with open(QC.CACHE_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        QC._clear_memory_cache()
        # Finviz returns 429 error dict
        def finviz_429(ticker):
            return {"_error": "finviz HTTP 429: Too Many Requests"}
        result = QC.fetch_quote_cached(
            "NVDA", max_age_sec=300, _finviz_fn=finviz_429)
        assert result is not None, "should fall back to stale cache, not None"
        assert result["Price"] == "215.33"
        assert result.get("stale") is True, (
            "stale fallback should set stale=True marker"
        )
    print("PASS test_fetch_cached_returns_stale_on_429")


# ═════════════════════════════════════════════════════════════════════════════
# 6. 429 with no cache -> None
# ═════════════════════════════════════════════════════════════════════════════

def test_fetch_cached_returns_none_on_429_no_cache():
    with _IsolatedCache():
        def finviz_429(ticker):
            return {"_error": "finviz HTTP 429: Too Many Requests"}
        result = QC.fetch_quote_cached(
            "NVDA", max_age_sec=300, _finviz_fn=finviz_429)
        assert result is None, (
            f"429 with no cache should return None, got {result!r}"
        )
    print("PASS test_fetch_cached_returns_none_on_429_no_cache")


# ═════════════════════════════════════════════════════════════════════════════
# 7. Disk persistence across simulated restart
# ═════════════════════════════════════════════════════════════════════════════

def test_disk_cache_persists_across_simulated_restart():
    with _IsolatedCache():
        QC.set_cached_quote("NVDA", {"Price": "215.33"})
        # Simulate restart: clear in-process memo
        QC._clear_memory_cache()
        # Disk should still have the entry
        result = QC.get_cached_quote("NVDA")
        assert result is not None
        assert result["Price"] == "215.33"
    print("PASS test_disk_cache_persists_across_simulated_restart")


# ═════════════════════════════════════════════════════════════════════════════
# 8. Burst-resilience: warm cache + 5 tickers -> 0 finviz calls
# ═════════════════════════════════════════════════════════════════════════════

def test_burst_zero_finviz_calls_when_cache_warm():
    with _IsolatedCache():
        # Pre-warm 5 tickers
        for t in ("NVDA", "AMZN", "TSM", "AVGO", "GOOGL"):
            QC.set_cached_quote(t, {"Price": "100.0", "_ticker": t})
        # Counter finviz that records hits
        call_count = [0]
        def counting_finviz(ticker):
            call_count[0] += 1
            return {"Price": "999.99"}
        # Re-fetch all 5 -- should hit cache 5 times
        for t in ("NVDA", "AMZN", "TSM", "AVGO", "GOOGL"):
            result = QC.fetch_quote_cached(
                t, max_age_sec=300, _finviz_fn=counting_finviz)
            assert result is not None
        assert call_count[0] == 0, (
            f"warm cache should yield zero finviz calls, got {call_count[0]}"
        )
    print("PASS test_burst_zero_finviz_calls_when_cache_warm")


# ═════════════════════════════════════════════════════════════════════════════
# 9. 429 events logged to diagnostics
# ═════════════════════════════════════════════════════════════════════════════

def test_429_logged_to_diagnostics():
    with _IsolatedCache():
        def finviz_429(ticker):
            return {"_error": "finviz HTTP 429: Too Many Requests"}
        before = (len(os.listdir(QC.RATE_LIMIT_LOG_DIR))
                  if os.path.exists(QC.RATE_LIMIT_LOG_DIR) else 0)
        QC.fetch_quote_cached(
            "NVDA", max_age_sec=300, _finviz_fn=finviz_429)
        assert os.path.isdir(QC.RATE_LIMIT_LOG_DIR), (
            "rate-limit log dir should have been created"
        )
        after = len(os.listdir(QC.RATE_LIMIT_LOG_DIR))
        assert after == before + 1, (
            f"expected 1 new rate-limit log file, got "
            f"{after - before} new file(s)"
        )
        # Inspect the log payload
        files = sorted(os.listdir(QC.RATE_LIMIT_LOG_DIR))
        with open(os.path.join(QC.RATE_LIMIT_LOG_DIR, files[-1]),
                   encoding="utf-8") as fh:
            payload = json.load(fh)
        assert payload["ticker"] == "NVDA"
        assert "429" in payload["detail"]
    print("PASS test_429_logged_to_diagnostics")


# ═════════════════════════════════════════════════════════════════════════════
# 10. Non-rate-limit error -> None with no stale fallback (no false stale)
# ═════════════════════════════════════════════════════════════════════════════

def test_non_rate_limit_error_does_not_log_rate_limit():
    """Generic 'invalid ticker' error should NOT create a rate-limit
    log entry -- only 429s do."""
    with _IsolatedCache():
        def finviz_invalid(ticker):
            return {"_error": "invalid ticker: 'NONSENSE'"}
        QC.fetch_quote_cached(
            "NONSENSE", max_age_sec=300, _finviz_fn=finviz_invalid)
        # Rate-limit dir might exist from earlier tests but should be empty
        n_logs = 0
        if os.path.isdir(QC.RATE_LIMIT_LOG_DIR):
            n_logs = len(os.listdir(QC.RATE_LIMIT_LOG_DIR))
        assert n_logs == 0, (
            f"non-429 error should not create rate-limit log, got "
            f"{n_logs} file(s)"
        )
    print("PASS test_non_rate_limit_error_does_not_log_rate_limit")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_cache_returns_none_on_miss,
        test_cache_round_trip,
        test_cache_expires_after_ttl,
        test_fetch_cached_returns_cache_on_hit_without_calling_finviz,
        test_fetch_cached_calls_finviz_on_miss_and_persists,
        test_fetch_cached_returns_stale_on_429,
        test_fetch_cached_returns_none_on_429_no_cache,
        test_disk_cache_persists_across_simulated_restart,
        test_burst_zero_finviz_calls_when_cache_warm,
        test_429_logged_to_diagnostics,
        test_non_rate_limit_error_does_not_log_rate_limit,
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
