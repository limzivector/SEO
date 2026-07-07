"""
iron_mind_dip_alert.py — Phase 2A.47

"On Sale" Alert: when any quality compounder drops 7%+ on the day,
Iron Mind fires a thesis check, reverse-DCF at the current price,
and a buy zone.

Architecture (Phase 2A.47 — lean daily scan)
=============================================
  REPLACES continuous 5-min background polling with a single daily scan:
    - Triggered once per day at 12:30 PM PT via SCHEDULER_TASK
    - Scans full watchlist (CORE_WATCHLIST + RH holdings) in one pass
    - Fires alert for any ticker down 7%+ on the day
    - Rate-limit: one alert per ticker per DIP_COOLDOWN_MIN (still applies)
    - One consolidated message → silence

  No background polling thread. Zero Finviz hammering outside the daily window.

Public API
==========
  configure(finance_module, compounder_module, mr_module, tg_fn, log_fn)
  run_daily_scan() -> dict          # call once per day (scheduler hook)
  get_alert() -> DipAlert | None
  SCHEDULER_TASK                    # picked up by iron_mind_v6 boot block
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
PACIFIC = ZoneInfo("America/Los_Angeles")

# ── Tuning constants ──────────────────────────────────────────────────────────
DIP_THRESHOLD_PCT   = 7.0       # trigger on 7%+ daily drop
DIP_COOLDOWN_MIN    = 1440      # one alert per ticker per day (matches daily cadence)

# Core compounder watchlist — always monitored regardless of portfolio
CORE_WATCHLIST = [
    "NVDA", "MSFT", "META", "AMZN", "GOOGL", "AAPL",
    "V", "MA", "COST", "NVO", "MELI", "ADBE", "CRM",
    "ISRG", "INTU", "NOW", "PANW", "ANET",
]


def _is_market_hours() -> bool:
    """True if NYSE is currently open (9:30–16:00 ET, Mon–Fri)."""
    try:
        now = datetime.now(EASTERN)
        if now.weekday() >= 5:          # Saturday=5, Sunday=6
            return False
        open_time  = now.replace(hour=MARKET_OPEN_H,  minute=MARKET_OPEN_M, second=0)
        close_time = now.replace(hour=MARKET_CLOSE_H, minute=0,             second=0)
        return open_time <= now < close_time
    except Exception:
        return False


def _parse_change_pct(raw: str) -> float | None:
    """Parse Finviz 'Change' field like '+2.45%' or '-7.80%' -> float."""
    try:
        cleaned = str(raw).replace("%", "").replace("+", "").strip()
        return float(cleaned)
    except Exception:
        return None


def _parse_price(raw) -> float | None:
    try:
        return float(str(raw).replace(",", "").strip())
    except Exception:
        return None


class DipAlert:
    """Daily dip scanner — runs once at 12:30 PM PT via scheduler, no background polling."""

    def __init__(
        self,
        finance_module=None,
        compounder_module=None,
        mr_module=None,
        tg_fn: Callable | None = None,
        log_fn: Callable | None = None,
    ):
        self._FIN      = finance_module
        self._COMP     = compounder_module
        self._MR       = mr_module
        self._tg       = tg_fn or (lambda msg, **_: None)
        self._log      = log_fn or print

        self._last_fired: dict[str, float] = {}    # ticker -> epoch

    # ── Public entry point — called once daily by scheduler ──────────────────

    def run_daily_scan(self) -> dict:
        """Run one full scan pass. Called at 12:30 PM PT by SCHEDULER_TASK."""
        now_pt = datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M PT")
        self._log(f"[DIP_ALERT] daily scan starting ({now_pt})")
        tickers  = self._build_watchlist()
        if not tickers:
            return {"ok": True, "scanned": 0, "alerts": 0}

        self._log(f"[DIP_ALERT] scanning {len(tickers)} tickers for dips...")
        alerts = 0
        for ticker in tickers:
            try:
                fired = self._check_ticker(ticker)
                if fired:
                    alerts += 1
            except Exception as exc:
                self._log(f"[DIP_ALERT] {ticker} check error: {exc}")
            time.sleep(0.5)   # gentle — don't hammer Finviz

        if alerts == 0:
            self._log("[DIP_ALERT] daily scan complete — no dips today")
        return {"ok": True, "scanned": len(tickers), "alerts": alerts}

    def _build_watchlist(self) -> list[str]:
        """Combine CORE_WATCHLIST + portfolio.json holdings."""
        tickers = list(CORE_WATCHLIST)
        seen    = set(CORE_WATCHLIST)
        try:
            import json as _json, pathlib as _pl
            _pf = _pl.Path(__file__).parent / "data" / "portfolio.json"
            if _pf.exists():
                _pdata = _json.loads(_pf.read_text(encoding="utf-8"))
                for pos in (_pdata.get("positions") or []):
                    t = (pos.get("ticker") or "").upper().strip()
                    if t and t not in seen:
                        tickers.append(t)
                        seen.add(t)
        except Exception as exc:
            self._log(f"[DIP_ALERT] portfolio.json read failed: {exc}")
        return tickers

    def _check_ticker(self, ticker: str) -> bool:
        """Returns True if an alert was fired."""
        if self._FIN is None:
            return False

        fv = self._FIN.finviz_quote(ticker)
        if not fv or "_error" in fv:
            return False

        change_raw = fv.get("Change", fv.get("change", ""))
        pct_change = _parse_change_pct(change_raw)
        if pct_change is None:
            return False

        if pct_change > -DIP_THRESHOLD_PCT:
            return False  # not a dip — nothing to do

        # ── Rate limit check ────────────────────────────────────────────────
        now  = time.time()
        last = self._last_fired.get(ticker, 0)
        if now - last < DIP_COOLDOWN_MIN * 60:
            self._log(f"[DIP_ALERT] {ticker} dip suppressed (already alerted today)")
            return False

        self._last_fired[ticker] = now
        price = _parse_price(fv.get("Price", ""))
        self._log(f"[DIP_ALERT] TRIGGER: {ticker} {pct_change:+.1f}% @ ${price}")

        # ── Fire alert in background — don't block the scan loop ─────────
        threading.Thread(
            target=self._fire_alert,
            args=(ticker, pct_change, price, fv),
            daemon=True,
            name=f"DipAlert-{ticker}",
        ).start()
        return True

    def _fire_alert(self, ticker: str, pct: float, price: float | None,
                    fv: dict) -> None:
        """Build and deliver the dip alert to Telegram."""
        try:
            # Quick Finviz context
            mkt_cap   = fv.get("Market Cap", "?")
            pe        = fv.get("P/E",        "?")
            volume    = fv.get("Volume",     "?")
            avg_vol   = fv.get("Avg Volume", "?")
            earnings  = fv.get("Earnings",   fv.get("Earnings Date", "?"))
            news      = fv.get("News",       "")

            # Volume spike check (unusual activity = maybe news-driven)
            volume_note = ""
            try:
                v_f   = float(str(volume).replace(",", "").replace("M", "e6").replace("K", "e3"))
                av_f  = float(str(avg_vol).replace(",", "").replace("M", "e6").replace("K", "e3"))
                ratio = v_f / av_f if av_f > 0 else 1.0
                if ratio >= 3.0:
                    volume_note = f"Volume {ratio:.1f}x avg — likely news-driven."
                elif ratio >= 1.5:
                    volume_note = f"Volume {ratio:.1f}x avg — above normal."
                else:
                    volume_note = f"Volume normal ({ratio:.1f}x avg) — may be macro/sector rotation."
            except Exception:
                pass

            # Get compounder score if available
            score_line = ""
            try:
                if self._COMP is not None:
                    sc = self._COMP.compounder_score(ticker)
                    overall = sc.get("overall_score", sc.get("score", "?"))
                    score_line = f"Compounder score: {overall}/100"
            except Exception:
                pass

            # Thesis check via Opus
            thesis_check = ""
            try:
                if self._MR is not None:
                    q = (
                        f"{ticker} just dropped {abs(pct):.1f}% intraday to ${price}. "
                        f"P/E: {pe}. Market cap: {mkt_cap}. Earnings: {earnings}.\n\n"
                        f"Quick thesis check (3 sentences max):\n"
                        f"1. Is there a fundamental reason for this drop, or is it macro/sector?\n"
                        f"2. Does anything change for a 20-year hold thesis?\n"
                        f"3. At ${price}, is this a better buy, same, or avoid?\n"
                        f"Use web search. Be specific and fast."
                    )
                    raw = self._MR.claude_code_consult(q, timeout_sec=60)
                    if raw and len(raw.strip()) > 20:
                        thesis_check = raw.strip()[:400]
            except Exception as exc:
                self._log(f"[DIP_ALERT] thesis check failed: {exc}")
                thesis_check = "(thesis check unavailable)"

            # Build alert message (clean card via the shared aesthetic toolkit)
            import iron_mind_tg_format as F
            price_str = f"${price:,.2f}" if price else "—"
            body = [
                F.kv("Price", price_str, pad=9),
                F.kv("Mkt cap", str(mkt_cap), pad=9),
                F.kv("P/E", str(pe), pad=9),
            ]
            if volume_note and str(volume_note).strip():
                body.append(f"   {str(volume_note).strip()}")
            if score_line:
                body.append(f"   {str(score_line).strip()}")
            body.append(F.kv("Earnings", str(earnings), pad=9))
            if thesis_check:
                body += ["", "🔎  Thesis check", f"   {str(thesis_check).strip()}"]
            msg = F.card(icon=F.DOWN, title=f"{ticker} on sale",
                         subtitle=f"{pct:+.1f}% today", body_lines=body)
            self._tg(msg, tag="operator_question_answer")
            self._log(f"[DIP_ALERT] alert delivered for {ticker}")

        except Exception as exc:
            self._log(f"[DIP_ALERT] fire_alert failed ({ticker}): {exc}")


# ── Module singleton ──────────────────────────────────────────────────────────

_ALERT: DipAlert | None = None


def get_alert() -> DipAlert | None:
    return _ALERT


def configure(
    finance_module=None,
    compounder_module=None,
    mr_module=None,
    tg_fn: Callable | None = None,
    log_fn: Callable | None = None,
) -> DipAlert:
    """Create the DipAlert singleton (no thread started — scheduler drives it)."""
    global _ALERT
    _ALERT = DipAlert(
        finance_module=finance_module,
        compounder_module=compounder_module,
        mr_module=mr_module,
        tg_fn=tg_fn,
        log_fn=log_fn,
    )
    return _ALERT


def run_daily_scan() -> dict:
    """Scheduler entry point — runs the daily dip scan."""
    if _ALERT is None:
        return {"ok": False, "error": "DipAlert not configured"}
    return _ALERT.run_daily_scan()


# ── Backward compat — boot() kept so existing code doesn't crash ─────────────


# ── Scheduler task definition — picked up by iron_mind_v6 boot block ─────────
SCHEDULER_TASK = {
    "name": "daily_market_scan",
    "prompt": (
        "[DAILY MARKET SCAN — 12:30 PM PT]\n\n"
        "Call iron_mind_dip_alert.run_daily_scan() to check the full compounder "
        "watchlist for 7%+ daily drops.\n"
        "If any dips found: alerts already fired individually per ticker.\n"
        "If no dips: send ONE brief message: 'Market scan complete. No dips today.' "
        "Nothing else. No coaching, no summaries, no filler."
    ),
    "trigger": {"type": "daily", "hour_pt": 12, "minute_pt": 30},
    "window_note": "Daily market scan — 12:30 PM PT",
}
