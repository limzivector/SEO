"""iron_mind_ops_attribution.py — outcome attribution / self-scoring for the ops agent.

Best-in-class gap #4 (outcome loops + self-evaluation): the agent measures whether its work
actually LANDED — estimates it built/sent that got APPROVED, invoices it sent that got PAID —
instead of firing and forgetting. The last piece of the ops build.

Schema-precise (confirmed from the vector-crm source 2026-06-28, never guessed):
  estimates.status: won = {approved, accepted, won, converted}; lost = {rejected}; open = {sent, draft}
  invoices.status:  paid = {paid} (with paid_at timestamp); open = {sent, overdue, partial}; void excluded
Composes the same data layer crm_ops uses (iron_mind_supabase.supa_get + crm_ops._workspaces),
so it reads the live CRM in-process where the credentials live. Read-only; computes rates, never
acts. Fail-soft: a read error returns ok:False with the reason, never raises into the scheduler.
"""

from __future__ import annotations
from datetime import datetime, timezone, timedelta

EST_WON = {"approved", "accepted", "won", "converted"}
EST_LOST = {"rejected"}
EST_OPEN = {"sent", "draft"}
INV_PAID = {"paid"}
INV_OPEN = {"sent", "overdue", "viewed", "partial"}   # 'void'/'draft' excluded; 'viewed' IS open (2026-07-02)


def _supa():
    import iron_mind_supabase as S
    return S


def _workspaces(brand: str):
    import iron_mind_crm_ops as C
    return C._workspaces(brand)


def _rows(res):
    if isinstance(res, dict):
        return res.get("data") or res.get("rows") or []
    return res if isinstance(res, list) else []


def _cutoff_iso(window_days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=max(1, int(window_days)))).strftime("%Y-%m-%d")


def _days_between(a: str, b: str):
    try:
        da = datetime.fromisoformat(str(a).replace("Z", "+00:00"))
        db = datetime.fromisoformat(str(b).replace("Z", "+00:00"))
        return abs((db - da).days)
    except Exception:
        return None


def _age_days(iso):
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - d).days
    except Exception:
        return None


def _aging(open_rows):
    """Age-bucket a set of OPEN rows by created_at — the 'which is stalling' answer
    and the input a dunning / stale-estimate ladder keys off. Counts only (no $)."""
    b = {"d0_7": 0, "d8_14": 0, "d15_30": 0, "d31_60": 0, "d60_plus": 0}
    oldest = 0
    for x in open_rows:
        a = _age_days(x.get("created_at"))
        if a is None:
            continue
        oldest = max(oldest, a)
        if a <= 7:      b["d0_7"] += 1
        elif a <= 14:   b["d8_14"] += 1
        elif a <= 30:   b["d15_30"] += 1
        elif a <= 60:   b["d31_60"] += 1
        else:           b["d60_plus"] += 1
    return {"buckets": b, "oldest_days": oldest,
            "aged_31plus": b["d31_60"] + b["d60_plus"]}


def ops_attribution(window_days: int = 90, brand: str = "all") -> dict:
    """Did the agent's work land? Estimate approval/conversion + invoice collection over the
    window, read live from the CRM. Returns {ok, window_days, estimates{...}, invoices{...},
    summary}. ok:False (with reason) on a read failure — never a fabricated rate."""
    try:
        S = _supa()
        wss = _workspaces(brand)
    except Exception as e:
        return {"ok": False, "error": f"data layer unavailable: {str(e)[:120]}"}
    if not wss:
        return {"ok": False, "error": f"no workspaces for brand {brand!r}"}
    ws_filter = f"({','.join(wss)})"
    cutoff = _cutoff_iso(window_days)
    errors = []

    # ── estimates ────────────────────────────────────────────────────────────
    est = {}
    try:
        r = S.supa_get("estimates",
                       filter=f"workspace_id=in.{ws_filter}&created_at=gte.{cutoff}",
                       select="id,status,created_at")
        rows = _rows(r)
        won = sum(1 for x in rows if str(x.get("status", "")).lower() in EST_WON)
        lost = sum(1 for x in rows if str(x.get("status", "")).lower() in EST_LOST)
        open_rows = [x for x in rows if str(x.get("status", "")).lower() in EST_OPEN]
        opn = len(open_rows)
        decided = won + lost
        est = {
            "total": len(rows), "won": won, "lost": lost, "open": opn,
            "approval_rate_of_decided": (round(won / decided, 3) if decided else None),
            "win_rate_of_all": (round(won / (won + lost + opn), 3) if (won + lost + opn) else None),
            "open_aging": _aging(open_rows),   # sent-and-silent quotes -> stale-estimate ladder
        }
    except Exception as e:
        errors.append(f"estimates: {str(e)[:100]}")

    # ── invoices ─────────────────────────────────────────────────────────────
    inv = {}
    try:
        r = S.supa_get("invoices",
                       filter=f"workspace_id=in.{ws_filter}&created_at=gte.{cutoff}",
                       select="id,status,created_at,paid_at")
        rows = _rows(r)
        paid = [x for x in rows if str(x.get("status", "")).lower() in INV_PAID]
        open_rows = [x for x in rows if str(x.get("status", "")).lower() in INV_OPEN]
        opn = len(open_rows)
        denom = len(paid) + opn
        d2p = [d for d in (_days_between(x.get("created_at"), x.get("paid_at")) for x in paid) if d is not None]
        inv = {
            "total": len(rows), "paid": len(paid), "open": opn,
            "collection_rate": (round(len(paid) / denom, 3) if denom else None),
            "avg_days_to_pay": (round(sum(d2p) / len(d2p), 1) if d2p else None),   # DSO
            "open_aging": _aging(open_rows),   # the AR ladder input: how old are the unpaid
        }
    except Exception as e:
        errors.append(f"invoices: {str(e)[:100]}")

    if errors and not est and not inv:
        return {"ok": False, "error": "; ".join(errors)}

    ar = est.get("approval_rate_of_decided")
    cr = inv.get("collection_rate")
    summary = (f"est approval {ar*100:.0f}% of decided ({est.get('won')}/{est.get('won',0)+est.get('lost',0)}); "
               if ar is not None else "est: insufficient decided; ")
    summary += (f"invoice collection {cr*100:.0f}% ({inv.get('paid')}/{inv.get('paid',0)+inv.get('open',0)}), "
                f"DSO {inv.get('avg_days_to_pay')}d" if cr is not None else "invoices: insufficient")
    _ia = (inv.get("open_aging") or {}).get("aged_31plus") or 0
    _ea = (est.get("open_aging") or {}).get("aged_31plus") or 0
    if _ia or _ea:
        summary += f"; STALLING: {_ia} invoice(s) + {_ea} quote(s) aged 31d+"
    return {"ok": True, "window_days": window_days, "brand": brand,
            "estimates": est, "invoices": inv,
            "errors": errors, "summary": summary}


def run_ops_attribution_scoring() -> dict:
    """Deterministic weekly direct-fn. Computes + persists the scorecard; pings Alex ONLY on a
    clearly-bad signal with enough sample (collection <70% on >=5 invoices, or approval <40% on
    >=5 decided estimates) — otherwise silent NO_ACTION. Self-scoring, not noise."""
    import os, json
    rep = ops_attribution(90, "vecbmg")   # Stucco out of scope on the direct-fn path (no MCP firewall here)
    if not rep.get("ok"):
        return {"ok": False, "error": f"attribution read failed: {rep.get('error')}"}
    f = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ops_attribution_latest.json")
    # DRIFT: load the PRIOR persisted snapshot BEFORE overwriting, so the system
    # reports its own leaks moving (not just absolute thresholds).
    prior = {}
    try:
        prior = json.load(open(f, encoding="utf-8"))
    except Exception:
        prior = {}
    try:
        os.makedirs(os.path.dirname(f), exist_ok=True)
        json.dump(rep, open(f, "w", encoding="utf-8"), indent=2)
    except Exception:
        pass
    inv, est = rep.get("invoices", {}), rep.get("estimates", {})
    alerts = []
    cr, paidset = inv.get("collection_rate"), (inv.get("paid", 0) + inv.get("open", 0))
    if cr is not None and paidset >= 5 and cr < 0.70:
        alerts.append(f"invoice collection {cr*100:.0f}% (<70%) on {paidset} — AR is slipping")
    ar, decided = est.get("approval_rate_of_decided"), (est.get("won", 0) + est.get("lost", 0))
    if ar is not None and decided >= 5 and ar < 0.40:
        alerts.append(f"estimate approval {ar*100:.0f}% (<40%) on {decided} decided — quoting/conversion problem")
    # AGING: unpaid invoices / silent quotes rotting past 30 days = the real leak the
    # dunning + stale-estimate ladders exist to plug.
    inv_aged = ((inv.get("open_aging") or {}).get("aged_31plus") or 0)
    inv_oldest = ((inv.get("open_aging") or {}).get("oldest_days") or 0)
    if inv_aged >= 3:
        alerts.append(f"{inv_aged} unpaid invoice(s) aged 31+ days (oldest {inv_oldest}d) — needs a dunning touch")
    # Estimate aging is DATA-ONLY here (no alert, no follow-up sequence): Alex's directive is
    # chase invoices, never bug clients about quotes. The estimate-followup ladder was removed
    # 2026-07-02; only the AR dunning ladder is live. Alerts stay invoice-only in this module.
    # DSO creep vs the last run.
    dso, pdso = inv.get("avg_days_to_pay"), (prior.get("invoices") or {}).get("avg_days_to_pay")
    if isinstance(dso, (int, float)) and isinstance(pdso, (int, float)) and pdso > 0 and dso >= pdso + 5:
        alerts.append(f"DSO rising {pdso:.0f}d -> {dso:.0f}d — cash is arriving slower")
    # Collection drift vs the last run (a real drop even if still above the floor).
    pcr = (prior.get("invoices") or {}).get("collection_rate")
    if isinstance(cr, (int, float)) and isinstance(pcr, (int, float)) and cr <= pcr - 0.08:
        alerts.append(f"collection drifted {pcr*100:.0f}% -> {cr*100:.0f}% since last run")
    if alerts:
        try:
            import iron_mind_v6 as _V6
            _V6.tg_send("📉 Ops attribution — work isn't landing:\n• " + "\n• ".join(alerts), tag="ops_attribution")
        except Exception:
            pass
        # ok:True — this is a legitimate BUSINESS signal that we ALREADY pinged Alex about,
        # NOT a code failure. Returning ok:False made the scheduler re-surface it as a system
        # "[ERROR]" and double-notify (2026-07-02 fix).
        return {"ok": True, "alerted": True, "alerts": alerts,
                "summary": "AR/attribution alert sent to Alex: " + "; ".join(alerts)}
    return {"ok": True, "summary": rep["summary"]}


OPS_ATTRIBUTION_TOOL_IMPLS = {"ops_attribution": ops_attribution}
OPS_ATTRIBUTION_TOOL_SCHEMAS = [{
    "name": "ops_attribution",
    "description": ("Outcome self-scoring: did the agent's work LAND? Estimate approval/conversion "
                    "rate + invoice collection rate + avg days-to-pay over the window, read live "
                    "from the CRM (schema-precise). Read-only; computes rates, never fabricates one "
                    "(read failure returns ok:false). Use to answer 'is the ops work actually "
                    "converting and getting paid'."),
    "parameters": {"type": "object", "properties": {
        "window_days": {"type": "integer", "description": "lookback window (default 90)"},
        "brand": {"type": "string", "description": "all | vector | bmg (default all)"},
    }, "required": []}},
]


if __name__ == "__main__":
    import json
    print(json.dumps(ops_attribution(90, "all"), indent=2, default=str))
