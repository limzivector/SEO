"""
iron_mind_tax_rotation.py — TAX-AWARE ROTATION helper (after-tax compounding)

The biggest lever on the ADVISORY book ($403k taxable + $15.3k Roth) isn't picking
better — it's not bleeding returns to needless taxes. Two compounders held the same
20 years can diverge by a fortune purely on tax routing. This makes the tax
consequence of any trim/rotation visible so capital is raised the cheap way:

  • ROTH FREE   — lots in the Roth: trim/rotate these with ZERO tax. Raise cash here
                  first, always.
  • HARVEST     — taxable lots underwater: selling them HARVESTS a loss to offset
                  gains (and the thesis-broken ones are free to exit).
  • TAX-LOCKED  — taxable lots sitting on big long-term gains: trimming triggers a
                  real tax bill. Hold unless the thesis is broken; the $ cost of
                  selling is shown so the decision is eyes-open.

Per-account share splits come from get_portfolio (accounts:[{type,shares}]); LT/ST
treatment from the registered holding's entry_date; rates from the IPS tax block.
ADVISORY + read-only — surfaces the tax map; the call is Alex's. The Agentic sandbox
is excluded (separate, tax-deferred-irrelevant lab).

Public API
==========
  configure(wealth_module, thesis_module, log_fn)
  tax_aware_rotation() -> dict          # tool surface
  TAX_ROTATION_TOOL_IMPLS / TAX_ROTATION_TOOL_SCHEMAS
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

WEALTH = None
THESIS = None
COMPOUNDER = None
_LOG: Callable = lambda *_a, **_kw: None

# Fallback tax rates if the IPS doesn't carry a tax block (CA high earner defaults,
# matching iron_mind_thesis._compute_tax_drag).
_DEF = {"federal_stcg_pct": 37.0, "federal_ltcg_pct": 20.0,
        "state_cap_gains_pct": 13.3, "niit_pct": 3.8, "ltcg_holding_days": 366}

# A gain big enough that the tax cost of trimming genuinely matters.
_TAX_LOCKED_MIN_GAIN = 5_000.0


def configure(*, wealth_module=None, thesis_module=None, compounder_module=None,
              log_fn=None):
    global WEALTH, THESIS, COMPOUNDER, _LOG
    if wealth_module is not None:
        WEALTH = wealth_module
    if thesis_module is not None:
        THESIS = thesis_module
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if log_fn is not None:
        _LOG = log_fn


def _tax_block() -> dict:
    if THESIS is not None:
        try:
            ips = THESIS.get_ips() or {}
            tb = ips.get("tax_assumptions")
            if isinstance(tb, dict) and tb:
                return {**_DEF, **tb}
        except Exception:
            pass
    return dict(_DEF)


def _entry_dates() -> dict:
    """ticker -> entry_date ISO, from the registered holdings (for LT/ST)."""
    out: dict[str, str] = {}
    if THESIS is None:
        return out
    try:
        for h in THESIS.list_holdings():
            tk = (h.get("ticker") or "").upper()
            if tk and h.get("entry_date"):
                out[tk] = h["entry_date"]
    except Exception:
        pass
    return out


def _treatment(entry_iso: str | None, ltcg_days: int):
    if not entry_iso:
        return "UNKNOWN", None
    try:
        dt = datetime.fromisoformat(entry_iso)
        # Live holdings store DATE-ONLY entry dates ("2026-06-05"), which parse to a
        # NAIVE datetime; subtracting from the aware now() raises -> every winner was
        # silently mis-rated UNKNOWN. Attach the same tz when naive.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PACIFIC)
        days = max(0, (datetime.now(PACIFIC) - dt).days)
        return ("LTCG" if days >= ltcg_days else "STCG"), days
    except Exception:
        return "UNKNOWN", None


def tax_aware_rotation() -> dict:
    """Map the after-tax cost of raising cash across the real book. Returns three
    actionable buckets (roth_free / harvest / tax_locked) + a summary."""
    if WEALTH is None:
        return {"ok": False, "error": "wealth module not configured"}
    try:
        p = WEALTH.get_portfolio()
    except Exception as e:
        return {"ok": False, "error": f"portfolio fetch failed: {e}"}
    if not p.get("ok"):
        return {"ok": False, "error": p.get("error", "portfolio unavailable / stale")}

    tb = _tax_block()
    ltcg_days = int(tb.get("ltcg_holding_days", 366))
    stcg_drag = tb["federal_stcg_pct"] + tb["state_cap_gains_pct"] + tb["niit_pct"]
    ltcg_drag = tb["federal_ltcg_pct"] + tb["state_cap_gains_pct"] + tb["niit_pct"]
    entries = _entry_dates()

    roth_free, harvest, tax_locked = [], [], []
    for pos in p.get("positions", []):
        tk = (pos.get("ticker") or "").upper()
        price = pos.get("current_price")
        avg = pos.get("avg_cost")
        if not tk or not price or not avg or float(avg) <= 0:
            continue
        price, avg = float(price), float(avg)
        treatment, held_days = _treatment(entries.get(tk), ltcg_days)
        for split in (pos.get("accounts") or [{"type": pos.get("account"), "shares": pos.get("shares")}]):
            atype = (split.get("type") or "").lower()
            sh = float(split.get("shares") or 0)
            if sh <= 0 or atype == "agentic":
                continue
            value = sh * price
            gain = sh * (price - avg)
            if atype in ("roth", "roth_ira"):
                if gain > 50:  # only worth noting if there's a gain to shelter
                    roth_free.append({"ticker": tk, "value": round(value, 2),
                                      "gain": round(gain, 2),
                                      "note": "trim/rotate TAX-FREE (Roth lot)"})
                continue
            # taxable lot
            if gain < -50:
                harvest.append({"ticker": tk, "value": round(value, 2),
                                "loss": round(gain, 2),
                                "note": "harvestable loss — offsets realized gains"})
            elif gain >= _TAX_LOCKED_MIN_GAIN:
                # UNKNOWN holding period -> assume the CONSERVATIVE (higher STCG) drag
                # so the tax cost of trimming is never understated.
                drag = (ltcg_drag if treatment == "LTCG" else stcg_drag)
                tax = gain * drag / 100.0
                tax_locked.append({
                    "ticker": tk, "value": round(value, 2), "gain": round(gain, 2),
                    "treatment": treatment, "held_days": held_days,
                    "est_tax_if_sold": round(tax, 2), "drag_pct": round(drag, 1),
                    "note": (f"~${tax:,.0f} tax to trim ({treatment}"
                             + ("" if treatment != "UNKNOWN" else ", entry date unknown")
                             + ") — hold unless thesis broken"),
                })

    roth_free.sort(key=lambda x: -x["value"])
    harvest.sort(key=lambda x: x["loss"])           # biggest loss first
    tax_locked.sort(key=lambda x: -x["est_tax_if_sold"])

    roth_capacity = round(sum(x["value"] for x in roth_free), 2)
    harvest_total = round(sum(x["loss"] for x in harvest), 2)

    lines = ["Tax-aware rotation map (real book; Agentic excluded):"]
    lines.append(f"  ROTH (tax-free to rotate): ${roth_capacity:,.0f} across "
                 f"{len(roth_free)} names — raise cash HERE first.")
    if harvest:
        lines.append(f"  HARVEST (taxable losers): {len(harvest)} names, "
                     f"${abs(harvest_total):,.0f} of losses to offset gains: "
                     + ", ".join(f"{h['ticker']} (${h['loss']:,.0f})" for h in harvest[:5]))
    if tax_locked:
        lines.append("  TAX-LOCKED (taxable winners — costly to trim): "
                     + ", ".join(f"{t['ticker']} ~${t['est_tax_if_sold']:,.0f} tax"
                                 for t in tax_locked[:5]))
    lines.append("  Rule: raise cash from Roth + harvestable losers before trimming a "
                 "taxable winner; only sell a taxable winner if the thesis is broken.")

    return {
        "ok": True,
        "as_of": p.get("as_of"),
        "roth_free": roth_free,
        "harvest": harvest,
        "tax_locked": tax_locked,
        "roth_rotation_capacity": roth_capacity,
        "harvestable_loss_total": harvest_total,
        "summary": "\n".join(lines),
        "note": "Advisory after-tax map; read-only; the call is Alex's. Estimates use "
                "blended avg cost + IPS tax rates; entry-date-driven LT/ST where known.",
    }



# ════════════════════════════════════════════════════════════════
# ASSET-LOCATION X-RAY (2026-07-01) — the max-growth-at-33 tax lever.
# Over a 30-yr horizon, WHERE a compounder sits matters almost as much as which
# one you own: growth in the Roth compounds tax-FREE forever; the same growth
# taxable pays the full drag at the end. This composes the account splits with
# the velocity track and answers: are the FASTEST compounders in the tax-free
# wrapper, and where should the next Roth dollar go?
# DOCTRINE GUARDS: NEVER proposes a taxable sale to relocate (Law 12 — the tax
# cost of moving usually exceeds the location benefit; existing taxable lots
# stay put). The only levers surfaced are (a) NEW Roth dollars and (b) rotation
# INSIDE the Roth, which is zero-tax by definition. Advisory; the call is Alex's.
# ════════════════════════════════════════════════════════════════

def asset_location_xray() -> dict:
    """Velocity-weighted account-location read: what compounds where, the
    zero-tax Roth-internal upgrade, and the next-Roth-dollar target."""
    if WEALTH is None:
        return {"ok": False, "error": "wealth module not configured"}
    if COMPOUNDER is None:
        return {"ok": False, "error": "compounder module not configured"}
    try:
        p = WEALTH.get_portfolio()
    except Exception as e:
        return {"ok": False, "error": f"portfolio fetch failed: {e}"}
    if not p.get("ok"):
        return {"ok": False, "error": p.get("error", "portfolio unavailable / stale")}

    # account -> [(ticker, value)]
    buckets = {"roth": [], "taxable": []}
    for pos in p.get("positions", []):
        tk = (pos.get("ticker") or "").upper()
        price = pos.get("current_price")
        if not tk or not price:
            continue
        for split in (pos.get("accounts") or [{"type": pos.get("account"), "shares": pos.get("shares")}]):
            atype = (split.get("type") or "").lower()
            sh = float(split.get("shares") or 0)
            if sh <= 0 or atype == "agentic":
                continue
            key = "roth" if atype in ("roth", "roth_ira") else "taxable"
            buckets[key].append((tk, sh * float(price)))

    tickers = sorted({tk for arr in buckets.values() for tk, _v in arr})
    if not tickers:
        return {"ok": False, "error": "no roth/taxable positions found"}
    try:
        b = COMPOUNDER.compounder_score_batch(tickers, fresh=False)
        grades = {g["ticker"].upper(): g for g in (b.get("grades") or [])}
    except Exception as e:
        return {"ok": False, "error": f"grading failed: {e}"}

    def _cagr(tk):
        g = grades.get(tk) or {}
        if g.get("finviz_degraded"):
            return None            # junk data never weights a location verdict
        c = g.get("est_intrinsic_cagr_pct")
        return float(c) if isinstance(c, (int, float)) else None

    out_accts = {}
    for key, arr in buckets.items():
        total = sum(v for _t, v in arr)
        weighted, wsum = 0.0, 0.0
        rows = []
        for tk, v in arr:
            c = _cagr(tk)
            g = grades.get(tk) or {}
            rows.append({"ticker": tk, "value": round(v, 2),
                         "velocity_grade": g.get("velocity_grade"),
                         "est_cagr_pct": c})
            if c is not None:
                weighted += c * v
                wsum += v
        rows.sort(key=lambda r: -(r["est_cagr_pct"] if r["est_cagr_pct"] is not None else -1))
        out_accts[key] = {
            "total_value": round(total, 2),
            "weighted_est_cagr_pct": (round(weighted / wsum, 1) if wsum > 0 else None),
            "graded_share_pct": (round(wsum / total * 100, 0) if total > 0 else 0),
            "holdings": rows,
        }

    # Zero-tax internal lever: slowest Roth lot vs fastest name available to it.
    roth_rows = [r for r in out_accts["roth"]["holdings"] if r["est_cagr_pct"] is not None]
    tax_rows = [r for r in out_accts["taxable"]["holdings"] if r["est_cagr_pct"] is not None]
    rotation = None
    if roth_rows:
        slow = roth_rows[-1]
        pool = tax_rows + roth_rows
        fast = max(pool, key=lambda r: r["est_cagr_pct"])
        if fast["ticker"] != slow["ticker"] and (fast["est_cagr_pct"] or 0) > (slow["est_cagr_pct"] or 0) + 8:
            rotation = {
                "sell_in_roth": slow["ticker"], "buy_in_roth": fast["ticker"],
                "cagr_pickup_pct": round(fast["est_cagr_pct"] - slow["est_cagr_pct"], 1),
                "note": ("INSIDE the Roth this swap is ZERO tax: "
                         + slow["ticker"] + " (~" + str(round(slow["est_cagr_pct"])) + "%/yr) -> "
                         + fast["ticker"] + " (~" + str(round(fast["est_cagr_pct"])) + "%/yr). "
                         "Check thesis + price gates first."),
            }

    # Next Roth dollar: the fastest quality name in the graded set (quality floor B+).
    next_roth = None
    cands = [(tk, g) for tk, g in grades.items()
             if isinstance(g.get("est_intrinsic_cagr_pct"), (int, float))
             and (g.get("composite") or 0) >= 65 and not g.get("finviz_degraded")]
    if cands:
        tk, g = max(cands, key=lambda x: x[1]["est_intrinsic_cagr_pct"])
        next_roth = {"ticker": tk, "est_cagr_pct": g["est_intrinsic_cagr_pct"],
                     "quality": g.get("grade"),
                     "note": ("fastest quality compounder in the book — the next tax-free "
                              "dollar's default home (cross-check portfolio_plan for the "
                              "whole-book marginal dollar)")}

    notes = [
        ("LOCATION RULE (30-yr horizon): the fastest compounders belong in the Roth — "
         "their growth is never taxed. Existing TAXABLE lots stay put (Law 12: the tax "
         "cost of relocating usually exceeds the benefit); the levers are NEW Roth "
         "dollars and zero-tax rotation INSIDE the Roth."),
        ("CONTRIBUTION: confirm remaining Roth IRA contribution room for the year with "
         "the custodian — every contributed dollar buys ~30 years of tax-free "
         "compounding (income limits/backdoor mechanics are a CPA question)."),
    ]
    return {"ok": True, "accounts": out_accts, "roth_internal_rotation": rotation,
            "next_roth_dollar": next_roth, "notes": notes,
            "disclaimer": "Advisory location analysis, not tax advice. The call is Alex's."}


TAX_ROTATION_TOOL_IMPLS: dict[str, Callable] = {
    "asset_location_xray": asset_location_xray,
    "tax_aware_rotation": tax_aware_rotation,
}

TAX_ROTATION_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "asset_location_xray",
        "description": ("MAX-GROWTH TAX LEVER: velocity-weighted asset-LOCATION read across "
                        "Roth vs taxable — are the FASTEST compounders in the tax-free wrapper? "
                        "Returns per-account weighted est CAGR, the zero-tax Roth-internal "
                        "upgrade (slowest Roth lot -> fastest name, no tax by definition), and "
                        "the next-Roth-dollar target. NEVER proposes a taxable sale to relocate "
                        "(Law 12). Use for 'where should my Roth money go', 'is my Roth working "
                        "hard enough', 'asset location'. Advisory."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "tax_aware_rotation",
        "description": ("Map the AFTER-TAX cost of raising cash across the real book: "
                         "Roth lots (rotate tax-free), taxable losers (harvestable), and "
                         "taxable winners with big embedded gains (costly to trim, with "
                         "the $ tax estimate). Use before any trim/rotation/raise-cash "
                         "decision so capital is raised the tax-efficient way. Advisory; "
                         "excludes the Agentic sandbox."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]
