"""
iron_mind_fred.py — Phase 2A.29.4.

FRED (Federal Reserve Economic Data) macro snapshot. Free API, generous
rate limits, foundational dataset for regime detection.

The macro snapshot tells Iron Mind whether NOW is a good time to deploy
$400k into equities or whether to wait for a regime shift:
  • Fed funds rate (DFF)             — cost of capital
  • 10y - 2y Treasury spread (T10Y2Y) — recession signal (inverted = recession ahead)
  • CPI YoY (CPIAUCSL)               — inflation regime
  • Unemployment (UNRATE)            — labor market health
  • 10y breakeven inflation (T10YIE) — market-implied inflation expectations
  • VIX (VIXCLS)                     — equity vol / fear index
  • Real GDP growth (GDPC1)          — economy growth rate

Public surface
==============
  configure(log_fn=None) -> None
  fred_series(series_id) -> dict
  macro_snapshot() -> dict
  macro_summary() -> str
  FRED_TOOL_IMPLS / FRED_TOOL_SCHEMAS
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import iron_mind_freshness as _FRESH  # shared data-age staleness chokepoint

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
_ENV_PATH = BASE_DIR / ".env"


def _load_env_value(key: str, default: str = "") -> str:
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


FRED_API_KEY = _load_env_value("FRED_API_KEY", "")

# Cache: (series_id, count) -> (ts, observations)
_fred_cache: dict[tuple, tuple[float, Any]] = {}
_FRED_TTL_SECS = 3600  # 1 hour — most macro series update daily/weekly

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


# Key series IDs — all free, all well-supported.
FRED_SERIES = {
    "fed_funds":          ("DFF",        "Federal Funds Effective Rate"),
    "ust_10y_2y_spread":  ("T10Y2Y",     "10-Year minus 2-Year Treasury Spread"),
    "ust_10y":            ("DGS10",      "10-Year Treasury Constant Maturity"),
    "ust_2y":             ("DGS2",       "2-Year Treasury Constant Maturity"),
    "cpi_yoy":            ("CPIAUCSL",   "CPI All Urban Consumers (YoY computed)"),
    "core_cpi":           ("CPILFESL",   "Core CPI (ex-food/energy)"),
    "unemployment":       ("UNRATE",     "Unemployment Rate"),
    "breakeven_10y":      ("T10YIE",     "10-Year Breakeven Inflation"),
    "vix":                ("VIXCLS",     "CBOE Volatility Index"),
    "gdp_growth":         ("A191RL1Q225SBEA", "Real GDP Growth Rate (annualized)"),
    # Credit stress — the king systemic-risk signal. HY OAS blowing out is the
    # difference between a healthy rotation and a deleveraging where buying the dip
    # is suicide (2026-06-18, the regime gate). IG OAS for the investment-grade leg.
    "hy_oas":             ("BAMLH0A0HYM2", "ICE BofA US High Yield Option-Adjusted Spread"),
    "ig_oas":             ("BAMLC0A0CM",   "ICE BofA US Corporate (IG) Option-Adjusted Spread"),
    "ust_3m":             ("DGS3MO",       "3-Month Treasury (risk-free / cash hurdle)"),
}

# Publication cadence per series -> freshness class in iron_mind_freshness.
# The 1h fetch-TTL only bounds how recently we CALLED FRED; it says nothing
# about how old the newest published datapoint is. CPI/GDP publish with a
# multi-week lag, so a "fresh" fetch can still hand back a level that is
# months old. Each series is gated against its own expected cadence.
_MACRO_FRESH_CLASS = {
    "fed_funds":         "macro_daily",
    "ust_10y_2y_spread": "macro_daily",
    "ust_10y":           "macro_daily",
    "ust_2y":            "macro_daily",
    "breakeven_10y":     "macro_daily",
    "vix":               "macro_daily",
    "hy_oas":            "macro_daily",
    "ig_oas":            "macro_daily",
    "ust_3m":            "macro_daily",
    "cpi_yoy":           "macro_monthly",
    "core_cpi":          "macro_monthly",
    "unemployment":      "macro_monthly",
    "gdp_growth":        "macro_quarterly",
}


def fred_series(series_id: str, count: int = 24) -> dict:
    """Fetch the most-recent `count` observations of a FRED series.

    Returns {series_id, observations: [{date, value}], latest_value,
    latest_date} or {"_error": str}. 1-hour cache.
    """
    if not FRED_API_KEY:
        return {"_error": "FRED_API_KEY not configured"}
    cache_key = (series_id, count)
    now = time.time()
    cached = _fred_cache.get(cache_key)
    if cached:
        ts, data = cached
        if now - ts < _FRED_TTL_SECS:
            return data

    url = (f"https://api.stlouisfed.org/fred/series/observations"
            f"?series_id={series_id}&api_key={FRED_API_KEY}"
            f"&file_type=json&sort_order=desc&limit={count}")
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "IronMind-Fred/2A.29"})
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"_error": f"FRED HTTP {e.code}: {e.reason}"}
    except urllib.error.URLError as e:
        return {"_error": f"FRED network error: {e.reason}"}
    except Exception as e:
        return {"_error": f"FRED fetch failed: {type(e).__name__}: {e}"}

    obs = raw.get("observations") or []
    parsed: list[dict] = []
    for o in obs:
        v = o.get("value", "")
        if v in ("", ".", None):
            continue
        try:
            parsed.append({"date": o.get("date", ""), "value": float(v)})
        except Exception:
            continue
    if not parsed:
        return {"_error": f"FRED returned no usable observations for {series_id}"}

    out = {
        "series_id": series_id,
        "observations": parsed,
        "latest_value": parsed[0]["value"],
        "latest_date": parsed[0]["date"],
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }
    _fred_cache[cache_key] = (now, out)
    return out


def _compute_yoy(observations: list[dict]) -> float | None:
    """Given monthly observations sorted newest-first, compute year-over-year
    change in percent. Returns None if insufficient data."""
    if len(observations) < 13:
        return None
    latest = observations[0]["value"]
    year_ago = observations[12]["value"]
    if year_ago == 0:
        return None
    return ((latest / year_ago) - 1) * 100


def macro_snapshot() -> dict:
    """Pull all key macro series and return a consolidated snapshot.

    Returns:
        {
          fed_funds, ust_10y, ust_2y, ust_10y_2y_spread,
          cpi_yoy_pct (computed), core_cpi_yoy_pct (computed),
          unemployment, breakeven_10y, vix, gdp_growth_q,
          regime_flags: [str, ...],   # interpreted signals
          fetched_at: iso8601,
          errors: {series_key: error_msg, ...}
        }
    """
    out: dict = {"fetched_at": datetime.now(PACIFIC).isoformat(timespec="seconds"),
                  "errors": {}}
    if not FRED_API_KEY:
        out["_error"] = "FRED_API_KEY not configured"
        return out

    cache_count = 14  # enough to compute YoY for monthly series

    stale_series: list[dict] = []
    for key, (series_id, _desc) in FRED_SERIES.items():
        r = fred_series(series_id, count=cache_count)
        if "_error" in r:
            out["errors"][key] = r["_error"]
            out[key] = None
            continue
        out[key] = r["latest_value"]
        out[f"{key}_date"] = r["latest_date"]
        # Data-age gate: is the newest published datapoint older than this
        # series' expected cadence? Catches a frozen feed / stale cache
        # serving a months-old level as if it were current.
        fr = _FRESH.assess_class(r["latest_date"],
                                 _MACRO_FRESH_CLASS.get(key, "macro_daily"))
        out[f"{key}_stale"] = fr["stale"]
        out[f"{key}_age_days"] = fr["data_age_days"]
        if fr["stale"]:
            stale_series.append({"series": key, "date": fr["data_as_of"],
                                 "age_days": fr["data_age_days"],
                                 "reason": fr["reason"]})
        # CPI is reported as level; we need YoY.
        if key in ("cpi_yoy", "core_cpi"):
            yoy = _compute_yoy(r["observations"])
            out[f"{key}_yoy_pct"] = round(yoy, 2) if yoy is not None else None
    out["stale_series"] = stale_series

    # Regime flags — opinionated readings of the snapshot.
    flags: list[str] = []
    if out.get("ust_10y_2y_spread") is not None:
        if out["ust_10y_2y_spread"] < 0:
            flags.append(f"YIELD CURVE INVERTED ({out['ust_10y_2y_spread']:.2f}pp) — historical recession leading indicator")
        elif out["ust_10y_2y_spread"] < 0.25:
            flags.append(f"Yield curve flat ({out['ust_10y_2y_spread']:.2f}pp) — late-cycle signal")
    if out.get("cpi_yoy_yoy_pct") is not None:
        if out["cpi_yoy_yoy_pct"] > 4:
            flags.append(f"CPI YoY {out['cpi_yoy_yoy_pct']:.1f}% — above Fed comfort zone")
        elif out["cpi_yoy_yoy_pct"] < 2:
            flags.append(f"CPI YoY {out['cpi_yoy_yoy_pct']:.1f}% — Fed may pivot dovish")
    if out.get("vix") is not None:
        if out["vix"] > 25:
            flags.append(f"VIX {out['vix']:.1f} — elevated fear regime; opportunity for patient buyers")
        elif out["vix"] < 13:
            flags.append(f"VIX {out['vix']:.1f} — complacency regime; cheap insurance available")
    if out.get("unemployment") is not None:
        if out["unemployment"] > 5:
            flags.append(f"Unemployment {out['unemployment']:.1f}% — labor slack visible")
        elif out["unemployment"] < 4:
            flags.append(f"Unemployment {out['unemployment']:.1f}% — tight labor market")
    if out.get("fed_funds") is not None:
        if out["fed_funds"] > 5:
            flags.append(f"Fed funds {out['fed_funds']:.2f}% — restrictive policy regime")
        elif out["fed_funds"] < 2:
            flags.append(f"Fed funds {out['fed_funds']:.2f}% — accommodative policy")

    if stale_series:
        names = ", ".join(f"{s['series']} ({s['date'] or '?'}, {s['age_days']}d)"
                          for s in stale_series)
        flags.append(f"⚠️ STALE MACRO DATA: {names} — newest datapoint past "
                     f"its publication cadence; do not read as current.")

    out["regime_flags"] = flags
    return out


def macro_summary() -> str:
    """Plain-text summary of the macro snapshot — Telegram-ready."""
    s = macro_snapshot()
    if "_error" in s:
        return f"[MACRO] ERROR: {s['_error']}"
    lines = ["[MACRO SNAPSHOT]"]
    def _fmt(label: str, key: str, suffix: str = "") -> None:
        v = s.get(key)
        if v is None:
            lines.append(f"  {label:<24} —")
        elif isinstance(v, (int, float)):
            lines.append(f"  {label:<24} {v:.2f}{suffix}")
        else:
            lines.append(f"  {label:<24} {v}")
    _fmt("Fed funds rate:",       "fed_funds",          "%")
    _fmt("10y Treasury:",          "ust_10y",            "%")
    _fmt("2y Treasury:",           "ust_2y",             "%")
    _fmt("10y-2y spread:",         "ust_10y_2y_spread",  "pp")
    _fmt("CPI YoY:",               "cpi_yoy_yoy_pct",    "%")
    _fmt("Core CPI YoY:",          "core_cpi_yoy_pct",   "%")
    _fmt("Unemployment:",          "unemployment",       "%")
    _fmt("10y breakeven inflation:", "breakeven_10y",    "%")
    _fmt("VIX:",                    "vix",                "")
    _fmt("Real GDP growth (q):",   "gdp_growth",         "%")
    if s.get("regime_flags"):
        lines.append("")
        lines.append("Regime flags:")
        for f in s["regime_flags"]:
            lines.append(f"  • {f}")
    if s.get("errors"):
        lines.append("")
        lines.append(f"({len(s['errors'])} series unavailable)")
    return "\n".join(lines)


# ─── Step 28B: macro history helpers for institutional renderer ──────────
#
# The Step 28B MACRO REGIME block in the Telegram audit shows each series
# with an interpretive parenthetical: (last move: -25bp Apr 2026),
# (un-inverted Jan 2026), (rising trend), etc. These derivations need
# the observations history, not just the latest value.
#
# Helpers below are pure-data: take an observations list (newest-first
# per fred_series's sort_order=desc) and return the interpretive token.
# They're called from macro_snapshot_28b() which extends macro_snapshot()
# with the extra fields.
#
# All helpers tolerate missing/short series gracefully -> None.


def _fred_last_move(observations: list[dict],
                     min_delta: float = 0.05) -> dict | None:
    """Find the most recent meaningful change in the series.

    Walks observations newest-first looking for the first prior value
    that differs from the latest by >= min_delta. Returns:
      {"size": float (delta, positive=up), "date": ISO date, "from": prior_value}
    or None if no such change found within the observation window.
    """
    if not observations or len(observations) < 2:
        return None
    latest = observations[0].get("value")
    if latest is None:
        return None
    for prior in observations[1:]:
        pv = prior.get("value")
        if pv is None:
            continue
        delta = latest - pv
        if abs(delta) >= min_delta:
            return {
                "size": round(delta, 4),
                "date": prior.get("date", ""),
                "from": round(pv, 4),
            }
    return None


def _fred_un_inverted_date(observations: list[dict]) -> str | None:
    """For ust_10y_2y_spread: walk newest-first to find the most recent
    sign transition from <= 0 to > 0 (un-inversion). Returns the ISO
    date of the FIRST observation where the curve un-inverted, or None
    if currently inverted or never inverted in the window.
    """
    if not observations or len(observations) < 2:
        return None
    latest_v = observations[0].get("value")
    if latest_v is None or latest_v <= 0:
        return None  # currently inverted -- no un-invert date applies
    # Walk newest-first: find the latest observation where value flipped
    # from <=0 to >0. The first positive after a negative is the un-invert date.
    un_invert_date = None
    for i in range(len(observations) - 1):
        cur = observations[i].get("value")
        prev = observations[i + 1].get("value")
        if cur is None or prev is None:
            continue
        if cur > 0 and prev <= 0:
            un_invert_date = observations[i].get("date", "")
            break
    return un_invert_date


def _fred_trend(observations: list[dict], window: int = 3,
                 sticky_band: float = 0.1) -> str | None:
    """Last `window` observations slope. Returns "rising", "falling",
    "sticky", or None if insufficient data.

    sticky_band: absolute change less than this between newest and
    oldest in the window -> "sticky" (no meaningful direction).
    """
    if not observations or len(observations) < window:
        return None
    pts = [o.get("value") for o in observations[:window]]
    if any(p is None for p in pts):
        return None
    newest = pts[0]
    oldest = pts[-1]
    delta = newest - oldest
    if abs(delta) < sticky_band:
        return "sticky"
    return "rising" if delta > 0 else "falling"


def macro_snapshot_28b() -> dict:
    """Step 28B extended macro snapshot. Wraps macro_snapshot() and
    enriches with:

      - fed_funds_last_move: {size, date, from} or None
      - ust_10y_2y_spread_un_inverted_date: ISO date or None
      - cpi_yoy_trend: "rising"|"falling"|"sticky"|None
      - unemployment_trend: "rising"|"falling"|"sticky"|None

    For ust_10y_2y_spread, performs an additional fred_series fetch
    at count=730 (~2yr daily lookback) to reach a plausible un-invert
    date. Other series use the base count from macro_snapshot.

    Existing keys from macro_snapshot are preserved unchanged. New
    callers (Step 28B renderer) read the new keys; old callers
    (existing CLI, scheduled jobs) ignore them.
    """
    base = macro_snapshot()
    if "_error" in base:
        return base

    # 1. Fed funds last move. Pull observations history.
    try:
        ff = fred_series("DFF", count=180)  # ~6mo daily window
        obs = ff.get("observations", []) if isinstance(ff, dict) else []
        base["fed_funds_last_move"] = _fred_last_move(obs, min_delta=0.05)
    except Exception:
        base["fed_funds_last_move"] = None

    # 2. 10y-2y un-inverted date. Bump count for ~2yr daily lookback.
    try:
        sp = fred_series("T10Y2Y", count=730)
        obs = sp.get("observations", []) if isinstance(sp, dict) else []
        base["ust_10y_2y_spread_un_inverted_date"] = _fred_un_inverted_date(obs)
    except Exception:
        base["ust_10y_2y_spread_un_inverted_date"] = None

    # 3. CPI trend (last 3 monthly observations).
    try:
        cpi = fred_series("CPIAUCSL", count=14)
        obs = cpi.get("observations", []) if isinstance(cpi, dict) else []
        # CPI is a level, not a rate -- compute YoY-adjacent slope from
        # the last 3 monthly readings.
        base["cpi_yoy_trend"] = _fred_trend(obs, window=3, sticky_band=0.2)
    except Exception:
        base["cpi_yoy_trend"] = None

    # 4. Unemployment trend (last 3 monthly observations).
    try:
        ur = fred_series("UNRATE", count=14)
        obs = ur.get("observations", []) if isinstance(ur, dict) else []
        base["unemployment_trend"] = _fred_trend(obs, window=3, sticky_band=0.1)
    except Exception:
        base["unemployment_trend"] = None

    return base


FRED_TOOL_IMPLS: dict[str, Callable] = {
    "fred_series": fred_series,
    "macro_snapshot": macro_snapshot,
    "macro_summary": macro_summary,
    "macro_snapshot_28b": macro_snapshot_28b,
}

FRED_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "fred_series",
        "description": ("Fetch most-recent observations of a FRED series "
                         "(Fed funds, Treasuries, CPI, VIX, unemployment, etc.)."),
        "parameters": {
            "type": "object",
            "properties": {
                "series_id": {"type": "string",
                                "description": "FRED series ID, e.g. DFF, T10Y2Y, CPIAUCSL, VIXCLS"},
                "count": {"type": "integer",
                            "description": "Max observations (default 24)"},
            },
            "required": ["series_id"],
        },
    },
    {
        "name": "macro_snapshot",
        "description": ("Consolidated macro snapshot — Fed funds, yield "
                         "curve, CPI YoY, unemployment, breakeven inflation, "
                         "VIX, GDP growth. Returns regime flags interpreting "
                         "the data."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "macro_summary",
        "description": "Plain-text Telegram-ready macro summary.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]

__all__ = [
    "configure",
    "fred_series",
    "macro_snapshot",
    "macro_summary",
    "FRED_TOOL_IMPLS",
    "FRED_TOOL_SCHEMAS",
    "FRED_API_KEY",
]
