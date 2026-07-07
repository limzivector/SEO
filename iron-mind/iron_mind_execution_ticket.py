"""
iron_mind_execution_ticket.py — turn a verdict into a zero-friction MANUAL order ticket.

The duo produces great calls; the gap to actually compounding is the manual step between
"BUY META" and the order being placed in Robinhood. Real accounts are WALLED by design
(no order tool — survival gate), so this does NOT and CANNOT place or pre-fill an order.
What it does: compute the exact, deterministic order spec from the LIVE book so Alex's
manual execution is mechanical (no math, no second-guessing):
  - exact $ size (from target weight vs current weight, off live household value)
  - share count + a price-protected marketable-LIMIT guide (not a naked market order)
  - which account / tax route to use, surfaced as OPTIONS (Roth-first), never a silent
    tax decision — the routing facts are presented; Alex/​the brain owns the call
  - the kill-trigger, carried onto the ticket so the exit is armed from entry

Reuses the live engines (wealth.get_household, tax_rotation.tax_aware_rotation, live
prices). Read-only. Fail-soft: returns a clear error, never raises.

Public: build_execution_ticket(ticker, action, target_weight_pct|dollar_amount, ...)
Registration: TICKET_TOOL_IMPLS / TICKET_TOOL_SCHEMAS
"""
from __future__ import annotations

_LOG = print
_BUY = {"BUY", "ADD", "ACCUMULATE", "START"}
_SELL = {"SELL", "TRIM", "EXIT", "PRUNE"}


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


# ── pure math (unit-tested) ───────────────────────────────────────────────────

def compute_sizing(action: str, current_value: float, household_invested: float,
                   price: float | None, target_weight_pct: float | None,
                   dollar_amount: float | None) -> dict:
    """Deterministic $ delta + shares + marketable-limit from live inputs. Pure."""
    action = (action or "").upper()
    side = "buy" if action in _BUY else ("sell" if action in _SELL else "")
    if not side:
        return {"ok": False, "error": f"action must be one of {sorted(_BUY|_SELL)}"}
    # dollar_amount wins; else derive from target weight vs current.
    if dollar_amount is not None:
        delta = abs(float(dollar_amount))
        target_value = current_value + (delta if side == "buy" else -delta)
    elif target_weight_pct is not None and household_invested > 0:
        target_value = float(target_weight_pct) / 100.0 * household_invested
        delta = target_value - current_value          # signed
        # sanity: a BUY should raise the position, a SELL should lower it
        if side == "buy" and delta <= 0:
            return {"ok": False, "error": f"target {target_weight_pct}% <= current weight; a BUY would reduce — check the call"}
        if side == "sell" and delta >= 0:
            return {"ok": False, "error": f"target {target_weight_pct}% >= current weight; a SELL would add — check the call"}
        delta = abs(delta)
    else:
        return {"ok": False, "error": "need target_weight_pct or dollar_amount"}

    out = {"ok": True, "side": side, "dollar_delta": round(delta, 2),
           "target_value": round(target_value, 2)}
    if price and price > 0:
        out["shares"] = round(delta / price, 4)
        # price-protected marketable LIMIT: cross the spread by ~0.5%, never naked market
        buf = 1.005 if side == "buy" else 0.995
        out["limit_price"] = round(price * buf, 2)
        out["ref_price"] = round(price, 2)
    else:
        out["shares"] = None
        out["limit_price"] = None
        out["note_price"] = "no live price — fetch before placing"
    return out


# ── live ticket build ─────────────────────────────────────────────────────────

def _household():
    import iron_mind_wealth as W
    return W.get_household()


def _live_price(ticker: str):
    try:
        import iron_mind_grade_tracker as GT
        return GT._live_price(ticker)
    except Exception:
        return None


def build_execution_ticket(ticker: str, action: str, *,
                           target_weight_pct: float | None = None,
                           dollar_amount: float | None = None,
                           kill_trigger: str = "", horizon_days: int = 90) -> dict:
    """Compose a deterministic, copy-ready MANUAL order ticket from the live book.
    Real accounts are walled — this prices and routes the order, it does NOT place it."""
    ticker = (ticker or "").upper().strip()
    action = (action or "").upper().strip()
    if not ticker or action not in (_BUY | _SELL):
        return {"ok": False, "error": f"ticker + action ({sorted(_BUY|_SELL)}) required"}
    try:
        hh = _household()
    except Exception as e:
        return {"ok": False, "error": f"household unavailable: {e}"}
    if not hh or not hh.get("ok", True):
        return {"ok": False, "error": "could not read the live book"}

    positions = hh.get("positions", []) or []
    total = float(hh.get("household_invested") or 0)
    pos = next((p for p in positions if p.get("ticker") == ticker), None)
    current_value = float(pos.get("value") or 0) if pos else 0.0      # coerce None (never raise)
    current_weight = float(pos.get("weight_pct") or 0) if pos else 0.0
    held_in = pos.get("accounts", []) if pos else []
    price = (pos.get("price") if pos and pos.get("price") else None) or _live_price(ticker)

    sizing = compute_sizing(action, current_value, total, price,
                            target_weight_pct, dollar_amount)
    if not sizing.get("ok"):
        return sizing

    # tax routing — present OPTIONS, never a silent tax decision
    routing = {}
    try:
        import iron_mind_tax_rotation as TR
        tb = TR.tax_aware_rotation() or {}
        routing["roth_free"] = [r.get("ticker") for r in (tb.get("roth_free") or [])][:8]
        routing["harvest"] = [r.get("ticker") for r in (tb.get("harvest") or [])][:8]
    except Exception:
        pass
    side = sizing["side"]
    if side == "buy":
        route = ("Roth-first: fund by rotating a Roth holding (0% tax) if one is "
                 "redundant, else new contribution. AVOID selling a taxable winner to "
                 "fund (realizes gains).")
    else:  # sell/trim
        if any("Roth" in a for a in held_in):
            route = "Held in Roth — trim THERE first (0% tax, no lot selection needed)."
        else:
            unreal = pos.get("unrealized_pct") if pos else None
            route = ("Taxable lot — prefer long-term shares; "
                     + (f"position is {unreal:+.0f}% so a sale realizes gains (mind STCG vs LTCG)."
                        if isinstance(unreal, (int, float)) and unreal > 0
                        else "harvestable if at a loss."))
    routing["recommended"] = route

    ticket = {
        "ok": True, "ticker": ticker, "action": action, "side": side,
        "current_weight_pct": round(current_weight, 2),
        "current_value": round(current_value, 2),
        "household_invested": round(total, 2),
        "held_in": held_in,
        "dollar_delta": sizing["dollar_delta"],
        "shares": sizing.get("shares"),
        "ref_price": sizing.get("ref_price"),
        "limit_price": sizing.get("limit_price"),
        "target_weight_pct": target_weight_pct,
        "kill_trigger": kill_trigger or "(none set — set one before entry)",
        "horizon_days": horizon_days,
        "routing": routing,
        "execution_note": ("MANUAL — place this yourself in Robinhood. Real accounts are "
                           "walled (no auto-order). Price-protected marketable LIMIT, not market."),
    }
    ticket["ticket_text"] = _format(ticket)
    return ticket


def _format(t: dict) -> str:
    sh = f"{t['shares']} sh" if t.get("shares") else "(size by $)"
    lim = f"@ limit ${t['limit_price']} (ref ${t['ref_price']})" if t.get("limit_price") else "(fetch live price)"
    return (
        f"ORDER TICKET — {t['action']} {t['ticker']}\n"
        f"  size: ${t['dollar_delta']:,} ({sh}) {lim}\n"
        f"  weight: {t['current_weight_pct']}%"
        + (f" -> {t['target_weight_pct']}%" if t.get('target_weight_pct') is not None else "")
        + f"  (book ${t['household_invested']:,})\n"
        f"  held in: {', '.join(t['held_in']) or 'none yet'}\n"
        f"  route: {t['routing'].get('recommended','')}\n"
        f"  kill-trigger: {t['kill_trigger']}\n"
        f"  {t['execution_note']}"
    )


def _tool_build_ticket(**kw) -> dict:
    return build_execution_ticket(
        ticker=str(kw.get("ticker", "")), action=str(kw.get("action", "")),
        target_weight_pct=kw.get("target_weight_pct"),
        dollar_amount=kw.get("dollar_amount"),
        kill_trigger=str(kw.get("kill_trigger", "")),
        horizon_days=int(kw.get("horizon_days", 90) or 90))


TICKET_TOOL_IMPLS = {"build_execution_ticket": _tool_build_ticket}

TICKET_TOOL_SCHEMAS = [
    {"name": "build_execution_ticket",
     "description": ("Turn a reconciled verdict into a deterministic, copy-ready MANUAL order "
                     "ticket from the LIVE book: exact $ size (target weight vs current), share "
                     "count, a price-protected marketable-LIMIT guide, the tax-routing options "
                     "(Roth-first), and the kill-trigger. Use when surfacing an actionable BUY/"
                     "ADD/TRIM/SELL so Alex's manual execution is mechanical. Read-only — it "
                     "PRICES and ROUTES the order, it does NOT place it (real accounts are walled)."),
     "parameters": {"type": "object", "properties": {
         "ticker": {"type": "string"},
         "action": {"type": "string", "enum": ["BUY", "ADD", "TRIM", "SELL"]},
         "target_weight_pct": {"type": "number", "description": "Target % of invested book; sizes the $ delta vs current weight."},
         "dollar_amount": {"type": "number", "description": "Explicit $ size (overrides target_weight_pct)."},
         "kill_trigger": {"type": "string", "description": "The exit condition, carried onto the ticket."},
         "horizon_days": {"type": "integer", "description": "Default 90."},
     }, "required": ["ticker", "action"]}},
]


if __name__ == "__main__":
    import json
    # pure-math smoke (no live book)
    print(json.dumps(compute_sizing("BUY", 5000, 100000, 200.0, 8.0, None), indent=2))
