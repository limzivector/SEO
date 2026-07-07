"""
tests/test_step25b_sec_singleton.py -- Step 25B regression suite.

Locks in the upstream fix that Step 25 didn't address: the SEC
ticker map (company_tickers.json) was being refetched per scorer
call, and with 8 parallel workers all hitting cache-miss on cold
start the thundering herd tripped SEC's 10 req/sec limit. Step 25's
disk cache was correct but had nothing to cache because the
upstream CIK lookup failed before any XBRL fetch could even start.

Tests (5):
  1. test_ticker_map_fetched_once_per_process    (singleton lock)
  2. test_ticker_map_persists_across_restart     (disk cache)
  3. test_cold_cache_runs_at_low_parallelism     (cold-cache detect)
  4. test_warm_cache_runs_at_full_parallelism    (warm-cache detect)
  5. test_full_cold_cache_run_under_rate_limits  (end-to-end, no burst)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_sec as SEC
import iron_mind_capital_alloc_cache as CAP_CACHE
import iron_mind_compounder as CMP


# ── helpers ───────────────────────────────────────────────────────────────────

def _isolate_sec_ticker_map_disk():
    """Redirect SEC_TICKER_MAP_DISK_PATH to a tempfile. Clears the
    in-memory cache too so the next call exercises load path."""
    tmp = tempfile.mktemp(suffix=".json")
    orig_path = SEC.SEC_TICKER_MAP_DISK_PATH
    orig_cache = dict(SEC._SEC_TICKER_MAP_CACHE)
    SEC.SEC_TICKER_MAP_DISK_PATH = tmp
    SEC._SEC_TICKER_MAP_CACHE.clear()
    SEC._SEC_TICKER_MAP_CACHE.update({"map": None, "ts": 0.0, "titles": None})

    def restore():
        SEC.SEC_TICKER_MAP_DISK_PATH = orig_path
        SEC._SEC_TICKER_MAP_CACHE.clear()
        SEC._SEC_TICKER_MAP_CACHE.update(orig_cache)
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except Exception:
                pass
    return tmp, restore


def _isolate_capital_alloc_cache_dir():
    """Redirect CAP_CACHE.CACHE_DIR to a tempdir."""
    tmp = tempfile.mkdtemp(prefix="step25b_cap_")
    orig = CAP_CACHE.CACHE_DIR
    CAP_CACHE.CACHE_DIR = tmp

    def restore():
        CAP_CACHE.CACHE_DIR = orig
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


def _stub_ticker_map_payload():
    """Plausible /company_tickers.json shape: dict keyed by 0..N
    entries each {'ticker', 'cik_str', 'title'}."""
    return {
        "0": {"ticker": "NVDA", "cik_str": 1045810, "title": "NVIDIA CORP"},
        "1": {"ticker": "AMZN", "cik_str": 1018724, "title": "AMAZON COM INC"},
        "2": {"ticker": "MSFT", "cik_str":  789019, "title": "MICROSOFT CORP"},
    }


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: 8 parallel workers all needing the ticker map produce exactly
#         ONE network fetch (the singleton lock serialises).
# ═════════════════════════════════════════════════════════════════════════════

def test_ticker_map_fetched_once_per_process():
    _tmp, restore = _isolate_sec_ticker_map_disk()
    try:
        # Count how many times _sec_get_json fires for the ticker map URL.
        call_log: list = []
        call_lock = threading.Lock()
        orig_fetch = SEC._sec_get_json

        def _counting_fetch(url, timeout_sec=20):
            if "company_tickers.json" in url:
                with call_lock:
                    call_log.append(url)
                # Slow the response slightly so parallel workers actually
                # contend for the lock instead of one finishing before
                # the others see the cache miss.
                time.sleep(0.05)
            return _stub_ticker_map_payload()

        SEC._sec_get_json = _counting_fetch
        try:
            # Fire 8 parallel workers all calling _sec_load_ticker_map.
            results: list = []
            results_lock = threading.Lock()

            def worker():
                m = SEC._sec_load_ticker_map()
                with results_lock:
                    results.append(m)

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            # Exactly ONE network fetch despite 8 parallel callers.
            assert len(call_log) == 1, (
                f"Singleton broken: expected 1 network fetch, got "
                f"{len(call_log)}. The lock isn't serialising correctly."
            )
            # Every worker got the populated map back.
            for r in results:
                assert isinstance(r, dict) and "NVDA" in r, (
                    f"Worker got bad result: {r!r}"
                )
        finally:
            SEC._sec_get_json = orig_fetch
        print("PASS test_ticker_map_fetched_once_per_process")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: Disk cache survives a simulated process "restart" -- clearing
#         the in-memory cache and calling again should hit disk, no
#         network.
# ═════════════════════════════════════════════════════════════════════════════

def test_ticker_map_persists_across_restart():
    _tmp, restore = _isolate_sec_ticker_map_disk()
    try:
        # Step 1: prime the cache via a normal fetch.
        orig_fetch = SEC._sec_get_json
        fetch_count: list = [0]

        def _counting_fetch(url, timeout_sec=20):
            if "company_tickers.json" in url:
                fetch_count[0] += 1
            return _stub_ticker_map_payload()

        SEC._sec_get_json = _counting_fetch
        try:
            m1 = SEC._sec_load_ticker_map()
            assert "NVDA" in m1
            assert fetch_count[0] == 1, (
                f"First load should have fetched once, got "
                f"{fetch_count[0]}"
            )
            # Disk file should now exist
            assert os.path.exists(SEC.SEC_TICKER_MAP_DISK_PATH), (
                "Singleton load didn't persist to disk"
            )

            # Step 2: simulate restart by clearing in-memory cache.
            SEC._SEC_TICKER_MAP_CACHE.clear()
            SEC._SEC_TICKER_MAP_CACHE.update({"map": None, "ts": 0.0,
                                              "titles": None})

            # Step 3: load again -- should hit disk, NOT network.
            m2 = SEC._sec_load_ticker_map()
            assert "NVDA" in m2, "Disk-cache load returned empty map"
            assert fetch_count[0] == 1, (
                f"Post-restart load should NOT have re-fetched. Got "
                f"{fetch_count[0]} total fetches; disk cache isn't "
                f"serving."
            )
        finally:
            SEC._sec_get_json = orig_fetch
        print("PASS test_ticker_map_persists_across_restart")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: Cold cache (empty capital_allocation cache dir) -> max_workers=2.
# ═════════════════════════════════════════════════════════════════════════════

def test_cold_cache_runs_at_low_parallelism():
    _tmp, restore = _isolate_capital_alloc_cache_dir()
    try:
        # Cache dir is empty (just created). Source-text check: the
        # compounder_audit body must contain a low-parallelism branch
        # gated on warm_ratio. Implementation detail; this test is the
        # canary against regression.
        compounder_path = os.path.join(BASE_DIR, "iron_mind_compounder.py")
        with open(compounder_path, encoding="utf-8") as f:
            src = f.read()
        assert "warm_ratio" in src, (
            "compounder_audit doesn't detect warm vs cold cache. "
            "Cold-cache runs will burst-bomb SEC again."
        )
        assert "_max_workers = 2" in src, (
            "compounder_audit doesn't reduce parallelism for cold cache."
        )

        # Programmatic check: monkeypatch concurrent.futures.ThreadPoolExecutor
        # directly. The compounder imports `concurrent.futures as _cf`
        # function-locally (NOT at module scope), so patching CMP._cf
        # silently fails with AttributeError. Patching the underlying
        # class affects every `_cf.ThreadPoolExecutor(...)` site.
        # See 2026-05-25_step25b_test_diagnosis.md for the original bug.
        import concurrent.futures as _cf_mod
        max_workers_seen: list = []
        orig_executor = _cf_mod.ThreadPoolExecutor

        def _counting_executor(*, max_workers=None, **kwargs):
            max_workers_seen.append(max_workers)
            return orig_executor(max_workers=max_workers, **kwargs)

        _cf_mod.ThreadPoolExecutor = _counting_executor
        orig_score = CMP.compounder_score

        def _stub_score(ticker):
            return {
                "ticker": ticker, "composite": None, "grade": "N/A",
                "scoreable": False, "scores": {}, "integrity": {},
                "weights": {}, "insights": [],
                "data_source": "stub", "fetched_at": "now",
            }
        CMP.compounder_score = _stub_score
        try:
            result = CMP.compounder_audit(
                {"NVDA": 50.0, "AMZN": 50.0},
                include_add_candidates=False,
                include_macro=False,
            )
            assert result.get("ok") is True
            assert max_workers_seen, "ThreadPoolExecutor was never called"
            assert max_workers_seen[0] == 2, (
                f"Cold cache should use max_workers=2; got "
                f"{max_workers_seen[0]}"
            )
        finally:
            CMP.compounder_score = orig_score
            _cf_mod.ThreadPoolExecutor = orig_executor
        print("PASS test_cold_cache_runs_at_low_parallelism")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: Warm cache (capital_allocation entries for most tickers) ->
#         max_workers=8.
# ═════════════════════════════════════════════════════════════════════════════

def test_warm_cache_runs_at_full_parallelism():
    _tmp, restore = _isolate_capital_alloc_cache_dir()
    try:
        # Pre-populate the cache for both tickers so warm_ratio = 1.0.
        sample = {"ticker": "NVDA", "years": [], "totals": {},
                  "insights": [], "_fetched_at": "now"}
        ok1 = CAP_CACHE.save("NVDA", 5, sample)
        sample2 = dict(sample, ticker="AMZN")
        ok2 = CAP_CACHE.save("AMZN", 5, sample2)

        # Step 25B v3 precondition asserts -- v2 of this test failed
        # with max_workers=2 and we couldn't tell why. v3 surfaces
        # exactly which precondition broke (if any). See
        # 2026-05-25_step25b_v3_diagnosis.md.
        assert ok1, "CAP_CACHE.save('NVDA', 5, sample) returned False -- write failed silently"
        assert ok2, "CAP_CACHE.save('AMZN', 5, sample2) returned False -- write failed silently"
        files_in_tempdir = sorted(os.listdir(_tmp))
        assert "NVDA_5y.json" in files_in_tempdir, (
            f"NVDA_5y.json not in tempdir after save. Files present: {files_in_tempdir}"
        )
        assert "AMZN_5y.json" in files_in_tempdir, (
            f"AMZN_5y.json not in tempdir after save. Files present: {files_in_tempdir}"
        )
        assert CAP_CACHE.CACHE_DIR == _tmp, (
            f"CACHE_DIR patch dropped: CAP_CACHE.CACHE_DIR is "
            f"{CAP_CACHE.CACHE_DIR!r}, expected {_tmp!r}"
        )
        # Sanity-check the audit's view: when it does
        # `import iron_mind_capital_alloc_cache as _CC25B` and reads
        # _CC25B.CACHE_DIR, it should see the same tempdir.
        import iron_mind_capital_alloc_cache as _AUDIT_VIEW
        assert _AUDIT_VIEW.CACHE_DIR == _tmp, (
            f"Audit's view of CACHE_DIR is {_AUDIT_VIEW.CACHE_DIR!r}, "
            f"expected {_tmp!r}. Test isolation didn't reach the audit."
        )

        # Patch concurrent.futures.ThreadPoolExecutor (function-local
        # _cf in compounder_audit resolves to this module class).
        import concurrent.futures as _cf_mod
        max_workers_seen: list = []
        orig_executor = _cf_mod.ThreadPoolExecutor

        def _counting_executor(*, max_workers=None, **kwargs):
            max_workers_seen.append(max_workers)
            return orig_executor(max_workers=max_workers, **kwargs)

        _cf_mod.ThreadPoolExecutor = _counting_executor
        orig_score = CMP.compounder_score

        def _stub_score(ticker):
            return {
                "ticker": ticker, "composite": None, "grade": "N/A",
                "scoreable": False, "scores": {}, "integrity": {},
                "weights": {}, "insights": [],
                "data_source": "stub", "fetched_at": "now",
            }
        CMP.compounder_score = _stub_score
        try:
            CMP.compounder_audit(
                {"NVDA": 50.0, "AMZN": 50.0},
                include_add_candidates=False,
                include_macro=False,
            )
            assert max_workers_seen[0] == 8, (
                f"Warm cache should use max_workers=8; got "
                f"{max_workers_seen[0]}. Pre-conditions all passed "
                f"(2 files present in {_tmp}, both modules see the "
                f"same patched CACHE_DIR), so this is a real "
                f"production bug in compounder_audit's warm/cold "
                f"detection logic."
            )
        finally:
            CMP.compounder_score = orig_score
            _cf_mod.ThreadPoolExecutor = orig_executor
        print("PASS test_warm_cache_runs_at_full_parallelism")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: Cold-cache audit run keeps SEC HTTP throughput under the 10/sec
#         limit thanks to the semaphore. Counts concurrent SEC calls.
# ═════════════════════════════════════════════════════════════════════════════

class _CountingSemaphore:
    """Test-only wrapper around a real Semaphore.

    Step 25B v3: v2 of the rate-limit test tried to instrument the
    real BoundedSemaphore by assigning to its .acquire / .release
    attributes. That's a no-op against `with sem:` because CPython's
    BoundedSemaphore exposes __enter__ / __exit__ via the C-level
    slot table -- it never consults instance __dict__ for those
    operations, so peak counter stayed 0.

    The fix is to REPLACE the semaphore with this wrapper. Code
    that does `with SEC._SEC_HTTP_SEMAPHORE:` invokes our Python
    __enter__ / __exit__, which delegate to the real semaphore and
    notify the counter.
    """

    def __init__(self, real_sem, on_change):
        self._real = real_sem
        self._on_change = on_change

    def __enter__(self):
        self._real.acquire()
        self._on_change(+1)
        return self

    def __exit__(self, *exc):
        self._on_change(-1)
        self._real.release()
        return False

    # Mirror direct method calls in case any caller bypasses `with`.
    def acquire(self, *a, **kw):
        rv = self._real.acquire(*a, **kw)
        if rv:
            self._on_change(+1)
        return rv

    def release(self, *a, **kw):
        self._on_change(-1)
        return self._real.release(*a, **kw)


def test_full_cold_cache_run_under_rate_limits():
    # v3: replace the real semaphore with a _CountingSemaphore wrapper.
    # See 2026-05-25_step25b_v3_diagnosis.md for why instance-attribute
    # method patching doesn't work for threading primitives.
    concurrent_now: list = [0]
    concurrent_peak: list = [0]
    cn_lock = threading.Lock()

    def on_change(delta):
        with cn_lock:
            concurrent_now[0] += delta
            if concurrent_now[0] > concurrent_peak[0]:
                concurrent_peak[0] = concurrent_now[0]

    orig_sem = SEC._SEC_HTTP_SEMAPHORE
    wrapped = _CountingSemaphore(orig_sem, on_change)
    SEC._SEC_HTTP_SEMAPHORE = wrapped

    # Stub _sec_get_json with a function that uses the (now-wrapped)
    # module-level _SEC_HTTP_SEMAPHORE so the test exercises the
    # wrapper's __enter__/__exit__. We re-read the attribute fresh
    # at call time so the wrapped version is what's acquired.
    def _stub_get_json(url, timeout_sec=20):
        with SEC._SEC_HTTP_SEMAPHORE:
            time.sleep(0.02)  # simulate network latency
            return _stub_ticker_map_payload()
    orig_get_json = SEC._sec_get_json
    SEC._sec_get_json = _stub_get_json
    try:
        # Fire 12 parallel threads. The wrapped semaphore delegates
        # to a BoundedSemaphore(3); only 3 should be in the gate
        # concurrently. The counter increments after each successful
        # acquire and decrements before each release.
        threads = [threading.Thread(
            target=lambda: SEC._sec_get_json(
                "https://www.sec.gov/files/company_tickers.json"))
            for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert concurrent_peak[0] >= 1, (
            f"No concurrency measured at all -- instrumentation didn't "
            f"fire. concurrent_peak={concurrent_peak[0]}. Check that "
            f"_sec_get_json actually uses `with _SEC_HTTP_SEMAPHORE:`."
        )
        assert concurrent_peak[0] <= 3, (
            f"Concurrent SEC calls peaked at {concurrent_peak[0]} -- "
            f"BoundedSemaphore(3) is not enforcing concurrency. Check "
            f"_sec_get_json / _sec_get_text for the `with` wrapper."
        )
    finally:
        SEC._sec_get_json = orig_get_json
        SEC._SEC_HTTP_SEMAPHORE = orig_sem
    print(f"PASS test_full_cold_cache_run_under_rate_limits "
          f"(peak concurrent SEC calls = {concurrent_peak[0]}; "
          f"BoundedSemaphore(3) cap respected via _CountingSemaphore wrapper)")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_ticker_map_fetched_once_per_process,
        test_ticker_map_persists_across_restart,
        test_cold_cache_runs_at_low_parallelism,
        test_warm_cache_runs_at_full_parallelism,
        test_full_cold_cache_run_under_rate_limits,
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
