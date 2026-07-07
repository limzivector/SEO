"""
iron_mind_briefing.py — THE BOARD (unified compounding briefing)

One call that composes the whole compounding brain into a single coherent view, so
"what's my board this morning?" returns the full picture instead of the brain firing
five separate tools and stitching them by hand. Pulls only READ-ONLY views (it does
NOT run the daily thesis sentinel, which mutates monitor state — it uses the
read-only thesis_status), so it never steps on the scheduled scans.

Sections (each shown only when it has content):
  1. THESIS WATCH   — holdings flagged monitoring / break-imminent (thesis_status)
  2. EDGE           — top of the wide discovery cache (new-idea field)
  3. ADD ON SALE    — quality names down off their highs (add engine)
  4. CONCENTRATION  — the real correlated-cluster picture (X-ray)
  5. TAX MAP        — Roth capacity / harvestable losers / tax-locked winners
  6. CALIBRATION    — how much the grade has been worth (alpha), if there's a signal

Heavy (re-scores the book live) — an on-demand deep view like the audit, not a ping.

Public API
==========
  configure(thesis_module, edge_module, add_module, concentration_module,
            tax_module, grade_tracker_module, log_fn)
  morning_briefing() -> dict          # tool surface
  BRIEFING_TOOL_IMPLS / BRIEFING_TOOL_SCHEMAS
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

THESIS = None
EDGE = None
ADD = None
CONC = None
TAX = None
GRADE = None
REGIME = None
ATTR = None
_LOG: Callable = lambda *_a, **_kw: None


def configure(*, thesis_module=None, edge_module=None, add_module=None,
              concentration_module=None, tax_module=None,
              grade_tracker_module=None, regime_module=None,
              attribution_module=None, log_fn=None):
    global THESIS, EDGE, ADD, CONC, TAX, GRADE, REGIME, ATTR, _LOG
    if thesis_module is not None:
        THESIS = thesis_module
    if edge_module is not None:
        EDGE = edge_module
    if add_module is not None:
        ADD = add_module
    if concentration_module is not None:
        CONC = concentration_module
    if tax_module is not None:
        TAX = tax_module
    if grade_tracker_module is not None:
        GRADE = grade_tracker_module
    if regime_module is not None:
        REGIME = regime_module
    if attribution_module is not None:
        ATTR = attribution_module
    if log_fn is not None:
        _LOG = log_fn


def morning_briefing() -> dict:
    """Compose the full board from the read-only engine views. Returns
    {ok, sections:{...}, digest}. Each section is best-effort — one engine flaking
    never sinks the board."""
    sections: dict = {}
    _n = datetime.now(PACIFIC)
    # Portable timestamp (avoid the Unix-only %-d/%-I strftime modifiers).
    _stamp = f"{_n.strftime('%a %b')} {_n.day}, {_n.strftime('%I:%M %p').lstrip('0')} PT"
    lines = [f"📋 *The Board — {_stamp}*"]

    # 0. REGIME (top — it gates everything below; bunker > buy)
    try:
        if REGIME is not None:
            g = REGIME.regime_gate()
            if g.get("ok"):
                sections["regime"] = {"regime": g["regime"],
                                      "deploy_posture": g["deploy_posture"],
                                      "hy_oas_pct": g["credit"].get("hy_oas_pct"),
                                      "risk_free_rate_pct": g.get("risk_free_rate_pct")}
                _hy = g["credit"].get("hy_oas_pct")
                _rf = g.get("risk_free_rate_pct")
                _bits = [f"*{g['regime']}* ({g['deploy_posture']})"]
                if _hy is not None:
                    _bits.append(f"HY credit {_hy:.2f}%")
                if _rf is not None:
                    _bits.append(f"cash {_rf:.1f}% risk-free")
                lines.append("\n🌐 *Regime*: " + " · ".join(_bits))
                if g["regime"] in ("RISK_OFF", "CRISIS"):
                    lines.append(f"   ⚠️ {g['note']}")
    except Exception as e:
        _LOG(f"[BRIEFING] regime section failed: {e}")

    # 1. THESIS WATCH (read-only; does NOT touch the daily-monitor state)
    try:
        if THESIS is not None:
            st = THESIS.thesis_status()
            if st.get("ok"):
                flagged = [r for r in st.get("reviews", [])
                           if r.get("state") in ("thesis_break_imminent", "monitoring")]
                sections["thesis_watch"] = [
                    {"ticker": r["ticker"], "state": r["state"],
                     "composite": r.get("composite_now"), "flags": r.get("flags", [])}
                    for r in flagged]
                if flagged:
                    lines.append("\n🩺 *Thesis watch*")
                    for r in flagged:
                        comp = r.get("composite_now")
                        comp_s = f"{comp:.0f}" if isinstance(comp, (int, float)) else "?"
                        tag = "BREAK" if r["state"] == "thesis_break_imminent" else "monitor"
                        lines.append(f"  {r['ticker']} ({comp_s}, {tag}): "
                                     + "; ".join(r.get("flags", [])[:2]))
                else:
                    lines.append("\n🩺 Thesis watch: all holdings intact.")
    except Exception as e:
        _LOG(f"[BRIEFING] thesis section failed: {e}")

    # 2. EDGE (fast cache read)
    try:
        if EDGE is not None:
            cache = EDGE.load_edge_candidates(max_age_hours=72)
            cands = (cache or {}).get("candidates") or []
            sections["edge"] = cands[:5]
            if cands:
                lines.append("\n🔭 *Edge field* (insider clusters + 13F consensus)")
                for c in cands[:5]:
                    lines.append(f"  {c.get('ticker')} edge {c.get('edge_score')}: "
                                 + " | ".join((c.get('edge_reasons') or [])[:2]))
    except Exception as e:
        _LOG(f"[BRIEFING] edge section failed: {e}")

    # 3. ADD ON SALE
    try:
        if ADD is not None:
            ar = ADD.scan_add_candidates()
            if ar.get("ok"):
                adds = ar.get("add_candidates", [])
                sections["add_on_sale"] = adds[:6]
                if adds:
                    lines.append("\n💰 *Quality on sale*")
                    for a in adds[:6]:
                        tag = " ⭐" if a.get("conviction") == "STRONG" else ""
                        lines.append(f"  {a['ticker']} -{a['drawdown_pct']:.0f}% off high, "
                                     f"composite {a['composite']:.0f}, thesis {a['thesis_state']}{tag}")
    except Exception as e:
        _LOG(f"[BRIEFING] add section failed: {e}")

    # 4. CONCENTRATION
    try:
        if CONC is not None:
            cx = CONC.concentration_xray()
            if cx.get("ok"):
                sections["concentration"] = {
                    "ai_complex_pct": cx.get("ai_complex_pct"),
                    "effective_bets": cx.get("effective_bets"),
                    "top_name": cx.get("top_name")}
                lines.append(f"\n🎯 *Concentration*: AI-complex {cx.get('ai_complex_pct')}%, "
                             f"~{cx.get('effective_bets')} effective bets, top "
                             f"{cx['top_name']['ticker']} {cx['top_name']['weight_pct']}%.")
                if cx.get("flags"):
                    lines.append("   " + cx["flags"][0])
    except Exception as e:
        _LOG(f"[BRIEFING] concentration section failed: {e}")

    # (No tail-hedge section: Alex is a pure compounder who rides volatility and does
    # NOT hedge. The put-hedge evaluator was removed entirely 2026-06-19 — no puts, no
    # vol overlay, ever. Survival comes from quality + Bunker Mode + holding through.)

    # 5. TAX MAP
    try:
        if TAX is not None:
            tr = TAX.tax_aware_rotation()
            if tr.get("ok"):
                sections["tax"] = {
                    "roth_rotation_capacity": tr.get("roth_rotation_capacity"),
                    "harvestable_loss_total": tr.get("harvestable_loss_total"),
                    "tax_locked": tr.get("tax_locked", [])[:3]}
                lines.append(f"\n🧾 *Tax map*: ${tr.get('roth_rotation_capacity', 0):,.0f} tax-free "
                             f"Roth capacity; ${abs(tr.get('harvestable_loss_total', 0)):,.0f} harvestable.")
                tl = tr.get("tax_locked", [])
                if tl:
                    lines.append("   Costly to trim: "
                                 + ", ".join(f"{t['ticker']} ~${t['est_tax_if_sold']:,.0f}" for t in tl[:3]))
    except Exception as e:
        _LOG(f"[BRIEFING] tax section failed: {e}")

    # 6. CALIBRATION (only if there's a real signal)
    try:
        if GRADE is not None:
            cal_line = GRADE.calibration_prompt_line()
            if cal_line:
                sections["calibration"] = cal_line
                lines.append(f"\n📐 {cal_line}")
    except Exception as e:
        _LOG(f"[BRIEFING] calibration section failed: {e}")

    # 7. SIGNAL SCORECARD — which engines actually print (the meta-layer)
    try:
        if ATTR is not None:
            sc = ATTR.signal_scorecard()
            sections["scorecard"] = {"by_source": sc.get("by_source", []),
                                     "total_scored": sc.get("total_scored", 0),
                                     "pending": sc.get("pending", 0)}
            if sc.get("by_source"):
                lines.append("\n📊 *Signal scorecard* (realized edge vs SPY by engine)")
                for s in sc["by_source"][:8]:
                    lines.append(f"  {s['source']}: {s['avg_edge_contribution_pct']:+.1f}% "
                                 f"(n={s['n']}, win {s['hit_rate_pct']:.0f}%) — {s['verdict']}")
            else:
                lines.append(f"\n📊 *Signal scorecard*: recording live — "
                             f"{sc.get('pending', 0)} decisions tagged, alpha marks in as "
                             f"90-day horizons mature.")
    except Exception as e:
        _LOG(f"[BRIEFING] scorecard section failed: {e}")

    if len(lines) == 1:
        lines.append("\nNothing actionable surfaced — book intact, no edge/sale/tax flags.")

    return {"ok": True, "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
            "sections": sections, "digest": "\n".join(lines)}


BRIEFING_TOOL_IMPLS: dict[str, Callable] = {
    "morning_briefing": morning_briefing,
}

BRIEFING_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "morning_briefing",
        "description": ("THE BOARD — one composed view of the whole compounding brain: "
                         "thesis watch (flagged holdings), the edge field (new ideas), "
                         "quality names on sale (adds), the concentration X-ray, the "
                         "tax-rotation map, and grade calibration. Use when Alex asks "
                         "'what's my board / what's up this morning / where do we stand'. "
                         "Heavy (re-scores the book live)."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]
