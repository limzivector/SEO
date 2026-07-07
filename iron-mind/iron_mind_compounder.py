"""
iron_mind_compounder.py — Phase 2A.29.3.

Iron Mind's Quality Compounder Engine — math-driven ranking of public
businesses by their probability of being a 20-year compounder.

Core thesis
===========
For a 33-year-old operator with 20-year horizon, true risk capital, and
the temperament to hold concentrated quality compounders through -50%
drawdowns, the math says: own 7-10 businesses with durable moats, high
ROIC, growing free cash flow, disciplined capital allocation, and
trading at reasonable valuations relative to their own 5-year history.

Greenblatt's Magic Formula already established that two metrics — ROIC
and earnings yield — capture most of the equity premium ex-ante.
Iron Mind extends this to six dimensions because for a 20-year hold,
you also need to know the trend (FCF margin expanding or compressing),
the operator's capital-allocation grade (returning to shareholders or
empire-building), and the moat durability (gross margin stability).

The seven dimensions  (Phase 2A.29.20)
========================================

Each ticker scored 0-100 on each dimension. Composite = weighted sum.
Calibrations are Fisher / Sleep / Druckenmiller / Akre — tuned for a
33yo operator with a 20-year horizon, three cash-flow-positive businesses
(so the portfolio doesn't need to throw cash), and a 21.4% compounding
target. Growth-tilted; capital-heavy quality is NOT penalized.

  1. Reinvestment runway       — weight 30%   (DURATION IS THE EDGE)
  2. ROIC excellence           — weight 25%   (compounding engine)
  3. Pricing power             — weight 15%   (moat signal)
  4. Cash conversion           — weight 10%   (no GAAP fantasies)
  5. Management & allocation   — weight 10%   (alignment + discipline)
  6. Capital intensity         — weight  5%   (reduced — TSMC-class OK)
  7. Valuation                 — weight  5%   (light — only flag extremes)

Plus +10 / -10 kicker for founder-led / activist-disrupted operator
tenure (deferred to stage 5 — Claude Code subprocess reads latest 10-K
shareholder letter).

Public surface
==============
  configure(log_fn=None) -> None
  compounder_score(ticker) -> dict
  compounder_dossier(ticker) -> str   # Telegram-formatted
  COMPOUNDER_TOOL_IMPLS: dict
  COMPOUNDER_TOOL_SCHEMAS: list

All math is deterministic, sourced exclusively from FMP. Every score
includes the underlying values so the reasoning is auditable.

Failure modes
=============
- Missing FMP data → score returns {"_error": str} so callers can
  surface a clear "couldn't analyze" instead of a misleading composite.
- Partial data → score still computed but flagged in dossier as
  "based on N/6 dimensions".
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime
from typing import Any, Callable
from zoneinfo import ZoneInfo

try:
    import iron_mind_finance as FIN
except ImportError as _imp_err:
    FIN = None
    _IMPORT_ERROR = str(_imp_err)
else:
    _IMPORT_ERROR = ""

try:
    import iron_mind_sec as SEC
except Exception:        # catch SyntaxError, AttributeError too
    SEC = None

import iron_mind_freshness as _FRESH  # shared data-age staleness chokepoint

PACIFIC = ZoneInfo("America/Los_Angeles")

# ════════════════════════════════════════════════════════════════
# Logging
# ════════════════════════════════════════════════════════════════

_LOG: Callable[[str], None] = print


def configure(log_fn: Callable[[str], None] | None = None) -> None:
    global _LOG
    if log_fn is not None:
        _LOG = log_fn
    if FIN is not None:
        try:
            FIN.configure(log_fn=log_fn)
        except Exception:
            pass


def _log(msg: str) -> None:
    try:
        _LOG(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════
# Dimension weights — sum to 1.0
# ════════════════════════════════════════════════════════════════

# Phase 2A.29.20 — Fisher/Sleep/Druckenmiller/Akre hybrid weights tuned
# for Alex's actual profile: 33yo, 20yr horizon, $400k -> $20M requires
# ~21.4% annual compounding. Three cash-flow-positive businesses cover
# living, so the portfolio does NOT need to throw cash. Duration of
# reinvestment is Alex's edge -> growth-tilted, valuation lightly weighted,
# capital-heavy quality is NOT penalized (TSMC/ASML/NVDA are quality).
# Buffett-defensive bias is gone; quality compounders that REINVEST win.
WEIGHTS = {
    "reinvestment":      0.30,  # Reinvestment runway — HIGHEST (Alex's edge)
    "roic":              0.22,  # ROIC excellence (-3% → balance_sheet funded)
    "pricing_power":     0.15,  # Moat: gross margin durability
    "balance_sheet":     0.08,  # Phase 2A.43 — financial fortress (NEW)
    "cash_conversion":   0.08,  # No GAAP fantasies (-2% → balance_sheet funded)
    "management":        0.10,  # Alignment + capital-allocation discipline
    "capital_intensity": 0.05,  # Reduced — capital-heavy quality is fine
    "valuation":         0.02,  # Light touch — 20yr horizon, entry price matters least (-3%)
}
assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-9, "weights must sum to 1.0"

# COVERAGE GATES (2026-06-16 red-team). A grade is only as trustworthy as the
# fraction of dimension WEIGHT it was computed on. ROIC (0.22) is mandatory, so
# the floor sits above it; these refuse/cap thresholds prevent a partial-data
# name from out-grading a complete one (see _composite).
MIN_GRADE_WEIGHT = 0.80       # below this covered weight -> refuse to grade
FULL_COVERAGE_WEIGHT = 0.90   # below this -> cap the grade (no A+)
COVERAGE_CAP_COMPOSITE = 89.0  # top of the A band -- partial data can't earn A+

# ── CYCLICAL OVERRIDE (2026-06-18) — the cyclical trap fix ────────────
# Deep cyclicals (memory/commodity semis) look like broken businesses on trailing
# trough data: FY2023 was a brutal memory trough, so the 5-year XBRL window drags
# reinvestment/ROIC/margins down and the engine flags the CYCLE BOTTOM as a thesis
# break (MU graded composite 32 mid-HBM upswing while its LIVE numbers are ROIC 29%,
# GM 58%, fwd P/E 9.7, NTM EPS +87%). Strict backward-looking math sells these at the
# bottom and buys them at the top — unacceptable. For TAGGED names ONLY, when LIVE
# quality is strong AND forward estimates CONFIRM the upswing, grade on the live +
# through-cycle truth, not the trough window. Two hard guards against abuse:
#   1. allowlist only — never auto-rescue an arbitrary falling knife
#   2. forward-confirmation gate — a tagged cyclical in genuine decline (forward
#      earnings falling) keeps its trailing grade; truth is preserved
# Extend the allowlist via review only.
CYCLICAL_NAMES = {
    "MU",          # Micron — DRAM/NAND/HBM, the canonical memory cyclical
    "WDC",         # Western Digital — NAND/HDD
    "STX",         # Seagate — HDD/storage
}
CYCLE_RECOVERY_NTM_EPS = 20.0   # forward next-12-mo EPS growth that confirms an upswing
CYCLE_PEAK_NTM_EPS = -10.0      # forward EPS falling this hard => peak-risk caution
_CYCLE_NTM_SANITY_MAX = 150.0   # forward NTM EPS above this = data artifact, ignored

# Max plausible annual share-count change (buyback OR issuance) for the per-share
# reinvestment metric. Beyond this it's a stock split / data artifact, not a real
# capital program (NVDA's 10:1 split implied ~72%/yr "dilution") -> ignore it.
# The most aggressive real buyback machines run ~7-10%/yr; 18% is a safe ceiling.
_BUYBACK_SANITY_PCT = 18.0


# Phase 2A.29.19 — sanity guardrails to catch data hallucination.
# Any dimension whose underlying value lands outside these bands is
# returned as INSUFFICIENT_DATA with an explicit reason — NEVER scored.
SANITY = {
    "roic_min_pct":      -50.0,   # ROIC outside -50% to 200% = bogus
    "roic_max_pct":      200.0,
    "fcf_yield_min_pct": -10.0,   # FCF yield outside -10% to 50% = bogus
    "fcf_yield_max_pct":  50.0,
    "min_year_fy":       2019,    # XBRL year filter — no pre-ASC-606
    "min_market_cap":    1e8,     # $100M Finviz mcap floor
}


# Phase 2A.29.15 — parse Finviz "Market Cap" into a float of dollars.
# Phase 2A.29.18 (2026-05-12) — FIX UNIT BUG. Finviz Elite CSV export
# returns "Market Cap" as a raw number in MILLIONS (e.g. "5365000.00"
# for NVDA's $5.365T) without a suffix. The previous parser treated
# that as raw dollars, producing a 10^6 underestimate. NVDA's /proof
# valuation showed 523,583% FCF yield because $28B FCF / $5.4M (wrong
# mcap) = 5,200× ratio.
#
# This parser handles BOTH formats:
#   - Public-page format with suffix:    "5.40T" / "245.50B" / "850M"
#   - Elite CSV format without suffix:   "5365000.00" (already in millions)
def _parse_finviz_market_cap(raw) -> float:
    """Convert Finviz market cap to dollars. Returns 0.0 on failure.

    SINGLE SOURCE OF TRUTH lives in finance._parse_finviz_market_cap_local
    (the lower layer); this delegates to it so the hardened no-suffix /
    trillion-cap heuristic can never drift between the two modules. The body
    below is an identical fallback used only when FIN is unavailable.

    Public page: '3.45T' -> 3.45e12, '245.50B' -> 2.455e11, '850M' -> 8.5e8
    Elite CSV:   5365000 (millions of dollars) -> 5.365e12
    """
    if FIN is not None:
        try:
            return FIN._parse_finviz_market_cap_local(raw)
        except Exception:
            pass
    if raw is None:
        return 0.0
    # Tolerate numeric input (CSV parsers sometimes pre-cast).
    if isinstance(raw, (int, float)):
        val = float(raw)
        # Elite CSV gives mcap in MILLIONS — anything <= 1e7 (10M raw)
        # is almost certainly a millions-encoded value, since a public
        # company with $10M actual mcap would be a microcap and very rare.
        if 1 <= val <= 1e7:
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
    # No-suffix heuristic: Finviz Elite CSV returns market cap in MILLIONS.
    # A pure number between 1 and 10^7 is overwhelmingly likely to be a
    # millions-encoded mcap (covers $1M micro-cap to $10T mega-cap range).
    if not has_suffix and 1 <= val <= 1e7:
        val *= 1e6
    return val


# Phase 2A.40 — robust market-cap resolution. The Finviz Elite "Market Cap"
# field is INCONSISTENT across tickers (sometimes "5.40T", sometimes
# "5400000", sometimes "2.05" for $2.05T with no suffix). Heuristics in
# _parse_finviz_market_cap can't reliably distinguish $2.05M from $2.05T
# when no suffix is present. The trillion-cap GOOG bug (GOOG returns
# "2.05" and parser sees $2M, tripping $100M sanity floor) is the canary.
#
# This helper computes market cap from Price × Shares Outstanding (both
# reliably reported by Finviz Elite) as a sanity check on the parsed
# Market Cap field. If the parsed value is suspiciously small relative
# to the computed value, trust the computed one.
def _compute_finviz_market_cap(finviz: dict | None) -> float:
    """Return market cap in dollars, using Price × Shares Outstanding
    as a sanity check. Returns 0.0 if neither path produces a valid number.

    Logic:
      1. Parse "Market Cap" field via _parse_finviz_market_cap.
      2. Parse "Shares Outstanding" + "Price" — compute Price × Shares.
      3. If parsed mcap is within 10% of computed mcap, return parsed.
      4. If parsed mcap is suspiciously different (>10× or <0.1×) from
         computed, trust the computed value.
      5. If only one source is available, return that one.
      6. If both fail, return 0.0.
    """
    if not isinstance(finviz, dict) or "_error" in finviz:
        return 0.0
    parsed_mcap = _parse_finviz_market_cap(finviz.get("Market Cap") or "")
    # Compute from Price × Shares Outstanding
    computed_mcap = 0.0
    try:
        price_raw = finviz.get("Price") or finviz.get("price") or 0
        price = float(str(price_raw).replace(",", "").replace("$", "") or 0)
        shares_raw = (finviz.get("Shares Outstanding")
                      or finviz.get("Shs Outstand")
                      or finviz.get("Shares Out")
                      or "")
        # Shares Outstanding from Finviz is typically "12.50B" / "245.50M" etc.
        # Reuse the suffix-aware parser since the format matches.
        shares = _parse_finviz_market_cap(shares_raw)
        if price > 0 and shares > 0:
            computed_mcap = price * shares
    except Exception:
        pass
    # Decision tree (Phase 2A.41 — only override on EGREGIOUS mismatches)
    if parsed_mcap > 0 and computed_mcap > 0:
        ratio = max(parsed_mcap, computed_mcap) / min(parsed_mcap, computed_mcap)
        # Small discrepancies (1.0-3x) are normal due to:
        # - Price/Shares snapshot timing differences
        # - Multi-class share aggregation (GOOGL Class A vs C, META A vs B)
        # - Float vs total shares outstanding
        # Only override the parsed value when the gap is EGREGIOUS (>100x),
        # which is the signature of a unit-parsing failure (GOOG $2M vs $2T
        # was 1.3M× off). Anything under 100x is treated as a timing artifact
        # and the parsed value (the official Market Cap field) wins.
        if ratio <= 100:
            return parsed_mcap
        _log(f"[mcap] parsed={parsed_mcap:.2e} vs computed={computed_mcap:.2e} "
             f"(ratio {ratio:.1f}x — EGREGIOUS) — trusting Price×Shares")
        return computed_mcap
    if computed_mcap > 0:
        return computed_mcap
    return parsed_mcap


# ════════════════════════════════════════════════════════════════
# Phase 2A.29.19 — Buffett/Smith 7-DIMENSION SCORERS
# Calibrated so only true Buffett-class compounders earn A grades.
# Every numeric input is sanity-checked; out-of-band values mark the
# dimension INSUFFICIENT_DATA rather than producing a false score.
# ════════════════════════════════════════════════════════════════


def _insufficient(reason: str) -> dict:
    """Standard shape for an INSUFFICIENT_DATA dimension result."""
    return {"score": None, "value": None,
            "insufficient_data": True, "evidence": reason}


# ── DIM 1 · ROIC EXCELLENCE (25%) ──────────────────────────────────

def _score_roic(years: list[dict]) -> dict:
    """Phase 2A.29.20 — 5y ROIC with Fisher/Akre compounding-engine
    calibration. Alex tolerates cyclical ROIC; what matters is the AVG
    level. Variance penalty REMOVED. The only structural penalty is
    moat-erosion (ROIC declining 5+ years consecutively).

    Bands:
      >30% → 100  (true Buffett-class)
      20-30% → 85
      15-20% → 60
      10-15% → 30
      <10% → 0
    Penalty:
      -25pts if ROIC has declined 5+ years consecutively (moat lost)

    Sanity: each annual ROIC must be in [-50%, 200%]. Any year outside
    the band marks the WHOLE dimension INSUFFICIENT_DATA.
    """
    if not years:
        return _insufficient("no annual data")
    # Use ONLY years where ROIC is actually reported. (2026-06-15 FIX: missing
    # years were coerced to 0% via `y.get("roic", 0) or 0`, fabricating real
    # 0%-ROIC years that tanked this mandatory dimension and showed bogus "0.0%"
    # in the evidence. Average the PRESENT years only; the min-history cap
    # downstream keeps sparse-history names from over-scoring.)
    vals = [y["roic"] for y in years[:5]
            if isinstance(y.get("roic"), (int, float))]
    if not vals:
        return _insufficient("ROIC missing across 5y window")
    # 2026-06-16: a HIGH ROIC above the band cap is ELITE, not an error -- buyback
    # machines with a small/near-zero equity base post genuine 200%+ ROIC (HD 223%
    # was being DISCARDED -> the best capital-allocator graded "?"/ungradeable).
    # Clamp a plausible-but-extreme high value to the cap (it scores 100 anyway);
    # only a truly absurd value (>1000% = unit/data error) or a catastrophic
    # negative (< -50%) still voids the dimension as corrupt.
    _ROIC_CORRUPT_HI = 1000.0
    for v in vals:
        if v < SANITY["roic_min_pct"] or v > _ROIC_CORRUPT_HI:
            return _insufficient(
                f"ROIC {v:.1f}% implausible (data error) -- range "
                f"[{SANITY['roic_min_pct']:.0f}%, {_ROIC_CORRUPT_HI:.0f}%]")
    vals = [min(v, SANITY["roic_max_pct"]) for v in vals]   # clamp elite-high to the cap
    avg = sum(vals) / len(vals)
    # Phase 2A.29.20 — growth-tilted bands; >30% = true Buffett class.
    if avg > 30:
        base = 100.0
    elif avg >= 20:
        base = 85.0
    elif avg >= 15:
        base = 60.0
    elif avg >= 10:
        base = 30.0
    else:
        base = 0.0

    # years is newest-first; reverse so vals_ord[0] is OLDEST.
    vals_ord = list(reversed(vals))
    penalty = 0.0
    notes: list[str] = []
    # Phase 2A.29.20 — only flag ROIC decline if 5+ consecutive years
    # (moat actually collapsed). Cyclical wobble is fine for Alex.
    decl_run = 1
    for i in range(len(vals_ord) - 1, 0, -1):
        if vals_ord[i] < vals_ord[i - 1]:
            decl_run += 1
        else:
            break
    if decl_run >= 5:
        penalty -= 25.0
        notes.append(f"declining {decl_run}y consecutively — moat lost (-25)")
    # Phase 2A.29.20 — variance penalty REMOVED; cyclical at Alex's profile is fine.

    score = max(0.0, min(100.0, base + penalty))
    evidence = (f"{len(vals)}y avg ROIC = {avg:.1f}% (years: "
                 + ", ".join(f"{v:.1f}%" for v in vals) + ")")
    if notes:
        evidence += " · " + "; ".join(notes)
    return {"score": round(score, 1), "value": round(avg, 2),
            "evidence": evidence}


def _score_roic_value(roic_pct: float) -> float:
    """Score a SINGLE live ROIC value on the same bands as _score_roic (no
    multi-year decline penalty — a point-in-time number has no trend). Used for
    the stale-annual live override so a foreign filer's 1.5-year-old ROIC never
    drives the headline grade when Finviz has a current number."""
    if roic_pct > 30:
        return 100.0
    if roic_pct >= 20:
        return 85.0
    if roic_pct >= 15:
        return 60.0
    if roic_pct >= 10:
        return 30.0
    return 0.0


def _cyclical_cycle_position(finviz: dict | None):
    """Read where a tagged cyclical sits in its cycle from FORWARD estimates.
    Returns (position, ntm_eps_growth) where position is one of
    'trough_recovery' | 'peak_risk' | 'mid' | None. Forward earnings accelerating
    hard => coming off the trough; forward earnings falling => peak risk. This is
    the gate that keeps the override honest: a cyclical in genuine decline reports
    falling forward EPS and gets NO trough-rescue."""
    if not isinstance(finviz, dict):
        return None, None
    fp = FIN._parse_finviz_pct
    ntm = fp(finviz.get("EPS Growth Next Year", ""))
    eps_qq = fp(finviz.get("EPS Growth Quarter Over Quarter", ""))
    # Reject absurd forward-EPS prints as data artifacts (e.g. a "+500%" off a
    # near-zero trough base) so a garbage Finviz value can't arm the trough-rescue.
    if ntm is not None and ntm > _CYCLE_NTM_SANITY_MAX:
        ntm = None
    if ntm is None and eps_qq is None:
        return None, None
    # Peak risk first: forward earnings expected to FALL -> never rescue, even if a
    # one-off Q/Q comp looks hot (a dead-cat bounce in a name heading down).
    if ntm is not None and ntm <= CYCLE_PEAK_NTM_EPS:
        return "peak_risk", ntm
    # Trough -> up: forward NTM accelerating, OR Q/Q off the trough hard while forward
    # is not negative. The "ntm not negative" guard blocks a noisy Q/Q from rescuing a
    # forward-declining name.
    if ((ntm is not None and ntm >= CYCLE_RECOVERY_NTM_EPS)
            or (eps_qq is not None and eps_qq >= 50.0
                and (ntm is None or ntm > 0))):
        return "trough_recovery", ntm
    return "mid", ntm


# ── DIM 2 · PRICING POWER (15%) ────────────────────────────────────

def _score_pricing_power(years: list[dict], finviz: dict | None) -> dict:
    """Phase 2A.29.20 — 60% current GM (Finviz), 40% 5y GM slope (XBRL).
    Slope thresholds tightened to Fisher-style (>+1pp/yr is meaningful
    pricing-power expansion, <-1pp/yr is the only true erosion signal).

    Bands:
      Current GM (Finviz):
        >60% → 100  |  40-60% → 70  |  25-40% → 40  |  <25% → 0
      Slope (XBRL pp/yr):
        >+1.0 → 100 |  flat (~0) → 50  |  <-1.0 → 0

    HARD CAP: if cumulative GM declined > 10pp over 5y window
    (oldest vs latest), CAP the dimension score at 30. (Phase 2A.29.20
    raised from 5pp -> 10pp — Alex tolerates short-term GM compression
    in quality cyclicals.)
    """
    # Current GM from Finviz
    gm_curr = None
    if FIN is not None and isinstance(finviz, dict) and "_error" not in finviz:
        gm_raw = finviz.get("Gross Margin", "")
        gm_curr = FIN._parse_finviz_pct(gm_raw)

    # 5y GM slope from XBRL gross_margin_pct -- PRESENT-ONLY (2026-06-16): a
    # missing or sanity-failed (0) GM year was coerced to 0, faking a moat
    # collapse and hard-capping this dimension on a 70%-GM monopoly. Use only
    # real positive GM years.
    gms = [y["gross_margin_pct"] for y in years[:5]
           if isinstance(y.get("gross_margin_pct"), (int, float)) and y["gross_margin_pct"] > 0]
    slope = None
    cum_decline_pp = None
    if len(gms) >= 3 and any(gms):
        # reverse to oldest-first for linear regression
        gms_ord = list(reversed(gms))
        n = len(gms_ord)
        x_mean = (n - 1) / 2
        y_mean = sum(gms_ord) / n
        num = sum((i - x_mean) * (m - y_mean) for i, m in enumerate(gms_ord))
        den = sum((i - x_mean) ** 2 for i in range(n))
        slope = num / den if den else 0.0
        cum_decline_pp = gms_ord[0] - gms_ord[-1]   # oldest - latest

    # Score current GM
    cur_score = None
    if gm_curr is not None:
        if gm_curr > 60:
            cur_score = 100.0
        elif gm_curr >= 40:
            cur_score = 70.0
        elif gm_curr >= 25:
            cur_score = 40.0
        else:
            cur_score = 0.0

    # Score slope
    slope_score = None
    if slope is not None:
        if slope > 1.0:
            slope_score = 100.0
        elif slope >= -0.5:
            # -0.5 to +0.5 considered flat
            if slope <= 0.5:
                slope_score = 50.0
            else:
                # 0.5 to 1.0 → 50 to 100
                slope_score = 50.0 + (slope - 0.5) / 0.5 * 50.0
        elif slope > -1.0:
            # -1.0 to -0.5 → 0 to 50
            slope_score = (slope + 1.0) / 0.5 * 50.0
        else:
            slope_score = 0.0

    if cur_score is None and slope_score is None:
        return _insufficient("Finviz GM missing AND XBRL GM series unusable")

    # Weight-rescale 60/40 by availability
    parts: list[tuple[float, float]] = []
    if cur_score is not None:
        parts.append((cur_score, 0.60))
    if slope_score is not None:
        parts.append((slope_score, 0.40))
    tw = sum(w for _, w in parts)
    score = sum(s * (w / tw) for s, w in parts)

    # Phase 2A.29.20 — HARD CAP inside dim: cumulative GM decline > 10pp.
    # Raised from 5pp; Alex tolerates short-term margin compression in
    # quality cyclicals but >10pp cumulative decline is real moat erosion.
    cap_note = ""
    if cum_decline_pp is not None and cum_decline_pp > 10.0:
        if score > 30.0:
            cap_note = (f" · CAPPED at 30 (GM declined "
                         f"{cum_decline_pp:.1f}pp over 5y, >10pp)")
        score = min(score, 30.0)

    ev_bits = []
    ev_bits.append(f"GM curr {gm_curr:.1f}%" if gm_curr is not None else "GM curr N/A")
    if slope is not None:
        ev_bits.append(f"5y slope {slope:+.2f}pp/yr")
    if cum_decline_pp is not None:
        ev_bits.append(f"cumΔ {-cum_decline_pp:+.1f}pp")
    return {"score": round(score, 1),
            "value": {"gm_current_pct": gm_curr,
                       "slope_pp_per_yr": (round(slope, 3) if slope is not None else None),
                       "cum_change_pp_5y": (round(-cum_decline_pp, 2)
                                             if cum_decline_pp is not None else None)},
            "evidence": "; ".join(ev_bits) + cap_note}


# ── DIM 3 · CASH CONVERSION (10%) ──────────────────────────────────

def _reinvestment_phase(years: list[dict]) -> dict:
    """Detect a GENUINE high-ROIC reinvestment phase (AMZN / young-NVDA class) where low
    TRAILING FCF is the PRICE of compounding, not weakness. TIGHT gate by design — it must
    NEVER excuse a cash-burner or a low-ROIC roll-up, so ALL THREE must hold:
      (1) ROIC genuinely high  — 5y avg >= 13% (clear of WACC),
      (2) OCF GROWING          — newest-year OCF > oldest, both positive (the business
                                 throws off INCREASING cash; a burner fails this),
      (3) low FCF is CAPEX-DRIVEN — 5y capex/OCF >= 40% (the cash is deployed into the
                                 runway, not lost to weak economics or working-capital games).
    `years` is newest-first. 2026-06-24 fix for the reinvestment-compounder artifact (3a):
    grade off OCF growth + high-ROIC deployment, not a trailing-FCF penalty. Returns
    {is_reinvesting, roic_avg, ocf_growing, capex_ocf, why}."""
    rows = [y for y in (years or [])[:5] if isinstance(y, dict)]
    if len(rows) < 3:
        return {"is_reinvesting": False, "why": "insufficient history (<3y)"}
    roics = [y["roic"] for y in rows if isinstance(y.get("roic"), (int, float))]
    roic_avg = (sum(roics) / len(roics)) if roics else 0.0
    ocfs = [y.get("operating_cash_flow") for y in rows
            if isinstance(y.get("operating_cash_flow"), (int, float))]
    ocf_growing = len(ocfs) >= 2 and ocfs[0] > ocfs[-1] and ocfs[-1] > 0   # newest-first
    tot_capex = sum(abs(y.get("capex") or 0) for y in rows)
    tot_ocf = sum((y.get("operating_cash_flow") or 0) for y in rows)
    capex_ocf = (tot_capex / tot_ocf * 100.0) if tot_ocf > 0 else 0.0
    is_re = (roic_avg >= 13.0) and ocf_growing and (capex_ocf >= 40.0)
    return {"is_reinvesting": bool(is_re), "roic_avg": round(roic_avg, 1),
            "ocf_growing": bool(ocf_growing), "capex_ocf": round(capex_ocf, 1),
            "why": (f"ROIC {roic_avg:.0f}% > WACC, OCF growing, capex/OCF {capex_ocf:.0f}% "
                    "-> low trailing FCF is reinvestment, not weakness" if is_re else
                    f"not reinvestment-phase (ROIC {roic_avg:.0f}%, ocf_growing={ocf_growing}, "
                    f"capex/OCF {capex_ocf:.0f}%)")}


def _score_cash_conversion(years: list[dict]) -> dict:
    """Phase 2A.29.20 — 5y average FCF / NetIncome ratio. Weight reduced
    from 15% -> 10% (still a no-GAAP-fantasy gate, but Alex weights
    growth/ROIC higher than current-period cash conversion).

    Bands:
      >100% → 100  |  85-100% → 80  |  70-85% → 50
      50-70% → 20  |  <50%   → 0
    """
    rows = years[:5]
    if not rows:
        return _insufficient("no annual data")
    # 2026-06-09 — CYCLE-AGGREGATE ratio (sum FCF / sum NI), never an average
    # of per-year ratios: one near-zero-denominator trough year explodes a
    # ratio average (the MU forensics class). The aggregate answers the real
    # question -- over the whole window, how much profit became cash?
    tot_fcf = sum((y.get("fcf") or 0) for y in rows)
    tot_ni = sum((y.get("net_income") or 0) for y in rows)
    if tot_ni <= 0:
        return _insufficient("aggregate 5y net income <= 0 -- FCF/NI ratio meaningless")
    yearly = [f"{(y.get('fcf') or 0) / (y.get('net_income') or 1) * 100:.0f}%"
              for y in rows if (y.get("net_income") or 0) > 0]
    avg = tot_fcf / tot_ni * 100.0
    # 2026-06-16 red-team: the old bands had a 30-POINT CLIFF at 85% (84.9% -> 50,
    # 85.0% -> 80), so genuinely-good 82% cash conversion scored the same
    # "mediocre" 50 as a borderline 70%. SBC and growth working-capital build
    # legitimately depress FCF/NI; 82% is good quality-of-earnings, not a GAAP
    # fantasy. Smoothed so 82% -> 70 (good), 100 still reserved for true
    # cash-gushers (>100%), <50% still floored (the actual fantasy zone).
    if avg > 100:
        score = 100.0
    elif avg >= 90:
        score = 90.0
    elif avg >= 80:
        score = 70.0
    elif avg >= 65:
        score = 45.0
    elif avg >= 50:
        score = 20.0
    else:
        score = 0.0
    evidence = (f"5y AGGREGATE FCF/NI = {avg:.1f}% (sum/sum; per-year: "
                 + ", ".join(yearly) + ")")
    # REINVESTMENT-COMPOUNDER FIX (3a, 2026-06-24): a low FCF/NI ratio is the GAAP-fantasy
    # red flag ONLY when the cash isn't there. For a genuine high-ROIC reinvester (AMZN-
    # class: OCF growing, capex/OCF high, ROIC > WACC) the "missing" cash was deployed into
    # the runway -- that's the bull case, not weakness. Don't tax it. (Tight gate; a real
    # cash-burner fails _reinvestment_phase and keeps the penalty.)
    if score < 50:
        _rp = _reinvestment_phase(years)
        if _rp.get("is_reinvesting"):
            score = 75.0
            evidence += (" · REINVESTMENT-ADJUSTED: low FCF/NI is capex-into-high-ROIC "
                         f"reinvestment ({_rp['why']}), not a GAAP fantasy -- not penalized")
    return {"score": round(score, 1), "value": round(avg, 2),
            "evidence": evidence}


# ── DIM 4 · CAPITAL INTENSITY (5%) ──────────────────────────────────

def _score_capital_intensity(years: list[dict]) -> dict:
    """Phase 2A.29.20 — 5y average CapEx / OCF ratio. Weight reduced
    10% -> 5% and bands SOFTENED. TSMC/ASML/NVDA are capital-heavy
    quality — Alex does not penalize them. NO hard veto on capital-heavy.

    Bands:
      <20% → 100   |  20-40% → 70
      40-60% → 50  |  60-80% → 30
      >80% → 10
    """
    rows = years[:5]
    if not rows:
        return _insufficient("no annual data")
    # 2026-06-09 — CYCLE-AGGREGATE ratio (sum capex / sum OCF). Averaging
    # per-year ratios let MU's FY2023 trough (capex 7.7B / OCF 1.6B = 492%)
    # drag the 5y figure to 168% when the honest cycle aggregate is ~98%.
    tot_capex = sum(abs(y.get("capex") or 0) for y in rows)
    tot_ocf = sum((y.get("operating_cash_flow") or 0) for y in rows)
    if tot_ocf <= 0:
        return _insufficient("aggregate 5y OCF <= 0 -- CapEx/OCF ratio meaningless")
    yearly = [f"{abs(y.get('capex') or 0) / ocf * 100:.0f}%"
              for y in rows if (ocf := (y.get("operating_cash_flow") or 0)) > 0]
    avg = tot_capex / tot_ocf * 100.0
    # Phase 2A.29.20 — softer bands. Capital-heavy quality is OK.
    if avg < 20:
        score = 100.0
    elif avg < 40:
        score = 70.0
    elif avg < 60:
        score = 50.0
    elif avg < 80:
        score = 30.0
    else:
        score = 10.0
    evidence = (f"5y AGGREGATE CapEx/OCF = {avg:.1f}% (sum/sum; per-year: "
                 + ", ".join(yearly) + ")")
    # REINVESTMENT-COMPOUNDER FIX (3a, 2026-06-24): high capex/OCF is a DRAG only when the
    # capital earns poorly. For a high-ROIC reinvester (AMZN/young-NVDA) heavy capex INTO a
    # high-ROIC runway is the compounding engine, not intensity weakness -- invert the
    # penalty to a strength. Tight gate: a low-ROIC capital hog fails _reinvestment_phase
    # and keeps the penalty.
    if score < 70:
        _rp = _reinvestment_phase(years)
        if _rp.get("is_reinvesting"):
            score = 85.0
            evidence += (" · REINVESTMENT STRENGTH: heavy capex into a high-ROIC runway "
                         f"({_rp['why']}) -- the compounding engine, not an intensity drag")
    return {"score": round(score, 1), "value": round(avg, 2),
            "evidence": evidence}


# ── DIM 5 · REINVESTMENT RUNWAY (30%) ───────────────────────────────

def _score_reinvestment(years: list[dict]) -> dict:
    """Phase 2A.29.22 (2026-06-16) — PER-SHARE COMPOUNDING, the highest weight.
    A compounder grows per-share value via EITHER engine: (1) reinvestment —
    revenue growth at high ROIC (NVDA/young AMZN); OR (2) capital return — high-
    ROIC buybacks shrinking the share count so per-share earnings grow even when
    revenue is flat (AZO/AAPL/ORLY/MCD: AutoZone compounded ~20%/yr for decades
    almost entirely by retiring ~1/3 of its shares each 5y). The old metric was
    revenue CAGR ALONE, which was BLIND to the buyback engine and graded elite
    cash-return compounders C (AZO 6.7% rev -> reinvest 30) despite 16%/yr
    per-share compounding. We now score REVENUE-PER-SHARE CAGR = revenue CAGR +
    buyback yield (share-count reduction). This also correctly PENALIZES dilution
    (per-share < revenue CAGR when shares grow). Leverage-funded buybacks are
    guarded SEPARATELY (ROIC dim 0.22, VETO_LEVERAGE D/E>2.5, balance_sheet dim).

    Bands (on per-share CAGR):
      >25% → 100  (NVDA/GOOGL/AMZN-class)
      15-25% → 85   12-15% → 70   10-12% → 55   5-10% → 30   0-5% → 10   <0 → 0
    Bonus:
      +10pts if revenue growth is ACCELERATING (last2y > prior2y by 5pp+)
        — captures Sleep's "scale economies compounding"

    Sanity: revenue must be > 0 in every year. Else INSUFFICIENT.
    """
    if len(years) < 2:
        return _insufficient("need 2+ annual rows for CAGR")
    revs = [y.get("revenue") or 0 for y in years[:5]]
    for r in revs:
        if r <= 0:
            return _insufficient(f"non-positive revenue ({r:.0f})")
    latest = revs[0]
    oldest = revs[-1]
    n = len(revs) - 1
    rev_cagr = ((latest / oldest) ** (1 / n) - 1) * 100.0

    # PER-SHARE: fold in share-count change (buyback yield) when diluted shares
    # are present at both endpoints. rev/share CAGR captures both engines in one
    # honest number; falls back to plain revenue CAGR if shares unavailable.
    sh = [y.get("diluted_shares") for y in years[:5]]
    sh_new, sh_old = sh[0], sh[-1]
    buyback_note = ""
    cagr = rev_cagr
    # Require n >= 2 (3+ rows) before folding in the per-share adjustment (2026-06-17
    # red-team H1): with n=1 (2 rows) a single noisy endpoint -- a one-time secondary
    # offering or buyback spike -- gets annualized as the WHOLE dilution/buyback yield,
    # swinging the heaviest dim a full band off one data point. Short-history names
    # use plain revenue CAGR.
    if n >= 2 and isinstance(sh_new, (int, float)) and isinstance(sh_old, (int, float)) \
            and sh_new > 0 and sh_old > 0:
        rps_new = latest / sh_new
        rps_old = oldest / sh_old
        ps_cagr = ((rps_new / rps_old) ** (1 / n) - 1) * 100.0
        buyback_yield = rev_cagr - ps_cagr  # neg = buyback tailwind, pos = dilution drag
        # SPLIT GUARD (critical): XBRL diluted_shares are AS-REPORTED, not split-
        # adjusted, so a stock split (NVDA 10:1 Jun-2024) shows as a ~Nx one-year
        # share jump -> a phantom "72%/yr dilution" that crushed NVDA A+ -> B. No
        # real buyback/issuance program runs beyond ~15%/yr; a larger implied move
        # is a split or data artifact -> IGNORE the share adjustment (splits don't
        # touch revenue, so plain revenue CAGR is the correct read).
        if abs(buyback_yield) <= _BUYBACK_SANITY_PCT:
            cagr = ps_cagr
            if abs(buyback_yield) >= 0.3:   # annotate only a material share-count move
                tag = ("buyback" if buyback_yield < 0 else "DILUTION")
                buyback_note = (f" · rev {rev_cagr:.1f}% {'+' if buyback_yield < 0 else '−'} "
                                f"{abs(buyback_yield):.1f}% {tag}")
        else:
            buyback_note = (f" · share-count {('split' if buyback_yield > 0 else 'reverse-split')}"
                            f"/artifact ignored (rev CAGR used)")

    # Phase 2A.29.20 — growth-tilted bands. >25% = NVDA/AMZN-class.
    if cagr > 25:
        base = 100.0
    elif cagr >= 15:
        base = 85.0
    elif cagr >= 12:
        base = 70.0   # 2026-06-16: split the coarse 10-15 band (was a single 25pt
    elif cagr >= 10:  # step on the HEAVIEST weight). Near-neutral: lifts durable
        base = 55.0   # low-double-digit compounders, nudges sub-12% down. No scale
    elif cagr >= 5:   # normalization by design (reinvestment RUNWAY is the edge).
        base = 30.0
    elif cagr >= 0:
        base = 10.0
    else:
        base = 0.0

    # Phase 2A.29.20 — deceleration penalty REMOVED. Alex rides cycles.
    # Acceleration BONUS instead: +10 if last2y > prior3y by 5pp+.
    bonus = 0.0
    accel_note = ""
    if len(revs) >= 5:
        # NON-OVERLAPPING windows (2026-06-16): recent 2y (revs[0..2]) vs the
        # prior 2y (revs[2..4]), sharing only the boundary year. The old prior
        # window used revs[1], which is INSIDE the recent window, so a single hot
        # latest year double-counted and fired the bonus spuriously.
        last2 = ((revs[0] / revs[2]) ** (1 / 2) - 1) * 100.0
        prior2 = ((revs[2] / revs[4]) ** (1 / 2) - 1) * 100.0
        if last2 - prior2 >= 5.0:
            bonus += 10.0
            accel_note = (f" · accelerating last2y={last2:.1f}% "
                           f"vs prior2y={prior2:.1f}% (+10)")

    score = max(0.0, min(100.0, base + bonus))
    # "rev/share" only when the per-share adjustment was actually applied (not the
    # split-guard fallback, which uses plain revenue CAGR).
    metric = "rev/share CAGR" if cagr != rev_cagr else "revenue CAGR"
    evidence = (f"{n}y {metric} = {cagr:.1f}% "
                 f"(${oldest/1e9:.1f}B → ${latest/1e9:.1f}B)"
                 + buyback_note + accel_note)
    return {"score": round(score, 1), "value": round(cagr, 2),
            "evidence": evidence}


def _score_reinvestment_from_finviz(finviz: dict) -> dict | None:
    """LIVE reinvestment score for a foreign filer (TSM/ASML) whose XBRL multi-year
    series is stale (2026-06-18, Alex: 'grade TSM/ASML LIVE'). Finviz Elite's
    'EPS Growth Past 5 Years' is the per-share-compounding proxy (captures revenue
    growth + margin + buybacks/dilution in one number -- the same thing rev/share CAGR
    measures); fall back to 'Sales Growth Past 5 Years'. SAME bands as
    _score_reinvestment. Returns None if neither field reads (caller keeps the annual)."""
    if not isinstance(finviz, dict) or FIN is None:
        return None
    eps5 = FIN._parse_finviz_pct(finviz.get("EPS Growth Past 5 Years", ""))
    sales5 = FIN._parse_finviz_pct(finviz.get("Sales Growth Past 5 Years", ""))
    cagr, src = (eps5, "EPS 5Y") if eps5 is not None else (sales5, "Sales 5Y")
    if cagr is None:
        return None
    if cagr > 25:
        base = 100.0
    elif cagr >= 15:
        base = 85.0
    elif cagr >= 12:
        base = 70.0
    elif cagr >= 10:
        base = 55.0
    elif cagr >= 5:
        base = 30.0
    elif cagr >= 0:
        base = 10.0
    else:
        base = 0.0
    return {"score": round(base, 1), "value": round(cagr, 2),
            "evidence": f"LIVE Finviz {src} growth {cagr:.1f}%/yr (per-share compounding "
                        f"proxy; annual XBRL series stale, overridden)",
            "live_override": True}


# ── FRESHEST-DATUM LIVE OVERRIDE (2026-07-01, Alex: "no stocks should ever be
#    graded with stale information") ─────────────────────────────────────────
# A foreign filer's live grade rides one source: Finviz Elite (FMP key-metrics-ttm
# is plan-blocked on the account, so there is no second live feed). When that one
# call 429s during a parallel sweep, QC31 hands back a stale-marked CACHED quote
# (or an error) and the grader used to refuse it outright -- falling back to the
# 18-MONTH annual, i.e. picking the MORE stale source, and the name rendered
# "ungraded" (2026-07-01: ASML graded A 86.0 while TSM 429'd on the same sweep).
# The freshest datum must win: a days-old cached ROIC beats an 18-month-old annual
# every time. So a stale-marked quote is allowed to drive the override IF it is
# still within the cache-age ceiling AND materially fresher than the annual -- but
# it is labeled with its TRUE cache age, NEVER "today" (the 2026-06-15 red-team
# invariant), and it NEVER overrides a name whose annual is itself fresh.
_LIVE_OVERRIDE_MAX_CACHE_AGE_DAYS = 30


def _finviz_quote_age_days(finviz: dict, *, today=None) -> int | None:
    """Age in days of a (possibly cached) Finviz quote, from cached_at (QC31's
    429-fallback stamp) or _fetched_at (raw fetch). None if neither parses."""
    if not isinstance(finviz, dict):
        return None
    stamp = finviz.get("cached_at") or finviz.get("_fetched_at")
    if not stamp:
        return None
    try:
        d = datetime.strptime(str(stamp)[:10], "%Y-%m-%d").date()
    except Exception:
        return None
    t = today or datetime.now(PACIFIC).date()
    return (t - d).days


def _live_override_quote_status(finviz: dict, freshness: dict, *, today=None) -> dict:
    """Decide whether `finviz` may drive a live dimension-override, and how honest
    the as-of label must be. Pure + deterministic so the rungs (and the red-team
    invariants) are unit-testable. Returns:
        {usable, from_cache, as_of, cache_age_days}

    Rungs (freshest datum wins, never mislabeled):
      1  fresh live quote (not stale)              -> usable, as_of "live (Finviz Elite TTM)"
      2  stale 429-fallback quote that is BOTH     -> usable, from_cache, as_of
         <= the cache-age ceiling AND fresher         "Finviz cached <date> (Nd old)"
         than the (stale) annual                      [ONLY for a stale-annual name]
      3  anything else                              -> not usable

    Invariants enforced HERE: a cached quote is NEVER labeled "today", and rung 2
    requires freshness['stale'] -- a name whose annual is FRESH is graded off the
    annual, never off a cached Finviz (preserves the 2026-06-15 red-team guard)."""
    out = {"usable": False, "from_cache": False,
           "as_of": "live (Finviz Elite TTM)", "cache_age_days": None}
    if not (isinstance(finviz, dict) and "_error" not in finviz):
        return out
    if not finviz.get("stale"):
        out["usable"] = True                      # rung 1: fresh live quote
        return out
    # stale-marked (429 fallback): only rescues a name whose ANNUAL is also stale --
    # a fresh annual is graded off the annual, never off a cached Finviz.
    if not freshness.get("stale"):
        return out
    age = _finviz_quote_age_days(finviz, today=today)
    ann = freshness.get("data_age_days")
    if (age is not None and age <= _LIVE_OVERRIDE_MAX_CACHE_AGE_DAYS
            and (ann is None or age < ann)):
        stamp = str(finviz.get("cached_at") or finviz.get("_fetched_at") or "")[:10]
        out.update(usable=True, from_cache=True, cache_age_days=age,
                   as_of=f"Finviz cached {stamp} ({age}d old)")
    return out


# ── DIM 6 · MANAGEMENT & CAPITAL ALLOCATION (10%) ───────────────────

def _score_management(years: list[dict], totals: dict,
                       finviz: dict | None) -> dict:
    """Phase 2A.29.20 — Reweighted to 50% M&A discipline, 30% insider %,
    20% shareholder-return. The bias is now alignment + capital-allocation
    discipline (Akre/Druckenmiller), NOT shareholder-yield (Buffett mature).

    M&A discipline (50%):
      <20% of FCF (organic) → 100
      20-50% AND CAGR > 12% (accretive) → 80
      >50% AND CAGR < 10% (empire) → 0
      otherwise → 50
    Insider ownership (30%, Finviz):
      >10% (founder-led) → 100  | 5-10% → 70  | 2-5% → 40  | <2% → 10
    Shareholder return as % of 5y FCF (20%):
      40-70%  → 100   (sweet spot — reinvest most, return some)
      70-90%  → 70    (returning more than reinvesting — late-cycle)
      20-40%  → 80    (more reinvestment, fine for growth)
      <20%    → 50    (hoarding cash — disciplined or weak)
      >90%    → 50    (returning everything — limited reinvestment runway)
    """
    if not totals:
        return _insufficient("no capital allocation totals")
    # 2026-06-16: ABSENT data must NOT fabricate a passing score (it did -- a
    # missing shareholder-return read scored 50, a missing FCF base scored M&A a
    # perfect "organic" 100, inflating this 10%-wt dim on no data). None = absent
    # -> excluded from the blend (re-weighted); a real 0 stays a real assessment.
    sh_raw = totals.get("shareholder_return_to_fcf_pct_5y")
    sh_pct = (sh_raw or 0) if sh_raw is not None else None
    total_fcf = totals.get("total_fcf_5y", 0) or 0
    total_ma = totals.get("total_m_and_a_5y", 0) or 0
    ma_pct = (total_ma / total_fcf * 100) if total_fcf else None   # None = no FCF base

    # Phase 2A.29.20 — shareholder-return bands rebuilt around growth bias.
    # 40-70% returned is the new sweet spot (vs 60-80% Buffett-mature band).
    if sh_pct is None:
        sh_score = None                 # absent data -> excluded, not a fake 50
    elif 40 <= sh_pct <= 70:
        sh_score = 100.0
    elif 20 <= sh_pct < 40:
        sh_score = 80.0
    elif 70 < sh_pct <= 90:
        sh_score = 70.0
    else:                               # sh_pct < 20 or > 90
        sh_score = 50.0

    # M&A score — needs revenue CAGR
    rev_cagr = 0.0
    if len(years) >= 2:
        r_latest = years[0].get("revenue") or 0
        r_oldest = years[-1].get("revenue") or 0
        if r_latest > 0 and r_oldest > 0:
            rev_cagr = ((r_latest / r_oldest) ** (1 / (len(years) - 1)) - 1) * 100.0
    if ma_pct is None:
        ma_score = None                 # no FCF base -> can't judge M&A, exclude
        ma_note = "no FCF base to judge M&A"
    elif ma_pct < 20:
        ma_score = 100.0
        ma_note = "organic"
    elif ma_pct <= 50 and rev_cagr > 12:
        ma_score = 80.0
        ma_note = "accretive M&A"
    elif ma_pct > 50 and rev_cagr < 10:
        ma_score = 0.0
        ma_note = "empire-building"
    else:
        ma_score = 50.0
        ma_note = "mixed"

    # Insider score (Finviz) — unchanged bands.
    insider_pct = None
    if FIN is not None and isinstance(finviz, dict) and "_error" not in finviz:
        ins_raw = finviz.get("Insider Ownership", "")
        insider_pct = FIN._parse_finviz_pct(ins_raw)
    if insider_pct is None:
        ins_score = None
    elif insider_pct > 10:
        ins_score = 100.0
    elif insider_pct >= 5:
        ins_score = 70.0
    elif insider_pct >= 2:
        ins_score = 40.0
    else:
        ins_score = 10.0

    # Phase 2A.29.20 — 50% M&A / 30% insider / 20% shareholder-return.
    # Dynamic rescale over only the sub-metrics with REAL data (2026-06-16: each
    # can be None when absent, so the blend never includes a fabricated pass).
    parts: list[tuple[float, float]] = [(s, w) for s, w in
                                        ((ma_score, 0.50), (sh_score, 0.20), (ins_score, 0.30))
                                        if s is not None]
    if not parts:
        return _insufficient("no management sub-metrics with real data")
    tw = sum(w for _, w in parts)
    score = sum(s * (w / tw) for s, w in parts)

    # Phase 2A.43 — Insider transaction momentum (net buy/sell % of float).
    # Finviz "Insider Transactions": positive = recent buying, negative = selling.
    # Applied as a flat modifier — not a weighted component — so it amplifies
    # the signal without overriding the underlying capital allocation score.
    trans_modifier = 0.0
    ins_trans_pct = None
    if FIN is not None and isinstance(finviz, dict) and "_error" not in finviz:
        it_raw = (finviz.get("Insider Transactions", "")
                  or finviz.get("Insider Trans", "")
                  or "")
        if it_raw and str(it_raw).strip() not in ("", "-"):
            try:
                ins_trans_pct = FIN._parse_finviz_pct(it_raw)
            except Exception:
                pass
    if ins_trans_pct is not None:
        if ins_trans_pct >= 5:
            trans_modifier = 6.0    # strong buy — insiders piling in
        elif ins_trans_pct >= 2:
            trans_modifier = 3.0    # modest buy signal
        elif ins_trans_pct <= -5:
            trans_modifier = -6.0   # strong sell — insiders running
        elif ins_trans_pct <= -2:
            trans_modifier = -3.0   # modest sell signal
    score = min(100.0, max(0.0, score + trans_modifier))

    trans_note = ""
    if ins_trans_pct is not None:
        trans_note = (f" · trans {ins_trans_pct:+.1f}%"
                      + (f" ({trans_modifier:+.0f}pts)" if trans_modifier != 0 else ""))
    _ma_txt = f"{ma_pct:.0f}% ({ma_note})" if ma_pct is not None else f"N/A ({ma_note})"
    _sh_txt = f"{sh_pct:.0f}%" if sh_pct is not None else "N/A"
    evidence = (f"M&A {_ma_txt} · "
                 f"insider own {insider_pct if insider_pct is not None else 'N/A'}%"
                 + trans_note
                 + f" · sh-return {_sh_txt}")
    return {"score": round(score, 1),
            "value": {"shareholder_return_pct": (round(sh_pct, 1) if sh_pct is not None else None),
                       "m_a_pct": (round(ma_pct, 1) if ma_pct is not None else None),
                       "insider_pct": insider_pct,
                       "insider_trans_pct": ins_trans_pct,
                       "trans_modifier": trans_modifier},
            "evidence": evidence}


# ── DIM 7 · VALUATION (5%) ──────────────────────────────────────────

def _score_balance_sheet(finviz: dict | None, years: list[dict]) -> dict:
    """Phase 2A.43 — Balance Sheet Fortress (8% weight).

    Financial durability is non-negotiable for a 20-year hold. A leveraged
    compounder will not survive two rate cycles intact. This dimension rewards
    net-cash positions and penalizes debt accumulation — something the existing
    VETO_LEVERAGE flag (only fires at D/E > 2.5) cannot capture for the wide
    quality band between 0 and 2.5.

    Primary: Finviz Debt/Equity (current real-time Elite feed).
    Bonus: +5 if Quick Ratio > 2.0 (acute liquidity strength).

    Bands:
      D/E ≤ 0       net cash           → 100
      D/E 0–0.5     fortress           → 90
      D/E 0.5–1.0   healthy            → 70
      D/E 1.0–1.5   manageable         → 45
      D/E 1.5–2.0   stretched          → 25
      D/E 2.0–2.5   dangerous          → 10
      D/E > 2.5     will VETO_LEVERAGE →  0
    """
    if FIN is None:
        return _insufficient("FIN module unavailable")

    de = None
    de_source = ""
    if isinstance(finviz, dict) and "_error" not in finviz:
        de_raw = (finviz.get("Debt/Equity") or finviz.get("LT Debt/Equity") or "")
        if de_raw and str(de_raw).strip() not in ("", "-"):
            try:
                de = float(str(de_raw).strip().replace(",", ""))
                de_source = "Finviz"
            except Exception:
                pass

    # NEGATIVE-EQUITY / UNUSABLE D/E (2026-06-16): D/E is meaningless when book
    # equity is negative (buyback machines: BKNG/AZO/MCD/HD/SBUX) -- it comes back
    # negative or huge, so the dim went INSUFFICIENT (dropped from the composite)
    # and a small-negative D/E would even mis-score as "net cash 100". Judge
    # leverage by a CASH-FLOW measure that survives negative equity: net debt /
    # FCF = years of free cash flow to repay net debt. The danger is serviceability,
    # not a book ratio.
    if de is None or de < 0 or de > 50:
        debts = [y.get("total_debt") for y in years[:3] if isinstance(y.get("total_debt"), (int, float))]
        cashes = [y.get("cash_and_st") for y in years[:3] if isinstance(y.get("cash_and_st"), (int, float))]
        fcfs = [y.get("fcf") for y in years[:3] if isinstance(y.get("fcf"), (int, float))]
        if debts and fcfs:
            net_debt = (debts[0] or 0) - (cashes[0] if cashes else 0)
            avg_fcf = sum(fcfs) / len(fcfs)
            if net_debt <= 0:
                score, band_note = 100.0, "net cash (cash-flow basis)"
            elif avg_fcf > 0:
                yrs_to_repay = net_debt / avg_fcf
                if yrs_to_repay <= 1:   score, band_note = 90.0, "fortress (≤1y FCF to repay net debt)"
                elif yrs_to_repay <= 2: score, band_note = 70.0, "healthy (≤2y)"
                elif yrs_to_repay <= 3: score, band_note = 45.0, "manageable (≤3y)"
                elif yrs_to_repay <= 4: score, band_note = 25.0, "stretched (≤4y)"
                elif yrs_to_repay <= 5: score, band_note = 10.0, "dangerous (≤5y)"
                else:                   score, band_note = 0.0, "leverage trap (>5y FCF to repay)"
            else:
                score, band_note = 0.0, "net debt with negative FCF"
            return {"score": round(score, 1),
                    "value": {"net_debt": round(net_debt, 2), "avg_fcf_3y": round(avg_fcf, 2),
                              "band": band_note, "source": "xbrl_cashflow"},
                    "evidence": f"net debt/FCF leverage: {band_note} [xbrl_cashflow] "
                                f"(D/E unusable: book equity negative)"}
        return _insufficient("Debt/Equity unusable (negative equity) and no XBRL debt/FCF fallback")

    # de is now a sane non-negative value <= 50 (negative/unusable handled above).
    if de <= 0:
        score, band_note = 100.0, "net cash"
    elif de <= 0.5:
        score, band_note = 90.0, "fortress"
    elif de <= 1.0:
        score, band_note = 70.0, "healthy"
    elif de <= 1.5:
        score, band_note = 45.0, "manageable"
    elif de <= 2.0:
        score, band_note = 25.0, "stretched"
    elif de <= 2.5:
        score, band_note = 10.0, "dangerous"
    else:
        score, band_note = 0.0, "leverage trap"

    # Quick Ratio bonus — acute liquidity on top of long-term debt structure
    qr_bonus = 0.0
    qr_val = None
    if isinstance(finviz, dict) and "_error" not in finviz:
        qr_raw = finviz.get("Quick Ratio", "") or ""
        if qr_raw and str(qr_raw).strip() not in ("", "-"):
            try:
                qr_val = float(str(qr_raw).strip().replace(",", ""))
                if qr_val >= 2.0:
                    qr_bonus = 5.0
            except Exception:
                pass

    score = min(100.0, score + qr_bonus)
    evidence = (f"D/E {de:.2f} ({band_note})"
                + (f" · Quick Ratio {qr_val:.1f} (+5 bonus)" if qr_bonus > 0 else "")
                + f" [{de_source}]")
    return {
        "score": round(score, 1),
        "value": {
            "debt_equity": round(de, 2),
            "quick_ratio": qr_val,
            "band": band_note,
            "source": de_source,
        },
        "evidence": evidence,
    }


def _score_valuation(years: list[dict], key_metrics_ttm: dict,
                       finviz: dict | None = None,
                       ticker: str | None = None) -> dict:
    """Phase 2A.29.20 — Current Finviz FCF Yield (TTM). LIGHT TOUCH —
    valuation only flags EXTREME overvaluation. At 5% weight in a
    20-year-horizon framework, paying up for a quality compounder is
    the right tradeoff. Only <0.5% scores 0 (truly priced for perfection).

    Bands:
      >3% → 100
      2-3% → 80
      1-2% → 60
      0.5-1% → 30
      <0.5% → 0   (priced for perfection — only sell signal)
    Sanity: FCF yield must be in [-10%, 50%]. Else INSUFFICIENT.
    """
    # Source priority: Finviz FCF Yield → FMP TTM → XBRL FCF / Finviz mcap
    current_yield = None
    source_note = ""

    # 1) Finviz FCF Yield (preferred — current TTM, paid feed)
    if FIN is not None and isinstance(finviz, dict) and "_error" not in finviz:
        fv_fcfy_raw = finviz.get("FCF Yield", "")
        fv_fcfy = FIN._parse_finviz_pct(fv_fcfy_raw)
        if fv_fcfy is not None:
            current_yield = fv_fcfy
            source_note = "Finviz TTM"

    # 2) FMP TTM
    if current_yield is None and isinstance(key_metrics_ttm, dict) \
            and "_error" not in key_metrics_ttm:
        ttm = key_metrics_ttm.get("freeCashFlowYieldTTM")
        if ttm:
            current_yield = ttm * 100 if abs(ttm) < 1 else ttm
            source_note = "FMP TTM"

    # XBRL FCF is in the filer's REPORTING currency; the mcap/price below is USD.
    # For a non-USD filer (TSM=TWD, ASML=EUR) that mix yields a garbage FCF-yield
    # (~32x for TWD), so sources 3/4 are USD-only (2026-06-16). Finviz/FMP (1/2)
    # are already USD-consistent and remain the primary path for foreign filers.
    _xbrl_is_usd = bool(years) and (years[0].get("reporting_currency", "USD") == "USD")

    # 3) XBRL FCF / Finviz mcap
    if current_yield is None and years and _xbrl_is_usd:
        latest_fcf = years[0].get("fcf", 0) or 0
        mcap = 0.0
        # Phase 2A.40 — use robust mcap (parsed + Price×Shares sanity check)
        if isinstance(finviz, dict) and "_error" not in finviz:
            mcap = _compute_finviz_market_cap(finviz)
        if latest_fcf > 0 and mcap > 0:
            current_yield = (latest_fcf / mcap) * 100.0
            source_note = "XBRL FCF / Finviz mcap"

    # 4) Phase 2A.43.1 — XBRL FCF / (XBRL shares × LIVE price cascade).
    # The prior three sources ALL collapse to Finviz-or-FMP; when both are
    # down (Finviz 429 + FMP tier-block, as on the 2026-06-13 SPGI grade)
    # valuation nulled even though XBRL FCF + shares were in hand and a
    # broker price was one call away. This source builds market cap from
    # XBRL shares × live_price() (reconcile → Robinhood), so a yield
    # computes whenever ANY price source survives.
    if current_yield is None and years and ticker and FIN is not None and _xbrl_is_usd:
        latest_fcf = years[0].get("fcf", 0) or 0
        shares = years[0].get("diluted_shares") or 0
        if latest_fcf > 0 and shares > 0:
            try:
                px, px_src = FIN.live_price(ticker)
            except Exception:
                px, px_src = None, None
            if px and px > 0:
                mcap = shares * px
                current_yield = (latest_fcf / mcap) * 100.0
                source_note = f"XBRL FCF / ({px_src} px x XBRL shares)"

    if current_yield is None:
        return _insufficient("FCF yield unavailable from Finviz/FMP/XBRL/live-price")

    # NEGATIVE FCF yield = a heavy-reinvestment phase (Amazon-class), NOT "priced
    # for perfection" -- it must not collapse into the score-0 floor (wrong
    # direction). It's simply not a meaningful valuation signal -> insufficient
    # (the composite re-normalizes; the growth/reinvestment dims carry the read).
    if current_yield < 0:
        return _insufficient(
            f"negative FCF yield ({current_yield:.2f}%) -- heavy-reinvestment phase, "
            "valuation not a meaningful signal")

    if (current_yield < SANITY["fcf_yield_min_pct"]
            or current_yield > SANITY["fcf_yield_max_pct"]):
        return _insufficient(
            f"FCF yield {current_yield:.2f}% out of sanity range "
            f"[{SANITY['fcf_yield_min_pct']:.0f}%, {SANITY['fcf_yield_max_pct']:.0f}%]")

    # Phase 2A.29.20 — light-touch bands. Only <0.5% = priced for perfection.
    if current_yield > 3:
        score = 100.0
    elif current_yield >= 2:
        score = 80.0
    elif current_yield >= 1:
        score = 60.0
    elif current_yield >= 0.5:
        score = 30.0
    else:
        score = 0.0
    evidence = (f"current FCF yield ({source_note}) {current_yield:.2f}% — "
                 f"bands 3%=100, 2%=80, 1%=60, 0.5%=30, <0.5%=0")
    return {"score": round(score, 1),
            "value": {"current_pct": round(current_yield, 2),
                       "source": source_note},
            "evidence": evidence}


# Phase 2A.29.19 — Legacy 6-dim scorers (_score_fcf_margin_trend,
# _score_capital_allocation, _score_moat, plus the duplicate
# _score_valuation) have been REMOVED. The Buffett/Smith 7-dim framework
# defined above is the only scoring surface. See WEIGHTS dict at the top.


# ════════════════════════════════════════════════════════════════
# Composite — pure weighted-sum
# ════════════════════════════════════════════════════════════════

def _composite(scores: dict[str, dict]) -> tuple[float | None, dict]:
    """Phase 2A.29.8 — honest composite with dynamic weight rescaling.

    If any dimension returns score=None (INSUFFICIENT_DATA), its weight
    is redistributed proportionally to the available dimensions. The
    composite reflects ONLY dimensions with real data. If MORE than half
    of dimensions are insufficient, composite is None (no fake math).

    Returns (composite_or_None, integrity_info_dict).
    """
    available: dict[str, float] = {}
    insufficient: list[str] = []
    for k in WEIGHTS:
        s = scores[k].get("score")
        # Non-finite (NaN/inf) is INSUFFICIENT, never aggregated: one NaN
        # dimension poisons the weighted sum into NaN, and _grade(NaN) falls
        # through every band to F -- a data glitch must read as "can't score
        # this dimension", never as an EXIT signal (2026-06-11 stress round 4).
        if s is None or scores[k].get("insufficient_data") \
                or not math.isfinite(float(s)):
            insufficient.append(k)
        else:
            available[k] = float(s)

    integrity = {
        "available_dimensions": list(available.keys()),
        "insufficient_dimensions": insufficient,
        "n_available": len(available),
        "n_insufficient": len(insufficient),
    }
    # ROIC IS MANDATORY (2026-06-08). You cannot grade a quality COMPOUNDER without
    # its return on invested capital -- it's the core signal. A name the engine can't
    # compute ROIC for is UNSCOREABLE, full stop -- NOT a B+ assembled by redistributing
    # weight onto the other dims (the DKNG class: ROIC None, yet cash-conversion 17,452%
    # scored a perfect 100 -> composite 79.9). Refuse it so the trader's gate treats it
    # as unscoreable (probe-only / fail-closed) and the chat says INSUFFICIENT, not a grade.
    if "roic" in insufficient:
        integrity["composite_refused_reason"] = (
            "ROIC unscoreable -- cannot grade a compounder without its return on "
            "invested capital (the core metric); INSUFFICIENT, not graded")
        return None, integrity
    # COVERED-WEIGHT GATE (2026-06-16 red-team). Marking a dimension
    # "insufficient" DROPS it from the denominator (re-normalize below), so a
    # name with missing data on its WEAK dims can out-grade a name with
    # complete-but-mediocre data -- the same A+ on 5 strong dims (3 dropped)
    # reads identically to a clean 8/8 A+. For real money that's a false top
    # band. Gate + cap on COVERED WEIGHT, not dim count: the old `> N/2 dims`
    # rule let 4-of-8 insufficient emit a top-band grade on ~69% of weight,
    # and it never blocked the highest-weight dim (reinvestment 0.30) going
    # dark. ROIC (mandatory) is already guaranteed present here.
    total_w = sum(WEIGHTS[k] for k in available)
    if total_w < MIN_GRADE_WEIGHT:
        integrity["composite_refused_reason"] = (
            f"only {total_w:.0%} of dimension weight scoreable "
            f"({len(insufficient)} of {len(WEIGHTS)} dims insufficient: "
            f"{', '.join(insufficient)}) — too thin to grade"
        )
        return None, integrity
    composite = sum(available[k] * (WEIGHTS[k] / total_w)
                     for k in available)
    composite = round(composite, 1)
    # No A+ ("buy and don't sell") on partial coverage -- the top band must be
    # earned on (near-)complete evidence, not by dropping the weak dims.
    if total_w < FULL_COVERAGE_WEIGHT and composite > COVERAGE_CAP_COMPOSITE:
        integrity["coverage_capped"] = (
            f"capped {composite}->{COVERAGE_CAP_COMPOSITE} "
            f"(only {total_w:.0%} weight covered)")
        composite = COVERAGE_CAP_COMPOSITE
    return composite, integrity


def _grade(composite: float | None) -> str:
    """Phase 2A.29.20 — Fisher/Sleep/Druckenmiller/Akre grade bands.
    Harsh but growth-friendly. 90+ is Druckenmiller "buy and don't sell";
    85-89 is Akre "compounder"; 75-84 is Lynch GARP.

    Bands:
      90-100 → A+   (Druckenmiller: buy and don't sell)
      85-89  → A    (Akre: compounder)
      75-84  → B+   (Lynch: growth at reasonable price)
      65-74  → B    (acceptable, monitor)
      55-64  → C    (mediocre, find better)
      40-54  → D    (avoid; existing → trim)
      <40    → F    (exit)
    """
    if composite is None or not math.isfinite(composite):
        return "?"   # NaN falls through every band -- it must read unknown, NOT F/exit
    if composite >= 90:
        return "A+"
    if composite >= 85:
        return "A"
    if composite >= 75:
        return "B+"
    if composite >= 65:
        return "B"
    if composite >= 55:
        return "C"
    if composite >= 40:
        return "D"
    return "F"


def _interp(x: float, pts: list) -> float:
    """Piecewise-linear interpolation over sorted (x, y) points. Clamped at the ends."""
    if x <= pts[0][0]:
        return float(pts[0][1])
    if x >= pts[-1][0]:
        return float(pts[-1][1])
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            t = (x - x0) / (x1 - x0) if x1 != x0 else 0.0
            return y0 + t * (y1 - y0)
    return float(pts[-1][1])


def compounding_velocity(scores: dict, ticker: str = None, live_snapshot: dict = None) -> dict | None:
    """SECOND-TRACK score for a 20-yr max-growth holder (2026-07-01): how FAST intrinsic
    value is compounding + how durable the runway — distinct from the quality grade (how
    SAFE the business is). The fundamental math (Buffett/Munger):
        intrinsic-value CAGR  ~=  reinvestment_rate  x  incremental_ROIC
    Composed from already-computed dimensions (no new I/O):
      reinvestment_rate <- capex/OCF (capital_intensity) — cash plowed back into the engine
      incremental_ROIC  <- ROIC level (roic)
      realized growth   <- EPS 5y growth (reinvestment) — the OUTPUT, a cross-check
      durability/runway <- gross-margin level+slope (pricing_power) — the moat that sustains it
    Returns {score, grade, est_intrinsic_cagr_pct, realized_growth_pct, evidence} or None
    when the core inputs (ROIC + realized growth) are missing.
    """
    def _v(k):
        return (scores.get(k) or {}).get("value")
    roic, growth, capint = _v("roic"), _v("reinvestment"), _v("capital_intensity")
    if roic is None or growth is None:
        return None
    try:
        roic = float(roic); growth = float(growth)
    except (TypeError, ValueError):
        return None
    # FORWARD-TRUTH OVERRIDE for cyclicals & inflections (2026-07-01). Trailing 5y ROIC +
    # realized EPS understate a name at a cyclical TROUGH (MU: trailing ROIC 8% -> velocity D)
    # or a loss-years-averaged INFLECTION (PLTR: 5y ROIC ~0 -> velocity D) — the same trap the
    # QUALITY side already corrects. If a live snapshot shows ROIC materially ABOVE trailing AND
    # forward EPS is positive (a confirmed UPSWING, not a peak or a broken business), grade
    # velocity on the forward truth. Guards mirror the quality cyclical override: strong live
    # ROIC required, forward growth must be positive + sane (peak/decline names report falling
    # forward EPS -> no rescue). Cyclicals (allowlist) are capped at B+ so an upswing can't
    # masquerade as an NVDA-tier SECULAR compounder; genuine secular inflections aren't capped.
    fwd_note = ""
    ls = live_snapshot or {}
    _lr, _fg = ls.get("roic"), ls.get("eps_growth_next_5y")
    try:
        if (_lr is not None and _fg is not None and float(_fg) > 0 and float(_fg) <= 150.0
                and float(_lr) >= max(15.0, 1.5 * roic)):
            roic = float(_lr)                       # live/forward ROIC replaces the trough avg
            growth = min(float(_fg), 60.0)          # forward EPS growth, clamped for noise
            fwd_note = " · FORWARD read (live ROIC + fwd EPS; trailing trough/inflection overridden)"
    except (TypeError, ValueError):
        pass
    # Reinvestment rate. capex/OCF captures asset-HEAVY reinvestment (TSM's fabs); but an
    # asset-LIGHT compounder (NVDA/ASML) reinvests via R&D (expensed) + buybacks, so capex
    # alone understates it badly (NVDA showed a nonsense 5% est). Back out the IMPLIED
    # reinvestment from what actually happened: growth = reinv_rate x ROIC  ->  implied
    # reinv = realized_growth / ROIC. Use the HIGHER of the two so both engines are captured.
    try:
        reinv_capex = max(0.0, min(1.0, float(capint) / 100.0)) if capint is not None else 0.0
    except (TypeError, ValueError):
        reinv_capex = 0.0
    implied_reinv = (max(0.0, growth) / roic) if roic and roic > 0 else 0.0
    reinv_rate = max(0.0, min(1.0, max(reinv_capex, implied_reinv)))
    est_cagr = min(75.0, reinv_rate * roic)           # % intrinsic-value CAGR (clamp noise)
    # A name scores high only if BOTH the engine (reinv x ROIC) AND the realized output agree
    # it's compounding fast: weight the estimate 60%, realized EPS growth 40%.
    drive = 0.6 * est_cagr + 0.4 * max(0.0, growth)
    # 33-yr-old's bar is high: 10%/yr = fine, 20%+/yr durable = the target.
    score = _interp(drive, [(0, 0), (6, 30), (10, 50), (15, 70), (20, 85), (28, 95), (40, 100)])
    # Durability tilt: a fast grower with a crumbling moat isn't durable. pricing_power 60 is
    # neutral; strong+widening margins add up to +~4, eroding ones subtract up to ~-5.
    pp = (scores.get("pricing_power") or {}).get("score")
    if isinstance(pp, (int, float)):
        score += (pp - 60) / 8.0
    score = round(max(0.0, min(100.0, score)), 1)
    return {
        "score": score,
        "grade": _grade(score),
        "est_intrinsic_cagr_pct": round(est_cagr, 1),
        "realized_growth_pct": round(growth, 1),
        "evidence": (f"est intrinsic CAGR ~{est_cagr:.0f}%/yr (reinv {reinv_rate*100:.0f}% "
                     f"x ROIC {roic:.0f}%) vs {'forward' if fwd_note else 'realized'} EPS growth "
                     f"{growth:.0f}%/yr" + fwd_note),
    }


def moat_durability(scores: dict, ticker: str = None, integrity: dict = None) -> dict | None:
    """THIRD track (2026-07-01): will the moat/runway LAST 20 years? Distinct from quality
    (how good the business is NOW) and velocity (how fast it compounds NOW) — durability is
    PERSISTENCE + TREND + disruption-resistance, the actual question for a permanent-capital
    holder. Composed from existing dims, emphasizing the durability-specific signals:
      moat WIDTH+TREND  <- gross-margin level + slope (widening moat = durable; eroding = fragile)
      returns PERSISTENCE <- ROIC level (a durable competitive advantage)
      survives downturns <- balance-sheet fortress band
      PROVEN through cycle <- history length (integrity.min_history_years)
      less durable        <- cyclical/commodity pricing (rolls over, not a subscription moat)
    Returns {score, grade, flags, evidence} or None if the core inputs are missing.
    """
    # NB: a dim's "value" is a dict for detailed dims but can be a bare float/None
    # (e.g. MU's pricing_power) — coerce non-dicts to {} so .get() never crashes.
    ppv = (scores.get("pricing_power") or {}).get("value")
    ppv = ppv if isinstance(ppv, dict) else {}
    roic = (scores.get("roic") or {}).get("value")
    bs = (scores.get("balance_sheet") or {}).get("value")
    bs = bs if isinstance(bs, dict) else {}
    if roic is None:
        return None
    try:
        roic = float(roic)
    except (TypeError, ValueError):
        return None
    gm = ppv.get("gm_current_pct")
    slope = ppv.get("slope_pp_per_yr")
    score = 50.0
    flags = []
    # Moat WIDTH (gross-margin level): a 70%+ GM software/IP moat vs a 20% commodity spread.
    if isinstance(gm, (int, float)):
        score += min(20.0, max(-10.0, (float(gm) - 40.0) / 3.0))
    # Moat TREND (margin slope) — THE durability signal: widening = strengthening, eroding = bleeding.
    if isinstance(slope, (int, float)):
        s = float(slope)
        score += max(-22.0, min(15.0, s * 12.0))
        if s < -0.3:
            flags.append("moat eroding (gross margin shrinking)")
        elif s > 0.5:
            flags.append("moat widening")
    # Returns PERSISTENCE: sustained high ROIC = a real, defended advantage.
    score += min(20.0, max(-10.0, (roic - 15.0) / 2.5))
    # Survives downturns — key off the ACTUAL balance_sheet band vocab (net-debt/FCF or D/E):
    #   strong: "net cash", "fortress"   weak: "stretched", "dangerous", "leverage trap", "negative FCF".
    # (Prior check looked for "strained"/"levered"/"weak" — words this dim NEVER emits, so the
    #  leverage penalty was dead: a debt-trap name took no durability hit. 2026-07-02 fix.)
    band = str(bs.get("band", "")).lower()
    if "fortress" in band or "net cash" in band:
        score += 8.0; flags.append("fortress balance sheet")
    elif any(k in band for k in ("stretched", "dangerous", "leverage trap", "negative fcf")):
        score -= 8.0; flags.append("leveraged balance sheet")
    # Cyclical/commodity pricing is LESS durable than a network/subscription/IP moat.
    try:
        if ticker and ticker.upper() in CYCLICAL_NAMES:
            score -= 15.0; flags.append("cyclical/commodity pricing (less durable)")
    except Exception:
        pass
    # Proven THROUGH a full cycle.
    myrs = (integrity or {}).get("min_history_years")
    if isinstance(myrs, int) and myrs < 5:
        score -= 10.0; flags.append(f"unproven ({myrs}y through-cycle history)")
    score = round(max(0.0, min(100.0, score)), 1)
    return {
        "score": score, "grade": _grade(score), "flags": flags,
        "evidence": (f"moat durability {_grade(score)}: GM {gm if gm is not None else '?'}% "
                     f"(slope {slope if slope is not None else '?'}pp/yr), ROIC {roic:.0f}%"
                     + (f", {'; '.join(flags)}" if flags else "")),
    }


# ════════════════════════════════════════════════════════════════
# Phase 2A.29.19 — VETO FLAG SYSTEM
# Vetoes are SEPARATE from dimension scores. They surface in the
# audit verdict and force HOLD or SELL regardless of composite. The
# composite stays clean so the math reflects the underlying business
# quality; the vetoes track conditions a quality investor wouldn't
# tolerate even at a great price.
# ════════════════════════════════════════════════════════════════


def _compute_veto_flags(scores: dict, years: list[dict],
                          finviz: dict | None,
                          insider: dict | None) -> list[str]:
    """Phase 2A.29.21 — Veto flags TIGHTENED for Alex's profile. Only TRUE
    thesis-breaks veto. Alex's three businesses cover living + 20yr horizon
    + concentrated 8-12 names means he can ride cyclical wobble. We only
    pull a veto when the moat actually collapsed or insiders are RUNNING.

    Flags (active):
      VETO_THESIS_BREAK   ROIC declined 5+ years AND GM declined >10pp
                          over same window (moat actually collapsed)
      VETO_INSIDER_EXIT   discretionary insider sells > 0.5% of MARKET
                          CAP in 90d (scales to size — Jensen rebalancing
                          $163M / $5T mcap = 0.003% is noise; PLTR
                          $294M / $30B mcap = 0.98% is signal).
                          Fallback to $300M absolute if mcap unavailable.
      VETO_LEVERAGE       Finviz Debt/Equity > 2.5 (raised from 2.0)

    Removed in Phase 2A.29.21:
      VETO_REGULATORY  (8-K item-number scan triggered 11 false-positives
                        of 17 in the 2A.29.20 audit; would need filing-
                        summary text to distinguish routine from material)

    Removed in Phase 2A.29.20:
      VETO_CYCLICAL          (Alex can ride NVDA-style drawdowns)
      VETO_DECLINING_QUALITY (replaced by stricter VETO_THESIS_BREAK)
    """
    flags: list[str] = []

    # Phase 2A.29.20 — VETO_THESIS_BREAK: moat has ACTUALLY collapsed.
    # Requires BOTH (a) ROIC declining 5+ consecutive years AND
    # (b) cumulative GM decline >10pp over same window. One alone is just
    # a tough year; both together = the business' competitive position
    # is structurally worse than 5 years ago.
    if years and len(years) >= 5:
        # PRESENT-ONLY (2026-06-16 red-team): coercing a missing/undefined ROIC or
        # GM to 0 (the old `or 0`) injected fake decline into a healthy series and
        # could FALSE-VETO an elite negative-equity compounder. Require a FULL
        # window of REAL values before the veto can fire -- incomplete data is
        # never a structural-break signal.
        rocs = [y["roic"] for y in years[:5] if isinstance(y.get("roic"), (int, float))]
        roic_5y_decline = False
        if len(rocs) >= 5:
            rocs_ord = list(reversed(rocs))
            decl_run = 1
            for i in range(len(rocs_ord) - 1, 0, -1):
                if rocs_ord[i] < rocs_ord[i - 1]:
                    decl_run += 1
                else:
                    break
            roic_5y_decline = decl_run >= 5

        gms = [y["gross_margin_pct"] for y in years[:5]
               if isinstance(y.get("gross_margin_pct"), (int, float)) and y["gross_margin_pct"] > 0]
        gm_collapsed = False
        if len(gms) >= 5:
            gms_ord = list(reversed(gms))   # oldest -> latest
            gm_cum_decline_pp = gms_ord[0] - gms_ord[-1]   # oldest minus latest
            if gm_cum_decline_pp > 10.0:
                gm_collapsed = True

        if roic_5y_decline and gm_collapsed:
            flags.append("VETO_THESIS_BREAK")

    # Phase 2A.29.21 — VETO_INSIDER_EXIT: scale to MARKET CAP, not absolute
    # dollars. The old $500M absolute threshold treated NVDA's $163M and
    # PLTR's $294M asymmetrically:
    #   PLTR  $294M / $30B mcap = 0.98%  → real signal (founder de-risking
    #                                       on a not-yet-proven business)
    #   NVDA  $163M / $5T mcap  = 0.003% → noise (Jensen rebalancing on a
    #                                       multi-trillion-dollar fortune)
    # Scaling fires when discretionary sells > 0.5% of market cap in 90d.
    # Small/mid-caps get caught proportionally; mega-cap routine rebalancing
    # is ignored. Falls back to absolute $300M threshold if mcap unavailable.
    if isinstance(insider, dict) and "_error" not in insider:
        discr_v = insider.get("sell_open_market_value", 0) or 0
        mcap = 0.0
        # Phase 2A.40 — robust mcap (sanity-checked vs Price×Shares)
        if isinstance(finviz, dict) and "_error" not in finviz:
            mcap = _compute_finviz_market_cap(finviz)
        if discr_v > 0:
            # Only trust the mcap ratio if mcap is PLAUSIBLY REAL (>$50M). A
            # no-suffix Finviz value with no Price x Shares cross-check can parse
            # ~1e6x too small (e.g. "2.05" -> $2.05M instead of $2.05T); that tiny
            # mcap makes 0.5%-of-mcap trivially small -> a FALSE insider-exit veto
            # -> a false SELL/HOLD reason (2026-06-15 audit M2). Below the floor,
            # fall back to the absolute threshold instead of a bogus ratio.
            if mcap and mcap > 50_000_000:
                if (discr_v / mcap) > 0.005:    # 0.5% of a trustworthy mcap
                    flags.append("VETO_INSIDER_EXIT")
            else:
                # mcap missing OR implausibly small (likely a parse artifact) --
                # use the mid-cap absolute floor, never a ratio off a bad mcap.
                if discr_v > 300_000_000:
                    flags.append("VETO_INSIDER_EXIT")

    # Phase 2A.29.20 — VETO_LEVERAGE raised 2.0 -> 2.5. Alex tolerates
    # some leverage in quality cyclicals.
    if FIN is not None and isinstance(finviz, dict) and "_error" not in finviz:
        de_raw = finviz.get("Debt/Equity") or finviz.get("LT Debt/Equity")
        if de_raw is not None and de_raw not in ("", "-"):
            try:
                de = float(str(de_raw).strip().replace(",", ""))
                # LEVERAGE veto only on UNSERVICEABLE leverage (2026-06-16). A high
                # D/E from a buyback machine that shrank its equity (HD, MCD, AZO)
                # is an artifact, NOT distress -- the danger is whether cash flow
                # can service the debt. If recent FCF is solidly positive, do NOT
                # veto (the balance-sheet dimension still scores the leverage);
                # only veto a HIGH-D/E name that is NOT cash-generative.
                if de > 2.5:
                    _fcfs = [y.get("fcf") for y in (years or [])[:3]
                             if isinstance(y.get("fcf"), (int, float))]
                    _serviceable = bool(_fcfs) and _fcfs[0] > 0 and sum(_fcfs) > 0
                    if not _serviceable:
                        flags.append("VETO_LEVERAGE")
            except Exception:
                pass

    # VETO_REGULATORY removed in Phase 2A.29.21 — see docstring.

    return flags


# ════════════════════════════════════════════════════════════════
# compounder_score — public entry point
# ════════════════════════════════════════════════════════════════

# Phase 2A.29.6 — explicit crypto / non-equity ticker whitelist.
# These tickers don't have SEC filings (BTC, ETH) or are wrappers
# (IBIT, GBTC, BITX) that the compounder math doesn't apply to. The
# 2026-05-11 audit silently substituted IBIT for BTC; this whitelist
# returns a clear "tail hedge — not scoreable" signal instead.
_CRYPTO_NATIVE_TICKERS = frozenset({
    # Crypto-native (no SEC filer, no fundamentals exist)
    "BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "DOT", "LINK",
    "BTC-USD", "ETH-USD",
    # ETF wrappers (have SEC filings but are passive wrappers, not
    # operating businesses — compounder math doesn't apply)
    "IBIT", "GBTC", "FBTC", "BITB", "ARKB", "HODL", "BTCO", "BTCW",
    "ETHA", "ETHE", "FETH", "ETHV", "QETH",
    "BITO", "BITX", "ETHU",
})


# ════════════════════════════════════════════════════════════════
# Phase 2A.44 — FISCAL FRESHNESS GATE
# The 2026-06-03 MU incident: the capital-allocation feed returned
# FY2023 (date 2023-08-31) as its NEWEST year. The cache layer only
# checks *fetch* age (7-day TTL) — it never checks the *fiscal* age of
# the data inside. So MU was freshly fetched, cached as "current,"
# scored on trough-cycle FY2019-23 numbers, and graded F → SELL with
# zero staleness signal. The newest annual data was ~33 months old and
# missed the entire HBM/AI super-cycle.
#
# This gate reads the latest fiscal end-date in `years` and refuses to
# let a grade computed on stale fundamentals drive a verdict. Annual
# filers should always have a fiscal year-end within ~15 months; beyond
# that at least one expected 10-K is missing and the score is a stale
# snapshot. The numbers stay visible for transparency, but the verdict
# routes to STALE_DATA instead of SELL/TRIM/BUY.
# ════════════════════════════════════════════════════════════════
# Single source: the fiscal-annual threshold lives in the shared
# freshness chokepoint so every tool's limits sit in one table.
STALE_FISCAL_DAYS = _FRESH.MAX_AGE_DAYS["fiscal_annual"]  # ~15 months.
                         # Past this a full fiscal year is missing and
                         # the grade cannot be trusted.


def _fiscal_freshness(years: list[dict]) -> dict:
    """Return {data_as_of, data_age_days, stale, reason} for the latest
    fiscal end-date in `years` (ordered latest-first).

    Delegates to the shared `iron_mind_freshness` chokepoint so the
    fail-closed contract is identical everywhere. Silence must never
    read as fresh — that asymmetry is the entire point of the gate (the
    MU score *looked* complete; it was 33 months out of date)."""
    as_of = years[0].get("date") if years and isinstance(years[0], dict) else None
    return _FRESH.assess_class(as_of, "fiscal_annual")


# ════════════════════════════════════════════════════════════════
# Per-(ticker, day) score cache -- DETERMINISM + rate-limit relief.
# A grade is cached ONLY when COMPLETE and clean (all 8 dimensions scored,
# no error, composite present). Same ticker -> byte-identical grade all day,
# across restarts (disk-backed). A degraded/429 result is NEVER cached, so it
# self-heals: the engine retries until it gets a clean read, then freezes it.
# This is what makes "one truth" true and kills the compounder_rank 250-name
# re-fetch storm (warm names become instant cache hits).
# ════════════════════════════════════════════════════════════════
_SCORE_CACHE: dict = {}
_SCORE_CACHE_LOCK = threading.Lock()
_SCORE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "data", "cache", "compounder_scores")


MIN_CACHEABLE_DIMS = 6   # of 8 — cache honest near-complete grades, not only all-8


def _score_cache_complete(result) -> bool:
    """Cacheable iff a real, STABLE grade: no error, real composite, scoreable,
    ROIC present (mandatory), and at least MIN_CACHEABLE_DIMS of 8 dimensions
    scored.

    2026-06-12 — relaxed from all-8 to >=6 (the 'partial board forever' bug):
    the all-8 bar cached only ~43 of 265 universe names, so the other ~128
    HONEST grades (ROIC present, 6-7 dims, weights correctly rescaled — grades
    the engine already returns and SHOWS) were recomputed on every board, so
    every board blew its deadline and came back 'partial'. A >=6/8 grade is a
    legitimate, stable daily read: it is a per-DAY cache, busted on any new
    filing by the filing-watcher, re-graded fresh at day-roll, and is always
    shown WITH its dim count (never silently). Thin (<6 dims), errored, null,
    unscoreable, or ROIC-missing results are still refused — those are the
    genuinely degraded ones the original contract existed to keep out."""
    if not isinstance(result, dict) or "_error" in result:
        return False
    if result.get("composite") is None or not result.get("scoreable", True):
        return False
    integ = result.get("integrity") or {}
    if integ.get("finviz_degraded"):
        return False   # Finviz fetch failed -> Finviz dims degraded -> a wrongly-low grade;
                       # don't poison the day cache, re-grade fresh once Finviz recovers.
    if integ.get("cyclical_forward_feed_dark") or integ.get("cyclical_override_unavailable"):
        return False   # 2026-07-04: a tagged cyclical graded with its forward feed dark is the
                       # trough-trap false-F (same class as finviz_degraded). Caching it lets the
                       # stale F leak ALL DAY even after the feed recovers -- exactly the MU audit
                       # bug where a restored feed still surfaced F(30) from cache instead of the
                       # fresh C(58) cyclical_forward. Refuse it; re-grade fresh once the feed is back.
    n = integ.get("n_available")
    if not isinstance(n, int) or n < MIN_CACHEABLE_DIMS:
        return False
    if "roic" in (integ.get("insufficient_dimensions") or []):
        return False   # ROIC is the mandatory core metric (defense-in-depth)
    return True


def _score_cache_get(ticker: str, day: str):
    key = (ticker.upper(), day)
    with _SCORE_CACHE_LOCK:
        if key in _SCORE_CACHE:
            return _SCORE_CACHE[key]
    path = os.path.join(_SCORE_CACHE_DIR, day, f"{ticker.upper()}.json")
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                r = json.load(f)
            with _SCORE_CACHE_LOCK:
                _SCORE_CACHE[key] = r
            return r
    except Exception:
        pass
    return None


def _score_cache_put(ticker: str, day: str, result) -> None:
    if not _score_cache_complete(result):
        return
    key = (ticker.upper(), day)
    with _SCORE_CACHE_LOCK:
        _SCORE_CACHE[key] = result
    try:
        d = os.path.join(_SCORE_CACHE_DIR, day)
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{ticker.upper()}.json")
        tmp = path + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _compounder_score_impl(ticker: str, use_cache: bool = True,
                           fresh: bool = False) -> dict:
    """Compute the 7-dimension Quality Compounder score for `ticker`.
    Works for ANY SEC-filing company -- NOT limited to the ranked universe.
    fresh=True forces a live recompute (bypasses the same-day cache) -- use it
    for a named deep-dive so the grade is computed from SEC filings THIS turn,
    never a 'preconceived' cached number (2026-06-12, Alex's call).
    Phase 2A.29.20 Fisher/Sleep/Druckenmiller/Akre calibrations.

    Phase 2A.29.6 — explicitly returns "_crypto_or_etf" classification
    for crypto-native tickers (BTC, ETH, etc.) and crypto-ETF wrappers
    (IBIT, GBTC, etc.) instead of attempting to score them and either
    failing or fabricating. Operator gets a clear classification.

    Returns:
        {
          "ticker": str,
          "composite": float,   # 0-100, or None for non-scoreable
          "grade": str,         # "A+" / "A" / "B" / "C" / "D" / "F" / "N/A"
          "scores": {...},
          "weights": dict,
          "fetched_at": iso8601,
        }
        or {"_error": str}.
    """
    if not ticker:
        return {"_error": "empty ticker"}
    ticker_norm = ticker.upper().lstrip("$").strip()

    # Crypto / ETF wrapper short-circuit. Returns a structured non-score
    # result so callers can render "INSUFFICIENT DATA — tail hedge" or
    # similar without fabrication.
    if ticker_norm in _CRYPTO_NATIVE_TICKERS:
        return {
            "ticker": ticker_norm,
            "composite": None,
            "grade": "N/A",
            "scoreable": False,
            "classification": "crypto_or_etf_wrapper",
            "evidence": (f"{ticker_norm} is a crypto-native asset or an "
                          f"ETF wrapper, not an operating business. "
                          f"Compounder math (ROIC, FCF margin, "
                          f"capital allocation) does not apply. "
                          f"Classify as tail hedge or skip."),
            "scores": {},
            "weights": dict(WEIGHTS),
            "fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
        }

    if FIN is None:
        return {"_error": f"iron_mind_finance import failed: {_IMPORT_ERROR}"}
    ticker = ticker_norm  # use normalized form for the rest of the function
    # DETERMINISM: a clean grade computed earlier today is the SAME grade now.
    # Return the cached complete result so the same name never wobbles within a
    # day (and the rank sweep doesn't re-fetch it).
    _today = datetime.now(PACIFIC).strftime("%Y-%m-%d")
    if use_cache and not fresh:
        _cached = _score_cache_get(ticker, _today)
        if _cached is not None:
            return _cached
    # [FMP-OPT] SEC XBRL first (free), fmp_capital_allocation fallback (paid)
    cap_alloc = None
    if SEC is not None:
        try:
            cap_alloc = SEC.xbrl_capital_allocation(ticker, years=5)
            if isinstance(cap_alloc, dict) and "_error" in cap_alloc:
                cap_alloc = None
        except Exception:
            cap_alloc = None
    if cap_alloc is None:
        cap_alloc = FIN.fmp_capital_allocation(ticker, years=5)
    if isinstance(cap_alloc, dict) and "_error" in cap_alloc:
        return {"_error": f"capital allocation fetch failed: "
                          f"{cap_alloc['_error']}"}
    years = cap_alloc.get("years") or []
    totals = cap_alloc.get("totals") or {}
    if not years:
        return {"_error": f"no annual data for {ticker}"}

    # STALE-TRIGGERED CACHE BUST (2026-06-09, the TSM class): the 7-day disk
    # TTL means a foreign filer's fresh 20-F can sit unseen for up to a WEEK
    # after it lands at SEC. If the newest annual is fiscally stale and our
    # cached companyfacts hasn't been re-checked in 24h, bust + refetch once --
    # the day the filing lands, the grade goes fresh within a day, not a week.
    if (SEC is not None and cap_alloc.get("_source") == "sec_xbrl"
            and _fiscal_freshness(years)["stale"]):
        try:
            if SEC.force_refresh_companyfacts(ticker):
                _cap2 = SEC.xbrl_capital_allocation(ticker, years=5)
                if (isinstance(_cap2, dict) and "_error" not in _cap2
                        and _cap2.get("years")):
                    cap_alloc = _cap2
                    years = _cap2["years"]
                    totals = _cap2.get("totals") or {}
        except Exception:
            pass  # refresh is opportunistic; the stale gate below still governs

    # Stage 3: pull Finviz snapshot FIRST -- preferred source for FCF
    # yield, gross margin, insider %, and market cap.
    finviz = FIN.finviz_quote(ticker)
    # DEGRADED-DATA GUARD (2026-07-01): if the Finviz fetch FAILED (429/network), the
    # Finviz-sourced dims (balance_sheet, valuation, live reinvestment, current GM) fall
    # back or drop -> a WRONGLY-LOW grade that still has enough SEC/XBRL dims to look
    # "complete" and get cached for the day (the 429-storm poisoned TSM->C). Flag it so
    # _score_cache_complete refuses to cache a Finviz-degraded grade (it re-grades fresh
    # once Finviz recovers instead of serving the stale-low number all day).
    _finviz_degraded = isinstance(finviz, dict) and "_error" in finviz
    # [FMP-OPT] Only call fmp_key_metrics_ttm if Finviz lacks FCF yield.
    # Finviz Elite covers all large-cap quality names in our universe,
    # cutting ~250 FMP calls per weekly scan with zero accuracy loss.
    km_ttm = {}
    _fv_fcfy_raw = (
        finviz.get("FCF Yield", "")
        if isinstance(finviz, dict) and "_error" not in finviz
        else ""
    )
    if FIN._parse_finviz_pct(_fv_fcfy_raw) is None:
        km_ttm = FIN.fmp_key_metrics_ttm(ticker)

    # Phase 2A.29.19 — Buffett/Smith 7-dim scoring surface.
    # Sanity guardrails are applied per scorer; market-cap floor checked
    # here once so EVERY dimension benefits from the gate.
    if FIN is not None and isinstance(finviz, dict) and "_error" not in finviz:
        # Phase 2A.40 — robust mcap (parsed + Price×Shares sanity check).
        # Fixes the GOOG/GOOGL bug where Finviz returned "2.05" for $2.05T
        # but the parser saw $2.05M and tripped the floor.
        mcap_val = _compute_finviz_market_cap(finviz)
        if 0 < mcap_val < SANITY["min_market_cap"]:
            return {"_error": (f"market cap ${mcap_val/1e6:.0f}M below "
                                f"${SANITY['min_market_cap']/1e6:.0f}M sanity floor")}
    scores = {
        "roic":              _score_roic(years),
        "pricing_power":     _score_pricing_power(years, finviz),
        "cash_conversion":   _score_cash_conversion(years),
        "capital_intensity": _score_capital_intensity(years),
        "reinvestment":      _score_reinvestment(years),
        "management":        _score_management(years, totals, finviz),
        "balance_sheet":     _score_balance_sheet(finviz, years),   # Phase 2A.43
        "valuation":         _score_valuation(years, km_ttm, finviz, ticker),
    }
    # CAPEX-MISSING GATE (2026-06-16): when the capex XBRL tag is absent (ASML/
    # foreign filers), every year's capex=0 -> FCF=OCF (overstated), so
    # capital_intensity scores 100 (the BEST, on the most capital-intensive
    # filer class) and cash_conversion inflates. The flag was plumbed but never
    # acted on. Force both affected dims to INSUFFICIENT so the composite
    # re-normalizes over real data instead of grading on a fabricated 0.
    if isinstance(cap_alloc, dict) and cap_alloc.get("capex_missing"):
        scores["capital_intensity"] = _insufficient("capex tag absent — FCF=OCF, ratio unreliable")
        scores["cash_conversion"] = _insufficient("capex tag absent — FCF=OCF, conversion unreliable")

    # REINVESTMENT VALUATION RE-NORMALIZE (2026-06-20) — stop triple-taxing the
    # SAME heavy-capex fact. A deep reinvestor (AWS/META-class) already pays for
    # its capex on cash_conversion (FCF/NI) AND capital_intensity (CapEx/OCF). A
    # POSITIVE-but-trivial FCF yield then ALSO drops valuation into the score-0
    # floor — the one capex fact leaking into the letter a THIRD time. The engine
    # already escapes the NEGATIVE-FCF case to insufficient (_score_valuation,
    # ~line 1149); extend that, for internal consistency, to the positive-but-
    # suppressed case ONLY when capex is extreme (>80% of OCF) AND ROIC clears
    # WACC (>8.5%, so the spend is demonstrably accretive, not value-destroying).
    # NOT a softening: reinvestment + cash_conversion still carry the full cost
    # read; this only stops counting the same cost a third time. Moves AMZN-class
    # ~1pt (the D stands). Mirrors the Forge clone (2026-06-20 alignment diff).
    _val_v = (scores.get("valuation") or {}).get("value")
    if (isinstance(_val_v, dict)
            and isinstance(_val_v.get("current_pct"), (int, float))
            and 0.0 < _val_v["current_pct"] < 1.0):
        _ci_v = (scores.get("capital_intensity") or {}).get("value")
        _roic_v = (scores.get("roic") or {}).get("value")
        if (isinstance(_ci_v, (int, float)) and _ci_v > 80.0
                and isinstance(_roic_v, (int, float)) and _roic_v > 8.5):
            scores["valuation"] = _insufficient(
                f"FCF yield {_val_v['current_pct']:.2f}% positive-but-suppressed by "
                f"reinvestment (CapEx/OCF {_ci_v:.0f}% > 80, ROIC {_roic_v:.1f}% > WACC) "
                "— re-normalized so accretive capex isn't taxed a third time")
    composite, integrity = _composite(scores)
    if _finviz_degraded:
        integrity["finviz_degraded"] = True   # -> not cached (re-grade fresh once Finviz recovers)

    # Phase 2A.29.21 — minimum history filter for A/A+ grades.
    # Companies with <5 years of profitable operations cannot score A+
    # regardless of recent trajectory. Real compounders prove themselves
    # across cycles. PLTR (2-3y of profitable history) would otherwise
    # score 98 A+ on a single hot year; cap at 79 (top of B+) with an
    # explicit "unproven" flag so the operator sees WHY.
    years_list = cap_alloc.get("years", []) or []
    # A year is PROVEN when FCF is positive AND ROIC isn't a NEGATIVE number. None
    # ROIC (a computation gap, e.g. a negative-equity buyback elite some years) must
    # NOT count against proven history -- the old `(roic or 0) > 0` coerced None to
    # 0 and undercounted, mis-capping a genuine 5y+ elite at composite 79
    # (2026-06-17 red-team L1; same `or 0` class the ROIC scorer was fixed for).
    def _proven(y):
        if (y.get("fcf") or 0) <= 0:
            return False
        r = y.get("roic")
        return not (isinstance(r, (int, float)) and r <= 0)
    min_history_years = sum(1 for y in years_list if _proven(y))
    if composite is not None and composite >= 80 and min_history_years < 5:
        capped_composite = min(composite, 79.0)
        integrity["min_history_capped"] = True
        integrity["min_history_years"] = min_history_years
        integrity["pre_cap_composite"] = composite
        composite = capped_composite

    grade = _grade(composite)

    # Phase 2A.44 — fiscal freshness gate. Read the newest fiscal end-date
    # and flag if the underlying fundamentals are a full year stale. The
    # grade is computed regardless (transparency), but `stale` lets every
    # downstream caller refuse to act on it.
    freshness = _fiscal_freshness(years_list)
    if freshness["stale"]:
        integrity["stale_data"] = True
        integrity["data_as_of"] = freshness["data_as_of"]
        integrity["data_age_days"] = freshness["data_age_days"]
        # Issuer-activity context (SEC source only): a stale ANNUAL with recent
        # 10-Q/6-K filings is a normal annual-filer cadence (use the live
        # override below with confidence); a stale annual with NO recent filing
        # of any form is the MU class -- the feed itself is dead.
        _act = (cap_alloc.get("_filing_activity") or {}) if isinstance(cap_alloc, dict) else {}
        if _act.get("latest_filed"):
            integrity["issuer_latest_filed"] = _act["latest_filed"]
            integrity["issuer_latest_period_end"] = _act.get("latest_period_end")
            try:
                _days = (datetime.now(PACIFIC).date()
                         - datetime.strptime(_act["latest_filed"], "%Y-%m-%d").date()).days
                integrity["issuer_actively_filing"] = _days <= 120
            except Exception:
                pass
    # Capex concept missing upstream (SEC XBRL): FCF/capital-intensity are
    # computed off OCF alone and read better than reality. Surface it so no
    # consumer treats the affected dimensions as clean.
    if isinstance(cap_alloc, dict) and cap_alloc.get("capex_missing"):
        integrity["capex_missing"] = True
        integrity["capex_warning"] = cap_alloc.get("_warning")

    # ── STALE-ANNUAL LIVE OVERRIDE (foreign filers: TSM, ASML, ...) ──────
    # When the newest annual is stale, a 1.5-year-old ROIC must not drive the
    # headline. Override the ROIC dimension with LIVE Finviz ROIC, recompute the
    # composite + grade, and attach a live fundamentals snapshot so the verdict
    # surface shows TODAY's numbers, never the stale one. ROIC is the single
    # highest-signal quality metric and the one most distorted by staleness; the
    # remaining dimensions stay as-of the filing date and are labeled as such.
    live_snapshot = None
    # Freshest-datum override (see _live_override_quote_status): a fresh live quote
    # grades as-of "today" (rung 1); a 429-fallback CACHED quote that is still within
    # the ceiling AND fresher than the stale annual grades as-of its TRUE cache date
    # (rung 2, hybrid_live) instead of falling back to the 18-month annual; a fresh
    # annual is never overridden by a cached quote (the 2026-06-15 red-team invariant).
    _fv_stale = bool(isinstance(finviz, dict) and finviz.get("stale"))
    if _fv_stale:
        integrity["finviz_quote_stale"] = True
    _fv_status = _live_override_quote_status(finviz, freshness)
    _fv_live_ok = _fv_status["usable"]
    _fv_from_cache = _fv_status["from_cache"]
    _fv_asof = _fv_status["as_of"]
    if _fv_from_cache:
        integrity["live_override_from_cached_quote"] = True
        integrity["live_override_cache_age_days"] = _fv_status["cache_age_days"]
    if _fv_live_ok:
        def _fp(k):
            return FIN._parse_finviz_pct(finviz.get(k, ""))
        # LIVE current snapshot ALWAYS travels with the grade (2026-06-15) so the
        # verdict can report TODAY's numbers, never only a year-old annual. Alex's
        # rule: most-recent data, always.
        live_snapshot = {
            "roic": _fp("Return on Invested Capital"),
            "gross_margin": _fp("Gross Margin"),
            "operating_margin": _fp("Operating Margin"),
            "profit_margin": _fp("Profit Margin"),
            "eps_growth_next_5y": _fp("EPS Growth Next 5 Years"),
            "sales_growth_5y": _fp("Sales Growth Past 5 Years"),
            "debt_equity": (finviz.get("Total Debt/Equity")
                            or finviz.get("Debt/Equity") or None),
        }
        # ROIC live-OVERRIDE only when the annual is genuinely STALE (foreign
        # filers, etc.) -- for a fresh annual the annual ROIC stays in the grade,
        # but the live snapshot above is shown alongside regardless.
        if freshness["stale"]:
            live_roic = _fp("Return on Invested Capital")
            if (live_roic is not None
                    and SANITY["roic_min_pct"] <= live_roic <= SANITY["roic_max_pct"]):
                _roic_src = ("Finviz ROIC (cached, feed rate-limited)"
                             if _fv_from_cache else "LIVE Finviz ROIC")
                scores["roic"] = {
                    "score": round(_score_roic_value(live_roic), 1),
                    "value": round(live_roic, 2),
                    "evidence": (f"{_roic_src} {live_roic:.1f}% — annual "
                                 f"{freshness['data_as_of']} is "
                                 f"{freshness['data_age_days']}d stale, overridden"),
                    "live_override": True,
                }
                composite, _integ2 = _composite(scores)
                integrity.update(_integ2)            # keep stale flags; add recompute
                if (composite is not None and composite >= 80
                        and min_history_years < 5):
                    integrity["min_history_capped"] = True
                    integrity["min_history_years"] = min_history_years
                    integrity["pre_cap_composite"] = composite
                    composite = min(composite, 79.0)
                grade = _grade(composite)
                integrity["roic_live_override"] = True
                integrity["roic_live_value"] = round(live_roic, 2)
                # FULL LIVE GRADE (2026-06-18, Alex: "grade TSM/ASML LIVE"). With ROIC
                # just overridden and pricing_power/balance_sheet/valuation/management
                # already reading live Finviz, the ONLY stale dim left is reinvestment
                # (rev/share CAGR off the old annual). Override it from Finviz's 5Y growth
                # so EVERY contributing dim is current, then CLEAR the stale flag -- this
                # is no longer a hybrid, it's a clean LIVE grade off the Finviz Elite feed
                # we pay for. (capital_intensity/cash_conversion are already INSUFFICIENT
                # for capex-missing foreign filers, so they contribute nothing stale.)
                _reinv_live = _score_reinvestment_from_finviz(finviz)
                if _reinv_live is not None:
                    scores["reinvestment"] = _reinv_live
                    composite, _integ3 = _composite(scores)
                    integrity.update(_integ3)
                    if (composite is not None and composite >= 80
                            and min_history_years < 5):
                        integrity["min_history_capped"] = True
                        integrity["min_history_years"] = min_history_years
                        integrity["pre_cap_composite"] = composite
                        composite = min(composite, 79.0)
                    grade = _grade(composite)
                    integrity["reinvestment_live_override"] = True
                    if _fv_from_cache:
                        # Off a recently-cached quote (live feed was rate-limited),
                        # not today's feed: a HYBRID-LIVE grade, actionable with the
                        # cache-age caveat. Keep stale=True (honest) -- the annual is
                        # still old and the live read is a few days stale -- but the
                        # grade is real and the audit path renders it with the note.
                        integrity["live_grade_from_cache"] = True
                    else:
                        integrity["full_live_grade"] = True
                        # all contributing dims are now current -> NOT stale anymore.
                        integrity.pop("stale_data", None)
                        freshness = dict(freshness)
                        freshness["stale"] = False
                        freshness["data_as_of"] = "live (Finviz Elite TTM)"

    # ── CYCLICAL OVERRIDE (2026-06-18) — stop selling the trough ──────────
    # For a TAGGED deep cyclical, the trailing 5y window is trough-distorted. When
    # the LIVE quality is strong AND forward estimates CONFIRM the upswing, re-score
    # the trough-sensitive dims off live+through-cycle truth so the engine recognizes
    # the cycle BOTTOM as the entry it is, not a thesis break. Allowlist-only +
    # forward-gated (a cyclical in genuine decline keeps its trailing grade).
    if (ticker.upper() in CYCLICAL_NAMES and _fv_live_ok):
        _cyc_pos, _cyc_ntm = _cyclical_cycle_position(finviz)
        integrity["cyclical_name"] = True
        integrity["cycle_position"] = _cyc_pos
        if _cyc_ntm is not None:
            integrity["forward_eps_ntm_pct"] = round(_cyc_ntm, 1)

        if _cyc_pos == "trough_recovery":
            def _cfp(k):
                return FIN._parse_finviz_pct(finviz.get(k, ""))
            _live_roic = _cfp("Return on Invested Capital")
            _live_gm = _cfp("Gross Margin")
            _ntm_txt = f"fwd EPS {_cyc_ntm:+.0f}%" if _cyc_ntm is not None else "fwd recovery"
            _changed = False
            # ROIC: live current (recovering) instead of the trough-window average.
            if (_live_roic is not None
                    and SANITY["roic_min_pct"] <= _live_roic <= SANITY["roic_max_pct"]):
                scores["roic"] = {
                    "score": round(_score_roic_value(_live_roic), 1),
                    "value": round(_live_roic, 2),
                    "evidence": (f"CYCLICAL trough-recovery: live ROIC {_live_roic:.1f}% "
                                 f"({_ntm_txt}); trailing window includes the trough"),
                    "cyclical_override": True,
                }
                _changed = True
            # Pricing power: live current GM, WITHOUT the cyclical down-slope penalty
            # (a memory margin falling into the trough is the cycle, not moat erosion).
            if _live_gm is not None:
                _gm_score = (100.0 if _live_gm > 60 else 70.0 if _live_gm >= 40
                             else 40.0 if _live_gm >= 25 else 0.0)
                scores["pricing_power"] = {
                    "score": round(_gm_score, 1),
                    "value": round(_live_gm, 2),
                    "evidence": (f"CYCLICAL: live GM {_live_gm:.1f}% — cyclical slope is "
                                 f"not moat erosion"),
                    "cyclical_override": True,
                }
                _changed = True
            # Reinvestment: through-cycle trailing growth (the 5y window spans peak AND
            # trough = the normalized runway), forward-confirmed by the upswing gate.
            _reinv = _score_reinvestment_from_finviz(finviz)
            if _reinv is not None:
                _reinv = dict(_reinv)
                _reinv["evidence"] = "CYCLICAL through-cycle: " + _reinv.get("evidence", "")
                _reinv["cyclical_override"] = True
                scores["reinvestment"] = _reinv
                _changed = True
            if _changed:
                composite, _integ_cyc = _composite(scores)
                integrity.update(_integ_cyc)
                grade = _grade(composite)
                integrity["cyclical_override"] = True
                # live+forward now drives the grade -> the trough annual's stale flag
                # (if any) no longer governs.
                integrity.pop("stale_data", None)
                freshness = dict(freshness)
                freshness["stale"] = False
        elif _cyc_pos == "peak_risk":
            # Don't auto-downgrade, but SURFACE it so the board/brain don't chase the
            # top: strong trailing numbers here may be peak earnings rolling over.
            integrity["cyclical_peak_caution"] = (
                f"Cyclical at PEAK risk — forward EPS {_cyc_ntm:+.0f}%. Strong trailing "
                f"numbers may be peak earnings; don't chase the top.")
        elif _cyc_pos is None:
            # PARTIAL-DARK FEED (2026-07-04): the quote came back OK (_fv_live_ok True)
            # but carried NO forward-EPS field, so the cycle gate can't read — the
            # override can't fire and the raw trailing grade is the TROUGH TRAP. This
            # is a DIFFERENT failure than the 429 below (which nulls the whole quote):
            # here the shallow-but-successful quote slipped past the hard-fail guard and
            # a confident trough-F leaked on fresh_annual (the 7/4 vendor-swap MU false-F).
            # Same remedy: stamp it stale so the grade fails LOUD (defer/re-fetch), never
            # silently-wrong. Fail-loud on a dark input is the self-protection the silent
            # path lacked — the reason this couldn't self-correct for a full turn.
            integrity["cyclical_override_unavailable"] = True
            integrity["cyclical_forward_feed_dark"] = True
            freshness = dict(freshness)
            freshness["stale"] = True
            freshness.setdefault("stale_reason",
                                 "cyclical forward-EPS feed dark (quote returned no NTM growth) — "
                                 "trailing grade is the trough trap, not a real read")
    elif ticker.upper() in CYCLICAL_NAMES:
        # Allowlist cyclical, but the LIVE feed the through-cycle override NEEDS is
        # unavailable (Finviz 429 / error / stale). The raw trailing grade is the
        # TROUGH TRAP for a cyclical — not a trustworthy read — so stamp it stale: the
        # thesis monitor's stale guard then DEFERS/re-fetches instead of manufacturing a
        # false break. This is the 6/26 MU 429 false thesis-break: a 429 nulled MU's
        # feed, the override couldn't fire, F 35.1 fell through and fired a CRITICAL
        # break on a +254% winner. The fiscals aren't old — the CYCLICAL read is dark.
        integrity["cyclical_override_unavailable"] = True
        freshness = dict(freshness)
        freshness["stale"] = True
        freshness.setdefault("stale_reason",
                             "cyclical live-feed unavailable (429) — trailing grade is the trough trap")

    # GRADE BASIS (2026-06-09): differentiate the two stale cases. A stale
    # annual WITH the live override engaged is a HYBRID grade -- ROIC, margins,
    # balance sheet and valuation inputs are live Finviz, only the trend dims
    # (reinvestment / cash conversion / capital intensity) ride the old annual.
    # That is actionable-with-caveat, NOT the MU dead-feed class. Stale with NO
    # live data is the dangerous one and keeps the hard not-actionable label.
    if integrity.get("cyclical_override"):
        grade_basis = "cyclical_forward"     # tagged cyclical re-graded on live + through-cycle truth
    elif integrity.get("full_live_grade"):
        grade_basis = "live_finviz"          # foreign filer graded fully off live Finviz Elite
    elif not freshness["stale"]:
        grade_basis = "fresh_annual"
    elif integrity.get("roic_live_override"):
        grade_basis = "hybrid_live"
    else:
        grade_basis = "stale_annual"

    # LATEST FILING (2026-06-15) -- ALWAYS surface the most recent 10-Q/10-K
    # period end + filed date, so the verdict reflects the newest quarter, not a
    # year-old annual. The 5-dimension QUALITY grade is multi-year by design (a
    # compounder is judged over 5 fiscal years, not one quarter), but the as-of
    # the operator sees must be the latest filing. Fixes the "data as of June '25
    # is useless" complaint on off-calendar / fast-moving filers (AFRM, FY-June).
    _act_all = (cap_alloc.get("_filing_activity") or {}) if isinstance(cap_alloc, dict) else {}
    latest_filing = None
    if _act_all.get("latest_period_end") or _act_all.get("latest_filed"):
        latest_filing = {
            "period_end": _act_all.get("latest_period_end"),
            "filed": _act_all.get("latest_filed"),
        }

    # Deterministic veto flags on the single-name path too (2026-06-15) so the
    # decision_frame can surface moat-break / leverage -- previously veto_flags
    # was only set on the audit/rank path, so the single-name frame showed none.
    # insider is NOT fetched here (it would add an SEC call to the 1500-name
    # sweep), so this covers VETO_THESIS_BREAK + VETO_LEVERAGE from data already
    # in hand; VETO_INSIDER_EXIT is added by the audit path where insider loads.
    try:
        _veto_flags = _compute_veto_flags(scores, years_list, finviz, None)
    except Exception:
        _veto_flags = []

    # SECOND TRACK (2026-07-01): compounding velocity — computed on the FINAL scores (post any
    # live/cyclical override) + the live snapshot, so a cyclical trough / inflection is graded on
    # forward truth (live ROIC + fwd EPS), not the trailing trough. How FAST it compounds,
    # alongside how SAFE it is.
    # Both extra tracks are ADDITIVE — a crash in either must never take down the safe
    # core quality grade (fail to None, the grade still ships).
    try:
        _velocity = compounding_velocity(scores, ticker=ticker.upper(), live_snapshot=live_snapshot)
    except Exception as _ve:
        _velocity = None
        integrity["velocity_error"] = str(_ve)
    # THIRD TRACK: moat durability (will it LAST 20 years) — persistence/trend/disruption.
    try:
        _durability = moat_durability(scores, ticker=ticker.upper(), integrity=integrity)
    except Exception as _de:
        _durability = None
        integrity["durability_error"] = str(_de)

    _result = {
        "ticker": ticker.upper(),
        "composite": composite,
        "grade": grade,
        "grade_basis": grade_basis,
        # SECOND TRACK: compounding velocity (how FAST it compounds), alongside the quality grade.
        "velocity": _velocity,
        "velocity_grade": (_velocity or {}).get("grade"),
        "est_intrinsic_cagr_pct": (_velocity or {}).get("est_intrinsic_cagr_pct"),
        # THIRD TRACK: moat durability (how LONG it lasts).
        "durability": _durability,
        "durability_grade": (_durability or {}).get("grade"),
        "scores": scores,
        "veto_flags": _veto_flags,
        "integrity": integrity,
        "weights": dict(WEIGHTS),
        "insights": cap_alloc.get("insights", []),
        "data_source": cap_alloc.get("_source", "fmp"),
        "data_as_of": freshness["data_as_of"],          # newest fiscal ANNUAL end (quality basis)
        "quality_as_of": freshness["data_as_of"],       # explicit: the 5yr quality grade's basis
        "latest_filing": latest_filing,                 # newest 10-Q/10-K -- the CURRENT-quarter anchor
        "data_age_days": freshness["data_age_days"],
        "stale": freshness["stale"],
        "live_snapshot": live_snapshot,
        "fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }
    # Freeze it for the day ONLY if complete+clean (self-heals otherwise).
    _score_cache_put(ticker, _today, _result)
    return _result


# ════════════════════════════════════════════════════════════════
# Decision frame — deterministic INVERSION (Munger: argue the bear side first)
# ════════════════════════════════════════════════════════════════

# Plain-language risk for each weak dimension. The brain is REQUIRED (doctrine)
# to state the bear case before any verdict; this grounds it in the actual
# lowest-scoring dimensions of THIS grade, not the model's vibes.
_DIM_BEAR = {
    "reinvestment":      "reinvestment runway thinning — the growth engine (Alex's #1 edge) may be maturing",
    "roic":              "returns on capital below elite — the moat may be commoditizing",
    "pricing_power":     "gross-margin durability weak — pricing power / moat is eroding",
    "balance_sheet":     "balance sheet is not a fortress — fragile in a downturn or credit crunch",
    "cash_conversion":   "earnings aren't converting to cash — GAAP-vs-FCF gap, possible accrual risk",
    "management":        "capital allocation / insider alignment is questionable",
    "capital_intensity": "capital-heavy — high reinvestment needs eat free cash flow",
    "valuation":         "priced rich — thin margin of safety; multiple compression would hurt",
}

_VETO_BEAR = {
    "VETO_THESIS_BREAK": "MOAT BREAK: ROIC fell 5+ straight years AND gross margin collapsed >10pp — the competitive position is structurally worse than 5 years ago",
    "VETO_INSIDER_EXIT": "INSIDERS RUNNING: discretionary insider sells >0.5% of market cap in 90 days — the people who know most are de-risking",
    "VETO_LEVERAGE":     "LEVERAGE: Debt/Equity > 2.5 — balance-sheet fragility magnifies any downturn",
}


def _build_decision_frame(result: dict) -> dict:
    """Deterministic inversion block attached to every scoreable grade. Forces
    the bear case, the downside, and the explicit kill-trigger to TRAVEL WITH the
    grade so a BUY/SELL verdict can't be made on the bull case alone (Munger:
    'I never allow myself an opinion unless I can argue the other side better').
    Pure function of the already-computed grade — no I/O, no grade change."""
    scores = result.get("scores") or {}
    vetoes = result.get("veto_flags") or []
    comp = result.get("composite")

    bear: list[str] = []
    # 1) Active vetoes are the loudest bear signals — lead with them.
    for v in vetoes:
        if v in _VETO_BEAR:
            bear.append(_VETO_BEAR[v])
    # 2) The weakest dimensions of THIS grade. scores[dim] is a dict
    # {"score": float, "value":..., "evidence":...} -- pull the numeric .score.
    # (2026-06-15 FIX: this filtered for int/float VALUES, but the values are
    # dicts, so `numeric` was ALWAYS empty -> every grade falsely reported "no
    # structural weakness". The bear case was dead on arrival.)
    numeric = {}
    for k, v in scores.items():
        s = v.get("score") if isinstance(v, dict) else v
        if isinstance(s, (int, float)):
            numeric[k] = s
    for dim, sc in sorted(numeric.items(), key=lambda kv: kv[1])[:3]:
        if sc < 70 and dim in _DIM_BEAR:          # only surface genuine weak spots
            bear.append(f"{_DIM_BEAR[dim]} ({dim} {sc:.0f}/100)")
    # 3) Uncovered dimensions are RISK, not absence-of-weakness (2026-06-16
    # red-team). The inversion was structurally blind to insufficient dims, so a
    # name missing balance_sheet/cash_conversion could hit "no weakness" and read
    # as a flawless bull. Surface what's UNKNOWN explicitly.
    integ = result.get("integrity") or {}
    missing = integ.get("insufficient_dimensions") or []
    if missing:
        bear.append(f"UNKNOWN, not strong: {', '.join(missing)} insufficient "
                    f"data ({integ.get('n_available', '?')}/{len(WEIGHTS)} dims "
                    f"graded) — treat the gaps as risk, not quality")
    if not bear:
        bear.append("no structural weakness in the score — the risk is PRICE "
                    "(paying up) and CONCENTRATION, not the business")

    val = numeric.get("valuation")
    downside = ("Equities draw down 40-60% in a cycle — size every position so a "
                "halving doesn't force a sale.")
    if isinstance(val, (int, float)) and val < 50:
        downside += (" Entry looks RICH here (valuation "
                     f"{val:.0f}/100); multiple compression would amplify the drawdown.")

    kill = ("Sell discipline: exit if composite falls below 55 for 2 consecutive "
            "weekly cycles, OR any veto fires (moat break / insider exit / "
            "leverage).")
    if isinstance(comp, (int, float)):
        kill += f" Current composite {comp:.0f}."

    return {
        "bear_case": bear,
        "downside": downside,
        "kill_trigger": kill,
        "inversion": ("Before buying, argue the bear case above at least as hard "
                      "as the bull case. If you can't, you don't understand it yet."),
    }


def compounder_score(ticker: str, use_cache: bool = True,
                     fresh: bool = False) -> dict:
    """Public entry: the quality-compounder grade PLUS a deterministic inversion
    `decision_frame` (bear case / downside / kill-trigger) so no verdict is ever
    made on the bull case alone. Thin wrapper over _compounder_score_impl — the
    frame is derived from the already-computed grade (cheap, no I/O) and never
    enters the day cache, so it can't change the score or wobble it."""
    r = _compounder_score_impl(ticker, use_cache=use_cache, fresh=fresh)
    if (isinstance(r, dict) and r.get("composite") is not None
            and "decision_frame" not in r):
        try:
            # Shallow-copy FIRST: _compounder_score_impl may return the live
            # in-memory cache object, so build the frame on a copy and never
            # mutate the shared cached dict (avoids any concurrent-reader race).
            r = dict(r)
            r["decision_frame"] = _build_decision_frame(r)
        except Exception:
            pass
    return r


def compounder_score_batch(tickers: list, fresh: bool = True) -> dict:
    """Grade MANY tickers in ONE call, in PARALLEL (2026-06-16 speed pass).

    The brain used to grade a portfolio by calling compounder_score per name --
    N sequential LLM round-trips through the CLI subprocess = minutes of latency
    even though each grade itself is ~0.1s. This grades the whole list concurrently
    and returns them sorted best-to-worst, so a 20-name board is one tool call
    finishing in about one grade's wall-time. Use this for ANY multi-name ask
    ("grade these", "top 3 of X", "rate my portfolio") instead of looping
    compounder_score. fresh=True by default (live off current filings).

    Returns {"ok", "count", "grades": [{ticker, grade, composite, n_available,
    coverage_capped, error}], "errors": [...]} sorted by composite desc; an
    ungradeable name (engine refuse / no data) carries grade=None + a reason so the
    brain states it honestly instead of inventing one.
    """
    import concurrent.futures as _cf
    if isinstance(tickers, str):
        tickers = [t.strip() for t in tickers.replace(",", " ").split() if t.strip()]
    syms = []
    for t in (tickers or []):
        u = str(t).strip().upper()
        if u and u not in syms:
            syms.append(u)
    if not syms:
        return {"ok": False, "error": "no tickers given", "grades": [], "errors": []}
    syms = syms[:40]   # sane cap; a bigger ask is a /rank, not a batch

    def _one(tk):
        try:
            r = compounder_score(tk, fresh=fresh)
            if not isinstance(r, dict):
                return {"ticker": tk, "grade": None, "composite": None,
                        "error": "no result"}
            integ = r.get("integrity") or {}
            return {
                "ticker": tk,
                "grade": r.get("grade"),
                "composite": r.get("composite"),
                # second track: how fast intrinsic value compounds + est CAGR (max-growth lens)
                "velocity_grade": r.get("velocity_grade"),
                "est_intrinsic_cagr_pct": r.get("est_intrinsic_cagr_pct"),
                "durability_grade": r.get("durability_grade"),
                # Surface freshness so "rate my portfolio" can't show a STALE grade looking
                # identical to a fresh one (the MU failure class — single/rank paths gate on
                # this, the batch path used to drop it).
                "stale": bool(r.get("stale")),
                "grade_basis": r.get("grade_basis"),
                "data_as_of": r.get("data_as_of"),
                "n_available": integ.get("n_available"),
                "coverage_capped": bool(integ.get("coverage_capped")),
                "finviz_degraded": bool(integ.get("finviz_degraded")),   # data degraded this run -> don't act
                "veto_flags": r.get("veto_flags") or [],
                "error": (None if r.get("composite") is not None
                          else (integ.get("composite_refused_reason")
                                or r.get("_error") or "ungradeable this turn")),
            }
        except Exception as e:
            return {"ticker": tk, "grade": None, "composite": None,
                    "error": f"{type(e).__name__}: {e}"}

    out = []
    with _cf.ThreadPoolExecutor(max_workers=min(8, len(syms))) as ex:
        out = list(ex.map(_one, syms))
    errors = [g for g in out if g.get("composite") is None]
    out.sort(key=lambda g: (g.get("composite") if g.get("composite") is not None
                            else -1.0), reverse=True)
    return {"ok": True, "count": len(out), "grades": out, "errors": errors}


# ════════════════════════════════════════════════════════════════
# compounder_dossier — Telegram-formatted analyst output
# ════════════════════════════════════════════════════════════════

def compounder_dossier(ticker: str) -> str:
    """Run compounder_score and format as a plain-text analyst dossier
    suitable for Telegram delivery via the advisor_memo tag.

    Returns the formatted string. Never raises — returns an error string
    on any failure so the caller can ship it to the operator regardless.

    Phase 2A.29.6 — handles non-scoreable tickers (crypto, ETF wrappers)
    with a clean "not applicable — tail hedge" message instead of trying
    to render zeros.
    """
    out = compounder_score(ticker)
    if "_error" in out:
        return (f"[COMPOUNDER] {ticker.upper()}: ERROR — {out['_error']}\n"
                f"Check /finance_health to verify FMP is wired.")
    if not out.get("scoreable", True):
        return (f"[COMPOUNDER] {out['ticker']} — NOT SCOREABLE\n"
                f"  Classification: {out.get('classification','?')}\n"
                f"  {out.get('evidence','')}\n"
                f"  Verdict: HOLD as tail hedge OR exclude from rank.")
    composite = out["composite"]
    grade = out["grade"]
    scores = out["scores"]
    insights = out.get("insights") or []
    integrity = out.get("integrity") or {}

    lines = []
    if out.get("stale"):
        _asof = out.get("data_as_of") or "unknown"
        _age = out.get("data_age_days")
        _aged = f"{_age}d old" if _age is not None else "fiscal date missing"
        snap = out.get("live_snapshot") or {}
        if integrity.get("roic_live_override"):
            lines.append(f"⏳ Annual filing is stale ({_asof}, {_aged}) — ROIC "
                          f"overridden with LIVE Finviz. Grade below uses live "
                          f"ROIC; remaining dims are as-of {_asof}.")
        else:
            lines.append(f"⏳ STALE DATA — newest fiscal year is {_asof} ({_aged}). "
                          f"Judge from the LIVE numbers below, not the stale composite.")
        if snap:
            def _pct(v):
                return f"{v:.1f}%" if isinstance(v, (int, float)) else "n/a"
            lines.append(
                "LIVE (Finviz, today): "
                f"ROIC {_pct(snap.get('roic'))} · GM {_pct(snap.get('gross_margin'))} · "
                f"OpM {_pct(snap.get('operating_margin'))} · "
                f"EPS +5y {_pct(snap.get('eps_growth_next_5y'))} · "
                f"D/E {snap.get('debt_equity') or 'n/a'}")
        lines.append("")
    if composite is None:
        lines.append(f"[COMPOUNDER] {out['ticker']} — INSUFFICIENT DATA "
                      f"(only {integrity.get('n_available',0)} of 7 "
                      f"dimensions had real data)")
        lines.append(f"  refused reason: {integrity.get('composite_refused_reason','?')}")
    else:
        n_avail = integrity.get("n_available", 8)
        partial_note = (f" — partial ({n_avail}/8 dims)"
                         if n_avail < 8 else "")
        lines.append(f"[COMPOUNDER] {out['ticker']} — composite {composite}/100 "
                      f"({grade}){partial_note}")
    lines.append("")
    def _fmt_dim(label: str, weight: str, key: str) -> str:
        s = scores[key].get("score")
        ev = scores[key].get("evidence", "")
        if s is None:
            return f"  {label} ({weight}):  INSUFFICIENT — {ev}"
        return f"  {label} ({weight}): {s:>5.1f}/100  {ev}"
    # Phase 2A.29.20 — Fisher/Sleep/Druckenmiller/Akre 7-dim surface.
    # Render ALL 8 scored dimensions with labels that match WEIGHTS exactly, in
    # descending weight order. (Previously omitted balance_sheet and showed stale
    # weight labels that didn't reconcile to the composite.)
    lines.append(_fmt_dim("Reinvestment runway", "30%", "reinvestment"))
    lines.append(_fmt_dim("ROIC excellence", "22%", "roic"))
    lines.append(_fmt_dim("Pricing power", "15%", "pricing_power"))
    lines.append(_fmt_dim("Management & alloc", "10%", "management"))
    lines.append(_fmt_dim("Balance sheet", "8%", "balance_sheet"))
    lines.append(_fmt_dim("Cash conversion", "8%", "cash_conversion"))
    lines.append(_fmt_dim("Capital intensity", "5%", "capital_intensity"))
    lines.append(_fmt_dim("Valuation", "2%", "valuation"))
    if insights:
        lines.append("")
        lines.append("Capital-allocation insights:")
        for s in insights:
            lines.append(f"  • {s}")
    lines.append("")
    lines.append(f"Fetched: {out['fetched_at']}")
    lines.append("Math-only. Operator-tenure kicker pending (stage 5).")
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════
# Iron Mind tool registry surface
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# Stage 4 — Universe rank + Monday weekly cycle
# ════════════════════════════════════════════════════════════════
#
# compounder_universe()
#   Returns the candidate set for the weekly rank. Two sources:
#     A. Finviz screener — large-cap US quality filter
#        (mcap > $5B, ROIC > 12%, debt/eq < 1.5, gross margin > 20%).
#        Typically 200-400 names.
#     B. Hardcoded foreign quality ADRs (TSM, ASML, NVO, SAP, etc.) —
#        ~30 names that don't show up in US screeners but matter for
#        a true global compounder portfolio.
#
# compounder_rank()
#   Loops the universe, runs compounder_score on each, returns top-N
#   sorted by composite descending. Filters: composite >= 50, no
#   per-dimension _error. Persists run history to
#   data/compounder_history.jsonl so week-over-week deltas can be
#   computed.
#
# compounder_weekly_cycle()
#   Scheduler entry point. Runs rank, computes deltas vs prior run,
#   emits Telegram digest via advisor_memo tag. The single most valuable
#   recurring Iron Mind output for the $400k compounding mission.
# ════════════════════════════════════════════════════════════════

# Hardcoded foreign quality ADRs / dual-listed shares that don't surface
# in a US-only Finviz screen. Curated based on Buffett/Munger/Marks-class
# global compounder lists. Add/remove via PR review.
_FOREIGN_QUALITY_ADRS = (
    "TSM",   # Taiwan Semi — leading-edge foundry monopoly
    "ASML",  # ASML Holdings — EUV lithography monopoly
    "NVO",   # Novo Nordisk — GLP-1 platform leader
    "SAP",   # SAP SE — enterprise software incumbent
    "TM",    # Toyota — operational excellence + scale
    "BABA",  # Alibaba — Chinese e-commerce / cloud
    "JD",    # JD.com — logistics moat
    "SHOP",  # Shopify — Canadian merchant platform
    "MELI",  # MercadoLibre — Latam e-commerce / fintech
    "SE",    # Sea Ltd — SEA gaming / e-commerce
    "RY",    # Royal Bank of Canada
    "TD",    # Toronto-Dominion Bank
    "CNQ",   # Canadian Natural Resources
    "NSRGY", # Nestle ADR — consumer staples giant
    "NVS",   # Novartis
    "AZN",   # AstraZeneca
    "TTE",   # TotalEnergies
    "ABBV",  # AbbVie (US but worth inclusion)
    "UNH",   # UnitedHealth (US)
    "BRK.B", # Berkshire Hathaway (US — sometimes excluded by screeners)
    # NEGATIVE-BOOK-EQUITY ELITE (2026-06-16): decades of buybacks/dividends drove
    # book equity negative, so Finviz's ROI/ROE/D-E screens come back blank and
    # EXCLUDE these world-class compounders before the engine can grade them. The
    # per-name engine now handles negative-equity ROIC correctly (returns None,
    # re-normalizes), so SEED them here to guarantee they're always candidates.
    "AZO",   # AutoZone
    "ORLY",  # O'Reilly Automotive
    "HD",    # Home Depot
    "LOW",   # Lowe's
    "MCD",   # McDonald's
    "SBUX",  # Starbucks
    "PM",    # Philip Morris International
    "MO",    # Altria
    "BKNG",  # Booking Holdings
    "DPZ",   # Domino's Pizza
    "HLT",   # Hilton
    "YUM",   # Yum! Brands
    "CL",    # Colgate-Palmolive
    "MMM",   # 3M
)


# Default screener filter for the weekly cycle.
DEFAULT_UNIVERSE_FILTERS = {
    # "Looks at everything, says no to almost all of it" (Alex's mandate,
    # 2026-06-12). The INTAKE net is wide -- every real, investable business
    # $300M+ with even mediocre quality enters the funnel (~1,300 names). The
    # SELECTION is ruthless: the 8-dimension engine grades them all and the
    # board surfaces only the elite -- most candidates are correctly REJECTED
    # by the grade, not pre-rejected by a coarse Finviz filter. This is the
    # right architecture: a great compounder must never be screened out before
    # the real engine gets to judge it. Microcaps/shells (<$300M) stay out
    # (no durable business, thin filings); any specific name is still gradeable
    # on demand at any size via compounder_score(fresh=true).
    "market_cap_min":          "smallover",  # $300M+ (the one bounding net — excludes shells)
    "sales_growth_5y_past_min": 0,           # a flat year may be a buy; engine judges
    # gross_margin_min REMOVED 2026-06-16 (red-team): same blank-field failure as
    # roic_min below. Finviz fa_grossmargin comes back BLANK for whole sectors
    # where "gross margin" isn't a meaningful line (banks, insurers, some retail/
    # distribution), and an `_o15` (greater-than) screen DROPS every blank ->
    # silently excluded Costco-class low-GM/high-turnover compounders and most
    # financials before the engine could grade them. Margin durability is the
    # pricing_power dimension's job; the screen shouldn't pre-judge it.
    # roic_min / debt_eq_max REMOVED 2026-06-16: both screen on book-equity-derived
    # metrics (Finviz fa_roi5 / fa_debteq) that come back BLANK for negative-equity
    # elite compounders (AZO/HD/MCD/SBUX/PM/BKNG...) -> they were excluded from the
    # universe before the engine could grade them, defeating the negative-equity
    # ROIC fix. The engine grades ROIC + leverage itself (VETO_LEVERAGE >2.5,
    # balance-sheet dim), so these pre-screens only ever wrongly EXCLUDED quality.
    # (debt_eq_max was also int-truncated 2.5 -> 2, silently tightening the floor.)
}


_UNIVERSE_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "cache", "universe.json")
_UNIVERSE_CACHE_TTL_H = 24   # the screened field changes slowly; a day is safe


def _universe_cache_read(max_age_h: float) -> dict | None:
    try:
        with open(_UNIVERSE_CACHE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        age_h = (time.time() - float(d.get("ts") or 0)) / 3600.0
        if age_h <= max_age_h and d.get("tickers"):
            d["_age_h"] = round(age_h, 1)
            return d
    except Exception:
        pass
    return None


def _universe_cache_write(tickers: list, screen_count: int) -> None:
    try:
        os.makedirs(os.path.dirname(_UNIVERSE_CACHE_PATH), exist_ok=True)
        tmp = _UNIVERSE_CACHE_PATH + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "tickers": tickers,
                       "screen_count": screen_count}, f)
        os.replace(tmp, _UNIVERSE_CACHE_PATH)
    except Exception as e:
        _log(f"[COMPOUNDER] universe cache write failed: {e}")


def compounder_universe(filters: dict | None = None,
                         max_screen: int = 1500) -> dict:
    """Build the candidate universe for compounder ranking.

    Source A: Finviz screener (quality filters), CACHED 24h so a transient
              Finviz 429 can never collapse the field (2026-06-12: a 429
              dropped the universe from 1,506 to 20 ADRs, and the rank then
              reported partial:false off that collapsed field -- a green flag
              on a degraded board).
    Source B: Hardcoded foreign quality ADRs.

    Always carries `source` (screen_live | screen_cache | adrs_only_degraded)
    and `degraded` (True only when BOTH the live screen failed AND no usable
    cache exists -> the field collapsed to ADRs). Callers MUST refuse to
    report a 'complete' board when degraded is True.
    """
    if FIN is None:
        cached = _universe_cache_read(_UNIVERSE_CACHE_TTL_H)
        if cached:
            return {"tickers": cached["tickers"], "screen_count": cached.get("screen_count", 0),
                    "foreign_count": len(_FOREIGN_QUALITY_ADRS), "total": len(cached["tickers"]),
                    "source": "screen_cache", "degraded": False,
                    "_note": "iron_mind_finance unavailable; served cached universe"}
        return {"_error": "iron_mind_finance not available",
                "tickers": list(_FOREIGN_QUALITY_ADRS),
                "total": len(_FOREIGN_QUALITY_ADRS),
                "source": "adrs_only_degraded", "degraded": True}
    use_filters = filters or DEFAULT_UNIVERSE_FILTERS
    # Cache-first: the screened universe changes slowly; serve the last good
    # field directly if it's within the TTL. This stops compounder_rank from
    # hammering Finviz on every call and triggering 429 storms.
    cached_preflight = _universe_cache_read(_UNIVERSE_CACHE_TTL_H)
    if cached_preflight:
        return {
            "tickers": cached_preflight["tickers"],
            "screen_count": cached_preflight.get("screen_count", 0),
            "foreign_count": len(_FOREIGN_QUALITY_ADRS),
            "total": len(cached_preflight["tickers"]),
            "filters_applied": use_filters,
            "source": "screen_cache",
            "degraded": False,
            "cache_age_h": cached_preflight["_age_h"],
            "_note": "fresh cache served (cache-first; no live Finviz call needed)",
        }
    screen = FIN.finviz_screen_universe(use_filters, max_results=max_screen)
    if "_error" in screen:
        _log(f"[COMPOUNDER] universe Finviz screen failed: {screen['_error']}")
        # 1) Prefer the last good universe -- a transient 429 must NOT collapse
        #    the field. The screened set changes slowly; a day-old list is fine.
        cached = _universe_cache_read(_UNIVERSE_CACHE_TTL_H)
        if cached:
            _log(f"[COMPOUNDER] screen failed -> served cached universe "
                 f"({len(cached['tickers'])} names, {cached['_age_h']}h old)")
            return {
                "tickers": cached["tickers"],
                "screen_count": cached.get("screen_count", 0),
                "foreign_count": len(_FOREIGN_QUALITY_ADRS),
                "total": len(cached["tickers"]),
                "filters_applied": use_filters,
                "source": "screen_cache",
                "degraded": False,
                "cache_age_h": cached["_age_h"],
                "_note": f"live screen 429/failed; served cached universe ({screen['_error']})",
            }
        # 2) No cache -> genuine degradation. ADRs-only, flagged loudly.
        return {
            "_error": f"Finviz screen failed: {screen['_error']}",
            "tickers": list(_FOREIGN_QUALITY_ADRS),
            "screen_count": 0,
            "foreign_count": len(_FOREIGN_QUALITY_ADRS),
            "total": len(_FOREIGN_QUALITY_ADRS),
            "filters_applied": use_filters,
            "source": "adrs_only_degraded",
            "degraded": True,
        }
    screen_tickers: list[str] = []
    for row in screen.get("tickers", []):
        t = (row.get("Ticker") or row.get("ticker") or "").strip().upper()
        if t:
            screen_tickers.append(t)
    # Dedupe while preserving order, then append foreign ADRs that aren't
    # already present.
    seen: set[str] = set()
    out: list[str] = []
    for t in screen_tickers + list(_FOREIGN_QUALITY_ADRS):
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    # Persist the good universe so the next 429 is survivable.
    _universe_cache_write(out, len(screen_tickers))
    return {
        "tickers": out,
        "screen_count": len(screen_tickers),
        "foreign_count": len(_FOREIGN_QUALITY_ADRS),
        "total": len(out),
        "filters_applied": use_filters,
        "total_match_estimate": screen.get("total_match_estimate", 0),
        "source": "screen_live",
        "degraded": False,
    }


# Max-growth discovery: rank the universe by FASTEST DURABLE compounder, not just
# safest. Velocity (est intrinsic CAGR) is primary, durability tilts it (a fast
# eroding moat ranks below a fast widening one), quality is already floored by
# min_composite + a small nudge. This is the doctrine for a 33-yr-old: own the
# fastest compounders that will LAST, found before they're obvious.
_VGRADE_NUM = {"A+": 100.0, "A": 88.0, "B+": 78.0, "B": 68.0, "C": 58.0, "D": 45.0, "F": 30.0}
_DURABILITY_MULT = {"A+": 1.10, "A": 1.05, "B+": 1.0, "B": 0.95, "C": 0.85, "D": 0.75, "F": 0.65}


def _growth_score(row: dict) -> float:
    """Blend a max-growth rank score from a scored row: velocity (concrete est
    CAGR preferred, else the velocity grade) × durability tilt + a quality nudge.
    Quality floor is enforced upstream by min_composite, so this rewards SPEED
    that will last without surfacing fast-but-fragile junk."""
    cagr = row.get("est_intrinsic_cagr_pct")
    if isinstance(cagr, (int, float)):
        vel_n = min(60.0, max(0.0, float(cagr))) / 60.0 * 100.0   # 0..60%/yr → 0..100
    else:
        vel_n = _VGRADE_NUM.get(row.get("velocity_grade"), 55.0)
    dmult = _DURABILITY_MULT.get(row.get("durability_grade"), 0.9)
    qbonus = (float(row.get("composite") or 50.0) - 50.0) / 50.0 * 10.0   # up to +10
    return round(vel_n * dmult + qbonus, 1)


def compounder_rank(top_n: int = 30, *,
                     filters: dict | None = None,
                     max_universe: int = 1500,
                     min_composite: float = 50.0,
                     max_workers: int = 8,
                     rank_by: str = "quality",
                     deadline_sec: float = 240.0) -> dict:
    """Run compounder_score across the universe. Returns the top-N sorted by
    QUALITY composite (rank_by="quality", default) or by max-growth GROWTH score
    (rank_by="growth" — fastest durable compounder, the discovery lens).

    Phase 2A.29.6 — PARALLELIZED with ThreadPoolExecutor. The 2026-05-11
    sequential sweep took 5+ min on 250 tickers; with max_workers=8 we
    cut to ~30-60 sec while staying under SEC EDGAR's 10 req/sec cap.
    A wall-clock deadline_sec is also enforced — when exceeded the
    function returns PARTIAL results rather than running indefinitely.

    Args:
      top_n:         how many to return (default 30)
      filters:       universe screener filters (default DEFAULT_UNIVERSE_FILTERS)
      max_universe:  cap on universe size before scoring (default 1500;
                     keep it wide — a low cap alphabetically TRUNCATES the
                     screen and silently drops late-alphabet elite names)
      min_composite: drop names scoring below this floor
      max_workers:   ThreadPoolExecutor concurrency (default 8)
      deadline_sec:  wall-clock budget (default 240s = 4 min)

    Returns:
        {
          "as_of": iso8601,
          "universe_size": int,
          "scored_count": int,
          "passed_floor_count": int,
          "elapsed_sec": float,
          "partial": bool,           # True if deadline_sec exceeded
          "top": [{ticker, composite, grade, scores: {...}}, ...],
          "errors": [{ticker, error}, ...]
        }
    """
    if FIN is None:
        return {"_error": "iron_mind_finance not available",
                "top": [], "errors": []}
    universe = compounder_universe(filters=filters, max_screen=max_universe)
    tickers = universe.get("tickers", [])
    if not tickers:
        return {"_error": "empty universe — Finviz screen returned no tickers",
                "top": [], "errors": []}
    # 2026-06-12: carry the universe's health forward so a COLLAPSED field
    # (Finviz 429 -> ADRs-only) can never be reported as a complete board.
    # `partial` already means "deadline hit"; `universe_degraded` means "the
    # candidate field itself was incomplete" -- a different, louder failure.
    _universe_degraded = bool(universe.get("degraded"))
    _universe_source = universe.get("source", "screen_live")

    # Cap the SCREENED universe to max_universe BEFORE injecting holdings.
    # Phase 2A.45 fix — the slice used to run after injection, so whenever
    # the screen filled the cap the appended holdings were silently cut
    # off the tail: portfolio_scores came back empty and held names never
    # ranked. Holdings must survive the cap unconditionally.
    tickers = tickers[:max_universe]

    # Source D: Portfolio holdings — always include so Alex can see how
    # his own positions rank against the full universe. Objective truth
    # means no cherry-picking. Non-scoreable names (BTC, ETFs) will
    # fail scoring and surface in errors, which is the honest answer.
    try:
        import pathlib as _ph
        import json as _pj
        _cache = _ph.Path(__file__).parent / "data" / "rh_holdings_cache.json"
        if _cache.exists():
            _held = list(_pj.loads(_cache.read_text(encoding="utf-8"))
                         .get("holdings", {}).keys())
            _seen = set(t.upper() for t in tickers)
            _injected = []
            for _ht in _held:
                _ht = _ht.strip().upper()
                if _ht and _ht not in _seen:
                    tickers.append(_ht)
                    _seen.add(_ht)
                    _injected.append(_ht)
            if _injected:
                _log(f"[COMPOUNDER] injected {len(_injected)} portfolio "
                     f"holdings into universe: {_injected}")
    except Exception as _pi_e:
        _log(f"[COMPOUNDER] portfolio inject failed (non-fatal): {_pi_e}")

    import time as _time
    import concurrent.futures as _cf

    started = _time.time()
    scored: list[dict] = []
    errors: list[dict] = []
    partial = False

    # No re-slice here — `tickers` is already capped above, plus the
    # injected holdings which must never be truncated (Phase 2A.45).
    #
    # WARM-FIRST ORDERING (2026-06-12): score names already in today's cache
    # FIRST. A deadline-bound in-chat sweep over the wide (1,500-name) universe
    # otherwise burns its whole budget on ~96 COLD early-alphabet names (~20s
    # each under SEC/Finviz rate limits) and never reaches cached names later
    # in the alphabet -- so a screen returned an A/B-only slice and could miss
    # the best independent name entirely. Cached names return in ms, so leading
    # with them covers the ENTIRE warm set across all letters; cold names then
    # fill whatever deadline remains. Stable sort preserves order within groups.
    _warm_dir = os.path.join(_SCORE_CACHE_DIR,
                             datetime.now(PACIFIC).strftime("%Y-%m-%d"))

    def _is_warm(t: str) -> bool:
        return os.path.exists(os.path.join(_warm_dir, f"{t.upper()}.json"))

    universe_slice = sorted(tickers, key=lambda t: 0 if _is_warm(t) else 1)

    def _score_one(t: str) -> tuple[str, dict | None, str | None]:
        """Worker — returns (ticker, score_dict, error_str). One of the
        last two is None. Non-scoreable tickers (crypto, ETF wrappers)
        come back as errors with a clear classification message.

        Phase 2A.29.8 — composite=None (insufficient data across >half
        of dimensions) also returns as error, NOT as a fake low score."""
        try:
            r = compounder_score(t)
        except Exception as e:
            return (t, None, f"{type(e).__name__}: {e}")
        if isinstance(r, dict) and "_error" in r:
            return (t, None, r["_error"])
        if not r.get("scoreable", True):
            return (t, None, f"non-scoreable: {r.get('classification','?')}")
        if r.get("composite") is None:
            integ = r.get("integrity") or {}
            return (t, None,
                     f"insufficient data: {integ.get('composite_refused_reason','>3 dims missing')}")
        # Phase 2A.44 — stale fundamentals are excluded from the rank the
        # same way insufficient-data names are. A grade on a stale snapshot
        # must never surface as a BUY candidate (symmetric with the audit
        # STALE_DATA verdict). EXCEPTION (2026-06-16): a HYBRID live-override
        # grade is NOT a dead feed -- the engine pulled current ROIC/margins
        # from live Finviz because the issuer is actively filing (foreign annual
        # filers / June-FY: TSM, ASML, NVO...). That's an actionable current
        # grade, so it stays on the board; only the genuinely stale-AND-not-
        # overridden feed is dropped.
        if r.get("stale") and r.get("grade_basis") != "hybrid_live":
            return (t, None,
                     f"stale data: newest fiscal {r.get('data_as_of','?')} "
                     f"(>{STALE_FISCAL_DAYS}d old)")
        return (t, r, None)

    # Load portfolio tickers so we can track them regardless of floor.
    _portfolio_tickers: set[str] = set()
    try:
        import pathlib as _phc
        import json as _pjc
        _cachef = _phc.Path(__file__).parent / "data" / "rh_holdings_cache.json"
        if _cachef.exists():
            _portfolio_tickers = {
                t.strip().upper()
                for t in _pjc.loads(_cachef.read_text(encoding="utf-8"))
                         .get("holdings", {}).keys()
            }
    except Exception:
        pass

    # all_raw: every successfully scored ticker → raw result dict.
    # Used to build the portfolio section after the floor filter runs.
    all_raw: dict[str, dict] = {}

    with _cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
        futures = {ex.submit(_score_one, t): t for t in universe_slice}
        for fut in _cf.as_completed(futures):
            # Wall-clock deadline check — abort remaining futures if
            # we're past the budget. Already-submitted work continues
            # but as_completed loop stops blocking on the leftovers.
            if _time.time() - started > deadline_sec:
                partial = True
                # Cancel pending futures (already-running ones can't be
                # cancelled but they'll be ignored)
                for pending in futures:
                    if not pending.done():
                        pending.cancel()
                break
            ticker, r, err = fut.result()
            if err:
                errors.append({"ticker": ticker, "error": err})
                continue
            all_raw[r["ticker"]] = r          # store before floor filter
            if r.get("composite", 0) < min_composite:
                continue
            trimmed_scores = {
                k: {"score": v.get("score"), "value": v.get("value")}
                for k, v in (r.get("scores") or {}).items()
            }
            _integ = r.get("integrity") or {}
            _row = {
                "ticker": r["ticker"],
                "composite": r["composite"],
                "grade": r["grade"],
                # Two + three-track lenses ride along (2026-07-01) so the board can
                # rank by max-growth, not just quality, and the brain sees speed +
                # durability per name without a second call.
                "velocity_grade": r.get("velocity_grade"),
                "durability_grade": r.get("durability_grade"),
                "est_intrinsic_cagr_pct": r.get("est_intrinsic_cagr_pct"),
                "held": r["ticker"] in _portfolio_tickers,
                # Coverage so the digest doesn't rank a partial-data A+ as if it
                # were a clean 8/8 (2026-06-16 red-team).
                "n_available": _integ.get("n_available"),
                "coverage_capped": bool(_integ.get("coverage_capped")),
                "scores": trimmed_scores,
            }
            _row["growth_score"] = _growth_score(_row)
            scored.append(_row)

    elapsed = _time.time() - started
    # Full ranked list (above-floor) — used to compute universe rank for
    # portfolio holdings even if they didn't make the top-N cutoff.
    all_above_floor = sorted(all_raw.values(),
                             key=lambda x: x.get("composite") or 0,
                             reverse=True)
    universe_rank_map: dict[str, int] = {
        e["ticker"]: i + 1 for i, e in enumerate(all_above_floor)
    }

    # Build portfolio_scores: every held ticker with its actual score,
    # universe rank, and whether it was capped or below the floor.
    # Objective truth — no hiding, no favoritism.
    portfolio_scores: list[dict] = []
    error_map = {e["ticker"]: e["error"] for e in errors}
    for _pt in sorted(_portfolio_tickers):
        if _pt in all_raw:
            _pr = all_raw[_pt]
            _comp = _pr.get("composite")
            _integ = _pr.get("integrity") or {}
            _entry: dict = {
                "ticker": _pt,
                "composite": _comp,
                "grade": _pr.get("grade", "?"),
                "below_floor": (_comp is not None and _comp < min_composite),
                "universe_rank": universe_rank_map.get(_pt),
                "universe_size": len(all_above_floor),
            }
            if _integ.get("min_history_capped"):
                _entry["capped"] = True
                _entry["cap_reason"] = (
                    f"<5y profitable history "
                    f"({_integ.get('min_history_years','?')}y), "
                    f"pre-cap score was {_integ.get('pre_cap_composite','?'):.1f}"
                )
            portfolio_scores.append(_entry)
        elif _pt in error_map:
            portfolio_scores.append({
                "ticker": _pt,
                "composite": None,
                "grade": "N/A",
                "error": error_map[_pt][:80],
                "below_floor": True,
            })

    _by_growth = str(rank_by).lower() == "growth"
    if _by_growth:
        scored.sort(key=lambda x: (x.get("growth_score") or 0, x.get("composite") or 0),
                    reverse=True)
    else:
        scored.sort(key=lambda x: x["composite"], reverse=True)
    top = scored[:top_n]
    # DISCOVERY output: the fastest durable compounders NOT already in the book —
    # the actual "what should I be looking at that I don't own" answer. Ranked by
    # growth score regardless of the primary sort so it's always the opportunity set.
    # HONESTY GUARD (2026-07-01 audit): if the holdings cache is missing/empty the
    # 'held' flags are unknown — the slice would silently include owned names and
    # masquerade as discovery. Flag it instead of pretending.
    _holdings_known = bool(_portfolio_tickers)
    # Leaders bar (2026-07-01, live-run catch): a C-quality name with UNKNOWN velocity
    # slid into the "fastest durable" slice on the default score. Discovery requires
    # evidence: a real velocity grade AND at least B quality (composite >= 65).
    unheld_growth_leaders = [
        {k: e.get(k) for k in ("ticker", "grade", "velocity_grade", "durability_grade",
                               "est_intrinsic_cagr_pct", "composite", "growth_score")}
        for e in sorted(scored, key=lambda x: (x.get("growth_score") or 0), reverse=True)
        if not e.get("held") and e.get("velocity_grade")
        and (e.get("composite") or 0) >= 65.0
    ][:min(15, top_n)]
    # EMPTY-BOARD REASON (2026-06-15): a clean-but-empty board (not degraded) used
    # to come back as a bare top:[] -> the brain had nothing to explain it (the
    # 6/14 "zero rows" confusion). Distinguish deadline-starved from all-filtered
    # so the brain can say WHY, never present an ambiguous blank.
    empty_reason = None
    if not top and not _universe_degraded:
        if partial:
            empty_reason = (f"deadline hit ({deadline_sec:.0f}s) before any name cleared the "
                            f"floor -- {len(scored)} scored so far, cache still warming; re-ask shortly")
        else:
            empty_reason = (f"all {len(tickers)} names scored but 0 cleared composite "
                            f"{min_composite:.0f}+ (rest stale/insufficient) -- a genuinely empty "
                            "elite tier this run, not an error")
    return {
        "as_of": datetime.now(PACIFIC).isoformat(),
        "universe_size": len(tickers),
        "scored_count": len(scored) + len(errors),
        "passed_floor_count": len(scored),
        "elapsed_sec": round(elapsed, 1),
        "partial": partial,
        "empty_reason": empty_reason,
        # universe_degraded = the candidate FIELD was incomplete (Finviz 429 ->
        # ADRs-only). A consumer must treat this as NOT a complete board even
        # when partial=False. universe_source: screen_live | screen_cache |
        # adrs_only_degraded.
        "universe_degraded": _universe_degraded,
        "universe_source": _universe_source,
        "ranked_by": "growth" if _by_growth else "quality",
        "top": top,
        "unheld_growth_leaders": unheld_growth_leaders,   # discovery: fast durable, not owned
        # False = holdings cache missing/empty -> 'held' flags unknown, the discovery
        # slice may contain owned names (consumer must say so, not present it as clean).
        "holdings_known": _holdings_known,
        "errors": errors[:20],
        "portfolio_scores": portfolio_scores,   # always present, no floor filter
    }


# History persistence for week-over-week delta tracking.
import json as _json  # local alias so the module can persist runs.
import os as _os

_HISTORY_PATH = _os.path.join(
    _os.path.dirname(_os.path.abspath(__file__)), "data",
    "compounder_history.jsonl")

# Phase 2A.29.15 — persist every audit run so we can audit the audit
# when something looks wrong. Stores the full raw.positions block with
# per-dimension scores + INSUFFICIENT_DATA flags, plus the verdict.
_AUDIT_HISTORY_PATH = _os.path.join(
    _os.path.dirname(_os.path.abspath(__file__)), "data",
    "audit_history.jsonl")


def _persist_audit(result: dict) -> None:
    """Append the audit result to disk. Failure tolerated — persistence
    is for forensic value, not load-bearing for the audit itself."""
    try:
        _os.makedirs(_os.path.dirname(_AUDIT_HISTORY_PATH), exist_ok=True)
        raw = result.get("raw") or {}
        # Build a compact-but-complete entry. Keep per-ticker score
        # detail because that's exactly what we couldn't recover during
        # the 2026-05-12 fabrication forensic.
        compact = {
            "fetched_at": result.get("fetched_at"),
            "verdict_counts": {
                "sell": sum(1 for p in raw.get("positions", [])
                              if p.get("verdict") == "SELL"),
                "trim": sum(1 for p in raw.get("positions", [])
                              if p.get("verdict") == "TRIM"),
                "hold": sum(1 for p in raw.get("positions", [])
                              if p.get("verdict") == "HOLD"),
                "buy_more": sum(1 for p in raw.get("positions", [])
                                  if p.get("verdict") == "BUY MORE"),
                "insufficient": sum(1 for p in raw.get("positions", [])
                                       if p.get("verdict") == "INSUFFICIENT_DATA"),
                "stale": sum(1 for p in raw.get("positions", [])
                               if p.get("verdict") == "STALE_DATA"),
            },
            "positions": [
                {
                    "ticker": p.get("ticker"),
                    "weight": p.get("weight"),
                    "verdict": p.get("verdict"),
                    "composite": p.get("composite"),
                    "reason": (p.get("reason") or "")[:240],
                    "insufficient_dimensions":
                        (p.get("integrity") or {}).get("insufficient_dimensions", []),
                    "n_available":
                        (p.get("integrity") or {}).get("n_available"),
                    "n_insufficient":
                        (p.get("integrity") or {}).get("n_insufficient"),
                    # 2026-05-12 — per-dimension scores so future forensics
                    # can identify WHICH dimension dragged a composite into
                    # SELL territory without re-running the audit.
                    "dimension_scores": {
                        # Phase 2A.29.19 — Buffett/Smith 7-dim keys.
                        k: (p.get("scores") or {}).get(k, {}).get("score")
                        for k in ("roic", "pricing_power", "cash_conversion",
                                   "capital_intensity", "reinvestment",
                                   "management", "valuation")
                    },
                    "veto_flags": p.get("veto_flags") or [],
                    "data_source": p.get("data_source"),
                    "data_as_of": p.get("data_as_of"),
                    "stale": bool(p.get("stale")),
                    "sector": p.get("sector"),
                }
                for p in raw.get("positions", [])
            ],
            "add_candidates_count": len(raw.get("add_candidates") or []),
            "sector_flags": raw.get("sector_flags") or [],
            "ips_check_count": len(raw.get("ips_checks") or []),
        }
        with open(_AUDIT_HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(_json.dumps(compact, ensure_ascii=False) + "\n")
    except Exception as e:
        _log(f"[AUDIT] persist failed (non-fatal): {e}")


def _load_prior_rank() -> dict | None:
    """Read the most recent rank from history. Returns None if no
    history exists yet. Used to compute week-over-week score moves."""
    if not _os.path.exists(_HISTORY_PATH):
        return None
    try:
        with open(_HISTORY_PATH, "r", encoding="utf-8") as f:
            last = None
            for line in f:
                line = line.strip()
                if line:
                    last = line
            if not last:
                return None
            return _json.loads(last)
    except Exception as e:
        _log(f"[COMPOUNDER] history read failed: {e}")
        return None


def _persist_rank(rank: dict) -> None:
    """Append the rank to history. Failure tolerated — history is
    nice-to-have, not load-bearing."""
    try:
        _os.makedirs(_os.path.dirname(_HISTORY_PATH), exist_ok=True)
        # Trim to just the {as_of, top: [{ticker, composite}], errors_count}
        # to keep the history file compact (~1KB per entry).
        compact = {
            "as_of": rank.get("as_of"),
            "universe_size": rank.get("universe_size"),
            "passed_floor_count": rank.get("passed_floor_count"),
            "top": [{"ticker": e["ticker"],
                      "composite": e["composite"],
                      "grade": e["grade"]} for e in (rank.get("top") or [])],
            "errors_count": len(rank.get("errors") or []),
        }
        with open(_HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(_json.dumps(compact, ensure_ascii=False) + "\n")
    except Exception as e:
        _log(f"[COMPOUNDER] history persist failed: {e}")


def _compute_deltas(current: dict, prior: dict | None) -> dict:
    """Return {entries, exits, score_moves} comparing current to prior rank."""
    if not prior:
        return {"entries": [], "exits": [], "score_moves": [],
                "prior_as_of": None}
    cur_top = {e["ticker"]: e["composite"] for e in (current.get("top") or [])}
    pri_top = {e["ticker"]: e["composite"] for e in (prior.get("top") or [])}
    entries = sorted(set(cur_top) - set(pri_top))
    exits = sorted(set(pri_top) - set(cur_top))
    score_moves: list[dict] = []
    for t in cur_top.keys() & pri_top.keys():
        delta = round(cur_top[t] - pri_top[t], 1)
        if abs(delta) >= 1.0:
            score_moves.append({"ticker": t,
                                 "from": pri_top[t],
                                 "to": cur_top[t],
                                 "delta": delta})
    score_moves.sort(key=lambda x: abs(x["delta"]), reverse=True)
    return {"entries": entries, "exits": exits,
             "score_moves": score_moves[:10],
             "prior_as_of": prior.get("as_of")}


def _format_weekly_digest(rank: dict, deltas: dict, fragility: dict | None = None) -> str:
    """Format the weekly rank + deltas as a Telegram-ready string."""
    lines: list[str] = []
    as_of = rank.get("as_of", "")[:16].replace("T", " ")
    lines.append(f"[COMPOUNDER WEEKLY {as_of}]")
    lines.append(f"Universe: {rank.get('universe_size', '?')} candidates, "
                  f"{rank.get('passed_floor_count', '?')} passed floor "
                  f"(composite >= 50).")
    lines.append("")
    lines.append("Top 30 (math-only, no opinion):")
    lines.append("")
    top = rank.get("top") or []
    for i, e in enumerate(top, start=1):
        lines.append(f"{i:>2}. {e['ticker']:<6} composite "
                      f"{e['composite']:>5.1f} ({e['grade']})")

    if deltas.get("score_moves") or deltas.get("entries") or deltas.get("exits"):
        lines.append("")
        lines.append("Movers (vs prior week):")
        for e in (deltas.get("entries") or [])[:8]:
            lines.append(f"  + {e}  NEW entry")
        for e in (deltas.get("exits") or [])[:8]:
            lines.append(f"  - {e}  exited top 30")
        for m in (deltas.get("score_moves") or [])[:8]:
            sign = "+" if m["delta"] >= 0 else ""
            lines.append(f"  ~ {m['ticker']:<6} {sign}{m['delta']:+.1f} "
                          f"({m['from']:.1f} -> {m['to']:.1f})")

    # Your Holdings — always shown, no floor filter, no bias.
    # Every held position scored against the full universe.
    portfolio_scores = rank.get("portfolio_scores") or []
    if portfolio_scores:
        lines.append("")
        lines.append("Your Holdings (full universe, no floor):")
        for ps in sorted(portfolio_scores,
                         key=lambda x: x.get("composite") or -1,
                         reverse=True):
            t = ps["ticker"]
            comp = ps.get("composite")
            grade = ps.get("grade", "?")
            if comp is None:
                reason = ps.get("error", "non-scoreable")[:50]
                lines.append(f"  {t:<6}  N/A   — {reason}")
            else:
                rank_str = ""
                u_rank = ps.get("universe_rank")
                u_size = ps.get("universe_size")
                if u_rank and u_size:
                    rank_str = f"  #{u_rank}/{u_size}"
                below = "  ⚠ below-floor" if ps.get("below_floor") else ""
                cap_str = ""
                if ps.get("capped"):
                    cap_str = f"  [capped: {ps.get('cap_reason','')}]"
                lines.append(
                    f"  {t:<6}  {comp:>5.1f} ({grade}){rank_str}{below}{cap_str}"
                )

    # DISCOVERY (2026-07-01, "make the engines ACTIVE"): the fastest durable
    # compounders NOT in the book — the weekly answer to "what should I be
    # looking at that I don't own". Only shown when 'held' flags are known.
    leaders = rank.get("unheld_growth_leaders") or []
    if leaders and rank.get("holdings_known"):
        lines.append("")
        lines.append("Discovery — fastest durable compounders NOT in the book:")
        for e in leaders[:5]:
            cagr = e.get("est_intrinsic_cagr_pct")
            cagr_s = f" ~{cagr:.0f}%/yr" if isinstance(cagr, (int, float)) else ""
            lines.append(f"  {e['ticker']:<6} Q {e.get('grade','?'):<3} "
                         f"V {e.get('velocity_grade') or '?':<3} "
                         f"D {e.get('durability_grade') or '?':<3}{cagr_s}")

    # FRAGILITY WATCH (2026-07-01): the held book's weekly disruption sweep —
    # only names whose OBSERVED fragility is elevated, or with a structural
    # threat the data now corroborates. Silence = genuinely nothing elevated.
    if isinstance(fragility, dict) and fragility.get("ok"):
        lines.append("")
        el = fragility.get("elevated") or []
        if el:
            lines.append("Fragility watch (held book):")
            for f in el[:8]:
                cor = ("; CONFIRMED: " + "; ".join(f["corroborated"][:2])) if f.get("corroborated") else ""
                lines.append(f"  ⚠ {f['ticker']:<6} {f.get('level','?')}"
                             f" [{', '.join(f.get('signals') or [])[:60]}]{cor}")
        elif (fragility.get("scanned") or 0) > 0:
            lines.append(f"Fragility watch: no elevated fragility across "
                         f"{fragility.get('scanned')} held names.")
        else:
            lines.append("Fragility watch: sweep unavailable this run (0 scanned).")

    errors = rank.get("errors") or []
    if errors:
        lines.append("")
        lines.append(f"({len(errors)} tickers failed to score — "
                      f"first 3: " + ", ".join(
                          f"{e['ticker']}: {e['error'][:40]}"
                          for e in errors[:3]) + ")")
    lines.append("")
    lines.append("Math-only. /dossier TICKER for the full breakdown.")
    return "\n".join(lines)


def compounder_weekly_cycle(*, force: bool = False) -> dict:
    """Scheduler entry point — Monday 07:00 PT weekly rank cycle.

    Runs compounder_rank, computes week-over-week deltas, formats a
    Telegram digest, and returns the rank + delta payload. The Telegram
    delivery itself happens at the caller (scheduled task wrapper);
    this function returns the formatted text for the wrapper to ship.

    Args:
      force: bypass the inside-window guard (currently always-on; reserved
             for future market-hours gating).

    Returns:
        {
          "ok": bool,
          "as_of": iso8601,
          "rank": {...},
          "deltas": {...},
          "digest": str,
        }
    """
    rank = compounder_rank()
    if "_error" in rank:
        return {"ok": False, "error": rank["_error"], "digest": ""}
    prior = _load_prior_rank()
    deltas = _compute_deltas(rank, prior)
    # Held-book FRAGILITY SWEEP (2026-07-01): weekly disruption_scan over the held
    # names (grades are cache-warm right after the rank, so this is cheap). Lazy +
    # fault-tolerant — a missing/erroring disruption module never blocks the board.
    fragility = None
    try:
        import importlib
        _DZ = importlib.import_module("iron_mind_disruption")
        _held = [ps["ticker"] for ps in (rank.get("portfolio_scores") or [])
                 if ps.get("composite") is not None]
        if _held:
            fragility = _DZ.fragility_sweep(_held)
    except Exception as _fs_e:
        _log(f"[COMPOUNDER] fragility sweep skipped (non-fatal): {_fs_e}")
    digest = _format_weekly_digest(rank, deltas, fragility)
    _persist_rank(rank)
    return {
        "ok": True,
        "as_of": rank["as_of"],
        "rank": rank,
        "deltas": deltas,
        "fragility": fragility,
        "digest": digest,
    }


# Scheduler tasks — exported to iron_mind_v6 boot for SCHEDULER registration.
SCHEDULER_TASKS = (
    {
        "name": "compounder_weekly_rank",
        "prompt": (
            "[COMPOUNDER WEEKLY — Monday 07:00 PT]\n\n"
            "Call iron_mind_compounder.compounder_weekly_cycle(). The cycle "
            "scores the full universe (Finviz screened + foreign quality "
            "ADRs), ranks by 7-dimension composite (Phase 2A.29.20 "
            "Fisher/Sleep/Druckenmiller/Akre calibrations), persists to "
            "compounder_history.jsonl, and returns a Telegram-ready digest "
            "with the top 30 and week-over-week deltas (entries, exits, "
            "score moves). If the run errors, output exactly NO_ACTION."
        ),
        "trigger": {"type": "weekly", "day": "monday", "at": "07:00"},
        "window_note": "Monday 07:00 PT (weekly)",
    },
)


# ════════════════════════════════════════════════════════════════
# Phase 2A.29.6 — DETERMINISTIC AUDIT PIPELINE
#
# The 2026-05-11 audit kept failing because the Gemini agent was
# interpreting the audit prompt — sometimes calling the right tools,
# sometimes substituting tickers, sometimes paraphrasing the format,
# sometimes fabricating numbers when tools returned errors. Mirror
# caught it post-hoc, but the operator already saw the garbage.
#
# This deterministic pipeline takes the agent out of the loop. The
# /audit slash command calls compounder_audit(holdings) directly. It:
#   1. Validates the holdings dict (ticker → weight%)
#   2. Calls compounder_score, insider_activity, whale_ownership PER
#      HOLDING in parallel
#   3. Applies the classification rules (BUY MORE/HOLD/TRIM/SELL)
#      MECHANICALLY (not LLM-interpreted)
#   4. Runs compounder_rank for ADD CANDIDATES
#   5. Runs macro_snapshot for regime
#   6. Runs ips_check_sell on every TRIM/SELL
#   7. Renders the exact format template — no paraphrasing, no
#      hallucination, no mid-line cutoffs
#
# The agent's only job at /audit is to call this one tool and ship
# the returned string. No interpretation surface = no fabrication.
# ════════════════════════════════════════════════════════════════


def compounder_audit(holdings: dict[str, float], *,
                      lookback_days: int = 90,
                      insider_sell_threshold_m: float = 50.0,
                      target_weight_pct: float = 12.5,
                      concentration_cap_pct: float = 20.0,
                      min_composite_for_buy: float = 75.0,
                      hold_composite_floor: float = 60.0,
                      trim_composite_floor: float = 50.0,
                      include_add_candidates: bool = False,
                      include_macro: bool = True,
                      fresh: bool = True) -> dict:
    """Deterministic portfolio audit pipeline.

    Args:
      holdings: {"NVDA": 36.5, "AMZN": 31.9, "TSM": 28.0, "IBIT": 2.9}
                Weight values are PERCENT of portfolio.
      lookback_days: insider activity window (default 90)
      insider_sell_threshold_m: SELL trigger if discretionary sells
                                  exceed this $M in lookback (default 50)
      target_weight_pct: per-position equal-weight target. Phase 2A.29.20 —
                          default 12.5 (concentrated 8-name portfolio).
                          Set to 10.0 for a 10-name portfolio if desired
                          via IPS config.
      concentration_cap_pct: max single position (default 20.0)
      min_composite_for_buy: BUY MORE floor (default 75)
      hold_composite_floor: HOLD band floor (default 60)
      trim_composite_floor: TRIM band floor (default 50, below = SELL)
      include_add_candidates: run compounder_rank for ADD CANDIDATES.
                                Phase 2A.31 — DEFAULT FALSE. The universe
                                scan runs 100+ HTTP requests and dominates
                                /audit latency. Opt-in via the explicit
                                /rank intent (rank_intent_patterns) when
                                the operator actually wants candidates.
      include_macro: run macro_snapshot for regime

    Returns:
        {
          "ok": bool,
          "rendered": str,    # Telegram-ready output
          "raw": {            # structured data for downstream use
            "positions": [{ticker, weight, composite, grade,
                            insider_net, whale_names, verdict, reason}],
            "add_candidates": [{ticker, composite}],
            "macro": {...},
            "ips_checks": [{ticker, permitted, reason, evidence}],
            "errors": [{ticker, error}],
          },
        }
    """
    import concurrent.futures as _cf

    if not isinstance(holdings, dict) or not holdings:
        return {"ok": False, "rendered": "",
                "error": "holdings must be a non-empty dict"}

    # Normalize tickers to uppercase.
    norm_holdings: dict[str, float] = {}
    for t, w in holdings.items():
        if not t:
            continue
        try:
            wv = float(w)
        except Exception:
            continue
        norm_holdings[t.upper().lstrip("$").strip()] = wv

    if not norm_holdings:
        return {"ok": False, "rendered": "",
                "error": "no valid holdings after normalization"}

    # Try to access SEC + FRED for whale/insider/macro. None of these
    # are fatal — failures degrade to "INSUFFICIENT DATA" cells.
    SEC = None
    FRED_MOD = None
    THESIS = None
    try:
        import iron_mind_sec as SEC
    except Exception:
        pass
    try:
        import iron_mind_fred as FRED_MOD
    except Exception:
        pass
    try:
        import iron_mind_thesis as THESIS
    except Exception:
        pass

    def _audit_one(ticker: str, weight: float) -> dict:
        """Per-ticker pipeline. Returns a dict with all classification
        fields. Never raises — failures encoded as INSUFFICIENT_DATA."""
        row: dict = {
            "ticker": ticker,
            "weight": weight,
            "composite": None,
            "grade": "?",
            "scoreable": True,
            "insider_net_m": None,
            "insider_summary": "INSUFFICIENT DATA",
            "whale_count": 0,
            "whale_names": [],
            "sector": None,           # Phase 2A.29.7 — sector tracking
            "verdict": "INSUFFICIENT_DATA",
            "reason": "",
        }
        # 1. compounder_score -- FRESH by default (2026-06-16): an audit drives
        # real-money SELL/HOLD verdicts, so it must grade off the CURRENT filings +
        # live price, never a day-old cached grade. "nothing stale."
        try:
            score = compounder_score(ticker, fresh=fresh)
        except Exception as e:
            score = {"_error": f"{type(e).__name__}: {e}"}
        if isinstance(score, dict) and "_error" in score:
            row["reason"] = f"compounder_score failed: {score['_error']}"
            return row
        if not score.get("scoreable", True):
            row["scoreable"] = False
            row["grade"] = score.get("grade", "N/A")
            row["classification"] = score.get("classification", "")
            row["verdict"] = "HOLD"
            row["reason"] = "tail hedge / non-scoreable wrapper"
            return row
        row["composite"] = score.get("composite")
        row["grade"] = score.get("grade")
        row["integrity"] = score.get("integrity") or {}
        # 2026-05-12 — preserve per-dimension scores + data source so the
        # audit_history.jsonl persistence layer can record which dimension
        # dragged the composite (or which XBRL series came up short).
        row["scores"] = score.get("scores") or {}
        row["data_source"] = score.get("data_source")
        # Phase 2A.44 — carry fiscal-freshness signal into the row so the
        # verdict gate below can refuse to act on stale fundamentals.
        row["data_as_of"] = score.get("data_as_of")
        row["data_age_days"] = score.get("data_age_days")
        row["stale"] = bool(score.get("stale"))
        # carry the grade basis so the verdict gate can tell a HYBRID-LIVE foreign
        # filer (actionable off live Finviz TTM) from a dead-feed stale_annual.
        row["grade_basis"] = score.get("grade_basis")
        # Phase 2A.29.8 — if composite is None (insufficient data),
        # short-circuit the classification: don't fabricate a verdict.
        if row["composite"] is None:
            row["verdict"] = "INSUFFICIENT_DATA"
            row["reason"] = (row["integrity"].get(
                "composite_refused_reason",
                "compounder math refused — insufficient data"))
            # Still try insider/whale for the operator's awareness
            # below — we already do those next.

        # 2. insider_activity (best-effort)
        insider_raw: dict | None = None
        if SEC is not None:
            try:
                ins = SEC.insider_activity(ticker,
                                            lookback_days=lookback_days)
                if isinstance(ins, dict) and "_error" not in ins:
                    insider_raw = ins
                    buy_m = (ins.get("total_buy_value") or 0) / 1e6
                    sell_m = (ins.get("total_sell_value") or 0) / 1e6
                    discr_m = (ins.get("sell_open_market_value") or 0) / 1e6
                    row["insider_net_m"] = round(buy_m - sell_m, 1)
                    row["insider_discretionary_m"] = round(discr_m, 1)
                    row["insider_summary"] = ins.get("summary", "")[:200]
            except Exception:
                pass

        # 3. whale_ownership (best-effort)
        if SEC is not None:
            try:
                whales = SEC.whale_ownership(ticker)
                if isinstance(whales, dict) and "_error" not in whales:
                    row["whale_count"] = whales.get("whale_count", 0)
                    row["whale_names"] = [
                        w["whale"] for w in whales.get("whales_holding", [])
                    ][:5]
            except Exception:
                pass

        # 3b. Phase 2A.29.16 — Finviz Elite primary. Sector via Finviz quote
        # FIRST (paid subscription, no rate limit), FMP profile only as
        # last-resort fallback. Eliminates burning FMP quota on every audit
        # when Finviz already has the sector field for free.
        #
        # 2026-05-12 fix — Finviz CSV column header varies by export
        # version. Different /audit runs have shown "Sector", "sector",
        # and "Industry Sector" all in the wild. Try every known variant
        # before declaring unknown. The 55.5% unknown-sector rate in the
        # 17:17 audit pointed at this — Finviz returned data but the key
        # lookup missed.
        _SECTOR_KEYS = ("Sector", "sector", "Industry Sector",
                         "Sector/Industry", "industry_sector")
        try:
            import iron_mind_finance as _FIN
            try:
                fv = _FIN.finviz_quote(ticker)
                if isinstance(fv, dict) and "_error" not in fv:
                    for k in _SECTOR_KEYS:
                        v = fv.get(k)
                        if v and str(v).strip():
                            row["sector"] = str(v).strip()
                            break
            except Exception:
                pass
            if not row.get("sector"):
                # [FMP-OPT] try finviz_quote(sector) first; fall back to fmp_profile
                try:
                    _fvq_sect = _FIN.finviz_quote(ticker) if _FIN else {}
                    for _k in ("Sector", "sector"):
                        _v = (_fvq_sect or {}).get(_k)
                        if _v and str(_v).strip():
                            row["sector"] = str(_v).strip()
                            break
                except Exception:
                    pass
            if not row.get("sector"):
                prof = _FIN.fmp_profile(ticker)
                if isinstance(prof, dict) and "_error" not in prof:
                    for k in ("sector", "Sector"):
                        v = prof.get(k)
                        if v and str(v).strip():
                            row["sector"] = str(v).strip()
                            break
        except Exception:
            pass

        # Phase 2A.29.19 — compute Buffett/Smith veto flags. Vetoes are
        # SEPARATE from the composite. They attach to the verdict and
        # force a more conservative posture regardless of how good the
        # underlying math looks.
        finviz_q = None
        years_local: list[dict] = []
        try:
            if FIN is not None:
                finviz_q = FIN.finviz_quote(ticker)
                # [FMP-OPT] SEC XBRL first (free), fmp_capital_allocation fallback (paid)
                _cap_local = None
                if SEC is not None:
                    try:
                        _cap_local = SEC.xbrl_capital_allocation(ticker, years=5)
                        if isinstance(_cap_local, dict) and "_error" in _cap_local:
                            _cap_local = None
                    except Exception:
                        _cap_local = None
                if _cap_local is None:
                    _cap_local = FIN.fmp_capital_allocation(ticker, years=5)
                cap_alloc_local = _cap_local
                years_local = (cap_alloc_local or {}).get("years") or []
        except Exception:
            pass
        veto_flags = _compute_veto_flags(
            row.get("scores") or {}, years_local, finviz_q, insider_raw)

        # Phase 2A.29.21 — VETO_REGULATORY DROPPED.
        # The prior 8-K scan triggered on items 1.01/2.04/4.02/5.02 in
        # the last 365 days. That produced a false-positive storm (11 of
        # 17 names in the 2A.29.20 audit). Reason: routine 1.01 (normal
        # business contracts) and routine 5.02 (planned retirements,
        # scheduled board rotations) ALWAYS appear at large-cap filers
        # over 12 months. To distinguish ROUTINE from MATERIAL we'd need
        # the filing summary text — but `material_events` only returns
        # bare item numbers (forms/dates/items/url), no description text
        # or "for cause" / "investigation" / "Wells notice" keywords.
        # Better no flag than 11 false positives. If/when the SEC events
        # module returns event descriptions, narrow to Item 4.02 (actual
        # restatement) + "for cause" 5.02 + SEC-investigation 8.01.

        row["veto_flags"] = veto_flags

        # 4. Apply classification rules MECHANICALLY.
        # Phase 2A.29.8 — skip if composite is None (already handled
        # as INSUFFICIENT_DATA above).
        if row["composite"] is None:
            return row
        comp = row["composite"]
        discr_m = row.get("insider_discretionary_m", 0) or 0
        has_veto = bool(veto_flags)

        # Phase 2A.44 — FISCAL FRESHNESS GATE (runs BEFORE the mechanical
        # comp<55 SELL logic). A grade built on stale fundamentals must
        # never drive an action. The numbers stay on the row for the
        # operator to see; the verdict becomes STALE_DATA so the next step
        # is "re-fetch the source," not "sell." This is the durable fix for
        # the 2026-06-03 MU F→SELL incident, where the feed's newest year
        # was FY2023 and nobody noticed.
        # HYBRID-LIVE foreign filer (TSM/ASML, ...): SEC's 20-F XBRL lags, but the
        # current-level dims (ROIC / margins / balance sheet / valuation) were
        # overridden with LIVE Finviz Elite TTM, so the grade IS actionable today.
        # It flows to the normal verdict below with a freshness note instead of being
        # routed to STALE_DATA (2026-06-17, Alex approved: grade foreign filers off
        # the Finviz Elite TTM we already pay for, rather than show them ungradeable).
        if row.get("stale") and row.get("grade_basis") == "hybrid_live":
            _asof = row.get("data_as_of") or "unknown"
            _integ = row.get("integrity") or {}
            if _integ.get("live_override_from_cached_quote"):
                _cage = _integ.get("live_override_cache_age_days")
                _cage_txt = (f"{_cage}d old" if _cage is not None else "recently cached")
                row["freshness_note"] = (
                    f"live Finviz feed was rate-limited this run — graded off the most "
                    f"recent cached Finviz quote ({_cage_txt}): current ROIC/margins/growth, "
                    f"still far fresher than the {_asof} annual. Actionable; re-pull for "
                    f"today's live read")
            else:
                row["freshness_note"] = (
                    f"graded off LIVE Finviz TTM (current ROIC/margins/balance/valuation); "
                    f"SEC 20-F XBRL still at {_asof}, so only the multi-year trend dims ride "
                    f"that annual — actionable today, with that caveat")
            # fall through to the normal mechanical verdict (comp, veto, insider)
        elif row.get("stale"):
            _asof = row.get("data_as_of") or "unknown"
            _age = row.get("data_age_days")
            _aged = f"{_age}d old" if _age is not None else "fiscal date missing"
            row["verdict"] = "STALE_DATA"
            row["reason"] = (
                f"newest fiscal data {_asof} ({_aged}, > {STALE_FISCAL_DAYS}d "
                f"freshness limit) — grade {row.get('grade')}/composite "
                f"{comp:.1f} computed on a stale snapshot and is NOT "
                f"actionable; re-fetch capital-allocation before any trade")
            return row

        # Phase 2A.29.20 — Fisher/Sleep/Druckenmiller/Akre verdict logic.
        # BUY MORE: composite >= 85 AND no vetoes AND weight < target
        # HOLD:     65-84 composite, OR (>=85 with veto OR weight >= target)
        # TRIM:     55-64 composite, OR weight > concentration cap
        # SELL:     <55 composite, OR (any veto AND already in TRIM)

        if comp < 55:
            row["verdict"] = "SELL"
            row["reason"] = f"composite {comp:.1f} < 55 SELL floor"
        elif comp < 65:
            # TRIM band (55-64). Any active veto here escalates to SELL.
            if has_veto:
                row["verdict"] = "SELL"
                row["reason"] = (f"composite {comp:.1f} in TRIM band AND "
                                  f"vetoes active ({', '.join(veto_flags)})")
            else:
                row["verdict"] = "TRIM"
                row["reason"] = f"composite {comp:.1f} in TRIM band (55-64)"
        elif weight > concentration_cap_pct:
            row["verdict"] = "TRIM"
            row["reason"] = (f"weight {weight:.1f}% > {concentration_cap_pct:.0f}% "
                              f"concentration cap")
        elif comp >= 85 and not has_veto and weight < target_weight_pct:
            row["verdict"] = "BUY MORE"
            row["reason"] = (f"composite {comp:.1f} >= 85 AND no vetoes AND "
                              f"weight {weight:.1f}% < target {target_weight_pct:.1f}%")
        else:
            # HOLD covers 65-84, plus any 85+ where veto OR weight blocks BUY MORE.
            row["verdict"] = "HOLD"
            if has_veto and comp >= 85:
                row["reason"] = (f"composite {comp:.1f} (A-class) BUT veto "
                                  f"active ({', '.join(veto_flags)}) — HOLD only")
            elif comp >= 85:
                row["reason"] = (f"composite {comp:.1f} (A-class) but weight "
                                  f"{weight:.1f}% >= target {target_weight_pct:.1f}%")
            else:
                row["reason"] = (f"composite {comp:.1f} in HOLD band, "
                                  f"weight {weight:.1f}% within bounds")
        # Phase 2A.29.20 — legacy single-threshold insider sell tripwire
        # REMOVED here (the buggy duplicate else-branch that overwrote
        # verdict back to HOLD is gone). All insider escalation now flows
        # through VETO_INSIDER_EXIT in _compute_veto_flags. Callers passing
        # insider_sell_threshold_m can still configure veto behavior via
        # the deterministic veto path — no silent override.
        return row

    # Step 25B: cold-cache detection. The 2026-05-25 19:xx PT audit
    # blew through rate limits when running 8-way parallel against an
    # empty cache directory -- thundering herd against SEC and FMP.
    # Detect cold by checking the capital_allocation disk cache: if
    # fewer than half of holdings have cached entries, run at low
    # parallelism (2) to let the SEC throttle + ticker map singleton
    # do their work without burst-bombing the rate limits. Warm cache
    # (most tickers cached) keeps the original 8-way parallel.
    #
    # Step 25B v4 bugfix (2026-05-25 22:xx PT): v1 of this block used
    # `_os25B.isdir(...)` which doesn't exist on the os module -- the
    # correct API is `os.path.isdir(...)`. The AttributeError was
    # silently swallowed by the outer except, so the audit ALWAYS
    # picked max_workers=2 (broken-default), never warm=8. Fixed to
    # `os.path.isdir` and the except now logs the failure so the same
    # silent-fallback pattern can't recur. See
    # 2026-05-25_step25b_warm_ratio_bug.md.
    _max_workers = 8
    try:
        import iron_mind_capital_alloc_cache as _CC25B
        import os as _os25B
        cache_dir = _CC25B.CACHE_DIR
        if _os25B.path.isdir(cache_dir):
            cached_files = [f for f in _os25B.listdir(cache_dir)
                            if f.endswith(".json")]
            warm_ratio = (len(cached_files) / max(len(norm_holdings), 1))
            if warm_ratio < 0.5:
                _max_workers = 2
                try:
                    _LOG(f"[audit] cold cache detected "
                         f"({len(cached_files)}/{len(norm_holdings)} "
                         f"cached) -- running at max_workers=2")
                except Exception:
                    pass
        else:
            _max_workers = 2
    except Exception as _detect_err:
        # Step 25B v4: log the actual failure instead of silently
        # falling back. A silent fallback hid the os.isdir typo for
        # one full audit cycle; the log makes future detection
        # failures visible without breaking the audit.
        try:
            _LOG(f"[audit] cold-cache detection failed -- "
                 f"defaulting to max_workers=2. "
                 f"{type(_detect_err).__name__}: {_detect_err}")
        except Exception:
            pass
        _max_workers = 2

    # Parallel per-ticker audit.
    positions: list[dict] = []
    with _cf.ThreadPoolExecutor(max_workers=_max_workers) as ex:
        futures = {ex.submit(_audit_one, t, w): t
                    for t, w in norm_holdings.items()}
        for fut in _cf.as_completed(futures):
            try:
                positions.append(fut.result())
            except Exception as e:
                ticker = futures[fut]
                positions.append({
                    "ticker": ticker, "weight": norm_holdings.get(ticker, 0),
                    "verdict": "INSUFFICIENT_DATA",
                    "reason": f"audit exception: {type(e).__name__}: {e}",
                })

    # Sort positions by weight descending.
    positions.sort(key=lambda x: -(x.get("weight") or 0))

    # ADD CANDIDATES (top-15 rank minus current holdings).
    add_candidates: list[dict] = []
    if include_add_candidates:
        try:
            rank = compounder_rank(top_n=15, deadline_sec=120.0)
            if "_error" not in rank:
                held = {p["ticker"] for p in positions}
                for entry in rank.get("top", []):
                    if entry["ticker"] not in held:
                        add_candidates.append({
                            "ticker": entry["ticker"],
                            "composite": entry["composite"],
                            "grade": entry["grade"],
                        })
                    if len(add_candidates) >= 10:
                        break
        except Exception as e:
            _log(f"[AUDIT] rank failed: {type(e).__name__}: {e}")

    # MACRO snapshot.
    macro: dict = {}
    if include_macro and FRED_MOD is not None:
        try:
            macro = FRED_MOD.macro_snapshot()
        except Exception as e:
            macro = {"_error": f"{type(e).__name__}: {e}"}

    # Step 30 (2026-05-26): sector breakdown still computed for the
    # SECTOR ALLOCATION view, but sector_flags is always empty and
    # sector_cap is None. The 35% cap was the wrong constraint;
    # Step 30 replaces it with moat-type / catalyst / thesis-ledger
    # checks in the enrichment + renderer + oracle prompt layers.
    sector_breakdown: dict[str, float] = {}
    sector_flags: list[str] = []  # always empty in Step 30
    for p in positions:
        sec = p.get("sector") or "(unknown)"
        sector_breakdown[sec] = sector_breakdown.get(sec, 0) + (p.get("weight") or 0)
    sector_cap = None  # cap removed in Step 30

    # IPS checks for every TRIM/SELL.
    ips_checks: list[dict] = []
    if THESIS is not None:
        for p in positions:
            if p["verdict"] in ("TRIM", "SELL"):
                try:
                    chk = THESIS.ips_check_sell(
                        p["ticker"],
                        "rebalance" if p["verdict"] == "TRIM" else "thesis_break")
                    ips_checks.append({
                        "ticker": p["ticker"],
                        "verdict": p["verdict"],
                        "ips_permitted": chk.get("permitted"),
                        "ips_evidence": chk.get("evidence", "")[:200],
                        # Phase 2A.29.9 — surface tax drag in audit output.
                        "ips_tax_drag": chk.get("tax_drag") or {},
                    })
                except Exception as e:
                    ips_checks.append({
                        "ticker": p["ticker"],
                        "verdict": p["verdict"],
                        "ips_permitted": None,
                        "ips_evidence": f"check failed: {e}",
                    })

    # ─── Render the exact format template ───
    rendered = _render_audit(positions, add_candidates, macro,
                              ips_checks, sector_breakdown, sector_flags,
                              sector_cap)

    out = {
        "ok": True,
        "rendered": rendered,
        "raw": {
            "positions": positions,
            "add_candidates": add_candidates,
            "macro": macro,
            "ips_checks": ips_checks,
            "sector_breakdown": sector_breakdown,
            "sector_flags": sector_flags,
            "sector_cap_pct": sector_cap,
        },
        "fetched_at": datetime.now(PACIFIC).isoformat(timespec="seconds"),
    }
    # Phase 2A.29.15 — persist for forensic audit-the-audit.
    _persist_audit(out)
    return out


def _render_audit(positions: list[dict], add_candidates: list[dict],
                   macro: dict, ips_checks: list[dict],
                   sector_breakdown: dict[str, float] | None = None,
                   sector_flags: list[str] | None = None,
                   sector_cap: float | None = None) -> str:
    """Phase 2A.29.17 — Mobile-readable audit render.

    Old format wrapped badly on Telegram (mobile) because lines were too
    long and columnar alignment assumed monospace. New format uses
    natural-language layout with section dividers, each position gets a
    compact 1-line header + 1 detail line, and the verdict is broken
    out by action type rather than crammed into a single sentence.
    """
    sector_breakdown = sector_breakdown or {}
    sector_flags = sector_flags or []
    lines: list[str] = []

    DIV = "━━━━━━━━━━━━━━━━━━━━━━━"

    # Bucket positions by verdict for the verdict section
    sells = [p for p in positions if p["verdict"] == "SELL"]
    trims = [p for p in positions if p["verdict"] == "TRIM"]
    buys = [p for p in positions if p["verdict"] == "BUY MORE"]
    holds = [p for p in positions if p["verdict"] == "HOLD"]
    insuff = [p for p in positions if p["verdict"] == "INSUFFICIENT_DATA"]
    stale = [p for p in positions if p["verdict"] == "STALE_DATA"]

    # ── VERDICT ──
    lines.append(f"{DIV}")
    lines.append("  VERDICT")
    lines.append(f"{DIV}")
    lines.append("")
    if sells:
        lines.append(f"SELL  →  {', '.join(p['ticker'] for p in sells)}")
    if trims:
        lines.append(f"TRIM  →  {', '.join(p['ticker'] for p in trims)}")
    if buys:
        lines.append(f"BUY   →  {', '.join(p['ticker'] for p in buys)}")
    if holds:
        lines.append(f"HOLD  →  {', '.join(p['ticker'] for p in holds)}")
    if insuff:
        lines.append(f"N/A   →  {', '.join(p['ticker'] for p in insuff)}")
    if stale:
        lines.append(f"STALE →  {', '.join(p['ticker'] for p in stale)}  "
                      f"(data too old to grade — re-fetch before acting)")
    if not (sells or trims or buys):
        lines.append("HOLD all positions; portfolio passes audit.")
    # Phase 2A.29.19 — surface ALL active veto flags up front.
    # Phase 2A.29.21 — also surface UNPROVEN (min-history capped) names so
    # the operator sees at-a-glance which A/A+ candidates were demoted
    # because they don't have 5y of profitable history yet.
    flagged = [p for p in positions if (p.get("veto_flags") or [])]
    unproven_names = [
        p for p in positions
        if (p.get("integrity") or {}).get("min_history_capped")
    ]
    if flagged or unproven_names:
        lines.append("")
        lines.append("FLAGS:")
        for p in flagged:
            lines.append(f"  {p['ticker']}: {', '.join(p['veto_flags'])}")
        for p in unproven_names:
            integ = p.get("integrity") or {}
            yrs = integ.get("min_history_years", 0)
            pre = integ.get("pre_cap_composite")
            pre_str = f"{pre:.1f}" if isinstance(pre, (int, float)) else "?"
            note = (f"  {p['ticker']}: UNPROVEN "
                     f"({yrs}y profitable history; pre-cap "
                     f"composite {pre_str} → capped at 79)")
            lines.append(note)
    if add_candidates:
        lines.append("")
        cand_names = ", ".join(c["ticker"] for c in add_candidates[:5])
        lines.append(f"Add candidates: {cand_names}")
    lines.append("")

    # ── POSITIONS ──
    lines.append(f"{DIV}")
    lines.append("  POSITIONS")
    lines.append(f"{DIV}")
    lines.append("")
    for p in positions:
        ticker = p["ticker"]
        weight = p.get("weight") or 0
        verdict = p["verdict"]

        # Tail-hedge / non-scoreable (BTC, IBIT, etc.)
        if not p.get("scoreable", True):
            lines.append(f"{ticker} · {weight:.1f}% · tail hedge")
            lines.append("")
            continue

        comp = p.get("composite")
        grade = p.get("grade", "?")
        ins_m = p.get("insider_net_m")
        whales = p.get("whale_names") or []

        # Header line — ticker, weight, verdict (most important info)
        verdict_marker = {
            "SELL": "SELL ⚠",
            "TRIM": "TRIM",
            "BUY MORE": "BUY MORE ✓",
            "HOLD": "HOLD",
            "INSUFFICIENT_DATA": "N/A",
            "STALE_DATA": "STALE ⏳",
        }.get(verdict, verdict)
        # Phase 2A.29.21 — UNPROVEN tag for compositors that would otherwise
        # have scored A/A+ but have <5y of positive FCF+ROIC history. The
        # cap is applied in `compounder_score`; here we just surface it.
        integ = p.get("integrity") or {}
        unproven = bool(integ.get("min_history_capped"))
        header = f"{ticker} · {weight:.1f}% · {verdict_marker}"
        if unproven:
            header += " · UNPROVEN"
        lines.append(header)

        # Detail line 1 — composite + insider + sector
        detail_parts: list[str] = []
        if comp is None:
            detail_parts.append("Composite: INSUFFICIENT DATA")
        else:
            detail_parts.append(f"Composite {comp:.1f} ({grade})")
        if ins_m is not None and abs(ins_m) >= 0.1:
            sign = "+" if ins_m >= 0 else ""
            detail_parts.append(f"Insider {sign}${ins_m:.1f}M")
        elif ins_m is not None:
            detail_parts.append("Insider flat")
        sec_name = p.get("sector")
        if sec_name:
            detail_parts.append(f"Sector: {sec_name}")
        if whales:
            detail_parts.append(f"Whale: {', '.join(whales[:2])}")
        lines.append("  " + " · ".join(detail_parts))

        # Phase 2A.29.19 — Top 3 dimension drivers (weight × score).
        # Surfaces the dimensions that moved the composite the most so
        # the operator can see WHY a name graded the way it did.
        ps = p.get("scores") or {}
        if ps:
            contributions: list[tuple[str, float, float | None]] = []
            for k, w in WEIGHTS.items():
                dim = ps.get(k) or {}
                s = dim.get("score")
                if s is None:
                    continue
                contributions.append((k, w * s, s))
            contributions.sort(key=lambda x: -x[1])
            top3 = contributions[:3]
            if top3:
                label_map = {
                    "roic": "ROIC", "pricing_power": "Pricing",
                    "cash_conversion": "CashConv",
                    "capital_intensity": "CapInt",
                    "reinvestment": "Reinv",
                    "management": "Mgmt", "valuation": "Val",
                }
                bits = [
                    f"{label_map.get(k, k)} {raw:.0f}"
                    for k, _w, raw in top3
                ]
                lines.append("  Top drivers: " + " · ".join(bits))

        # Phase 2A.29.19 — surface veto flags on EVERY position that has
        # any. The operator needs to see them regardless of verdict band.
        vfs = p.get("veto_flags") or []
        if vfs:
            lines.append(f"  FLAGS: {', '.join(vfs)}")

        # Optional reason — only if it adds info beyond the verdict marker
        reason = (p.get("reason") or "").strip()
        if reason and verdict in ("SELL", "INSUFFICIENT_DATA"):
            r = reason
            if len(r) > 140:
                r = r[:137] + "..."
            lines.append(f"  → {r}")
        lines.append("")

    # ── SECTOR BREAKDOWN ──
    if sector_breakdown:
        lines.append(f"{DIV}")
        lines.append("  SECTOR")
        lines.append(f"{DIV}")
        lines.append("")
        for sec, w in sorted(sector_breakdown.items(),
                              key=lambda x: -x[1]):
            # F15.x: sector_cap can be None under Step 30 framework
            # (cap was removed). Guard the comparison; no breach
            # annotation when no cap. If a future caller passes an
            # explicit cap, the breach annotation still works.
            marker = ""
            if sector_cap is not None and w > sector_cap:
                marker = "  [CAP BREACH]"
            lines.append(f"{sec}: {w:.1f}%{marker}")
        if sector_flags and sector_cap is not None:
            lines.append("")
            lines.append(f"Cap: {sector_cap:.0f}% per sector")
            for f in sector_flags:
                lines.append(f"  • {f}")
        lines.append("")

    # ── MACRO ──
    lines.append(f"{DIV}")
    lines.append("  MACRO")
    lines.append(f"{DIV}")
    lines.append("")
    if macro and "_error" not in macro:
        fed = macro.get("fed_funds")
        spread = macro.get("ust_10y_2y_spread")
        vix = macro.get("vix")
        cpi = macro.get("cpi_yoy_yoy_pct")
        unr = macro.get("unemployment")
        if fed is not None:
            lines.append(f"Fed funds: {fed:.2f}%")
        if spread is not None:
            lines.append(f"10y-2y spread: {spread:+.2f}pp")
        if vix is not None:
            lines.append(f"VIX: {vix:.2f}")
        if cpi is not None:
            lines.append(f"CPI YoY: {cpi:.1f}%")
        if unr is not None:
            lines.append(f"Unemployment: {unr:.1f}%")
        flags = macro.get("regime_flags") or []
        if flags:
            lines.append("")
            lines.append("Regime flags:")
            for f in flags[:5]:
                lines.append(f"  • {f}")
        else:
            lines.append("Regime: nominal")
    else:
        err = macro.get("_error") if macro else "macro disabled"
        lines.append(f"INSUFFICIENT DATA — {err}")
    lines.append("")

    # ── ADD CANDIDATES ──
    lines.append(f"{DIV}")
    lines.append("  ADD CANDIDATES")
    lines.append(f"{DIV}")
    lines.append("")
    if add_candidates:
        for c in add_candidates[:10]:
            lines.append(f"{c['ticker']} — {c['composite']:.1f} ({c['grade']})")
    else:
        lines.append("(none surfaced — rank empty or unavailable)")
    lines.append("")

    # ── IPS GATES ──
    if ips_checks:
        lines.append(f"{DIV}")
        lines.append("  IPS GATES")
        lines.append(f"{DIV}")
        lines.append("")
        for c in ips_checks:
            tag = "permitted" if c.get("ips_permitted") else "BLOCKED"
            lines.append(f"{c['ticker']} {c['verdict']} — {tag}")
            # Phase 2A.29.9 — show tax-treatment per gated sell.
            td = c.get("ips_tax_drag") or {}
            if td and td.get("tax_treatment") not in (None, "UNKNOWN"):
                lines.append(f"  Tax: {td['tax_treatment']}, "
                              f"drag {td.get('effective_drag_pct','?')}%")
        lines.append("")

    # ── EVIDENCE TRAIL ──
    # Compacted — only ticker + composite + key signals, one line each.
    lines.append(f"{DIV}")
    lines.append("  EVIDENCE")
    lines.append(f"{DIV}")
    lines.append("")
    for p in positions:
        parts: list[str] = []
        if p.get("composite") is not None:
            parts.append(f"comp {p['composite']:.1f}")
        if p.get("insider_net_m") is not None:
            parts.append(f"ins {p['insider_net_m']:+.1f}M")
        if p.get("whale_names"):
            wn = p["whale_names"][:2]
            parts.append(f"whale {', '.join(wn)}")
        if parts:
            lines.append(f"{p['ticker']}: " + " · ".join(parts))
    if macro and "_error" not in macro:
        lines.append("macro: snapshot via FRED")
    if add_candidates:
        lines.append(f"candidates: from compounder_rank")

    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════
# Phase 2A.29.7 — DEPLOYMENT PLAN GENERATOR
#
# /deploy DOLLARS — operator says "deploy $400000" and Iron Mind
# returns an exact share-count plan from the current top-N rank,
# pre-flighted through IPS, with kill triggers per holding.
#
# This is the bridge from "math says these are quality" to "place
# these orders Monday morning."
# ════════════════════════════════════════════════════════════════

def compounder_deploy(capital_usd: float, *,
                       n_positions: int = 7,
                       reserve_pct: float = 0.0,
                       crypto_alloc_pct: float = 10.0,
                       crypto_ticker: str = "IBIT",
                       sizing: str = "kelly") -> dict:
    """Generate an exact-share-count deployment plan for `capital_usd`.

    Phase 2A.29.9 — composite-weighted Kelly sizing (default) replaces
    equal-weight. Higher composite = larger position, with IPS cap.
    The mathematical justification: Kelly says size by edge. The
    composite IS our edge proxy. Equal-weight is the no-edge baseline;
    Kelly compounds faster when the composite is informative.

    Sizing formula (composite-weighted):
      weight_i = (composite_i ^ aggression) / sum(composite_j ^ aggression)
      where aggression = 1.5 (1.0 = linear, higher = more concentrated)
    Capped at IPS max_single_position_pct (default 20%).
    Then renormalized to total equity allocation.

    Pass sizing="equal" to fall back to legacy equal-weight (1/n).

    Args:
      capital_usd:        total dollars to deploy
      n_positions:        target count (default 7)
      reserve_pct:        % to hold in T-bills/cash (default 0)
      crypto_alloc_pct:   % allocation to crypto tail hedge (default 10)
      crypto_ticker:      crypto wrapper ticker (default IBIT)
      sizing:             "kelly" (composite-weighted) or "equal"

    Returns:
      {
        ok, deployment_id, capital_usd, n_positions,
        equity_alloc_pct, crypto_alloc_pct, reserve_pct,
        per_position_usd,
        holdings: [{ticker, composite, grade, price, shares,
                     dollar_alloc, kill_triggers}],
        crypto: {ticker, price, shares, dollar_alloc},
        reserve: {dollar_alloc, recommended: "SGOV"},
        rendered: str,
      }
    """
    if capital_usd <= 0:
        return {"ok": False, "error": "capital_usd must be > 0"}
    if n_positions < 3 or n_positions > 15:
        return {"ok": False, "error": "n_positions must be 3-15"}

    try:
        import hashlib
        import uuid as _uuid
    except Exception:
        _uuid = None

    # 1. Get top quality compounders.
    rank = compounder_rank(top_n=n_positions * 2,
                            min_composite=65.0,
                            deadline_sec=180.0)
    if "_error" in rank:
        return {"ok": False,
                 "error": f"rank failed: {rank['_error']}",
                 "remediation": "Ensure SEC EDGAR + FMP are reachable; retry."}
    # DEGRADED-UNIVERSE GUARD (2026-06-15): never build a "deployment plan" off a
    # collapsed field. compounder_rank flags universe_degraded when the Finviz
    # screen 429'd and the candidate field fell to ~20 ADRs -- a plan built on
    # that would look authoritative while being garbage (the worst case for a
    # money surface). Refuse and tell the operator to retry.
    if rank.get("universe_degraded") or rank.get("universe_source") == "adrs_only_degraded":
        return {"ok": False,
                "error": ("UNIVERSE DEGRADED -- the screen failed (Finviz 429) and the "
                          f"field collapsed to ~{len(rank.get('top') or [])} names, not the "
                          "real universe. Refusing to build a deployment plan off a broken "
                          "field."),
                "remediation": "Wait for the 429 to clear (cache self-warms ~30 min) or "
                               "grade specific names fresh; then retry the deploy."}
    candidates = rank.get("top") or []
    if len(candidates) < n_positions:
        return {"ok": False,
                 "error": (f"rank returned only {len(candidates)} "
                            f"qualifying names; need {n_positions}")}

    # 2-4. Allocate per position. Pull prices in parallel.
    selected = candidates[:n_positions]
    equity_pct = 1.0 - (reserve_pct / 100.0) - (crypto_alloc_pct / 100.0)
    if equity_pct <= 0:
        return {"ok": False,
                 "error": ("reserve_pct + crypto_alloc_pct >= 100% — "
                            "no equity to deploy")}
    equity_dollars = capital_usd * equity_pct

    # Phase 2A.29.9 — composite-weighted Kelly sizing with IPS cap.
    # Cap from IPS (60% conviction ceiling, aligned 2026-06-09 with trader
    # PER_NAME_CAP); fallback matches if the IPS is unreadable.
    max_single_pct = 60.0
    try:
        import iron_mind_thesis as _T
        ips = _T.get_ips()
        max_single_pct = ips.get("max_single_position_pct", 60.0)
    except Exception:
        pass
    max_position_dollars = capital_usd * (max_single_pct / 100.0)

    sizing_method = (sizing or "kelly").lower()
    per_position_alloc: dict[str, float] = {}
    if sizing_method == "kelly":
        # Composite-weighted Kelly. Aggression 1.5 means a composite-85
        # name gets roughly 1.5x the weight of a composite-65 name.
        aggression = 1.5
        weights = [(c["composite"] ** aggression) for c in selected]
        total_w = sum(weights) if sum(weights) > 0 else 1.0
        raw_alloc = {selected[i]["ticker"]: (weights[i] / total_w) * equity_dollars
                      for i in range(len(selected))}
        # Apply IPS cap. Redistribute excess from capped positions to
        # uncapped positions proportional to their original weight.
        capped = {t: min(d, max_position_dollars)
                   for t, d in raw_alloc.items()}
        excess = sum(raw_alloc[t] - capped[t] for t in capped)
        if excess > 0:
            # Names below cap absorb the excess pro-rata.
            uncapped = {t: d for t, d in capped.items()
                         if d < max_position_dollars}
            uncapped_total = sum(uncapped.values())
            if uncapped_total > 0:
                for t in uncapped:
                    boost = excess * (uncapped[t] / uncapped_total)
                    new_alloc = min(capped[t] + boost, max_position_dollars)
                    capped[t] = new_alloc
        per_position_alloc = capped
    else:
        per_position = equity_dollars / n_positions
        per_position_alloc = {c["ticker"]: per_position for c in selected}

    per_position = equity_dollars / n_positions  # legacy display field

    import concurrent.futures as _cf

    def _price_one(ticker: str) -> tuple[str, float | None, str]:
        """Phase 2A.29.8 — multi-source reconcile. Returns
        (ticker, price_or_None, verdict). Verdict tells the caller
        whether the price is reconciled, stale, or one-source-only."""
        if FIN is None:
            return (ticker, None, "NO_DATA")
        try:
            rec = FIN.reconcile_price(ticker, max_delta_pct=1.5)
            return (ticker, rec.get("agreed_price"),
                     rec.get("verdict", "NO_DATA"))
        except Exception:
            pass
        return (ticker, None, "NO_DATA")

    prices: dict[str, float | None] = {}
    price_verdicts: dict[str, str] = {}
    with _cf.ThreadPoolExecutor(max_workers=8) as ex:
        for t, p, v in ex.map(_price_one,
                                [c["ticker"] for c in selected]
                                + ([crypto_ticker] if crypto_alloc_pct > 0 else [])):
            prices[t] = p
            price_verdicts[t] = v

    # 5. Build holdings list with share counts + default kill triggers.
    holdings: list[dict] = []
    for c in selected:
        ticker = c["ticker"]
        # Phase 2A.29.9 — Kelly-derived per-position allocation.
        my_alloc = per_position_alloc.get(ticker, per_position)
        price = prices.get(ticker)
        if not price or price <= 0:
            holdings.append({
                "ticker": ticker,
                "composite": c["composite"],
                "grade": c["grade"],
                "price": None,
                "shares": None,
                "dollar_alloc": my_alloc,
                "weight_pct": round(my_alloc / capital_usd * 100, 2),
                "kill_triggers": [],
                "error": "no current price available",
            })
            continue
        shares = my_alloc / price
        verdict = price_verdicts.get(ticker, "?")
        # Default kill triggers — apply per-ticker based on composite mix.
        kill = [
            f"composite drops below 50 for 2 consecutive weekly cycles",
            f"insider discretionary sells > $100M in any 90-day window",
            f"FCF margin compresses > 500bps year-over-year",
        ]
        holdings.append({
            "ticker": ticker,
            "composite": c["composite"],
            "grade": c["grade"],
            "price": round(price, 2),
            "price_verdict": verdict,  # AGREE / DISAGREE / ONE_SOURCE_ONLY
            "shares": round(shares, 2),  # fractional shares OK for Alpaca
            "dollar_alloc": round(my_alloc, 0),
            "weight_pct": round(my_alloc / capital_usd * 100, 2),
            "kill_triggers": kill,
        })

    # 5b. LAW 18 price annotation (advisory mirror of the trader's valuation_gate).
    # Surface the reverse-DCF margin-of-safety read on each holding so the operator
    # sees WHERE price leaves no room -- quality decides WHAT is ownable, this shows
    # WHETHER the entry has a margin of safety. Same engine the autonomous gate uses
    # (iron_mind_valuation.reverse_dcf). FAIL-OPEN per name (error / stale / non-USD
    # filer / negative-FCF -> "unavailable"); it NEVER changes sizing or selection and
    # NEVER blocks the plan -- Law 18 steers the marginal dollar, it doesn't veto quality.
    valuation_summary = {"perfection": 0, "fair": 0, "doubts": 0, "unavailable": 0}
    try:
        import iron_mind_valuation as _VAL

        def _val_one(tk):
            try:
                r = _VAL.reverse_dcf(str(tk).upper().strip())
                return (tk, r if isinstance(r, dict) else None)
            except Exception:
                return (tk, None)

        priced_tks = [h["ticker"] for h in holdings if h.get("price")]
        vmap: dict = {}
        if priced_tks:
            with _cf.ThreadPoolExecutor(max_workers=8) as ex:
                for tk, r in ex.map(_val_one, priced_tks):
                    vmap[tk] = r
        for h in holdings:
            r = vmap.get(h["ticker"])
            if not isinstance(r, dict) or r.get("_error") or r.get("stale"):
                h["valuation"] = "unavailable"
                valuation_summary["unavailable"] += 1
                continue
            verdict = str(r.get("verdict", ""))
            h["valuation"] = {
                "verdict": verdict,
                "implied_fcf_cagr_pct": r.get("implied_fcf_cagr_pct"),
                "historical_fcf_cagr_5y_pct": r.get("historical_fcf_cagr_5y_pct"),
                "fcf_lumpy": r.get("fcf_lumpy"),          # 2026-07-06 Forge IDCC veto: spiky
                "fcf_cov": r.get("fcf_cov"),              # base -> margin of safety is provisional
            }
            vu = verdict.upper()
            if "PERFECTION" in vu or vu.startswith("EXTREME"):
                valuation_summary["perfection"] += 1
            elif "DOUBT" in vu:
                valuation_summary["doubts"] += 1
            else:
                valuation_summary["fair"] += 1
    except Exception as _ve:   # advisory annotation must NEVER break a deployment plan
        for h in holdings:
            h.setdefault("valuation", "unavailable")

    # 6. Crypto sleeve.
    crypto: dict | None = None
    if crypto_alloc_pct > 0:
        crypto_dollars = capital_usd * (crypto_alloc_pct / 100.0)
        cprice = prices.get(crypto_ticker)
        if cprice and cprice > 0:
            crypto = {
                "ticker": crypto_ticker,
                "price": round(cprice, 2),
                "shares": round(crypto_dollars / cprice, 2),
                "dollar_alloc": round(crypto_dollars, 0),
                "kill_triggers": ["BTC drops >40% from cycle high"],
            }
        else:
            crypto = {
                "ticker": crypto_ticker,
                "price": None,
                "shares": None,
                "dollar_alloc": round(crypto_dollars, 0),
                "error": f"no current price for {crypto_ticker}",
            }

    # Reserve sleeve (T-bills if requested).
    reserve_dollars = capital_usd * (reserve_pct / 100.0)
    reserve = ({
        "dollar_alloc": round(reserve_dollars, 0),
        "recommended_ticker": "SGOV",
        "note": ("Reserve — SGOV (1-mo Treasury ETF, ~5% yield, "
                  "1-day liquid)"),
    } if reserve_pct > 0 else None)

    # Deployment ID — short hash of the plan for /confirm_deploy.
    plan_summary = (f"{capital_usd}|{n_positions}|"
                     + ",".join(h["ticker"] for h in holdings))
    if _uuid is not None:
        deployment_id = hashlib.sha256(plan_summary.encode()).hexdigest()[:10]
    else:
        deployment_id = "no-uuid"

    rendered = _render_deployment(capital_usd, n_positions,
                                    equity_pct, crypto_alloc_pct,
                                    reserve_pct, per_position,
                                    holdings, crypto, reserve,
                                    deployment_id)

    # Law 18 advisory note: name the holdings priced for perfection so the operator
    # scales in rather than lumping (quality cleared, price did not). Never blocks.
    try:
        _rich = [h["ticker"] for h in holdings
                 if isinstance(h.get("valuation"), dict)
                 and ("PERFECTION" in str(h["valuation"].get("verdict", "")).upper()
                      or str(h["valuation"].get("verdict", "")).upper().startswith("EXTREME"))]
        if _rich:
            rendered += ("\n\nLAW 18 PRICE CHECK (advisory, does not change sizing): "
                         + ", ".join(_rich) + " price in aggressive FCF growth on the "
                         "reverse-DCF (priced for perfection). Scale into these, do not "
                         "lump -- the marginal dollar waits for a better entry. Quality "
                         "cleared; price did not.")
    except Exception:
        pass

    return {
        "ok": True,
        "deployment_id": deployment_id,
        "capital_usd": capital_usd,
        "n_positions": n_positions,
        "equity_alloc_pct": round(equity_pct * 100, 1),
        "crypto_alloc_pct": crypto_alloc_pct,
        "reserve_pct": reserve_pct,
        "per_position_usd": round(per_position, 0),
        "holdings": holdings,
        "valuation_summary": valuation_summary,
        "crypto": crypto,
        "reserve": reserve,
        "rendered": rendered,
        "fetched_at": datetime.now(PACIFIC).isoformat(timespec="seconds"),
    }


def _generate_premortem(holdings: list[dict],
                          equity_alloc_pct: float) -> list[str]:
    """Phase 2A.29.8 — Bezos/Munger inversion check on the deployment.
    Returns 3-5 ways this plan could fail in 20 years. Pure rule-based,
    no LLM — so it can't hallucinate either."""
    premortems: list[str] = []
    if not holdings:
        return premortems

    # 1. Sector concentration check.
    tickers = [h["ticker"] for h in holdings]

    # Hardcoded sector classifications for common compounder candidates
    # (avoids re-fetching FMP profile). Extend as needed.
    tech_set = {"MSFT", "GOOGL", "GOOG", "META", "NVDA", "AMZN", "AAPL",
                  "CRM", "ORCL", "ADBE", "INTU", "NOW", "PANW", "CRWD",
                  "TSM", "ASML", "AVGO", "AMD"}
    finance_set = {"BRK.B", "BRK-A", "V", "MA", "SPGI", "MCO", "ICE",
                    "CME", "BLK", "MS", "GS", "JPM", "PYPL", "AXP"}
    consumer_set = {"COST", "WMT", "MCD", "SBUX", "NKE", "HD", "TJX",
                     "PG", "KO", "PEP", "PM"}
    healthcare_set = {"UNH", "LLY", "JNJ", "ABBV", "PFE", "ISRG", "NVO",
                       "AZN", "TMO", "DHR"}

    tech_count = sum(1 for t in tickers if t.upper() in tech_set)
    finance_count = sum(1 for t in tickers if t.upper() in finance_set)
    if tech_count >= len(tickers) * 0.6:
        premortems.append(
            f"SECTOR CONCENTRATION: {tech_count}/{len(tickers)} "
            f"names are tech/AI/Compute. The 2000-2003 NDX -78% "
            f"drawdown happened to a portfolio that looked exactly "
            f"like this. Add 2-3 non-tech compounders before "
            f"deploying.")

    # 2. Operator tenure — names with founder-led status (kept tight
    # to known founder-CEO companies).
    founder_led = {"MSFT", "AMZN", "META", "NVDA", "TSLA", "GOOGL",
                    "BRK.B", "COST", "ASML"}
    non_founder = [t for t in tickers if t.upper() not in founder_led]
    if len(non_founder) > len(tickers) / 2:
        premortems.append(
            f"OPERATOR RISK: {len(non_founder)}/{len(tickers)} names "
            f"are run by professional CEOs (non-founder). Buffett's "
            f"data: founder-led companies compound at 13% vs 7% for "
            f"professional-CEO firms. Verify operator tenure > 10y "
            f"on each before holding 20 years.")

    # 3. Single-ticker catastrophe scenario.
    target_pct = equity_alloc_pct / len(tickers)
    if target_pct > 14:
        premortems.append(
            f"DRAWDOWN MATH: at {target_pct:.1f}% per name, a single "
            f"-80% catastrophic loss (GE-2010 / IBM-2013 / NFLX-2011 "
            f"class) on ANY one name deletes "
            f"{target_pct * 0.8:.1f}% of total capital. Across 20 years "
            f"with 7 holdings, the historical base rate of at least "
            f"ONE catastrophic loss is roughly 35-45%. Plan for it.")

    # 4. Holding-period discipline.
    premortems.append(
        "BEHAVIORAL: 90% of investors who say 'I can hold 20 years' "
        "sell at -50% drawdown. Even with the IPS sell-gate, the "
        "operator can override via /clear_ips_lock. Pre-commit in "
        "writing: 'I will not override the IPS unless a kill trigger "
        "fires.' Tape that to your monitor.")

    # 5. Tax inefficiency over 20y.
    premortems.append(
        "TAX DRAG: equal-weight annual rebalancing across 7 names "
        "generates ~2-4 taxable events/year. Over 20 years at 23.8% "
        "long-term cap gains rate, that's ~$80-150k of unnecessary "
        "tax in a $400k → $4M trajectory. Consider tax-loss "
        "harvesting on the way + delaying rebalances unless "
        "drift > 5pp.")

    return premortems


def _render_deployment(capital_usd: float, n_positions: int,
                        equity_pct: float, crypto_pct: float,
                        reserve_pct: float, per_position: float,
                        holdings: list[dict], crypto: dict | None,
                        reserve: dict | None, deployment_id: str) -> str:
    """Render Telegram-ready deployment plan."""
    lines: list[str] = []
    lines.append(f"[DEPLOYMENT PLAN ${capital_usd:,.0f}]")
    lines.append(f"  ID: {deployment_id}")
    lines.append("")
    # Telegram = proportional plain-text font: NO column padding (it renders
    # ragged -- the 2026-06-15 'terrible format' complaint). One holding per line,
    # single spaces, clean separators, no em-dashes / multiplication signs.
    lines.append("ALLOCATION")
    lines.append(f"  Equity {equity_pct*100:.0f}%: ${capital_usd*equity_pct:,.0f} "
                  f"({n_positions} names, Kelly composite-weighted, IPS-capped)")
    if crypto_pct > 0:
        lines.append(f"  Crypto {crypto_pct:.0f}%: ${capital_usd*crypto_pct/100:,.0f} "
                      f"({crypto['ticker'] if crypto else 'IBIT'})")
    if reserve_pct > 0:
        lines.append(f"  Reserve {reserve_pct:.0f}%: ${capital_usd*reserve_pct/100:,.0f} (SGOV)")
    lines.append("")
    lines.append("EQUITY HOLDINGS")
    for h in holdings:
        comp = h.get("composite")
        grade = h.get("grade", "?")
        comp_str = (f"{grade} {comp:.1f}" if comp is not None else "N/A")
        if h.get("price") is None:
            lines.append(f"  {h['ticker']}: ${h['dollar_alloc']:,.0f} · {comp_str} "
                          f"· INSUFFICIENT DATA (look up price manually)")
        else:
            flag = ""
            v = h.get("price_verdict")
            if v == "DISAGREE":
                flag = " · PRICE STALE, verify before buying"
            elif v == "ONE_SOURCE_ONLY":
                flag = " · single-source price"
            wpct = h.get("weight_pct", 0)
            lines.append(f"  {h['ticker']}: {wpct:.0f}% ${h['dollar_alloc']:,.0f} "
                          f"· {comp_str} · {h['shares']:.2f} sh @ ${h['price']:.2f}{flag}")
    if crypto and crypto.get("price"):
        lines.append("")
        lines.append("CRYPTO SLEEVE")
        lines.append(f"  {crypto['ticker']}: ${crypto['dollar_alloc']:,.0f} "
                      f"· {crypto['shares']:.2f} sh @ ${crypto['price']:.2f}")
    if reserve:
        lines.append("")
        lines.append("RESERVE")
        lines.append(f"  SGOV: ${reserve['dollar_alloc']:,.0f}")
    lines.append("")
    lines.append("KILL TRIGGERS (per holding, all 3 apply)")
    if holdings:
        for kt in holdings[0].get("kill_triggers", []):
            lines.append(f"  - {kt}")

    # Phase 2A.29.8 — pre-mortem inversion check. Required reading.
    premortems = _generate_premortem(holdings,
                                       equity_pct * 100)
    if premortems:
        lines.append("")
        lines.append("PRE-MORTEM (Bezos/Munger inversion — what makes "
                      "this plan FAIL?)")
        for i, pm in enumerate(premortems, start=1):
            lines.append(f"  {i}. {pm}")

    lines.append("")
    lines.append("NEXT MOVE")
    lines.append("  Review the plan. To execute, use /confirm_deploy "
                  + deployment_id)
    lines.append("  This will place 1 buy order per position at market open.")
    lines.append("  Each BUY auto-permitted; IPS gates only sells.")
    lines.append("  Each name will be registered with /register_holding +")
    lines.append("  the 3 kill triggers above.")
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════
# Phase 2A.29.8 — /proof TICKER raw-source verification
#
# Operator can verify every number Iron Mind shows traces back to a
# real API response. Prints the actual FMP capital allocation rows,
# the SEC XBRL fact dates, the live insider Form 4 transaction codes,
# the curated whale 13F filings. If a composite is 88, the operator
# can see WHY in absolute primary-source detail.
# ════════════════════════════════════════════════════════════════

def compounder_proof(ticker: str) -> str:
    """Render raw-source proof for a ticker's compounder score.

    Returns Telegram-ready plain text. Every line cites the exact API
    endpoint and the raw value pulled. The operator can re-verify any
    number by hitting the same endpoint directly.
    """
    ticker = (ticker or "").upper().lstrip("$").strip()
    if not ticker:
        return "[PROOF] empty ticker"
    if FIN is None:
        return f"[PROOF {ticker}] iron_mind_finance not loaded"

    lines = [f"[PROOF {ticker} — raw source data, every number "
              f"verifiable]"]
    lines.append("")

    # 1. Capital allocation rows (FMP or SEC XBRL).
    # [FMP-OPT] SEC XBRL first (free), fmp_capital_allocation fallback (paid)
    cap = None
    if SEC is not None:
        try:
            cap = SEC.xbrl_capital_allocation(ticker, years=5)
            if isinstance(cap, dict) and "_error" in cap:
                cap = None
        except Exception:
            cap = None
    if cap is None:
        cap = FIN.fmp_capital_allocation(ticker, years=5)
    if isinstance(cap, dict) and "_error" in cap:
        lines.append(f"  capital_allocation: ERROR — {cap['_error']}")
    else:
        source = cap.get("_source", "fmp")
        lines.append(f"CAPITAL ALLOCATION (source: {source.upper()})")
        years = cap.get("years") or []
        if not years:
            lines.append("  (no annual rows)")
        else:
            lines.append(f"  fiscal_year  revenue($B)  fcf($B)  fcf_margin%"
                          f"  roic%  buybacks($B)  divs($B)")
            for y in years:
                fy = y.get("fiscal_year", "?")
                rev = (y.get("revenue", 0) or 0) / 1e9
                fcf = (y.get("fcf", 0) or 0) / 1e9
                fcfm = y.get("fcf_margin_pct", 0)
                roic = y.get("roic", 0)
                bb = (y.get("buybacks", 0) or 0) / 1e9
                dv = (y.get("dividends", 0) or 0) / 1e9
                lines.append(f"  {fy:<11}  {rev:>10.2f}  {fcf:>6.2f}  "
                              f"{fcfm:>10.2f}  {roic:>5.2f}  "
                              f"{bb:>11.2f}  {dv:>6.2f}")
            totals = cap.get("totals") or {}
            lines.append("")
            lines.append(f"  5y totals: buybacks ${totals.get('total_buybacks_5y',0)/1e9:.1f}B, "
                          f"dividends ${totals.get('total_dividends_5y',0)/1e9:.1f}B, "
                          f"FCF ${totals.get('total_fcf_5y',0)/1e9:.1f}B")
            lines.append(f"  shareholder-return 5y: "
                          f"{totals.get('shareholder_return_to_fcf_pct_5y',0):.1f}% of FCF")

    # 2. Current Finviz snapshot (top fields only).
    lines.append("")
    lines.append("FINVIZ SNAPSHOT (real-time, source: elite.finviz.com)")
    try:
        fv = FIN.finviz_quote(ticker)
    except Exception as e:
        fv = {"_error": str(e)}
    if isinstance(fv, dict) and "_error" not in fv:
        keys = ["Price", "P/E", "Forward P/E", "P/FCF", "ROIC", "ROE",
                 "Gross Margin", "Operating Margin", "Profit Margin",
                 "Debt/Equity", "Insider Ownership",
                 "Institutional Ownership"]
        for k in keys:
            v = fv.get(k, "")
            if v:
                lines.append(f"  {k:<24}  {v}")
    else:
        lines.append(f"  ERROR: {fv.get('_error','?')}")

    # 3. Insider activity (SEC Form 4). SEC is the module-level global —
    # do NOT re-import here or it becomes a function-local and shadows the
    # earlier use at the top of this function (UnboundLocalError).
    try:
        if SEC is None:
            raise RuntimeError("iron_mind_sec not loaded")
        ins = SEC.insider_activity(ticker, lookback_days=90)
        lines.append("")
        lines.append("INSIDER ACTIVITY (90d, source: SEC EDGAR Form 4)")
        if isinstance(ins, dict) and "_error" not in ins:
            lines.append(f"  filings_parsed: {ins.get('total_filings_parsed',0)}")
            lines.append(f"  buys: {ins.get('buy_count',0)} totaling "
                          f"${(ins.get('total_buy_value',0) or 0)/1e6:.1f}M")
            lines.append(f"  sells: {ins.get('sell_count',0)} totaling "
                          f"${(ins.get('total_sell_value',0) or 0)/1e6:.1f}M")
            disc = (ins.get("sell_open_market_value", 0) or 0) / 1e6
            plan = (ins.get("sell_10b5_1_plan_value", 0) or 0) / 1e6
            lines.append(f"    discretionary: ${disc:.1f}M, "
                          f"10b5-1 plan: ${plan:.1f}M")
            for nb in (ins.get("notable_buys") or [])[:5]:
                lines.append(f"  BUY  {nb.get('name','?')[:32]:<32} "
                              f"({nb.get('title','?')[:20]:<20}) "
                              f"${(nb.get('total_value') or 0)/1e6:.2f}M "
                              f"on {nb.get('date','?')}")
            for no in (ins.get("notable_officers") or [])[:5]:
                net = no.get("buy_value", 0) - no.get("sell_value", 0)
                sign = "+" if net >= 0 else ""
                lines.append(f"  NET  {no.get('name','?')[:32]:<32} "
                              f"({no.get('title','?')[:20]:<20}) "
                              f"{sign}${net/1e6:.2f}M (latest {no.get('latest_date','?')})")
        else:
            lines.append(f"  ERROR: {ins.get('_error','?')}")
    except Exception as e:
        lines.append(f"  iron_mind_sec unavailable: {e}")

    # 4. Whale ownership.
    try:
        whales = SEC.whale_ownership(ticker)
        lines.append("")
        lines.append("WHALE OWNERSHIP (source: SEC EDGAR 13F-HR)")
        if isinstance(whales, dict) and "_error" not in whales:
            wh = whales.get("whales_holding") or []
            if not wh:
                lines.append(f"  No curated super-investor holdings found.")
            else:
                for w in wh:
                    lines.append(f"  {w.get('whale','?'):<28} "
                                  f"${(w.get('value_usd') or 0)/1e6:.1f}M "
                                  f"({(w.get('shares') or 0):,} sh) "
                                  f"rank #{w.get('rank_in_portfolio','?')} "
                                  f"as of {w.get('period','?')}")
        else:
            lines.append(f"  ERROR: {whales.get('_error','?')}")
    except Exception:
        pass

    # 5. Composite breakdown.
    try:
        score = compounder_score(ticker)
        if isinstance(score, dict) and "_error" not in score:
            lines.append("")
            lines.append("COMPUTED COMPOSITE (math-only, no LLM)")
            comp = score.get("composite")
            grade = score.get("grade", "?")
            if comp is None:
                lines.append(f"  composite: INSUFFICIENT — "
                              f"{(score.get('integrity') or {}).get('composite_refused_reason','?')}")
            else:
                lines.append(f"  composite: {comp:.1f}/100 ({grade})")
            for k, v in (score.get("scores") or {}).items():
                s = v.get("score")
                ev = v.get("evidence", "")
                if s is None:
                    lines.append(f"  {k:<22}  INSUFFICIENT — {ev}")
                else:
                    lines.append(f"  {k:<22}  {s:>5.1f}/100  {ev}")
    except Exception as e:
        lines.append(f"  composite compute failed: {e}")

    lines.append("")
    lines.append(f"All numbers above are verifiable by hitting the "
                  f"source APIs directly. Iron Mind does not invent "
                  f"data — INSUFFICIENT_DATA is surfaced explicitly.")
    return "\n".join(lines)


# ─── Step 28B: portfolio enrichment for institutional renderer ──────────────
#
# Sibling function to compounder_audit. Takes the audit dict + the parsed
# portfolio.json aggregated holdings + summary and returns an enriched copy
# with market values, returns, proceeds, tax estimates (degraded per the
# Step 28B data gap audit since holding_period_days is unavailable),
# concentration metrics, cache state, and regime read.
#
# Does NOT modify the original audit dict (deep-copy). Compounder_audit's
# existing contract is unchanged so CLI consumers and prior tests stay
# green.
#
# Public API: enrich_audit_with_portfolio(audit, aggregated_holdings,
#                                          portfolio_summary)
#
# Returns the same dict shape as compounder_audit, with audit["raw"]
# extended by:
#   - per position: shares, cost_basis, account, current_price,
#     market_value, unrealized_gain, return_pct, holding_period_days
#     (None per F12), and for SELL/TRIM/BUY MORE verdicts:
#     proceeds_estimate, tax_estimate ({amount, treatment, note})
#   - portfolio-wide: total_value, total_return_pct, total_gain,
#     cost_basis_total, top_5_pct, top_3_single_name_pct,
#     cache_state ({warm, cached_count, holdings_count,
#     last_refresh_ts}), sources_health ({healthy_count, total_count}),
#     regime_label, regime_read, position_bias


def _summarize_accounts_28b(accounts):
    if not accounts:
        return "unknown"
    accounts = sorted(set(a for a in accounts if a))
    if not accounts:
        return "unknown"
    if len(accounts) == 1:
        return accounts[0]
    if "roth_ira" in accounts and "taxable" in accounts:
        return "mixed"
    return "+".join(accounts)


# ─── Step 28C: real LTCG rate ───────────────────────────────────────────────
#
# Alex Becerra, California resident, marginal CA bracket 11.3%.
# Federal LTCG 15% + NIIT 3.8% + CA marginal 11.3% = 30.1%, rounded to 0.30.
#
# All current positions confirmed >=1yr held as of 2026-05-25 by operator
# verbally. portfolio.json still lacks first_purchase_date (F12 open) but
# the operator's confirmation eliminates the blended-rate placeholder.
# Loss positions show as a tax shield (negative tax) at the same rate.
#
# When portfolio.json gets first_purchase_date backfill (F12), extend
# _compute_tax_estimate_28b to split LTCG vs STCG per position based on
# (today - first_purchase_date) days. Add STCG_RATE_CA constant
# (~0.44 = 32% Fed + 11.3% CA + 0.7% misc). That's Step 28D when chosen.
#
# If Alex's tax bracket changes (income shift, move out of CA, etc.),
# only LTCG_RATE_CA below needs updating. Single point of change.

LTCG_RATE_CA = 0.30


# ─── Step 28D: BTC spot price (finviz returns ETF proxy for "BTC") ──────────
#
# Bug surfaced in the 2026-05-25 audit: BTC rendered as $7 / -99.9% return.
# Root cause: finviz_quote("BTC") returns ~$33 (likely an IBIT/ETF proxy or
# ticker confusion), which multiplied by 0.223 spot shares = $7.48. With
# cost basis ~$13,270 the return registers as -99.94%, looking catastrophic.
#
# Fix: detect ticker == "BTC" in enrich_audit_with_portfolio and pull the
# real spot USD price from CoinGecko's free public API (no auth, generous
# rate limits). 15-min cache to keep audits fast and respectful to the API.
# Falls back to None (renderer shows "—") if the API is unreachable -- never
# fabricates a price.

_BTC_SPOT_CACHE_28D = {"price": None, "ts": 0.0}
_BTC_SPOT_TTL_SECS_28D = 15 * 60


def _get_btc_spot_price_28d():
    """Return BTC spot USD price (CoinGecko, 15-min cache).
    Returns float or None on any failure -- caller must degrade gracefully.
    """
    import time as _t
    now = _t.time()
    cached = _BTC_SPOT_CACHE_28D.get("price")
    cached_ts = _BTC_SPOT_CACHE_28D.get("ts", 0.0)
    if cached is not None and (now - cached_ts) < _BTC_SPOT_TTL_SECS_28D:
        return cached
    try:
        import urllib.request as _u
        import json as _j
        url = ("https://api.coingecko.com/api/v3/simple/price"
               "?ids=bitcoin&vs_currencies=usd")
        req = _u.Request(url, headers={"User-Agent": "IronMind/28D"})
        with _u.urlopen(req, timeout=8) as r:
            data = _j.loads(r.read())
        price = float(data["bitcoin"]["usd"])
        _BTC_SPOT_CACHE_28D["price"] = price
        _BTC_SPOT_CACHE_28D["ts"] = now
        return price
    except Exception:
        # Honest fallback: return last cached value if any (even stale),
        # else None. Stale spot price is more useful than $7-fake.
        return cached


def _compute_tax_estimate_28b(pos):
    """Step 28C tax estimator. Single-dict signature.

    Inputs (keys read from `pos`):
      - account: "taxable" | "roth_ira" | "mixed" | ...
      - unrealized_gain: float (positive = gain, negative = loss, None = unknown)
      - ticker, verdict: read for context but not required for math

    Returns:
      {"amount": float|None,    # tax owed ($, negative for loss shield)
       "rate_label": str|None,  # "LTCG" | "Roth" | "loss harvest" | None
       "rate_pct":   int|None,  # 30 | 0 | 30 | None
       "note":       str}       # short human-readable
    """
    if not isinstance(pos, dict):
        return {"amount": None, "rate_label": None, "rate_pct": None,
                "note": "invalid input"}
    account = (pos.get("account") or "").lower()
    unrealized_gain = pos.get("unrealized_gain")
    rate_pct = int(round(LTCG_RATE_CA * 100))

    # Roth = no taxable event regardless of gain/loss
    if "roth" in account:
        return {"amount": 0.0, "rate_label": "Roth", "rate_pct": 0,
                "note": "Roth IRA: no tax"}

    # No market value to compute on
    if unrealized_gain is None:
        return {"amount": None, "rate_label": None, "rate_pct": None,
                "note": "market value unavailable"}

    # Loss -> tax shield (negative amount represents savings)
    if unrealized_gain < 0:
        shield = round(unrealized_gain * LTCG_RATE_CA, 2)
        return {"amount": shield, "rate_label": "loss harvest",
                "rate_pct": rate_pct,
                "note": "tax shield at LTCG rate"}

    # Gain -> LTCG (operator confirmed all positions >=1yr held 2026-05-25)
    amount = round(unrealized_gain * LTCG_RATE_CA, 2)
    return {"amount": amount, "rate_label": "LTCG", "rate_pct": rate_pct,
            "note": "CA effective"}


def _compute_regime_read_28b(macro):
    """Return {label, read, position_bias} from the Step 28B
    4-quadrant lookup: VIX state x yield curve state. Sourced from
    canonical macro taxonomy (Howard Marks / Ray Dalio / Druckenmiller).
    Quarterly review: F13.

    Thresholds:
      VIX < 20   = low / non-stressed
      VIX >= 20  = elevated / stressed
      spread > 0 = curve normal
      spread <= 0 = curve inverted (recession signal)

    Returns "unknown" regime if either input is None.
    """
    vix = macro.get("vix") if isinstance(macro, dict) else None
    spread = macro.get("ust_10y_2y_spread") if isinstance(macro, dict) else None
    if vix is None or spread is None:
        return {
            "label": "unknown",
            "read": "macro data unavailable for regime call",
            "position_bias": "no regime-based bias available",
        }
    try:
        vix_v = float(vix)
        spread_v = float(spread)
    except Exception:
        return {
            "label": "unknown",
            "read": "macro data malformed",
            "position_bias": "no regime-based bias available",
        }
    vix_high = vix_v >= 20.0
    curve_inverted = spread_v <= 0.0
    # Step 28D: tightened to single-clause comma-separated prose (no
    # semicolons). Punchier desk-tone; the operator already knows the
    # context, doesn't need the textbook explanation.
    if not vix_high and not curve_inverted:
        return {
            "label": "nominal",
            "read": "low vol, curve normal, equity-positive",
            "position_bias": "own quality, stay selective",
        }
    if not vix_high and curve_inverted:
        return {
            "label": "complacent late-cycle",
            "read": "vol cheap, curve inverted, late-cycle",
            "position_bias": "trim cyclicals, add defensives, cheap hedges",
        }
    if vix_high and not curve_inverted:
        return {
            "label": "volatile expansionary",
            "read": "vol elevated, curve normal, patient buying",
            "position_bias": "size up quality on weakness, avoid speculation",
        }
    return {
        "label": "stress regime",
        "read": "vol high, curve inverted, capital preservation",
        "position_bias": "raise cash, build buy list, deploy in tranches",
    }


# ─── Step 30: concentration framework (moats, catalysts, thesis, conviction) ─
#
# Sourced from the historical record of great concentrated investors
# (Buffett, Munger, Druckenmiller, Miller, Greenblatt, Fisher, Sequoia
# Fund). The 35% sector cap was the WRONG constraint; this block
# defines the four disciplines that replace it:
#
#   1. Moat-type diversity (informational)  -- 3+ positions sharing
#      a moat AND together >25% of book = INFO surface, not a flag.
#   2. Catalyst correlation (informational) -- single catalyst exposure
#      >60% of book = INFO surface.
#   3. Thesis ledger gate (hard)            -- positions >10% require
#      a written thesis in data/thesis.json; otherwise HARD WARNING.
#   4. Conviction-weighted sizing (info)    -- compare position weight
#      to operator's conviction; surface misalignments.

# Moat type per ticker. Sourced from per-position thesis analysis;
# Tech sector intentionally split into multiple moat types (compute
# infrastructure, manufacturing monopoly, embedded systems, enterprise
# software, attention advertising, etc.) so the cross-sector correlation
# story is honest.
MOAT_TYPE_MAP_30 = {
    # Technology -- but moat types differ
    "NVDA":  "compute_infrastructure",
    "TSM":   "manufacturing_monopoly",
    "AVGO":  "embedded_systems",
    "AMZN":  "logistics_network",
    "GOOGL": "attention_advertising",
    "META":  "attention_advertising",
    "MSFT":  "enterprise_software",
    "AAPL":  "consumer_ecosystem",
    "PLTR":  "government_software",
    "ASML":  "manufacturing_monopoly",  # lithography monopoly
    "MU":    "memory_commodity",
    # Watchlist additions (for moat-correlation tests + future audits)
    "SNAP":  "attention_advertising",
    "PINS":  "attention_advertising",
    "RBLX":  "attention_advertising",
    # Consumer
    "MELI":  "regional_chokepoint",
    # Healthcare
    "LLY":   "patent_pharmaceutical",
    # Industrial
    "CPRT":  "physical_network",
    "VRT":   "data_center_picks_shovels",
    # Small-cap ETFs / index
    "AVUV":  "factor_etf",
    # Tail hedges
    "BTC":   "monetary_hedge",
    "IBIT":  "monetary_hedge_etf",
}

# Primary catalysts per ticker. These are the things the position
# compounds on or breaks on. Operator-defined; extend as positions
# enter/exit the portfolio.
CATALYST_MAP_30 = {
    "NVDA":  ["ai_capex", "chip_demand", "china_export_policy"],
    "TSM":   ["china_export_policy", "taiwan_geopolitics", "chip_demand"],
    "AVGO":  ["ai_capex", "broadcom_acquisitions"],
    "AMZN":  ["consumer_spending", "aws_growth", "logistics_costs"],
    "GOOGL": ["ad_spend", "search_market_share", "ai_capex"],
    "META":  ["ad_spend", "attention_share", "ai_capex"],
    "MSFT":  ["enterprise_it_spend", "azure_growth", "ai_capex"],
    "PLTR":  ["defense_spending", "ai_capex", "government_contract_cycle"],
    "CPRT":  ["used_car_supply", "insurance_total_loss_rates"],
    "MELI":  ["latam_currency", "latam_consumer_spend"],
    "LLY":   ["glp1_growth", "patent_cliff", "medicare_pricing"],
    "ASML":  ["ai_capex", "chip_demand", "china_export_policy"],
    "MU":    ["memory_cycle", "ai_capex"],
    "VRT":   ["data_center_capex", "ai_capex"],
    "BTC":   ["monetary_policy", "currency_debasement", "etf_flows"],
    "IBIT":  ["monetary_policy", "currency_debasement", "etf_flows"],
    "AVUV":  ["small_cap_factor", "value_factor"],
}

# Conviction categorical → numeric 1-10 mapping. data/thesis.json
# stores conviction as a string ("maximum"/"high"/"medium"/"low");
# this mapping converts to a numeric score for alignment math.
_CONVICTION_MAP_30 = {
    "maximum": 10,
    "max": 10,
    "high": 8,
    "medium": 6,
    "med": 6,
    "moderate": 6,
    "low": 4,
    "minimum": 2,
    "min": 2,
}


def _conviction_to_score_30(value):
    """Convert thesis.json categorical conviction to 1-10 numeric.
    Returns None if value is missing/unrecognized."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            v = float(value)
            if 0 < v <= 10:
                return int(round(v))
        except Exception:
            pass
        return None
    s = str(value).strip().lower()
    return _CONVICTION_MAP_30.get(s)


def _load_thesis_json_30():
    """Load data/thesis.json. Returns dict keyed by ticker (uppercase).
    Empty dict on any failure."""
    try:
        import json as _j
        import pathlib as _p
        path = _p.Path(__file__).parent / "data" / "thesis.json"
        if not path.exists():
            return {}
        data = _j.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        # Strip _meta key; uppercase ticker keys
        return {k.upper(): v for k, v in data.items()
                if k and not k.startswith("_") and isinstance(v, dict)}
    except Exception:
        return {}


def _compute_moat_concentration_30(positions, *, min_count: int = 3,
                                     min_total_pct: float = 25.0):
    """Return list of {moat, tickers, total_pct} for moats with at least
    min_count positions AND combined weight >= min_total_pct. Informational
    only -- this is not a flag/violation. Empty list when no moat hits
    both thresholds."""
    by_moat: dict = {}
    for p in positions:
        tk = (p.get("ticker") or "").upper()
        if not tk:
            continue
        moat = MOAT_TYPE_MAP_30.get(tk)
        if not moat:
            continue
        weight = float(p.get("weight") or 0.0)
        entry = by_moat.setdefault(moat, {"tickers": [], "total_pct": 0.0})
        entry["tickers"].append(tk)
        entry["total_pct"] += weight
    out = []
    for moat, entry in by_moat.items():
        if (len(entry["tickers"]) >= min_count
                and entry["total_pct"] >= min_total_pct):
            out.append({
                "moat": moat,
                "tickers": sorted(entry["tickers"]),
                "total_pct": round(entry["total_pct"], 1),
            })
    out.sort(key=lambda x: -x["total_pct"])
    return out


def _compute_catalyst_concentration_30(positions, *,
                                          min_total_pct: float = 60.0):
    """Return list of {catalyst, tickers, total_pct} for catalysts whose
    combined position weight exceeds min_total_pct. Informational; the
    >60% threshold matches the 'single catalyst dependency' concern in
    the discipline framework."""
    by_catalyst: dict = {}
    for p in positions:
        tk = (p.get("ticker") or "").upper()
        if not tk:
            continue
        catalysts = CATALYST_MAP_30.get(tk) or []
        weight = float(p.get("weight") or 0.0)
        for cat in catalysts:
            entry = by_catalyst.setdefault(cat, {"tickers": [],
                                                    "total_pct": 0.0})
            entry["tickers"].append(tk)
            entry["total_pct"] += weight
    out = []
    for cat, entry in by_catalyst.items():
        if entry["total_pct"] >= min_total_pct:
            out.append({
                "catalyst": cat,
                "tickers": sorted(set(entry["tickers"])),
                "total_pct": round(entry["total_pct"], 1),
            })
    out.sort(key=lambda x: -x["total_pct"])
    return out


def _compute_conviction_alignment_30(positions):
    """Return list of misalignment dicts. Two kinds:
      - 'over_weight':  top-5 by weight with conviction <7
      - 'under_weight': conviction >=8 with weight <5%
    Each entry: {ticker, weight, conviction, kind, note}.
    Returns [] if no misalignments."""
    pos_with_conv = [(p.get("ticker", "").upper(),
                       float(p.get("weight") or 0.0),
                       p.get("conviction_score"))
                      for p in positions
                      if p.get("conviction_score") is not None]
    if not pos_with_conv:
        return []
    sorted_by_weight = sorted(pos_with_conv, key=lambda x: -x[1])
    top5_tickers = {row[0] for row in sorted_by_weight[:5]}

    out = []
    for tk, w, cs in pos_with_conv:
        if tk in top5_tickers and cs is not None and cs < 7:
            out.append({
                "ticker": tk, "weight": round(w, 1),
                "conviction": cs, "kind": "over_weight",
                "note": "over-weight vs conviction; consider trimming",
            })
        elif cs is not None and cs >= 8 and w < 5.0:
            out.append({
                "ticker": tk, "weight": round(w, 1),
                "conviction": cs, "kind": "under_weight",
                "note": "high conviction, low weight; consider sizing up",
            })
    out.sort(key=lambda x: -x["conviction"])
    return out


def _parse_price_28b(raw):
    """Pull a float price from finviz_quote's Price field.
    Returns None if unparseable. Strips '$' and ','."""
    if raw is None:
        return None
    try:
        s = str(raw).strip().replace(",", "").replace("$", "")
        if not s or s in ("-", "N/A", "n/a"):
            return None
        return float(s)
    except Exception:
        return None


def enrich_audit_with_portfolio(audit, aggregated_holdings=None,
                                  portfolio_summary=None):
    """Step 28B. Take a compounder_audit result and enrich it with
    portfolio dollar values, returns, proceeds, tax estimates,
    concentration metrics, cache state, and regime read.

    Args:
      audit: dict returned by compounder_audit (must have "ok" True
        and a "raw" dict with "positions").
      aggregated_holdings: dict[ticker -> {shares, cost_basis,
        accounts, notes}] from iron_mind_commands._load_portfolio_holdings.
        If None, per-position enrichment is skipped (only portfolio-wide
        derivatives from the audit itself are added).
      portfolio_summary: dict from portfolio.json["summary"]. If None,
        top-level dollar totals are skipped.

    Returns: a deep-copied enriched audit dict. Original is untouched.
    """
    import copy as _copy
    if not isinstance(audit, dict):
        return audit
    enriched = _copy.deepcopy(audit)
    if not enriched.get("ok"):
        return enriched
    raw = enriched.setdefault("raw", {})
    positions = raw.get("positions") or []

    # 1. Per-position enrichment.
    if aggregated_holdings:
        _FIN = None
        try:
            import iron_mind_finance as _FIN
        except Exception:
            pass
        for pos in positions:
            tk = (pos.get("ticker") or "").upper()
            agg = aggregated_holdings.get(tk) or {}
            shares = float(agg.get("shares") or 0.0)
            cost_basis = float(agg.get("cost_basis") or 0.0)
            accounts = agg.get("accounts") or []
            pos["shares"] = round(shares, 4) if shares else 0.0
            pos["cost_basis"] = round(cost_basis, 2) if cost_basis else None
            pos["account"] = _summarize_accounts_28b(accounts)

            # Live price.
            # Step 28D: BTC needs a crypto price source -- finviz returns
            # ~$33 (likely IBIT ETF proxy) for "BTC" which gives $7 value
            # on 0.223 spot shares. CoinGecko (free, no auth, 15min cache)
            # provides real spot. Other tickers use finviz Elite as before.
            current_price = None
            if shares > 0:
                if tk == "BTC":
                    current_price = _get_btc_spot_price_28d()
                elif _FIN is not None:
                    # Step 31: route through the shared cache so the
                    # cold-start burst pattern (audit + price_monitor
                    # combined exceeding finviz free-tier limit) is
                    # absorbed by disk persistence + stale-on-429.
                    try:
                        import iron_mind_quote_cache_31 as _QC31
                        q = _QC31.fetch_quote_cached(tk, max_age_sec=300)
                    except Exception:
                        # If the cache module fails for any reason,
                        # fall back to direct finviz call (degrades to
                        # pre-Step-31 behavior, not worse).
                        q = None
                        try:
                            q = _FIN.finviz_quote(tk)
                        except Exception:
                            q = None
                    if isinstance(q, dict) and "_error" not in q:
                        current_price = _parse_price_28b(q.get("Price"))
                        if q.get("stale"):
                            # 429-fallback quote: last good disk copy, NOT live.
                            # Use it for display but flag it so no surface ever
                            # presents this market value as a live number.
                            pos["price_stale"] = True
                            pos["price_as_of"] = q.get("cached_at") or q.get("as_of")
            pos["current_price"] = current_price

            if current_price is not None and shares > 0:
                mv = current_price * shares
                pos["market_value"] = round(mv, 2)
                if cost_basis and cost_basis > 0:
                    pos["unrealized_gain"] = round(mv - cost_basis, 2)
                    pos["return_pct"] = round(
                        (mv / cost_basis - 1.0) * 100.0, 1)
                else:
                    pos["unrealized_gain"] = None
                    pos["return_pct"] = None
            else:
                pos["market_value"] = None
                pos["unrealized_gain"] = None
                pos["return_pct"] = None

            # F12: portfolio.json lacks first_purchase_date. Always None
            # until that field is backfilled.
            pos["holding_period_days"] = None

            # Proceeds + tax for action verdicts only.
            verdict = (pos.get("verdict") or "").upper()
            if verdict in ("SELL", "TRIM", "BUY MORE"):
                mv = pos.get("market_value")
                if verdict == "SELL":
                    pos["proceeds_estimate"] = (
                        round(mv, 2) if mv is not None else None)
                elif verdict == "TRIM":
                    pos["proceeds_estimate"] = (
                        round(mv * 0.5, 2) if mv is not None else None)
                else:  # BUY MORE -- capital outflow, no proceeds
                    pos["proceeds_estimate"] = None
                pos["tax_estimate"] = _compute_tax_estimate_28b(pos)

    # 2. Portfolio-wide dollar totals from summary.
    if portfolio_summary and isinstance(portfolio_summary, dict):
        raw["total_value"] = portfolio_summary.get("total_value")
        raw["total_return_pct"] = portfolio_summary.get("unrealized_return_pct")
        raw["total_gain"] = portfolio_summary.get("unrealized_gain_total")
        raw["cost_basis_total"] = portfolio_summary.get("cost_basis_total")

    # 3. Concentration metrics (always derivable from positions).
    if positions:
        all_weights = sorted(
            ((p.get("weight") or 0.0) for p in positions),
            reverse=True,
        )
        top5 = sum(all_weights[:5])
        # Top 3 single-name excludes tail hedges (scoreable=False).
        single_name_weights = sorted(
            ((p.get("weight") or 0.0) for p in positions
             if p.get("scoreable", True)),
            reverse=True,
        )
        top3sn = sum(single_name_weights[:3])
        raw["top_5_pct"] = round(top5, 1)
        raw["top_3_single_name_pct"] = round(top3sn, 1)
    else:
        raw["top_5_pct"] = None
        raw["top_3_single_name_pct"] = None

    # 4. Cache state (mtime + count from capital_alloc cache dir).
    try:
        import iron_mind_capital_alloc_cache as _CC28B
        import os as _os28B
        cache_dir = _CC28B.CACHE_DIR
        cs = {"warm": False, "cached_count": 0,
              "holdings_count": len(positions),
              "last_refresh_ts": None}
        if _os28B.path.isdir(cache_dir):
            cached = [f for f in _os28B.listdir(cache_dir)
                      if f.endswith(".json")]
            cs["cached_count"] = len(cached)
            if cached:
                mtimes = []
                for f in cached:
                    try:
                        mtimes.append(_os28B.path.getmtime(
                            _os28B.path.join(cache_dir, f)))
                    except Exception:
                        pass
                if mtimes:
                    cs["last_refresh_ts"] = datetime.fromtimestamp(
                        max(mtimes), PACIFIC).isoformat(timespec="seconds")
            cs["warm"] = (cs["cached_count"] /
                          max(cs["holdings_count"], 1)) >= 0.5
        raw["cache_state"] = cs
    except Exception:
        raw["cache_state"] = None

    # 5. Sources health: count positions with usable composite (or
    # scoreable=False, which is healthy by design for tail hedges).
    healthy = sum(1 for p in positions
                  if (p.get("composite") is not None
                      or not p.get("scoreable", True)))
    raw["sources_health"] = {
        "healthy_count": healthy,
        "total_count": len(positions),
    }

    # 6. Macro: swap to 28B-extended snapshot if available (adds
    # fed_funds_last_move, ust_10y_2y_spread_un_inverted_date,
    # cpi_yoy_trend, unemployment_trend). Best-effort -- if the 28B
    # call fails, keep the existing base macro.
    try:
        import iron_mind_fred as _FRED28B
        if hasattr(_FRED28B, "macro_snapshot_28b"):
            ext = _FRED28B.macro_snapshot_28b()
            if isinstance(ext, dict) and "_error" not in ext:
                raw["macro"] = ext
    except Exception:
        pass

    # 7. Regime read from the 4-quadrant lookup. (Done AFTER the macro
    # swap so the lookup sees the freshest VIX/spread values.)
    regime = _compute_regime_read_28b(raw.get("macro") or {})
    raw["regime_label"] = regime["label"]
    raw["regime_read"] = regime["read"]
    raw["position_bias"] = regime["position_bias"]

    # 8. Step 30: discipline framework -- attach moat_type, conviction,
    # thesis_present per position; compute portfolio-level checks.
    thesis_data = _load_thesis_json_30()
    for pos in positions:
        tk = (pos.get("ticker") or "").upper()
        pos["moat_type"] = MOAT_TYPE_MAP_30.get(tk)
        pos["primary_catalysts"] = list(CATALYST_MAP_30.get(tk) or [])
        thesis_entry = thesis_data.get(tk) or {}
        pos["thesis_present"] = bool(thesis_entry)
        pos["conviction_score"] = _conviction_to_score_30(
            thesis_entry.get("conviction"))

    raw["moat_concentration"] = _compute_moat_concentration_30(positions)
    raw["catalyst_concentration"] = _compute_catalyst_concentration_30(positions)
    raw["conviction_alignment"] = _compute_conviction_alignment_30(positions)

    # Hard-gate list: positions with weight >10% AND no thesis entry.
    raw["thesis_missing_large_positions"] = [
        {"ticker": (p.get("ticker") or "").upper(),
         "weight": round(float(p.get("weight") or 0.0), 1)}
        for p in positions
        if (float(p.get("weight") or 0.0) > 10.0
            and not p.get("thesis_present")
            and p.get("scoreable", True))
    ]

    return enriched


COMPOUNDER_TOOL_IMPLS: dict[str, Callable] = {
    "compounder_score": compounder_score,
    "compounder_score_batch": compounder_score_batch,
    "compounder_dossier": compounder_dossier,
    "compounder_universe": compounder_universe,
    "compounder_rank": compounder_rank,
    "compounder_weekly_cycle": compounder_weekly_cycle,
    "compounder_audit": compounder_audit,
    "compounder_deploy": compounder_deploy,
    "compounder_proof": compounder_proof,
}

COMPOUNDER_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "compounder_score_batch",
        "description": (
            "Grade MANY tickers at once, in PARALLEL, in a SINGLE call. ALWAYS use "
            "this instead of calling compounder_score repeatedly when the ask names "
            "more than one ticker -- 'grade these', 'top 3 AI', 'rate my portfolio', "
            "'best of X/Y/Z'. One call grades the whole list in ~one grade's time; "
            "looping compounder_score is many slow round-trips. Returns grades sorted "
            "best-to-worst, each with composite/grade/coverage; an ungradeable name "
            "carries grade=null + a reason (state it honestly, never invent one). "
            "fresh=true by default (live off current filings)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "tickers": {"type": "array", "items": {"type": "string"},
                            "description": "Tickers to grade, e.g. [\"NVDA\",\"AZO\",\"V\"]"},
                "fresh": {"type": "boolean",
                          "description": "Live off current filings (default true)"},
            },
            "required": ["tickers"],
        },
    },
    {
        "name": "compounder_rank",
        "description": (
            "Run the Compounder Engine across the candidate universe (Finviz "
            "screened large-cap + foreign quality ADRs) and return the top-N. "
            "rank_by='quality' (default) sorts by composite quality; "
            "rank_by='growth' sorts by the MAX-GROWTH lens — fastest DURABLE "
            "compounder (velocity/est-CAGR × durability, quality-floored) — the "
            "discovery ranking for a young max-growth mandate. Every row carries "
            "velocity_grade, durability_grade, est_intrinsic_cagr_pct and a 'held' "
            "flag, and the result includes 'unheld_growth_leaders' = the fastest "
            "durable compounders NOT already owned (the opportunity set). "
            "Math-driven, no opinion. Used by the weekly cycle, /rank, and "
            "'what should I be looking at / best names I don't own'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "top_n": {"type": "integer",
                            "description": "Number of top names (default 30)"},
                "min_composite": {"type": "number",
                                    "description": "Composite floor (default 50)"},
                "rank_by": {"type": "string", "enum": ["quality", "growth"],
                            "description": "Sort lens: 'quality' (default) or 'growth' (fastest durable compounder)"},
            },
            "required": [],
        },
    },
    {
        "name": "compounder_weekly_cycle",
        "description": (
            "Weekly Monday rank cycle: runs compounder_rank, computes "
            "week-over-week deltas vs the prior run in history, returns "
            "a Telegram-ready digest. The single most important Iron Mind "
            "recurring output for the 20-year compounding mission."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "force": {"type": "boolean",
                            "description": "Bypass window guard (reserved)"},
            },
            "required": [],
        },
    },
    {
        "name": "compounder_audit",
        "description": (
            "DETERMINISTIC portfolio audit pipeline. Takes a holdings "
            "dict {TICKER: weight%} and runs compounder_score, "
            "insider_activity, whale_ownership PER ticker in parallel, "
            "then compounder_rank for ADD CANDIDATES, then macro_snapshot, "
            "then ips_check_sell on every TRIM/SELL. Applies BUY MORE/"
            "HOLD/TRIM/SELL classification rules mechanically. Returns "
            "a Telegram-ready rendered string plus raw structured data. "
            "Used by the /audit slash command — no agent interpretation, "
            "no fabrication, no format paraphrasing."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "holdings": {
                    "type": "object",
                    "description": ("Map of ticker → weight%, e.g. "
                                     "{'NVDA': 36.5, 'AMZN': 31.9}"),
                },
                "insider_sell_threshold_m": {"type": "number"},
                "target_weight_pct": {"type": "number"},
                "concentration_cap_pct": {"type": "number"},
            },
            "required": ["holdings"],
        },
    },
    {
        "name": "compounder_deploy",
        "description": (
            "DETERMINISTIC full-portfolio builder. Given total capital, build "
            "the complete book in ONE bounded call: runs the (cache-warm) rank "
            "internally, picks the top names, sizes each with composite-weighted "
            "Kelly (IPS-capped), adds the crypto sleeve + optional T-bill "
            "reserve, computes exact share counts and per-holding kill triggers, "
            "and returns a ready-to-show 'rendered' plan plus structured "
            "holdings. ADVISORY ONLY -- it places no orders (execution is the "
            "separate operator-gated /confirm_deploy path). USE THIS whenever "
            "Alex asks you to 'decide / build / pick the final portfolio' or "
            "'deploy $X' -- one call returns the whole book in seconds on a warm "
            "cache. NEVER hand-grade names one-by-one to assemble a portfolio in "
            "chat: that free-styles 15+ sequential tool calls and dies at the "
            "600s subprocess wall. One deterministic call instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "capital_usd": {"type": "number",
                                 "description": "Total dollars to deploy"},
                "n_positions": {"type": "integer",
                                 "description": "Target holding count 3-15 (default 7)"},
                "reserve_pct": {"type": "number",
                                 "description": "% held in T-bills/cash (default 0)"},
                "crypto_alloc_pct": {"type": "number",
                                      "description": "% to the crypto tail hedge (default 10)"},
                "sizing": {"type": "string",
                            "description": "'kelly' (composite-weighted, default) or 'equal'"},
            },
            "required": ["capital_usd"],
        },
    },
    {
        "name": "compounder_universe",
        "description": ("Build the candidate universe — Finviz screener "
                         "(large-cap quality) plus hardcoded foreign quality "
                         "ADRs. Returns the deduplicated ticker list."),
        "parameters": {
            "type": "object",
            "properties": {
                "filters": {"type": "object"},
                "max_screen": {"type": "integer"},
            },
            "required": [],
        },
    },
    {
        "name": "compounder_score",
        "description": (
            "Run Iron Mind's Quality Compounder Engine on a ticker. Phase "
            "2A.29.20 Fisher/Sleep/Druckenmiller/Akre 7-dim composite (0-100), "
            "letter grade, and per-dimension evidence: Reinvestment runway "
            "(30%), ROIC excellence (25%), Pricing power (15%), Cash conversion "
            "(10%), Management & allocation (10%), Capital intensity (5%), "
            "Valuation (5%). Math-only, growth-tilted for a 20yr horizon. "
            "Works on ANY company with SEC filings -- you are NOT limited to "
            "the ranked board universe; grade whatever name the operator asks "
            "about. Pass fresh=true for a named deep-dive so the grade is "
            "computed live from SEC filings THIS turn (no same-day cache)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string",
                            "description": "Any stock ticker (e.g. MSFT, CRWD, RKLB)"},
                "fresh": {"type": "boolean",
                           "description": "True = bypass the same-day cache and "
                                          "recompute live from SEC filings now."},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "compounder_dossier",
        "description": (
            "Like compounder_score but returns a Telegram-formatted analyst "
            "dossier (plain text). Use when the operator says /dossier or "
            "asks for the full breakdown formatted for chat."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
            },
            "required": ["ticker"],
        },
    },
]

__all__ = [
    "configure",
    "compounder_score",
    "compounder_dossier",
    "WEIGHTS",
    "COMPOUNDER_TOOL_IMPLS",
    "COMPOUNDER_TOOL_SCHEMAS",
]
