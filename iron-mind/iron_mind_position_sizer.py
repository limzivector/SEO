"""
iron_mind_position_sizer.py — ADVISORY position-sizing guidance

Druckenmiller: "It's not whether you're right or wrong, it's how much you make when
right and how much you lose when wrong." A pig can be right on direction and still
leave the compounding on the table by sizing wrong. This synthesizes the four signals
that should drive size into ONE suggested range:

  1. GRADE      — quality/conviction (compounder composite -> base size tier)
  2. CALIBRATION— does the letter actually predict? (grade-tracker alpha verdict
                  scales the base up or down)
  3. CONCENTRATION — is the name's correlated cluster already dominant? (the X-ray;
                  adding concentrates the bet further -- surfaced, not forced)
  4. CURRENT    — what you already hold (household weight) -> the ADD delta

ADVISORY ONLY. Per the household doctrine this is CONTEXT, not a restriction: it
returns a suggested range + reasoning and says "your call, pig." It changes no trade
authority and never places an order. The 60% single-name ceiling it cites is the
trader's hard survival code-lock (PER_NAME_CAP) -- mentioned, not re-implemented here.

Public API
==========
  configure(wealth_module, compounder_module, grade_tracker_module,
            concentration_module, log_fn)
  position_sizing_guidance(ticker) -> dict        # tool surface
  SIZER_TOOL_IMPLS / SIZER_TOOL_SCHEMAS
"""

from __future__ import annotations

from typing import Callable

WEALTH = None
COMPOUNDER = None
GRADE_TRACKER = None
CONCENTRATION = None
_LOG: Callable = lambda *_a, **_kw: None

# Hard survival ceiling (mirror of trader PER_NAME_CAP — a code-lock, not set here).
HARD_CAP_PCT = 60.0

# Base target tiers for a CONCENTRATED (pig) book, by composite. Ranges, not points;
# the brain/Alex pick within. Conservative low end so it's never a reckless push.
def _base_tier(composite: float) -> tuple:
    if composite >= 85:   # A: top-conviction compounder
        return (8.0, 15.0, "A — top-conviction; a pig sizes this meaningfully")
    if composite >= 78:   # A-/B+
        return (5.0, 10.0, "B+/A- — strong; a real position")
    if composite >= 70:   # B
        return (3.0, 6.0, "B — solid; a measured position")
    if composite >= 62:   # C+/B-
        return (1.5, 3.0, "C+ — starter only; prove the thesis")
    return (0.0, 0.0, "below the bar — not an add")


def configure(*, wealth_module=None, compounder_module=None,
              grade_tracker_module=None, concentration_module=None, log_fn=None):
    global WEALTH, COMPOUNDER, GRADE_TRACKER, CONCENTRATION, _LOG
    if wealth_module is not None:
        WEALTH = wealth_module
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if grade_tracker_module is not None:
        GRADE_TRACKER = grade_tracker_module
    if concentration_module is not None:
        CONCENTRATION = concentration_module
    if log_fn is not None:
        _LOG = log_fn


def _current_weight(ticker: str) -> float | None:
    """Household weight % for the name, or None if unavailable."""
    if WEALTH is None:
        return None
    try:
        hh = WEALTH.get_household()
        if not hh.get("ok"):
            return None
        for p in hh.get("positions", []):
            if (p.get("ticker") or "").upper() == ticker:
                return float(p.get("weight_pct") or 0.0)
        return 0.0  # not held
    except Exception:
        return None


def position_sizing_guidance(ticker: str) -> dict:
    """Synthesize grade × calibration × concentration × current holding into a
    suggested target-weight range for `ticker`. Advisory — the call is Alex's."""
    if COMPOUNDER is None:
        return {"ok": False, "error": "compounder not configured"}
    ticker = (ticker or "").upper().strip()
    if not ticker:
        return {"ok": False, "error": "ticker required"}

    try:
        s = COMPOUNDER.compounder_score(ticker)
    except Exception as e:
        return {"ok": False, "error": f"score failed: {e}"}
    if not isinstance(s, dict) or s.get("_error"):
        return {"ok": False, "error": "no score"}
    if s.get("stale") and s.get("grade_basis") != "hybrid_live":
        return {"ok": False, "ticker": ticker, "error": "stale grade — re-fetch before sizing"}
    # DEGRADED-DATA GUARD (2026-07-01 stress round 7): a grade computed in a
    # Finviz-429 window (or on <6 dims) is junk to SIZE off — the same class the
    # stale guard already refuses. Never emit a target range from degraded data.
    _integ = s.get("integrity") or {}
    if _integ.get("finviz_degraded") or (isinstance(_integ.get("n_available"), int)
                                         and _integ["n_available"] < 6):
        return {"ok": False, "ticker": ticker,
                "error": "grade DEGRADED this run (rate-limited/thin data) — refusing "
                         "to size on junk; re-ask when the feeds recover"}
    composite = s.get("composite")
    if not isinstance(composite, (int, float)):
        return {"ok": False, "error": "no composite"}

    lo, hi, tier_note = _base_tier(float(composite))
    notes: list[str] = [tier_note]

    # 2. Calibration scaling — does the letter actually predict (alpha)?
    cal_factor = 1.0
    if GRADE_TRACKER is not None and lo > 0:
        try:
            cal = GRADE_TRACKER.grade_calibration()
            v = cal.get("verdict")
            if v == "grade_has_edge":
                cal_factor = 1.15
                notes.append("calibration: your grades have edge -> size to the upper half")
            elif v == "grade_inverted":
                cal_factor = 0.6
                notes.append("calibration: high grades have UNDERPERFORMED -> haircut; lean on live judgment")
            elif v == "weak_signal":
                cal_factor = 0.9
                notes.append("calibration: weak grade signal -> stay mid-range")
        except Exception:
            pass
    lo, hi = round(lo * cal_factor, 1), round(min(hi * cal_factor, HARD_CAP_PCT), 1)

    # 2b. VELOCITY tilt (2026-07-01, max-growth-at-33). For a 20-yr holder the biggest
    # compounding lever is pressing the names that compound FASTEST, not just the safest.
    # The two-track velocity grade scales size UP for a fast+durable compounder and trims a
    # durable-but-slow one -- conviction = quality x speed. Advisory, bounded by the tiers.
    vgrade = s.get("velocity_grade")
    est_cagr = s.get("est_intrinsic_cagr_pct")
    vel_factor = 1.0
    if lo > 0 and vgrade:
        vel_factor = {"A+": 1.20, "A": 1.10, "B+": 1.02, "B": 0.95,
                      "C": 0.85, "D": 0.75, "F": 0.65}.get(vgrade, 1.0)
        notes.append(
            f"velocity {vgrade}"
            + (f" (~{est_cagr:.0f}%/yr est intrinsic compounding)" if isinstance(est_cagr, (int, float)) else "")
            + (" -> press it, this is where a 33-yr-old's growth is won"
               if vel_factor > 1 else
               " -> trim vs a faster compounder for the growth mandate"
               if vel_factor < 1 else ""))
    lo, hi = round(lo * vel_factor, 1), round(min(hi * vel_factor, HARD_CAP_PCT), 1)

    # 3. Concentration context — is the cluster already dominant?
    conc_note = None
    cluster = None
    if CONCENTRATION is not None and lo > 0:
        try:
            cx = CONCENTRATION.concentration_xray()
            if cx.get("ok"):
                theme = CONCENTRATION._theme_for(ticker)
                cluster = next((t for t in cx.get("by_theme", []) if t["theme"] == theme), None)
                if cluster and cluster["weight_pct"] >= 40:
                    conc_note = (f"{theme} is ALREADY {cluster['weight_pct']}% of the book "
                                 f"({', '.join(cluster['tickers'][:5])}). Adding {ticker} "
                                 f"concentrates that bet further — a pig's move IF this is your "
                                 f"highest-conviction theme; the risk is it's one failure mode. "
                                 f"AI-complex total: {cx.get('ai_complex_pct')}%, "
                                 f"~{cx.get('effective_bets')} effective bets. Your call.")
        except Exception:
            pass

    # 4. Current holding -> the ADD delta.
    cur = _current_weight(ticker)
    # A glitched/short negative weight must not inflate the add delta (e.g. cur=-10
    # -> "room to add 21pp"). Floor at 0.
    if isinstance(cur, (int, float)) and cur < 0:
        cur = 0.0
    add_delta = None
    if cur is not None and hi > 0:
        add_delta = round(max(0.0, ((lo + hi) / 2) - cur), 1)

    if hi <= 0:
        verdict = f"{ticker}: grade below the add bar (composite {composite:.0f}) — not a position."
    else:
        cur_txt = f"currently {cur:.1f}%" if cur is not None else "current weight unknown"
        add_txt = (f"; room to add ~{add_delta:.1f}pp toward the midpoint" if add_delta and add_delta > 0.3
                   else ("; already at/above the suggested zone" if cur is not None else ""))
        verdict = (f"{ticker} (composite {composite:.0f}, {s.get('grade')}): suggested target "
                   f"{lo:.1f}–{hi:.1f}% of the book, {cur_txt}{add_txt}. Hard ceiling {HARD_CAP_PCT:.0f}%. "
                   f"Advisory — your call.")

    return {
        "ok": True,
        "ticker": ticker,
        "composite": round(float(composite), 1),
        "grade": s.get("grade"),
        "velocity_grade": vgrade,
        "est_intrinsic_cagr_pct": est_cagr,
        "suggested_target_lo_pct": lo,
        "suggested_target_hi_pct": hi,
        "current_weight_pct": cur,
        "suggested_add_pp": add_delta,
        "hard_cap_pct": HARD_CAP_PCT,
        "cluster": ({"theme": cluster["theme"], "weight_pct": cluster["weight_pct"]}
                    if cluster else None),
        "concentration_note": conc_note,
        "notes": notes,
        "verdict": verdict,
        "disclaimer": "Advisory sizing context, not a trade or a restriction. The call is Alex's.",
    }


SIZER_TOOL_IMPLS: dict[str, Callable] = {
    "position_sizing_guidance": position_sizing_guidance,
}

SIZER_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "position_sizing_guidance",
        "description": ("Advisory position-SIZING for a ticker: synthesizes the live "
                         "grade (base tier), grade-calibration (does the letter predict "
                         "-> scale up/down), the correlated-cluster concentration (is the "
                         "theme already dominant), and the current household weight into a "
                         "suggested target-weight RANGE + the add delta. Use when deciding "
                         "HOW MUCH to buy/add. Advisory context, not a gate; cites the 60% "
                         "hard ceiling."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
]
