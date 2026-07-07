"""
iron_mind_stress.py — PORTFOLIO SCENARIO / TAIL-STRESS engine (2026-07-01)

The concentration x-ray SAYS "you're ~53% silicon chain — one failure mode." This QUANTIFIES
it: "if the AI capex cycle pauses, the book draws down ~X%; a Taiwan/export shock, ~Y%." Per-name
kill-triggers existed; a portfolio-level "what breaks the book" did not.

Deterministic. For each named scenario it applies a shock to every holding, resolved from:
  • the correlated CLUSTER (concentration._theme_for) — an AI_SEMIS name moves with the AI
    capex cycle regardless of sector;
  • a QUALITY-resilience dampener — a fortress compounder (high composite) draws down less and
    recovers, so its shock magnitude is reduced;
  • a VALUATION/velocity amplifier for the rate-spike scenario — the richest, fastest names
    de-rate hardest when the discount rate jumps.
Portfolio drawdown = Σ weight_i × shock_i. Reports the drawdown, the names driving it, and how
much of it is the ONE failure mode (the AI complex) — the number the concentration x-ray couldn't
give you.

HONEST FRAMING: these are scenario ESTIMATES, not predictions, and for a 20-yr no-redemption
holder (Law 20) a drawdown in an INTACT compounder is not a permanent loss — it's the price of
admission and, historically, the best add window. The engine surfaces the drawdown AND that
distinction, so it informs sizing/dry-powder, never a panic sell.

Public API: configure(...), portfolio_stress(), STRESS_TOOL_IMPLS/STRESS_TOOL_SCHEMAS
"""
from __future__ import annotations

from typing import Callable

WEALTH = None
COMPOUNDER = None
CONCENTRATION = None
_LOG: Callable = lambda *_a, **_kw: None

_AI_COMPLEX = {"AI_SEMIS", "AI_POWER_INFRA", "AI_SOFTWARE_HYPERSCALER"}

# Scenario shock table (peak-to-trough drawdown %, as negative). Per cluster; `default` covers
# anything unlisted. Transparent + tunable — these are house estimates, reviewed not fitted.
SCENARIOS = {
    "ai_capex_pause": {
        "label": "AI capex pause / air-pocket (hyperscaler spend cut)",
        "shock": {"AI_SEMIS": -35, "AI_POWER_INFRA": -50, "AI_SOFTWARE_HYPERSCALER": -22,
                  "CRYPTO": -30}, "default": -8},
    "taiwan_export_shock": {
        "label": "Taiwan / China semiconductor supply + export-control shock",
        "shock": {"AI_SEMIS": -50, "AI_POWER_INFRA": -25, "AI_SOFTWARE_HYPERSCALER": -20,
                  "CRYPTO": -20}, "default": -12},
    "memory_cycle_rollover": {
        "label": "DRAM/HBM pricing rolls over (memory down-cycle)",
        "shock": {"AI_SEMIS": -12}, "default": -3, "memory_shock": -45},
    "rate_spike": {
        "label": "Real-rate spike / multiple compression",
        "shock": {"CRYPTO": -45}, "default": -10, "multiple_amplified": True},
    "broad_riskoff": {
        "label": "Broad risk-off / recession (high-beta hit hardest)",
        "shock": {"CRYPTO": -55}, "default": -22, "beta_amplified": True},
    "mega_cap_ai_unwind": {
        "label": "The AI trade de-rates (mega-cap AI unwind)",
        "shock": {"AI_SEMIS": -32, "AI_SOFTWARE_HYPERSCALER": -32, "AI_POWER_INFRA": -35,
                  "CRYPTO": -25}, "default": -10},
}


def configure(*, wealth_module=None, compounder_module=None, concentration_module=None, log_fn=None):
    global WEALTH, COMPOUNDER, CONCENTRATION, _LOG
    if wealth_module is not None:
        WEALTH = wealth_module
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if concentration_module is not None:
        CONCENTRATION = concentration_module
    if log_fn is not None:
        _LOG = log_fn


def _theme_for(tk: str) -> str:
    if CONCENTRATION is not None and hasattr(CONCENTRATION, "_theme_for"):
        try:
            return CONCENTRATION._theme_for(tk)
        except Exception:
            pass
    return "UNCLASSIFIED"


def _memory_names() -> set:
    try:
        return set(getattr(COMPOUNDER, "CYCLICAL_NAMES", set()) or set())
    except Exception:
        return set()


def _name_shock(scn: dict, tk: str, theme: str, comp, vel_grade, est_cagr, memnames) -> float:
    """Resolve one name's drawdown under one scenario, then dampen by quality / amplify by
    multiple or beta. Returns a negative %."""
    base = float(scn["shock"].get(theme, scn["default"]))
    # Memory down-cycle hits the memory names specifically, harder than the semis default.
    if scn.get("memory_shock") is not None and tk in memnames:
        base = float(scn["memory_shock"])
    # Rate spike: the richest / fastest de-rate hardest (high est intrinsic CAGR = high multiple).
    if scn.get("multiple_amplified") and isinstance(est_cagr, (int, float)):
        base += -min(22.0, max(0.0, (float(est_cagr) - 10.0)) * 0.9)   # +0 at 10%/yr, ~-22 at 34%+
    # Risk-off: high-beta (fast/high-velocity) names fall further.
    if scn.get("beta_amplified"):
        vb = {"A+": 1.35, "A": 1.20, "B+": 1.08, "B": 1.0, "C": 0.95, "D": 0.9, "F": 0.9}.get(vel_grade, 1.0)
        base *= vb
    # QUALITY resilience: a fortress compounder (high composite) draws down less and recovers.
    # Dampen magnitude up to ~25% for a 100-composite name; none below 65.
    if isinstance(comp, (int, float)):
        damp = 1.0 - min(0.25, max(0.0, (float(comp) - 65.0) / 35.0) * 0.25)
        base *= damp
    return round(base, 1)


def portfolio_stress() -> dict:
    """Estimate the book's drawdown under each named tail scenario, the names driving it, and
    how much is the single AI-complex failure mode. Advisory scenario ESTIMATES."""
    if WEALTH is None:
        return {"ok": False, "error": "stress engine not configured"}
    try:
        hh = WEALTH.get_household()
    except Exception as e:
        return {"ok": False, "error": f"household read failed: {e}"}
    if not isinstance(hh, dict) or not hh.get("ok"):
        return {"ok": False, "error": "household unavailable"}
    positions = [p for p in (hh.get("positions") or []) if (p.get("ticker") or "").strip()]
    if not positions:
        return {"ok": False, "error": "no positions"}

    tickers = [p["ticker"].upper() for p in positions]
    w = {p["ticker"].upper(): float(p.get("weight_pct") or 0.0) for p in positions}

    # Grades (quality dampener + multiple/velocity) — best-effort; a name we can't grade still
    # gets its cluster shock (no dampener), so coverage gaps never hide risk.
    grades = {}
    if COMPOUNDER is not None:
        try:
            b = COMPOUNDER.compounder_score_batch(tickers, fresh=False)
            grades = {g["ticker"].upper(): g for g in (b.get("grades") or [])}
        except Exception:
            grades = {}

    memnames = _memory_names()
    themes = {tk: _theme_for(tk) for tk in tickers}
    ai_weight = round(sum(w[tk] for tk in tickers if themes[tk] in _AI_COMPLEX), 1)

    results = []
    for key, scn in SCENARIOS.items():
        contrib = []      # (ticker, weight, shock, contribution_pp)
        dd = 0.0
        ai_dd = 0.0
        for tk in tickers:
            g = grades.get(tk) or {}
            # DEGRADED-DATA GUARD (2026-07-01 audit): a grade computed in a Finviz-429
            # window carries junk velocity/CAGR — using it would mis-amplify the rate/
            # risk-off shocks and mis-dampen quality. Treat a degraded/thin grade like
            # an ungraded name: full cluster shock, no dampener, no amplifier.
            if g.get("finviz_degraded") or (isinstance(g.get("n_available"), int)
                                            and g["n_available"] < 6):
                g = {}
            sh = _name_shock(scn, tk, themes[tk], g.get("composite"),
                             g.get("velocity_grade"), g.get("est_intrinsic_cagr_pct"), memnames)
            c = (w[tk] / 100.0) * sh    # contribution to book drawdown, pp
            dd += c
            if themes[tk] in _AI_COMPLEX:
                ai_dd += c
            contrib.append((tk, w[tk], sh, round(c, 2)))
        contrib.sort(key=lambda x: x[3])   # most negative first
        results.append({
            "scenario": key,
            "label": scn["label"],
            "est_drawdown_pct": round(dd, 1),
            "ai_complex_share_of_drawdown_pct": (round(ai_dd / dd * 100, 0) if dd < 0 else 0),
            "top_contributors": [{"ticker": t, "weight_pct": wt, "shock_pct": s, "drag_pp": c}
                                 for t, wt, s, c in contrib[:5]],
        })
    results.sort(key=lambda r: r["est_drawdown_pct"])   # worst first
    worst = results[0] if results else None

    notes = [
        f"AI complex = {ai_weight}% of the book (one correlated failure mode).",
        ("Scenario ESTIMATES, not predictions. For a 20-yr no-redemption holder (Law 20), a "
         "drawdown in an INTACT compounder is not a permanent loss — it's the admission price and "
         "usually the best add window. Use this to size dry powder + know the worst case, NEVER to "
         "panic-sell an intact winner."),
    ]
    return {
        "ok": True,
        "ai_complex_weight_pct": ai_weight,
        "scenarios": results,
        "worst_case": ({"scenario": worst["scenario"], "label": worst["label"],
                        "est_drawdown_pct": worst["est_drawdown_pct"],
                        "ai_complex_share_pct": worst["ai_complex_share_of_drawdown_pct"]}
                       if worst else None),
        "notes": notes,
        "disclaimer": "Advisory scenario stress estimates, not predictions or advice. The call is Alex's.",
    }


STRESS_TOOL_IMPLS: dict[str, Callable] = {"portfolio_stress": portfolio_stress}
STRESS_TOOL_SCHEMAS: list[dict] = [{
    "name": "portfolio_stress",
    "description": ("PORTFOLIO tail-stress: estimates the whole book's drawdown under named "
                    "scenarios (AI capex pause, Taiwan/export shock, memory down-cycle, rate spike, "
                    "broad risk-off, mega-cap AI unwind) — cluster shocks dampened by quality, "
                    "amplified by multiple/beta. Returns per-scenario drawdown, the names driving "
                    "it, and how much is the single AI-complex failure mode. Use for 'what breaks "
                    "the book / how bad is my concentration / worst case'. Advisory estimates; "
                    "drawdown != permanent loss for an intact compounder (informs dry powder, not a "
                    "panic sell)."),
    "parameters": {"type": "object", "properties": {}, "required": []}}]
