"""
iron_mind_quote_cache_31.py -- Step 31 (2026-05-26)

Shared finviz quote cache. Adds DISK persistence and stale-on-429
graceful degradation on top of finviz_quote's existing in-memory
5-min cache.

Boot log 2026-05-26 07:25 PT showed cold-start rate-limit pattern:
the in-memory cache (iron_mind_finance._finviz_cache) is wiped by
process restart, so the first audit + price_monitor scan after a
restart pulls ~10 tickers fresh within 3 seconds and hits Finviz
free-tier rate limit on the second batch.

Diagnostic note: finviz_quote at iron_mind_finance.py:1041 ALREADY
has a 5-min in-memory cache. Audit and price_monitor share it
in-process. The user-described "no shared cache" was a partial
diagnosis -- the actual gap is no DISK persistence (cold-start
wipes the cache) and no graceful 429 fallback (caller sees error
dict and re-fetches). Step 31 fixes both.

Public API
==========
  get_cached_quote(ticker, max_age_sec=300) -> dict | None
    Read disk cache. Returns quote dict if cached entry is younger
    than max_age_sec, None otherwise. Does NOT call Finviz.

  set_cached_quote(ticker, quote_dict)
    Atomically write the quote to disk with current timestamp.

  fetch_quote_cached(ticker, max_age_sec=300, _finviz_fn=None) -> dict | None
    Primary entry point. Returns dict (fresh or stale-marked) or
    None when there's no cache to fall back to.
      - Disk cache fresh -> return as-is
      - Disk cache stale or missing -> call finviz_quote
      - Finviz success -> persist and return
      - Finviz error (incl 429) AND disk cache exists -> return
        stale cache with stale=True marker, log to rate_limits/
      - Finviz error AND no disk cache -> return None, log

  _finviz_fn is an injection point for testing. Production callers
  pass None; the function imports iron_mind_finance.finviz_quote
  lazily.

On-disk format
==============
  data/cache/quote_cache.json  (single JSON file, ticker -> entry)
    {"NVDA": {"ts": 1748234567.123, "quote": {...}},
     "AMZN": {"ts": ...,            "quote": {...}}}
  Atomic write via temp-then-rename so partial writes can't corrupt.
  The spec mentioned JSONL; switched to single-dict JSON for atomic
  most-recent-wins semantics with bounded file growth.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from typing import Callable


_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(_BASE_DIR, "data", "cache")
CACHE_PATH = os.path.join(CACHE_DIR, "quote_cache.json")
RATE_LIMIT_LOG_DIR = os.path.join(
    _BASE_DIR, "data", "cowork_diagnostics", "rate_limits"
)

# In-process memo of the on-disk state, refreshed lazily on read.
# Not authoritative -- always re-read disk if memo is stale beyond
# a tight TTL. Disk is the source of truth.
_DISK_MEMO: dict = {}
_DISK_MEMO_TS: float = 0.0
_DISK_MEMO_TTL_SECS: float = 2.0  # how often we re-read disk

_finviz_cache: dict[str, tuple[float, dict]] = {}



def _load_disk_cache() -> dict:
    """Return the disk cache as a dict, refreshing the in-process memo
    if it's older than _DISK_MEMO_TTL_SECS. Returns {} on any IO error."""
    global _DISK_MEMO, _DISK_MEMO_TS
    now = time.time()
    if _DISK_MEMO and (now - _DISK_MEMO_TS) < _DISK_MEMO_TTL_SECS:
        return _DISK_MEMO
    try:
        if not os.path.exists(CACHE_PATH):
            _DISK_MEMO = {}
            _DISK_MEMO_TS = now
            return _DISK_MEMO
        with open(CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            _DISK_MEMO = {}
        else:
            _DISK_MEMO = data
        _DISK_MEMO_TS = now
        return _DISK_MEMO
    except Exception:
        _DISK_MEMO = {}
        _DISK_MEMO_TS = now
        return _DISK_MEMO


def _write_disk_cache(data: dict) -> bool:
    """Atomically write the cache dict to disk. Returns True on success,
    False on any IO failure (cache write is best-effort, never raises)."""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp_path = CACHE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, default=str)
        os.replace(tmp_path, CACHE_PATH)
        # Refresh the in-process memo so subsequent reads see the new state
        # immediately without waiting for the TTL.
        global _DISK_MEMO, _DISK_MEMO_TS
        _DISK_MEMO = dict(data)
        _DISK_MEMO_TS = time.time()
        return True
    except Exception:
        return False


def _log_rate_limit(ticker: str, detail: str = "") -> None:
    """Append a rate-limit event to data/cowork_diagnostics/rate_limits/.
    Best-effort; swallow IO failures."""
    try:
        os.makedirs(RATE_LIMIT_LOG_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"rate_limit_{ts}_{int(time.time() * 1000) % 1_000_000}.json"
        path = os.path.join(RATE_LIMIT_LOG_DIR, fname)
        payload = {
            "timestamp_unix": time.time(),
            "ticker": ticker,
            "source": "finviz",
            "detail": detail,
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except Exception:
        pass


def get_cached_quote(ticker: str,
                     max_age_sec: int = 300) -> dict | None:
    """Return the disk-cached quote for `ticker` if its age is below
    max_age_sec. Returns None on miss or stale entry. Pure read; does
    not invoke Finviz."""
    if not ticker:
        return None
    tk = ticker.upper().strip()
    if not tk:
        return None
    cache = _load_disk_cache()
    entry = cache.get(tk)
    if not entry or not isinstance(entry, dict):
        return None
    ts = entry.get("ts", 0.0)
    quote = entry.get("quote")
    if not isinstance(quote, dict):
        return None
    try:
        age = time.time() - float(ts)
    except Exception:
        return None
    if age > max_age_sec:
        return None
    return quote


def set_cached_quote(ticker: str, quote_dict: dict) -> bool:
    """Persist `quote_dict` for `ticker` with current timestamp.
    Returns True on success. Best-effort; swallows IO errors."""
    if not ticker or not isinstance(quote_dict, dict):
        return False
    tk = ticker.upper().strip()
    if not tk:
        return False
    cache = dict(_load_disk_cache())  # copy to mutate
    cache[tk] = {"ts": time.time(), "quote": quote_dict}
    return _write_disk_cache(cache)


def _get_stale_cache_entry(ticker: str) -> dict | None:
    """Return the cached quote regardless of age. Used as the 429
    fallback. Returns None only if there's literally no cached entry."""
    if not ticker:
        return None
    tk = ticker.upper().strip()
    if not tk:
        return None
    cache = _load_disk_cache()
    entry = cache.get(tk)
    if not entry or not isinstance(entry, dict):
        return None
    quote = entry.get("quote")
    if not isinstance(quote, dict):
        return None
    # Attach the fetch timestamp so stale fallbacks carry their true age --
    # a stale quote without an as-of date reads as fresh downstream.
    ts = entry.get("ts")
    if ts and "cached_at" not in quote:
        quote = dict(quote)
        try:
            quote["cached_at"] = datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
        except Exception:
            pass
    return quote


def _is_rate_limit_error(err_text: str) -> bool:
    """True if the error text indicates a Finviz rate-limit (HTTP 429)
    or any other request-throttling signal."""
    if not err_text:
        return False
    lower = err_text.lower()
    return (
        "429" in lower
        or "too many requests" in lower
        or "rate limit" in lower
        or "rate-limit" in lower
        or "throttle" in lower
    )


def fetch_quote_cached(ticker: str,
                       max_age_sec: int = 300,
                       _finviz_fn: Callable[[str], dict] | None = None
                       ) -> dict | None:
    """Primary cache-aware quote fetcher. Returns a quote dict (with
    possible 'stale': True marker on 429 fallback) or None when there
    is no cache to fall back to.

    Flow:
      0. Try in-memory fast cache first.
      1. Try fresh disk cache -> return.
      2. Call _raw_finviz_quote.
      3. On success: persist in memory + disk + return.
      4. On error (esp. 429): try stale cache + log + return stale-marked.
      5. No cache at all: return None.

    _finviz_fn is the testing injection point. Production callers leave
    it None and the function imports iron_mind_finance._raw_finviz_quote.
    """
    if not ticker:
        return None
    tk = ticker.upper().strip()
    if not tk:
        return None

    # Step 0: check in-memory fast cache first
    now = time.time()
    cached = _finviz_cache.get(tk)
    if cached:
        ts, data = cached
        if now - ts < max_age_sec:
            return data

    # Step 1: fresh disk cache
    fresh = get_cached_quote(tk, max_age_sec=max_age_sec)
    if fresh is not None:
        _finviz_cache[tk] = (now, fresh)
        return fresh

    # Step 2: resolve the finviz callable
    if _finviz_fn is None:
        try:
            import iron_mind_finance as _FIN
            _finviz_fn = _FIN._raw_finviz_quote
        except Exception as e:
            stale = _get_stale_cache_entry(tk)
            if stale is not None:
                out = dict(stale)
                out["stale"] = True
                out["_stale_reason"] = f"finviz import failed: {e}"
                return out
            return None

    # Step 3: call finviz
    try:
        result = _finviz_fn(tk)
    except Exception as e:
        # The actual finviz_quote returns error dicts, not exceptions.
        # But test stubs may raise to simulate failures.
        err_text = f"finviz call raised: {type(e).__name__}: {e}"
        if _is_rate_limit_error(err_text):
            _log_rate_limit(tk, err_text)
        stale = _get_stale_cache_entry(tk)
        if stale is not None:
            out = dict(stale)
            out["stale"] = True
            out["_stale_reason"] = err_text
            return out
        return None

    if not isinstance(result, dict):
        return None

    # Step 4: handle Finviz's error-dict return shape
    if "_error" in result:
        err_text = result["_error"]
        if _is_rate_limit_error(err_text):
            _log_rate_limit(tk, err_text)
        stale = _get_stale_cache_entry(tk)
        if stale is not None:
            out = dict(stale)
            out["stale"] = True
            out["_stale_reason"] = err_text
            return out
        return None  # no cache to fall back to

    # Step 5: success -> persist in disk and memory, and return
    set_cached_quote(tk, result)
    _finviz_cache[tk] = (now, result)
    return result


# ─── Test helpers (intentionally underscored, not public API) ───────────────

def _clear_memory_cache() -> None:
    """Test-only: reset the in-process memo so the next read re-loads
    from disk. Used by the 'disk persistence across simulated restart'
    test."""
    global _DISK_MEMO, _DISK_MEMO_TS
    _DISK_MEMO = {}
    _DISK_MEMO_TS = 0.0
    # 2026-06-09 -- ALSO reset the Step-0 in-memory fast cache (added by the
    # Unified Cache Front Door, a888d2d). Leaving it warm leaked quotes across
    # tests in-process: the first test's NVDA answered every later test's fetch
    # before disk/finviz were ever consulted (the step31/step34 failure cluster).
    _finviz_cache.clear()
