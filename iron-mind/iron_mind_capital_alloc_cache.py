"""
iron_mind_capital_alloc_cache.py -- Step 25 disk-persistent cache layer
for capital_allocation results.

The in-memory _fmp_cache in iron_mind_finance.py has the right TTL (7
days) but doesn't survive restart. The 2026-05-25 17:58 PT audit hit
SEC+FMP 429s on 15/17 positions because the cache was cold after a
restart and the 8-way parallel burst tripped SEC's 10 req/sec limit.

This layer sits BEHIND _fmp_cache. Call order in fmp_capital_allocation:

    1. _fmp_cache (in-memory) hit -> return
    2. capital_alloc disk cache hit -> populate _fmp_cache + return
    3. network fetch (SEC XBRL primary, FMP fallback) -> save to both
       _fmp_cache and disk on success

TTL: 7 days. Same as in-memory cache. After the first audit, every
subsequent audit within a week reads from disk -- zero SEC/FMP calls
for capital_allocation, no chance of 429.

Path injection: `CACHE_DIR` is module-level and monkeypatchable by
tests (F4 discipline). Default path is data/cache/capital_allocation/
relative to this file.
"""
from __future__ import annotations
import json
import os
import time


# Step 25: module-level path, injectable for tests via monkeypatch.
# Tests set iron_mind_capital_alloc_cache.CACHE_DIR = <tempdir> in a
# fixture; the helpers below read this global at call time.
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(_BASE_DIR, "data", "cache", "capital_allocation")

TTL_SECS = 7 * 86400  # 7 days; matches _FMP_ENDPOINT_TTL["key-metrics"]


def _ticker_path(ticker, years):
    """Return the disk path for a (ticker, years) cache entry. The
    years dimension is encoded in the filename because the FMP cache
    key includes it -- two callers with different `years` values get
    different cache entries.
    """
    tk = (ticker or "").upper().strip().replace("/", "_").replace("\\", "_")
    if not tk:
        return None
    return os.path.join(CACHE_DIR, f"{tk}_{int(years)}y.json")


def load(ticker, years=5):
    """Return cached data dict for (ticker, years), or None if absent
    / corrupt / expired beyond TTL_SECS."""
    p = _ticker_path(ticker, years)
    if not p or not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            envelope = json.load(f)
    except Exception:
        return None
    if not isinstance(envelope, dict):
        return None
    try:
        ts = float(envelope.get("_cached_at_unix") or 0)
    except Exception:
        return None
    if ts <= 0:
        return None
    if time.time() - ts > TTL_SECS:
        # Stale. Caller can decide whether to delete; we just refuse the
        # hit. A future audit will overwrite via save().
        return None
    return envelope.get("data")


def save(ticker, years, data):
    """Persist `data` (the capital_allocation result dict) to disk.
    Best-effort: any IO failure is swallowed so the audit pipeline
    never crashes on cache-write failure. The in-memory cache layer
    is the actual load-bearing path; disk is a restart safety net."""
    p = _ticker_path(ticker, years)
    if not p or not isinstance(data, dict):
        return False
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        envelope = {
            "_cached_at_unix": time.time(),
            "_ticker":         ticker,
            "_years":          int(years),
            "data":            data,
        }
        with open(p, "w", encoding="utf-8") as f:
            json.dump(envelope, f, ensure_ascii=False)
        return True
    except Exception:
        return False


def evict(ticker, years=5):
    """Remove a (ticker, years) cache entry. Returns True if a file
    was removed, False otherwise (absent or IO failure)."""
    p = _ticker_path(ticker, years)
    if not p or not os.path.exists(p):
        return False
    try:
        os.remove(p)
        return True
    except Exception:
        return False
