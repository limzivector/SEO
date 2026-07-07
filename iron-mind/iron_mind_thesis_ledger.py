"""
iron_mind_thesis_ledger.py — Phase 2A.63

Persistent, append-only research memory. Every nightly ATE research result
is distilled into a timestamped thesis note keyed by ticker.

The ledger bridges the ATE (autonomous overnight research) with the Advisor
mode (daytime Q&A). When Alex asks about NVDA, the advisor gets the last N
research notes on NVDA automatically — so every overnight deep dive accumulates
into the conversation.

Architecture
============
  data/thesis_ledger.jsonl  — append-only, one JSON object per line:
    {
      "ticker":    "NVDA",
      "date":      "2026-05-20",
      "ts":        "2026-05-20T22:45:01-07:00",
      "summary":   "…",
      "source":    "ate_research" | "manual" | "morning_brief" | …,
      "goal":      "compounder deep dive: NVDA"  (optional)
    }

Public API
==========
  configure(log_fn)
  append_entry(ticker, summary, *, source="manual", goal="")  -> dict
  read_entries(ticker=None, limit=20, days=90)  -> list[dict]
  format_for_prompt(tickers, limit_per_ticker=3)  -> str
  THESIS_TOOL_IMPLS  — wired into TOOLS in iron_mind_v6.py
  THESIS_TOOL_SCHEMAS
"""

from __future__ import annotations

import json
import pathlib
import re
import threading
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

_LEDGER_PATH = pathlib.Path(__file__).parent / "data" / "thesis_ledger.jsonl"
_lock = threading.Lock()
_log: Callable | None = None

# Known tickers from portfolio — used by the ATE auto-extract hook
_PORTFOLIO_TICKERS = {
    "NVDA", "AMZN", "TSM", "AVGO", "GOOGL", "ASML", "META",
    "LLY", "MU", "MSFT", "MELI", "AVUV", "CPRT", "PLTR", "VRT",
    "BTC", "IBIT",
}

# Known tickers we should also recognize in research goals
_WATCHLIST_TICKERS = _PORTFOLIO_TICKERS | {
    "AAPL", "V", "MA", "COST", "NVO", "ADBE", "CRM", "ISRG",
    "INTU", "NOW", "PANW", "ANET", "NFLX", "SHOP", "SNOW",
}


# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────

def configure(log_fn: Callable | None = None) -> None:
    global _log
    _log = log_fn or print


# ─────────────────────────────────────────────────────────────────────────────
# Core write / read
# ─────────────────────────────────────────────────────────────────────────────

def append_entry(
    ticker: str,
    summary: str,
    *,
    source: str = "manual",
    goal: str = "",
) -> dict:
    """Append a thesis note. Returns the entry dict written."""
    ticker  = ticker.upper().strip()
    summary = summary.strip()
    if not ticker or not summary:
        return {"ok": False, "error": "ticker and summary required"}

    now   = datetime.now(PACIFIC)
    entry = {
        "ticker":  ticker,
        "date":    now.strftime("%Y-%m-%d"),
        "ts":      now.isoformat(),
        "summary": summary,
        "source":  source,
    }
    if goal:
        entry["goal"] = goal[:200]

    try:
        _LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            with open(_LEDGER_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        if _log:
            _log(f"[THESIS] appended entry: {ticker} ({source}) — {len(summary)} chars")
        try:
            import iron_mind_memory_graph as GRAPH
            GRAPH.mirror_thesis(ticker, summary, ts=entry["ts"])
        except Exception:
            pass
        return {"ok": True, "entry": entry}
    except Exception as e:
        if _log:
            _log(f"[THESIS] append failed: {e}")
        return {"ok": False, "error": str(e)}


def read_entries(
    ticker: str | None = None,
    limit: int = 20,
    days: int = 90,
) -> list[dict]:
    """Read recent thesis notes. Filter by ticker and/or recency."""
    if not _LEDGER_PATH.exists():
        return []
    cutoff = (datetime.now(PACIFIC) - timedelta(days=days)).strftime("%Y-%m-%d")
    results = []
    try:
        with _lock:
            with open(_LEDGER_PATH, encoding="utf-8") as f:
                lines = f.readlines()
    except Exception as e:
        if _log:
            _log(f"[THESIS] read failed: {e}")
        return []

    # Read in reverse (newest first)
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        # Date filter
        if entry.get("date", "0000-00-00") < cutoff:
            continue
        # Ticker filter
        if ticker and entry.get("ticker", "").upper() != ticker.upper():
            continue
        results.append(entry)
        if len(results) >= limit:
            break

    return results


# ─────────────────────────────────────────────────────────────────────────────
# Prompt injection
# ─────────────────────────────────────────────────────────────────────────────

def format_for_prompt(
    tickers: list[str] | str,
    limit_per_ticker: int = 3,
) -> str:
    """
    Format recent thesis notes for injection into the advisor system prompt.
    Returns empty string if no notes found.
    """
    if isinstance(tickers, str):
        tickers = [tickers]
    tickers = [t.upper().strip() for t in tickers if t.strip()]
    if not tickers:
        return ""

    sections = []
    for ticker in tickers:
        entries = read_entries(ticker=ticker, limit=limit_per_ticker, days=90)
        if not entries:
            continue
        lines = [f"  [{ticker} RESEARCH NOTES]"]
        for e in entries:
            date    = e.get("date", "?")
            summary = e.get("summary", "").strip()
            source  = e.get("source", "")
            lines.append(f"  {date} ({source}): {summary}")
        sections.append("\n".join(lines))

    if not sections:
        return ""
    return "\n\n".join(sections)


# ─────────────────────────────────────────────────────────────────────────────
# ATE auto-extract: pull tickers from goal text
# ─────────────────────────────────────────────────────────────────────────────

def extract_tickers_from_goal(goal: str) -> list[str]:
    """
    Find portfolio/watchlist tickers mentioned in an ATE goal string.
    Used by the ATE completion hook to know which ticker(s) to tag.

    Matches whole-word uppercase sequences of 1-5 letters.
    e.g. "compounder deep dive: NVDA and TSM" -> ["NVDA", "TSM"]
    """
    found = []
    # Pull explicit all-caps words (1-5 chars)
    candidates = re.findall(r"\b[A-Z]{1,5}\b", goal)
    for c in candidates:
        if c in _WATCHLIST_TICKERS:
            found.append(c)
    # Fallback: check if any watchlist ticker appears case-insensitively
    if not found:
        goal_upper = goal.upper()
        for t in sorted(_WATCHLIST_TICKERS):
            if re.search(rf"\b{t}\b", goal_upper):
                found.append(t)
    # Dedupe, preserve order
    seen = set()
    out  = []
    for t in found:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def auto_append_from_ate(task: dict) -> None:
    """
    Called by the ATE _execute() hook after task completion.
    Extracts ticker(s) from goal, condenses result, appends to ledger.
    Non-fatal — never raises.
    """
    try:
        goal   = task.get("goal", "")
        result = task.get("result", "")
        if not goal or not result:
            return

        tickers = extract_tickers_from_goal(goal)
        if not tickers:
            return  # not a ticker-specific research task

        # Condense: first 600 chars of result is enough for a thesis note
        summary = result[:600].strip()
        if not summary:
            return

        for ticker in tickers:
            append_entry(
                ticker=ticker,
                summary=summary,
                source="ate_research",
                goal=goal,
            )
    except Exception as e:
        if _log:
            _log(f"[THESIS] auto_append_from_ate failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Tool implementations (wired into TOOLS in iron_mind_v6.py)
# ─────────────────────────────────────────────────────────────────────────────

def _tool_thesis_note_append(ticker: str, summary: str,
                              source: str = "manual") -> dict:
    """Append a thesis / research note for a ticker."""
    return append_entry(ticker, summary, source=source)


def _tool_thesis_notes_read(ticker: str | None = None,
                             limit: int = 10,
                             days: int = 90) -> dict:
    """Read recent thesis notes. Optionally filter by ticker."""
    entries = read_entries(ticker=ticker, limit=limit, days=days)
    return {"entries": entries, "count": len(entries)}


THESIS_TOOL_IMPLS = {
    "thesis_note_append": _tool_thesis_note_append,
    "thesis_notes_read":  _tool_thesis_notes_read,
}

THESIS_TOOL_SCHEMAS = [
    {
        "name": "thesis_note_append",
        "description": (
            "Append a thesis or research note for a ticker to the persistent "
            "thesis ledger. Use after completing research on any holding."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker":  {"type": "string", "description": "Stock ticker (e.g. NVDA)"},
                "summary": {"type": "string", "description": "Research finding or thesis update (max 600 chars)"},
                "source":  {"type": "string", "description": "Source of the note (e.g. 'manual', 'ate_research', 'morning_brief')", "default": "manual"},
            },
            "required": ["ticker", "summary"],
        },
    },
    {
        "name": "thesis_notes_read",
        "description": (
            "Read recent thesis notes from the ledger. Filter by ticker for "
            "specific holding research history."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string", "description": "Filter by ticker (optional)"},
                "limit":  {"type": "integer", "description": "Max entries to return (default 10)", "default": 10},
                "days":   {"type": "integer", "description": "Look back this many days (default 90)", "default": 90},
            },
            "required": [],
        },
    },
]
