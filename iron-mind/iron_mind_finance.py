"""
iron_mind_finance.py — Phase 2A.29.3.

Financial data layer for Iron Mind's Quality Compounder Engine. Ports
the FMP (Financial Modeling Prep) primitives that Commander 3 spent
months hardening, with refinements for Iron Mind's idioms.

Architecture
============
We treat FMP as a tiered fundamental-data service:
  • /stable/key-metrics, /ratios, /income-statement, /balance-sheet,
    /cash-flow-statement — change quarterly at fastest. 7-day cache.
  • /stable/profile — operator/sector info. 30-day cache.
  • /stable/historical-price-eod/light — daily OHLCV. 1-hour cache
    during market hours, 12-hour after close.
  • Earnings call transcripts — paid-tier endpoints. 30-day cache.

Failure modes handled
=====================
1. **429 rate-limit** → per-endpoint cooldown (5 min default, 30 min for
   transcripts). Other endpoints continue serving. Avoids the global
   "one 429 freezes all FMP for an hour" failure Commander had pre-v51.18.168.
2. **402 plan-tier-block** → per-(endpoint, ticker) block in
   _FMP_TICKER_BLOCKED for the session. Only the blocked ticker
   short-circuits; other tickers on the same endpoint still go through.
3. **Non-ticker prose tokens** (TEST, MOAT, FCF, etc.) → refuse pre-network.
   Saves the ~30s round-trip to discover a malformed request.
4. **Missing FMP_API_KEY** → return a clear _error rather than crashing.
   Iron Mind boots fine even if FMP is unconfigured.

Public surface
==============
  configure(log_fn=None) -> None
  fmp_capital_allocation(ticker, years=5) -> dict
  fmp_historical_prices(ticker, days=90) -> dict
  fmp_profile(ticker) -> dict
  fmp_key_metrics_ttm(ticker) -> dict
  cache_stats() -> dict
  clear_cache() -> None
  health_check() -> dict

All public functions return either the expected payload or
{"_error": str, ...optional context}. They never raise.

Dependencies: stdlib only. No requests, no pandas. Same posture as
the rest of Iron Mind's tooling.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

# ════════════════════════════════════════════════════════════════
# .env hydration — keep this module self-contained.
# ════════════════════════════════════════════════════════════════

_ENV_PATH = BASE_DIR / ".env"


def _load_env_value(key: str, default: str = "") -> str:
    """Pull a single key from .env without importing dotenv. Returns the
    OS-environment value if set, else parses the .env file for the key."""
    v = os.environ.get(key, "")
    if v:
        return v
    if not _ENV_PATH.exists():
        return default
    try:
        for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, val = line.partition("=")
            if k.strip() == key:
                return val.strip().strip('"').strip("'")
    except Exception:
        pass
    return default


FMP_API_KEY = _load_env_value("FMP_API_KEY", "")
FINVIZ_AUTH_TOKEN = _load_env_value("FINVIZ_AUTH_TOKEN", "")
FRED_API_KEY = _load_env_value("FRED_API_KEY", "")

# ════════════════════════════════════════════════════════════════
# Logging — log_fn is injected by Iron Mind on boot; falls back to print.
# ════════════════════════════════════════════════════════════════

_LOG: Callable[[str], None] = print


def configure(log_fn: Callable[[str], None] | None = None) -> None:
    """Wire Iron Mind's log function into this module. Idempotent."""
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


# ════════════════════════════════════════════════════════════════
# FMP rate-limit + plan-tier handling.
#
# Three independent safeguards stack here:
#
#   1. Per-endpoint cache with TTL overrides (7-30 days for slow data)
#   2. Per-endpoint 429 cooldown (5-30 min, isolated by endpoint)
#   3. Per-(endpoint, ticker) 402 plan-block (session-long)
#
# All three were proven in Commander production. Iron Mind inherits
# the hardened state machine without reinventing.
# ════════════════════════════════════════════════════════════════

_FMP_BASE = "https://financialmodelingprep.com/stable"
_FMP_DEFAULT_TTL_SECS = 86400  # 24h baseline

# Per-endpoint cache. Key = (endpoint, ticker, period_or_empty, limit_or_zero).
_fmp_cache: dict[tuple, tuple[float, Any]] = {}
_FMP_CACHE_CAP = 600          # bound RSS: full statement JSON per (endpoint,ticker)


def _cap_fmp_cache():
    """Evict oldest entries beyond the cap -- same unbounded-cache class as the
    SEC companyfacts leak (2026-06-16); keeps the process-lifetime cache from
    growing without limit. Cache misses just refetch/redisk-load."""
    if len(_fmp_cache) <= _FMP_CACHE_CAP:
        return
    for k in sorted(_fmp_cache, key=lambda kk: _fmp_cache[kk][0])[:len(_fmp_cache) - _FMP_CACHE_CAP]:
        _fmp_cache.pop(k, None)

# Per-endpoint TTL overrides. Fundamentals change quarterly at fastest;
# weekly cache is appropriate. Profile changes annually.
_FMP_ENDPOINT_TTL: dict[str, int] = {
    "key-metrics":             7 * 86400,
    "key-metrics-ttm":         7 * 86400,
    "ratios":                  7 * 86400,
    "ratios-ttm":              7 * 86400,
    "income-statement":        7 * 86400,
    "balance-sheet":           7 * 86400,
    "balance-sheet-statement": 7 * 86400,
    "cash-flow-statement":     7 * 86400,
    "enterprise-values":       7 * 86400,
    "financial-growth":        7 * 86400,
    "profile":                 30 * 86400,
    # Real-time-ish endpoints (quote, historical-price-eod) stay at default.
}

# Per-endpoint 429 cooldown state. Endpoint name → unix-ts the block expires.
_FMP_ENDPOINT_COOLDOWN: dict[str, float] = {}
_FMP_COOLDOWN_DEFAULT_SECS = 300  # 5 min
_FMP_COOLDOWN_OVERRIDES: dict[str, int] = {
    "earning_call_transcript": 1800,
    "earning-call-transcript": 1800,
    "transcripts":             1800,
}

# Per-ENDPOINT plan-tier-block set (Phase 2A.29.15 — was per-(endpoint, ticker)
# but plan-tier blocks apply to the entire endpoint, not per ticker. The 2026-05-12
# 429 = rate-limited for the endpoint → block ALL tickers on that endpoint.
# Cleared on process restart.
_FMP_PLAN_BLOCKED: set[str] = set()

# 402 = per-TICKER plan restriction ("this symbol is not available under your
# current subscription"). Block only the specific (endpoint, ticker) pair so
# other tickers on the same endpoint still go through. The old code treated
# 402 as per-endpoint (same as 429) which was correct when FMP's legacy API
# returned 402 for entire endpoints the plan didn't cover; FMP's stable API
# returns 402 per-ticker (AAPL works, ANET doesn't, on the same endpoint).
_FMP_TICKER_BLOCKED: set[tuple[str, str]] = set()

# Refuse FMP calls for prose tokens that get accidentally extracted as
# tickers (TEST, MOAT, FCF, etc.). These never have valid US-listed tickers
# and would just trigger 429s. Borrowed verbatim from Commander's
# _NON_TICKER_PROSE_TOKENS — battle-tested over months of stress testing.
_NON_TICKER_PROSE_TOKENS: frozenset[str] = frozenset({
    # Stress-test prose
    "TEST", "ULTIMATE", "PASS", "FAIL", "SCREEN", "TICKER", "EXAMPLE",
    "SAMPLE", "STRESS",
    # Verbs commonly upper-cased in instructions
    "BUY", "SELL", "HOLD", "TRIM", "ADD", "EXIT", "WAIT", "WATCH",
    "FIRE", "CANCEL", "REFUSE", "REVISE",
    # Single-letter / short noise
    "A", "B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M",
    "N", "O", "P", "Q", "R", "S", "T", "U", "V", "W", "X", "Y", "Z",
    "AM", "PM", "ET", "PT", "GMT", "UTC",
    # Common non-tickers
    "AND", "OR", "BUT", "THE", "FOR", "WITH", "FROM", "INTO", "OVER",
    "UNDER", "ABOVE", "BELOW", "VS", "VIA", "PER",
    # Risk / accounting acronyms
    "RISK", "ROIC", "ROE", "FCF", "EBIT", "EBITDA", "EPS", "PEG",
    "GAAP", "STCG", "LTCG", "USD", "EUR", "FY", "Q1", "Q2", "Q3", "Q4",
    # Org titles
    "CEO", "CFO", "COO", "CTO", "VP", "EVP", "CIO", "CISO",
    # Moat / business-prompt vocabulary
    "MOAT", "TAM", "SAM", "SOM", "NRR", "ARPU", "MAU", "DAU", "CAGR",
    "ARR", "ACV", "TCV", "MRR", "NPS", "LTV", "CAC", "GMV", "AOV",
    "OPEX", "CAPEX", "SBC", "WACC", "NOPAT", "ROCE", "ROA", "ROTC",
    "FFO", "AFFO", "AUM", "OCF", "DPS", "BPS",
    # Tech acronyms
    "AI", "ML", "LLM", "GPU", "TPU", "CPU", "OS", "API", "SDK",
    "CHIPS", "CUDA", "ROCM", "EUV", "DUV", "HBM", "HBM4",
    "ASIC", "FPGA", "DRAM", "NAND", "SRAM",
    # Regulatory / macro
    "FOMC", "ECB", "BOJ", "PBOC", "IFRS", "SOX",
    # Common prompt-structure prose
    "TYPE", "YEAR", "QUARTER", "TRENDS",
})

# Real, liquid US tickers that COLLIDE with the prose-token guard above
# (mostly single letters + a few word-shaped symbols). The guard exists to
# stop the screener grading prose like "BUY"/"THE"; it must never reject a
# deliberate, real ticker. Checked BEFORE the prose rejection. 2026-06-12:
# Visa ("V") was being rejected as prose, starving 3 of its 8 dimensions.
_REAL_TICKERS_DESPITE_PROSE: frozenset[str] = frozenset({
    "A",   # Agilent
    "C",   # Citigroup
    "D",   # Dominion Energy
    "F",   # Ford
    "K",   # Kellanova
    "L",   # Loews
    "M",   # Macy's
    "O",   # Realty Income
    "R",   # Ryder
    "T",   # AT&T
    "U",   # Unity Software
    "V",   # Visa
    "X",   # United States Steel
    "Z",   # Zillow
    # word-shaped real tickers
    "ALL",  # Allstate
    "ON",   # ON Semiconductor
    "IT",   # Gartner
    "DD",   # DuPont
    "SO",   # Southern Company
    "KEY",  # KeyCorp
})


def _is_prose_token(ticker: str) -> bool:
    """True if `ticker` should be refused as prose -- but NEVER for a real
    ticker on the allowlist (single letters / word-shaped symbols that are
    genuine listings)."""
    return (ticker in _NON_TICKER_PROSE_TOKENS
            and ticker not in _REAL_TICKERS_DESPITE_PROSE)


def _fmp_in_cooldown(endpoint: str) -> bool:
    """True if endpoint is currently rate-limited. Caller-facing fail-fast
    short-circuit; no network round-trip."""
    if not endpoint:
        return False
    until = _FMP_ENDPOINT_COOLDOWN.get(endpoint, 0.0)
    return time.time() < until


def _fmp_set_cooldown(endpoint: str, reason: str = "429") -> None:
    """Set the cooldown timer on a specific endpoint."""
    secs = _FMP_COOLDOWN_OVERRIDES.get(endpoint, _FMP_COOLDOWN_DEFAULT_SECS)
    _FMP_ENDPOINT_COOLDOWN[endpoint] = time.time() + secs
    _log(f"[FMP] {endpoint} cooldown set ({reason}) — refusing this "
         f"endpoint for {secs}s (other endpoints unaffected)")


def _normalize_ticker(ticker: str) -> str:
    """Strip $, whitespace, uppercase. Returns empty on falsy input."""
    if not ticker:
        return ""
    return ticker.upper().lstrip("$").strip()


def _fmp_fetch(endpoint: str, ticker: str, *, period: str | None = None,
               limit: int | None = None, timeout_sec: int = 15) -> Any:
    """Hit an FMP /stable/ endpoint. Returns a list/dict on success or
    {"_error": str} on any failure. Never raises.

    Caching, cooldown, plan-block, and prose-token rejection all happen
    BEFORE the network call — the network is the last resort.
    """
    if not FMP_API_KEY:
        return {"_error": "FMP_API_KEY not set in .env"}
    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}
    if _is_prose_token(ticker):
        return {"_error": f"non-ticker prose token {ticker!r} — refusing FMP call"}

    cache_key = ("fmp_fetch", endpoint, ticker, period or "", limit or 0)
    ttl = _FMP_ENDPOINT_TTL.get(endpoint, _FMP_DEFAULT_TTL_SECS)
    now = time.time()
    cached = _fmp_cache.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < ttl:
            return data

    if _fmp_in_cooldown(endpoint):
        return {"_error": f"FMP {endpoint} rate-limited (cooldown active)"}
    if endpoint in _FMP_PLAN_BLOCKED:
        return {"_error": f"FMP {endpoint} rate-limited "
                          f"(429 — endpoint-wide block until restart)"}
    if (endpoint, ticker) in _FMP_TICKER_BLOCKED:
        return {"_error": f"FMP {endpoint}/{ticker} not in plan tier "
                          f"(402 — per-ticker block until restart)"}

    qs = f"symbol={ticker}&apikey={FMP_API_KEY}"
    if period:
        qs += f"&period={urllib.parse.quote(period)}"
    if limit:
        qs += f"&limit={int(limit)}"
    url = f"{_FMP_BASE}/{endpoint}?{qs}"
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "IronMind-Finance/2A.29"})
        with urllib.request.urlopen(req, timeout=timeout_sec) as r:
            payload = r.read()
        try:
            result = json.loads(payload)
        except Exception as e:
            return {"_error": f"FMP JSON parse failed: {type(e).__name__}: {e}"}
        if isinstance(result, (list, dict)) and not (
                isinstance(result, dict) and result.get("_error")):
            _fmp_cache[cache_key] = (now, result); _cap_fmp_cache()
        return result
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        if e.code == 429:
            _fmp_set_cooldown(endpoint, reason=f"429 on {endpoint}/{ticker}")
            _log(f"[FMP] {endpoint} HTTP 429 (triggered by {ticker}) — "
                 f"timed cooldown set; auto-heals (no permanent session block).")
        elif e.code == 402:
            # FMP stable API returns 402 per-TICKER, not per-endpoint:
            # AAPL works but ANET doesn't on the same cash-flow-statement
            # endpoint. Block only this (endpoint, ticker) pair.
            _FMP_TICKER_BLOCKED.add((endpoint, ticker))
            _log(f"[FMP] {endpoint} HTTP 402 (ticker {ticker}) — "
                 f"symbol not in FMP plan. This ticker blocked; "
                 f"other tickers on {endpoint} still go through.")
            return {"_error": f"FMP {endpoint}/{ticker} not in plan tier "
                              f"(HTTP 402 — per-ticker block)"}
        return {"_error": f"FMP HTTP {e.code}: {body[:150]}"}
    except urllib.error.URLError as e:
        return {"_error": f"FMP network error: {e.reason}"}
    except Exception as e:
        return {"_error": f"FMP fetch failed: {type(e).__name__}: {e}"}


# ════════════════════════════════════════════════════════════════
# fmp_capital_allocation — the heart of the compounder engine.
#
# Returns 5-year capital deployment + per-year ROIC, FCF margin, R&D
# intensity, tangible-ROIC ex-goodwill, FCF per share, and shareholder
# yield. This single function feeds 5 of the 6 dimensions of Iron Mind's
# Quality Compounder Engine scorer.
# ════════════════════════════════════════════════════════════════

def _xbrl_fallback_capital_allocation(ticker: str, years: int,
                                        reason: str) -> dict:
    """Phase 2A.29.4 — when FMP returns 402 (plan-tier-blocked), fall
    back to SEC EDGAR XBRL companyfacts (free). Returns the same shape
    as fmp_capital_allocation with `_source: "sec_xbrl"` flag.

    Best-effort: if iron_mind_sec is unavailable, returns the original
    FMP error so caller still sees a sensible message."""
    try:
        import iron_mind_sec as SEC
    except Exception as e:
        return {"_error": f"FMP blocked ({reason}); XBRL fallback "
                          f"unavailable: {e}"}
    out = SEC.xbrl_capital_allocation(ticker, years=years)
    if isinstance(out, dict) and "_error" in out:
        return {"_error": f"FMP blocked ({reason}); XBRL fallback also "
                          f"failed: {out['_error']}"}
    _log(f"[FMP→XBRL fallback] {ticker} served from SEC EDGAR ({reason})")
    return out


def fmp_capital_allocation(ticker: str, years: int = 5) -> dict:
    """Pull `years` years of capital allocation history from FMP.

    Returns:
        {
          "ticker": str,
          "years": [{
            "fiscal_year": int,
            "date": str,
            "buybacks": float,           # dollars deployed (positive)
            "dividends": float,
            "m_and_a": float,
            "capex": float,
            "fcf": float,
            "operating_cash_flow": float,
            "net_income": float,
            "revenue": float,
            "rd_expense": float,
            "stock_based_comp": float,
            "rd_to_revenue_pct": float,
            "fcf_margin_pct": float,
            "buyback_to_fcf_pct": float,
            "shareholder_return_to_fcf_pct": float,
            "roic": float,                  # percent, e.g. 27.8
            "fcf_yield_pct": float,
            "diluted_shares": float,
            "fcf_per_share": float,
            "eps_diluted": float,
            "goodwill": float,
            "intangibles": float,
            "tangible_roic_pct": float,
          }, ...],   # most recent first
          "totals": {
            "total_buybacks_5y": float,
            "total_dividends_5y": float,
            "total_returned_to_shareholders_5y": float,
            "total_m_and_a_5y": float,
            "total_fcf_5y": float,
            "buyback_to_fcf_pct_5y": float,
            "shareholder_return_to_fcf_pct_5y": float,
          },
          "insights": [str, ...],
          "_fetched_at": iso8601,
        }
        or {"_error": str}.
    """
    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}
    cache_key = ("capital_allocation", ticker, years)
    now = time.time()
    cached = _fmp_cache.get(cache_key)
    if cached:
        ts, data = cached
        # Same TTL as the underlying fundamentals — 7 days.
        if now - ts < _FMP_ENDPOINT_TTL.get("key-metrics", _FMP_DEFAULT_TTL_SECS):
            return data

    # Step 25: disk-persistent cache layer sits behind the in-memory
    # cache. The 2026-05-25 17:58 PT audit hit SEC+FMP 429s on 15/17
    # positions because the in-memory cache was cold after restart and
    # the 8-way parallel burst tripped SEC's 10 req/sec limit. After
    # the first audit, every subsequent audit within 7 days reads from
    # this disk cache -- zero network calls for capital_allocation.
    try:
        import iron_mind_capital_alloc_cache as _CAP_CACHE
        _disk_hit = _CAP_CACHE.load(ticker, years)
        if isinstance(_disk_hit, dict) and "_error" not in _disk_hit:
            _fmp_cache[cache_key] = (now, _disk_hit); _cap_fmp_cache()
            return _disk_hit
    except Exception:
        # Cache layer unavailable -- proceed to network fetch.
        _CAP_CACHE = None

    # Phase 2A.29.16 — Finviz Elite primary. SEC EDGAR XBRL is the primary
    # source for multi-year historicals (free, no rate limits, full coverage
    # for US 10-K filers). Try XBRL FIRST; only fall through to FMP if XBRL
    # genuinely fails for this ticker (foreign filer with sparse 20-F coverage,
    # or transient SEC outage). This eliminates burning FMP quota on the
    # 17-holding /audit when XBRL would have served every ticker for free.
    xbrl_out = _xbrl_fallback_capital_allocation(
        ticker, years, "primary XBRL attempt")
    if isinstance(xbrl_out, dict) and "_error" not in xbrl_out:
        _fmp_cache[cache_key] = (now, xbrl_out); _cap_fmp_cache()
        # Step 25: write through to disk cache for restart survival.
        try:
            if _CAP_CACHE is not None:
                _CAP_CACHE.save(ticker, years, xbrl_out)
        except Exception:
            pass
        return xbrl_out
    # XBRL failed (foreign filer, CIK miss, sparse data) — fall through to
    # FMP as last-resort. All existing rate-limit/plan-block safeguards
    # remain in force.

    cf = _fmp_fetch("cash-flow-statement", ticker)
    if isinstance(cf, dict) and "_error" in cf:
        err = cf.get("_error", "")
        # Phase 2A.29.4 — auto-fallback to SEC XBRL when FMP can't serve.
        # Phase 2A.29.5 — expanded triggers: plan-tier (402), rate-limit
        # cooldown (429), network errors, and empty responses all switch
        # to free XBRL.
        # Phase 2A.29.15 — added "429" and "limit reach" to catch direct
        # FMP rate-limit responses BEFORE the per-endpoint cooldown is set.
        # The 2026-05-12 17:02 audit had 8 tickers (AMZN/GOOGL/AVGO/META/
        # MU/MSFT/PLTR/LUKOY) hit direct 429s and return INSUFFICIENT_DATA
        # because the trigger pattern didn't recognize the 429 error body.
        err_l = err.lower()
        if any(t in err_l for t in (
                "402", "plan tier",
                "429", "limit reach",
                "rate-limited", "cooldown active",
                "no cash-flow data", "no cash flow",
                "empty response",
                "no annual rows")):
            return _xbrl_fallback_capital_allocation(ticker, years, err)
        return cf
    if not isinstance(cf, list) or not cf:
        # Empty FMP response — try XBRL too (some tickers return [] not 402).
        return _xbrl_fallback_capital_allocation(
            ticker, years, "FMP empty response")

    inc = _fmp_fetch("income-statement", ticker)
    if isinstance(inc, dict) and "_error" in inc:
        # Phase 2A.29.5 — income-statement failure on any of the
        # XBRL-fallback-eligible errors → switch the WHOLE call to XBRL.
        # Phase 2A.29.15 — added "429" and "limit reach".
        err = inc.get("_error", "")
        err_l = err.lower()
        if any(t in err_l for t in (
                "402", "plan tier",
                "429", "limit reach",
                "rate-limited", "cooldown active",
                "empty response")):
            return _xbrl_fallback_capital_allocation(ticker, years, err)
        return inc
    km = _fmp_fetch("key-metrics", ticker)
    if isinstance(km, dict) and "_error" in km:
        err = km.get("_error", "")
        err_l = err.lower()
        if any(t in err_l for t in (
                "402", "plan tier",
                "429", "limit reach",
                "rate-limited", "cooldown active",
                "empty response")):
            return _xbrl_fallback_capital_allocation(ticker, years, err)
        return km
    bs = _fmp_fetch("balance-sheet-statement", ticker)
    # bs failure is non-fatal — tangible-ROIC just drops out.

    inc_by_year = {row.get("fiscalYear"): row for row in (inc or [])
                    if isinstance(row, dict)}
    km_by_year = {row.get("fiscalYear"): row for row in (km or [])
                   if isinstance(row, dict)}
    bs_by_year: dict = {}
    if isinstance(bs, list):
        bs_by_year = {row.get("fiscalYear"): row for row in bs
                       if isinstance(row, dict)}

    years_out: list[dict] = []
    for cf_row in cf[:years]:
        fy = cf_row.get("fiscalYear")
        ir = inc_by_year.get(fy, {})
        kr = km_by_year.get(fy, {})
        bs_row = bs_by_year.get(fy, {})

        buybacks = abs(cf_row.get("commonStockRepurchased", 0) or 0)
        dividends = abs(cf_row.get("netDividendsPaid", 0)
                         or cf_row.get("commonDividendsPaid", 0) or 0)
        m_and_a = abs(cf_row.get("acquisitionsNet", 0) or 0)
        capex = abs(cf_row.get("capitalExpenditure", 0) or 0)
        fcf = cf_row.get("freeCashFlow", 0) or 0
        ocf = cf_row.get("operatingCashFlow", 0) or 0
        ni = cf_row.get("netIncome", 0) or 0
        rev = ir.get("revenue", 0) or 0
        rd = ir.get("researchAndDevelopmentExpenses", 0) or 0
        sbc = cf_row.get("stockBasedCompensation", 0) or 0
        roic_raw = kr.get("returnOnInvestedCapital", 0) or 0
        fcf_yield_raw = kr.get("freeCashFlowYield", 0) or 0

        rd_to_rev = (rd / rev * 100) if rev else 0
        fcf_margin = (fcf / rev * 100) if rev else 0
        buyback_to_fcf = (buybacks / fcf * 100) if fcf else 0
        shareholder_return = buybacks + dividends
        sh_yield_proxy = (shareholder_return / fcf * 100) if fcf else 0

        diluted_shs = ir.get("weightedAverageShsOutDil", 0) or 0
        fcf_per_share = (fcf / diluted_shs) if diluted_shs else 0
        eps_diluted = ir.get("epsDiluted", 0) or 0

        goodwill = bs_row.get("goodwill", 0) or 0
        intangibles = bs_row.get("intangibleAssets", 0) or 0
        total_assets = bs_row.get("totalAssets", 0) or 0
        total_liab = bs_row.get("totalLiabilities", 0) or 0
        invested_capital = total_assets - total_liab
        tangible_invested = invested_capital - goodwill - intangibles
        tangible_roic_pct = ((ni / tangible_invested * 100)
                              if tangible_invested > 0 else 0)

        years_out.append({
            "fiscal_year": fy,
            "date": cf_row.get("date", ""),
            "buybacks": buybacks,
            "dividends": dividends,
            "m_and_a": m_and_a,
            "capex": capex,
            "fcf": fcf,
            "operating_cash_flow": ocf,
            "net_income": ni,
            "revenue": rev,
            "rd_expense": rd,
            "stock_based_comp": sbc,
            "rd_to_revenue_pct": round(rd_to_rev, 2),
            "fcf_margin_pct": round(fcf_margin, 2),
            "buyback_to_fcf_pct": round(buyback_to_fcf, 2),
            "shareholder_return_to_fcf_pct": round(sh_yield_proxy, 2),
            "roic": round(roic_raw * 100, 2) if roic_raw else 0,
            "fcf_yield_pct": round(fcf_yield_raw * 100, 2) if fcf_yield_raw else 0,
            "diluted_shares": diluted_shs,
            "fcf_per_share": round(fcf_per_share, 4),
            "eps_diluted": eps_diluted,
            "goodwill": goodwill,
            "intangibles": intangibles,
            "tangible_roic_pct": round(tangible_roic_pct, 2),
        })

    if not years_out:
        return {"_error": f"no usable annual rows for {ticker}"}

    total_buybacks = sum(y["buybacks"] for y in years_out)
    total_dividends = sum(y["dividends"] for y in years_out)
    total_m_a = sum(y["m_and_a"] for y in years_out)
    total_fcf = sum(y["fcf"] for y in years_out)
    total_returned = total_buybacks + total_dividends

    totals = {
        "total_buybacks_5y": total_buybacks,
        "total_dividends_5y": total_dividends,
        "total_returned_to_shareholders_5y": total_returned,
        "total_m_and_a_5y": total_m_a,
        "total_fcf_5y": total_fcf,
        "buyback_to_fcf_pct_5y": (round(total_buybacks / total_fcf * 100, 2)
                                    if total_fcf else 0),
        "shareholder_return_to_fcf_pct_5y": (round(total_returned / total_fcf * 100, 2)
                                              if total_fcf else 0),
    }

    insights = _summarize_capital_allocation(years_out, totals)
    out = {
        "ticker": ticker,
        "years": years_out,
        "totals": totals,
        "insights": insights,
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _fmp_cache[cache_key] = (now, out); _cap_fmp_cache()
    # Step 25: write through to disk cache. FMP-sourced results are just
    # as valuable as XBRL-sourced for restart survival.
    try:
        import iron_mind_capital_alloc_cache as _CAP_CACHE_FMP
        _CAP_CACHE_FMP.save(ticker, years, out)
    except Exception:
        pass
    return out


def _summarize_capital_allocation(years_out: list[dict],
                                    totals: dict) -> list[str]:
    """Produce 2-4 plain-English insights summarizing the capital
    allocation picture. Mirrors Commander's analyst-tone summary."""
    insights: list[str] = []
    if not years_out:
        return insights
    latest = years_out[0]

    roic_latest = latest.get("roic", 0)
    if roic_latest > 30:
        insights.append(f"Exceptional ROIC: {roic_latest}% in "
                         f"{latest['fiscal_year']} (>30% is rare).")
    elif roic_latest > 15:
        insights.append(f"Strong ROIC: {roic_latest}% in "
                         f"{latest['fiscal_year']}.")
    elif 0 < roic_latest < 10:
        insights.append(f"Modest ROIC: {roic_latest}% — capital efficiency "
                         f"below compounder threshold.")

    total_buybacks = totals.get("total_buybacks_5y", 0)
    buyback_pct = totals.get("buyback_to_fcf_pct_5y", 0)
    if total_buybacks > 0 and buyback_pct > 60:
        insights.append(f"Aggressive buybacks: ${total_buybacks/1e9:.1f}B "
                         f"over 5y = {buyback_pct}% of FCF.")
    elif total_buybacks > 0:
        insights.append(f"Steady buybacks: ${total_buybacks/1e9:.1f}B over 5y "
                         f"({buyback_pct}% of FCF).")
    else:
        insights.append("No meaningful buybacks in last 5y — capital "
                         "deployed elsewhere.")

    total_dividends = totals.get("total_dividends_5y", 0)
    if total_dividends > 1e9:
        insights.append(f"Dividends: ${total_dividends/1e9:.1f}B over 5y.")

    total_m_a = totals.get("total_m_and_a_5y", 0)
    if total_m_a > 5e9:
        insights.append(f"Active M&A: ${total_m_a/1e9:.1f}B in acquisitions "
                         f"over 5y.")

    rd_pct = latest.get("rd_to_revenue_pct", 0)
    if rd_pct > 15:
        insights.append(f"Heavy R&D reinvestment: {rd_pct}% of revenue.")

    return insights


# ════════════════════════════════════════════════════════════════
# Historical prices — daily OHLCV for any ticker.
# ════════════════════════════════════════════════════════════════

def finviz_historical_prices(ticker: str, days: int = 1260,
                              period: str = "d") -> dict:
    """Phase 2A.38 — Finviz Elite historical price export.

    Pulls daily/weekly/monthly OHLCV bars via the Elite CSV export.
    Returns the same shape as fmp_historical_prices for drop-in
    replacement:
      {
        "ticker": str,
        "bars": [{"date": "YYYY-MM-DD", "open", "high", "low",
                  "close", "volume"}, ...],
        "n_bars": int,
        "_source": "finviz_elite",
        "fetched_at": iso8601,
      }
    or {"_error": str}.

    For 5y history (1260 trading days), prefer period='w' to stay under
    Finviz's row cap (~260 weekly bars vs 1260 daily). The percentile
    math works fine on weekly resolution.
    """
    if not FINVIZ_AUTH_TOKEN:
        return {"_error": "FINVIZ_AUTH_TOKEN not in .env"}
    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}
    if _is_prose_token(ticker):
        return {"_error": f"non-ticker prose token {ticker!r}"}

    url = (f"https://elite.finviz.com/quote_export.ashx?"
           f"t={urllib.parse.quote(ticker)}&p={period}&"
           f"auth={FINVIZ_AUTH_TOKEN}")
    try:
        _finviz_pace()                 # anti-burst: shared process-wide finviz pacer
        req = urllib.request.Request(
            url, headers={"User-Agent": "IronMind-Finance/2A.38"})
        with urllib.request.urlopen(req, timeout=20) as r:
            csv_text = r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return {"_error": f"Finviz Elite HTTP {e.code}"}
    except urllib.error.URLError as e:
        return {"_error": f"Finviz Elite network error: {e.reason}"}
    except Exception as e:
        return {"_error": f"Finviz Elite fetch failed: "
                          f"{type(e).__name__}: {e}"}

    # Parse CSV
    lines = csv_text.strip().split("\n")
    if len(lines) < 2:
        return {"_error": "Finviz Elite returned empty CSV"}
    header = lines[0].split(",")
    # Expect: Date,Open,High,Low,Close,Volume
    if "Date" not in header or "Close" not in header:
        return {"_error": f"unexpected CSV header: {header}"}
    bars: list[dict] = []
    for line in lines[1:]:
        cells = line.split(",")
        if len(cells) < 6:
            continue
        try:
            bars.append({
                "date": cells[0].strip(),
                "open": float(cells[1]),
                "high": float(cells[2]),
                "low": float(cells[3]),
                "close": float(cells[4]),
                "volume": int(float(cells[5])),
            })
        except (ValueError, IndexError):
            continue
    if not bars:
        return {"_error": "no parseable bars from Finviz Elite"}
    # 2026-06-12 (the MEDP $28.14 bug): dates arrive MM/DD/YYYY, and the old
    # lexicographic orientation check ("08/17/2016" > "06/12/2026" on month
    # digits!) reversed the series for any ticker whose first-bar month
    # outranked the current month, then trimmed the WRONG END -- returning
    # IPO-week bars as "current". Parse every date to ISO and sort EXPLICITLY
    # newest-first; no orientation guessing, and the documented YYYY-MM-DD
    # contract is finally real.
    for b in bars:
        raw = b["date"]
        for fmt in ("%m/%d/%Y", "%Y-%m-%d"):
            try:
                b["date"] = datetime.strptime(raw[:10], fmt).strftime("%Y-%m-%d")
                break
            except ValueError:
                continue
    bars.sort(key=lambda b: b["date"], reverse=True)   # newest first, always
    # Trim to requested days (newest N). For weekly, days is approximate.
    if period == "d":
        bars = bars[:days]
    elif period == "w":
        bars = bars[:max(days // 5, 1)]   # ~5 trading days per week
    elif period == "m":
        bars = bars[:max(days // 21, 1)]
    return {
        "ticker": ticker,
        "bars": bars,
        "n_bars": len(bars),
        "_source": "finviz_elite",
        "fetched_at": datetime.now(PACIFIC).isoformat(timespec="seconds"),
    }


def fmp_historical_prices(ticker: str, days: int = 90) -> dict:
    """Historical prices — Phase 2A.38: Finviz Elite primary,
    FMP fallback. The operator pays for Finviz Elite ($300/yr) which
    has unlimited rate, while FMP's free tier hits 429 constantly.

    Returns:
        {
          "ticker": str,
          "bars": [{"date": YYYY-MM-DD, "open", "high", "low", "close",
                    "volume", "adj_close"}],   # newest first
          "as_of": iso8601,
        }
        or {"_error": str}.
    """
    # Phase 2A.38 — Finviz Elite primary
    fv = finviz_historical_prices(ticker, days=days,
                                    period="w" if days > 200 else "d")
    if isinstance(fv, dict) and "_error" not in fv:
        return fv
    # FMP fallback — only when Finviz Elite is unavailable
    _log(f"[finviz→FMP fallback] {ticker} historical prices "
         f"(Finviz error: {str(fv.get('_error', '?'))[:60]})")

    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}
    # Use the light EOD endpoint — sufficient for compounder analysis.
    res = _fmp_fetch("historical-price-eod/light", ticker, limit=days)
    if isinstance(res, dict) and "_error" in res:
        return res
    if not isinstance(res, list):
        return {"_error": "unexpected FMP historical response shape"}
    bars: list[dict] = []
    for row in res:
        if not isinstance(row, dict):
            continue
        bars.append({
            "date": str(row.get("date") or "")[:10],
            "open": row.get("open"),
            "high": row.get("high"),
            "low": row.get("low"),
            "close": row.get("close"),
            "volume": row.get("volume"),
            "adj_close": row.get("adjClose") or row.get("close"),
        })
    # Same discipline as the Finviz path: never trust API row order.
    bars.sort(key=lambda b: b["date"], reverse=True)   # newest first, always
    bars = bars[:days]
    return {
        "ticker": ticker,
        "bars": bars,
        "as_of": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }


# ════════════════════════════════════════════════════════════════
# Profile + TTM key metrics — operator/sector + real-time fundamentals.
# ════════════════════════════════════════════════════════════════

def fmp_profile(ticker: str) -> dict:
    """Pull company profile (name, sector, industry, country, CEO, IPO date,
    market cap). 30-day cache. Returns the FMP profile dict or {"_error":}.
    """
    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}
    res = _fmp_fetch("profile", ticker)
    if isinstance(res, dict) and "_error" in res:
        return res
    if isinstance(res, list) and res:
        return res[0]
    if isinstance(res, dict):
        return res
    return {"_error": "unexpected FMP profile response shape"}


def _parse_finviz_market_cap_local(raw) -> float:
    """Convert a Finviz market cap to dollars. Returns 0.0 on failure.
    THE canonical parser (finance is the lower layer; compounder delegates
    here) — keep it the single source of truth.

    Public page: '3.45T' -> 3.45e12, '245.50B' -> 2.455e11, '850M' -> 8.5e8
    Elite CSV:   5365000 (millions of dollars) -> 5.365e12

    No-suffix heuristic (THE GOOG trillion-cap fix, 2026-06-14 ported here):
    Finviz Elite sometimes returns mcap with NO suffix in MILLIONS
    ('5400000' = $5.4T) or even '2.05' for $2.05T. A pure number in [1, 1e7]
    is overwhelmingly a millions-encoded mcap (covers $1M micro to $10T mega),
    so it is scaled by 1e6. Without this, GOOG '2.05' parsed as $2.05 and
    tripped the $100M sanity floor — the bug the finance.py copy still had."""
    if raw is None:
        return 0.0
    # Tolerate numeric input (CSV parsers sometimes pre-cast).
    if isinstance(raw, (int, float)):
        val = float(raw)
        if 1 <= val <= 1e7:          # millions-encoded Elite CSV value
            return val * 1e6
        return val
    if not isinstance(raw, str):
        return 0.0
    s = raw.strip().replace(",", "").replace("$", "")
    if not s or s == "-":
        return 0.0
    multiplier = 1.0
    has_suffix = False
    if s.endswith("T"):
        multiplier = 1e12; s = s[:-1]; has_suffix = True
    elif s.endswith("B"):
        multiplier = 1e9; s = s[:-1]; has_suffix = True
    elif s.endswith("M"):
        multiplier = 1e6; s = s[:-1]; has_suffix = True
    elif s.endswith("K"):
        multiplier = 1e3; s = s[:-1]; has_suffix = True
    try:
        val = float(s) * multiplier
    except Exception:
        return 0.0
    if not has_suffix and 1 <= val <= 1e7:
        val *= 1e6
    return val


def finviz_key_metrics_ttm(ticker: str) -> dict:
    """Phase 2A.29.16 — Finviz Elite primary. Derive the same shape that
    _score_valuation expects from a Finviz quote: FCF yield TTM, P/E TTM,
    ROIC TTM, and market cap. Avoids burning FMP key-metrics-ttm quota
    (which is plan-tier-blocked on the operator's FMP subscription anyway).

    Returns FMP-compatible dict with keys:
      - freeCashFlowYieldTTM (ratio, e.g. 0.045 for 4.5%)
      - peRatioTTM            (float, e.g. 28.4)
      - roicTTM               (ratio, e.g. 0.278 for 27.8%)
      - marketCap             (dollars)
      - _source: "finviz"
    Or {"_error": str} on failure (caller can then attempt FMP last-resort).
    """
    q = finviz_quote(ticker)
    if isinstance(q, dict) and "_error" in q:
        return {"_error": f"finviz_key_metrics_ttm: {q['_error']}"}
    out: dict = {"_source": "finviz", "_ticker": ticker}

    fcfy_pct = _parse_finviz_pct(q.get("FCF Yield", "") or "")
    if fcfy_pct is not None:
        # Finviz reports as percent ('4.50%'); FMP returns as ratio (0.045).
        # Convert to FMP convention so _score_valuation's ratio-detection
        # branch handles it correctly.
        out["freeCashFlowYieldTTM"] = fcfy_pct / 100.0

    pe_raw = (q.get("P/E", "") or "").strip()
    if pe_raw and pe_raw != "-":
        try:
            out["peRatioTTM"] = float(pe_raw.replace(",", ""))
        except Exception:
            pass

    roic_pct = _parse_finviz_pct(q.get("Return on Invested Capital", "")
                                    or q.get("ROIC", "") or "")
    if roic_pct is not None:
        out["roicTTM"] = roic_pct / 100.0

    mcap = _parse_finviz_market_cap_local(q.get("Market Cap", "") or "")
    if mcap > 0:
        out["marketCap"] = mcap

    if len(out) <= 2:  # only metadata keys, no real fields
        return {"_error": f"finviz_key_metrics_ttm: no fields parseable for {ticker}"}
    return out


def finviz_sector(ticker: str) -> str | None:
    """Phase 2A.29.16 — Finviz Elite primary. Pull the company sector from
    Finviz quote. Returns None on missing/error (caller falls back to FMP)."""
    q = finviz_quote(ticker)
    if isinstance(q, dict) and "_error" not in q:
        s = (q.get("Sector") or "").strip()
        return s or None
    return None


def fmp_key_metrics_ttm(ticker: str) -> dict:
    """Pull trailing-twelve-month key metrics: ROIC TTM, FCF yield TTM,
    EV/EBITDA TTM, P/FCF TTM, etc. 7-day cache.

    Phase 2A.29.16 — Finviz Elite primary. Try Finviz-derived TTM first
    (paid subscription, no rate limit). Only fall through to FMP if
    Finviz returns no parseable fields. Public signature unchanged."""
    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}

    # Phase 2A.29.16 — Finviz-first.
    fv_out = finviz_key_metrics_ttm(ticker)
    if isinstance(fv_out, dict) and "_error" not in fv_out:
        return fv_out

    res = _fmp_fetch("key-metrics-ttm", ticker)
    if isinstance(res, dict) and "_error" in res:
        return res
    if isinstance(res, list) and res:
        return res[0]
    if isinstance(res, dict):
        return res
    return {"_error": "unexpected FMP key-metrics-ttm response shape"}


# ════════════════════════════════════════════════════════════════
# Finviz Elite layer — real-time fundamentals + universe screener.
#
# Stage 3 port. Two functions matter for the Quality Compounder Engine:
#   • finviz_quote(ticker)         — 70+ field real-time snapshot.
#                                     Adds gross/operating/profit margin
#                                     CURRENT to validate FMP's historical
#                                     5-yr margin trend.
#   • finviz_screen_universe(filters, max_results)
#                                   — Universe selection for the weekly
#                                     compounder rank cycle. Filter the
#                                     Russell 3000 to mcap>$5B + ROIC>15%
#                                     + sane debt + organic growth → 200-300
#                                     candidate names per week.
#
# Finviz Elite auth is a per-account token. Same key used for the
# screener endpoint and the single-ticker export endpoint. Rate limit is
# generous (~1 req/sec sustained); we cache 5 min per ticker, no global
# cooldown needed.
# ════════════════════════════════════════════════════════════════

_finviz_cache: dict[str, tuple[float, dict]] = {}
                          # ticker repeatedly within a cycle hits cache.
_FINVIZ_BASE = "https://elite.finviz.com/export.ashx"
# Cap concurrent Finviz HTTP fetches (like SEC's BoundedSemaphore(3)) so the
# compounder_rank 8-worker cold sweep can't burst Finviz into a 429. Cache hits
# never reach here, so this only throttles genuine cold fetches.
_FINVIZ_HTTP_SEMAPHORE = threading.Semaphore(4)

# Process-wide PACE limiter (2026-06-17): the Semaphore caps *concurrency* but
# still lets 4 cold fetches fire in the same instant -- that burst is exactly what
# trips Finviz Elite's export throttle (the live 429s: MU during a portfolio scan
# colliding with a compounder sweep). Elite tolerates a steady stream fine; it
# punishes bursts. This gate guarantees >= _FINVIZ_MIN_INTERVAL between ANY two
# Finviz HTTP calls across all threads (~1.6 req/s), so a 429 from our own
# burstiness becomes structurally impossible. Cache hits never reach here, so this
# only spaces genuine cold misses; the lock is held only across the short sleep,
# never across the HTTP call, so real concurrency (capped by the semaphore) stands.
_FINVIZ_PACE_LOCK = threading.Lock()
_FINVIZ_LAST_CALL = [0.0]
_FINVIZ_MIN_INTERVAL = 0.6
# CROSS-PROCESS pace (2026-07-01): the pacer above is per-process, but the fleet calls
# Finviz from SEVERAL processes at once (telegram app + trader + mcp + scheduled scans).
# Each paced itself at 0.6s but they burst against EACH OTHER -> ~5 req/s aggregate ->
# the 2395-count 429 storm. Mirror the cross-process screener-cooldown pattern: a tiny
# disk file holds the fleet-wide last-call ts so every process spaces off the same clock.
# Fail-open: any file error falls back to the in-memory pace (today's behavior).
_FINVIZ_PACE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "data", "cache", "finviz_last_call")

# Per-screener 429 cooldown. When the universe screen gets a 429, back off
# this many seconds before allowing another live screener call. Prevents the
# compounder cycle from hammering Finviz on every rank call after a 429.
# Honors Retry-After header if the server provides one.
_FINVIZ_SCREENER_COOLDOWN_UNTIL = [0.0]
_FINVIZ_SCREENER_COOLDOWN_SECS = 1800  # 30 min default on screener 429

# CROSS-PROCESS screener cooldown (2026-06-26). The in-memory cooldown above is
# per-process, so a 429 hit by the edge-scan process didn't stop the live app (or
# trader) from screening Finviz seconds later — that's the multi-process 429 storm.
# Mirror the cooldown to a tiny disk file so EVERY process backs off together.
_FINVIZ_CD_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "data", "cache", "finviz_screener_cd")


def _screener_cooldown_until() -> float:
    """Max of the in-memory and on-disk (cross-process) cooldown deadlines."""
    until = _FINVIZ_SCREENER_COOLDOWN_UNTIL[0]
    try:
        with open(_FINVIZ_CD_FILE, encoding="utf-8") as f:
            until = max(until, float(f.read().strip() or 0))
    except Exception:
        pass
    return until


def _set_screener_cooldown(until_epoch: float) -> None:
    """Set the cooldown in-memory AND on disk so all fleet processes honor it."""
    _FINVIZ_SCREENER_COOLDOWN_UNTIL[0] = until_epoch
    try:
        os.makedirs(os.path.dirname(_FINVIZ_CD_FILE), exist_ok=True)
        tmp = _FINVIZ_CD_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(until_epoch))
        os.replace(tmp, _FINVIZ_CD_FILE)
    except Exception:
        pass


def _finviz_pace():
    """Block until at least _FINVIZ_MIN_INTERVAL has elapsed since the last Finviz HTTP
    call FLEET-WIDE (cross-process). Deterministic anti-burst pacing -> no self-inflicted
    429 even when app + trader + mcp + scans all want Finviz at once. Fail-open."""
    with _FINVIZ_PACE_LOCK:
        # Honor the fleet-wide last-call (max of in-memory and the shared disk clock).
        last = _FINVIZ_LAST_CALL[0]
        try:
            with open(_FINVIZ_PACE_FILE, encoding="utf-8") as f:
                last = max(last, float(f.read().strip() or 0))
        except Exception:
            pass
        wait = _FINVIZ_MIN_INTERVAL - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        now = time.time()
        _FINVIZ_LAST_CALL[0] = now
        try:
            os.makedirs(os.path.dirname(_FINVIZ_PACE_FILE), exist_ok=True)
            _tmp = _FINVIZ_PACE_FILE + ".tmp"
            with open(_tmp, "w", encoding="utf-8") as f:
                f.write(str(now))
            os.replace(_tmp, _FINVIZ_PACE_FILE)
        except Exception:
            pass

# Map human-readable filter keys → Finviz filter codes. Ported from
# Commander v51.18.136. Brain can call with structured args (roic_min,
# eps_growth_min, etc.) and we translate to Finviz's compact code form.
_FINVIZ_FILTER_MAP: dict[str, tuple[str, type]] = {
    # Quality / profitability
    "roi_min":              ("fa_roi5_o{val}",          int),
    "roe_min":              ("fa_roe_o{val}",           int),
    "roa_min":              ("fa_roa_o{val}",           int),
    "roic_min":             ("fa_roi5_o{val}",          int),  # alias
    "roic_5y_min":          ("fa_roi5_o{val}",          int),  # alias
    "gross_margin_min":     ("fa_grossmargin_o{val}",   int),
    "operating_margin_min": ("fa_opermargin_o{val}",    int),
    "profit_margin_min":    ("fa_netmargin_o{val}",     int),
    # Growth
    "eps_growth_this_year_min": ("fa_epsyoy1_o{val}",   int),
    "eps_growth_next_year_min": ("fa_epsyoy_o{val}",    int),
    "eps_growth_5y_past_min":   ("fa_eps5years_o{val}", int),
    "eps_growth_5y_future_min": ("fa_estltgrowth_o{val}", int),
    "sales_growth_5y_past_min": ("fa_sales5years_o{val}", int),
    "sales_growth_qoq_min":     ("fa_salesqoq_o{val}",  int),
    # Balance sheet
    "debt_eq_max":          ("fa_debteq_u{val}",        int),
    "current_ratio_min":    ("fa_curratio_o{val}",      int),
    # Valuation
    "pe_max":               ("fa_pe_u{val}",            int),
    "fwd_pe_max":           ("fa_fpe_u{val}",           int),
    "peg_max":              ("fa_peg_u{val}",           int),
    "pb_max":               ("fa_pb_u{val}",            int),
    "ps_max":               ("fa_ps_u{val}",            int),
    # Universe filters
    "market_cap_min":       ("cap_{val}",     str),  # 'mid', 'large', 'mega'
    "sector":               ("sec_{val}",     str),
    "industry":             ("ind_{val}",     str),
    "country":              ("geo_{val}",     str),
    "exchange":             ("exch_{val}",    str),
    "index":                ("idx_{val}",     str),  # 'sp500', 'ndx'
}


def _finviz_filters_to_codes(filters: dict) -> str:
    """Translate human-readable filters dict to comma-separated Finviz codes.
    Unknown keys are silently dropped (logged) rather than failing the
    whole screen — graceful degradation."""
    codes: list[str] = []
    for key, val in (filters or {}).items():
        spec = _FINVIZ_FILTER_MAP.get(key)
        if not spec:
            _log(f"[FINVIZ-SCREEN] unknown filter key {key!r} — skipped")
            continue
        template, caster = spec
        try:
            v: Any = caster(val)
            if isinstance(v, str):
                v = v.lower().replace(" ", "-").replace("_", "-")
            codes.append(template.format(val=v))
        except Exception as e:
            _log(f"[FINVIZ-SCREEN] filter {key}={val!r} cast failed: {e}")
            continue
    return ",".join(codes)


def _raw_finviz_quote(ticker: str) -> dict:
    """Fetch a 70+ field fundamental snapshot for `ticker` from Finviz Elite. Raw un-cached fetcher."""
    if not FINVIZ_AUTH_TOKEN:
        return {"_error": "FINVIZ_AUTH_TOKEN not configured. Set in .env"}
    ticker = _normalize_ticker(ticker)
    if not ticker:
        return {"_error": "empty ticker"}
    # Light validation — only alphanumeric + . / - allowed.
    if not ticker.replace(".", "").replace("-", "").isalnum():
        return {"_error": f"invalid ticker: {ticker!r}"}
    if _is_prose_token(ticker):
        return {"_error": f"non-ticker prose token {ticker!r}"}

    cols = ",".join(str(i) for i in range(1, 71))
    url = (f"{_FINVIZ_BASE}?v=152&t={ticker}&c={cols}"
            f"&auth={FINVIZ_AUTH_TOKEN}")
    # Bounded retry + jittered backoff so a transient finviz 429/503 (the cold
    # cache-miss during a rank sweep) recovers instead of degrading the grade.
    # Permanent errors (404 etc.) return immediately.
    raw = None
    last_err = {"_error": "finviz fetch: no attempt"}
    for _attempt in range(3):
        try:
            _finviz_pace()                 # anti-burst: >=0.6s between any two finviz hits
            with _FINVIZ_HTTP_SEMAPHORE:   # cap concurrency; sleep is outside
                req = urllib.request.Request(
                    url, headers={"User-Agent": "IronMind-Finance/2A.29"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    raw = r.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as e:
            last_err = {"_error": f"finviz HTTP {e.code}: {e.reason}"}
            if e.code not in (429, 503):
                return last_err
        except urllib.error.URLError as e:
            last_err = {"_error": f"finviz network error: {e.reason}"}
        except Exception as e:
            return {"_error": f"finviz fetch failed: {type(e).__name__}: {e}"}
        if _attempt < 2:
            time.sleep(0.5 * (2 ** _attempt) + random.uniform(0, 0.4))
    if raw is None:
        return last_err

    import csv
    import io
    try:
        rdr = csv.reader(io.StringIO(raw))
        rows = list(rdr)
        if len(rows) < 2:
            return {"_error": f"finviz returned no data for {ticker}"}
        headers = rows[0]
        values = rows[1]
        data = dict(zip(headers, values))
        data["_ticker"] = ticker
        data["_fetched_at"] = datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S")
    except Exception as e:
        return {"_error": f"finviz CSV parse failed: {e}"}

    # Phase 2A.42 — log Price + Market Cap so anomalies are visible in the
    # runtime log. NFLX showed $87.66 in a dossier when actual ~$1000+ —
    # this surfaces whether Finviz returned bad data vs Iron Mind misread.
    try:
        _log(f"[finviz_quote] {ticker} Price={data.get('Price','?')} "
             f"MktCap={data.get('Market Cap','?')} "
             f"P/E={data.get('P/E','?')}")
    except Exception:
        pass
    return data


def finviz_quote(ticker: str) -> dict:
    """Fundamental/price snapshot for `ticker`. Finviz Elite RETIRED 2026-07-04 (dead token +
    429 storms); now served by the FREE multi-source iron_mind_market_data (SEC universe + Yahoo
    price/mcap/PE). Keeps the Finviz name + return shape so callers are unchanged. The legacy
    Finviz path runs ONLY if a live FINVIZ_AUTH_TOKEN is ever re-configured."""
    err = None
    try:
        import iron_mind_market_data as MKT
        q = MKT.quote(ticker)
        if isinstance(q, dict) and "_error" not in q:
            return q
        err = q
    except Exception as e:
        err = {"_error": f"market_data quote failed: {e}"}
    if FINVIZ_AUTH_TOKEN:   # legacy path only when a real token is present (normally absent now)
        try:
            import iron_mind_quote_cache_31 as QC
            res = QC.fetch_quote_cached(ticker)
            if res is not None:
                return res
        except Exception as e:
            _log(f"[finviz_quote] legacy cache exception: {e}")
        return _raw_finviz_quote(ticker)
    return err or {"_error": "no quote source"}


def pct_off_high(ticker: str, window: int = 50) -> dict:
    """Distance below the trailing `window`-day high + the 52-week high, from the FREE
    Yahoo daily chart (iron_mind_market_data). Restores the drawdown source the 2026-07-04
    Finviz retirement dropped from finviz_quote (the '50-Day High' field) — used by the
    add-on-quality dip scan. Returns {} on failure (fail-open, never a fabricated 0)."""
    try:
        import iron_mind_market_data as MKT
        return MKT.pct_off_high(ticker, window=window)
    except Exception as e:
        _log(f"[pct_off_high] {ticker}: {e}")
        return {}


def finviz_screen_universe(filters: dict, max_results: int = 100) -> dict:
    """Run a Finviz Elite universe screen.

    Returns:
        {
          "tickers": [{...}, ...],
          "count": int,
          "total_match_estimate": int,
          "filter_codes": str,
        }
        or {"_error": str, ...}.

    `filters` keys come from _FINVIZ_FILTER_MAP. Unknown keys are silently
    skipped (logged). Default geo=usa applied if no country/exchange
    filter is specified — matches Iron Mind's US-equity focus.

    Finviz Elite RETIRED 2026-07-04: now served by the FREE iron_mind_market_data
    quality screen (SEC frames fundamentals + Yahoo mcap band). Legacy Finviz path
    runs ONLY if a live FINVIZ_AUTH_TOKEN is re-configured.
    """
    try:
        import iron_mind_market_data as MKT
        res = MKT.screen_universe(filters or {}, max_results=max_results)
        if isinstance(res, dict) and res.get("tickers") and "_error" not in res:
            return res
        _mkt_err = (res or {}).get("_error") if isinstance(res, dict) else None
    except Exception as e:
        _mkt_err = str(e)
        _log(f"[finviz_screen] market_data screen failed: {e}")
    if not FINVIZ_AUTH_TOKEN:
        return {"_error": f"screen unavailable (Finviz retired; market_data: {_mkt_err})",
                "tickers": [], "count": 0}
    filter_codes = _finviz_filters_to_codes(filters)
    if not filter_codes:
        return {"_error": "no valid filters supplied", "tickers": [],
                "count": 0}
    # Apply geo=usa default if no geographic / exchange filter present.
    if not any(c.startswith(("geo_", "exch_"))
                for c in filter_codes.split(",")):
        filter_codes = "geo_usa," + filter_codes

    # Column set: ticker, name, sector, industry, country, mcap, P/E, fwd-PE,
    # PEG, P/S, P/B, EPS, eps-growth-fields, sales-growth-fields, insider/instit
    # ownership, ROIC/ROE/ROA, current/quick ratio, debt/eq, margins, price,
    # change-pct, volume, earnings-date.
    cols = ("0,1,2,3,4,6,7,8,9,10,11,14,19,20,21,22,24,25,26,27,33,34,"
            "38,39,41,42,43,44,46,47,48,49,50,65,66,67,68,69")
    url = (f"{_FINVIZ_BASE}?v=152&f={filter_codes}&c={cols}"
            f"&auth={FINVIZ_AUTH_TOKEN}")
    # Fast-fail if screener is in cooldown from a recent 429 (any process).
    now = time.time()
    _cd_until = _screener_cooldown_until()
    if now < _cd_until:
        remaining = int(_cd_until - now)
        return {"_error": f"finviz screener HTTP 429: Too Many Requests "
                          f"(screener cooldown: {remaining}s remaining)",
                "tickers": [], "count": 0}

    # Retry loop: up to 3 attempts with exponential backoff on transient errors.
    # 429 breaks immediately (cooldown set); 503 may retry; hard errors return.
    raw = None
    last_err: dict = {"_error": "finviz screener: no attempt", "tickers": [], "count": 0}
    for _attempt in range(3):
        try:
            _finviz_pace()  # shared process-wide anti-burst: >=0.6s between finviz hits
            req = urllib.request.Request(
                url, headers={"User-Agent": "IronMind-Finance/2A.29"})
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as e:
            if e.code == 429:
                retry_after = _FINVIZ_SCREENER_COOLDOWN_SECS
                try:
                    retry_after = max(60, int(e.headers.get("Retry-After", retry_after)))
                except Exception:
                    pass
                _set_screener_cooldown(time.time() + retry_after)
                _log(f"[FINVIZ-SCREEN] HTTP 429 — screener cooldown {retry_after}s "
                     f"(cross-process; all fleet processes short-circuit until then)")
                last_err = {"_error": "finviz screener HTTP 429: Too Many Requests",
                            "tickers": [], "count": 0}
                break  # no point retrying immediately after a 429
            last_err = {"_error": f"finviz screener HTTP {e.code}: {e.reason}",
                        "tickers": [], "count": 0}
            if e.code not in (503,):
                break
        except urllib.error.URLError as e:
            last_err = {"_error": f"finviz screener network error: {e.reason}",
                        "tickers": [], "count": 0}
        except Exception as e:
            return {"_error": f"finviz screener fetch failed: "
                              f"{type(e).__name__}: {e}",
                    "tickers": [], "count": 0}
        if _attempt < 2:
            time.sleep(1.0 * (2 ** _attempt) + random.uniform(0, 0.5))
    if raw is None:
        return last_err

    import csv
    import io
    try:
        rdr = csv.reader(io.StringIO(raw))
        rows = list(rdr)
    except Exception as e:
        return {"_error": f"finviz screener CSV parse failed: {e}",
                "tickers": [], "count": 0}
    if len(rows) < 1:
        return {"_error": "finviz screener returned empty body",
                "tickers": [], "count": 0}
    if len(rows) == 1:
        return {"tickers": [], "count": 0,
                "filter_codes": filter_codes, "raw_header": rows[0]}

    headers = [h.strip() for h in rows[0]]
    tickers: list[dict] = []
    for row in rows[1:max_results + 1]:
        if not row:
            continue
        d = {headers[i]: row[i].strip() if i < len(row) else ""
              for i in range(len(headers))}
        tickers.append(d)
    return {
        "tickers": tickers,
        "count": len(tickers),
        "total_match_estimate": len(rows) - 1,
        "filter_codes": filter_codes,
    }


def finviz_summary(ticker: str) -> str:
    """Compact plain-text summary of key fundamentals — for prompt injection
    or human-readable output. Returns a multi-line string."""
    d = finviz_quote(ticker)
    if "_error" in d:
        return f"[Finviz error for {ticker}: {d['_error']}]"
    keys = [
        # Identity
        "Ticker", "Company", "Sector", "Industry", "Market Cap",
        # Valuation
        "P/E", "Forward P/E", "PEG", "P/S", "P/B", "P/Free Cash Flow",
        "Target Price",
        # Quality
        "Return on Equity", "Return on Assets", "Return on Invested Capital",
        "Gross Margin", "Operating Margin", "Profit Margin",
        # Growth
        "EPS Growth Past 5 Years", "Sales Growth Past 5 Years",
        "EPS Growth This Year", "EPS Growth Next Year",
        # Balance sheet
        "Debt/Equity", "LT Debt/Equity", "Current Ratio", "Quick Ratio",
        # Ownership
        "Insider Ownership", "Institutional Ownership",
        # Price
        "Price", "Change", "Volume", "Average Volume",
    ]
    lines = [f"[Finviz {ticker.upper()}]"]
    for k in keys:
        v = d.get(k, "")
        if v:
            lines.append(f"  {k}: {v}")
    return "\n".join(lines)


def _broker_price(ticker: str) -> float | None:
    """Robinhood broker last price — a feed fully INDEPENDENT of Finviz/FMP.
    Returns None if robin_stocks is unavailable or unauthed. Never raises."""
    t = (ticker or "").upper().lstrip("$").strip()
    if not t:
        return None
    try:
        import iron_mind_robinhood as _RH
        _rh = _RH._lazy_import_robin_stocks()
        if _rh is None:
            return None
        p = _rh.stocks.get_latest_price(t)
        if isinstance(p, list) and p:
            p = p[0]
        if p:
            px = float(p)
            if px > 0:
                return px
    except Exception:
        pass
    return None


def _fmp_eod_price(ticker: str) -> float | None:
    """Most-recent EOD close fetched DIRECTLY from FMP (bypassing the
    Finviz-primary historical path) so it is a genuinely independent leg.
    Returns None on any failure. Never raises."""
    t = _normalize_ticker(ticker)
    if not t:
        return None
    try:
        res = _fmp_fetch("historical-price-eod/light", t, limit=2)
        if isinstance(res, list):
            for row in res:
                if isinstance(row, dict) and row.get("close"):
                    return float(row["close"])
    except Exception:
        pass
    return None


def _finite_pos(x):
    """Return x as a finite POSITIVE float, else None. A price leg must reject
    NaN/inf/zero/negative -- on the ONE_SOURCE_ONLY path an unguarded float('nan')
    was returned as a confident agreed_price and handed downstream (2026-06-15
    red-team). (NaN != NaN; +/-inf excluded explicitly; <=0 rejected.)"""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    if x != x or x in (float("inf"), float("-inf")) or x <= 0:
        return None
    return x


def reconcile_price(ticker: str, max_delta_pct: float = 1.0) -> dict:
    """Cross-check a live price across GENUINELY INDEPENDENT sources.

    Leg A: Finviz Elite real-time quote (paid, unlimited).
    Leg B: Robinhood broker last price — a feed that touches neither Finviz
       nor FMP, so an AGREE between A and B is real corroboration, not a
       source agreeing with itself.

    History (the bug this fixes): before 2026-06-14 the two legs were Finviz
    real-time and "FMP" EOD — but fmp_historical_prices is Finviz-PRIMARY, so
    BOTH legs were Finviz. "AGREE" meant "Finviz agrees with Finviz" (trivially
    true), a false confidence that on 2026-06-13 let the contradiction oracle
    try to "correct" a correct, broker-confirmed MU quote. The broker is now
    the independent leg; FMP-direct is a last-ditch filler only when one of the
    two primary legs is missing.

    Returns:
      {
        "ticker": str,
        "finviz_price": float | None,
        "broker_price": float | None,
        "fmp_price": float | None,        # only populated if used as filler
        "delta_pct": float | None,
        "agreed_price": float | None,     # mid if AGREE / lone source, None if DISAGREE
        "verdict": "AGREE" | "DISAGREE" | "ONE_SOURCE_ONLY" | "NO_DATA",
        "source_a": str | None, "source_b": str | None,
        "stale_source": str | None,
      }
    """
    t = ticker.upper().lstrip("$").strip()
    out: dict = {
        "ticker": t,
        "finviz_price": None,
        "broker_price": None,
        "fmp_price": None,
        "delta_pct": None,
        "agreed_price": None,
        "verdict": "NO_DATA",
        "source_a": None,
        "source_b": None,
        "stale_source": None,
        "stale": False,            # True if the only price we could get is stale
        "finviz_stale": False,
    }
    # Leg A — Finviz real-time. QC31 marks a 429-FALLBACK quote stale=True; a
    # stale cached quote is NOT a trusted "current" leg (2026-06-15 fix) -- drop
    # it from reconciliation so it never blends into the AGREE mid, but keep the
    # value as a FLAGGED last-ditch fallback if every fresh source is down.
    fv_p: float | None = None
    fv_stale = False
    try:
        q = finviz_quote(t)
        if isinstance(q, dict) and "_error" not in q:
            fv_stale = bool(q.get("stale"))
            raw = q.get("Price", "")
            if raw:
                try:
                    fv_p = _finite_pos(str(raw).replace(",", "").replace("$", ""))
                except Exception:
                    fv_p = None
    except Exception:
        pass
    out["finviz_price"] = fv_p
    out["finviz_stale"] = fv_stale
    # Leg B — broker, the truly independent source (finite-positive guarded)
    bk_p = _finite_pos(_broker_price(t))
    out["broker_price"] = bk_p

    leg_a = (fv_p, "finviz") if (fv_p and not fv_stale) else None
    leg_b = (bk_p, "broker") if bk_p else None
    # Fewer than two independent legs? Pull FMP-direct as a filler.
    if not (leg_a and leg_b):
        fmp_p = _finite_pos(_fmp_eod_price(t))
        out["fmp_price"] = fmp_p
        if fmp_p:
            if leg_a is None:
                leg_a = (fmp_p, "fmp")
            elif leg_b is None:
                leg_b = (fmp_p, "fmp")

    if leg_a is None and leg_b is None:
        # No FRESH source survived. If a stale Finviz quote is all we have, return
        # it -- but FLAG it stale so no caller treats it as a current price.
        if fv_p and fv_stale:
            out["verdict"] = "ONE_SOURCE_ONLY"
            out["agreed_price"] = round(fv_p, 2)
            out["source_a"] = "finviz_stale"
            out["stale"] = True
        return out
    if leg_a is None or leg_b is None:
        only = leg_a or leg_b
        out["verdict"] = "ONE_SOURCE_ONLY"
        out["agreed_price"] = round(only[0], 2)
        out["source_a"] = only[1]
        return out

    a_px, a_src = leg_a
    b_px, b_src = leg_b
    out["source_a"], out["source_b"] = a_src, b_src
    delta = ((a_px / b_px) - 1) * 100 if b_px else None
    out["delta_pct"] = round(delta, 2) if delta is not None else None
    if delta is not None and abs(delta) <= max_delta_pct:
        out["verdict"] = "AGREE"
        out["agreed_price"] = round((a_px + b_px) / 2, 2)
    else:
        out["verdict"] = "DISAGREE"
        # The broker is the executable real-time truth; if present, the OTHER
        # leg is the suspect. Finviz-vs-FMP: FMP EOD is usually the older one.
        if "broker" in (a_src, b_src):
            out["stale_source"] = a_src if a_src != "broker" else b_src
        else:
            out["stale_source"] = "fmp"
    return out


def live_price(ticker: str) -> tuple[float | None, str | None]:
    """Phase 2A.43.1 — single robust live-price cascade for the
    margin-of-safety leg. Delegates to reconcile_price, which cross-checks
    Finviz real-time against the INDEPENDENT broker leg (robin_stocks) and
    falls back to FMP-direct — so one feed outage (Finviz 429, FMP tier-block)
    no longer nulls every downstream valuation number, and the broker rescues
    the 'both paid feeds down' case that nulled SPGI on 2026-06-13. Only
    returns (None, None) when EVERY source is down.

    Order of preference: agreed mid (sources corroborate) > lone surviving
    source > broker executable price (on disagreement) > Finviz.

    Returns (price, source_note) or (None, None). DCF fair value is
    deliberately NOT a fallback here — using a model output as the 'current
    price' it's measured against is circular.
    """
    t = (ticker or "").upper().lstrip("$").strip()
    if not t:
        return None, None
    # reconcile_price already cross-checks Finviz against the independent
    # broker leg (and FMP-direct as filler), so it does the broker call once.
    try:
        rc = reconcile_price(t)
        if isinstance(rc, dict):
            if rc.get("agreed_price"):
                # Surface staleness in the source note so no caller treats a
                # 429-fallback stale quote as a current price (2026-06-15).
                note = f"reconcile:{rc.get('verdict', '?')}"
                if rc.get("stale"):
                    note += ":STALE"
                return float(rc["agreed_price"]), note
            # DISAGREE (no mid) — prefer the broker's executable real-time price,
            # then a FRESH Finviz quote (never a stale one as if current).
            if rc.get("broker_price"):
                return float(rc["broker_price"]), "robinhood"
            if rc.get("finviz_price") and not rc.get("finviz_stale"):
                return float(rc["finviz_price"]), "finviz"
    except Exception:
        pass
    return None, None


def _parse_finviz_pct(value: str) -> float | None:
    """Convert a Finviz percent string like '27.80%' or '-3.40%' to a float
    in percentage units (27.8, -3.4). Returns None on empty/'-' values."""
    if not value:
        return None
    v = value.strip().rstrip("%").replace(",", "")
    if not v or v == "-":
        return None
    try:
        return float(v)
    except Exception:
        return None


# ════════════════════════════════════════════════════════════════
# Diagnostics
# ════════════════════════════════════════════════════════════════

def cache_stats() -> dict:
    """Return current cache state for telemetry / health probe."""
    return {
        "fmp_cache_entries": len(_fmp_cache),
        "fmp_endpoint_cooldowns_active": {
            ep: max(0, int(ts - time.time()))
            for ep, ts in _FMP_ENDPOINT_COOLDOWN.items()
            if ts > time.time()
        },
        "fmp_plan_blocked_endpoints": sorted(_FMP_PLAN_BLOCKED),
        "fmp_ticker_blocked_count": len(_FMP_TICKER_BLOCKED),
        "finviz_cache_entries": len(_finviz_cache),
        "fmp_api_key_present": bool(FMP_API_KEY),
        "finviz_auth_token_present": bool(FINVIZ_AUTH_TOKEN),
        "fred_api_key_present": bool(FRED_API_KEY),
    }


def clear_cache() -> dict:
    """Wipe the cache + cooldown + plan-block state. Returns counts cleared."""
    n_cache = len(_fmp_cache)
    n_cd = len(_FMP_ENDPOINT_COOLDOWN)
    n_pb = len(_FMP_PLAN_BLOCKED)
    n_tb = len(_FMP_TICKER_BLOCKED)
    n_fv = len(_finviz_cache)
    _fmp_cache.clear()
    _FMP_ENDPOINT_COOLDOWN.clear()
    _FMP_PLAN_BLOCKED.clear()
    _FMP_TICKER_BLOCKED.clear()
    _finviz_cache.clear()
    _log(f"[FMP] cache cleared (fmp_entries={n_cache}, cooldowns={n_cd}, "
         f"plan_blocks={n_pb}, ticker_blocks={n_tb}, finviz_entries={n_fv})")
    return {
        "ok": True,
        "cleared": {
            "cache_entries": n_cache,
            "cooldowns": n_cd,
            "plan_blocks": n_pb,
            "ticker_blocks": n_tb,
        },
    }


def health_check() -> dict:
    """Sanity probe — returns {ok, fmp_key, finviz_key, fred_key, msft_probe}.
    Performs a single fmp_profile("MSFT") to verify the wire is live.
    Used by Iron Mind's /health slash command."""
    out: dict = {
        "ok": True,
        "fmp_key": bool(FMP_API_KEY),
        "finviz_key": bool(FINVIZ_AUTH_TOKEN),
        "fred_key": bool(FRED_API_KEY),
        "fmp_msft_probe": None,
    }
    if not FMP_API_KEY:
        out["ok"] = False
        out["fmp_msft_probe"] = "skipped — no FMP_API_KEY"
        return out
    probe = fmp_profile("MSFT")
    if isinstance(probe, dict) and "_error" in probe:
        out["ok"] = False
        out["fmp_msft_probe"] = f"FAIL: {probe['_error']}"
    else:
        out["fmp_msft_probe"] = (f"OK — {probe.get('companyName','?')} "
                                  f"(sector={probe.get('sector','?')})")
    return out


# ════════════════════════════════════════════════════════════════
# Iron Mind tool registry surface
# ════════════════════════════════════════════════════════════════

FINANCE_TOOL_IMPLS: dict[str, Callable] = {
    "fmp_capital_allocation": fmp_capital_allocation,
    "fmp_historical_prices": fmp_historical_prices,
    "fmp_profile": fmp_profile,
    "fmp_key_metrics_ttm": fmp_key_metrics_ttm,
    "finviz_quote": finviz_quote,
    "finviz_screen_universe": finviz_screen_universe,
    "finviz_summary": finviz_summary,
    "reconcile_price": reconcile_price,
    "finance_cache_stats": cache_stats,
    "finance_clear_cache": clear_cache,
    "finance_health_check": health_check,
}

FINANCE_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "fmp_capital_allocation",
        "description": (
            "Pull 5-year capital allocation history for a ticker from FMP: "
            "year-by-year ROIC, FCF margin, buybacks, dividends, M&A, "
            "shareholder yield, R&D intensity, tangible ROIC ex-goodwill, "
            "FCF per share. Used as the primary input to Iron Mind's "
            "Quality Compounder Engine scoring."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Stock ticker, e.g. MSFT"},
                "years": {"type": "integer", "description": "Years to return (default 5)"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "fmp_historical_prices",
        "description": "Daily OHLCV bars for a ticker (newest first).",
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "days": {"type": "integer", "description": "Default 90"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "fmp_profile",
        "description": ("Company profile — name, sector, industry, country, "
                         "CEO, IPO date, market cap."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "fmp_key_metrics_ttm",
        "description": ("Trailing-twelve-month key metrics: ROIC TTM, FCF "
                         "yield TTM, P/FCF TTM, EV/EBITDA TTM."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "reconcile_price",
        "description": (
            "Cross-check a ticker's live price across GENUINELY INDEPENDENT "
            "sources: Finviz Elite real-time vs the Robinhood broker last price "
            "(FMP-direct as filler). Returns verdict (AGREE/DISAGREE/"
            "ONE_SOURCE_ONLY/NO_DATA), the agreed mid, each source's value, and "
            "which source looks stale. USE THIS to VERIFY a price before relying "
            "on it -- never assert or 'correct' a price from memory; if a quote "
            "looks wrong, reconcile it. AGREE here is real corroboration, not a "
            "feed agreeing with itself."),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "max_delta_pct": {"type": "number",
                                   "description": "Agreement tolerance %, default 1.0"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "finviz_quote",
        "description": ("Real-time fundamental snapshot for a ticker via "
                         "Finviz Elite (P/E, ROIC, margins, growth, "
                         "ownership, balance sheet — 70+ fields)."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "finviz_screen_universe",
        "description": (
            "Universe screener — return up to N tickers matching structured "
            "quality/growth/valuation/balance-sheet filters. Used by the "
            "Quality Compounder Engine for weekly candidate selection. "
            "Common filters: roic_min, gross_margin_min, debt_eq_max, "
            "market_cap_min, sales_growth_5y_past_min, pe_max."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "filters": {"type": "object",
                              "description": "Filter dict, see _FINVIZ_FILTER_MAP keys"},
                "max_results": {"type": "integer",
                                  "description": "Cap on returned tickers (default 100)"},
            },
            "required": ["filters"],
        },
    },
    {
        "name": "finviz_summary",
        "description": "Compact plain-text fundamentals summary for prompt injection.",
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "finance_cache_stats",
        "description": ("Diagnostics: FMP cache size, active cooldowns, "
                         "plan-blocked endpoint+ticker pairs, .env keys present."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "finance_clear_cache",
        "description": ("Wipe FMP cache + cooldown + plan-block state. "
                         "Use after FMP plan upgrade or to force-refresh."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "finance_health_check",
        "description": ("Probe FMP wire — checks API keys present and runs "
                         "a single MSFT profile fetch to verify connectivity."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]

__all__ = [
    "configure",
    "fmp_capital_allocation",
    "fmp_historical_prices",
    "fmp_profile",
    "fmp_key_metrics_ttm",
    "finviz_quote",
    "finviz_historical_prices",  # Phase 2A.38 — Finviz Elite primary
    "finviz_key_metrics_ttm",  # Phase 2A.29.16 — Finviz Elite primary
    "finviz_sector",            # Phase 2A.29.16 — Finviz Elite primary
    "finviz_screen_universe",
    "finviz_summary",
    "_parse_finviz_pct",
    "cache_stats",
    "clear_cache",
    "health_check",
    "FINANCE_TOOL_IMPLS",
    "FINANCE_TOOL_SCHEMAS",
    "FMP_API_KEY",
    "FINVIZ_AUTH_TOKEN",
    "FRED_API_KEY",
]
