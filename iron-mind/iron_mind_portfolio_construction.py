"""
iron_mind_portfolio_construction.py — the PORTFOLIO-CONSTRUCTION engine (2026-07-01)

The missing layer: the grader says WHAT is ownable, the sizer says HOW MUCH for ONE name,
the concentration x-ray says WHERE the clusters are — but nothing reconciled all of it into a
single optimal TARGET BOOK. The brain did it narratively each turn (the MELI/LLY call). This
makes it deterministic.

It composes the existing engines (no new data/grading logic of its own):
  WEALTH.get_household()          — current invested weights across all accounts
  COMPOUNDER.compounder_score_batch() — two-track grade (quality composite + velocity + est CAGR)
  CONCENTRATION.concentration_xray()  — correlated failure-mode clusters

...into:
  • a target weight per name = conviction (quality × velocity) normalized, then bounded by the
    per-name survival cap and a per-CLUSTER cap so one failure mode can't own the book;
  • a per-name ACTION (add / hold / trim / exit) that OBEYS the doctrine — never a taxable sale
    of an intact winner (Law 12), keystones (top-quality) never trimmed for a ratio (Law 4),
    the cluster cap steers NEW dollars, it never force-sells to hit a target;
  • the MARGINAL-DOLLAR target: the single best home for new money = highest-velocity name that
    is under target AND spreads the failure mode (Law 14) — the MELI call, deterministic.

ADVISORY. Returns a plan + reasoning; it places no orders and changes no authority.

Public API: configure(...), portfolio_plan(new_cash_pct=0.0), PORTFOLIO_TOOL_IMPLS/SCHEMAS
"""
from __future__ import annotations

from typing import Callable

WEALTH = None
COMPOUNDER = None
CONCENTRATION = None
_LOG: Callable = lambda *_a, **_kw: None

# ── Doctrine constants ───────────────────────────────────────────────────────
PER_NAME_CAP = 60.0        # hard survival ceiling (mirror trader PER_NAME_CAP)
CLUSTER_TARGET_CAP = 45.0  # a single correlated failure-mode cluster's TARGET ceiling; excess
                           # steers NEW dollars elsewhere (Law 14) — never force-sells existing
QUALITY_BAR = 62.0         # composite below this = not a target holding (starter/none)
LAGGARD_BAR = 55.0         # composite < this (but > thesis-break) = a trim candidate to fund better
THESIS_BREAK = 40.0        # composite < this = F = a real exit (the only sell of a held name)
KEYSTONE_GRADES = ("A+", "A")   # intact top-quality winners — never trimmed for a ratio (Law 4)
ADD_THRESHOLD_PP = 1.0     # under target by more than this -> an add candidate
OVERWEIGHT_PP = 2.0        # over target by more than this -> flag (but ride, don't sell, if intact)

# velocity -> size multiplier (mirror the sizer's max-growth tilt: press the fastest compounders)
_VELOCITY_MULT = {"A+": 1.20, "A": 1.10, "B+": 1.02, "B": 0.95, "C": 0.85, "D": 0.75, "F": 0.65}


def configure(*, wealth_module=None, compounder_module=None,
              concentration_module=None, log_fn=None):
    global WEALTH, COMPOUNDER, CONCENTRATION, _LOG
    if wealth_module is not None:
        WEALTH = wealth_module
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if concentration_module is not None:
        CONCENTRATION = concentration_module
    if log_fn is not None:
        _LOG = log_fn


def _theme_for(ticker: str) -> str:
    if CONCENTRATION is not None and hasattr(CONCENTRATION, "_theme_for"):
        try:
            return CONCENTRATION._theme_for(ticker)
        except Exception:
            pass
    return "other"


def portfolio_plan(new_cash_pct: float = 0.0) -> dict:
    """Reconcile the whole book into an optimal TARGET allocation + per-name actions + the
    single best home for new dollars. Advisory. new_cash_pct: optional new cash as % of the
    book, to frame the marginal-dollar deployment."""
    if WEALTH is None or COMPOUNDER is None:
        return {"ok": False, "error": "portfolio construction not configured"}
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
    cur_w = {p["ticker"].upper(): float(p.get("weight_pct") or 0.0) for p in positions}

    # Two-track grades for the whole book, fresh, in one parallel pass.
    try:
        batch = COMPOUNDER.compounder_score_batch(tickers, fresh=True)
    except Exception as e:
        return {"ok": False, "error": f"batch grade failed: {e}"}
    grades = {g["ticker"].upper(): g for g in (batch.get("grades") or [])}

    # Split into gradeable (drives the target) vs ungraded sleeve (crypto/dust — held on
    # doctrine, NOT re-weighted here so we never mangle a deliberate non-equity hold).
    graded, ungraded = {}, []
    for tk in tickers:
        g = grades.get(tk)
        comp = (g or {}).get("composite")
        if g and isinstance(comp, (int, float)):
            graded[tk] = g
        else:
            ungraded.append({"ticker": tk, "weight_pct": cur_w.get(tk, 0.0),
                             "reason": (g or {}).get("error") or "ungraded (non-equity / no data)"})

    if not graded:
        return {"ok": False, "error": "no gradeable holdings", "ungraded": ungraded}

    graded_weight = sum(cur_w.get(tk, 0.0) for tk in graded)  # % of book that IS gradeable equity

    # 1. Raw conviction = quality composite × velocity multiplier (press the fastest). Names
    #    below the quality bar earn NO target weight (trim/exit, not a hold to size into).
    conviction = {}
    for tk, g in graded.items():
        comp = float(g["composite"])
        if comp < QUALITY_BAR:
            conviction[tk] = 0.0
            continue
        vmult = _VELOCITY_MULT.get(g.get("velocity_grade"), 1.0)
        conviction[tk] = comp * vmult

    total_conv = sum(conviction.values())
    if total_conv <= 0:
        return {"ok": False, "error": "no holding clears the quality bar", "ungraded": ungraded}

    # 2. Normalize convictions to the gradeable-equity share of the book, then enforce caps:
    #    per-name (survival) and per-cluster (failure-mode), redistributing the trimmed weight
    #    to the uncapped names, and re-normalize. One pass of cap+redistribute is enough here.
    target = {tk: (conviction[tk] / total_conv) * graded_weight for tk in conviction}

    def _apply_caps(tgt):
        # per-name cap
        tgt = {tk: min(w, PER_NAME_CAP) for tk, w in tgt.items()}
        # per-cluster cap: scale down any cluster whose target sum exceeds the cap
        by_cluster = {}
        for tk, w in tgt.items():
            by_cluster.setdefault(_theme_for(tk), []).append(tk)
        for theme, names in by_cluster.items():
            csum = sum(tgt[n] for n in names)
            cap = CLUSTER_TARGET_CAP * (graded_weight / 100.0) if graded_weight else CLUSTER_TARGET_CAP
            if csum > cap and csum > 0:
                scale = cap / csum
                for n in names:
                    tgt[n] *= scale
        return tgt

    target = _apply_caps(target)
    # re-normalize to the gradeable share (redistribute freed weight proportionally to headroom)
    s = sum(target.values())
    if s > 0:
        target = {tk: round(w * (graded_weight / s), 2) for tk, w in target.items()}

    # 3. Per-name action, doctrine-obeying.
    xray = None
    if CONCENTRATION is not None:
        try:
            xray = CONCENTRATION.concentration_xray()
        except Exception:
            xray = None
    over_cap_themes = set()
    if isinstance(xray, dict):
        for t in (xray.get("by_theme") or []):
            if t.get("weight_pct", 0) >= CLUSTER_TARGET_CAP:
                over_cap_themes.add(t.get("theme"))

    rows = []
    for tk in graded:
        g = graded[tk]
        comp = float(g["composite"])
        cw, tw = cur_w.get(tk, 0.0), target.get(tk, 0.0)
        theme = _theme_for(tk)
        vg = g.get("velocity_grade")
        # DEGRADED-DATA GUARD: a grade whose data was rate-limited/thin/stale this run must
        # NEVER drive a trim/exit — that's acting on bad data (the same class as the 'crew
        # cleared' lie). Hold + flag; re-check when live. Two live escapes closed 2026-07-01:
        # finviz_degraded/thin-dims (MU trimmed on a 429), then grade_basis='stale_annual'
        # with the cyclical override dark (MU EXIT F 35.1 fired off 307-day-old annual data
        # while FMP sat in 429 cooldown — caught manually, now caught here).
        _degraded = (bool(g.get("finviz_degraded"))
                     or bool(g.get("stale"))
                     or g.get("grade_basis") == "stale_annual"
                     or (isinstance(g.get("n_available"), int) and g["n_available"] < 6))
        if _degraded:
            action, why = "hold", ("grade DEGRADED this run (data rate-limited / thin coverage) — "
                                   "NOT acting; re-check when data is live. Never trim/exit on a degraded grade.")
        elif comp < THESIS_BREAK:
            action, why = "exit", f"thesis break (composite {comp:.0f}, F) — exit; mind tax on a taxable lot"
        elif comp < LAGGARD_BAR:
            action, why = "trim", (f"quality laggard (composite {comp:.0f}) — trim to fund a better idea; "
                                   f"do it in Roth/Agentic (0% tax) first, never a taxable winner")
        elif tw > cw + ADD_THRESHOLD_PP:
            gap = round(tw - cw, 1)
            in_over = theme in over_cap_themes
            action = "add"
            why = (f"under target by ~{gap}pp (target {tw:.1f}%)"
                   + (f" — but {theme} is already over the cluster cap, so add only after the "
                      f"under-cap names" if in_over else " — a marginal-dollar candidate"))
        elif cw > tw + OVERWEIGHT_PP and g.get("grade") in KEYSTONE_GRADES:
            action = "hold"
            why = (f"overweight vs model (cur {cw:.1f}% vs target {tw:.1f}%) BUT an intact "
                   f"{g.get('grade')} winner — let it ride, route new money past it, never sell "
                   f"a compounder for a ratio (Law 4/12)")
        elif cw > tw + OVERWEIGHT_PP:
            action, why = "hold", (f"overweight vs model (cur {cw:.1f}% vs target {tw:.1f}%) — starve "
                                   f"of new dollars; don't force-sell unless the thesis breaks")
        else:
            action, why = "hold", f"at target (cur {cw:.1f}% ≈ target {tw:.1f}%)"
        rows.append({"ticker": tk, "current_pct": round(cw, 2), "target_pct": round(tw, 2),
                     "quality_grade": g.get("grade"), "composite": round(comp, 1),
                     "velocity_grade": vg, "est_intrinsic_cagr_pct": g.get("est_intrinsic_cagr_pct"),
                     "cluster": theme, "action": action, "reason": why})

    # 4. Marginal dollar: the single best home for new money — highest est-CAGR name that is
    #    under target AND in an UNDER-cap failure-mode cluster (compound faster AND spread the
    #    failure mode in one act, Law 14). Falls back to the best under-target name.
    add_c = [r for r in rows if r["action"] == "add"]
    def _cagr(r): return r.get("est_intrinsic_cagr_pct") or 0
    spread = [r for r in add_c if r["cluster"] not in over_cap_themes]
    ranked = sorted(spread or add_c, key=_cagr, reverse=True)
    marginal = None
    if ranked:
        top = ranked[0]
        marginal = {"ticker": top["ticker"], "velocity_grade": top["velocity_grade"],
                    "est_intrinsic_cagr_pct": top.get("est_intrinsic_cagr_pct"),
                    "cluster": top["cluster"],
                    "why": (f"fastest under-target compounder ({top['velocity_grade']}, "
                            f"~{top.get('est_intrinsic_cagr_pct')}%/yr) in an under-cap failure mode "
                            f"({top['cluster']}) — raises the compounding rate AND spreads the risk")}

    trims = [{"ticker": r["ticker"], "reason": r["reason"]} for r in rows if r["action"] in ("trim", "exit")]
    rows.sort(key=lambda r: (r["target_pct"] or 0), reverse=True)

    notes = []
    if isinstance(xray, dict):
        notes.append(f"concentration: ~{xray.get('effective_bets')} effective bets"
                     + (f" (LAST-KNOWN-GOOD, {xray.get('cached_age_min')} min old — live x-ray "
                        f"failed this turn)" if xray.get("cached") else "")
                     + (f"; over-cap clusters: {', '.join(sorted(over_cap_themes))}" if over_cap_themes else ""))
    if ungraded:
        notes.append(f"{len(ungraded)} ungraded holding(s) held on doctrine, not re-weighted: "
                     + ", ".join(u['ticker'] for u in ungraded))

    return {
        "ok": True,
        "new_cash_pct": new_cash_pct,
        "target_book": rows,
        "marginal_dollar": marginal,
        "trims": trims,
        "ungraded": ungraded,
        "concentration": ({"effective_bets": xray.get("effective_bets"),
                           "by_theme": xray.get("by_theme"),
                           "over_cap_themes": sorted(over_cap_themes),
                           # LKG passthrough: the brain must SEE a served-stale x-ray
                           "cached": bool(xray.get("cached")),
                           "cached_age_min": xray.get("cached_age_min")} if isinstance(xray, dict) else None),
        "notes": notes,
        "disclaimer": ("Advisory target allocation, not a trade or a restriction. Never force-sells "
                       "an intact winner (Law 4/12); the cluster cap steers new dollars, not trims. "
                       "The call is Alex's."),
    }


PORTFOLIO_TOOL_IMPLS: dict[str, Callable] = {"portfolio_plan": portfolio_plan}
PORTFOLIO_TOOL_SCHEMAS: list[dict] = [{
    "name": "portfolio_plan",
    "description": ("The PORTFOLIO-CONSTRUCTION engine: reconciles the whole book into an optimal "
                    "TARGET allocation. Composes the two-track grade (quality × velocity), current "
                    "household weights, and the correlated-cluster concentration into: a target "
                    "weight per name, a per-name action (add/hold/trim/exit) that never force-sells "
                    "an intact winner and keeps keystones (Law 4/12), and THE single best home for "
                    "new dollars (fastest under-target compounder that also spreads the failure mode, "
                    "Law 14). Use for 'what's my optimal portfolio / where do new dollars go / how "
                    "should I be positioned'. Advisory — places no orders."),
    "parameters": {"type": "object", "properties": {
        "new_cash_pct": {"type": "number", "description": "optional: new cash as % of the book, to frame deployment"}
    }, "required": []}}]
