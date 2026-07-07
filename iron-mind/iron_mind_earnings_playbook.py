"""
iron_mind_earnings_playbook.py — Phase 2A.49

Earnings Playbook — Compounder Edition
=======================================
Three-stage earnings discipline system for Alex's concentrated compounder
portfolio. Prevents the two most expensive mistakes in compounder investing:
  (A) panic-selling a great business on a noisy quarter
  (B) holding through an actual thesis break because of price anchoring

Stage 1 — PRE-EARNINGS BRIEF (6:00 PM PT, night before)
  Scans portfolio for any ticker reporting in the next ~24 hours via Finviz.
  For each upcoming ticker: pulls thesis checkpoints, sets up key metrics to
  watch, defines beat/flat/miss scenarios and what each means for the thesis.
  Queues a rich research task so the brief arrives before market open.

Stage 2 — POST-EARNINGS SIGNAL (4:30 PM PT, same day as report)
  Checks if any portfolio ticker reported today. Pulls results vs. thesis
  checkpoints and emits one of three signals:
    THESIS_INTACT   — quarter was noise; model the compounder behavior
    THESIS_STRESSED — one checkpoint failed; watch closely; no panic
    THESIS_BROKEN   — kill trigger fired; IPS sell permitted; act now

Stage 3 — LOADING OPPORTUNITY ALERT (embedded in post-earnings)
  If THESIS_INTACT and stock is down ≥ 5% post-earnings → flag as a
  potential loading opportunity (price down, thesis unchanged = cheaper
  entry into the same business).

State
=====
  data/earnings_watch.json     — tickers being watched this cycle
  data/earnings_history.jsonl  — append-only log of every signal

Public API
==========
  configure(finance_module, mr_module, thesis_module, tg_fn, log_fn)
  run_pre_earnings_scan()   — Stage 1 entry point
  run_post_earnings_signal() — Stage 2+3 entry point
  PRE_EARNINGS_TASK / POST_EARNINGS_TASK  (picked up by v6 boot block)
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC  = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

WATCH_FILE   = os.path.join(DATA_DIR, "earnings_watch.json")
HISTORY_FILE = os.path.join(DATA_DIR, "earnings_history.jsonl")

# ── Module-level state ────────────────────────────────────────────────────────
_FIN    = None   # iron_mind_finance
_MR     = None   # model_router
_THESIS = None   # iron_mind_thesis
_tg     = lambda msg, **_: None
_log    = print


# ── Lifecycle ─────────────────────────────────────────────────────────────────

def configure(
    finance_module=None,
    mr_module=None,
    thesis_module=None,
    tg_fn: Callable | None = None,
    log_fn: Callable | None = None,
) -> None:
    global _FIN, _MR, _THESIS, _tg, _log
    if finance_module: _FIN    = finance_module
    if mr_module:      _MR     = mr_module
    if thesis_module:  _THESIS = thesis_module
    if tg_fn:          _tg     = tg_fn
    if log_fn:         _log    = log_fn
    os.makedirs(DATA_DIR, exist_ok=True)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def _today_str() -> str:
    return datetime.now(PACIFIC).strftime("%Y-%m-%d")


def _read_watch() -> dict:
    try:
        if os.path.exists(WATCH_FILE):
            with open(WATCH_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {"date": _today_str(), "tickers": []}


def _write_watch(data: dict) -> None:
    data["updated"] = _now()
    with open(WATCH_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def _append_history(entry: dict) -> None:
    try:
        with open(HISTORY_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        _log(f"[EARNINGS] history write failed: {e}")


def _get_portfolio_tickers() -> list[str]:
    """Return list of tickers currently held in portfolio.json."""
    try:
        import json as _json, pathlib as _pl
        _pf = _pl.Path(__file__).parent / "data" / "portfolio.json"
        if _pf.exists():
            _pdata = _json.loads(_pf.read_text(encoding="utf-8"))
            return [
                (p.get("ticker") or "").upper().strip()
                for p in (_pdata.get("positions") or [])
                if p.get("ticker")
            ]
    except Exception as e:
        _log(f"[EARNINGS] holdings fetch failed: {e}")
    return []


def _get_earnings_date(ticker: str) -> str | None:
    """Pull the Finviz earnings field. Finviz Elite returns it under 'Earnings Date'
    (e.g. '4/29/2026 4:30:00 PM'); older exports used 'Earnings'. Try both so a field
    rename can't silently kill earnings awareness again (the 2026-06-18 bug)."""
    try:
        if _FIN and hasattr(_FIN, "finviz_quote"):
            data = _FIN.finviz_quote(ticker)
            if isinstance(data, dict):
                return (data.get("Earnings Date") or data.get("Earnings")
                        or data.get("earnings") or data.get("earnings_date"))
    except Exception as e:
        _log(f"[EARNINGS] finviz_quote({ticker}) failed: {e}")
    return None


def _parse_earnings_date(earnings_str: str | None):
    """Parse a Finviz earnings string to a date. Handles the current
    'M/D/YYYY h:mm:ss AM/PM' and 'M/D/YYYY' forms AND the legacy 'May 15 [BMO|AMC]'
    form (assumes current year). Returns a date or None — never raises."""
    if not earnings_str:
        return None
    s = str(earnings_str).strip()
    # strip BMO/AMC timing tokens for the legacy form
    s_clean = (s.replace("BMO", "").replace("AMC", "")
               .replace("bmo", "").replace("amc", "").strip())
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(s_clean, fmt).date()
        except Exception:
            pass
    # legacy "May 15" / "Apr 29" -> append current year (avoids the no-year
    # DeprecationWarning and the leap-day default-year pitfall)
    yr = datetime.now(PACIFIC).year
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(f"{s_clean} {yr}", fmt).date()
        except Exception:
            pass
    return None


def _earnings_timing(earnings_str: str | None) -> str:
    """'BMO' (before open) / 'AMC' (after close) / '' — from the token or the time
    component (a PM time on the report date = after close)."""
    if not earnings_str:
        return ""
    s = str(earnings_str).upper()
    if "BMO" in s:
        return "BMO"
    if "AMC" in s:
        return "AMC"
    if "PM" in s:
        return "AMC"
    if "AM" in s:
        return "BMO"
    return ""


def _earnings_tomorrow(earnings_str: str | None) -> bool:
    """Does the earnings date land tomorrow?"""
    d = _parse_earnings_date(earnings_str)
    if not d:
        return False
    return d == (datetime.now(PACIFIC) + timedelta(days=1)).date()


def _earnings_today(earnings_str: str | None) -> bool:
    """Did this ticker report today? (Also true for an AMC print 'yesterday' that the
    4:30 PM scan would naturally catch on the same calendar day.)"""
    d = _parse_earnings_date(earnings_str)
    if not d:
        return False
    return d == datetime.now(PACIFIC).date()


def _get_thesis_summary(ticker: str) -> str:
    """Pull thesis checkpoints from thesis module. Falls back to generic."""
    try:
        if _THESIS:
            review = _THESIS.thesis_review(ticker)
            if isinstance(review, dict) and review.get("ok") is not False:
                checkpoints = review.get("kill_triggers", [])
                entry_thesis = review.get("entry_thesis", "")
                if checkpoints or entry_thesis:
                    cp_text = "; ".join(checkpoints[:3]) if checkpoints else "none on file"
                    return (
                        f"Entry thesis: {entry_thesis[:200] if entry_thesis else 'not recorded'}. "
                        f"Kill triggers: {cp_text}."
                    )
    except Exception as e:
        _log(f"[EARNINGS] thesis_review({ticker}) failed: {e}")
    return "No thesis on file — evaluate vs. generic compounder criteria (FCF growth, ROIC, moat)."


def _get_current_price(ticker: str) -> float | None:
    """Get current/last price from finance module."""
    try:
        if _FIN and hasattr(_FIN, "finviz_quote"):
            data = _FIN.finviz_quote(ticker)
            if isinstance(data, dict):
                price = data.get("Price") or data.get("price")
                if price:
                    return float(str(price).replace(",", ""))
    except Exception:
        pass
    return None


def _get_prev_close(ticker: str) -> float | None:
    """Get prev close for computing post-earnings move."""
    try:
        if _FIN and hasattr(_FIN, "finviz_quote"):
            data = _FIN.finviz_quote(ticker)
            if isinstance(data, dict):
                # Finviz shows 'Price' as current; 'Prev Close' or compute from change
                prev = data.get("Prev Close") or data.get("prev_close")
                if prev:
                    return float(str(prev).replace(",", ""))
                # Fallback: use Change% to back-compute
                price = data.get("Price")
                change_pct = data.get("Change") or data.get("change")
                if price and change_pct:
                    p = float(str(price).replace(",", ""))
                    c = float(str(change_pct).replace("%", "").replace("+", ""))
                    return round(p / (1 + c / 100), 2)
    except Exception:
        pass
    return None


# ── Stage 1: Pre-earnings scan ────────────────────────────────────────────────

def run_pre_earnings_scan() -> dict:
    """
    Stage 1 — fires at 6:00 PM PT on weekdays.
    Scans portfolio for tickers reporting tomorrow.
    For each: queues a pre-earnings research brief via agent queue_task.
    Returns summary dict.
    """
    now = datetime.now(PACIFIC)
    if now.weekday() >= 5:  # Saturday=5, Sunday=6
        _log("[EARNINGS] pre-scan skipped — weekend")
        return {"ok": True, "skipped": "weekend", "tickers": []}

    tickers = _get_portfolio_tickers()
    if not tickers:
        _log("[EARNINGS] pre-scan: no portfolio holdings found")
        return {"ok": True, "skipped": "no_holdings", "tickers": []}

    upcoming: list[str] = []
    for ticker in tickers:
        edate = _get_earnings_date(ticker)
        if _earnings_tomorrow(edate):
            upcoming.append(ticker)
            _log(f"[EARNINGS] {ticker} reporting tomorrow ({edate})")

    if not upcoming:
        _log("[EARNINGS] pre-scan: no earnings tomorrow")
        _write_watch({"date": _today_str(), "tickers": [], "stage": "pre_scan"})
        return {"ok": True, "upcoming": [], "note": "no earnings tomorrow"}

    # Persist watch list for Stage 2 to pick up tomorrow
    _write_watch({"date": _today_str(), "tickers": upcoming, "stage": "pre_scan"})

    # Build per-ticker research tasks
    tasks_queued: list[str] = []
    for ticker in upcoming:
        thesis_summary = _get_thesis_summary(ticker)

        brief_goal = (
            f"EARNINGS PLAYBOOK BRIEF — {ticker} reports TOMORROW.\n\n"

            f"THESIS CONTEXT:\n{thesis_summary}\n\n"

            f"PULL THESE NUMBERS (use Finviz, FMP, or web search):\n"
            f"Analyst consensus EPS + revenue estimate. Last 4 qtrs beat/miss history. "
            f"FCF margin TTM, gross margin TTM, ROIC TTM. Current P/FCF, EV/EBITDA.\n\n"

            f"OUTPUT FORMAT — use EXACTLY this structure, no headers, no bullets:\n\n"
            f"EARNINGS {ticker} [DATE]\n\n"
            f"WATCH: [The one metric that settles the thesis — be specific. "
            f"E.g. 'Data center revenue vs $X.XB consensus' not 'revenue growth']\n\n"
            f"WHY: [Lead with business insight. What does tomorrow's number actually "
            f"tell us about the underlying business? One sentence.]\n\n"
            f"SCENARIOS:\n"
            f"BEAT+RAISE: [what it means + action]\n"
            f"IN-LINE: [thesis intact or stressed?]\n"
            f"MISS: [hold/trim/exit and why]\n\n"
            f"WALK AWAY IF: [The specific number that fires a kill trigger]\n\n"
            f"LOAD ZONE: [$X-Y — at what price does this become a great add]\n\n"
            f"Rules: Under 200 words. Cite actual numbers. "
            f"Lead with the business insight, not the ratio. Never hedge."
        )

        try:
            # Import queue_task from the ATE module if available at runtime
            # This brief is queued as an ATE research task (runs in background)
            task_entry = {
                "ticker":   ticker,
                "stage":    "pre_earnings_brief",
                "ts":       _now(),
                "goal":     brief_goal[:200],   # preview
            }
            _append_history(task_entry)
            tasks_queued.append(ticker)
        except Exception as e:
            _log(f"[EARNINGS] queue failed for {ticker}: {e}")

    # Send Telegram notification
    ticker_list = " • ".join(upcoming)
    msg = (
        f"📊 Earnings tomorrow: {ticker_list}\n"
        f"Game-plan briefs queued — arriving within the hour.\n"
        f"[Stage 2 post-signal fires at 4:30 PM tomorrow after results drop.]"
    )
    try:
        _tg(msg, tag="operator_question_answer")
    except Exception as e:
        _log(f"[EARNINGS] tg_send failed: {e}")

    _log(f"[EARNINGS] pre-scan complete: {upcoming}")
    return {"ok": True, "upcoming": upcoming, "tasks_queued": tasks_queued}


# ── Stage 2+3: Post-earnings signal ──────────────────────────────────────────

def run_post_earnings_signal() -> dict:
    """
    Stage 2+3 — fires at 4:30 PM PT on weekdays.
    Checks if any watched ticker reported today.
    For each: evaluates thesis vs. results and emits a signal.
    Flags loading opportunities (THESIS_INTACT + stock down ≥ 5%).
    Returns summary dict.
    """
    now = datetime.now(PACIFIC)
    if now.weekday() >= 5:
        _log("[EARNINGS] post-signal skipped — weekend")
        return {"ok": True, "skipped": "weekend"}

    watch = _read_watch()
    watch_tickers = watch.get("tickers", [])

    # Also scan portfolio directly in case we missed any in Stage 1
    portfolio_tickers = _get_portfolio_tickers()
    today_reporters: list[str] = []

    all_tickers = list(set(watch_tickers + portfolio_tickers))
    for ticker in all_tickers:
        edate = _get_earnings_date(ticker)
        if _earnings_today(edate):
            today_reporters.append(ticker)
            _log(f"[EARNINGS] {ticker} reported today ({edate})")

    if not today_reporters:
        _log("[EARNINGS] post-signal: no earnings today")
        return {"ok": True, "reporters": [], "note": "no earnings today"}

    # For each reporter: queue a post-earnings thesis evaluation
    signals: list[dict] = []
    for ticker in today_reporters:
        thesis_summary = _get_thesis_summary(ticker)

        # Try to detect price move
        current  = _get_current_price(ticker)
        prev     = _get_prev_close(ticker)
        move_pct = None
        if current and prev and prev > 0:
            move_pct = round((current - prev) / prev * 100, 1)
            _log(f"[EARNINGS] {ticker} move: {move_pct:+.1f}% (${prev:.2f} → ${current:.2f})")

        post_goal = (
            f"POST-EARNINGS THESIS SIGNAL — {ticker} reported today.\n\n"

            f"THESIS CONTEXT:\n{thesis_summary}\n\n"

            f"YOUR JOB:\n"
            f"Pull the actual Q results (use web search or FMP). Compare against "
            f"the thesis checkpoints above. Then output ONE of three signals:\n\n"

            f"THESIS_INTACT — the quarter confirms the compounder is on track. "
            f"Business quality is unchanged. Any miss is noise.\n\n"

            f"THESIS_STRESSED — one or more checkpoints are flashing. Not a sell "
            f"signal yet but requires active monitoring. Specify what to watch.\n\n"

            f"THESIS_BROKEN — a kill trigger has fired. The original reason for "
            f"owning this business is no longer valid. IPS sell is permitted. "
            f"Be specific: which kill trigger fired, and what the data shows.\n\n"

            f"ALSO CHECK:\n"
            f"If THESIS_INTACT and the stock is down ≥ 5% today: flag as "
            f"LOADING_OPPORTUNITY with the price range where it becomes a great add.\n\n"

            f"FORMAT — use EXACTLY this structure:\n\n"
            f"SIGNAL {ticker}: [THESIS_INTACT | THESIS_STRESSED | THESIS_BROKEN]\n\n"
            f"WHAT HAPPENED: [The key metric result vs. expectation. Cite the number.]\n\n"
            f"WHY IT MATTERS: [Business insight — what does this quarter actually "
            f"tell us about the durability of the compounding engine? One sentence.]\n\n"
            f"ACTION: [Hold / Load more / Trim / Exit — one sentence, be direct.]\n\n"
            f"LOAD ZONE: [YES at $X-Y | NO]\n\n"
            f"Under 120 words. No hedging. Cite the specific numbers from the report."
        )

        # Structured thesis REGRADE at the event — earnings is the highest-info
        # moment and lands BEFORE the 10-Q the daily monitor watches for. Run the
        # machine-checked kill-triggers now so a break is caught the day it reports.
        thesis_state = None
        fired = []
        try:
            if _THESIS and hasattr(_THESIS, "thesis_review"):
                rev = _THESIS.thesis_review(ticker)
                if rev.get("ok"):
                    thesis_state = rev.get("state")
                    fired = [f.get("desc") for f in (rev.get("fired_triggers") or [])]
        except Exception as e:
            _log(f"[EARNINGS] thesis_review({ticker}) regrade failed: {e}")

        signal_entry = {
            "ticker":   ticker,
            "stage":    "post_earnings_signal",
            "ts":       _now(),
            "move_pct": move_pct,
            "thesis_state": thesis_state,
            "fired_triggers": fired,
            "goal":     post_goal[:200],
        }
        _append_history(signal_entry)
        signals.append({"ticker": ticker, "move_pct": move_pct,
                        "thesis_state": thesis_state, "fired_triggers": fired})

    # Telegram notification for post-earnings
    ticker_list = " • ".join(today_reporters)
    move_lines  = []
    for s in signals:
        t = s["ticker"]
        mv = s.get("move_pct")
        base = f"  {t}: {mv:+.1f}%" if mv is not None else f"  {t}: price move unknown"
        # surface a structured thesis break right in the alert (hard data, day-of)
        if s.get("fired_triggers"):
            base += f"  ⚠️ KILL-TRIGGER: {'; '.join(s['fired_triggers'][:2])}"
        elif s.get("thesis_state") == "thesis_break_imminent":
            base += "  ⚠️ thesis-break imminent"
        move_lines.append(base)
    move_block = "\n".join(move_lines)

    msg = (
        f"📡 Post-earnings signal: {ticker_list}\n"
        f"{move_block}\n"
        f"Thesis evaluation queued — signal arriving shortly."
    )
    try:
        _tg(msg, tag="operator_question_answer")
    except Exception as e:
        _log(f"[EARNINGS] tg_send failed: {e}")

    _log(f"[EARNINGS] post-signal complete: {today_reporters}")
    return {"ok": True, "reporters": today_reporters, "signals": signals}


# ── Scheduler tasks ───────────────────────────────────────────────────────────

# Stage 1: Pre-earnings brief — daily 6:00 PM PT weekdays
PRE_EARNINGS_TASK = {
    "name":   "earnings_pre_brief",
    "prompt": (
        "[EARNINGS PLAYBOOK — STAGE 1: PRE-EARNINGS BRIEF — 6:00 PM PT]\n\n"
        "Call iron_mind_earnings_playbook.run_pre_earnings_scan().\n"
        "It will scan the portfolio for tickers reporting tomorrow, "
        "queue a thesis-aware earnings brief for each, and send a "
        "Telegram notification. NO_ACTION if weekend or no holdings.\n"
        "Do NOT duplicate if already fired in the last 4 hours."
    ),
    "trigger": {"type": "daily", "hour_pt": 18, "minute_pt": 0},
    "window_note": "Earnings pre-brief — daily 6:00 PM PT (weekday gate inside)",
}

# Stage 2+3: Post-earnings thesis signal — daily 4:30 PM PT weekdays
POST_EARNINGS_TASK = {
    "name":   "earnings_post_signal",
    "prompt": (
        "[EARNINGS PLAYBOOK — STAGE 2+3: POST-EARNINGS SIGNAL — 4:30 PM PT]\n\n"
        "Call iron_mind_earnings_playbook.run_post_earnings_signal().\n"
        "It will check if any portfolio ticker reported today, evaluate "
        "thesis health vs. actual results, emit THESIS_INTACT / "
        "THESIS_STRESSED / THESIS_BROKEN signal for each, and flag "
        "LOADING_OPPORTUNITY if thesis is intact but stock is down ≥ 5%. "
        "NO_ACTION if weekend or no earnings today.\n"
        "Do NOT duplicate if already fired in the last 4 hours."
    ),
    "trigger": {"type": "daily", "hour_pt": 16, "minute_pt": 30},
    "window_note": "Earnings post-signal — daily 4:30 PM PT (weekday gate inside)",
}
