"""
iron_mind_valuation.py — Phase 2A.29.7.

Discounted cash flow (DCF) and reverse-DCF math for absolute fair-value
analysis. Augments the compounder engine's dimension 6 (which was
"FCF yield vs own 5-yr median" — relative valuation only) with
absolute fair-value math.

The catch the engine couldn't catch before
============================================
A name can have a high composite (great business) but trade at 35x
sales because the market has priced in 15 years of 20% growth. The
6-dim composite returns the right "yes this is quality" answer but
doesn't tell you the price is wrong.

Reverse-DCF inverts: given the current price and the historical FCF
CAGR, what FCF growth rate is the market IMPLYING? If the implied
growth rate is wildly above the historical, the name is priced for
perfection — even an A+ business is a bad buy at the wrong price.

Inputs (all from existing FMP / XBRL data)
==========================================
- 5-yr FCF series (from fmp_capital_allocation or xbrl_capital_allocation)
- Current price (from fmp_historical_prices most-recent close)
- Shares outstanding (from FMP profile or XBRL diluted shares)

Outputs
=======
dcf_fair_value(ticker, growth_yrs=10, terminal_growth=2.5, wacc=8.5)
    Forward FCF projection + terminal value, discounted to NPV.
    Returns {fair_value_low, fair_value_mid, fair_value_high,
             current_price, discount_pct, evidence}.

reverse_dcf(ticker, current_price=None)
    Solve for the FCF CAGR the current price implies, given:
      - 10-year projection window
      - Same WACC + terminal growth assumptions as forward DCF
    Returns {implied_fcf_cagr, historical_fcf_cagr_5y, delta_pct,
             verdict, evidence}.

valuation_summary(ticker) — Telegram-formatted plain text.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

import iron_mind_freshness as _FRESH  # shared data-age staleness chokepoint

PACIFIC = ZoneInfo("America/Los_Angeles")

try:
    import iron_mind_finance as FIN
except ImportError:
    FIN = None
try:
    import iron_mind_sec as SEC
except ImportError:
    SEC = None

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


# ════════════════════════════════════════════════════════════════
# Helpers: pull FCF series + current price + shares outstanding
# ════════════════════════════════════════════════════════════════

def _get_fcf_series(ticker: str,
                    years: int = 5) -> tuple[list[float] | None, str | None]:
    """Pull FCF (most-recent first) from fmp_capital_allocation or
    xbrl_capital_allocation fallback. Returns (fcfs, as_of) where as_of is
    the newest fiscal period END date (e.g. "2025-08-28") used by the
    caller's freshness gate, or (None, None) if unavailable. Values are
    dollars (already in absolute terms)."""
    if FIN is None:
        return None, None
    # [FMP-OPT] SEC XBRL first (free), fmp_capital_allocation fallback (paid)
    cap = None
    if SEC is not None:
        try:
            cap = SEC.xbrl_capital_allocation(ticker, years=years)
            if isinstance(cap, dict) and "_error" in cap:
                cap = None
        except Exception:
            cap = None
    if cap is None:
        cap = FIN.fmp_capital_allocation(ticker, years=years)
    if isinstance(cap, dict) and "_error" in cap:
        return None, None
    # CURRENCY GUARD (2026-06-16): FCF here is in the filer's reporting currency,
    # but the DCF compares it to a USD price -> a non-USD filer (TSM=TWD ~32:1,
    # ASML=EUR) yields a ~30x fake discount = a false BUY. Refuse rather than emit
    # a poisoned number; the compounder grade still covers foreign names.
    if isinstance(cap, dict) and cap.get("reporting_currency", "USD") != "USD":
        return None, None
    rows = cap.get("years") or []
    if not rows:
        return None, None
    # rows are newest-first; the period END date gates data-age (the
    # 2026-06-03 MU miss was a DCF-grade input 33 months stale).
    as_of = rows[0].get("date") or rows[0].get("fiscal_year")
    fcfs = [r.get("fcf", 0) or 0 for r in rows]
    fcfs = [f for f in fcfs if isinstance(f, (int, float))]
    return (fcfs or None), (str(as_of) if as_of else None)


def _get_current_price(ticker: str) -> float | None:
    """Most-recent close from fmp_historical_prices. None on failure OR if
    the newest bar is older than a few days -- the 2026-06-12 MEDP bug served
    IPO-week 2016 bars as 'current' and every DCF verdict downstream was
    garbage. A missing price is honest; a ten-year-old one is poison."""
    if FIN is None:
        return None
    bars = FIN.fmp_historical_prices(ticker, days=5)
    if not (isinstance(bars, dict) and "_error" in bars):
        import iron_mind_freshness as FRESH
        for b in (bars.get("bars") or []):
            c = b.get("close")
            if not c:
                continue
            # The current-price leg of a live margin-of-safety must be FRESH: a week-old
            # close can move a name 10%+ and flip an under/over-valued call. assess() counts
            # CALENDAR days, so the floor must clear a Monday-holiday weekend (Fri close read
            # Tuesday = 4 cal days) or DCF grading would false-reject ~6 Tuesdays/yr. 4 is the
            # tightest window that survives that gap; it still catches the MEDP ancient-bar
            # class (months old) and any genuinely dark/frozen feed. (7d->4d, 2026-07-02.)
            if FRESH.assess(b.get("date"), 4)["stale"]:
                return None   # newest usable FMP bar is stale -- fail
                              # closed (MEDP IPO-bar guard), NO cascade to a
                              # source that might reuse the same stale bar
            try:
                return float(c)
            except Exception:
                continue
    # Phase 2A.43.1 — FMP errored or returned no usable bar (the
    # FMP-tier-block case). Cascade to the shared live-price chain
    # (reconcile → Robinhood) instead of nulling the whole DCF. reconcile's
    # FMP leg also errors here, so it falls to Finviz/broker — all fresh.
    try:
        px, _src = FIN.live_price(ticker)
        if px and px > 0:
            return float(px)
    except Exception:
        pass
    return None


def _get_shares_outstanding(ticker: str) -> tuple[float | None, str | None]:
    """Diluted shares outstanding from FMP capital allocation's most recent year.
    Returns (shares, as_of) where as_of is that row's fiscal period-END date so the
    caller can freshness-gate it — a heavy repurchaser's share count moves materially
    year to year, so a stale count silently distorts per-share fair value. (None, None)
    on failure."""
    if FIN is None:
        return None, None
    cap = FIN.fmp_capital_allocation(ticker, years=2)
    if isinstance(cap, dict) and "_error" in cap:
        return None, None
    rows = cap.get("years") or []
    if not rows:
        return None, None
    as_of = rows[0].get("date") or (str(rows[0].get("fiscal_year"))
                                    if rows[0].get("fiscal_year") else None)
    return (rows[0].get("diluted_shares") or None), as_of


def _compute_cagr(latest: float, oldest: float, n_periods: int) -> float | None:
    """Compute the compound annual growth rate over n_periods. Returns
    a decimal (0.12 = 12% CAGR). Handles negative / zero start gracefully."""
    if oldest <= 0 or latest <= 0 or n_periods <= 0:
        return None
    try:
        return (latest / oldest) ** (1 / n_periods) - 1
    except Exception:
        return None


def _fcf_lumpiness(fcfs: list) -> float | None:
    """Coefficient of variation of the FCF series (stdev/mean). The endpoint CAGR
    is a TWO-POINT read — a single lumpy year (patent settlements, one-off asset
    sales, a COVID snapback) at either end distorts it, so a 'deep margin of
    safety' can be an artifact of spiky income, not a durable growth rate. 2026-07-06,
    the Forge's IDCC veto: IDCC per-year FCF conversion ran 130/74/98/302/231% and
    nothing flagged it. CoV >~0.55 = the delivered-growth number is unreliable; the
    verdict must say so instead of presenting a clean bargain. Returns None if the
    series can't be measured."""
    xs = [x for x in (fcfs or []) if isinstance(x, (int, float))]
    if len(xs) < 3:
        return None
    mean = sum(xs) / len(xs)
    if mean <= 0:
        return None
    var = sum((x - mean) ** 2 for x in xs) / len(xs)
    return (var ** 0.5) / mean


_FCF_LUMPY_COV = 0.55   # above this, the FCF series is too spiky to trust an endpoint CAGR


# ════════════════════════════════════════════════════════════════
# Forward DCF — project FCF + terminal value, discount to NPV
# ════════════════════════════════════════════════════════════════

def dcf_fair_value(ticker: str, *,
                    growth_yrs: int = 10,
                    terminal_growth_pct: float = 2.5,
                    wacc_pct: float = 8.5,
                    growth_pct: float | None = None) -> dict:
    """Project FCF forward `growth_yrs` years, add a terminal value,
    discount to NPV at `wacc_pct`. Returns a fair-value bracket.

    Args:
      ticker: e.g. "MSFT"
      growth_yrs: explicit projection window (default 10)
      terminal_growth_pct: perpetual growth after year `growth_yrs` (2.5% = long-run GDP)
      wacc_pct: weighted average cost of capital discount rate (8.5% = mid-equity-premium)
      growth_pct: override the FCF growth assumption (default: use 5-yr historical CAGR)

    Returns:
      {
        ticker, current_price, fair_value_low, fair_value_mid,
        fair_value_high, discount_pct, growth_pct_used,
        historical_fcf_cagr_5y, evidence, terminal_value_pct,
        _fetched_at,
      }
      or {"_error": str}.

    Methodology:
      - Pull 5-yr FCF series. Compute 5-yr CAGR.
      - If growth_pct not provided, use the historical CAGR
        clamped to [-5%, 25%] (caps fantasy-growth assumptions).
      - Project FCF year-by-year using the growth assumption.
      - Terminal value = year-10 FCF * (1 + terminal_growth) / (wacc - terminal_growth).
      - Discount all cash flows to PV at wacc.
      - Divide enterprise value by shares outstanding.
      - Bracket: low = -20% growth, mid = baseline, high = +20% growth.
    """
    # Gordon terminal value diverges (or goes negative -> garbage fair value of 0)
    # when wacc <= terminal growth. Reject explicitly instead of silently
    # returning fair value 0 / -100% discount (2026-06-16 valuation red-team).
    if wacc_pct <= terminal_growth_pct:
        return {"_error": (f"invalid DCF inputs: wacc {wacc_pct}% must exceed terminal "
                           f"growth {terminal_growth_pct}% (Gordon model diverges)")}
    fcfs, as_of = _get_fcf_series(ticker, years=5)
    if not fcfs or len(fcfs) < 2:
        return {"_error": f"insufficient FCF history for {ticker}"}
    # Data-age gate: a fair value built on a stale FCF series is the exact
    # MU failure class (graded on 33-mo-old fiscals). Fail closed via the
    # _error sentinel so every downstream caller refuses the number.
    fr = _FRESH.assess_class(as_of, "fiscal_annual")
    if fr["stale"]:
        return {"_error": (f"STALE_DATA: newest FCF datapoint for {ticker} "
                           f"is {fr['data_as_of'] or 'unknown'} "
                           f"({fr['reason']}) — refusing to emit a fair value "
                           f"on stale fiscals"),
                "ticker": ticker, "stale": True,
                "data_as_of": fr["data_as_of"],
                "data_age_days": fr["data_age_days"]}
    price = _get_current_price(ticker)
    shares, shares_as_of = _get_shares_outstanding(ticker)
    if not price or not shares or shares <= 0:
        return {"_error": (f"missing price or shares: "
                            f"price={price} shares={shares}")}
    # Source-split guard: FCF (cash-flow-statement) and shares (capital-allocation) come
    # from DIFFERENT FMP endpoints. The FCF leg is freshness-gated above; the shares leg
    # must be too, or a fresh FCF value divides by a stale share count — for an active
    # buyback name a 2-yr-old count overstates per-share fair value. Fail closed the same
    # way. (2026-07-02.)
    sfr = _FRESH.assess_class(shares_as_of, "fiscal_annual")
    if sfr["stale"]:
        return {"_error": (f"STALE_DATA: diluted share count for {ticker} "
                           f"is {sfr['data_as_of'] or 'unknown'} ({sfr['reason']}) — "
                           f"refusing to emit a per-share fair value on a stale share count"),
                "ticker": ticker, "stale": True,
                "data_as_of": sfr["data_as_of"],
                "data_age_days": sfr["data_age_days"]}

    # fcfs is newest-first. Year-1 latest, year-N oldest.
    latest_fcf = fcfs[0]
    oldest_fcf = fcfs[-1]
    historical_cagr = _compute_cagr(latest_fcf, oldest_fcf, len(fcfs) - 1)
    if historical_cagr is None:
        historical_cagr = 0.05  # 5% default if FCF history is non-positive
    # Cap the assumption: nothing real grows at >25% sustainably.
    growth = (growth_pct / 100.0 if growth_pct is not None
               else max(-0.05, min(0.25, historical_cagr)))
    wacc = wacc_pct / 100.0
    term_g = terminal_growth_pct / 100.0

    def _npv(growth_rate: float) -> float:
        """Project FCF + terminal value, return per-share NPV."""
        if latest_fcf <= 0:
            return 0.0
        npv = 0.0
        fcf_current = latest_fcf
        for year in range(1, growth_yrs + 1):
            fcf_current = fcf_current * (1 + growth_rate)
            npv += fcf_current / ((1 + wacc) ** year)
        # Terminal value (Gordon growth) discounted to today.
        if wacc <= term_g:
            return 0.0  # ill-defined — bail
        terminal_fcf = fcf_current * (1 + term_g)
        terminal_value = terminal_fcf / (wacc - term_g)
        npv += terminal_value / ((1 + wacc) ** growth_yrs)
        return npv

    enterprise_value_mid = _npv(growth)
    enterprise_value_low = _npv(growth - 0.02)   # -2pp = bear case
    enterprise_value_high = _npv(growth + 0.02)  # +2pp = bull case

    fair_mid = enterprise_value_mid / shares
    fair_low = enterprise_value_low / shares
    fair_high = enterprise_value_high / shares

    # Compute terminal value contribution % (sanity check — if terminal
    # dominates, our growth assumption is doing too much work).
    if enterprise_value_mid > 0:
        fcf_year_n = latest_fcf * ((1 + growth) ** growth_yrs)
        terminal_value = ((fcf_year_n * (1 + term_g) / (wacc - term_g))
                           if wacc > term_g else 0)
        terminal_pv = terminal_value / ((1 + wacc) ** growth_yrs)
        terminal_pct = (terminal_pv / enterprise_value_mid * 100
                         if enterprise_value_mid > 0 else 0)
    else:
        terminal_pct = 0

    discount = ((fair_mid / price) - 1) * 100 if price > 0 else 0
    evidence = (f"5y FCF CAGR={historical_cagr*100:+.1f}%, "
                 f"assumed={growth*100:+.1f}%, WACC={wacc_pct:.1f}%, "
                 f"terminal_g={terminal_growth_pct:.1f}%, "
                 f"terminal_value={terminal_pct:.0f}% of EV")
    return {
        "ticker": ticker.upper(),
        "current_price": round(price, 2),
        "fair_value_low": round(fair_low, 2),
        "fair_value_mid": round(fair_mid, 2),
        "fair_value_high": round(fair_high, 2),
        "discount_pct": round(discount, 1),
        "growth_pct_used": round(growth * 100, 1),
        "historical_fcf_cagr_5y": round((historical_cagr or 0) * 100, 1),
        "terminal_value_pct": round(terminal_pct, 0),
        "wacc_pct": wacc_pct,
        "terminal_growth_pct": terminal_growth_pct,
        "evidence": evidence,
        "data_as_of": fr["data_as_of"],
        "data_age_days": fr["data_age_days"],
        "stale": False,
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }


# ════════════════════════════════════════════════════════════════
# Reverse DCF — solve for implied growth at current price
# ════════════════════════════════════════════════════════════════

def reverse_dcf(ticker: str, *,
                 current_price: float | None = None,
                 growth_yrs: int = 10,
                 terminal_growth_pct: float = 2.5,
                 wacc_pct: float = 8.5) -> dict:
    """Solve for the FCF growth rate the current price implies.

    Uses bisection: find growth_pct such that dcf_fair_value(growth_pct)
    == current_price. Returns the implied growth rate plus a verdict
    comparing it to historical FCF CAGR.

    Verdict logic:
      - implied > historical + 5pp → PRICED FOR PERFECTION (over-priced)
      - implied within +/-2pp of historical → FAIRLY PRICED
      - implied < historical - 5pp → MARKET DOUBTS BUSINESS (under-priced)

    Returns:
      {
        ticker, current_price, implied_fcf_cagr_pct,
        historical_fcf_cagr_5y_pct, delta_pct, verdict, evidence,
      }
      or {"_error": str}.
    """
    fcfs, as_of = _get_fcf_series(ticker, years=5)
    if not fcfs or len(fcfs) < 2:
        return {"_error": f"insufficient FCF history for {ticker}"}
    # Same data-age gate as dcf_fair_value: refuse to judge a price against
    # stale historical FCF (fail closed via _error sentinel).
    fr = _FRESH.assess_class(as_of, "fiscal_annual")
    if fr["stale"]:
        return {"_error": (f"STALE_DATA: newest FCF datapoint for {ticker} "
                           f"is {fr['data_as_of'] or 'unknown'} "
                           f"({fr['reason']}) — refusing a reverse-DCF verdict "
                           f"on stale fiscals"),
                "ticker": ticker, "stale": True,
                "data_as_of": fr["data_as_of"],
                "data_age_days": fr["data_age_days"]}
    if current_price is None:
        current_price = _get_current_price(ticker)
    if not current_price or current_price <= 0:
        return {"_error": f"missing current price for {ticker}"}
    shares, shares_as_of = _get_shares_outstanding(ticker)
    if not shares or shares <= 0:
        return {"_error": f"missing shares outstanding for {ticker}"}
    # Same source-split guard as the forward DCF: the shares leg is a different FMP
    # endpoint than the FCF leg and must be freshness-gated too. (2026-07-02.)
    sfr = _FRESH.assess_class(shares_as_of, "fiscal_annual")
    if sfr["stale"]:
        return {"_error": (f"STALE_DATA: diluted share count for {ticker} "
                           f"is {sfr['data_as_of'] or 'unknown'} ({sfr['reason']}) — "
                           f"refusing a reverse-DCF verdict on a stale share count"),
                "ticker": ticker, "stale": True,
                "data_as_of": sfr["data_as_of"],
                "data_age_days": sfr["data_age_days"]}

    latest_fcf = fcfs[0]
    if latest_fcf <= 0:
        return {"_error": f"{ticker} has non-positive latest FCF — "
                          f"reverse-DCF undefined"}
    oldest_fcf = fcfs[-1]
    historical_cagr = _compute_cagr(latest_fcf, oldest_fcf, len(fcfs) - 1)
    if historical_cagr is None:
        historical_cagr = 0.0

    wacc = wacc_pct / 100.0
    term_g = terminal_growth_pct / 100.0

    # LUMPY-GROWTH GUARD (2026-07-06, Forge IDCC veto): if the FCF series is spiky,
    # the ENDPOINT CAGR that anchors every margin-of-safety verdict is unreliable --
    # a discount read on lumpy settlement income is an artifact, not a bargain. Two
    # independent tells, flag on EITHER: (1) series CoV is high (spiky), OR (2) the
    # endpoint 5y CAGR wildly overstates the MEDIAN year-over-year growth (a single
    # settlement-spike endpoint dragging the two-point CAGR -- IDCC: endpoint 42.6%
    # vs a mid-teens median).
    _cov = _fcf_lumpiness(fcfs)
    _yoy = [(fcfs[i] / fcfs[i + 1] - 1)
            for i in range(len(fcfs) - 1)
            if isinstance(fcfs[i], (int, float)) and isinstance(fcfs[i + 1], (int, float))
            and fcfs[i + 1] > 0]
    # YoY-growth DISPERSION is the truest lumpiness tell: a growth rate that swings
    # +121/-26/+27/+99 (IDCC) is settlement-driven, not a compounder, so its endpoint
    # CAGR is meaningless. std of the YoY series > ~0.40 (a 40pp typical swing) = lumpy.
    _yoy_std = None
    if len(_yoy) >= 3:
        _m = sum(_yoy) / len(_yoy)
        _yoy_std = (sum((g - _m) ** 2 for g in _yoy) / len(_yoy)) ** 0.5
    _med_yoy = (sorted(_yoy)[len(_yoy) // 2] if _yoy else None)
    _endpoint_distorted = bool(_med_yoy is not None and historical_cagr is not None
                               and historical_cagr - _med_yoy > 0.15)     # one-way base effect
    _yoy_spiky = bool(_yoy_std is not None and _yoy_std > 0.40)            # bidirectional swings
    _lumpy = bool((_cov is not None and _cov > _FCF_LUMPY_COV) or _endpoint_distorted or _yoy_spiky)
    if _lumpy:
        _why = []
        if _cov is not None and _cov > _FCF_LUMPY_COV:
            _why.append(f"CoV {_cov:.2f}")
        if _yoy_spiky:
            _why.append(f"YoY swings +/-{_yoy_std*100:.0f}pp")
        if _endpoint_distorted:
            _why.append(f"endpoint {historical_cagr*100:+.0f}% vs median YoY {_med_yoy*100:+.0f}%")
        _lumpy_note = (f" [LUMPY FCF ({'; '.join(_why)}) -- delivered-growth base is spiky "
                       f"(settlement/one-off/base-effect), margin of safety is PROVISIONAL, "
                       f"not a clean discount]")
    else:
        _lumpy_note = ""

    # Data-age stamp shared by every (non-error) verdict branch below.
    _stamp = {"data_as_of": fr["data_as_of"],
              "data_age_days": fr["data_age_days"], "stale": False,
              "fcf_cov": (round(_cov, 3) if _cov is not None else None),
              "fcf_lumpy": _lumpy}

    def _per_share_value_at(growth: float) -> float:
        npv = 0.0
        fcf_current = latest_fcf
        for year in range(1, growth_yrs + 1):
            fcf_current = fcf_current * (1 + growth)
            npv += fcf_current / ((1 + wacc) ** year)
        if wacc <= term_g:
            return 0.0
        terminal_fcf = fcf_current * (1 + term_g)
        terminal_value = terminal_fcf / (wacc - term_g)
        npv += terminal_value / ((1 + wacc) ** growth_yrs)
        return npv / shares

    # Bisection over [-10%, +40%] growth space.
    low, high = -0.10, 0.40
    # Bound the search — if even +40% growth can't justify the price,
    # implied growth > 40% (unsustainable). Same for the low end.
    if _per_share_value_at(high) < current_price:
        return {
            "ticker": ticker.upper(),
            "current_price": round(current_price, 2),
            "implied_fcf_cagr_pct": ">40.0",
            "historical_fcf_cagr_5y_pct": round((historical_cagr or 0) * 100, 1),
            "delta_pct": None,
            "verdict": "EXTREME — implied growth > 40%/yr unsustainable",
            "evidence": (f"price ${current_price:.2f} implies > 40%/yr FCF "
                          f"growth for 10y; historical CAGR "
                          f"{(historical_cagr or 0)*100:+.1f}%"),
            **_stamp,
        }
    if _per_share_value_at(low) > current_price:
        return {
            "ticker": ticker.upper(),
            "current_price": round(current_price, 2),
            "implied_fcf_cagr_pct": "<-10.0",
            "historical_fcf_cagr_5y_pct": round((historical_cagr or 0) * 100, 1),
            "delta_pct": None,
            "verdict": ("DEEP DISCOUNT [PROVISIONAL — lumpy base] — implied growth < -10%/yr"
                        if _lumpy else "DEEP DISCOUNT — implied growth < -10%/yr"),
            "evidence": (f"price ${current_price:.2f} implies "
                          f"declining business; historical CAGR "
                          f"{(historical_cagr or 0)*100:+.1f}%" + _lumpy_note),
            **_stamp,
        }
    for _ in range(40):  # 40 iterations gives <0.01pp precision
        mid = (low + high) / 2
        v = _per_share_value_at(mid)
        if v < current_price:
            low = mid
        else:
            high = mid
    implied = (low + high) / 2
    delta = implied - (historical_cagr or 0)

    if delta * 100 > 5:
        verdict = ("PRICED FOR PERFECTION — implied growth materially "
                    "exceeds historical")
    elif delta * 100 < -5:
        # a "market doubts / undervalued" read is exactly where a lumpy base fakes a
        # bargain (the Forge IDCC veto) -- mark it provisional so it isn't cited as clean.
        verdict = (("MARKET DOUBTS [PROVISIONAL — lumpy base] — implied growth below historical"
                    if _lumpy else "MARKET DOUBTS — implied growth materially below historical"))
    else:
        verdict = "FAIRLY PRICED — implied growth near historical"

    evidence = (f"price ${current_price:.2f} on {shares/1e6:.0f}M shares "
                 f"implies {implied*100:+.1f}%/yr FCF growth for {growth_yrs}y. "
                 f"5y historical CAGR {(historical_cagr or 0)*100:+.1f}%. "
                 f"Delta {delta*100:+.1f}pp." + _lumpy_note)
    return {
        "ticker": ticker.upper(),
        "current_price": round(current_price, 2),
        "implied_fcf_cagr_pct": round(implied * 100, 1),
        "historical_fcf_cagr_5y_pct": round((historical_cagr or 0) * 100, 1),
        "delta_pct": round(delta * 100, 1),
        "verdict": verdict,
        "evidence": evidence,
        "wacc_pct": wacc_pct,
        "terminal_growth_pct": terminal_growth_pct,
        **_stamp,
        "_fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }


def valuation_summary(ticker: str) -> str:
    """Plain-text Telegram-ready summary combining forward DCF +
    reverse DCF for `ticker`."""
    fwd = dcf_fair_value(ticker)
    rev = reverse_dcf(ticker)
    lines = [f"[VALUATION {ticker.upper()}]"]
    if "_error" in fwd:
        lines.append(f"  DCF: ERROR — {fwd['_error']}")
    else:
        lines.append(f"  Current price: ${fwd['current_price']:.2f}")
        lines.append(f"  Fair value range: ${fwd['fair_value_low']:.2f} - "
                      f"${fwd['fair_value_high']:.2f} "
                      f"(mid ${fwd['fair_value_mid']:.2f})")
        lines.append(f"  Discount/premium vs mid: "
                      f"{fwd['discount_pct']:+.1f}%")
        lines.append(f"  DCF inputs: growth {fwd['growth_pct_used']:+.1f}%, "
                      f"WACC {fwd['wacc_pct']:.1f}%, "
                      f"terminal {fwd['terminal_growth_pct']:.1f}%")
        lines.append(f"  Terminal value: {fwd['terminal_value_pct']:.0f}% "
                      f"of total EV")
    if "_error" in rev:
        lines.append(f"  Reverse DCF: ERROR — {rev['_error']}")
    else:
        lines.append(f"  Implied growth (at current price): "
                      f"{rev['implied_fcf_cagr_pct']}%/yr")
        lines.append(f"  Historical 5y FCF CAGR: "
                      f"{rev['historical_fcf_cagr_5y_pct']:+.1f}%/yr")
        if rev.get("delta_pct") is not None:
            lines.append(f"  Delta: {rev['delta_pct']:+.1f}pp")
        lines.append(f"  Verdict: {rev['verdict']}")
    return "\n".join(lines)


VALUATION_TOOL_IMPLS: dict[str, Callable] = {
    "dcf_fair_value": dcf_fair_value,
    "reverse_dcf": reverse_dcf,
    "valuation_summary": valuation_summary,
}

VALUATION_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "dcf_fair_value",
        "description": (
            "Forward DCF fair-value bracket for a ticker. Projects FCF "
            "10 years forward using historical CAGR, adds a Gordon-growth "
            "terminal value, discounts at WACC. Returns "
            "{fair_value_low/mid/high, current_price, discount_pct, "
            "growth_pct_used, terminal_value_pct}. Use to check whether "
            "a quality compounder is reasonably priced."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "growth_yrs": {"type": "integer", "description": "default 10"},
                "wacc_pct": {"type": "number", "description": "default 8.5"},
                "terminal_growth_pct": {"type": "number",
                                          "description": "default 2.5"},
                "growth_pct": {"type": "number",
                                 "description": "override historical CAGR"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "reverse_dcf",
        "description": (
            "Reverse DCF: given current price, solve for the FCF growth "
            "rate the market is implying for the next 10 years. Compares "
            "to historical 5y CAGR. Returns 'PRICED FOR PERFECTION' if "
            "implied > historical + 5pp, 'FAIRLY PRICED' within ±5pp, "
            "'MARKET DOUBTS' if implied < historical - 5pp."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "current_price": {"type": "number",
                                    "description": "default: live price"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "valuation_summary",
        "description": ("Combined forward DCF + reverse DCF Telegram-ready "
                         "summary."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
]

__all__ = [
    "configure",
    "dcf_fair_value",
    "reverse_dcf",
    "valuation_summary",
    "VALUATION_TOOL_IMPLS",
    "VALUATION_TOOL_SCHEMAS",
]
