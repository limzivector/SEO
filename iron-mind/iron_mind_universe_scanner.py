"""
iron_mind_universe_scanner.py — Phase 2A.48

Compounder Universe Scanner
============================
Weekly scan of the full compounder universe (watchlist + S&P 500 leadership)
through a strict 8-dimension score. Surfaces the top 5 buys NOT currently in
portfolio. Fires Sunday 7:00 AM PT via SCHEDULER_TASK.

8 Dimensions
============
  1. Revenue Growth      5yr CAGR >= 10%
  2. Gross Margin        >= 40%  (moat proxy)
  3. FCF Margin          >= 15%  (cash generation quality)
  4. ROIC                >= 15%  (capital allocation)
  5. Net Debt/EBITDA     <= 2.0x (balance sheet health)
  6. FCF Growth          5yr CAGR >= 8%
  7. Share Count Trend   <= 0%   (flat or shrinking — shareholder-friendly)
  8. Valuation           FCF yield >= 2.0% (not dangerously overvalued)

Score: each dimension passed = 12.5 pts → max 100.
Verdict: STRONG_BUY >= 75 | BUY >= 50 | STUDY >= 37.5 | SKIP < 37.5

Public API
==========
  configure(finance_module, mr_module, tg_fn, log_fn)
  run_universe_scan() -> dict
  SCHEDULER_TASK  (picked up by iron_mind_v6 boot block)
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC  = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

SCAN_HISTORY_F = os.path.join(DATA_DIR, "universe_scan_history.jsonl")

# ── Universe ──────────────────────────────────────────────────────────────────
CORE_UNIVERSE: tuple[str, ...] = (
    # Mega-cap compounders
    "AAPL", "MSFT", "GOOGL", "AMZN", "META", "NVDA",
    # Payments
    "V", "MA", "PYPL", "FI",
    # Software platforms
    "CRM", "NOW", "ADBE", "INTU", "PANW", "ANET", "CRWD", "SNOW", "DDOG",
    # Healthcare moats
    "UNH", "ISRG", "TMO", "VRTX", "REGN", "IDXX",
    # Consumer compounders
    "COST", "NKE", "SBUX", "MCD", "BKNG",
    # International compounders
    "NVO", "MELI", "SE", "MercadoLibre",
    # Industrials with moats
    "CPRT", "ODFL", "WST", "POOL", "TREX",
    # Financial compounders
    "MA", "V", "BX", "KKR", "AXP",
    # S&P 500 leadership
    "LLY", "AVGO", "WMT", "PG", "JNJ", "HD", "ORCL", "ABBV",
    "KO", "PEP", "MRK", "CVX", "AMD", "ACN", "CSCO", "LIN",
    "TXN", "NEE", "PM", "AMGN", "IBM", "QCOM", "GE", "CAT",
    "LRCX", "ELV", "DE", "ADI", "MDT", "SYK", "TJX", "MMC",
    "ETN", "SHW", "BMY", "ZTS", "CME", "WM", "KLAC", "AMAT",
)

# Deduplicated
UNIVERSE: list[str] = sorted(set(t.upper() for t in CORE_UNIVERSE if t.upper() == t))

# ── 8 Dimension definitions ───────────────────────────────────────────────────
DIMENSIONS = [
    {
        "id":        "revenue_growth_5y",
        "label":     "Revenue Growth 5yr CAGR",
        "threshold": 10.0,       # %
        "direction": ">=",
        "query_tmpl": "{ticker} 5-year revenue CAGR percent annual growth rate",
        "weight":    12.5,
    },
    {
        "id":        "gross_margin",
        "label":     "Gross Margin",
        "threshold": 40.0,       # %
        "direction": ">=",
        "query_tmpl": "{ticker} latest trailing 12 month gross margin percent",
        "weight":    12.5,
    },
    {
        "id":        "fcf_margin",
        "label":     "FCF Margin",
        "threshold": 15.0,       # %
        "direction": ">=",
        "query_tmpl": "{ticker} latest free cash flow margin percent (FCF / revenue)",
        "weight":    12.5,
    },
    {
        "id":        "roic",
        "label":     "ROIC",
        "threshold": 15.0,       # %
        "direction": ">=",
        "query_tmpl": "{ticker} return on invested capital ROIC percent trailing 12 months",
        "weight":    12.5,
    },
    {
        "id":        "net_debt_ebitda",
        "label":     "Net Debt / EBITDA",
        "threshold": 2.0,        # x
        "direction": "<=",
        "query_tmpl": "{ticker} net debt to EBITDA ratio latest",
        "weight":    12.5,
    },
    {
        "id":        "fcf_growth_5y",
        "label":     "FCF Growth 5yr CAGR",
        "threshold": 8.0,        # %
        "direction": ">=",
        "query_tmpl": "{ticker} 5-year free cash flow CAGR percent growth rate",
        "weight":    12.5,
    },
    {
        "id":        "share_count_trend",
        "label":     "Share Count Trend",
        "threshold": 0.0,        # % change — want <= 0 (flat or shrinking)
        "direction": "<=",
        "query_tmpl": "{ticker} shares outstanding percent change 3-5 years (positive = dilution)",
        "weight":    12.5,
    },
    {
        "id":        "fcf_yield",
        "label":     "FCF Yield",
        "threshold": 2.0,        # % — floor to catch extreme overvaluation
        "direction": ">=",
        "query_tmpl": "{ticker} free cash flow yield percent (FCF / market cap)",
        "weight":    12.5,
    },
]

# ── Module-level hooks ────────────────────────────────────────────────────────
_FIN   = None
_MR    = None
_TG    = lambda msg, **_: None
_LOG   = print


def configure(
    finance_module=None,
    mr_module=None,
    tg_fn: Callable | None = None,
    log_fn: Callable | None = None,
) -> None:
    global _FIN, _MR, _TG, _LOG
    if finance_module: _FIN = finance_module
    if mr_module:      _MR  = mr_module
    if tg_fn:          _TG  = tg_fn
    if log_fn:         _LOG = log_fn


# ── Portfolio filtering ───────────────────────────────────────────────────────

def _get_portfolio_tickers() -> set[str]:
    """Return set of tickers currently held in portfolio.json."""
    try:
        import json as _json, pathlib as _pl
        _pf = _pl.Path(__file__).parent / "data" / "portfolio.json"
        if not _pf.exists():
            return set()
        _pdata = _json.loads(_pf.read_text(encoding="utf-8"))
        return {
            (p.get("ticker") or "").upper().strip()
            for p in (_pdata.get("positions") or [])
            if isinstance(h, dict) and h.get("ticker")
        }
    except Exception as e:
        _LOG(f"[SCANNER] could not load portfolio: {e}")
        return set()


# ── Ratio extraction ──────────────────────────────────────────────────────────

_PCT_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")
_NUM_RE = re.compile(r"(-?\d+(?:\.\d+)?)")


def _extract_number(text: str, prefer_pct: bool = True) -> float | None:
    if not text:
        return None
    if prefer_pct:
        m = _PCT_RE.search(text)
        if m:
            try:
                return float(m.group(1))
            except ValueError:
                pass
    m = _NUM_RE.search(text)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _web_search(query: str) -> str:
    """Best-effort web search. Returns the answer string."""
    try:
        if _MR is not None:
            result = _MR.claude_code_consult(
                f"Quick financial data lookup (one sentence, numbers only):\n{query}",
                timeout_sec=30,
            )
            if result and len(str(result).strip()) > 3:
                return str(result).strip()
    except Exception:
        pass
    try:
        import iron_mind_gemini_tools as GT
        r = GT.web_search_grounded(query, max_results=3)
        return r.get("answer", "")
    except Exception:
        return ""


def _try_finviz(ticker: str, dim_id: str) -> float | None:
    """Pull fast data from Finviz when available — avoids web search for
    common dimensions. Returns None if Finviz doesn't have it."""
    if _FIN is None:
        return None
    try:
        fv = _FIN.finviz_quote(ticker)
        if not fv or "_error" in fv:
            return None
        mapping = {
            "gross_margin":    ("Gross Margin", True),
            "roic":            ("ROI",          True),
            "fcf_yield":       ("P/FCF",        False),   # need to invert
            "net_debt_ebitda": ("Debt/Eq",      False),   # proxy
        }
        if dim_id not in mapping:
            return None
        field, is_pct = mapping[dim_id]
        raw = fv.get(field, "")
        val = _extract_number(str(raw), prefer_pct=is_pct)
        if val is None:
            return None
        # P/FCF → FCF yield = 100 / P/FCF
        if dim_id == "fcf_yield" and val > 0:
            return round(100.0 / val, 2)
        if is_pct and abs(val) <= 1.0:
            val = val * 100.0
        return val
    except Exception:
        return None


# ── Single-ticker score ───────────────────────────────────────────────────────

def score_ticker(ticker: str) -> dict:
    """Score one ticker across all 8 dimensions.

    Returns:
      {ticker, score, dimensions: [{id, label, value, passed, threshold, direction}],
       passed_count, data_coverage, verdict}
    """
    ticker  = ticker.upper().strip()
    results = []
    score   = 0.0

    for dim in DIMENSIONS:
        dim_id = dim["id"]

        # Try Finviz first (fast), fall back to web search
        value = _try_finviz(ticker, dim_id)
        if value is None:
            query  = dim["query_tmpl"].replace("{ticker}", ticker)
            answer = _web_search(query)
            value  = _extract_number(answer, prefer_pct=True)

        # Evaluate threshold
        passed = None
        if value is not None:
            if dim["direction"] == ">=":
                passed = value >= dim["threshold"]
            elif dim["direction"] == "<=":
                passed = value <= dim["threshold"]
            if passed:
                score += dim["weight"]

        results.append({
            "id":        dim_id,
            "label":     dim["label"],
            "value":     value,
            "threshold": dim["threshold"],
            "direction": dim["direction"],
            "passed":    passed,
        })

        time.sleep(0.3)   # gentle pacing

    passed_count    = sum(1 for r in results if r["passed"] is True)
    missing_count   = sum(1 for r in results if r["value"]  is None)
    data_coverage   = round((8 - missing_count) / 8 * 100)

    if score >= 75:
        verdict = "STRONG_BUY"
    elif score >= 50:
        verdict = "BUY"
    elif score >= 37.5:
        verdict = "STUDY"
    else:
        verdict = "SKIP"

    return {
        "ticker":       ticker,
        "score":        round(score, 1),
        "dimensions":   results,
        "passed_count": passed_count,
        "data_coverage": data_coverage,
        "verdict":      verdict,
    }


# ── Full universe scan ────────────────────────────────────────────────────────

def run_universe_scan(
    *,
    universe: list[str] | None = None,
    top_n: int = 5,
) -> dict:
    """Scan the full universe, filter out portfolio holdings, return top N buys.

    Returns:
      {ok, ts, scanned, portfolio_excluded, top_buys: [...], all_results: [...]}
    """
    ts = datetime.now(PACIFIC).isoformat(timespec="seconds")
    tickers   = list(universe or UNIVERSE)
    portfolio = _get_portfolio_tickers()

    # Filter: skip tickers already owned — want new buys only
    candidates = [t for t in tickers if t not in portfolio]
    _LOG(f"[SCANNER] universe scan: {len(tickers)} tickers, {len(portfolio)} in portfolio, "
         f"{len(candidates)} to scan")

    all_results: list[dict] = []

    for i, ticker in enumerate(candidates, 1):
        _LOG(f"[SCANNER] scoring {ticker} ({i}/{len(candidates)})...")
        try:
            result = score_ticker(ticker)
            all_results.append(result)
        except Exception as e:
            _LOG(f"[SCANNER] {ticker} error: {e}")
        time.sleep(0.5)

    # Sort: score DESC, then data_coverage DESC as tiebreaker
    all_results.sort(key=lambda r: (r["score"], r["data_coverage"]), reverse=True)
    top_buys = [r for r in all_results if r["verdict"] in ("STRONG_BUY", "BUY")][:top_n]

    # Log to history
    record = {
        "ts": ts,
        "scanned": len(all_results),
        "portfolio_excluded": len(portfolio),
        "top_buys": [{"ticker": r["ticker"], "score": r["score"], "verdict": r["verdict"]}
                     for r in top_buys],
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SCAN_HISTORY_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        pass

    return {
        "ok":                True,
        "ts":                ts,
        "scanned":           len(all_results),
        "portfolio_excluded": len(portfolio),
        "top_buys":          top_buys,
        "all_results":       all_results,
    }


# ── Telegram formatter ────────────────────────────────────────────────────────

def _format_telegram(result: dict) -> str:
    """Format the scan result into a clean Telegram message."""
    ts_str   = result.get("ts", "?")[:10]
    scanned  = result.get("scanned", 0)
    excluded = result.get("portfolio_excluded", 0)
    top_buys = result.get("top_buys", [])

    lines = [
        f"📊 *Compounder Universe Scan — {ts_str}*",
        f"Scanned {scanned} tickers | {excluded} already owned | Top {len(top_buys)} buys surfaced",
        "",
    ]

    if not top_buys:
        lines.append("No tickers cleared BUY threshold this week. Market may be extended.")
    else:
        for i, r in enumerate(top_buys, 1):
            ticker  = r["ticker"]
            score   = r["score"]
            verdict = r["verdict"]
            dims    = r.get("dimensions", [])
            passed  = [d["label"] for d in dims if d.get("passed") is True]
            failed  = [d["label"] for d in dims if d.get("passed") is False]

            verdict_emoji = "🟢" if verdict == "STRONG_BUY" else "🔵"
            lines.append(f"{verdict_emoji} *{i}. {ticker}* — {score}/100 ({verdict})")
            if passed:
                lines.append(f"   ✓ {' | '.join(passed[:4])}")
            if failed:
                lines.append(f"   ✗ {' | '.join(failed[:2])}")
            lines.append("")

    lines.append(f"Next scan: Sunday 7:00 AM PT")
    return "\n".join(lines)


# ── Scheduler entry point ─────────────────────────────────────────────────────

def run_weekly_scan() -> dict:
    """Called by SCHEDULER_TASK every Sunday 7:00 AM PT."""
    _LOG("[SCANNER] weekly universe scan starting...")
    try:
        result = run_universe_scan(top_n=5)
        msg    = _format_telegram(result)
        _TG(msg, tag="operator_question_answer")
        _LOG(f"[SCANNER] scan complete — {len(result['top_buys'])} buys surfaced, "
             f"message sent to Telegram")
        return result
    except Exception as e:
        _LOG(f"[SCANNER] weekly scan failed: {e}")
        _TG(f"⚠️ Universe scan failed: {e}", tag="operator_question_answer")
        return {"ok": False, "error": str(e)}


# ── Scheduler task definition — picked up by iron_mind_v6 boot block ──────────
SCHEDULER_TASK = {
    "name":   "compounder_universe_scan",
    "prompt": (
        "[COMPOUNDER UNIVERSE SCAN — Sunday 7:00 AM PT]\n\n"
        "Call iron_mind_universe_scanner.run_weekly_scan().\n"
        "It will score all tickers, filter out portfolio holdings, "
        "surface the top 5 buys, and send one Telegram message.\n"
        "NO_ACTION if run_weekly_scan already fired within the last 12 hours."
    ),
    "trigger": {"type": "weekly", "day_of_week": "sunday", "hour_pt": 7, "minute_pt": 0},
    "window_note": "Compounder universe scan — Sunday 7:00 AM PT",
}
