"""
iron_mind_projection.py — deterministic compounding / goal math (2026-06-13).

WHY THIS EXISTS
===============
The LLM cannot be trusted to do compounding arithmetic in prose. On
2026-06-13 the wealth brain wrote "$5M is a ~15-year reality at 12-15%/yr"
while its OWN table (correctly) showed 12%/yr takes 17.4 years — and the
contradiction oracle's "fix" was ALSO wrong (it said 19-20 years because it
silently dropped the $36k/yr contributions). Three numbers, three answers,
and only deterministic math was right.

So every timeline, future-value, or compounding claim Iron Mind makes MUST
come from these functions — never from the brain's head. Pure, network-free,
exact, unit-tested. The brain reasons; the calculator computes.

Convention: contributions are annual, made at YEAR-END (ordinary annuity)
unless contrib_timing="begin". Rates are percents (12 = 12%/yr). All money in
dollars.
"""

from __future__ import annotations


def future_value(start: float, annual_contribution: float, rate_pct: float,
                 years: float, *, contrib_timing: str = "end") -> float:
    """FV of a lump sum plus level annual contributions compounded at
    rate_pct for `years`. Exact closed form; handles rate 0 and fractional
    years (fractional periods use the continuous-power growth factor, which is
    what the goal solver below interpolates against)."""
    start = float(start)
    c = float(annual_contribution)
    r = float(rate_pct) / 100.0
    n = float(years)
    if n <= 0:
        return start
    if abs(r) < 1e-12:
        return start + c * n
    growth = (1.0 + r) ** n
    annuity = c * ((growth - 1.0) / r)
    if contrib_timing == "begin":
        annuity *= (1.0 + r)
    return start * growth + annuity


def years_to_goal(start: float, annual_contribution: float, goal: float,
                  rate_pct: float, *, max_years: float = 100.0,
                  contrib_timing: str = "end") -> float | None:
    """Smallest (interpolated) number of years for FV to reach `goal`.
    Returns a float rounded to 0.1yr, 0.0 if already there, or None if the
    goal is unreachable within max_years at this rate."""
    if goal <= start:
        return 0.0
    if future_value(start, annual_contribution, rate_pct, max_years,
                    contrib_timing=contrib_timing) < goal:
        return None
    lo, hi = 0.0, float(max_years)
    for _ in range(200):                       # bisection -> sub-cent precision
        mid = (lo + hi) / 2.0
        if future_value(start, annual_contribution, rate_pct, mid,
                        contrib_timing=contrib_timing) < goal:
            lo = mid
        else:
            hi = mid
    return round(hi, 1)


def required_rate(start: float, annual_contribution: float, goal: float,
                  years: float, *, contrib_timing: str = "end") -> float | None:
    """The annual rate (percent) needed to reach `goal` in exactly `years`.
    None if even 0% already overshoots (impossible to need a rate) or the
    search can't bracket it."""
    if years <= 0:
        return None
    if future_value(start, annual_contribution, 0.0, years,
                    contrib_timing=contrib_timing) >= goal:
        return 0.0
    lo, hi = 0.0, 100.0                          # 0%..100%/yr search band
    if future_value(start, annual_contribution, hi, years,
                    contrib_timing=contrib_timing) < goal:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if future_value(start, annual_contribution, mid, years,
                        contrib_timing=contrib_timing) < goal:
            lo = mid
        else:
            hi = mid
    return round(hi, 1)


def growth_scenarios(start: float, annual_contribution: float, goal: float, *,
                     rates=(8, 10, 12, 15, 18, 22),
                     horizons=(10, 20),
                     contrib_timing: str = "end") -> dict:
    """The full deterministic table the brain must quote instead of computing:
    for each rate, years-to-goal and FV at each horizon. No fabrication
    possible — it's arithmetic."""
    rows = []
    for rate in rates:
        rows.append({
            "rate_pct": rate,
            "years_to_goal": years_to_goal(start, annual_contribution, goal, rate,
                                           contrib_timing=contrib_timing),
            "fv_by_horizon": {
                int(h): round(future_value(start, annual_contribution, rate, h,
                                           contrib_timing=contrib_timing))
                for h in horizons
            },
        })
    return {
        "start": round(float(start)),
        "annual_contribution": round(float(annual_contribution)),
        "goal": round(float(goal)),
        "contrib_timing": contrib_timing,
        "rows": rows,
        "_source": "iron_mind_projection (deterministic)",
    }


# ── Tool surface (registered by iron_mind_v6 boot, like the other engines) ──

def project_growth(start: float, annual_contribution: float = 0.0,
                   rate_pct: float = 12.0, years: float = 20.0) -> dict:
    """Single deterministic projection: FV of start + annual contributions at
    rate_pct over years. Use for ANY 'what will it be worth' question."""
    try:
        fv = future_value(float(start), float(annual_contribution),
                          float(rate_pct), float(years))
        return {"ok": True, "start": round(float(start)),
                "annual_contribution": round(float(annual_contribution)),
                "rate_pct": float(rate_pct), "years": float(years),
                "future_value": round(fv), "_source": "deterministic"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def required_return(start: float, goal: float, years: float,
                    annual_contribution: float = 0.0) -> dict:
    """Single deterministic inverse: the annual return % needed to reach `goal`
    in exactly `years` from `start` plus level annual contributions. Use for
    'what return do I need to hit $X by then' — NEVER estimate this in prose."""
    try:
        r = required_rate(float(start), float(annual_contribution),
                          float(goal), float(years))
        return {"ok": True, "start": round(float(start)),
                "goal": round(float(goal)), "years": float(years),
                "annual_contribution": round(float(annual_contribution)),
                "required_rate_pct": r,
                "reachable_at_0_to_100pct": r is not None,
                "_source": "deterministic"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def goal_table(start: float, goal: float, annual_contribution: float = 0.0) -> dict:
    """Deterministic scenario table — years-to-goal + 10/20yr FV across a rate
    ladder. Use for ANY timeline / 'when do I hit $X' / realism question.
    NEVER compute these in prose; the brain fat-fingers exponents."""
    try:
        return {"ok": True, **growth_scenarios(float(start),
                                               float(annual_contribution),
                                               float(goal))}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


PROJECTION_TOOL_IMPLS = {
    "project_growth": project_growth,
    "goal_table": goal_table,
    "required_return": required_return,
}

PROJECTION_TOOL_SCHEMAS = [
    {"name": "project_growth",
     "description": (
         "DETERMINISTIC compounding projection. Future value of a starting "
         "amount plus level annual contributions at a given annual rate over N "
         "years. Use for ANY 'what will it be worth' question -- NEVER compute "
         "compounding in prose, the engine fat-fingers exponents."),
     "parameters": {"type": "object", "properties": {
         "start": {"type": "number", "description": "Starting balance, dollars"},
         "annual_contribution": {"type": "number", "description": "Added per year (default 0)"},
         "rate_pct": {"type": "number", "description": "Annual return %, e.g. 12"},
         "years": {"type": "number", "description": "Years to project"}},
         "required": ["start"]}},
    {"name": "goal_table",
     "description": (
         "DETERMINISTIC goal/realism table: years-to-goal and 10/20-year future "
         "value across a rate ladder (8-22%/yr), given a start, a goal, and "
         "annual contributions. Use for ANY timeline, 'when do I hit $X', or "
         "return-realism question. The numbers are arithmetic -- quote them, "
         "never narrate your own."),
     "parameters": {"type": "object", "properties": {
         "start": {"type": "number", "description": "Starting balance, dollars"},
         "goal": {"type": "number", "description": "Target balance, dollars"},
         "annual_contribution": {"type": "number", "description": "Added per year (default 0)"}},
         "required": ["start", "goal"]}},
    {"name": "required_return",
     "description": (
         "DETERMINISTIC inverse: the annual return % needed to reach a goal in "
         "exactly N years from a start plus annual contributions. Use for 'what "
         "return/rate do I need to hit $X by <year>' -- never estimate a required "
         "rate in prose. Returns required_rate_pct=null if even 0% overshoots or "
         "the goal is unreachable at <=100%/yr."),
     "parameters": {"type": "object", "properties": {
         "start": {"type": "number", "description": "Starting balance, dollars"},
         "goal": {"type": "number", "description": "Target balance, dollars"},
         "years": {"type": "number", "description": "Years available to reach the goal"},
         "annual_contribution": {"type": "number", "description": "Added per year (default 0)"}},
         "required": ["start", "goal", "years"]}},
]
