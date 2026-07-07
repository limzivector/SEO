"""
iron_mind_screener.py — Phase 2A.25

Screener for S&P 500 + the Pantheon watchlist (data/watchlist.json).

yfinance is intentionally NOT a dependency. The screener uses Iron Mind's
existing grounded web search (iron_mind_gemini_tools.web_search_grounded) to
gather quote-grade fundamentals on demand. Results are best-effort: missing
or stale data flags the candidate 'incomplete_data' rather than crashing.

Public surface
==============
  load_watchlist()                     -> list[dict]
  load_edge_threshold_config()         -> dict
  screen_ticker(ticker, *, web_search_fn=None) -> dict
  run_weekly_screen(*, max=20, web_search_fn=None,
                    universe="watchlist|sp500|both") -> dict
  SCHEDULER_TASK                       -> {name, prompt, trigger, window_note}

Schedule: Sunday 19:00 PT (compounder weekly review window).

Output shape (run_weekly_screen):
  {
    ok: bool, ts: iso, universe: "watchlist|sp500|both",
    n_candidates: int,
    pass_count: int,
    candidates: [
      {
        ticker, framework, thesis,
        ratios: {fcf_yield: ..., earnings_yield: ..., roic: ..., ...},
        ratio_pass_count: int,
        ratio_total: int,
        compounder_score: 0-100,
        pantheon_tags: [...],
        verdict: "pass|study|skip",
        notes: str,
      }, ...
    ],
    summary: str,
  }
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

import iron_mind_compounder_principles as CP

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

WATCHLIST_F = os.path.join(DATA_DIR, "watchlist.json")
EDGE_THRESHOLD_F = os.path.join(DATA_DIR, "edge_threshold_config.json")
SCREENER_HISTORY_F = os.path.join(DATA_DIR, "screener_history.jsonl")

# Compact S&P 500 leadership set used as the default "sp500" universe when
# no external roster is available. This is intentionally curated, not the
# full 500 — Iron Mind does not have a survivorship-bias-free roster on
# disk and pulling it via web_search every cycle would be wasteful. Edits
# to this list are fair game during weekly review.
SP500_LEADERSHIP_DEFAULT = (
    "AAPL", "MSFT", "GOOGL", "GOOG", "AMZN", "META", "NVDA", "BRK.B",
    "LLY", "AVGO", "JPM", "V", "MA", "WMT", "XOM", "UNH", "PG", "JNJ",
    "HD", "ORCL", "ABBV", "BAC", "COST", "KO", "PEP", "MRK", "CRM",
    "ADBE", "CVX", "AMD", "TMO", "ACN", "MCD", "ABT", "CSCO", "LIN",
    "WFC", "DIS", "DHR", "VZ", "TXN", "INTU", "NEE", "PM", "AMGN",
    "IBM", "QCOM", "NOW", "BX", "GE", "CAT", "ISRG", "BKNG", "AXP",
    "GS", "PFE", "AMAT", "RTX", "BLK", "MDT", "LMT", "T", "PLD",
    "SYK", "NKE", "TJX", "C", "MMC", "LRCX", "ELV", "VRTX", "DE",
    "MS", "REGN", "ETN", "ADI", "MO", "SBUX", "BSX", "PGR", "CB",
    "MDLZ", "FI", "SHW", "CI", "AMT", "BMY", "TMUS", "ZTS", "PANW",
    "DUK", "SO", "GILD", "ANET", "EOG", "PYPL", "MELI", "BX", "KLAC",
    "CME", "COP", "WM", "INTC",
)


_log: Callable[[str], None] = print
_web_search_fn: Callable[[str, int], dict] | None = None


def configure(*, log_fn: Callable | None = None,
              web_search_fn: Callable | None = None) -> dict:
    """Wire host hooks. web_search_fn signature: (query, max_results) -> dict
    with at minimum {'answer': str, 'sources': [...]}.  Falls back to
    iron_mind_gemini_tools.web_search_grounded if not provided."""
    global _log, _web_search_fn
    if log_fn:
        _log = log_fn
    if web_search_fn:
        _web_search_fn = web_search_fn
    return {"ok": True}


def _now_pt() -> datetime:
    return datetime.now(PACIFIC)


# ════════════════════════════════════════════════════════════════
# I/O — watchlist + edge threshold config
# ════════════════════════════════════════════════════════════════

def load_watchlist() -> list[dict]:
    """Return the watchlist list[dict]. Empty list if absent/corrupt."""
    if not os.path.isfile(WATCHLIST_F):
        return []
    try:
        with open(WATCHLIST_F, "r", encoding="utf-8") as f:
            doc = json.load(f) or {}
        wl = doc.get("watchlist")
        if isinstance(wl, list):
            return [w for w in wl if isinstance(w, dict)]
    except Exception as e:
        _log(f"[SCREENER] load_watchlist failed: {e}")
    return []


def load_edge_threshold_config() -> dict:
    """Return the edge threshold config dict (criteria + meta). Empty dict
    if file is absent."""
    if not os.path.isfile(EDGE_THRESHOLD_F):
        return {}
    try:
        with open(EDGE_THRESHOLD_F, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception as e:
        _log(f"[SCREENER] load_edge_threshold_config failed: {e}")
        return {}


def _append_jsonl(path: str, record: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        _log(f"[SCREENER] append {path} failed: {e}")


# ════════════════════════════════════════════════════════════════
# Web search backend — defaults to web_search_grounded
# ════════════════════════════════════════════════════════════════

def _default_web_search(query: str, max_results: int = 5) -> dict:
    """Best-effort default. Uses iron_mind_gemini_tools.web_search_grounded
    when available. Returns {ok, answer, sources} with empty fields on
    any failure (the screener treats missing data as 'incomplete')."""
    try:
        import iron_mind_gemini_tools as GT
        return GT.web_search_grounded(query, max_results=max_results)
    except Exception as e:
        return {"ok": False, "error": str(e), "answer": "", "sources": []}


def _do_web_search(query: str, max_results: int = 5) -> dict:
    if _web_search_fn is not None:
        try:
            return _web_search_fn(query, max_results)
        except TypeError:
            try:
                return _web_search_fn(query)
            except Exception as e:
                return {"ok": False, "error": str(e), "answer": "", "sources": []}
        except Exception as e:
            return {"ok": False, "error": str(e), "answer": "", "sources": []}
    return _default_web_search(query, max_results)


# ════════════════════════════════════════════════════════════════
# Ratio parsing — pull a numeric value out of a grounded answer
# ════════════════════════════════════════════════════════════════

_PCT_RE  = re.compile(r"(-?\d+(?:\.\d+)?)\s*%")
_NUM_RE  = re.compile(r"(-?\d+(?:\.\d+)?)")


def _extract_pct(text: str) -> float | None:
    """Pull the FIRST percentage-looking number from `text`. Returns the
    raw percent (e.g. 12.5 not 0.125). None when no match."""
    if not text:
        return None
    m = _PCT_RE.search(text)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _extract_first_number(text: str) -> float | None:
    if not text:
        return None
    m = _NUM_RE.search(text)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def _ratio_query(ratio_name: str, ticker: str) -> str:
    """Compose a tight, citation-friendly query for the grounded web search."""
    canon = {
        "fcf_yield":        f"{ticker} latest trailing-12-month free cash flow yield (FCF / market cap) as percent",
        "earnings_yield":   f"{ticker} latest EBIT-to-enterprise-value earnings yield as percent",
        "roic":             f"{ticker} latest return on invested capital (ROIC) percent trailing 12 months",
        "debt_to_ebitda":   f"{ticker} net-debt-to-EBITDA ratio latest reported",
        "peg_ratio":        f"{ticker} PEG ratio latest forward estimate",
        "interest_coverage":f"{ticker} interest coverage ratio (EBIT / interest expense) latest",
        "gross_margin":     f"{ticker} latest trailing-12-month gross margin percent",
        "share_count_delta_5y": f"{ticker} change in shares outstanding over last 5 years percent (negative = buybacks)",
        "free_cash_flow_growth_5y": f"{ticker} 5-year free cash flow CAGR percent",
        "margin_of_safety": f"{ticker} current price vs analyst average fair value / intrinsic value estimate percent discount",
    }
    return canon.get(ratio_name,
                     f"{ticker} {ratio_name} latest financial metric")


def _normalize_ratio_value(ratio_name: str, raw_value: float | None) -> float | None:
    """Map ratio-specific units onto the threshold's expected units."""
    if raw_value is None:
        return None
    # Ratios stored as decimals where the threshold is also a decimal:
    decimal_ratios = {"fcf_yield", "earnings_yield", "roic", "gross_margin",
                      "free_cash_flow_growth_5y", "margin_of_safety"}
    if ratio_name in decimal_ratios:
        # If number came back as a percent (e.g. 12.5), convert to 0.125
        if abs(raw_value) > 1.0:
            return raw_value / 100.0
        return raw_value
    if ratio_name == "share_count_delta_5y":
        # Threshold is "shares now / shares 5y ago <= 1.00".
        # The grounded answer typically reports % change; convert.
        if abs(raw_value) > 50:  # nonsense; clip
            return None
        return 1.0 + (raw_value / 100.0)
    # peg_ratio, debt_to_ebitda, interest_coverage already in their native units
    return raw_value


def _ratio_pass(ratio_def: dict, value: float | None) -> bool | None:
    """Return True if `value` clears the threshold per the direction.
    None when value is missing (treated as 'unknown' — does not pass)."""
    if value is None:
        return None
    threshold = ratio_def["threshold"]
    direction = ratio_def["direction"]
    if direction == ">=":
        return value >= threshold
    if direction == "<=":
        return value <= threshold
    return None


# ════════════════════════════════════════════════════════════════
# Single-ticker screening
# ════════════════════════════════════════════════════════════════

def screen_ticker(ticker: str, *,
                  framework: str = "",
                  thesis: str = "",
                  web_search_fn: Callable | None = None) -> dict:
    """Pull every Ratio Toolkit value for `ticker` via grounded web search,
    score it against compounder thresholds, and return a verdict dict.

    Best-effort — missing ratios are flagged 'incomplete' and the
    compounder_score is computed against the ratios we DID get.
    """
    ticker = (ticker or "").upper().strip()
    if not ticker:
        return {"ok": False, "error": "ticker required"}

    saved_fn = _web_search_fn
    try:
        if web_search_fn is not None:
            configure(web_search_fn=web_search_fn)
        ratios_out: dict[str, dict] = {}
        ratio_pass_count = 0
        ratio_total = 0
        for r in CP.RATIO_TOOLKIT:
            name = r["name"]
            q = _ratio_query(name, ticker)
            resp = _do_web_search(q, max_results=3)
            answer = (resp.get("answer") or "")[:1200]
            if name in {"fcf_yield", "earnings_yield", "roic", "gross_margin",
                        "free_cash_flow_growth_5y", "margin_of_safety",
                        "share_count_delta_5y"}:
                raw = _extract_pct(answer)
                # Fallback: a bare number when the grounded answer dropped %
                if raw is None:
                    raw = _extract_first_number(answer)
            else:
                raw = _extract_first_number(answer)
            value = _normalize_ratio_value(name, raw)
            verdict = _ratio_pass(r, value)
            ratios_out[name] = {
                "raw_value": raw,
                "value": value,
                "threshold": r["threshold"],
                "direction": r["direction"],
                "frame": r["frame"],
                "pass": verdict,
                "answer_excerpt": answer[:240],
            }
            if verdict is not None:
                ratio_total += 1
                if verdict:
                    ratio_pass_count += 1
        compounder_score = (
            int(round(100 * ratio_pass_count / ratio_total))
            if ratio_total > 0 else 0
        )
        if compounder_score >= 70 and ratio_total >= 6:
            verdict = "pass"
        elif compounder_score >= 50 and ratio_total >= 4:
            verdict = "study"
        else:
            verdict = "skip"
        pantheon_tags = (
            [framework] if framework else []
        ) + sorted({r["frame"] for r in CP.RATIO_TOOLKIT
                     if ratios_out.get(r["name"], {}).get("pass") is True})
        # Dedupe while preserving order.
        seen = set()
        pantheon_tags = [t for t in pantheon_tags
                         if t and not (t in seen or seen.add(t))]
        out = {
            "ok": True,
            "ticker": ticker,
            "framework": framework,
            "thesis": (thesis or "")[:300],
            "ratios": ratios_out,
            "ratio_pass_count": ratio_pass_count,
            "ratio_total": ratio_total,
            "compounder_score": compounder_score,
            "pantheon_tags": pantheon_tags,
            "verdict": verdict,
            "notes": (
                f"{ratio_pass_count}/{ratio_total} ratios pass; "
                f"score={compounder_score}/100 -> {verdict}"
            ),
            "screened_at": _now_pt().isoformat(timespec="seconds"),
        }
        return out
    finally:
        # Always restore the original web_search_fn pointer.
        configure(web_search_fn=saved_fn or _default_web_search)


# ════════════════════════════════════════════════════════════════
# Weekly screen — entry point used by L4 / scheduler
# ════════════════════════════════════════════════════════════════

def _build_universe(universe: str = "watchlist",
                     extra: list[str] | None = None) -> list[dict]:
    """Return a list of {ticker, framework, thesis} rows for screening."""
    rows: list[dict] = []
    seen: set[str] = set()
    universe = (universe or "watchlist").lower()
    if universe in ("watchlist", "both"):
        for w in load_watchlist():
            t = (w.get("ticker") or "").upper().strip()
            if not t or t in seen:
                continue
            seen.add(t)
            rows.append({
                "ticker": t,
                "framework": w.get("framework", ""),
                "thesis": w.get("thesis", ""),
            })
    if universe in ("sp500", "both"):
        for t in SP500_LEADERSHIP_DEFAULT:
            tu = t.upper()
            if tu in seen:
                continue
            seen.add(tu)
            rows.append({
                "ticker": tu,
                "framework": "sp500_leadership",
                "thesis": "S&P 500 leadership candidate — screen against compounder ratios.",
            })
    for t in (extra or []):
        tu = (t or "").upper().strip()
        if not tu or tu in seen:
            continue
        seen.add(tu)
        rows.append({"ticker": tu, "framework": "manual_add",
                     "thesis": "Manual add to weekly screen."})
    return rows


def run_weekly_screen(*, max_tickers: int = 20,
                      universe: str = "watchlist",
                      extra: list[str] | None = None,
                      web_search_fn: Callable | None = None,
                      append_history: bool = True) -> dict:
    """Run the Sunday 19:00 PT compounder screen.

    Returns an envelope with the candidates list sorted by compounder_score
    desc. Honors max_tickers to keep web-search cost bounded. Appends to
    data/screener_history.jsonl unless append_history=False."""
    rows = _build_universe(universe=universe, extra=extra)
    if max_tickers and max_tickers > 0:
        rows = rows[:max_tickers]

    envelope: dict[str, Any] = {
        "ok": True,
        "ts": _now_pt().isoformat(timespec="seconds"),
        "universe": universe,
        "n_candidates": len(rows),
        "pass_count": 0,
        "study_count": 0,
        "skip_count": 0,
        "candidates": [],
    }
    saved_fn = _web_search_fn
    try:
        if web_search_fn is not None:
            configure(web_search_fn=web_search_fn)
        for row in rows:
            r = screen_ticker(
                row["ticker"],
                framework=row.get("framework", ""),
                thesis=row.get("thesis", ""),
            )
            if not r.get("ok"):
                continue
            envelope["candidates"].append(r)
            v = r.get("verdict")
            if v == "pass":
                envelope["pass_count"] += 1
            elif v == "study":
                envelope["study_count"] += 1
            else:
                envelope["skip_count"] += 1
        envelope["candidates"].sort(
            key=lambda c: c.get("compounder_score", 0), reverse=True
        )
        envelope["summary"] = (
            f"screened {len(envelope['candidates'])} tickers "
            f"({envelope['pass_count']} pass / "
            f"{envelope['study_count']} study / "
            f"{envelope['skip_count']} skip)"
        )
        if append_history:
            _append_jsonl(SCREENER_HISTORY_F, {
                "ts": envelope["ts"],
                "kind": "weekly_screen",
                "universe": envelope["universe"],
                "n_candidates": envelope["n_candidates"],
                "pass_count": envelope["pass_count"],
                "study_count": envelope["study_count"],
                "skip_count": envelope["skip_count"],
                "tickers": [c["ticker"] for c in envelope["candidates"]],
            })
        return envelope
    finally:
        configure(web_search_fn=saved_fn or _default_web_search)


# ════════════════════════════════════════════════════════════════
# Scheduler hook — picked up by iron_mind_l4 / v6
# ════════════════════════════════════════════════════════════════

SCHEDULER_TASK = {
    "name": "compounder_weekly_screen",
    "prompt": (
        "[COMPOUNDER WEEKLY SCREEN — Sunday 19:00 PT]\n\n"
        "Call iron_mind_screener.run_weekly_screen(universe='both', max_tickers=25).\n"
        "Emit a SHORT (<150 words) summary listing the top 5 candidates by "
        "compounder_score, the verdict for each, and the pantheon frame the "
        "ratios cluster around. NO_ACTION if no candidate cleared 'pass'."
    ),
    "trigger": {"type": "weekly", "day_of_week": "sunday", "hour_pt": 19,
                 "minute_pt": 0},
    "window_note": "Compounder weekly review — Sunday 19:00 PT",
}


__all__ = [
    "load_watchlist",
    "load_edge_threshold_config",
    "screen_ticker",
    "run_weekly_screen",
    "configure",
    "SCHEDULER_TASK",
    "SP500_LEADERSHIP_DEFAULT",
]


if __name__ == "__main__":
    # Cheap smoke — verify file I/O + ratio parsing, no live web call.
    wl = load_watchlist()
    cfg = load_edge_threshold_config()
    print(f"watchlist: {len(wl)} tickers, "
          f"edge config criteria: {len(cfg.get('criteria') or {})}")

    def _fake_search(q, max_results=5):
        # Stub: returns plausible answer for every query so the parser path
        # exercises end-to-end.
        return {"ok": True,
                "answer": "approximately 6.5% trailing twelve months",
                "sources": []}
    r = screen_ticker("BRK.B", framework="Buffett",
                      thesis="Permanent capital",
                      web_search_fn=_fake_search)
    print(f"BRK.B verdict={r['verdict']} "
          f"score={r['compounder_score']} "
          f"pass={r['ratio_pass_count']}/{r['ratio_total']}")
