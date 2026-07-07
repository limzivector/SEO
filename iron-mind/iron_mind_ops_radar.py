"""iron_mind_ops_radar.py — proactive business radar for the ops agent.

Best-in-class gap #5 (proactive monitoring, not reactive) — the agent holds a live model of
the whole business and NUDGES before being asked, instead of waiting for a question. Composes
the CRM readers the ops agent already has (full CRM access, in-process): get_crm_snapshot +
get_ar_aging + get_jobs_schedule. Read-only synthesis — it flags what needs a human's eye and
pings Alex; it never acts (the autonomy gate governs any action that follows).

Fail-soft per reader: if one CRM read fails, the radar reports what it could and flags the
gap, never raises into the scheduler.
"""

from __future__ import annotations

try:
    import iron_mind_crm_ops as CRM
except Exception:
    CRM = None

# Thresholds for what's worth a nudge (governance, not hard limits).
_STALE_EST_WARN = 1        # any estimate sent >7d w/o approval -> follow up
_OVERDUE_WARN = 1          # any invoice >14d unpaid


def _call(fn_name, **kw):
    if CRM is None or not hasattr(CRM, fn_name):
        return {"ok": False, "error": f"{fn_name} unavailable"}
    try:
        return getattr(CRM, fn_name)(**kw)
    except Exception as e:
        return {"ok": False, "error": str(e)[:140]}


def ops_radar(brand: str = "all") -> dict:
    """Live business-state snapshot + prioritized flags needing attention. Composes the
    existing CRM readers. Returns {ok, brand, state, flags[], summary}."""
    snap = _call("get_crm_snapshot", brand=brand)
    aging = _call("get_ar_aging", brand=brand)
    jobs = _call("get_jobs_schedule", brand=brand, days=2)   # next 48h = the actionable window

    flags = []
    state = {}
    read_errors = []

    # ── AR: overdue + critical (60+ days) ────────────────────────────────────
    if snap.get("ok"):
        t = snap.get("totals", {}) or {}
        state["active_jobs"] = t.get("active_jobs")
        state["overdue_invoices"] = t.get("overdue_invoices")
        state["ar_total_usd"] = t.get("ar_total_usd")
        state["pending_estimates"] = t.get("pending_estimates")
        state["stale_estimates"] = t.get("stale_estimates")
        if (t.get("overdue_invoices") or 0) >= _OVERDUE_WARN:
            flags.append({"severity": "WARNING", "kind": "overdue_ar",
                          "detail": f"{t['overdue_invoices']} invoice(s) unpaid >14d "
                                    f"(${t.get('ar_total_usd', 0):,.0f} open) — chase payment."})
        if (t.get("stale_estimates") or 0) >= _STALE_EST_WARN:
            flags.append({"severity": "WARNING", "kind": "stale_estimates",
                          "detail": f"{t['stale_estimates']} estimate(s) sent >7d with no approval — follow up."})
    else:
        read_errors.append(f"snapshot: {snap.get('error')}")

    if aging.get("ok"):
        crit = ((aging.get("buckets") or {}).get("critical") or {})
        crit_usd = crit.get("total_usd") or 0
        state["ar_critical_usd"] = crit_usd
        if crit_usd > 0:
            flags.append({"severity": "CRITICAL", "kind": "ar_critical",
                          "detail": f"${crit_usd:,.0f} in invoices 60+ DAYS overdue — escalate before it's a write-off."})
    else:
        read_errors.append(f"aging: {aging.get('error')}")

    # ── Jobs in the next 48h: surface the scheduler's own flags (e.g. no crew) ─
    if jobs.get("ok"):
        state["jobs_next_48h"] = jobs.get("total_jobs")
        for jf in (jobs.get("flags") or []):
            txt = jf if isinstance(jf, str) else str(jf)
            flags.append({"severity": "WARNING", "kind": "job_readiness",
                          "detail": f"Upcoming job: {txt}"})
    else:
        read_errors.append(f"jobs: {jobs.get('error')}")

    if read_errors:
        flags.append({"severity": "WARNING", "kind": "radar_blind_spot",
                      "detail": "couldn't read part of the CRM: " + "; ".join(read_errors)[:200]})

    crit_n = sum(1 for f in flags if f["severity"] == "CRITICAL")
    return {"ok": True, "brand": brand, "state": state, "flags": flags,
            "critical": crit_n,
            "summary": ("all clear — nothing needs your eye" if not flags
                        else f"{crit_n} critical / {len(flags)-crit_n} to watch")}


def run_ops_radar_watchdog() -> dict:
    """Deterministic scheduled entry (direct-fn). Daily AM business sweep: ping Alex with the
    prioritized flags (CRITICAL louder), silent NO_ACTION when all clear."""
    rep = ops_radar("all")
    if not rep["flags"]:
        return {"ok": True, "summary": "ops radar clear"}
    try:
        import iron_mind_v6 as _V6
        icon = "🚨" if rep["critical"] else "📡"
        lines = "\n".join(f"• [{f['severity']}] {f['detail']}" for f in rep["flags"][:8])
        _V6.tg_send(f"{icon} Ops radar — {rep['summary']}:\n{lines}", tag="ops_radar")
    except Exception:
        pass
    return {"ok": False, "error": f"ops radar flags: {rep['summary']}"}


OPS_RADAR_TOOL_IMPLS = {"ops_radar": ops_radar}
OPS_RADAR_TOOL_SCHEMAS = [{
    "name": "ops_radar",
    "description": ("Proactive business radar — one live read of the whole Vector/BMG picture "
                    "(active jobs, AR + 60+day critical, overdue invoices, stale estimates, "
                    "next-48h job readiness) with prioritized flags of what needs attention. "
                    "Composes the CRM readers; read-only (it nudges, it doesn't act). Use to "
                    "answer 'how's the business / what needs me right now'."),
    "parameters": {"type": "object", "properties": {
        "brand": {"type": "string", "description": "all | vector | bmg (default all)"}
    }, "required": []}},
]


if __name__ == "__main__":
    import json
    print(json.dumps(ops_radar("all"), indent=2, default=str))
