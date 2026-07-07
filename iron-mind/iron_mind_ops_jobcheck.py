"""iron_mind_ops_jobcheck.py — job-integrity reconciler for the ops agent.

Alex's dream: the crew app must accurately reflect ALL jobs. Three sources have to agree —
the CALENDAR (Graph events, created on dispatch), the CRM `installations` table (the job
records), and the CREW APP (which reads installations). This cross-checks them and flags every
drift, so a job never silently falls between them and gets discovered cold in the field.

Composes existing readers (no prod deploy, pure CRM + calendar reads, in-process): crm_ops.
get_jobs_schedule (installs + its own dispatch_id/time flags) + msgraph.calendar_list_events.
Recognizes job POs via the tenant config (iron_mind_ops_tenant). Read-only; flags, never acts.
Conservative by design — only high-confidence drift (skips walkthroughs/non-job events) so it
never cries wolf. Daily watchdog pings only on drift, silent when the three sources agree.
"""

from __future__ import annotations

try:
    import iron_mind_crm_ops as CRM
except Exception:
    CRM = None
try:
    import iron_mind_msgraph as G
except Exception:
    G = None
import iron_mind_ops_tenant as T


def _po_from_subject(subject: str) -> str | None:
    """Dispatch event subjects are '{PO} | {Client} — {Service} | {Dealer}'. Pull the PO."""
    s = (subject or "").strip()
    if not s:
        return None
    head = s.split("|")[0].strip()
    tok = head.split()[0].strip() if head else ""
    return tok or None


def _events(account: str, days: int) -> list:
    if G is None or not hasattr(G, "calendar_list_events"):
        return []
    try:
        r = G.calendar_list_events(account, days_ahead=days)
        if not isinstance(r, dict) or not r.get("ok"):
            return []
        return r.get("events") or r.get("value") or r.get("data") or []
    except Exception:
        return []


def ops_jobcheck(brand: str = "all", days: int = 7) -> dict:
    """Reconcile calendar ↔ CRM installations ↔ crew app over the next `days`. Returns
    {ok, drift[], summary}. Fail-soft per source; ok stays True (reports what it could)."""
    drift = []
    read_errors = []

    # ── CRM installations (what the crew app shows) ───────────────────────────
    installs = []
    if CRM is not None:
        try:
            js = CRM.get_jobs_schedule(brand, days)
            if js.get("ok"):
                for day_rows in (js.get("by_date") or {}).values():
                    installs.extend(day_rows)
                # CRM-side drift, already computed by get_jobs_schedule (dispatch_id / time)
                for f in (js.get("flags") or []):
                    drift.append({"severity": "WARNING", "kind": "crm_incomplete", "detail": f})
            else:
                read_errors.append(f"jobs: {js.get('error')}")
        except Exception as e:
            read_errors.append(f"jobs: {str(e)[:100]}")

    install_pos = set()
    for row in installs:
        for po in (row.get("linked_pos") or []):
            if po:
                install_pos.add(str(po).upper())
        # crew can't run a job with no site address
        if not row.get("site_address"):
            po = (row.get("linked_pos") or ["?"])[0]
            drift.append({"severity": "WARNING", "kind": "no_address",
                          "detail": f"{po} ({row.get('client_company','?')}) on {row.get('scheduled_date','?')} "
                                    "has NO site address — crew can't navigate."})

    # ── Calendar (what's scheduled per the mailboxes) ─────────────────────────
    cal_pos = set()
    for acct in T.list_brands(in_scope_only=True):   # vector, bmg
        gacct = T.graph_account_for(acct)
        for e in _events(gacct, days):
            subj = (e.get("subject") if isinstance(e, dict) else "") or ""
            if "WALKTHROUGH" in subj.upper():
                continue   # walkthroughs aren't installs — not job drift
            po = _po_from_subject(subj)
            if po and T.resolve_brand_from_po(po):   # a recognized JOB po (tenant config)
                cal_pos.add(po.upper())

    # ── the key cross-check: a job on the CALENDAR but NOT in the CRM/crew app ─
    # (crew app reads installations, so these jobs are invisible to the crew).
    for po in sorted(cal_pos - install_pos):
        drift.append({"severity": "CRITICAL", "kind": "calendar_orphan",
                      "detail": f"{po} is on the calendar but has NO CRM installation — the crew app "
                                "won't show it; the crew won't see this job."})

    if read_errors:
        drift.append({"severity": "WARNING", "kind": "reconciler_blind_spot",
                      "detail": "couldn't read a source: " + "; ".join(read_errors)[:160]})

    crit = sum(1 for d in drift if d["severity"] == "CRITICAL")
    return {"ok": True, "brand": brand, "days": days,
            "installs_checked": len(installs), "calendar_jobs": len(cal_pos),
            "critical": crit, "drift": drift,
            "summary": ("calendar, CRM, and crew app all reconcile — no drift" if not drift
                        else f"{crit} critical / {len(drift)-crit} to fix")}


def run_ops_jobcheck_watchdog() -> dict:
    """Deterministic daily direct-fn. Pings Alex only on drift (CRITICAL louder), silent
    NO_ACTION when the three sources agree."""
    rep = ops_jobcheck("all", 7)
    if not rep["drift"]:
        return {"ok": True, "summary": "job integrity clean"}
    try:
        import iron_mind_v6 as _V6
        icon = "🚨" if rep["critical"] else "🗓️"
        lines = "\n".join(f"• [{d['severity']}] {d['detail']}" for d in rep["drift"][:10])
        _V6.tg_send(f"{icon} Job-integrity check — {rep['summary']}:\n{lines}", tag="ops_jobcheck")
    except Exception:
        pass
    return {"ok": False, "error": f"job drift: {rep['summary']}"}


OPS_JOBCHECK_TOOL_IMPLS = {"ops_jobcheck": ops_jobcheck}
OPS_JOBCHECK_TOOL_SCHEMAS = [{
    "name": "ops_jobcheck",
    "description": ("Job-integrity reconciler — cross-checks the calendar, the CRM installations, "
                    "and what the crew app shows, and flags drift: a job on the calendar with no CRM "
                    "record (crew app won't show it), an install with no calendar event (dispatch "
                    "incomplete), no scheduled time, or no site address. Read-only; conservative "
                    "(skips walkthroughs/non-job events). Use to answer 'does the crew app reflect "
                    "every job'."),
    "parameters": {"type": "object", "properties": {
        "brand": {"type": "string", "description": "all | vector | bmg (default all)"},
        "days": {"type": "integer", "description": "lookahead window (default 7)"},
    }, "required": []}},
]


if __name__ == "__main__":
    import json
    print(json.dumps(ops_jobcheck("all", 7), indent=2, default=str))
