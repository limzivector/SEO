"""
iron_mind_sec.py — Phase 2A.29.4.

SEC EDGAR layer for Iron Mind: insider trading (Form 4), 13F whale
ownership, XBRL companyfacts fallback for fundamentals, and 8-K material
event tracking. Free data — no plan tier, no rate limits beyond the
SEC's published 10 req/sec cap.

Ports from Commander 3 with refinements:

  • `_sec_load_ticker_map()`           — ticker→CIK map, 7-day cache
  • `_xbrl_fetch_companyfacts(cik)`   — full XBRL fact dict, 24h cache
  • `xbrl_capital_allocation(ticker)` — drop-in compatible with
                                          iron_mind_finance.fmp_capital_allocation
                                          when FMP returns 402
  • `insider_activity(ticker, ...)`   — Form 4 aggregation with
                                          10b5-1 plan vs discretionary
                                          discrimination
  • `whale_ownership(ticker)`         — reverse 13F lookup — which of
                                          our 9 curated super-investors
                                          hold this name
  • `material_events(ticker, ...)`    — recent 8-K filings

Public surface
==============
  configure(log_fn=None) -> None
  insider_activity(ticker, lookback_days=90, max_filings=30) -> dict
  whale_ownership(ticker) -> dict
  whale_watchlist_candidates(min_value_usd=50_000_000) -> dict
  material_events(ticker, days=30) -> dict
  xbrl_capital_allocation(ticker, years=5) -> dict
  sec_health_check() -> dict
  SEC_TOOL_IMPLS / SEC_TOOL_SCHEMAS

All public functions return either the expected payload or
{"_error": str}. They never raise.

Dependencies: stdlib only (urllib, json, re, xml.etree.ElementTree).
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as _ET
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import iron_mind_freshness as _FRESH  # shared data-age staleness chokepoint

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()

# ════════════════════════════════════════════════════════════════
# SEC EDGAR identification — required by SEC fair-access rules.
# Replace with your contact if forking.
# ════════════════════════════════════════════════════════════════

_SEC_UA = "Becerra Inc IronMind/2A.29 alex@becerrainc.com"

# Caches — module-level, process-lifetime persistence.
_sec_cache: dict[tuple, tuple[float, Any]] = {}
_insider_cache: dict[tuple, tuple[float, dict]] = {}
_WHALE_CACHE: dict[tuple, tuple[float, dict]] = {}

# Companyfacts blobs are the largest objects in the system (full XBRL fact
# history, multi-MB each). _sec_cache had no cap -> one entry per distinct ticker
# accumulated for the process lifetime -> the mcp leak (300MB -> 1.6GB/8h on the
# hot compounder_score path, 2026-06-16). Cap the in-memory copies; the disk
# cache (data/xbrl_cache/) backs every eviction, so a dropped entry just reloads.
_XBRL_MEM_CAP = 24


def _cap_xbrl_cache():
    """Evict the oldest in-memory companyfacts blobs beyond _XBRL_MEM_CAP."""
    keys = [k for k in _sec_cache if isinstance(k, tuple) and k and k[0] == "xbrl_facts"]
    overflow = len(keys) - _XBRL_MEM_CAP
    if overflow <= 0:
        return
    for k in sorted(keys, key=lambda kk: _sec_cache[kk][0])[:overflow]:
        _sec_cache.pop(k, None)


_DICT_CACHE_CAP = 150         # insider/whale lists are small but still unbounded


def _cap_cache(cache: dict, cap: int = _DICT_CACHE_CAP):
    """Evict oldest (ts, data) entries beyond cap -- same leak class as the
    SEC companyfacts cache; keeps insider/whale caches bounded (2026-06-16)."""
    if len(cache) <= cap:
        return
    for k in sorted(cache, key=lambda kk: cache[kk][0])[:len(cache) - cap]:
        cache.pop(k, None)


_XBRL_TTL = 24 * 3600       # 24h for XBRL facts (fundamentals don't change intraday)
_INSIDER_TTL = 24 * 3600    # 24h — Form 4s file within 2 business days
_INSIDER_REGULARITY_TTL = 7 * 86400  # 7d — insider calendar patterns shift slowly
_INSIDER_SCREEN_TTL = 6 * 3600  # 6h — opportunistic-buy universe screen
_WHALE_TTL = 6 * 86400      # 6 days — 13Fs are quarterly
_WHALE_DELTA_TTL = 24 * 3600  # 24h — quarter-over-quarter 13F delta
_EVENTS_TTL = 12 * 3600     # 12h — 8-K events are time-sensitive

# Law 17 Edge 1 — opportunistic insider classification (Cohen-Malloy-Pomorski).
# Cached per-owner-CIK: routine months derived from filing-date history.
_INSIDER_REGULARITY_CACHE: dict[tuple, tuple[float, dict]] = {}
# Law 17 Edge 3 — 13F quarter-delta. Cached per CIK.
_WHALE_DELTA_CACHE: dict[tuple, tuple[float, dict]] = {}

_SEC_TICKER_MAP_CACHE: dict[str, Any] = {"map": None, "ts": 0.0,
                                          "titles": None}
# Step 25B: thread-safe singleton lock for _sec_load_ticker_map. Without
# this, 8 parallel audit workers all see cache miss simultaneously and
# all fire the same HTTPS GET to SEC, tripping the 10 req/sec limit.
# The lock serialises the fetch so only ONE worker does network work
# per cold start; the rest wait and read the populated cache.
_SEC_TICKER_MAP_LOCK = threading.RLock()

# Step 25B: SEC request semaphore. Caps concurrent SEC HTTP requests at
# 3, well under the 10/sec limit. Defense in depth on top of the singleton
# ticker map -- protects subsequent xbrl_capital_allocation calls too.
_SEC_HTTP_SEMAPHORE = threading.BoundedSemaphore(3)

# Process-wide PACE limiter (2026-06-18): the Semaphore caps concurrency at 3 but
# still lets 3 SEC calls fire in the same instant -- under the whale-13F load (9
# managers x several filings) + a concurrent compounder sweep that burst tripped
# SEC's 429 across the whole pipe (the live edge scan came back blind). SEC's
# documented limit is 10 req/s; this gates EVERY SEC HTTP call to >= _SEC_MIN_INTERVAL
# apart process-wide (~8 req/s), so a 429 from our own burstiness is structurally
# impossible. Lock held only across the short sleep, never the HTTP call.
_SEC_PACE_LOCK = threading.Lock()
_SEC_LAST_CALL = [0.0]
_SEC_MIN_INTERVAL = 0.12


def _sec_pace() -> None:
    """Block until >= _SEC_MIN_INTERVAL since the last SEC HTTP call (anti-burst 429)."""
    with _SEC_PACE_LOCK:
        wait = _SEC_MIN_INTERVAL - (time.time() - _SEC_LAST_CALL[0])
        if wait > 0:
            time.sleep(wait)
        _SEC_LAST_CALL[0] = time.time()

# Step 25B: disk persistence for the ticker map. SEC's company_tickers.json
# updates roughly monthly (new listings, delistings); 30-day TTL is safe.
# Path is module-global + monkeypatchable for tests (F4 discipline).
SEC_TICKER_MAP_DISK_PATH = str(
    BASE_DIR / "data" / "cache" / "sec_ticker_map.json"
)
_SEC_TICKER_MAP_DISK_TTL = 30 * 86400  # 30 days


_LOG: Callable[[str], None] = print


def configure(log_fn: Callable[[str], None] | None = None) -> None:
    global _LOG
    if log_fn is not None:
        _LOG = log_fn


def _log(msg: str) -> None:
    try:
        _LOG(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


def _sec_get_json(url: str, timeout_sec: int = 20) -> Any:
    """Single GET to SEC EDGAR. Returns parsed JSON or {"_error": str}.

    Step 25B: wrapped in _SEC_HTTP_SEMAPHORE so at most 3 concurrent SEC
    HTTP requests are in flight at any time. Under SEC's 10 req/sec
    limit with comfortable headroom -- prevents the cold-cache burst
    that tripped 429s on Alex's 17-position audit.
    """
    # Bounded retry + jittered backoff so a transient 429/503 (a cold-sweep
    # rate-limit blip) doesn't degrade a grade -- it recovers instead. A
    # permanent error (404 etc.) returns immediately. The backoff sleep is
    # OUTSIDE the semaphore so a waiting worker isn't blocked while we wait.
    last_err = {"_error": "SEC fetch: no attempt"}
    for _attempt in range(3):  # initial + 2 retries
        with _SEC_HTTP_SEMAPHORE:
            try:
                _sec_pace()   # anti-burst: >=0.12s between any two SEC hits
                req = urllib.request.Request(
                    url, headers={"User-Agent": _SEC_UA})
                with urllib.request.urlopen(req, timeout=timeout_sec) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                last_err = {"_error": f"SEC HTTP {e.code}: {e.reason}"}
                if e.code not in (429, 503):
                    return last_err  # permanent -- don't retry
            except urllib.error.URLError as e:
                last_err = {"_error": f"SEC network error: {e.reason}"}
            except Exception as e:
                return {"_error": f"SEC fetch failed: {type(e).__name__}: {e}"}
        if _attempt < 2:
            time.sleep(0.4 * (2 ** _attempt) + random.uniform(0, 0.3))
    return last_err


def _sec_get_text(url: str, timeout_sec: int = 20) -> str | dict:
    """Single GET returning text. Returns str on success or {_error: str}.
    Step 25B: throttled by _SEC_HTTP_SEMAPHORE like _sec_get_json."""
    with _SEC_HTTP_SEMAPHORE:
        try:
            _sec_pace()   # anti-burst: >=0.12s between any two SEC hits
            req = urllib.request.Request(
                url, headers={"User-Agent": _SEC_UA})
            with urllib.request.urlopen(req, timeout=timeout_sec) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return {"_error": f"SEC HTTP {e.code}: {e.reason}"}
        except Exception as e:
            return {"_error": f"SEC fetch failed: {type(e).__name__}: {e}"}


# ════════════════════════════════════════════════════════════════
# Ticker → CIK map
# ════════════════════════════════════════════════════════════════

def _sec_ticker_map_load_from_disk() -> dict | None:
    """Step 25B: read the persisted ticker map from disk if fresh.
    Returns the full envelope dict {map, titles, ts} or None on
    miss / corruption / expiry."""
    p = SEC_TICKER_MAP_DISK_PATH
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            envelope = json.load(f)
    except Exception:
        return None
    if not isinstance(envelope, dict):
        return None
    try:
        ts = float(envelope.get("ts") or 0)
    except Exception:
        return None
    if ts <= 0 or time.time() - ts > _SEC_TICKER_MAP_DISK_TTL:
        return None
    if not isinstance(envelope.get("map"), dict):
        return None
    return envelope


def _sec_ticker_map_save_to_disk(m: dict, title_map: dict, ts: float) -> None:
    """Step 25B: persist the ticker map so process restart doesn't
    refetch. Best-effort; IO errors are swallowed."""
    p = SEC_TICKER_MAP_DISK_PATH
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        envelope = {"map": m, "titles": title_map, "ts": ts,
                    "_source": "company_tickers.json",
                    "_ttl_secs": _SEC_TICKER_MAP_DISK_TTL}
        with open(p, "w", encoding="utf-8") as f:
            json.dump(envelope, f, ensure_ascii=False)
    except Exception:
        pass


def _sec_load_ticker_map() -> dict[str, str]:
    """Load SEC's ticker→CIK map. Step 25B: thread-safe singleton with
    disk persistence (30-day TTL). 8 parallel audit workers all see
    cache-miss simultaneously -- the lock serialises so only one
    worker fetches over the network.

    Order:
      1. In-memory cache hit (7-day TTL) -> return
      2. Acquire lock; double-check in-memory cache
      3. Disk cache hit (30-day TTL) -> populate in-memory + return
      4. Network fetch via _sec_get_json (semaphore-throttled)
      5. Populate in-memory AND disk on success
      6. On failure: cache None for 60s ("negative cache") so we don't
         retry-storm during a transient outage
    """
    now = time.time()
    cached = _SEC_TICKER_MAP_CACHE.get("map")
    if cached and now - _SEC_TICKER_MAP_CACHE.get("ts", 0) < 7 * 86400:
        return cached

    # Acquire the singleton lock: only one worker does network work
    # per cold start. Other workers wait here, then see the populated
    # cache on re-check below.
    with _SEC_TICKER_MAP_LOCK:
        # Double-check pattern: another worker may have populated the
        # cache while we waited for the lock.
        now = time.time()
        cached = _SEC_TICKER_MAP_CACHE.get("map")
        if cached and now - _SEC_TICKER_MAP_CACHE.get("ts", 0) < 7 * 86400:
            return cached

        # Negative cache: if the last attempt failed less than 60s ago,
        # don't retry. Prevents retry-storms during transient outages.
        last_fail = _SEC_TICKER_MAP_CACHE.get("last_fail_ts") or 0
        if last_fail and now - last_fail < 60:
            return _SEC_TICKER_MAP_CACHE.get("map") or {}

        # Disk cache.
        disk_envelope = _sec_ticker_map_load_from_disk()
        if disk_envelope:
            m = disk_envelope["map"]
            title_map = disk_envelope.get("titles") or {}
            ts = float(disk_envelope.get("ts") or now)
            _SEC_TICKER_MAP_CACHE["map"] = m
            _SEC_TICKER_MAP_CACHE["titles"] = title_map
            _SEC_TICKER_MAP_CACHE["ts"] = ts
            _SEC_TICKER_MAP_CACHE.pop("last_fail_ts", None)
            return m

        # Network fetch -- semaphore-throttled inside _sec_get_json.
        raw = _sec_get_json("https://www.sec.gov/files/company_tickers.json")
        if isinstance(raw, dict) and "_error" in raw:
            _log(f"[SEC] ticker map fetch failed: {raw['_error']}")
            _SEC_TICKER_MAP_CACHE["last_fail_ts"] = now
            return _SEC_TICKER_MAP_CACHE.get("map") or {}
        if not isinstance(raw, dict):
            _SEC_TICKER_MAP_CACHE["last_fail_ts"] = now
            return _SEC_TICKER_MAP_CACHE.get("map") or {}

        m: dict[str, str] = {}
        title_map: dict[str, str] = {}
        for entry in raw.values():
            if not isinstance(entry, dict):
                continue
            t = (entry.get("ticker") or "").upper()
            cik = entry.get("cik_str")
            title = (entry.get("title") or "").upper()
            if t and cik is not None:
                m[t] = str(cik).zfill(10)
                if title:
                    title_map[title] = t
        _SEC_TICKER_MAP_CACHE["map"] = m
        _SEC_TICKER_MAP_CACHE["titles"] = title_map
        _SEC_TICKER_MAP_CACHE["ts"] = now
        _SEC_TICKER_MAP_CACHE.pop("last_fail_ts", None)
        _sec_ticker_map_save_to_disk(m, title_map, now)
        return m


def _sec_title_to_ticker_map() -> dict[str, str]:
    """Return company-title → ticker (uppercased). Used by 13F resolver."""
    _sec_load_ticker_map()
    return _SEC_TICKER_MAP_CACHE.get("titles") or {}


def _resolve_cik(ticker: str) -> str | None:
    """Return zero-padded 10-digit CIK for `ticker` or None."""
    if not ticker:
        return None
    tmap = _sec_load_ticker_map()
    return tmap.get(ticker.upper().lstrip("$").strip())


# ════════════════════════════════════════════════════════════════
# XBRL companyfacts — fundamentals fallback when FMP returns 402
# ════════════════════════════════════════════════════════════════

_XBRL_DISK_CACHE_DIR = BASE_DIR / "data" / "xbrl_cache"
_XBRL_DISK_TTL = 7 * 86400  # 7-day disk cache (fundamentals quarterly)


def _xbrl_disk_path(cik: str) -> Path:
    return _XBRL_DISK_CACHE_DIR / f"CIK{cik}.json"


def _xbrl_disk_load(cik: str) -> dict | None:
    """Phase 2A.29.6 — read XBRL companyfacts from disk cache if fresh.
    Returns the parsed dict or None if missing/stale/corrupt."""
    path = _xbrl_disk_path(cik)
    try:
        if not path.exists():
            return None
        age = time.time() - path.stat().st_mtime
        if age > _XBRL_DISK_TTL:
            return None
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        _log(f"[XBRL] disk cache read failed for {cik}: {e}")
        return None


def _xbrl_disk_save(cik: str, data: dict) -> None:
    """Phase 2A.29.6 — persist XBRL companyfacts to disk so restarts
    don't re-fetch ~200 tickers from SEC. Best-effort; failure tolerated."""
    try:
        _XBRL_DISK_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _xbrl_disk_path(cik)
        # Write to .tmp then rename for atomic replace.
        tmp_path = path.with_suffix(".tmp")
        with tmp_path.open("w", encoding="utf-8") as f:
            json.dump(data, f)
        tmp_path.replace(path)
    except Exception as e:
        _log(f"[XBRL] disk cache write failed for {cik}: {e}")


def _xbrl_fetch_companyfacts(cik: str) -> dict:
    """Fetch SEC companyfacts JSON for a 10-digit zero-padded CIK.

    Returns the raw facts dict or `{"_error": str}`.

    Three-tier cache (Phase 2A.29.6):
      1. In-memory `_sec_cache` (process lifetime, 24h TTL)
      2. On-disk `data/xbrl_cache/CIK{cik}.json` (7-day TTL, survives
         restarts — the killer feature for fast reboots)
      3. Network fetch from data.sec.gov

    With the disk cache, a fresh Iron Mind boot can rank the full
    universe in ~30 sec instead of ~3 min after the first cold run.
    """
    cache_key = ("xbrl_facts", cik)
    now = time.time()
    cached = _sec_cache.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _XBRL_TTL:
            return data
    # Try disk cache before hitting the network.
    disk_data = _xbrl_disk_load(cik)
    if disk_data is not None:
        _sec_cache[cache_key] = (now, disk_data)
        _cap_xbrl_cache()
        return disk_data
    # Network fetch.
    url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
    data = _sec_get_json(url, timeout_sec=20)
    if isinstance(data, dict) and "_error" not in data:
        _sec_cache[cache_key] = (now, data)
        _cap_xbrl_cache()
        _xbrl_disk_save(cik, data)
    return data


def force_refresh_companyfacts(ticker: str) -> bool:
    """Bust the companyfacts cache for one ticker and refetch from SEC -- but
    at most once per 24h (returns False if the disk cache is already <24h
    old). Called by the compounder when a grade comes back fiscally STALE:
    the 7-day disk TTL would otherwise leave a foreign filer's fresh 20-F
    unseen for up to a week after it lands (TSM class, 2026-06-09)."""
    cik = _resolve_cik(ticker.upper().lstrip("$").strip())
    if not cik:
        return False
    path = _xbrl_disk_path(cik)
    try:
        if os.path.exists(path) and (time.time() - os.path.getmtime(path)) < 86400:
            return False  # already re-checked within 24h -- nothing new to gain
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        return False
    _sec_cache.pop(("xbrl_facts", cik), None)
    fresh = _xbrl_fetch_companyfacts(cik)
    return isinstance(fresh, dict) and "_error" not in fresh


# ════════════════════════════════════════════════════════════════
# FILING WATCHER — event-driven freshness (2026-06-12)
# ════════════════════════════════════════════════════════════════
# Age-based staleness asks "how old is this?"; the watcher asks "did a new
# filing just land?" -- the difference between noticing TSM's 20-F within
# hours and noticing it when a threshold trips weeks later.

_FUNDAMENTAL_FORMS = ("10-K", "10-Q", "20-F", "40-F")
FILING_WATCH_PATH = BASE_DIR / "data" / "filing_watch.json"


def check_new_fundamental_filings(tickers: list) -> dict:
    """Detect NEW fundamental filings (10-K/10-Q/20-F/40-F incl. amendments)
    since the last run, per ticker, via the SEC submissions feed (tiny, free).
    On a new filing: bust the companyfacts cache unconditionally (the 24h
    force_refresh gate is for guesses; a new filing DATE is a certainty) so
    the very next grade is computed on the new numbers.

    First sighting of a ticker just baselines it -- no retro storm.
    Returns {checked, new_filings: [{ticker, form, filed}], errors}."""
    try:
        state = json.loads(FILING_WATCH_PATH.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    out = {"checked": 0, "new_filings": [], "errors": 0}
    for tk in sorted({str(t).upper().strip() for t in (tickers or []) if t}):
        cik = _resolve_cik(tk)
        if not cik:
            continue
        sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
        if not isinstance(sub, dict) or "_error" in sub:
            out["errors"] += 1
            continue
        out["checked"] += 1
        recent = (sub.get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        newest, newest_form = "", ""
        for f, d in zip(forms, dates):
            if str(f).upper().startswith(_FUNDAMENTAL_FORMS) and str(d) > newest:
                newest, newest_form = str(d), str(f)
        if not newest:
            continue
        prev = state.get(tk)
        state[tk] = newest
        if prev is None or newest <= prev:
            continue   # baseline, or nothing new
        out["new_filings"].append({"ticker": tk, "form": newest_form, "filed": newest})
        try:   # unconditional bust: a new filing date is proof, not a guess
            p = _xbrl_disk_path(cik)
            if os.path.exists(p):
                os.remove(p)
            _sec_cache.pop(("xbrl_facts", cik), None)
        except OSError:
            pass
    try:
        FILING_WATCH_PATH.parent.mkdir(parents=True, exist_ok=True)
        FILING_WATCH_PATH.write_text(json.dumps(state, indent=1, sort_keys=True),
                                      encoding="utf-8")
    except Exception as e:
        _LOG(f"[FILING-WATCH] state write failed: {e}")
    return out


def _xbrl_annual_series(facts: dict, concept_candidates: tuple,
                          unit_key: str = "USD",
                          as_of_filed: str | None = None) -> list[tuple[str, float]]:
    """Extract an annual time series from XBRL facts.

    2026-05-12 fix — UNION across all concept_candidates, NOT first-match-
    wins. Many filers (META, MSFT, CPRT, AVGO, MU, VRT) report the same
    metric under DIFFERENT concept names across years due to ASC 606 /
    Topic 842 / other taxonomy migrations:
      • META: "Revenues" 2010-2017, then "RevenueFromContractWith
        CustomerExcludingAssessedTax" 2018-present
      • MSFT: same migration around FY2018
      • CPRT: similar revenue concept switch
    The OLD first-match logic returned only the OLD years (pre-migration),
    making revenue look stale, FCF-margin / capital-allocation lookups
    return 0 against newer date keys, and pushing composite scores into
    SELL territory. The fix: aggregate ALL concept aliases into one FY-
    indexed map; latest-filed entry wins on FY collision. This gives
    the full multi-year window the scorers were designed for.

    Returns sorted [(end_date, value)] for FY/10-K|20-F|40-F filings.
    Empty list if no data. Handles us-gaap AND ifrs-full for foreign filers.
    """
    facts_root = facts.get("facts", {})
    us_gaap = facts_root.get("us-gaap", {}) or {}
    ifrs_full = facts_root.get("ifrs-full", {}) or {}
    pool = {**us_gaap, **ifrs_full}
    # Phase 2A.32 BUG 5 — foreign filers report in their reporting currency,
    # not USD. ASML files 20-F with ifrs-full concepts under unit "EUR"; TSM
    # under "TWD"; AZN under "USD" (dual-listed); Honda under "JPY". The
    # previous USD-only lookup silently dropped ALL revenue / OCF / capex
    # rows for these tickers, producing the recurring
    # "XBRL incomplete for ASML — revenue or OCF missing" error.
    _FOREIGN_CURRENCY_UNITS = ("EUR", "GBP", "JPY", "TWD", "CHF", "CAD",
                                 "DKK", "SEK", "NOK", "AUD", "CNY", "HKD",
                                 "INR", "KRW", "BRL", "MXN", "SGD", "ZAR")

    # END-DATE-indexed: each period END date maps to the latest-FILED entry
    # across ALL matching concept aliases. This unions META's "Revenues"
    # (2010-2017) with "RevenueFromContractWithCustomerExcludingAssessedTax"
    # (2018-present) into one continuous series.
    #
    # 2026-06-03 ROOT-CAUSE fix — key by the period END date, NOT the
    # filing's `fy` cover-page tag. In SEC companyfacts, every annual 10-K
    # restates 2 prior comparative years, and ALL THREE periods carry the
    # SAME `fy` (the report's fiscal year). MU's FY2025 10-K, for example,
    # tags end=2025-08-28, end=2024-08-29 AND end=2023-08-31 all as fy=2025.
    # Keying by `fy` collided those three into one slot; because the oldest
    # comparative (2023-08-31) sorts first in the units array and ties on
    # `filed`, it WON the slot — so fy 2023/2024/2025 all resolved to the
    # FY2023 value, and the real FY2024/FY2025 figures vanished. Downstream
    # this surfaced as "newest fiscal year = FY2023" → stale grades (the
    # MU F→SELL incident). Keying by `end` gives one row per real period;
    # latest-`filed` on collision still picks up restatements.
    seen_by_end: dict = {}
    matched_any_concept = False
    for concept in concept_candidates:
        block = pool.get(concept)
        if not block:
            continue
        units = (block.get("units") or {}).get(unit_key)
        if not units:
            # Fallback for share-count concepts.
            if unit_key == "shares":
                for ualt in ("shares", "pure"):
                    units = (block.get("units") or {}).get(ualt)
                    if units:
                        break
            # Phase 2A.32 BUG 5 — for monetary units default ("USD"),
            # try every known reporting currency before giving up. The
            # first non-empty list wins. (We do NOT mix currencies within
            # a single series — that would produce nonsense values — but
            # for a given ticker, only ONE currency block will be populated.)
            if not units and unit_key == "USD":
                for ualt in _FOREIGN_CURRENCY_UNITS:
                    units = (block.get("units") or {}).get(ualt)
                    if units:
                        break
            # Per-share lookups (USD/shares) — try the same currency variants.
            if not units and unit_key == "USD/shares":
                for ualt in _FOREIGN_CURRENCY_UNITS:
                    units = (block.get("units") or {}).get(f"{ualt}/shares")
                    if units:
                        break
            if not units:
                continue
        matched_any_concept = True
        for entry in units:
            fp = entry.get("fp")
            form = entry.get("form", "")
            if fp != "FY":
                continue
            if not (form.startswith("10-K") or form.startswith("20-F")
                    or form == "40-F"):
                continue
            # POINT-IN-TIME mode (backtests): only facts FILED on or before the
            # cutoff existed at that date -- later restatements are hindsight.
            # LIVE mode (as_of_filed=None): the implicit cutoff is TODAY -- a
            # future-dated `filed` (SEC clock-skew, bad XBRL, or a poisoned disk
            # cache) must never win the period slot and poison the live value.
            _filed10 = (entry.get("filed") or "")[:10]
            _cutoff10 = as_of_filed[:10] if as_of_filed else datetime.now().strftime("%Y-%m-%d")
            if _filed10 and _filed10 > _cutoff10:
                continue
            end = entry.get("end")
            val = entry.get("val")
            if end is None or val is None:
                continue
            existing = seen_by_end.get(end)
            # filed is ISO YYYY-MM-DD in companyfacts; slice to 10 chars so a
            # hypothetical timestamp suffix can never corrupt the lexicographic
            # latest-filed-wins comparison (restatement dedup).
            if existing is None or (entry.get("filed") or "")[:10] > (existing.get("filed") or "")[:10]:
                seen_by_end[end] = entry
    if not matched_any_concept:
        return []
    annual: list[tuple[str, float]] = []
    for end_key in sorted(seen_by_end):
        e = seen_by_end[end_key]
        try:
            annual.append((e["end"], float(e["val"])))
        except (TypeError, ValueError):
            continue
    return annual


def _xbrl_latest_filing_activity(facts: dict, concepts: tuple) -> dict:
    """Scan the given concepts across ALL forms/periods (10-K AND 10-Q/6-K,
    any fp) and return {latest_filed, latest_period_end}. This is the
    'is the issuer still alive and filing?' signal: an annual series can be
    legitimately ~14 months old on a normal 10-K cadence while fresh 10-Qs
    prove the feed is healthy -- versus the MU class where NOTHING recent
    exists and the staleness means the data is genuinely dead."""
    latest_filed, latest_end = "", ""
    try:
        pool = {}
        for taxo in ("us-gaap", "ifrs-full"):
            pool.update((facts.get("facts") or {}).get(taxo) or {})
        for concept in concepts:
            block = pool.get(concept)
            if not block:
                continue
            for units in (block.get("units") or {}).values():
                for entry in units or []:
                    f = (entry.get("filed") or "")[:10]
                    e = (entry.get("end") or "")[:10]
                    if f > latest_filed:
                        latest_filed = f
                    if e > latest_end:
                        latest_end = e
    except Exception:
        pass
    return {"latest_filed": latest_filed or None,
            "latest_period_end": latest_end or None}


# ── CUSTOM-EXTENSION R&D (2026-06-19) ───────────────────────────────────────────
# A few filers report their R&D-equivalent under a COMPANY EXTENSION concept that the
# SEC companyfacts API strips (it returns only standard taxonomies). AMZN is the
# canonical case: its ~$80-110B "Technology and infrastructure" (formerly "Technology
# and content") is `amzn:TechnologyAndInfrastructureExpense`, invisible to _series().
# For these names we parse the value straight from the 10-K inline-XBRL instance.
# Registry: TICKER -> ordered list of extension concept local-names (newest naming first).
_CUSTOM_RD_CONCEPTS: dict[str, tuple[str, ...]] = {
    "AMZN": ("TechnologyAndInfrastructureExpense", "TechnologyAndContentExpense"),
}
_EXT_RD_CACHE: dict[str, tuple[float, list]] = {}
_EXT_RD_TTL = 7 * 86400   # 10-Ks are annual; a week is plenty


def _xbrl_extension_annual(cik: str, local_names: tuple[str, ...]) -> list:
    """Extract a COMPANY-EXTENSION concept's full-year values from the most recent
    10-K inline-XBRL filings (companyfacts omits extensions). Returns [(end_date, value)]
    in the same shape as _series so the caller can treat it identically. Best-effort;
    returns [] on any failure. Cached per-CIK (7d)."""
    import re as _re
    from datetime import date as _date
    ckey = cik + "|" + ",".join(local_names)
    now = time.time()
    hit = _EXT_RD_CACHE.get(ckey)
    if hit and now - hit[0] < _EXT_RD_TTL:
        return hit[1]
    out: dict[int, tuple[str, float]] = {}
    try:
        sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
        rec = (sub or {}).get("filings", {}).get("recent", {})
        forms, accs, docs = rec.get("form", []), rec.get("accessionNumber", []), rec.get("primaryDocument", [])
        tenks = [(accs[i].replace("-", ""), docs[i])
                 for i, f in enumerate(forms) if f == "10-K"][:3]   # 3 filings ~= 5 fiscal years (each 10-K income stmt = 3 yrs)
        name_alt = "|".join(_re.escape(n) for n in local_names)
        fact_re = _re.compile(
            r'<ix:nonfraction[^>]*name="[A-Za-z0-9]+:(?:' + name_alt + r')"[^>]*>(.*?)</ix:nonfraction>',
            _re.S | _re.I)
        ctx_re = _re.compile(r'<[a-z0-9]*:?context[^>]*id="([^"]+)"[^>]*>(.*?)</[a-z0-9]*:?context>', _re.S | _re.I)
        for acc, doc in tenks:
            html = _sec_get_text(f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc}/{doc}")
            if isinstance(html, dict):
                continue
            ctx: dict[str, tuple] = {}
            for cm in ctx_re.finditer(html):
                body = cm.group(2)
                sd = _re.search(r"startDate>([0-9-]+)<", body)
                ed = _re.search(r"endDate>([0-9-]+)<", body)
                dim = ("segment" in body.lower()) or ("explicitmember" in body.lower())
                if sd and ed:
                    ctx[cm.group(1)] = (sd.group(1), ed.group(1), dim)
            for fm in fact_re.finditer(html):
                blob = fm.group(0)
                cref = _re.search(r'contextref="([^"]+)"', blob, _re.I)
                if not cref or cref.group(1) not in ctx:
                    continue
                sd, ed, dim = ctx[cref.group(1)]
                if dim:                          # skip dimensional/segment breakdowns
                    continue
                try:
                    days = (_date.fromisoformat(ed) - _date.fromisoformat(sd)).days
                except Exception:
                    continue
                if not (330 <= days <= 400):      # full-year only
                    continue
                raw = _re.sub(r"[^0-9.]", "", _re.sub(r"<[^>]+>", "", fm.group(1)))
                if not raw:
                    continue
                sc = _re.search(r'scale="(-?\d+)"', blob, _re.I)
                sg = _re.search(r'sign="([^"]+)"', blob, _re.I)
                try:
                    val = float(raw) * (10 ** int(sc.group(1) if sc else 0))
                except Exception:
                    continue
                if sg and sg.group(1) == "-":
                    val = -val
                fy = int(ed[:4])
                if fy not in out:                 # newest filing wins (processed first)
                    out[fy] = (ed, val)
    except Exception as e:
        _log(f"[SEC] extension R&D parse failed for CIK {cik}: {e}")
    series = sorted(out.values(), key=lambda t: t[0])
    _EXT_RD_CACHE[ckey] = (now, series)
    _cap_cache(_EXT_RD_CACHE)
    return series


def xbrl_capital_allocation(ticker: str, years: int = 5,
                             as_of_filed: str | None = None) -> dict:
    """Drop-in compatible with fmp_capital_allocation when FMP is blocked.

    Computes ROIC, FCF, FCF margin, R&D intensity, buybacks, dividends,
    M&A, shareholder yield, FCF per share — all from raw XBRL line items.
    Coverage best for US 10-K filers; foreign 20-F has partial coverage.

    Returns same shape as fmp_capital_allocation, with `_source: "sec_xbrl"`
    flag so callers can distinguish data origin.
    """
    ticker = ticker.upper().lstrip("$").strip()
    if not ticker:
        return {"_error": "empty ticker"}
    cik = _resolve_cik(ticker)
    if not cik:
        return {"_error": f"no SEC CIK for {ticker}"}
    facts = _xbrl_fetch_companyfacts(cik)
    if isinstance(facts, dict) and "_error" in facts:
        return facts

    # Pull each line item. Try multiple concept names per metric since
    # filers differ (Buffett-class filers use cleaner us-gaap; smaller
    # companies sometimes vary). Order matters — first match wins.
    #
    # Phase 2A.29.6 — added ifrs-full equivalents for 20-F foreign filers
    # (TSM, ASML, NVO, SAP, NVS, AZN, TTE, etc.) that previously fell
    # through to "INSUFFICIENT DATA". IFRS uses different concept names:
    # "Revenue" → "Revenue" (often the same), but ROIC inputs differ.
    def _series(concepts, unit_key="USD"):
        # All series share the same point-in-time cutoff (None = live mode).
        return _xbrl_annual_series(facts, concepts, unit_key, as_of_filed=as_of_filed)

    _REV_CONCEPTS = (
        # us-gaap
        "Revenues", "SalesRevenueNet",
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueGoodsNet", "Revenue",
        # ifrs-full
        "Revenue",
        "RevenueFromSaleOfGoods",
        "RevenueFromRenderingOfServices",
    )
    revenue = _series(_REV_CONCEPTS)
    # REPORTING CURRENCY (2026-06-16): the XBRL series silently use whichever
    # currency block matched (USD -> EUR -> TWD ...). DCF and FCF-yield compare
    # FCF to a USD price, so a non-USD filer (TSM=TWD ~32:1, ASML=EUR) produces a
    # garbage 30x "discount" -> a false BUY. Detect + surface the currency so
    # those consumers can refuse (or FX-convert) instead of emitting nonsense.
    _CCY_SET = frozenset(("EUR", "GBP", "JPY", "TWD", "CHF", "CAD", "DKK", "SEK",
                          "NOK", "AUD", "CNY", "HKD", "INR", "KRW", "BRL", "MXN",
                          "SGD", "ZAR"))
    _pool_ccy = {}
    for _taxo in ("us-gaap", "ifrs-full"):
        _pool_ccy.update((facts.get("facts") or {}).get(_taxo) or {})
    reporting_ccy = "USD"
    for _c in _REV_CONCEPTS:
        _u = (_pool_ccy.get(_c) or {}).get("units") or {}
        if "USD" in _u:
            reporting_ccy = "USD"
            break
        _foreign = next((k for k in _u if k in _CCY_SET), None)
        if _foreign:
            reporting_ccy = _foreign
            break
    net_income = _series((
        # us-gaap
        "NetIncomeLoss", "ProfitLoss",
        "NetIncomeLossAvailableToCommonStockholdersBasic",
        # ifrs-full
        "ProfitLoss",
        "ProfitLossAttributableToOwnersOfParent",
    ))
    ocf = _series((
        # us-gaap
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByOperatingActivities",
        "CashFlowFromOperatingActivities",
        # ifrs-full
        "CashFlowsFromUsedInOperatingActivities",
    ))
    capex = _series((
        # us-gaap
        "PaymentsToAcquirePropertyPlantAndEquipment",
        # 2026-06-07 — many large filers tag capex as "ProductiveAssets" instead,
        # so the old list read capex=0 for NVDA, AMZN, LLY, ANET, V, ISRG and
        # overstated their FCF (FCF = OCF - capex) and capital_intensity score.
        # The series does a UNION (latest-filed wins per period-end), so this is
        # additive — names already on PropertyPlantAndEquipment are unchanged.
        "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
        "PaymentsToAcquireOtherPropertyPlantAndEquipment",
        "PaymentsForCapitalImprovements",
        "PurchaseOfPropertyPlantAndEquipment",
        # ifrs-full
        "PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
        # NOTE: do NOT include ProceedsFromSalesOf... here -- that's a cash INFLOW
        # (asset disposals), not capex; unioning it understated FCF and contaminated
        # capital_intensity with a wrong-sign line item (2026-06-16).
    ))
    buybacks = _series((
        "PaymentsForRepurchaseOfCommonStock",
        "StockRepurchasedDuringPeriodValue",
        "PaymentsForRepurchaseOfEquity",
        # ifrs-full
        "PaymentsToAcquireOrRedeemEntitysShares",
    ))
    dividends = _series((
        "PaymentsOfDividendsCommonStock",
        "PaymentsOfDividends",
        "Dividends",
        # ifrs-full
        "DividendsPaidClassifiedAsFinancingActivities",
        "DividendsPaid",
    ))
    m_and_a = _series((
        "PaymentsToAcquireBusinessesNetOfCashAcquired",
        "PaymentsToAcquireBusinessesGross",
        "BusinessCombinationConsiderationTransferred",
        # ifrs-full
        "CashFlowsFromUsedInObtainingControlOfSubsidiariesOrOtherBusinesses",
    ))
    rd = _series((
        "ResearchAndDevelopmentExpense",
        "ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
        # ifrs-full
        "ResearchAndDevelopmentExpense",
    ))
    # Custom-extension R&D (AMZN "Technology and infrastructure", etc.): companyfacts
    # strips company extension tags, so parse it from the 10-K inline-XBRL when the
    # standard concept is empty for a known filer. Keeps AMZN's ~$80-110B furnace visible.
    if not rd and ticker in _CUSTOM_RD_CONCEPTS:
        rd = _xbrl_extension_annual(cik, _CUSTOM_RD_CONCEPTS[ticker])
    sbc = _series((
        "ShareBasedCompensation",
        "AllocatedShareBasedCompensationExpense",
        # ifrs-full
        "AdjustmentsForShareBasedPayments",
    ))
    diluted_shs = _series((
        "WeightedAverageNumberOfDilutedSharesOutstanding",
        "WeightedAverageNumberOfSharesOutstandingDiluted",
        # ifrs-full
        "WeightedAverageShares",
        "AdjustedWeightedAverageShares",
    ), unit_key="shares")
    eps_diluted = _series((
        "EarningsPerShareDiluted",
        # ifrs-full
        "DilutedEarningsLossPerShare",
    ), unit_key="USD/shares")
    total_assets = _series((
        "Assets",
        # ifrs-full
        "Assets",
    ))
    total_liab = _series((
        "Liabilities",
        # ifrs-full
        "Liabilities",
    ))
    # DIRECT equity (2026-06-16): some filers (MCD, others) do NOT tag a total
    # "Liabilities" subtotal in XBRL, so equity=Assets-Liabilities silently became
    # equity=Assets (tl=0) -> invested capital hugely overstated -> ROIC crushed
    # (MCD read 6.7% vs ~28% real). Read StockholdersEquity directly -- it carries
    # the true (often NEGATIVE for buyback machines) value -- and fall back to
    # Assets-Liabilities only when the equity tag is absent.
    stockholders_equity = _series((
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
        # ifrs-full
        "Equity",
        "EquityAttributableToOwnersOfParent",
    ))
    goodwill = _series((
        "Goodwill",
        # ifrs-full
        "Goodwill",
    ))
    intangibles = _series((
        "IntangibleAssetsNetExcludingGoodwill",
        "FiniteLivedIntangibleAssetsNet",
        # ifrs-full
        "IntangibleAssetsOtherThanGoodwill",
    ))
    gross_profit = _series((
        "GrossProfit",
        "GrossProfitExcludingAssetsHeldForSale",
        # ifrs-full
        "GrossProfit",
    ))
    # 2026-06-12 — many filers (payment networks V/MA, services BKNG, some
    # retailers) do NOT tag a GrossProfit SUBTOTAL in XBRL; they report
    # Revenue and Cost-of-Revenue separately. Without a COGS fallback their
    # gross_margin_pct came back 0 -> the pricing_power dimension went
    # insufficient -> stuck at 5/8 and never cached. Derive GP = Rev - COGS
    # below when GrossProfit is absent.
    cost_of_revenue = _series((
        "CostOfRevenue",
        "CostOfGoodsAndServicesSold",
        "CostOfGoodsSold",
        "CostOfServices",
        # ifrs-full
        "CostOfSales",
    ))
    # 2026-06-16 — PRECISE capital-employed ROIC inputs (real money: book-ROIC is
    # meaningless for buyback machines). ROIC = NOPAT / Invested Capital, where
    # NOPAT = OperatingIncome x (1 - effective tax) and Invested Capital =
    # TotalDebt + Equity - Cash. These fields enable the exact economic number.
    operating_income = _series((
        "OperatingIncomeLoss",
        # ifrs-full
        "ProfitLossFromOperatingActivities",
    ))
    pretax_income = _series((
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
        # ifrs-full
        "ProfitLossBeforeTax",
    ))
    income_tax = _series((
        "IncomeTaxExpenseBenefit",
        "IncomeTaxExpenseBenefitContinuingOperations",
        # ifrs-full
        "IncomeTaxExpenseContinuingOperations",
    ))
    cash_eq = _series((
        "CashAndCashEquivalentsAtCarryingValue",
        "CashAndCashEquivalentsAtCarryingValueIncludingDiscontinuedOperations",
        "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
        # ifrs-full
        "CashAndCashEquivalents",
    ))
    st_invest = _series((
        "ShortTermInvestments",
        "MarketableSecuritiesCurrent",
        "AvailableForSaleSecuritiesCurrent",
    ))
    # NONCURRENT long-term debt only (current maturities are cur_debt below). Kept
    # separate from the TOTAL-LT fallback so total_debt never double-counts the
    # current portion (2026-06-17 red-team H2).
    lt_debt = _series((
        "LongTermDebtNoncurrent",
        # ifrs-full
        "NoncurrentPortionOfNoncurrentBorrowings",
        "LongtermBorrowings",
    ))
    # TOTAL long-term debt (INCLUDES the current portion) -- only used as a fallback
    # when the noncurrent split isn't tagged; in that case we do NOT add cur_debt.
    lt_total = _series((
        "LongTermDebt",
        "LongTermDebtAndCapitalLeaseObligations",
    ))
    cur_debt = _series((
        "LongTermDebtCurrent",
        "DebtCurrent",
        "ShortTermBorrowings",
        # ifrs-full
        "CurrentBorrowings",
    ))

    if not revenue or not ocf:
        return {"_error": f"XBRL incomplete for {ticker} — revenue or OCF missing"}

    # Build year-aligned rows. Use revenue's fiscal years as anchor; FCF
    # = OCF - capex per fiscal year.
    #
    # 2026-05-12 fix — join on FISCAL YEAR (parsed from end-date) instead
    # of raw end-date string. Different XBRL concepts occasionally report
    # slightly-shifted end-dates for the same fiscal year (e.g., a
    # restated 10-K/A might re-anchor a sub-concept). The end-date join
    # silently dropped those values to 0, dragging FCF margin / capital-
    # allocation scores down for high-quality compounders. The FY join
    # matches the latest revenue end-date against the latest matching FY
    # for each peer concept.
    def _by_fy(series: list[tuple[str, float]]) -> dict[int, tuple[str, float]]:
        out: dict[int, tuple[str, float]] = {}
        for end, val in series:
            try:
                fy_year = int(end.split("-")[0])
            except Exception:
                continue
            # If multiple end-dates land in the same calendar year (rare —
            # only happens with fiscal-year shifts), keep the latest.
            existing = out.get(fy_year)
            if existing is None or end > existing[0]:
                out[fy_year] = (end, val)
        return out
    rev_d = _by_fy(revenue)
    ni_d = _by_fy(net_income)
    ocf_d = _by_fy(ocf)
    capex_d = _by_fy(capex)
    bb_d = _by_fy(buybacks)
    div_d = _by_fy(dividends)
    ma_d = _by_fy(m_and_a)
    rd_d = _by_fy(rd)
    sbc_d = _by_fy(sbc)
    ds_d = _by_fy(diluted_shs)
    eps_d = _by_fy(eps_diluted)
    ta_d = _by_fy(total_assets)
    tl_d = _by_fy(total_liab)
    eq_d = _by_fy(stockholders_equity)
    gw_d = _by_fy(goodwill)
    intg_d = _by_fy(intangibles)
    gp_d = _by_fy(gross_profit)
    cor_d = _by_fy(cost_of_revenue)
    opinc_d = _by_fy(operating_income)
    pretax_d = _by_fy(pretax_income)
    tax_d = _by_fy(income_tax)
    cash_d = _by_fy(cash_eq)
    sti_d = _by_fy(st_invest)
    ltdebt_d = _by_fy(lt_debt)
    lttotal_d = _by_fy(lt_total)
    curdebt_d = _by_fy(cur_debt)

    def _v(d: dict, fy_year: int) -> float:
        """Pull the value for fiscal year `fy_year` from a _by_fy dict."""
        entry = d.get(fy_year)
        return entry[1] if entry else 0

    # Phase 2A.29.19 — year filter: drop pre-ASC-606 stale data (any FY
    # < 2019). Several filers re-issue ancient years in companyfacts that
    # would otherwise leak into the 5y window and corrupt CAGR / ROIC
    # calcs. Sort NEWEST-FIRST so callers can rely on years[0] being the
    # most-recent fiscal year.
    # Live mode keeps the 2019 ASC-606 floor. Point-in-time mode (backtests)
    # uses a rolling 6-year window behind the cutoff instead -- a 2021 cutoff
    # with a hard 2019 floor would leave only 2 fiscal years and starve every
    # trend scorer. (Pre-2019 revenue carries some ASC-606 comparability
    # noise; the backtest report must say so.)
    _fy_floor = 2019 if not as_of_filed else int(as_of_filed[:4]) - 6
    eligible_fys = [fy for fy in rev_d.keys() if fy >= _fy_floor]
    sorted_fys = sorted(eligible_fys, reverse=True)[:years]
    years_out: list[dict] = []
    for fy_year in sorted_fys:
        end = rev_d[fy_year][0]
        rev = _v(rev_d, fy_year)
        ocf_v = _v(ocf_d, fy_year)
        capex_v = _v(capex_d, fy_year)
        fcf = ocf_v - capex_v
        ni = _v(ni_d, fy_year)
        bb = _v(bb_d, fy_year)
        dv = _v(div_d, fy_year)
        ma = _v(ma_d, fy_year)
        rd_v = _v(rd_d, fy_year)
        sbc_v = _v(sbc_d, fy_year)
        ds = _v(ds_d, fy_year)
        eps = _v(eps_d, fy_year)
        ta = _v(ta_d, fy_year)
        tl = _v(tl_d, fy_year)
        gw = _v(gw_d, fy_year)
        intg = _v(intg_d, fy_year)
        gp = _v(gp_d, fy_year)
        # GrossProfit subtotal absent? Derive it from Revenue - CostOfRevenue
        # (the V/MA/BKNG/COST 5-of-8 fix, 2026-06-12).
        if not gp:
            cor = _v(cor_d, fy_year)
            if rev and cor and 0 < cor < rev:
                gp = rev - cor

        # PRECISE ROIC (real money, 2026-06-16) = NOPAT / Invested Capital.
        #   NOPAT          = OperatingIncome x (1 - effective tax rate)
        #   Invested Cap   = Total Debt + Total Equity - Cash & ST-investments
        # This is the STANDARD economic definition and stays meaningful when book
        # equity is near-zero/negative from buybacks (the case where the old book-
        # ROIC was undefined or swung 223%->1450%). Graceful, NEVER-fabricate
        # fallback chain when the inputs are missing: capital-employed -> book
        # equity -> return-on-assets -> None.
        eq_direct = _v(eq_d, fy_year)
        equity = eq_direct if eq_direct else (ta - tl)        # DIRECT equity; derive only if absent
        op_inc = _v(opinc_d, fy_year)
        pretax = _v(pretax_d, fy_year)
        tax = _v(tax_d, fy_year)
        cash_total = _v(cash_d, fy_year) + _v(sti_d, fy_year)
        # noncurrent + current = true total; fall back to the all-in LongTermDebt
        # tag ONLY when the noncurrent split is absent (it already includes current,
        # so do NOT add cur again -- the double-count fix, 2026-06-17 H2).
        _nc, _cu, _tot = _v(ltdebt_d, fy_year), _v(curdebt_d, fy_year), _v(lttotal_d, fy_year)
        total_debt = (_nc + _cu) if _nc else (_tot if _tot else _cu)
        # effective tax rate from the filing; sane-clamp [0, 45%]; default 21%
        if pretax and pretax > 0 and tax:
            eff_tax = min(0.45, max(0.0, tax / pretax))
        else:
            eff_tax = 0.21
        nopat = op_inc * (1.0 - eff_tax) if op_inc else ni    # NOPAT; NI fallback
        invested_cap = total_debt + equity - cash_total       # capital employed
        # SANITY: invested capital can NEVER exceed total assets (it = assets -
        # non-debt-liabilities - cash). If it does, a balance-sheet tag was
        # mis-extracted -> don't trust the precise number, fall back.
        if op_inc and ta and 0.10 * ta <= invested_cap <= ta:
            roic_pct = round(nopat / invested_cap * 100, 2)   # PRECISE capital-employed ROIC
        elif equity and ta and equity >= 0.10 * ta:
            roic_pct = round(ni / equity * 100, 2)            # book-ROIC fallback
        elif ta and ta > 0:
            roic_pct = round(ni / ta * 100, 2)                # return-on-assets fallback
        else:
            roic_pct = None                                   # no usable capital base
        tangible_invested = invested_cap - gw - intg
        tangible_roic_pct = (round(nopat / tangible_invested * 100, 2)
                             if (op_inc and tangible_invested and tangible_invested > 0) else None)
        fcf_margin = (fcf / rev * 100) if rev else 0
        rd_to_rev = (rd_v / rev * 100) if rev else 0
        sh_return = bb + dv
        sh_yield = (sh_return / fcf * 100) if fcf else 0
        bb_to_fcf = (bb / fcf * 100) if fcf else 0
        fcf_per_share = (fcf / ds) if ds else 0
        gm_pct = (gp / rev * 100) if rev and gp else 0
        # SANITY (2026-06-12 stress round 7): a gross margin outside 0-100% is
        # impossible -- a corrupt/unit-mismatched GrossProfit (e.g. GP > Rev)
        # was yielding GM=130% and handing pricing_power a perfect score on
        # garbage. Out-of-range = unusable (0), not a fake 100.
        if not (0.0 <= gm_pct <= 100.0):
            gm_pct = 0

        # SEC reports XBRL fiscal year as integer; derive from end-date.
        try:
            fy = int(end.split("-")[0])
        except Exception:
            fy = 0

        years_out.append({
            "fiscal_year": fy,
            "date": end,
            "buybacks": bb,
            "dividends": dv,
            "m_and_a": ma,
            "capex": capex_v,
            "fcf": fcf,
            "operating_cash_flow": ocf_v,
            "net_income": ni,
            "revenue": rev,
            "rd_expense": rd_v,
            "stock_based_comp": sbc_v,
            "rd_to_revenue_pct": round(rd_to_rev, 2),
            "fcf_margin_pct": round(fcf_margin, 2),
            "gross_margin_pct": round(gm_pct, 2),
            "buyback_to_fcf_pct": round(bb_to_fcf, 2),
            "shareholder_return_to_fcf_pct": round(sh_yield, 2),
            "roic": roic_pct,   # already rounded, or None when book equity <= 0
            "total_debt": round(total_debt, 2),   # LT + current debt (for cash-flow leverage)
            "cash_and_st": round(cash_total, 2),   # cash + ST investments
            "reporting_currency": reporting_ccy,   # USD or native (DCF/FCF-yield must not mix with USD price)
            "fcf_yield_pct": 0.0,  # not derivable from XBRL alone
            "diluted_shares": ds,
            "fcf_per_share": round(fcf_per_share, 4),
            "eps_diluted": eps,
            "goodwill": gw,
            "intangibles": intg,
            "tangible_roic_pct": tangible_roic_pct,   # already rounded, or None
        })

    if not years_out:
        return {"_error": f"XBRL series empty for {ticker}"}

    # Phase 2A.29.19 — sanity guard: if EVERY year's FCF is 0, the underlying
    # OCF/CapEx series are broken (concept mismatch, IFRS gap, etc.). Don't
    # silently pass zeros to the compounder scorer — that produced false-low
    # composites and SELL verdicts on real high-quality businesses.
    if all((y.get("fcf") or 0) == 0 for y in years_out):
        return {"_error": (f"XBRL FCF series all-zero for {ticker} — "
                            f"concept mismatch (OCF or CapEx missing)")}

    tot_bb = sum(y["buybacks"] for y in years_out)
    tot_dv = sum(y["dividends"] for y in years_out)
    tot_ma = sum(y["m_and_a"] for y in years_out)
    tot_fcf = sum(y["fcf"] for y in years_out)
    tot_returned = tot_bb + tot_dv
    totals = {
        "total_buybacks_5y": tot_bb,
        "total_dividends_5y": tot_dv,
        "total_returned_to_shareholders_5y": tot_returned,
        "total_m_and_a_5y": tot_ma,
        "total_fcf_5y": tot_fcf,
        "buyback_to_fcf_pct_5y": (round(tot_bb / tot_fcf * 100, 2)
                                    if tot_fcf else 0),
        "shareholder_return_to_fcf_pct_5y": (round(tot_returned / tot_fcf * 100, 2)
                                              if tot_fcf else 0),
    }

    out = {
        "ticker": ticker,
        "years": years_out,
        "totals": totals,
        "reporting_currency": reporting_ccy,
        "insights": [],  # caller can re-summarize; we keep this lean
        "_source": "sec_xbrl",
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
        # Any-form filing activity (incl. 10-Q/6-K): lets the freshness gate
        # distinguish "annual on normal cadence, issuer alive" from "feed dead"
        # (the MU class). Annual series above stays FY-only on purpose.
        "_filing_activity": _xbrl_latest_filing_activity(facts, _REV_CONCEPTS),
    }
    if not capex:
        # No capex concept matched (us-gaap + ifrs-full): FCF = OCF - 0 is
        # OVERSTATED for any capital-intensive business. Never let that read
        # as a clean number -- foreign filers (ASML-class) hit this.
        out["capex_missing"] = True
        out["_warning"] = (f"no capex concept matched for {ticker} -- FCF equals raw OCF "
                            "(likely overstated); treat fcf_margin/capital_intensity as suspect")
    return out


# ════════════════════════════════════════════════════════════════
# Form 4 — insider activity
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# Law 17 Edge 1 — Opportunistic-vs-routine classifier (CMP 2012)
# ════════════════════════════════════════════════════════════════
#
# Cohen-Malloy-Pomorski (J. Finance 2012) found that opportunistic
# insider buys earn ~82 bps/mo VW (~9.8%/yr) while routine/calendar-
# predictable insiders earn ~zero. The routine filter is the entire
# signal — strip it out and the edge dilutes to noise. This is the
# "load-bearing" build the playbook (Law 17) calls for.
#
# Definition we use: a (calendar month) is ROUTINE for an insider if
# they have filed a Form 4 in that month in at least 3 distinct years
# within the past ~5 years. Any trade in a routine month is treated
# as cadence, not signal. Trades outside the routine months are
# OPPORTUNISTIC. Insiders with < 3 filings or < 2 years of history
# have NO routine months — i.e., everything is opportunistic until
# the pattern proves out. Conservative default = don't gate the buy.
#
# Proxy note: SEC requires Form 4 within 2 business days of the
# transaction, so filing-month is the transaction-month in ~95% of
# cases. End-of-month trades occasionally spill — the noise is small
# vs the value of skipping per-trade XML refetches.

def _insider_calendar_regularity(owner_cik: str,
                                  lookback_years: int = 5) -> dict:
    """Per-insider calendar-regularity classifier.

    Returns {owner_cik, n_filings, years_observed, routine_months: list[int],
             _proxy_note}. Cached 7d.
    Empty/sparse history -> empty routine_months (default to opportunistic).
    """
    if not owner_cik or not str(owner_cik).strip():
        return {"owner_cik": "", "n_filings": 0, "years_observed": 0,
                "routine_months": [], "_proxy_note": "no_owner_cik"}
    owner_cik_clean = str(owner_cik).strip().lstrip("0") or "0"
    cache_key = ("regularity", owner_cik_clean, lookback_years)
    now = time.time()
    cached = _INSIDER_REGULARITY_CACHE.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _INSIDER_REGULARITY_TTL:
            return data

    cik_padded = owner_cik_clean.zfill(10)
    sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik_padded}.json")
    if isinstance(sub, dict) and "_error" in sub:
        out = {"owner_cik": owner_cik_clean, "n_filings": 0,
                "years_observed": 0, "routine_months": [],
                "_proxy_note": f"submissions_fetch_failed: {sub['_error']}"}
        _INSIDER_REGULARITY_CACHE[cache_key] = (now, out)
        _cap_cache(_INSIDER_REGULARITY_CACHE)
        return out

    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    cutoff = (datetime.now(PACIFIC).date()
                - timedelta(days=int(lookback_years * 365.25)))

    # month -> set of years filed in that month
    month_years: dict[int, set[int]] = {}
    n_filings = 0
    years_seen: set[int] = set()
    for i, f in enumerate(forms):
        if f != "4":
            continue
        try:
            d = datetime.strptime(dates[i], "%Y-%m-%d").date()
        except Exception:
            continue
        if d < cutoff:
            continue
        n_filings += 1
        month_years.setdefault(d.month, set()).add(d.year)
        years_seen.add(d.year)

    routine_months: list[int] = []
    # Need at least 3 distinct years of history AND 3+ filings to even
    # attempt a routine classification — otherwise the n is too thin.
    if n_filings >= 3 and len(years_seen) >= 3:
        for m, yrs in month_years.items():
            if len(yrs) >= 3:
                routine_months.append(m)

    out = {
        "owner_cik": owner_cik_clean,
        "n_filings": n_filings,
        "years_observed": len(years_seen),
        "routine_months": sorted(routine_months),
        "_proxy_note": ("filing_date_proxy (Form 4 must file within "
                         "2 business days of trade; month coincides "
                         "for ~95% of trades)"),
    }
    _INSIDER_REGULARITY_CACHE[cache_key] = (now, out)
    _cap_cache(_INSIDER_REGULARITY_CACHE)
    return out


def _classify_opportunistic(owner_cik: str, tx_date_iso: str) -> tuple[bool, str]:
    """Classify a single transaction as opportunistic vs routine.

    Returns (is_opportunistic, reason). Sparse-history default = opportunistic
    (Law 17 favors surfacing signal; CMP says the routine subset is the
    one that earns zero, so misclassifying a routine trade as opportunistic
    just adds noise — misclassifying the reverse hides the edge).
    """
    if not owner_cik:
        return True, "no_owner_cik_default_opportunistic"
    try:
        tx_dt = datetime.strptime(tx_date_iso, "%Y-%m-%d").date()
    except Exception:
        return True, "no_tx_date_default_opportunistic"
    reg = _insider_calendar_regularity(owner_cik)
    if reg["n_filings"] < 3 or reg["years_observed"] < 3:
        return True, f"sparse_history (n={reg['n_filings']} years={reg['years_observed']})"
    if tx_dt.month in reg["routine_months"]:
        return False, f"month_{tx_dt.month}_in_routine_set"
    return True, f"month_{tx_dt.month}_not_in_routine_set"


def _parse_form4_xml(xml_text: str) -> dict | None:
    """Extract structured data from one Form 4 XML. Returns dict with
    name, owner CIK (load-bearing for Law 17 opportunistic-vs-routine
    classification — we look up the insider's full trading history by
    CIK to detect calendar regularity), role flags, and transactions
    (with 10b5-1 plan_status flag). Returns None on parse failure."""
    out = {"name": "", "owner_cik": "", "is_director": False, "is_officer": False,
            "officer_title": "", "is_10pct": False, "transactions": []}
    try:
        root = _ET.fromstring(xml_text)
    except Exception:
        return None

    ro = root.find("reportingOwner")
    if ro is not None:
        oid = ro.find("reportingOwnerId")
        if oid is not None:
            n = oid.find("rptOwnerName")
            if n is not None:
                out["name"] = (n.text or "").strip()
            c = oid.find("rptOwnerCik")
            if c is not None and c.text:
                out["owner_cik"] = (c.text or "").strip().lstrip("0") or "0"
        rel = ro.find("reportingOwnerRelationship")
        if rel is not None:
            d = rel.find("isDirector")
            if d is not None and (d.text or "").strip() == "1":
                out["is_director"] = True
            o = rel.find("isOfficer")
            if o is not None and (o.text or "").strip() == "1":
                out["is_officer"] = True
            t = rel.find("officerTitle")
            if t is not None:
                out["officer_title"] = (t.text or "").strip()
            tp = rel.find("isTenPercentOwner")
            if tp is not None and (tp.text or "").strip() == "1":
                out["is_10pct"] = True

    for tx in root.findall(".//nonDerivativeTransaction"):
        try:
            date_el = tx.find(".//transactionDate/value")
            code_el = tx.find(".//transactionCoding/transactionCode")
            shares_el = tx.find(".//transactionAmounts/transactionShares/value")
            price_el = tx.find(".//transactionAmounts/transactionPricePerShare/value")
            ad_el = tx.find(".//transactionAmounts/transactionAcquiredDisposedCode/value")
            if shares_el is None or shares_el.text is None:
                continue
            shares = float((shares_el.text or "0").strip())
            price = float((price_el.text or "0").strip()) if price_el is not None and price_el.text else 0.0
            code = (code_el.text or "").strip() if code_el is not None else ""
            ad = (ad_el.text or "").strip() if ad_el is not None else ""
            date = (date_el.text or "").strip() if date_el is not None else ""
            direction = "buy" if ad == "A" else "sell"
            total = shares * price

            # 10b5-1 plan status extraction — affects bearish-signal weighting.
            plan_status = "unknown"
            coding = tx.find(".//transactionCoding")
            if coding is not None:
                r10_el = coding.find(".//rule10b5-1")
                if r10_el is not None and r10_el.text:
                    val = r10_el.text.strip().lower()
                    if val in ("true", "1", "yes"):
                        plan_status = "10b5-1 plan"
                    elif val in ("false", "0", "no"):
                        plan_status = "open_market"
                footnote_ids = [fn.get("id") for fn in coding.findall(".//footnoteId") if fn.get("id")]
                if plan_status == "unknown" and footnote_ids:
                    for fn_id in footnote_ids:
                        fn = root.find(f".//footnote[@id='{fn_id}']")
                        if fn is not None and fn.text:
                            ftext = fn.text.lower()
                            if "10b5-1" in ftext or "rule 10b5" in ftext:
                                plan_status = "10b5-1 plan (footnote)"
                                break
            if plan_status == "unknown" and code == "S":
                plan_status = "open_market (no plan flag)"

            out["transactions"].append({
                "date": date,
                "code": code,
                "shares": shares,
                "price": price,
                "total_value": total,
                "direction": direction,
                "plan_status": plan_status,
            })
        except Exception:
            continue
    return out


def insider_activity(ticker: str, lookback_days: int = 90,
                      max_filings: int = 30) -> dict:
    """Aggregate recent insider transactions for `ticker` via SEC Form 4.

    Only counts open-market P (purchase) and S (sale). Excludes M (option
    exercise), A (grant), F (tax withholding) — mechanical, not signal.

    10b5-1 plan sales are tracked separately because they're pre-scheduled
    and carry less bearish weight than discretionary open-market sales.

    Returns {ticker, lookback_days, total_filings_parsed, total_buy_value,
    total_sell_value, buy_count, sell_count, sell_open_market_value,
    sell_10b5_1_plan_value, notable_officers, notable_buys, summary}.
    """
    ticker = ticker.upper().lstrip("$").strip()
    cache_key = (ticker, lookback_days)
    now = time.time()
    cached = _insider_cache.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _INSIDER_TTL:
            return data

    cik = _resolve_cik(ticker)
    if not cik:
        return {"_error": f"no SEC CIK for {ticker}"}

    sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
    if isinstance(sub, dict) and "_error" in sub:
        return sub
    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    accessions = recent.get("accessionNumber", [])

    cutoff = (datetime.now(PACIFIC).date()
                - timedelta(days=lookback_days))
    form4_indices: list[int] = []
    for i, f in enumerate(forms):
        if f != "4":
            continue
        try:
            d = datetime.strptime(dates[i], "%Y-%m-%d").date()
            if d < cutoff:
                continue
        except Exception:
            continue
        form4_indices.append(i)
        if len(form4_indices) >= max_filings:
            break

    if not form4_indices:
        data = {
            "ticker": ticker,
            "lookback_days": lookback_days,
            "total_filings_parsed": 0,
            "total_buy_value": 0.0, "total_sell_value": 0.0,
            "buy_count": 0, "sell_count": 0,
            "sell_open_market_value": 0.0, "sell_open_market_count": 0,
            "sell_10b5_1_plan_value": 0.0, "sell_10b5_1_plan_count": 0,
            "notable_officers": [], "notable_buys": [],
            "opportunistic_buy_value": 0.0, "opportunistic_buy_count": 0,
            "routine_buy_value": 0.0, "routine_buy_count": 0,
            "opportunistic_buys": [],
            "cluster_buy": {
                "cluster_buy_detected": False, "n_insiders": 0,
                "total_value_usd": 0.0,
                "opportunistic_value_usd": 0.0, "opportunistic_count": 0,
                "names": [], "window_start": None, "window_end": None,
            },
            "summary": f"No Form 4 filings in last {lookback_days} days.",
        }
        _insider_cache[cache_key] = (now, data); _cap_cache(_insider_cache)
        return data

    parsed: list[dict] = []
    for i in form4_indices:
        accession_clean = accessions[i].replace("-", "")
        idx_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_clean}/"
        idx_html = _sec_get_text(idx_url, timeout_sec=12)
        if isinstance(idx_html, dict):
            continue
        m = re.search(r'href="([^"]*form4[^"]*\.xml)"',
                       idx_html, re.IGNORECASE)
        if not m:
            m = re.search(r'href="([^"]+\.xml)"', idx_html)
        if not m:
            continue
        xml_path = m.group(1)
        xml_url = ("https://www.sec.gov" + xml_path
                    if xml_path.startswith("/")
                    else idx_url + xml_path)
        xml_text = _sec_get_text(xml_url, timeout_sec=12)
        if isinstance(xml_text, dict):
            continue
        p = _parse_form4_xml(xml_text)
        if p:
            p["filing_date"] = dates[i]
            parsed.append(p)

    total_buy = total_sell = 0.0
    buy_count = sell_count = 0
    sell_open_market_value = 0.0
    sell_10b5_1_plan_value = 0.0
    sell_open_market_count = 0
    sell_10b5_1_plan_count = 0
    officer_aggregate: dict = {}
    notable_buys: list[dict] = []
    # Law 17 Edge 1 — opportunistic-vs-routine aggregates (CMP filter).
    opportunistic_buy_value = 0.0
    opportunistic_buy_count = 0
    routine_buy_value = 0.0
    routine_buy_count = 0
    opportunistic_buys: list[dict] = []

    for p in parsed:
        owner_cik = p.get("owner_cik", "")
        for tx in p["transactions"]:
            if tx["code"] not in ("P", "S"):
                continue
            if tx["direction"] == "buy":
                total_buy += tx["total_value"]
                buy_count += 1
                # Law 17 — classify the buy against this insider's
                # historical calendar pattern. Open-market buys only
                # earn the CMP edge when they are NOT routine cadence.
                is_opp, opp_reason = _classify_opportunistic(
                    owner_cik, tx["date"])
                tx["opportunistic"] = is_opp
                tx["opportunistic_reason"] = opp_reason
                if is_opp:
                    opportunistic_buy_value += tx["total_value"]
                    opportunistic_buy_count += 1
                else:
                    routine_buy_value += tx["total_value"]
                    routine_buy_count += 1
                if p["is_officer"] or p["is_director"] or p["is_10pct"]:
                    rec = {
                        "name": p["name"],
                        "owner_cik": owner_cik,
                        "title": p["officer_title"]
                                  or ("Director" if p["is_director"] else "10% Owner"),
                        "shares": tx["shares"],
                        "price": tx["price"],
                        "total_value": tx["total_value"],
                        "date": tx["date"],
                        "opportunistic": is_opp,
                        "opportunistic_reason": opp_reason,
                    }
                    notable_buys.append(rec)
                    if is_opp:
                        opportunistic_buys.append(rec)
            else:
                total_sell += tx["total_value"]
                sell_count += 1
                ps = tx.get("plan_status", "unknown")
                if "10b5-1" in ps:
                    sell_10b5_1_plan_value += tx["total_value"]
                    sell_10b5_1_plan_count += 1
                else:
                    sell_open_market_value += tx["total_value"]
                    sell_open_market_count += 1
            if p["is_officer"] and p["officer_title"]:
                key = p["name"]
                rec = officer_aggregate.setdefault(key, {
                    "name": p["name"], "title": p["officer_title"],
                    "buy_value": 0.0, "sell_value": 0.0,
                    "latest_date": tx["date"],
                })
                if tx["direction"] == "buy":
                    rec["buy_value"] += tx["total_value"]
                else:
                    rec["sell_value"] += tx["total_value"]
                if tx["date"] > rec["latest_date"]:
                    rec["latest_date"] = tx["date"]

    notable_officers = sorted(
        officer_aggregate.values(),
        key=lambda r: max(r["buy_value"], r["sell_value"]),
        reverse=True,
    )[:5]

    # ════════════════════════════════════════════════════════════════
    # Phase 2A.36 TIER 3C — cluster-buy detector.
    #
    # If 2+ DIFFERENT insiders bought open-market shares within a
    # 14-day rolling window, flag as a CLUSTER BUY. This is one of the
    # strongest known insider signals (Lakonishok-Lee, Cohen-Malloy
    # findings). Surfaces in the dossier Sentiment subagent.
    #
    # Returns: {cluster_buy_detected: bool, n_insiders: int,
    #            total_value_usd: float, names: [str], window_start,
    #            window_end}.
    # ════════════════════════════════════════════════════════════════
    cluster_buy_detected = False
    cluster_payload = {
        "cluster_buy_detected": False,
        "n_insiders": 0,
        "total_value_usd": 0.0,
        "opportunistic_value_usd": 0.0,
        "opportunistic_count": 0,
        "names": [],
        "window_start": None,
        "window_end": None,
    }
    if notable_buys:
        # Sort by date ascending; scan a 14-day rolling window.
        sorted_buys = sorted(notable_buys, key=lambda b: b.get("date", ""))
        from datetime import datetime as _dt
        for i, b in enumerate(sorted_buys):
            try:
                anchor_date = _dt.strptime(b["date"], "%Y-%m-%d").date()
            except Exception:
                continue
            window_names = {b["name"]}
            window_total = b["total_value"]
            window_end_date = anchor_date
            for j in range(i + 1, len(sorted_buys)):
                bj = sorted_buys[j]
                try:
                    dj = _dt.strptime(bj["date"], "%Y-%m-%d").date()
                except Exception:
                    continue
                if (dj - anchor_date).days > 14:
                    break
                window_names.add(bj["name"])
                window_total += bj["total_value"]
                window_end_date = dj
            if len(window_names) >= 2:
                cluster_buy_detected = True
                # Law 17 — also tally the share that's CMP-opportunistic;
                # an all-opportunistic cluster is the high-confidence shape.
                window_opp_value = 0.0
                window_opp_count = 0
                window_anchor_dt = anchor_date
                for bj in sorted_buys:
                    try:
                        dj = _dt.strptime(bj["date"], "%Y-%m-%d").date()
                    except Exception:
                        continue
                    if dj < window_anchor_dt or dj > window_end_date:
                        continue
                    if bj.get("opportunistic"):
                        window_opp_value += bj["total_value"]
                        window_opp_count += 1
                cluster_payload = {
                    "cluster_buy_detected": True,
                    "n_insiders": len(window_names),
                    "total_value_usd": round(window_total, 2),
                    "opportunistic_value_usd": round(window_opp_value, 2),
                    "opportunistic_count": window_opp_count,
                    "names": sorted(window_names),
                    "window_start": anchor_date.isoformat(),
                    "window_end": window_end_date.isoformat(),
                }
                break

    parts = [f"Last {lookback_days}d insider activity for {ticker}: "]
    if buy_count == 0 and sell_count == 0:
        parts.append("no open-market transactions.")
    else:
        if sell_count:
            parts.append(f"{sell_count} sells totaling ${total_sell/1e6:.1f}M")
            if sell_10b5_1_plan_count > 0 and sell_open_market_count > 0:
                parts.append(
                    f" (split: ${sell_open_market_value/1e6:.1f}M discretionary "
                    f"open-market vs ${sell_10b5_1_plan_value/1e6:.1f}M 10b5-1 plan)")
            elif sell_10b5_1_plan_count == sell_count and sell_count > 0:
                parts.append(" (ALL via 10b5-1 plans — pre-scheduled, lower signal)")
            elif sell_open_market_count == sell_count and sell_count > 0:
                parts.append(" (ALL discretionary open-market — high bearish signal)")
        if buy_count:
            if sell_count:
                parts.append(", ")
            parts.append(f"{buy_count} buys totaling ${total_buy/1e6:.1f}M")
        parts.append(".")
    if notable_buys:
        parts.append(f" NOTABLE: {len(notable_buys)} insider purchase(s) — rare and high-signal.")
    # Law 17 Edge 1 — opportunistic vs routine breakdown for the summary.
    if opportunistic_buy_count or routine_buy_count:
        parts.append(
            f" CMP filter: {opportunistic_buy_count} opportunistic "
            f"(${opportunistic_buy_value/1e6:.1f}M) vs "
            f"{routine_buy_count} routine "
            f"(${routine_buy_value/1e6:.1f}M).")
        if opportunistic_buy_count and opportunistic_buy_value > 100_000:
            parts.append(" OPPORTUNISTIC BUYS PRESENT — Law 17 Edge 1 signal.")
    if notable_officers:
        top = notable_officers[0]
        bigger = top["sell_value"] if top["sell_value"] > top["buy_value"] else top["buy_value"]
        if bigger > 1e6:
            direction = "sold" if top["sell_value"] > top["buy_value"] else "bought"
            parts.append(f" Top: {top['name']} ({top['title']}) {direction} ${bigger/1e6:.1f}M.")
    summary = "".join(parts)

    # Phase 2A.36 TIER 3C — append cluster-buy signal to summary if present.
    if cluster_buy_detected:
        summary += (
            f" CLUSTER BUY: {cluster_payload['n_insiders']} different "
            f"insiders bought ${cluster_payload['total_value_usd']/1e6:.1f}M "
            f"between {cluster_payload['window_start']} and "
            f"{cluster_payload['window_end']} "
            f"({', '.join(cluster_payload['names'][:5])}) — "
            f"high-conviction internal signal.")

    data = {
        "ticker": ticker,
        "lookback_days": lookback_days,
        "total_filings_parsed": len(parsed),
        "total_buy_value": total_buy,
        "total_sell_value": total_sell,
        "buy_count": buy_count,
        "sell_count": sell_count,
        "sell_open_market_value": sell_open_market_value,
        "sell_open_market_count": sell_open_market_count,
        "sell_10b5_1_plan_value": sell_10b5_1_plan_value,
        "sell_10b5_1_plan_count": sell_10b5_1_plan_count,
        "notable_officers": notable_officers,
        "notable_buys": notable_buys,
        # Law 17 Edge 1 — opportunistic-vs-routine (CMP) aggregates.
        "opportunistic_buy_value": opportunistic_buy_value,
        "opportunistic_buy_count": opportunistic_buy_count,
        "routine_buy_value": routine_buy_value,
        "routine_buy_count": routine_buy_count,
        "opportunistic_buys": opportunistic_buys,
        # Phase 2A.36 TIER 3C — cluster-buy block.
        "cluster_buy": cluster_payload,
        "summary": summary,
    }
    _insider_cache[cache_key] = (now, data); _cap_cache(_insider_cache)
    return data


# ════════════════════════════════════════════════════════════════
# Law 17 Edge 1 — Opportunistic insider screen (universe sweep)
# ════════════════════════════════════════════════════════════════
#
# Discovery tool. Iterates a ticker list, calls insider_activity, and
# returns names with FRESH OPPORTUNISTIC OPEN-MARKET BUYS above a $
# threshold. This is the "reach here FIRST" hunt path Law 17 demands.
#
# Default universe = the on-disk universe.json (the same field the
# compounder rank scans). Pass tickers=[...] for a focused sweep
# (owned positions, an elite-band watchlist, an Alex-supplied list).
#
# Bounded by max_tickers — a true full-universe sweep is expensive
# (one submissions.json + N Form 4 xml fetches per name). The default
# walks the top tickers from the universe cache; iterate over multiple
# calls if you need the full field.

_INSIDER_SCREEN_CACHE: dict[tuple, tuple[float, dict]] = {}

def opportunistic_insider_screen(tickers: list[str] | None = None,
                                  lookback_days: int = 14,
                                  min_buy_value: float = 100_000,
                                  max_tickers: int = 200,
                                  min_opportunistic_count: int = 1) -> dict:
    """Law 17 Edge 1 — surface tickers with fresh CMP-opportunistic insider buys.

    Args:
      tickers: explicit ticker list. None -> read the universe cache
               written by the compounder rank (data/cache/universe.json).
      lookback_days: how recent must the buys be (default 14 — Law 17
               flags 70–80% of alpha dissipates before filing date,
               so the capturable window is short).
      min_buy_value: USD threshold for an opportunistic buy to count
               (per-insider aggregate, not per-trade — a $5k symbolic
               buy is noise even if it scores opportunistic).
      max_tickers: cap on the sweep (default 200 — bounded latency).
      min_opportunistic_count: minimum count of opportunistic buys
               for a name to surface (default 1).

    Returns:
      {
        "lookback_days": int, "scanned": int, "hits": int,
        "candidates": [
          {"ticker", "opportunistic_buy_value", "opportunistic_buy_count",
           "cluster": bool, "n_insiders", "summary"},
          ...
        ],
        "errors": [...],
        "_fetched_at": str,
      }
    Cached 6h on (tickers-tuple, lookback_days, min_buy_value).
    """
    # Resolve the working universe.
    if tickers is None:
        try:
            uni_path = (BASE_DIR / "data" / "cache" / "universe.json")
            with open(uni_path, encoding="utf-8") as f:
                uni = json.load(f)
            tickers = list(uni.get("tickers") or [])
        except Exception as e:
            return {"_error": f"universe cache unreadable: {e}"}
    tickers = [t.upper().lstrip("$").strip() for t in (tickers or []) if t]
    tickers = list(dict.fromkeys(tickers))[:max_tickers]
    if not tickers:
        return {"_error": "no tickers to screen"}

    cache_key = ("opp_screen", tuple(tickers), lookback_days,
                  int(min_buy_value), int(min_opportunistic_count))
    now = time.time()
    cached = _INSIDER_SCREEN_CACHE.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _INSIDER_SCREEN_TTL:
            return data

    candidates: list[dict] = []
    errors: list[dict] = []
    scanned = 0
    for t in tickers:
        try:
            r = insider_activity(t, lookback_days=lookback_days, max_filings=15)
        except Exception as e:
            errors.append({"ticker": t, "error": f"{type(e).__name__}: {e}"})
            continue
        scanned += 1
        if isinstance(r, dict) and "_error" in r:
            errors.append({"ticker": t, "error": r["_error"]})
            continue
        opp_value = r.get("opportunistic_buy_value", 0.0) or 0.0
        opp_count = r.get("opportunistic_buy_count", 0) or 0
        if opp_count < min_opportunistic_count or opp_value < min_buy_value:
            continue
        cluster = r.get("cluster_buy", {}) or {}
        candidates.append({
            "ticker": t,
            "opportunistic_buy_value": round(opp_value, 2),
            "opportunistic_buy_count": opp_count,
            "cluster_buy_detected": bool(cluster.get("cluster_buy_detected")),
            "cluster_n_insiders": int(cluster.get("n_insiders") or 0),
            "cluster_opp_value": float(cluster.get("opportunistic_value_usd") or 0.0),
            "summary": r.get("summary", ""),
        })

    # Rank: all-opportunistic clusters first, then by opportunistic $ value.
    candidates.sort(
        key=lambda c: (
            c["cluster_buy_detected"],
            c["cluster_opp_value"],
            c["opportunistic_buy_value"],
        ),
        reverse=True,
    )
    out = {
        "lookback_days": lookback_days,
        "min_buy_value": min_buy_value,
        "scanned": scanned,
        "hits": len(candidates),
        "candidates": candidates[:50],
        "errors": errors[:25],
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _INSIDER_SCREEN_CACHE[cache_key] = (now, out)
    _cap_cache(_INSIDER_SCREEN_CACHE)
    return out


# ════════════════════════════════════════════════════════════════
# 13F — whale ownership (reverse lookup)
# ════════════════════════════════════════════════════════════════
#
# Curated set of "super-investors" worth following for compounder-class
# operators. Each fund's CIK is hardcoded — verified from SEC EDGAR. Add
# new whales via PR review only.

_WHALE_FILERS: dict[str, str] = {
    "Berkshire Hathaway":      "0001067983",  # Warren Buffett
    "Duquesne Family Office":  "0001536411",  # Stan Druckenmiller
    "Baupost Group":           "0001061165",  # Seth Klarman
    "Pabrai Investment Funds": "0001549575",  # Mohnish Pabrai (Dalal Street, LLC)
    "Greenlight Capital":      "0001079114",  # David Einhorn
    "Akre Capital":            "0001112520",  # Chuck Akre
    "Polen Capital":           "0001034524",  # Polen Capital Management LLC (equity)
    "Tweedy Browne":           "0000732905",  # Tweedy, Browne Co LLC
    "Markel Group":            "0001096343",  # Tom Gayner
}


def _whale_fetch_13f_holdings(cik: str) -> dict:
    """Fetch most recent 13F-HR for a whale CIK. Returns list of holdings."""
    cache_key = ("whale_13f", cik)
    now = time.time()
    cached = _WHALE_CACHE.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _WHALE_TTL:
            return data

    sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
    if isinstance(sub, dict) and "_error" in sub:
        return sub
    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    accessions = recent.get("accessionNumber", [])
    report_dates = recent.get("reportDate", [])

    idx = None
    for i, f in enumerate(forms):
        if f == "13F-HR":
            idx = i
            break
    if idx is None:
        return {"_error": f"no 13F-HR for CIK {cik}"}

    accession_clean = accessions[idx].replace("-", "")
    idx_url = (f"https://www.sec.gov/Archives/edgar/data/"
                f"{int(cik)}/{accession_clean}/")
    idx_html = _sec_get_text(idx_url, timeout_sec=15)
    if isinstance(idx_html, dict):
        return idx_html
    # The holdings info table is the .xml that is NOT the primary_doc cover page.
    # SEC names it inconsistently: "infotable.xml", "form13fInfoTable.xml", or just a
    # numeric "53405.xml" (Berkshire). Prefer an explicitly-named one; else the only
    # non-primary_doc xml in the filing.
    xmls = re.findall(r'href="([^"]+\.xml)"', idx_html, re.IGNORECASE)
    info_path = None
    for x in xmls:
        if "infotable" in x.lower() or "form13f" in x.lower():
            info_path = x
            break
    if not info_path:
        for x in xmls:
            if "primary_doc" not in x.lower():
                info_path = x
                break
    if not info_path:
        return {"_error": f"no info table xml for CIK {cik}"}
    info_url = ("https://www.sec.gov" + info_path
                if info_path.startswith("/") else idx_url + info_path)
    xml = _sec_get_text(info_url, timeout_sec=20)
    if isinstance(xml, dict):
        return xml

    holdings: list[dict] = []
    for entry in re.finditer(r"<infoTable[^>]*>(.*?)</infoTable>",
                              xml, re.DOTALL | re.IGNORECASE):
        block = entry.group(1)
        name_m = re.search(r"<nameOfIssuer[^>]*>([^<]+)</nameOfIssuer>",
                            block, re.IGNORECASE)
        cusip_m = re.search(r"<cusip[^>]*>([^<]+)</cusip>",
                             block, re.IGNORECASE)
        value_m = re.search(r"<value[^>]*>([^<]+)</value>",
                             block, re.IGNORECASE)
        shrs_m = re.search(r"<sshPrnamt[^>]*>([^<]+)</sshPrnamt>",
                            block, re.IGNORECASE)
        if not (name_m and cusip_m and value_m):
            continue
        try:
            value_usd = float(value_m.group(1).strip())
        except (ValueError, TypeError):
            continue
        shares = 0
        if shrs_m:
            try:
                shares = int(shrs_m.group(1).strip())
            except (ValueError, TypeError):
                pass
        holdings.append({
            "name": name_m.group(1).strip()[:80],
            "cusip": cusip_m.group(1).strip(),
            "value_usd": value_usd,
            "shares": shares,
            "ticker": "",
        })

    title_map = _sec_title_to_ticker_map()
    for h in holdings:
        issuer = h["name"].upper()
        tkr = title_map.get(issuer)
        if not tkr:
            words = issuer.split()[:3]
            prefix = " ".join(words)
            for title, t in title_map.items():
                if title.startswith(prefix):
                    tkr = t
                    break
        h["ticker"] = tkr or ""

    holdings.sort(key=lambda x: -x["value_usd"])
    out = {
        "cik": cik,
        "filing_accession": accessions[idx],
        "period": (report_dates[idx]
                    if idx < len(report_dates) else None),
        "holdings": holdings,
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _WHALE_CACHE[cache_key] = (now, out); _cap_cache(_WHALE_CACHE)
    return out


def whale_ownership(ticker: str) -> dict:
    """Reverse 13F lookup — which super-investors hold this name.

    Iterates the curated `_WHALE_FILERS` list, fetches each 13F, looks for
    the ticker in their holdings. Returns:

        {
          "ticker": str,
          "whales_holding": [{
            "whale": "Berkshire Hathaway",
            "value_usd": float,
            "shares": int,
            "period": "2024-12-31",
            "rank_in_portfolio": int   # 1 = largest holding
          }, ...],
          "whale_count": int,
          "errors": [{"whale": str, "error": str}, ...],
          "summary": str
        }
    """
    ticker = ticker.upper().lstrip("$").strip()
    if not ticker:
        return {"_error": "empty ticker"}

    whales_holding: list[dict] = []
    errors: list[dict] = []
    for whale, cik in _WHALE_FILERS.items():
        result = _whale_fetch_13f_holdings(cik)
        if isinstance(result, dict) and "_error" in result:
            errors.append({"whale": whale, "error": result["_error"]})
            continue
        for rank, h in enumerate(result.get("holdings", []), start=1):
            if h["ticker"] == ticker:
                whales_holding.append({
                    "whale": whale,
                    "value_usd": h["value_usd"],
                    "shares": h["shares"],
                    "period": result.get("period"),
                    "rank_in_portfolio": rank,
                })
                break

    whales_holding.sort(key=lambda x: -x["value_usd"])

    # Data-age gate: 13Fs are quarterly and file up to 45 days late. The
    # conviction signal is only as current as the newest filing period
    # that still shows the position. If that period is older than a full
    # quarter+lag, the "whales own it" read may be a stale snapshot of a
    # position they have since trimmed/exited — flag it so it can't be
    # quoted as current ownership. Assessed only when at least one whale
    # holds it; "no whale holds it" is a real result, not stale data.
    periods = [w.get("period") for w in whales_holding if w.get("period")]
    newest_period = max(periods) if periods else None
    if whales_holding:
        freshness = _FRESH.assess_class(newest_period, "filing_13f")
    else:
        freshness = {"data_as_of": None, "data_age_days": None,
                     "stale": False, "reason": ""}

    if not whales_holding:
        summary = f"No whale ownership for {ticker} across {len(_WHALE_FILERS)} curated filers."
    else:
        names = ", ".join(w["whale"] for w in whales_holding)
        total = sum(w["value_usd"] for w in whales_holding)
        summary = (f"{ticker}: held by {len(whales_holding)} "
                    f"of {len(_WHALE_FILERS)} curated whales — "
                    f"{names}. Total whale exposure: "
                    f"${total/1e9:.2f}B.")
        if freshness["stale"]:
            summary += (f" ⚠️ STALE 13F: newest filing period "
                        f"{freshness['data_as_of'] or 'unknown'} "
                        f"({freshness['reason']}) — ownership may have changed; "
                        f"do not treat as current conviction.")

    return {
        "ticker": ticker,
        "whales_holding": whales_holding,
        "whale_count": len(whales_holding),
        "errors": errors,
        "summary": summary,
        "data_as_of": freshness["data_as_of"],
        "data_age_days": freshness["data_age_days"],
        "stale": freshness["stale"],
    }


# ════════════════════════════════════════════════════════════════
# Law 17 Edge 3 — 13F quarter-over-quarter delta (whale ADDs)
# ════════════════════════════════════════════════════════════════
#
# Edge 3 in Law 17 — "selective 13F-delta cloning" (Angelini-Iqbal-
# Jivraj 2019, ~3.8%/yr alpha). The signal is what conviction managers
# are ADDING this quarter, not what they hold. The static snapshot
# whale_ownership() returns is the level; this returns the DELTA.
#
# The `_WHALE_FILERS` set is already the binding selection condition
# (long-horizon fundamental managers — quant/multi-strat is excluded).
# Multi-whale ADD on the same name is the consensus signal.

def _whale_fetch_two_quarters(cik: str) -> dict:
    """Fetch the two most recent 13F-HRs for a whale CIK. Returns
    {current: holdings_dict, prior: holdings_dict | None, errors: [...]}.

    Holdings dicts are the same shape as _whale_fetch_13f_holdings.
    The 'prior' may be None on first-ever filings or fetch errors.
    """
    cik = str(cik).strip()
    sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
    if isinstance(sub, dict) and "_error" in sub:
        return {"_error": sub["_error"]}
    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    accessions = recent.get("accessionNumber", [])
    report_dates = recent.get("reportDate", [])

    idx_list: list[int] = []
    for i, f in enumerate(forms):
        if f == "13F-HR":
            idx_list.append(i)
            if len(idx_list) >= 2:
                break
    if not idx_list:
        return {"_error": f"no 13F-HR for CIK {cik}"}

    def _fetch_one(i: int) -> dict:
        accession_clean = accessions[i].replace("-", "")
        idx_url = (f"https://www.sec.gov/Archives/edgar/data/"
                    f"{int(cik)}/{accession_clean}/")
        idx_html = _sec_get_text(idx_url, timeout_sec=15)
        if isinstance(idx_html, dict):
            return idx_html
        xmls = re.findall(r'href="([^"]+\.xml)"', idx_html, re.IGNORECASE)
        info_path = None
        for x in xmls:
            if "infotable" in x.lower() or "form13f" in x.lower():
                info_path = x; break
        if not info_path:
            for x in xmls:
                if "primary_doc" not in x.lower():
                    info_path = x; break
        if not info_path:
            return {"_error": "no info table xml"}
        info_url = ("https://www.sec.gov" + info_path
                    if info_path.startswith("/") else idx_url + info_path)
        xml = _sec_get_text(info_url, timeout_sec=20)
        if isinstance(xml, dict):
            return xml
        holdings: list[dict] = []
        for entry in re.finditer(r"<infoTable[^>]*>(.*?)</infoTable>",
                                  xml, re.DOTALL | re.IGNORECASE):
            block = entry.group(1)
            name_m = re.search(r"<nameOfIssuer[^>]*>([^<]+)</nameOfIssuer>",
                                block, re.IGNORECASE)
            cusip_m = re.search(r"<cusip[^>]*>([^<]+)</cusip>",
                                 block, re.IGNORECASE)
            value_m = re.search(r"<value[^>]*>([^<]+)</value>",
                                 block, re.IGNORECASE)
            shrs_m = re.search(r"<sshPrnamt[^>]*>([^<]+)</sshPrnamt>",
                                block, re.IGNORECASE)
            if not (name_m and cusip_m and value_m):
                continue
            try:
                value_usd = float(value_m.group(1).strip())
            except (ValueError, TypeError):
                continue
            shares = 0
            if shrs_m:
                try:
                    shares = int(shrs_m.group(1).strip())
                except (ValueError, TypeError):
                    pass
            holdings.append({
                "name": name_m.group(1).strip()[:80],
                "cusip": cusip_m.group(1).strip(),
                "value_usd": value_usd,
                "shares": shares,
                "ticker": "",
            })
        title_map = _sec_title_to_ticker_map()
        for h in holdings:
            issuer = h["name"].upper()
            tkr = title_map.get(issuer)
            if not tkr:
                words = issuer.split()[:3]
                prefix = " ".join(words)
                for title, t in title_map.items():
                    if title.startswith(prefix):
                        tkr = t; break
            h["ticker"] = tkr or ""
        return {
            "filing_accession": accessions[i],
            "period": (report_dates[i]
                        if i < len(report_dates) else None),
            "holdings": holdings,
        }

    current = _fetch_one(idx_list[0])
    if "_error" in current:
        return {"_error": current["_error"]}
    prior = None
    if len(idx_list) > 1:
        p = _fetch_one(idx_list[1])
        if "_error" not in p:
            prior = p
    return {"current": current, "prior": prior}


def whale_delta(min_consensus: int = 2,
                cluster_only: bool = False) -> dict:
    """Quarter-over-quarter 13F delta across the curated _WHALE_FILERS set.

    Returns a structured view of what the selected managers are ADDING
    (NEW positions or position size +>=10%), TRIMMING (-10%+), or EXITING.
    Multi-whale ADD on the same ticker is the consensus signal Law 17
    Edge 3 calls out.

    Args:
      min_consensus: number of whales required to ADD or BUY-NEW the same
                     ticker for it to appear in `consensus_adds` (default 2).
      cluster_only:  if True, only returns the consensus block (skips the
                     per-whale move list to keep payload small).

    Returns:
      {
        "consensus_adds": [
          {"ticker", "name", "n_whales", "whales": ["Berkshire", ...],
           "actions": ["NEW", "ADD"], "value_added_usd": float},
          ...
        ],
        "consensus_exits": [...],
        "per_whale": {  # omitted if cluster_only
          "Berkshire Hathaway": {"current_period", "prior_period",
            "new": [...], "add": [...], "trim": [...], "exit": [...]}
        },
        "errors": [...],
        "_fetched_at": str,
      }
    """
    cache_key = ("whale_delta", int(min_consensus), bool(cluster_only))
    now = time.time()
    cached = _WHALE_DELTA_CACHE.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _WHALE_DELTA_TTL:
            return data

    per_whale: dict[str, dict] = {}
    errors: list[dict] = []
    # ticker -> {"action_whales": {"NEW": [...], "ADD": [...]}, "value_added": float, "name": str}
    add_ledger: dict[str, dict] = {}
    exit_ledger: dict[str, dict] = {}

    for whale_name, cik in _WHALE_FILERS.items():
        pair = _whale_fetch_two_quarters(cik)
        if "_error" in pair:
            errors.append({"whale": whale_name, "error": pair["_error"]})
            continue
        current = pair["current"]
        prior = pair["prior"]
        if not prior:
            errors.append({"whale": whale_name,
                            "error": "only one 13F on file; no prior to delta against"})
            continue
        # cusip-keyed prior map (cusip is the stable identifier
        # across filings; ticker resolution can flake on name shifts).
        prior_by_cusip = {h["cusip"]: h for h in prior["holdings"]}
        current_by_cusip = {h["cusip"]: h for h in current["holdings"]}

        new_pos: list[dict] = []
        add_pos: list[dict] = []
        trim_pos: list[dict] = []
        exit_pos: list[dict] = []

        for cusip, h in current_by_cusip.items():
            prev = prior_by_cusip.get(cusip)
            if prev is None:
                new_pos.append({
                    "ticker": h["ticker"], "name": h["name"],
                    "value_usd": h["value_usd"], "shares": h["shares"],
                })
                _ledger_add(add_ledger, h, whale_name, "NEW",
                             value_delta=h["value_usd"])
            else:
                prev_shares = prev.get("shares", 0) or 0
                cur_shares = h.get("shares", 0) or 0
                if prev_shares <= 0:
                    continue
                pct_change = (cur_shares - prev_shares) / float(prev_shares)
                value_delta = h["value_usd"] - prev.get("value_usd", 0.0)
                if pct_change >= 0.10:
                    add_pos.append({
                        "ticker": h["ticker"], "name": h["name"],
                        "shares_pct_change": round(pct_change * 100, 1),
                        "value_usd": h["value_usd"],
                        "value_delta_usd": round(value_delta, 2),
                    })
                    _ledger_add(add_ledger, h, whale_name, "ADD",
                                 value_delta=max(value_delta, 0.0))
                elif pct_change <= -0.10:
                    trim_pos.append({
                        "ticker": h["ticker"], "name": h["name"],
                        "shares_pct_change": round(pct_change * 100, 1),
                        "value_usd": h["value_usd"],
                        "value_delta_usd": round(value_delta, 2),
                    })
        for cusip, prev in prior_by_cusip.items():
            if cusip not in current_by_cusip:
                exit_pos.append({
                    "ticker": prev["ticker"], "name": prev["name"],
                    "prior_value_usd": prev["value_usd"],
                    "prior_shares": prev["shares"],
                })
                _ledger_add(exit_ledger, prev, whale_name, "EXIT")

        per_whale[whale_name] = {
            "current_period": current.get("period"),
            "prior_period": prior.get("period"),
            "new": sorted(new_pos, key=lambda x: -x["value_usd"])[:25],
            "add": sorted(add_pos, key=lambda x: -x["value_delta_usd"])[:25],
            "trim": sorted(trim_pos, key=lambda x: x["value_delta_usd"])[:25],
            "exit": sorted(exit_pos, key=lambda x: -x["prior_value_usd"])[:25],
        }

    consensus_adds = _ledger_consensus(add_ledger, min_consensus)
    consensus_exits = _ledger_consensus(exit_ledger, min_consensus)

    out = {
        "consensus_adds": consensus_adds,
        "consensus_exits": consensus_exits,
        "errors": errors,
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
        "_min_consensus": min_consensus,
    }
    if not cluster_only:
        out["per_whale"] = per_whale
    _WHALE_DELTA_CACHE[cache_key] = (now, out)
    _cap_cache(_WHALE_DELTA_CACHE)
    return out


def _ledger_add(ledger: dict, h: dict, whale_name: str,
                 action: str, value_delta: float = 0.0) -> None:
    """Append a whale's action on a ticker to the consensus ledger."""
    # Prefer ticker as the key; fall back to cusip when ticker is empty
    # (some 13F issuers don't resolve to a public ticker).
    key = h.get("ticker") or f"CUSIP:{h.get('cusip','')}"
    if not key:
        return
    rec = ledger.setdefault(key, {
        "ticker": h.get("ticker", ""),
        "name": h.get("name", ""),
        "whales": [],
        "actions": set(),
        "value_added_usd": 0.0,
    })
    if whale_name not in rec["whales"]:
        rec["whales"].append(whale_name)
    rec["actions"].add(action)
    rec["value_added_usd"] += float(value_delta or 0.0)


def _ledger_consensus(ledger: dict, min_consensus: int) -> list[dict]:
    """Flatten and rank the consensus ledger."""
    out: list[dict] = []
    for key, rec in ledger.items():
        if len(rec["whales"]) < min_consensus:
            continue
        out.append({
            "ticker": rec["ticker"] or key,
            "name": rec["name"],
            "n_whales": len(rec["whales"]),
            "whales": sorted(rec["whales"]),
            "actions": sorted(rec["actions"]),
            "value_added_usd": round(rec["value_added_usd"], 2),
        })
    out.sort(key=lambda r: (r["n_whales"], r["value_added_usd"]),
              reverse=True)
    return out


def whale_watchlist_candidates(min_value_usd: float = 50_000_000) -> dict:
    """Aggregate top holdings across all curated whales. Returns names held
    by multiple whales, sorted by total whale exposure."""
    by_ticker: dict = {}
    errors: list[dict] = []
    stale_filers: list[dict] = []
    for whale_name, cik in _WHALE_FILERS.items():
        result = _whale_fetch_13f_holdings(cik)
        if isinstance(result, dict) and "_error" in result:
            errors.append({"whale": whale_name, "error": result["_error"]})
            continue
        # Flag any filer whose newest 13F is itself stale — candidates
        # seeded from a stale filing rest on positions that may be gone.
        _f = _FRESH.assess_class(result.get("period"), "filing_13f")
        if _f["stale"]:
            stale_filers.append({"whale": whale_name,
                                 "period": _f["data_as_of"],
                                 "age_days": _f["data_age_days"]})
        for h in result.get("holdings", []):
            t = h.get("ticker", "")
            if not t or h["value_usd"] < min_value_usd:
                continue
            rec = by_ticker.setdefault(t, {
                "ticker": t,
                "total_value": 0.0,
                "whales": [],
                "name": h.get("name", ""),
            })
            rec["total_value"] += h["value_usd"]
            rec["whales"].append({
                "whale": whale_name,
                "value_usd": h["value_usd"],
            })
    candidates = sorted(by_ticker.values(),
                         key=lambda x: -x["total_value"])
    # Filter to names held by >= 2 whales
    multi = [c for c in candidates if len(c["whales"]) >= 2]
    return {
        "candidates": multi[:50],
        "errors": errors,
        "whale_count": len(_WHALE_FILERS) - len(errors),
        "stale_filers": stale_filers,
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }


# ════════════════════════════════════════════════════════════════
# 8-K — material events
# ════════════════════════════════════════════════════════════════

def material_events(ticker: str, days: int = 30) -> dict:
    """List recent 8-K filings (material events) for `ticker`.

    Returns {ticker, days, events: [{date, accession, items, url}], count}.
    """
    ticker = ticker.upper().lstrip("$").strip()
    cache_key = ("8k_events", ticker, days)
    now = time.time()
    cached = _sec_cache.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _EVENTS_TTL:
            return data
    cik = _resolve_cik(ticker)
    if not cik:
        return {"_error": f"no SEC CIK for {ticker}"}
    sub = _sec_get_json(f"https://data.sec.gov/submissions/CIK{cik}.json")
    if isinstance(sub, dict) and "_error" in sub:
        return sub
    recent = sub.get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    accessions = recent.get("accessionNumber", [])
    items_list = recent.get("items", []) if "items" in recent else []

    cutoff = (datetime.now(PACIFIC).date()
                - timedelta(days=days))
    events: list[dict] = []
    for i, f in enumerate(forms):
        if not (f == "8-K" or f.startswith("8-K/A")):
            continue
        try:
            d = datetime.strptime(dates[i], "%Y-%m-%d").date()
            if d < cutoff:
                continue
        except Exception:
            continue
        accession = accessions[i] if i < len(accessions) else ""
        accession_clean = accession.replace("-", "")
        items = items_list[i] if i < len(items_list) else ""
        url = (f"https://www.sec.gov/Archives/edgar/data/"
                f"{int(cik)}/{accession_clean}/")
        events.append({
            "date": dates[i],
            "accession": accession,
            "items": items,
            "url": url,
        })

    data = {
        "ticker": ticker,
        "days": days,
        "count": len(events),
        "events": events[:50],
    }
    _sec_cache[cache_key] = (now, data)
    return data


# ════════════════════════════════════════════════════════════════
# Diagnostics
# ════════════════════════════════════════════════════════════════

def sec_health_check() -> dict:
    """Probe — fetches the ticker map and resolves MSFT's CIK. Returns
    {ok, ticker_map_size, msft_cik}."""
    tmap = _sec_load_ticker_map()
    msft_cik = tmap.get("MSFT")
    return {
        "ok": bool(msft_cik) and len(tmap) > 1000,
        "ticker_map_size": len(tmap),
        "msft_cik": msft_cik,
        "user_agent": _SEC_UA,
    }


# ════════════════════════════════════════════════════════════════
# Tool registry
# ════════════════════════════════════════════════════════════════

SEC_TOOL_IMPLS: dict[str, Callable] = {
    "insider_activity": insider_activity,
    "opportunistic_insider_screen": opportunistic_insider_screen,
    "whale_ownership": whale_ownership,
    "whale_watchlist_candidates": whale_watchlist_candidates,
    "whale_delta": whale_delta,
    "material_events": material_events,
    "xbrl_capital_allocation": xbrl_capital_allocation,
    "sec_health_check": sec_health_check,
}

SEC_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "insider_activity",
        "description": (
            "Aggregate Form 4 insider transactions for a ticker via SEC "
            "EDGAR. Counts only open-market P/S transactions; flags 10b5-1 "
            "plan vs discretionary sales (the latter is high bearish signal). "
            "Law 17: also classifies each buy as opportunistic vs routine "
            "via Cohen-Malloy-Pomorski 2012 (per-insider calendar regularity) "
            "— `opportunistic_buy_value`/`opportunistic_buy_count` are the "
            "load-bearing fields; routine buys earn zero per the paper."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "lookback_days": {"type": "integer",
                                    "description": "Default 90"},
                "max_filings": {"type": "integer",
                                  "description": "Default 30"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "opportunistic_insider_screen",
        "description": (
            "Law 17 Edge 1 — universe sweep for tickers with FRESH "
            "opportunistic (non-routine, CMP 2012) open-market insider "
            "buys. Returns ranked candidates with cluster + opportunistic "
            "$ signal. Default scans the on-disk universe (compounder "
            "rank) for the last 14 days; passes the ticker list explicitly "
            "to focus on owned/watched names."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tickers": {"type": "array",
                              "items": {"type": "string"},
                              "description": "Optional explicit ticker list; default = universe cache"},
                "lookback_days": {"type": "integer",
                                    "description": "Default 14"},
                "min_buy_value": {"type": "number",
                                    "description": "USD floor for opportunistic value; default 100000"},
                "max_tickers": {"type": "integer",
                                  "description": "Cap on sweep; default 200"},
                "min_opportunistic_count": {"type": "integer",
                                              "description": "Default 1"},
            },
            "required": [],
        },
    },
    {
        "name": "whale_ownership",
        "description": (
            "Reverse 13F lookup — which super-investors (Buffett, "
            "Druckenmiller, Klarman, Pabrai, Einhorn, Akre, Polen, Tweedy "
            "Browne, Markel) own this ticker, position size, rank in their "
            "portfolio. Quality signal for compounder thesis."
        ),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "whale_delta",
        "description": (
            "Law 17 Edge 3 — quarter-over-quarter 13F delta across the "
            "curated long-horizon fundamental managers (Berkshire, "
            "Duquesne, Baupost, Pabrai, Greenlight, Akre, Polen, Tweedy, "
            "Markel). Returns CONSENSUS ADDS (names 2+ managers added or "
            "newly bought this quarter) and CONSENSUS EXITS. Per-whale "
            "NEW/ADD/TRIM/EXIT lists also returned unless cluster_only. "
            "The signal Angelini-Iqbal-Jivraj 2019 documented: ~3.8%/yr "
            "alpha from following what selected managers are ADDING."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "min_consensus": {"type": "integer",
                                    "description": "Whales required to ADD same ticker; default 2"},
                "cluster_only": {"type": "boolean",
                                   "description": "Skip per-whale block; default false"},
            },
            "required": [],
        },
    },
    {
        "name": "whale_watchlist_candidates",
        "description": ("Names held by 2+ curated super-investors. "
                         "Sorted by total whale exposure."),
        "parameters": {
            "type": "object",
            "properties": {
                "min_value_usd": {"type": "number"},
            },
            "required": [],
        },
    },
    {
        "name": "material_events",
        "description": ("Recent 8-K filings (material events) for ticker. "
                         "Use for monitoring owned positions."),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "days": {"type": "integer", "description": "Default 30"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "xbrl_capital_allocation",
        "description": (
            "SEC XBRL fallback for fmp_capital_allocation when FMP plan "
            "tier blocks the ticker. Computes ROIC, FCF, FCF margin, "
            "buybacks, dividends, M&A, shareholder yield directly from "
            "10-K line items. Free, no plan tier."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "years": {"type": "integer", "description": "Default 5"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "sec_health_check",
        "description": "Probe SEC EDGAR connectivity + ticker map size.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


__all__ = [
    "configure",
    "insider_activity",
    "opportunistic_insider_screen",
    "whale_ownership",
    "whale_watchlist_candidates",
    "whale_delta",
    "material_events",
    "xbrl_capital_allocation",
    "sec_health_check",
    "SEC_TOOL_IMPLS",
    "SEC_TOOL_SCHEMAS",
    "_resolve_cik",
    "_xbrl_fetch_companyfacts",
    "_insider_calendar_regularity",
    "_classify_opportunistic",
]
