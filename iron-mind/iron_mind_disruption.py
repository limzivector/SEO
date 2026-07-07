"""
iron_mind_disruption.py — FORWARD DISRUPTION / THESIS-FRAGILITY modeling (2026-07-01)

The durability track (moat_durability) answers "is the moat eroding NOW" from the
current-state trend. The Capex/R&D Bloodhound answers "is capital efficiency bleeding"
(the FINANCIAL leading indicator). Neither answers the forward-STRUCTURAL question a
20-year holder must ask: "what could BREAK this thesis over the next 5 years, and what
number tells me it's starting?"

This module is that layer. It stays HONEST — no invented probabilities, no LLM astrology:

  1. OBSERVED fragility (objective, from data): margin erosion (GM slope), growth
     stalling, non-durable durability grade, and the Bloodhound's capital-efficiency
     leading flag. These, and only these, set the fragility LEVEL.
  2. STRUCTURAL vectors (curated, transparent, labeled OPINION): a small explicit map
     of well-recognized structural threats per name/theme, EACH paired with the
     observable WATCH-METRIC that would confirm it is materializing. A vector is marked
     'signal_present' only when an OBSERVED datum corroborates it; otherwise 'watch'.

So the output separates "here is a fragility signal IN THE DATA" from "here is a KNOWN
structural threat to monitor, and the metric that turns it real." Falsifiable, not fear.

Composes existing engines (no new I/O of its own beyond what they do):
  compounder_score (GM slope + realized growth + durability), capex_bloodhound (capital
  efficiency), concentration._theme_for (theme → theme-level vectors).

Public API: configure(...), disruption_scan(ticker), DISRUPTION_TOOL_IMPLS/_SCHEMAS
"""
from __future__ import annotations

from typing import Callable

COMPOUNDER = None
BLOODHOUND = None
CONCENTRATION = None
_LOG: Callable = lambda *_a, **_kw: None


def configure(*, compounder_module=None, bloodhound_module=None,
              concentration_module=None, log_fn=None):
    global COMPOUNDER, BLOODHOUND, CONCENTRATION, _LOG
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if bloodhound_module is not None:
        BLOODHOUND = bloodhound_module
    if concentration_module is not None:
        CONCENTRATION = concentration_module
    if log_fn is not None:
        _LOG = log_fn


# ── CURATED STRUCTURAL DISRUPTION VECTORS ───────────────────────────────────────
# Human-curated, transparent, EDITABLE. Each vector is a THESIS (opinion), not a fact.
# `watch` is the observable metric that would confirm it materializing. `signal` names
# the OBSERVED datum this module can already check to flag it (or None = pure watch).
# `severity` is the thesis-break impact IF it lands (high/med/low). Keep to widely
# recognized, well-documented threats — no speculation-for-its-own-sake.
# signal keys: "gm_erosion" | "growth_stall" | "capex_bleed" | "non_durable"
_V = lambda threat, kind, thesis, watch, severity, signal=None: {
    "threat": threat, "kind": kind, "thesis": thesis, "watch": watch,
    "severity": severity, "signal": signal}

DISRUPTION_VECTORS_BY_TICKER: dict[str, list[dict]] = {
    "NVDA": [
        _V("Hyperscaler custom silicon in-housing", "in_housing",
           "The largest buyers (Google TPU, Amazon Trainium, Meta MTIA, MSFT Maia) design "
           "their own AI accelerators to cut dependence on merchant GPUs — the classic "
           "vertical-integration attack on a component supplier's pricing power.",
           "NVDA data-center revenue growth decelerating while hyperscaler custom-silicon "
           "capex share rises; gross margin rolling over from the ~75% peak.",
           "high", signal="gm_erosion"),
        _V("AI capex digestion / ROI reckoning", "demand_air_pocket",
           "If frontier-model training ROI disappoints, hyperscaler AI capex pauses — a "
           "demand air-pocket for the whole accelerator chain (this book's core tail).",
           "Hyperscaler capex guidance cuts; NVDA sequential data-center revenue flattening.",
           "high", signal="growth_stall"),
    ],
    "TSM": [
        _V("Taiwan / export-control geopolitics", "geopolitical",
           "Concentration of leading-edge fab capacity in Taiwan is a single-point "
           "geopolitical risk no competitor can replicate but no customer can ignore.",
           "Accelerated customer dual-sourcing to US/Japan fabs; export-rule escalation.",
           "high", signal=None),
        _V("Leading-edge process competition", "competition",
           "Intel 18A/14A and Samsung SF2 aim to close the node gap that underwrites TSM's "
           "pricing power and near-monopoly at the bleeding edge.",
           "Foundry share loss at N2/A16; major customer (Apple/NVDA) tape-outs moving out.",
           "med", signal="gm_erosion"),
    ],
    "GOOGL": [
        _V("LLM answer-engines vs search advertising", "substitution",
           "Conversational AI answers queries without a click, structurally threatening the "
           "search-ad model that funds Alphabet — the textbook disruption of a cash cow.",
           "Search query volume / paid-click growth decelerating; search ad revenue growth "
           "rolling over faster than the ad market.",
           "high", signal="growth_stall"),
    ],
    "MSFT": [
        _V("AI capex intensity vs incremental ROIC", "capital_intensity",
           "Copilot/OpenAI-scale AI capex is ballooning; the risk is spend compounding "
           "faster than the returns on it (already the Bloodhound's live MSFT warning).",
           "Capex/revenue rising while ROIC and OCF/capex fall (Bloodhound leading flag).",
           "med", signal="capex_bleed"),
    ],
    "META": [
        _V("AI capex vs engagement monetization", "capital_intensity",
           "Enormous AI/infra spend against an ad business whose incremental monetization "
           "must keep pace; regulatory pressure on targeting adds tail risk.",
           "Capex/revenue up with ARPU/engagement growth stalling; ad-targeting regulation.",
           "med", signal="capex_bleed"),
    ],
    "MU": [
        _V("Memory commodity cycle + HBM competition", "commoditization",
           "DRAM/NAND are commodities; even the HBM premium is contested by Samsung and SK "
           "Hynix — pricing power is cyclical, not structural (why MU is quality-capped).",
           "HBM share loss; DRAM ASP rolling over into a down-cycle.",
           "high", signal="non_durable"),
    ],
    "LLY": [
        _V("GLP-1 competition + eventual patent cliff", "patent_cliff",
           "Blockbuster obesity/diabetes economics invite intense competition (Novo, next-gen "
           "orals) and face exclusivity expiry — the perennial pharma thesis-break.",
           "Key-drug share loss to new entrants; loss-of-exclusivity timeline; pipeline gaps.",
           "med", signal=None),
    ],
    "MELI": [
        _V("E-commerce + fintech competition / FX", "competition",
           "Amazon, Shopee and Nubank contest MELI's LatAm commerce+fintech flywheel; "
           "currency and country risk can compress the reported compounding.",
           "GMV / TPV growth decelerating; take-rate compression; FX-driven margin erosion.",
           "med", signal="growth_stall"),
    ],
    "AVGO": [
        _V("Custom-silicon customer concentration", "customer_concentration",
           "A large share of AI upside is custom-ASIC programs for a few hyperscalers — "
           "concentration that cuts both ways if a program is pulled or in-housed further.",
           "Loss/deferral of a major custom-accelerator program; AI revenue guidance cut.",
           "med", signal="growth_stall"),
    ],
}

# Theme-level vectors (via concentration._theme_for) for names without a ticker entry.
DISRUPTION_VECTORS_BY_THEME: dict[str, list[dict]] = {
    "AI_SEMIS": [
        _V("Merchant-silicon displacement + capex cyclicality", "in_housing",
           "The AI-semis complex shares two tails: hyperscaler custom silicon eroding "
           "merchant pricing power, and the AI capex super-cycle eventually digesting.",
           "Data-center revenue growth decel across the group; hyperscaler capex cuts; "
           "gross-margin rollover.",
           "high", signal="gm_erosion"),
    ],
    "AI_SOFTWARE_HYPERSCALER": [
        _V("AI-native competition + capex intensity", "substitution",
           "AI both threatens incumbent software/ad models (answer-engines, AI-native apps) "
           "and demands heavy capex whose ROIC must keep pace.",
           "Seat/query growth stalling; net revenue retention falling; capex/ROIC divergence.",
           "med", signal="capex_bleed"),
    ],
    "PAYMENTS": [
        _V("Account-to-account & stablecoin rails", "substitution",
           "Real-time A2A rails and stablecoins can bypass card networks, pressuring the "
           "interchange/take-rate that underwrites network economics.",
           "Cross-border volume growth decel; take-rate compression; A2A share gains.",
           "med", signal="growth_stall"),
    ],
}


def _fmt(x, suffix=""):
    return f"{x}{suffix}" if isinstance(x, (int, float)) else "?"


def disruption_scan(ticker: str) -> dict:
    """Forward thesis-fragility read for one name: OBSERVED fragility signals (objective,
    from data — these set the level) + curated STRUCTURAL vectors (opinion, each with the
    watch-metric that confirms it). Composes compounder + Bloodhound + concentration.
    Advisory; drawdown/fragility != a sell for an intact 20-yr compounder."""
    if not ticker or not isinstance(ticker, str):
        return {"ok": False, "error": "ticker required"}
    tk = ticker.strip().upper()
    if COMPOUNDER is None:
        return {"ok": False, "error": "disruption engine not configured (compounder)"}

    # ── OBSERVED signals (objective, from data) ──────────────────────────────
    observed: list[dict] = []
    signals_present: set[str] = set()
    grade = velocity_grade = durability_grade = None
    gm_slope = realized_growth = None
    try:
        s = COMPOUNDER.compounder_score(tk)
    except Exception as e:
        s = {"_error": str(e)}
    if isinstance(s, dict) and not s.get("_error"):
        grade = s.get("grade")
        velocity_grade = s.get("velocity_grade")
        durability_grade = s.get("durability_grade")
        scores = s.get("scores") or {}
        ppv = (scores.get("pricing_power") or {}).get("value")
        ppv = ppv if isinstance(ppv, dict) else {}
        gm_slope = ppv.get("slope_pp_per_yr")
        vel = s.get("velocity") or {}
        realized_growth = vel.get("realized_growth_pct") if isinstance(vel, dict) else None

        if isinstance(gm_slope, (int, float)) and gm_slope < -0.3:
            observed.append({"signal": "gm_erosion", "severity": "high",
                             "detail": f"gross margin eroding ({gm_slope:+.1f}pp/yr) — pricing power under pressure"})
            signals_present.add("gm_erosion")
        if isinstance(realized_growth, (int, float)) and realized_growth < 8.0:
            observed.append({"signal": "growth_stall", "severity": "med",
                             "detail": f"revenue compounding slow/stalling ({_fmt(realized_growth,'%')})"})
            signals_present.add("growth_stall")
        if durability_grade in ("C", "D", "F"):
            observed.append({"signal": "non_durable", "severity": "med" if durability_grade == "C" else "high",
                             "detail": f"durability graded {durability_grade} — moat not rated long-lived"})
            signals_present.add("non_durable")

    # Capital-efficiency leading flag (Bloodhound) — the FINANCIAL disruption tell.
    bh_verdict = None
    if BLOODHOUND is not None:
        try:
            bh = BLOODHOUND.capex_bloodhound(tk)
        except Exception:
            bh = None
        if isinstance(bh, dict) and bh.get("ok"):
            bh_verdict = bh.get("verdict")
            if bh.get("leading_flag"):
                observed.append({"signal": "capex_bleed", "severity": "high" if bh_verdict == "BLEEDING_MOAT" else "med",
                                 "detail": f"capital efficiency bleeding — Bloodhound {bh_verdict} "
                                           f"(intensity +{_fmt(bh.get('intensity_rise_pp'),'pp')}, "
                                           f"ROIC {_fmt(bh.get('roic_fall_pp'),'pp')} fall)"})
                signals_present.add("capex_bleed")

    # ── STRUCTURAL vectors (curated opinion + watch-metric) ──────────────────
    theme = None
    if CONCENTRATION is not None and hasattr(CONCENTRATION, "_theme_for"):
        try:
            theme = CONCENTRATION._theme_for(tk)
        except Exception:
            theme = None
    raw_vectors = list(DISRUPTION_VECTORS_BY_TICKER.get(tk, []))
    if not raw_vectors and theme:
        raw_vectors = list(DISRUPTION_VECTORS_BY_THEME.get(theme, []))

    vectors: list[dict] = []
    for v in raw_vectors:
        corroborated = bool(v.get("signal") and v["signal"] in signals_present)
        vectors.append({
            "threat": v["threat"], "kind": v["kind"], "severity": v["severity"],
            "thesis": v["thesis"], "watch_metric": v["watch"],
            "status": "signal_present" if corroborated else "watch",
        })
    # signal_present vectors first, then by severity.
    _sev = {"high": 0, "med": 1, "low": 2}
    vectors.sort(key=lambda x: (0 if x["status"] == "signal_present" else 1, _sev.get(x["severity"], 3)))

    # ── FRAGILITY LEVEL — set ONLY by OBSERVED signals (never by opinion) ─────
    high_ct = sum(1 for o in observed if o["severity"] == "high")
    total_ct = len(observed)
    if total_ct == 0:
        level = "NONE"
    elif high_ct >= 2 or total_ct >= 3:
        level = "HIGH"
    elif high_ct >= 1 or total_ct >= 2:
        level = "ELEVATED"
    else:
        level = "LOW"

    corroborated_vectors = [v["threat"] for v in vectors if v["status"] == "signal_present"]
    watch_list = [f"{v['threat']}: {v['watch_metric']}" for v in vectors]

    if isinstance(s, dict) and s.get("_error"):
        summary = f"{tk}: could not grade ({s.get('_error')}) — structural vectors listed as watch-items only."
    else:
        summary = (f"{tk} thesis fragility: {level} "
                   f"(grade {grade}, velocity {velocity_grade}, durability {durability_grade}). "
                   f"{total_ct} observed signal(s)"
                   + (f"; corroborated structural threat(s): {', '.join(corroborated_vectors)}" if corroborated_vectors
                      else "; no structural threat corroborated in the data yet")
                   + ". Fragility informs WATCHING + dry-powder, not selling an intact compounder (Law 20).")

    return {
        "ok": True,
        "ticker": tk,
        "theme": theme,
        "fragility_level": level,           # from OBSERVED data only
        "grade": grade, "velocity_grade": velocity_grade, "durability_grade": durability_grade,
        "bloodhound_verdict": bh_verdict,
        "observed_signals": observed,        # objective, sets the level
        "structural_vectors": vectors,       # curated OPINION + watch-metric + status
        "what_to_watch": watch_list,
        "summary": summary,
        "disclaimer": ("Observed signals are from data; structural vectors are transparent THESES "
                       "(opinion) with the metric that would confirm them — not predictions or "
                       "probabilities. Fragility informs monitoring, never a panic sell. The call is Alex's."),
    }


def fragility_sweep(tickers: list) -> dict:
    """Weekly held-book fragility sweep (2026-07-01): disruption_scan every held name,
    surface only the ones whose OBSERVED fragility is ELEVATED/HIGH plus any vector
    that has flipped to signal_present. Per-name errors tolerated (a name that can't
    scan never blocks the sweep). Composes cache-warm grades — cheap after a rank."""
    elevated, errors, scanned = [], 0, 0
    for tk in (tickers or [])[:30]:
        try:
            r = disruption_scan(str(tk))
        except Exception:
            errors += 1
            continue
        if not (isinstance(r, dict) and r.get("ok")):
            errors += 1
            continue
        scanned += 1
        corroborated = [v["threat"] for v in (r.get("structural_vectors") or [])
                        if v.get("status") == "signal_present"]
        if r.get("fragility_level") in ("ELEVATED", "HIGH") or corroborated:
            elevated.append({
                "ticker": r["ticker"],
                "level": r.get("fragility_level"),
                "signals": [o.get("signal") for o in (r.get("observed_signals") or [])],
                "corroborated": corroborated,
            })
    return {"ok": True, "scanned": scanned, "errors": errors, "elevated": elevated}


DISRUPTION_TOOL_IMPLS: dict[str, Callable] = {"disruption_scan": disruption_scan}
DISRUPTION_TOOL_SCHEMAS: list[dict] = [{
    "name": "disruption_scan",
    "description": ("FORWARD thesis-fragility / disruption read for one name: what could BREAK "
                    "the thesis over ~5 years and the metric that confirms it. Returns OBSERVED "
                    "fragility signals (objective, from data — margin erosion, growth stall, "
                    "non-durable grade, capital-efficiency bleed via the Bloodhound; these set "
                    "fragility_level NONE/LOW/ELEVATED/HIGH) PLUS curated STRUCTURAL vectors "
                    "(transparent theses like custom-silicon in-housing, LLM-vs-search, A2A/"
                    "stablecoin rails, patent cliffs) each with the observable watch-metric and a "
                    "'signal_present'/'watch' status. Use for 'what could break X', 'what am I "
                    "missing on X', 'disruption/thesis risk'. Advisory; fragility != a sell for an "
                    "intact 20-yr compounder — it informs watching + dry powder."),
    "parameters": {"type": "object",
                   "properties": {"ticker": {"type": "string", "description": "Ticker to scan"}},
                   "required": ["ticker"]}}]
