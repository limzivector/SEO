"""
iron_mind_price_monitor.py — Phase 2A.62

Proactive market-hours price watcher. Every 30 minutes during NYSE hours
(9:30am-4pm ET, Mon-Fri), scans all positions in portfolio.json for moves
>= ALERT_THRESHOLD_PCT on the day. Fires a Telegram alert with impact math.

Design goals
============
  - Zero false positives: only alerts when data is clean and delta is real
  - Punchy format: ticker / % / dollar impact / conviction level in one message
  - Cooldown: 1 alert per ticker per COOLDOWN_HOURS (default 4h)
  - BTC tracked via CoinGecko public API (Finviz doesn't carry crypto)
  - Non-fatal: any single ticker failure doesn't abort the scan

Public API
==========
  configure(finance_module, tg_fn, log_fn)
  boot()          -> starts background polling thread
  force_scan()    -> run a single scan immediately (useful for testing)
  last_prices()   -> dict of {ticker: price} from last poll

The module uses portfolio.json as the canonical position list (shares +
market_value). Finviz `Change` field gives today's % move vs yesterday's close.
"""

from __future__ import annotations

import json
import pathlib
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
PACIFIC = ZoneInfo("America/Los_Angeles")

# ── Tuning constants ──────────────────────────────────────────────────────────
ALERT_THRESHOLD_PCT = 2.0

# Silence flag — set True to suppress all Telegram price-move alerts.
# Iron Mind monitors silently; only thesis-break events surface via
# iron_mind_earnings_playbook (THESIS_BROKEN signal).
PRICE_MONITOR_TG_SILENT = True
       # fire alert when |daily change| >= this
POLL_INTERVAL_SECS  = 1800      # poll every 30 minutes
COOLDOWN_HOURS      = 4         # one alert per ticker per 4 hours
MARKET_OPEN_H       = 9
MARKET_OPEN_M       = 30
MARKET_CLOSE_H      = 16
MARKET_CLOSE_M      = 0

# Non-equity tickers that Finviz doesn't carry — handled separately

# ── Module state ──────────────────────────────────────────────────────────────
_FIN       = None   # iron_mind_finance module
_tg        = None   # tg_send callable
_log       = None   # log callable
_booted    = False
_thread    = None
_lock      = threading.Lock()

# Per-ticker alert cooldowns: {ticker: last_fired_epoch}
_last_alerted: dict[str, float] = {}
# Last seen prices: {ticker: float}
_last_prices: dict[str, float] = {}

_PORTFOLIO_PATH = pathlib.Path(__file__).parent / "data" / "portfolio.json"


# ─────────────────────────────────────────────────────────────────────────────
# Public configuration
# ─────────────────────────────────────────────────────────────────────────────

def configure(
    finance_module=None,
    tg_fn: Callable | None = None,
    log_fn: Callable | None = None,
) -> None:
    """Wire up dependencies. Call before boot()."""
    global _FIN, _tg, _log
    _FIN  = finance_module
    # Silence wrapper: if PRICE_MONITOR_TG_SILENT, _tg is always a no-op
    _raw_tg = tg_fn or (lambda msg, **_: None)
    _tg = (lambda msg, **kw: None) if PRICE_MONITOR_TG_SILENT else _raw_tg
    _log  = log_fn  or print


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _is_market_hours() -> bool:
    """True if NYSE is currently open (9:30-16:00 ET, Mon-Fri)."""
    try:
        now = datetime.now(EASTERN)
        if now.weekday() >= 5:          # Saturday=5, Sunday=6
            return False
        open_time  = now.replace(hour=MARKET_OPEN_H,  minute=MARKET_OPEN_M,  second=0, microsecond=0)
        close_time = now.replace(hour=MARKET_CLOSE_H, minute=MARKET_CLOSE_M, second=0, microsecond=0)
        return open_time <= now < close_time
    except Exception:
        return False


def _load_positions() -> list[dict]:
    """Load positions from portfolio.json. Returns [] on any error."""
    try:
        with open(_PORTFOLIO_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("positions", [])
    except Exception as e:
        if _log:
            _log(f"[PRICE_MONITOR] failed to load portfolio.json: {e}")
        return []


# 2026-07-05 dedup: identical impls had drifted-divergence risk (7/4 audit) -- ONE source.
from iron_mind_dip_alert import _parse_change_pct  # noqa: F401  (shared parser)



def _parse_price(raw) -> float | None:
    try:
        return float(str(raw).replace(",", "").strip())
    except Exception:
        return None


def _cooldown_ok(ticker: str) -> bool:
    """Return True if enough time has passed to fire another alert for ticker."""
    last = _last_alerted.get(ticker, 0.0)
    return (time.time() - last) >= (COOLDOWN_HOURS * 3600)


def _btc_price_usd() -> float | None:
    """Fetch BTC/USD via CoinGecko public API. No auth required."""
    try:
        url = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd"
        req = urllib.request.Request(url, headers={"User-Agent": "IronMind-PriceMonitor/2A.62"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode())
        return float(d["bitcoin"]["usd"])
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Alert formatting
# ─────────────────────────────────────────────────────────────────────────────

def _format_alert(ticker: str, chg_pct: float, price: float,
                  shares: float, market_value: float,
                  conviction: str) -> str:
    """Build a punchy single-position alert message.

    market_value: stale file value (may be 0/None if portfolio.json not yet updated).
    When stale, we compute live position value from shares * current price instead.
    """
    direction  = "DOWN" if chg_pct < 0 else "UP"
    arrow      = "v" if chg_pct < 0 else "^"
    price_chg  = price * (chg_pct / 100.0)          # change per share today
    mv_impact  = shares * price_chg                  # total $ impact on position

    # Use live position value when file value is stale (null/0 but shares > 0)
    live_mv = shares * price if shares > 0 else 0.0
    display_mv = market_value if market_value else live_mv
    mv_note = " (live)" if (not market_value and live_mv > 0) else ""

    # Conviction shorthand -- omit line when not set
    conv_map   = {"maximum": "MAX CONVICTION", "high": "HIGH", "medium": "MEDIUM", "low": "LOW"}
    conv_raw   = str(conviction).lower() if conviction else ""
    conv_label = conv_map.get(conv_raw) if conv_raw not in ("", "unknown") else None

    import iron_mind_tg_format as F
    icon = F.DOWN if chg_pct < 0 else F.UP
    lines = [
        f"{icon}  {ticker}  {chg_pct:+.2f}% today",
        F.kv("Price", f"${price:,.2f}  ({price_chg:+.2f}/share)", pad=11),
        F.kv("Position", f"{F.money(display_mv)}{mv_note}  (P&L {mv_impact:+,.0f})", pad=11),
    ]
    if conv_label:
        lines.append(F.kv("Conviction", conv_label, pad=11))
    return "\n".join(lines)


def _format_summary_alert(alerts: list[str], scan_count: int) -> str:
    """Bundle multiple position-move alerts into one clean Telegram card."""
    import iron_mind_tg_format as F
    body: list = []
    for i, a in enumerate(alerts):
        if i:
            body.append("")            # blank line between positions
        body.append(a)
    n = len(alerts)
    return F.card(icon=F.MONEY, title="Price Moves",
                  subtitle=f"{n} position{'s' if n != 1 else ''} moved > {ALERT_THRESHOLD_PCT}% today",
                  body_lines=body)


# ─────────────────────────────────────────────────────────────────────────────
# Core scan
# ─────────────────────────────────────────────────────────────────────────────

def _scan_positions() -> dict:
    """
    Poll all portfolio positions. Fire Telegram alerts for moves >= ALERT_THRESHOLD_PCT.

    Returns {"scanned": int, "alerted": int, "errors": list[str]}
    """
    if _FIN is None:
        if _log:
            _log("[PRICE_MONITOR] finance module not configured — cannot scan")
        return {"scanned": 0, "alerted": 0, "errors": ["finance module not wired"]}

    positions  = _load_positions()
    if not positions:
        return {"scanned": 0, "alerted": 0, "errors": ["portfolio.json empty"]}

    # Deduplicate by ticker (NVDA appears in brokerage + roth_ira).
    # Aggregate shares across accounts; use first seen market_value (close enough).
    seen: dict[str, dict] = {}
    for pos in positions:
        ticker = str(pos.get("ticker", "")).upper().strip()
        if not ticker:
            continue
        if ticker not in seen:
            seen[ticker] = {
                "ticker":     ticker,
                "shares":     float(pos.get("shares") or 0),
                "market_value": float(pos.get("market_value") or 0),
                "conviction": pos.get("conviction", "unknown"),
                "account":    pos.get("account", "brokerage"),
            }
        else:
            # Second account (e.g. Roth IRA) — add shares and market_value
            seen[ticker]["shares"]       += float(pos.get("shares") or 0)
            seen[ticker]["market_value"] += float(pos.get("market_value") or 0)

    scanned  = 0
    alerted  = 0
    errors   = []
    pending_alerts = []    # collect, then send one message

    for ticker, pos_data in seen.items():
        try:
            # ── BTC: CoinGecko path ──────────────────────────────────────
            if ticker == "BTC":
                btc_price = _btc_price_usd()
                if btc_price is None:
                    errors.append(f"BTC: CoinGecko fetch failed")
                    continue
                prev = _last_prices.get("BTC")
                _last_prices["BTC"] = btc_price
                scanned += 1
                if prev is None:
                    continue    # no baseline yet
                chg_pct = ((btc_price - prev) / prev) * 100.0
                if abs(chg_pct) < ALERT_THRESHOLD_PCT or not _cooldown_ok("BTC"):
                    continue
                shares = pos_data["shares"]
                mv     = pos_data["market_value"]
                msg    = _format_alert("BTC", chg_pct, btc_price, shares, mv,
                                       pos_data["conviction"])
                pending_alerts.append(msg)
                _last_alerted["BTC"] = time.time()
                alerted += 1
                continue

            # ── IBIT and all equity tickers: Finviz path ─────────────────
            # Step 31: route through the shared quote cache so cold-start
            # bursts (audit + price_monitor combined) hit disk before
            # finviz, and 429s degrade to stale cache rather than killing
            # the scan loop.
            try:
                import iron_mind_quote_cache_31 as _QC31
                quote = _QC31.fetch_quote_cached(ticker, max_age_sec=300)
                if quote is None:
                    errors.append(f"{ticker}: no quote available (cache + finviz both failed)")
                    continue
            except Exception:
                # Cache module failure -> fall back to direct finviz.
                # Degrades to pre-Step-31 behavior, not worse.
                quote = _FIN.finviz_quote(ticker)
            if isinstance(quote, dict) and "_error" in quote:
                errors.append(f"{ticker}: {quote['_error']}")
                continue

            # Step 31 degrades to STALE cache on a 429. A stale price is a
            # yesterday-close masquerading as live — computing a % move
            # against it fires phantom alerts. Skip alerting (and don't
            # record it as the baseline) when the quote is stale-marked.
            if isinstance(quote, dict) and quote.get("stale"):
                errors.append(f"{ticker}: stale quote "
                              f"({quote.get('_stale_reason', 'unknown')}) — "
                              f"skipped to avoid phantom alert")
                continue

            price    = _parse_price(quote.get("Price", ""))
            chg_pct  = _parse_change_pct(quote.get("Change", ""))

            if price is None or chg_pct is None:
                errors.append(f"{ticker}: could not parse Price/Change from Finviz")
                continue

            _last_prices[ticker] = price
            scanned += 1

            if abs(chg_pct) < ALERT_THRESHOLD_PCT:
                continue
            if not _cooldown_ok(ticker):
                continue

            shares = pos_data["shares"]
            mv     = pos_data["market_value"]
            msg    = _format_alert(ticker, chg_pct, price, shares, mv,
                                   pos_data["conviction"])
            pending_alerts.append(msg)
            _last_alerted[ticker] = time.time()
            alerted += 1

        except Exception as e:
            errors.append(f"{ticker}: {type(e).__name__}: {e}")

    # ── Send consolidated alert ────────────────────────────────────────────
    if pending_alerts and _tg:
        full_msg = _format_summary_alert(pending_alerts, scanned)
        try:
            _tg(full_msg, tag="portfolio_alert")
        except Exception as te:
            errors.append(f"tg_send failed: {te}")

    if _log:
        _log(f"[PRICE_MONITOR] scan complete: {scanned} scanned, "
             f"{alerted} alerted, {len(errors)} errors")
        for err in errors[:5]:      # cap log noise
            _log(f"[PRICE_MONITOR] error: {err}")

    return {"scanned": scanned, "alerted": alerted, "errors": errors}


# ─────────────────────────────────────────────────────────────────────────────
# Background polling loop
# ─────────────────────────────────────────────────────────────────────────────

def _monitor_loop() -> None:
    """Background thread: poll every 30 min during market hours."""
    if _log:
        _log("[PRICE_MONITOR] background thread started (30-min market hours scan)")
    # Edge-triggered idle logging (2026-07-02): the old code logged "outside market hours"
    # on EVERY poll, so every overnight + weekend produced ~2 lines/hour of pure noise. Log
    # only on the open<->closed TRANSITION, not on every idle tick.
    prev_open = None
    while True:
        try:
            is_open = _is_market_hours()
            if is_open:
                if _log and prev_open is False:
                    _log("[PRICE_MONITOR] market open — resuming scans")
                _scan_positions()
            else:
                if _log and prev_open is not False:
                    _log("[PRICE_MONITOR] outside market hours — pausing scans until open")
            prev_open = is_open
        except Exception as e:
            if _log:
                _log(f"[PRICE_MONITOR] loop error: {e}")
        time.sleep(POLL_INTERVAL_SECS)


# ─────────────────────────────────────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────────────────────────────────────

def boot() -> None:
    """Start the background polling thread. Idempotent."""
    global _booted, _thread
    if _booted:
        return
    _booted = True
    _thread = threading.Thread(target=_monitor_loop, name="price_monitor", daemon=True)
    _thread.start()
    if _log:
        _log("[PRICE_MONITOR] boot complete — polling every 30 min during market hours")


def force_scan() -> dict:
    """Run a single scan immediately, regardless of market hours. Returns result dict."""
    return _scan_positions()


def last_prices() -> dict:
    """Return a copy of last seen prices: {ticker: float}."""
    return dict(_last_prices)




# ─────────────────────────────────────────────────────────────────────────────
# Scheduler task — mid-day forced scan (catches pre-open gaps)
# ─────────────────────────────────────────────────────────────────────────────

SCHEDULER_TASK = {
    "name":    "price_monitor_midday_scan",
    "trigger": {"type": "daily", "at": "13:00"},    # 1 PM PT fallback scan
    "prompt": (
        "[PRICE_MONITOR — 1:00 PM PT daily]\n\n"
        "Run a mid-day portfolio scan. Steps:\n"
        "1. Call force_scan() on the price monitor module, or ask Iron Mind to scan all "
        "portfolio positions for moves >2% today using finviz_quote on each ticker.\n"
        "2. If any position is down >5%, note the thesis and check if there is relevant "
        "news via web search.\n"
        "3. Send Alex a 2-3 line Telegram summary: biggest movers, biggest impact, "
        "and one line on whether thesis holds or warrants review.\n"
        "4. If nothing moved >2%, output: NO_ACTION\n\n"
        "Keep it brief. Lead with the number that matters. No fluff."
    ),
}
