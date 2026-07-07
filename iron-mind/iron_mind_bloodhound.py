"""
iron_mind_bloodhound.py — the CAPEX/R&D BLOODHOUND (leading indicator of a bleeding moat)

ROIC is a LAGGING indicator. By the time the 5-year-average grade rolls over, the moat
has been bleeding for years. The earliest tell is capital efficiency: a company spending
disproportionately MORE capex just to hold revenue/returns — capex intensity rising while
ROIC and the cash-return on each capex dollar fall. The Bloodhound catches that TREND the
trailing-average grade masks.

It is built for THIS book's exact failure mode: an 86%-AI concentration in a historic
capex super-cycle. The risk isn't a price crash — it's the AI capex ballooning while the
incremental returns on it quietly compress. The Bloodhound separates GOOD growth capex
(spend up, revenue accelerating, returns intact -> BUILDING) from BAD defensive capex
(spend up, growth/returns falling -> BLEEDING). Live MSFT: capex/rev 10.8%->22.9%, ROIC
98%->36%, OCF/capex 3.9x->2.1x -> a CAPITAL-INTENSITY WARNING the B grade never showed.

TOTAL INNOVATION INTENSITY (2026-06-19): the signal is (capex + R&D) / revenue, not
capex alone. For software/AI names the cash thrown into the furnace is mostly R&D (AI
models, engineering talent) -- a capex-only model misses half of it. R&D is pulled from
SEC XBRL (ResearchAndDevelopmentExpense, already in the per-year rows as rd_expense).
The verdict reports the capex vs R&D split so you see which furnace is burning.
Custom-extension R&D: a few filers tag R&D under a company extension the companyfacts
API strips -- notably AMZN's ~$80-110B "Technology and infrastructure"
(amzn:TechnologyAndInfrastructureExpense). iron_mind_sec now parses these straight from
the 10-K inline-XBRL (_CUSTOM_RD_CONCEPTS + _xbrl_extension_annual), so AMZN's furnace
is fully visible (innovation 25%->34% of revenue, was 18% capex-only). Leading years
with missing R&D (untagged old filings) are trimmed so the slope isn't inflated. Live 2026-06-19: META
innovation 39%->63% of revenue (capex 35% + R&D 28%) yet BUILDING (ROIC holding) -- the
true furnace size capex-only missed; MSFT WARNING is capex-driven (R&D disciplined);
NVDA R&D intensity FALLING (operating leverage); AMZN capex-only (R&D untagged).

Public API
==========
  configure(sec_module, log_fn)
  capex_bloodhound(ticker) -> dict      # the leading-indicator verdict
  CAPEX_BLOODHOUND_TOOL_IMPLS / _SCHEMAS
"""

from __future__ import annotations

import math
from typing import Callable


def _fin(x) -> bool:
    """True iff x is a real, finite number (rejects None, NaN, inf)."""
    return isinstance(x, (int, float)) and math.isfinite(x)

SEC = None
_LOG: Callable = lambda *_a, **_kw: None

# Thresholds (pp = percentage points over the window).
_MIN_YEARS = 4
_INTENSITY_RISE_PP = 3.0     # capex/revenue up >= this over the window = materially more capital-hungry
_ROIC_FALL_PP = 10.0         # ROIC down >= this = returns compressing
_EFF_FALL_FRAC = 0.20        # OCF-per-capex down >= 20% = each capex dollar earns less
_DECEL_GROWTH = 8.0          # latest yoy revenue growth below this AND decelerating = stalling


def configure(*, sec_module=None, log_fn=None):
    global SEC, _LOG
    if sec_module is not None:
        SEC = sec_module
    if log_fn is not None:
        _LOG = log_fn


def _slope_pp(series: list[float]) -> float:
    """Latest minus oldest (series is oldest->newest)."""
    return series[-1] - series[0] if len(series) >= 2 else 0.0


def capex_bloodhound(ticker: str) -> dict:
    """Leading-indicator read on capital efficiency. Verdict:
      BLEEDING_MOAT          — capex intensity up + ROIC down + revenue stalling (defensive spend)
      CAPITAL_INTENSITY_WARNING — capex intensity up sharply + ROIC down, but revenue still growing
                                  (returns compressing; is the capex earning? WATCH)
      BUILDING               — capex up but revenue accelerating + returns intact (good growth capex)
      STABLE                 — no material capital-efficiency drift
      insufficient_data      — <4 usable years
    """
    if SEC is None:
        return {"ok": False, "error": "SEC layer not configured"}
    ticker = (ticker or "").upper().strip()
    try:
        r = SEC.xbrl_capital_allocation(ticker, years=6)
    except Exception as e:
        return {"ok": False, "error": f"xbrl fetch failed: {e}"}
    if not isinstance(r, dict) or r.get("_error"):
        return {"ok": False, "error": (r or {}).get("_error", "no data")}
    rows = r.get("years") or []
    # oldest -> newest, only fully-usable years. _fin() rejects NaN/inf as well as
    # None -- a single NaN cell otherwise makes every `nan >= threshold` False and
    # silently collapses the verdict to STABLE (a bleeder masked by one bad cell).
    rows = [y for y in rows if _fin(y.get("revenue")) and (y.get("revenue") or 0) > 0
            and _fin(y.get("capex"))]
    rows = sorted(rows, key=lambda y: y.get("fiscal_year") or 0)   # oldest -> newest
    # Drop LEADING years with missing R&D (rd==0 while later years report rd>0). That's
    # almost always an untagged old year (e.g. custom-extension R&D only parsed from
    # recent 10-Ks, like AMZN), NOT a true zero -- including it would inflate the
    # innovation-intensity slope. A genuinely no-R&D company reads 0 in ALL years (no trim).
    if any((y.get("rd_expense") or 0) > 0 for y in rows):
        while len(rows) > _MIN_YEARS and (rows[0].get("rd_expense") or 0) == 0:
            rows.pop(0)
    if len(rows) < _MIN_YEARS:
        return {"ok": True, "ticker": ticker, "verdict": "insufficient_data",
                "note": f"only {len(rows)} usable years"}

    # TOTAL INNOVATION INTENSITY = (capex + R&D) / revenue. For software/AI names the
    # cash thrown into the furnace is mostly R&D (AI models, eng talent), invisible to a
    # capex-only model. capex_intensity + rd_intensity are kept for attribution.
    capex_int = [abs(y["capex"]) / y["revenue"] * 100 for y in rows]
    rd_int = [((y.get("rd_expense") or 0) if _fin(y.get("rd_expense")) else 0) / y["revenue"] * 100
              for y in rows]
    intensity = [c + r for c, r in zip(capex_int, rd_int)]                     # innovation/rev %
    spend = [abs(y["capex"]) + ((y.get("rd_expense") or 0) if _fin(y.get("rd_expense")) else 0)
             for y in rows]                                                    # total innovation $
    roic = [y.get("roic") for y in rows if _fin(y.get("roic"))]                # NaN/None excluded
    eff = [((y.get("operating_cash_flow") or 0) / s)                          # OCF per innovation $
           for y, s in zip(rows, spend) if s > 0 and _fin(y.get("operating_cash_flow"))]
    revs = [y["revenue"] for y in rows]
    growth = [(revs[i] / revs[i - 1] - 1) * 100 for i in range(1, len(revs))]  # yoy %

    # Innovation-intensity SLOPE must not be manufactured by untagged-zero R&D years
    # (a custom-extension filer whose old years have no tagged R&D): if either slope
    # endpoint lacks tagged R&D, measure the rise on capex-only intensity so a 0->huge
    # R&D jump that is purely a data artifact can't fabricate a WARNING.
    if rd_int and rd_int[0] > 0 and rd_int[-1] > 0:
        intensity_rise = round(_slope_pp(intensity), 1)
    else:
        intensity_rise = round(_slope_pp(capex_int), 1)
    roic_fall = round((roic[0] - roic[-1]), 1) if len(roic) >= 2 else 0.0
    eff_fall_frac = round((eff[0] - eff[-1]) / eff[0], 2) if len(eff) >= 2 and eff[0] else 0.0
    latest_growth = round(growth[-1], 1) if growth else 0.0
    decelerating = bool(len(growth) >= 2 and growth[-1] < growth[0])

    intensity_up = intensity_rise >= _INTENSITY_RISE_PP
    roic_down = roic_fall >= _ROIC_FALL_PP
    eff_down = eff_fall_frac >= _EFF_FALL_FRAC
    stalling = latest_growth < _DECEL_GROWTH and decelerating

    # ROIC actually FALLING is the required primary trigger. OCF/capex falling alone is
    # NOT enough -- it naturally dips during a healthy growth-capex ramp (spend leads
    # the cash it will generate), so triggering on it would false-flag good investment.
    _mix = f"(capex {capex_int[-1]:.0f}% + R&D {rd_int[-1]:.0f}%)"
    if intensity_up and roic_down:
        if stalling:
            verdict = "BLEEDING_MOAT"
            note = (f"Innovation intensity (capex+R&D) +{intensity_rise:.0f}pp (to {intensity[-1]:.0f}% "
                    f"of revenue {_mix}), ROIC -{roic_fall:.0f}pp, and revenue STALLING "
                    f"({latest_growth:.0f}% yoy, decelerating) -- spending more to grow less. The moat "
                    f"may be bleeding; a leading thesis-break signal, ahead of the trailing grade.")
        else:
            verdict = "CAPITAL_INTENSITY_WARNING"
            note = (f"Innovation intensity (capex+R&D) +{intensity_rise:.0f}pp (to {intensity[-1]:.0f}% "
                    f"of revenue {_mix}), ROIC -{roic_fall:.0f}pp, OCF/innovation$ -{int(eff_fall_frac*100)}% "
                    f"-- returns compressing even though revenue still grows ({latest_growth:.0f}% yoy). "
                    f"The spend hasn't earned yet; WATCH incremental ROIC -- the 5y-avg grade masks this.")
    elif intensity_up and not roic_down and latest_growth >= _DECEL_GROWTH:
        verdict = "BUILDING"
        note = (f"Innovation intensity +{intensity_rise:.0f}pp {_mix} but ROIC holding ({roic[-1]:.0f}%) "
                f"and revenue still compounding ({latest_growth:.0f}% yoy) -- healthy growth investment, "
                f"not a bleed.")
    else:
        verdict = "STABLE"
        note = (f"Innovation intensity {intensity[-1]:.0f}% of revenue {_mix}, ROIC {roic[-1]:.0f}% "
                f"-- no material capital-efficiency drift.")

    return {
        "ok": True, "ticker": ticker, "verdict": verdict,
        "innovation_intensity_pct": [round(x, 1) for x in intensity],
        "capex_intensity_pct": [round(x, 1) for x in capex_int],
        "rd_intensity_pct": [round(x, 1) for x in rd_int],
        "roic_series": roic,
        "ocf_per_innovation": [round(x, 1) for x in eff],
        "revenue_growth_yoy": [round(g, 1) for g in growth],
        "intensity_rise_pp": intensity_rise,
        "roic_fall_pp": roic_fall,
        "ocf_per_capex_fall_frac": eff_fall_frac,
        "latest_revenue_growth_pct": latest_growth,
        "years": [y.get("fiscal_year") for y in rows],
        "note": note,
        "leading_flag": verdict in ("BLEEDING_MOAT", "CAPITAL_INTENSITY_WARNING"),
    }


CAPEX_BLOODHOUND_TOOL_IMPLS: dict[str, Callable] = {
    "capex_bloodhound": capex_bloodhound,
}

CAPEX_BLOODHOUND_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "capex_bloodhound",
        "description": ("LEADING indicator of a bleeding moat: tracks TOTAL INNOVATION "
                         "INTENSITY = (capex + R&D)/revenue, ROIC trajectory, and OCF-per-"
                         "innovation-dollar over 5-6 years to catch capital efficiency "
                         "deteriorating BEFORE the trailing-average grade rolls over. Captures "
                         "R&D-heavy software/AI names (META/MSFT pour tens of billions into AI "
                         "R&D), not just physical capex. Verdict: BLEEDING_MOAT / "
                         "CAPITAL_INTENSITY_WARNING / BUILDING (good growth spend) / STABLE, with "
                         "the capex-vs-R&D split. Use on any holding to see if the spend is "
                         "earning or the moat is quietly bleeding."),
        "parameters": {"type": "object",
                       "properties": {"ticker": {"type": "string"}},
                       "required": ["ticker"]},
    },
]
