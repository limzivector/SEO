"""
iron_mind_crm_ops.py — Phase 2A.54: CRM Operations Intelligence

Pre-built queries that replace 3-5 raw supa_get calls with a single,
context-rich response. Gives Iron Mind instant situational awareness
for Vector and BMG without composing SQL manually.

Five tools:
  get_crm_snapshot   — full current state: active jobs + AR + pending estimates
  get_ar_aging       — AR aging buckets with per-dealer breakdown
  get_jobs_schedule  — calendar view: jobs in next N days
  get_pending_estimates — estimates in draft/sent awaiting action
  get_dealer_scorecard  — per-dealer: volume, AR balance, response rate

All tools accept brand= "vector" | "bmg" | "all" (default).
Uses iron_mind_supabase directly — no extra dependencies.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

# Dealer-name canonicalizer: dealers are entered inconsistently across the invoices vs
# installations tables (e.g. 'Corporate Facility Solutions (CFS)' vs 'Corporate Facility
# Solutions'; 'United Interiors Inc.' vs 'United Interiors'). We NEVER merge AR by this
# (money stays keyed by the exact invoice name); it is used ONLY to LINK a dealer's jobs
# to its AR row. Case + whitespace + trailing '(...)' + trailing legal suffix.
_LEGAL_SFX = re.compile(r"[\s,]+(inc|llc|l\.l\.c\.|co|corp|corporation|ltd|company)\.?$", re.I)


def _canon_dealer(name: str) -> str:
    s = re.sub(r"\s*\([^)]*\)\s*$", "", (name or "").strip())   # strip ONE trailing (...)
    s = _LEGAL_SFX.sub("", s).strip()
    return re.sub(r"\s+", " ", s).lower()


# Test-data hygiene: rows whose client is an obvious test placeholder must never pollute
# real AR / job / estimate numbers (2026-07-02: a 'ZZ TEST CLIENT - DO NOT USE' invoice
# was carrying open AR). Mirrors the dunning smoketest exclusion, broadened.
_TEST_CLIENT_RE = re.compile(r"(test client|do not use|__smoketest__|zz\s*test)", re.I)


def _is_test_client(row: dict) -> bool:
    return (bool(_TEST_CLIENT_RE.search(str(row.get("client_company") or "")))
            or str(row.get("client_email") or "").lower() == "smoketest@example.invalid")


def _drop_test(rows):
    return [r for r in rows if not _is_test_client(r)]


# Explicit dealer aliases for cases NO safe heuristic can resolve — chiefly ACRONYMS
# ('Source COI' == 'Source Creative Office Interiors', COI = Creative Office Interiors).
# Keyed by canonical form (_canon_dealer output) -> canonical DISPLAY name. Whole-name
# match only, so 'Academy Fire (Source COI)' (a different end-client entity) is untouched.
# Deterministic + curated (zero wrong-merge risk); the DURABLE fix is canonical dealer
# names in the CRM. Extend as new variants surface.
_DEALER_ALIASES = {
    "source coi": "Source Creative Office Interiors",
}


def _resolve_dealer_name(name: str) -> str:
    """Map a known dealer-name variant to its canonical display name (whole-name match)."""
    return _DEALER_ALIASES.get(_canon_dealer(name), name)

# ── Workspace routing ────────────────────────────────────────────────────────

_BRAND_WORKSPACES_CACHE = {}
_WS_LABEL_CACHE = {}
_DYNAMIC_INIT_DONE = False

def _init_dynamic_mappings():
    global _BRAND_WORKSPACES_CACHE, _WS_LABEL_CACHE, _DYNAMIC_INIT_DONE
    if _DYNAMIC_INIT_DONE:
        return
    try:
        # Load backward-compatible defaults
        vec_ops = "11111111-1111-4111-8111-111111111111"
        vec_sales = "44444444-4444-4444-8444-444444444444"
        bmg_ws = "33333333-3333-4333-8333-333333333333"
        stu_ws = "22222222-2222-4222-8222-222222222222"

        _WS_LABEL_CACHE.update({
            vec_ops: "vector",
            vec_sales: "vector",
            bmg_ws: "bmg",
            stu_ws: "stucco"
        })
        _BRAND_WORKSPACES_CACHE.update({
            "vector": [vec_ops, vec_sales],
            "bmg": [bmg_ws],
            "stucco": [stu_ws],
            "vecbmg": [vec_ops, vec_sales, bmg_ws],  # Vector + BMG ONLY -- never Stucco
            # 'all' = all IN-SCOPE brands. This agent has ZERO Stucco scope, so 'all' must
            # NEVER include Stucco — otherwise every aggregate read leaks Stucco on the direct
            # (non-MCP) path. (2026-07-02 audit: proactive_crm_signal passes brand='all'.)
            "all": [vec_ops, vec_sales, bmg_ws],
        })
        
        S = _supa()
        res = S.supa_get("brand_configs", select="*,businesses(*)")
        if res.get("ok"):
            rows = res.get("rows", [])
            wss_all = {vec_ops, vec_sales, bmg_ws, stu_ws}
            for r in rows:
                short_code = r.get("short_code", "").lower()
                biz = r.get("businesses")
                if biz:
                    if isinstance(biz, list):
                        biz = biz[0]
                    ws_id = biz.get("workspace_id")
                    if ws_id:
                        wss_all.add(ws_id)
                        _WS_LABEL_CACHE[ws_id] = short_code
                        brand_name = "vector" if short_code == "vec" else short_code
                        if brand_name not in _BRAND_WORKSPACES_CACHE:
                            _BRAND_WORKSPACES_CACHE[brand_name] = []
                        if ws_id not in _BRAND_WORKSPACES_CACHE[brand_name]:
                            _BRAND_WORKSPACES_CACHE[brand_name].append(ws_id)
            
            # BOTH 'all' and 'vecbmg' exclude Stucco: this agent is Vector+BMG only, so an
            # aggregate scope must never sweep in Stucco rows (2026-07-02 Stucco-leak fix).
            _BRAND_WORKSPACES_CACHE["vecbmg"] = [w for w in wss_all if w != stu_ws]
            _BRAND_WORKSPACES_CACHE["all"] = [w for w in wss_all if w != stu_ws]
            _DYNAMIC_INIT_DONE = True
    except Exception as e:
        _LOG(f"[CRM_OPS] Error initializing dynamic mappings: {e}")

class DynamicBrandWorkspacesDict(dict):
    def __getitem__(self, key):
        _init_dynamic_mappings()
        b = str(key).lower().strip()
        if b == "vector":
            return _BRAND_WORKSPACES_CACHE.get("vector") or _BRAND_WORKSPACES_CACHE.get("vec") or ["11111111-1111-4111-8111-111111111111", "44444444-4444-4444-8444-444444444444"]
        return _BRAND_WORKSPACES_CACHE.get(b) or _BRAND_WORKSPACES_CACHE.get("all") or ["11111111-1111-4111-8111-111111111111", "44444444-4444-4444-8444-444444444444", "33333333-3333-4333-8333-333333333333"]

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

class DynamicWsLabelDict(dict):
    def __getitem__(self, key):
        _init_dynamic_mappings()
        k = str(key).lower().strip()
        return _WS_LABEL_CACHE.get(k) or "?"

    def get(self, key, default=None):
        _init_dynamic_mappings()
        k = str(key).lower().strip()
        return _WS_LABEL_CACHE.get(k, default)

BRAND_WORKSPACES = DynamicBrandWorkspacesDict()
WS_LABEL = DynamicWsLabelDict()

_LOG = print


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


def _workspaces(brand: str) -> list[str]:
    b = (brand or "all").lower().strip()
    return BRAND_WORKSPACES.get(b, BRAND_WORKSPACES["all"])


def _today() -> str:
    return datetime.now(PACIFIC).date().isoformat()


def _days_ago(n: int) -> str:
    return (datetime.now(PACIFIC).date() - timedelta(days=n)).isoformat()


def _days_ahead(n: int) -> str:
    return (datetime.now(PACIFIC).date() + timedelta(days=n)).isoformat()


def _age_days(iso_str: str) -> int:
    """Days since an ISO date string."""
    try:
        d = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).date()
        return (datetime.now(PACIFIC).date() - d).days
    except Exception:
        return -1


def _supa():
    """Lazy import to avoid circular imports."""
    import iron_mind_supabase as S
    return S


# Canonical OPEN-invoice statuses (money still owed): every AR / dunning tool MUST
# count all of these. 'sent' alone was the 2026-07-02 stress-test bug — it dropped
# overdue+viewed+partial (~90% of real AR). 'void'/'paid'/'draft' are NOT open.
# (Note: some 'void' rows carry a stray balance_due>0 — a CRM data-hygiene issue —
#  so we scope by STATUS, never by balance_due>0 alone.)
OPEN_INVOICE_STATUSES = ("sent", "overdue", "viewed", "partial")
_OPEN_INV_IN = "in.(" + ",".join(OPEN_INVOICE_STATUSES) + ")"

# In-flight ESTIMATE statuses (not yet approved/rejected/expired). 'viewed' is the biggest
# bucket (client opened it, hasn't decided) — filtering to (draft,sent) dropped ~90% of the
# pipeline (2026-07-02 audit). 'draft' = not sent; 'sent'/'viewed' = with the client.
OPEN_ESTIMATE_STATUSES = ("draft", "sent", "viewed")
_OPEN_EST_IN = "in.(" + ",".join(OPEN_ESTIMATE_STATUSES) + ")"
_WITH_CLIENT_EST_IN = "in.(sent,viewed)"   # sent-or-viewed: the stale-estimate risk set


# ── Snapshot slim-pass keys ──────────────────────────────────────────────────
# get_crm_snapshot is a triage view. Full detail lives in the drill-down tools
# (get_ar_aging, get_pending_estimates). Only critical identifiers travel in
# the snapshot payload to reduce LLM context overhead.
_SNAP_JOB_KEYS = frozenset({
    "id", "linked_pos", "client_company", "status",
    "scheduled_date", "scheduled_time", "_brand",
})
_SNAP_INV_KEYS = frozenset({
    "id", "doc_number", "client_company",
    "balance_due", "due_date", "_brand",
})
_SNAP_EST_KEYS = frozenset({
    "id", "doc_number", "client_company",
    "total", "status", "_brand",
})


def _slim_rows(rows: list, keep: frozenset) -> list:
    """Return rows with only the specified keys. No data is deleted from the
    source — full records remain available via drill-down tool calls."""
    return [{k: v for k, v in r.items() if k in keep} for r in rows]


# ════════════════════════════════════════════════════════════════════════════
# TOOL 1 — get_crm_snapshot
# ════════════════════════════════════════════════════════════════════════════

def get_crm_snapshot(brand: str = "all") -> dict:
    """
    Single-call CRM situational awareness for Vector/BMG.

    Returns:
      - active_jobs: jobs scheduled today + next 7 days
      - overdue_ar: invoices with balance_due > 0, sent > 14 days ago
      - pending_estimates: estimates in draft/sent state
      - stale_estimates: sent estimates > 7 days with no approval
      - totals: job count, AR total, estimate total
    """
    S = _supa()
    wss = _workspaces(brand)
    ws_filter = f"({','.join(wss)})"
    today = _today()
    week_out = _days_ahead(7)
    ar_cutoff = _days_ago(14)  # invoices older than 14 days
    stale_cutoff = _days_ago(7)

    # Active jobs: scheduled today through 7 days out
    jobs_r = S.supa_get(
        "installations",
        filter=f"workspace_id=in.{ws_filter}&scheduled_date=gte.{today}&scheduled_date=lte.{week_out}&status=neq.cancelled",
        select="id,workspace_id,linked_pos,project_name,client_company,status,scheduled_date,scheduled_time,site_city,dispatch_id",
        order="scheduled_date.asc",
        limit=100,
    )

    # Open AR: ALL money-owed invoices (sent/overdue/viewed/partial) — not just 'sent'.
    # Pull enough to total the real book; the display list is capped to the worst rows below.
    ar_r = S.supa_get(
        "invoices",
        filter=f"workspace_id=in.{ws_filter}&status={_OPEN_INV_IN}",
        select="id,workspace_id,doc_number,client_company,client_email,total_amount,balance_due,due_date,created_at,status",
        order="created_at.asc",
        limit=300,
    )

    # Pending estimates: draft/sent/VIEWED (in-flight), not approved/rejected/expired.
    est_r = S.supa_get(
        "estimates",
        filter=f"workspace_id=in.{ws_filter}&status={_OPEN_EST_IN}",
        select="id,workspace_id,doc_number,client_company,client_email,project_name,total,status,created_at,reference_number",
        order="created_at.desc",
        limit=500,
    )

    # Build output — FAIL LOUD: a failed pull must not masquerade as "all clear" (empty).
    errors = []
    if not jobs_r.get("ok"):
        errors.append(f"jobs: {jobs_r.get('error', 'read failed')}")
    if not ar_r.get("ok"):
        errors.append(f"invoices: {ar_r.get('error', 'read failed')}")
    if not est_r.get("ok"):
        errors.append(f"estimates: {est_r.get('error', 'read failed')}")
    jobs = _drop_test(jobs_r.get("rows", []) if jobs_r.get("ok") else [])
    invoices = _drop_test(ar_r.get("rows", []) if ar_r.get("ok") else [])
    estimates = _drop_test(est_r.get("rows", []) if est_r.get("ok") else [])

    # Label brand on each row
    for row in jobs + invoices + estimates:
        row["_brand"] = WS_LABEL.get(row.get("workspace_id", ""), "?")

    stale_ests = [e for e in estimates
                  if e.get("status") in ("sent", "viewed")
                  and _age_days(e.get("created_at", "")) >= 7]

    # Total the FULL open book; show only the worst (oldest) rows to keep context tight.
    ar_total = sum(float(r.get("balance_due") if r.get("balance_due") is not None
                         else (r.get("total_amount") or 0))
                   for r in invoices)
    inv_worst = sorted(invoices, key=lambda r: _age_days(r.get("created_at", "")), reverse=True)
    _AR_SHOW = 15
    # 'overdue' for the radar's purposes = open + aged past the 14-day mark (kept as a
    # stable totals key so iron_mind_ops_radar keeps flagging on the RIGHT, full row set).
    overdue_14d = sum(1 for r in invoices if _age_days(r.get("created_at", "")) > 14)

    stale_worst = sorted(stale_ests, key=lambda e: _age_days(e.get("created_at", "")), reverse=True)
    _EST_SHOW = 15

    return {
        "ok": True,
        "brand": brand,
        "as_of": today,
        "open_statuses": list(OPEN_INVOICE_STATUSES),
        "partial": bool(errors),          # True = at least one pull failed; numbers are INCOMPLETE
        "errors": errors,                 # never silently report a failed pull as "all clear"
        "active_jobs":       _slim_rows(jobs, _SNAP_JOB_KEYS),
        "open_ar":           _slim_rows(inv_worst[:_AR_SHOW], _SNAP_INV_KEYS),      # worst 15; totals cover ALL
        "pending_estimates": _slim_rows(estimates[:_EST_SHOW], _SNAP_EST_KEYS),     # capped; totals cover ALL
        "stale_estimates":   _slim_rows(stale_worst[:_EST_SHOW], _SNAP_EST_KEYS),
        "totals": {
            "active_jobs": len(jobs),
            "open_invoices": len(invoices),
            "overdue_invoices": overdue_14d,   # open & >14d — stable key for ops_radar
            "ar_total_usd": round(ar_total, 2),
            "ar_rows_shown": min(_AR_SHOW, len(invoices)),
            "ar_truncated_pull": len(invoices) >= 300,
            "pending_estimates": len(estimates),
            "stale_estimates": len(stale_ests),
        },
    }


# ════════════════════════════════════════════════════════════════════════════
# TOOL 2 — get_ar_aging
# ════════════════════════════════════════════════════════════════════════════

def get_ar_aging(brand: str = "all") -> dict:
    """
    AR aging analysis for Vector/BMG.

    Buckets: current (0-14 days), aging (14-30), overdue (30-60), critical (60+).
    Includes per-client breakdown so Alex can prioritize follow-ups.
    """
    S = _supa()
    wss = _workspaces(brand)
    ws_filter = f"({','.join(wss)})"

    r = S.supa_get(
        "invoices",
        filter=f"workspace_id=in.{ws_filter}&status={_OPEN_INV_IN}",
        select="id,workspace_id,doc_number,client_company,client_email,total_amount,balance_due,due_date,created_at,status",
        order="created_at.asc",
        limit=500,
    )

    if not r.get("ok"):
        return r

    rows = _drop_test(r.get("rows", []))
    truncated = len(rows) >= 500
    buckets = {"current_0_14": [], "aging_14_30": [], "overdue_30_60": [], "critical_60plus": []}

    for row in rows:
        age = _age_days(row.get("created_at", ""))
        row["_age_days"] = age
        row["_brand"] = WS_LABEL.get(row.get("workspace_id", ""), "?")
        amount = float(row.get("balance_due") if row.get("balance_due") is not None
                       else (row.get("total_amount") or 0))
        row["_amount"] = amount
        if age < 14:
            buckets["current_0_14"].append(row)
        elif age < 30:
            buckets["aging_14_30"].append(row)
        elif age < 60:
            buckets["overdue_30_60"].append(row)
        else:
            buckets["critical_60plus"].append(row)

    def _bucket_summary(rows_list: list) -> dict:
        total = sum(r["_amount"] for r in rows_list)
        return {
            "count": len(rows_list),
            "total_usd": round(total, 2),
            "items": [
                {
                    "doc": r.get("doc_number"),
                    "client": r.get("client_company"),
                    "amount": r["_amount"],
                    "age_days": r["_age_days"],
                    "brand": r["_brand"],
                    "due_date": r.get("due_date"),
                }
                for r in rows_list
            ],
        }

    grand_total = sum(r["_amount"] for r in rows)

    return {
        "ok": True,
        "brand": brand,
        "as_of": _today(),
        "open_statuses": list(OPEN_INVOICE_STATUSES),
        "grand_total_usd": round(grand_total, 2),
        "total_open_invoices": len(rows),
        "truncated": truncated,  # True if >=500 open invoices exist (raise limit / paginate)
        "buckets": {k: _bucket_summary(v) for k, v in buckets.items()},
    }


# ════════════════════════════════════════════════════════════════════════════
# TOOL 3 — get_jobs_schedule
# ════════════════════════════════════════════════════════════════════════════

def get_jobs_schedule(brand: str = "all", days: int = 7) -> dict:
    """
    Jobs scheduled in the next N days for Vector/BMG.

    Groups by date so Alex can see each day's workload at a glance.
    Flags jobs missing dispatch_id (no calendar event linked) and jobs
    with no scheduled_time (incomplete dispatch).
    """
    S = _supa()
    wss = _workspaces(brand)
    ws_filter = f"({','.join(wss)})"
    today = _today()
    end = _days_ahead(days)

    r = S.supa_get(
        "installations",
        filter=f"workspace_id=in.{ws_filter}&scheduled_date=gte.{today}&scheduled_date=lte.{end}&status=neq.cancelled",
        select="id,workspace_id,linked_pos,project_name,client_company,status,scheduled_date,scheduled_time,site_address,site_city,dispatch_id,notes",
        order="scheduled_date.asc,scheduled_time.asc",
        limit=200,
    )

    if not r.get("ok"):
        return r

    rows = r.get("rows", [])
    by_date: dict = {}
    flags = []

    for row in rows:
        row["_brand"] = WS_LABEL.get(row.get("workspace_id", ""), "?")
        d = row.get("scheduled_date", "unknown")
        by_date.setdefault(d, []).append(row)
        if not row.get("dispatch_id"):
            flags.append(f"{(row.get('linked_pos') or ['?'])[0]} — no calendar event (dispatch_id missing)")
        if not row.get("scheduled_time"):
            flags.append(f"{(row.get('linked_pos') or ['?'])[0]} — no scheduled time")

    return {
        "ok": True,
        "brand": brand,
        "range": f"{today} to {end}",
        "total_jobs": len(rows),
        "by_date": by_date,
        "flags": flags,
    }


# ════════════════════════════════════════════════════════════════════════════
# TOOL 4 — get_pending_estimates
# ════════════════════════════════════════════════════════════════════════════

def get_pending_estimates(brand: str = "all") -> dict:
    """
    Estimates awaiting action for Vector/BMG.

    Surfaces:
      - draft: created but not yet sent to dealer
      - sent: sent to dealer, awaiting approval
      - stale: sent > 7 days with no approval (need follow-up)
    """
    S = _supa()
    wss = _workspaces(brand)
    ws_filter = f"({','.join(wss)})"

    r = S.supa_get(
        "estimates",
        filter=f"workspace_id=in.{ws_filter}&status={_OPEN_EST_IN}",  # draft+sent+VIEWED (was draft,sent)
        select="id,workspace_id,doc_number,client_company,client_email,project_name,total,status,created_at,reference_number,notes",
        order="created_at.asc",
        limit=500,
    )

    if not r.get("ok"):
        return r

    rows = _drop_test(r.get("rows", []))
    drafts, awaiting, stale = [], [], []
    viewed_ct = 0

    for row in rows:
        row["_brand"] = WS_LABEL.get(row.get("workspace_id", ""), "?")
        age = row["_age_days"] = _age_days(row.get("created_at", ""))
        st = row.get("status")
        if age > 30:
            row.pop("notes", None)  # notes irrelevant on old estimates; id+doc_number sufficient
        if st == "draft":
            drafts.append(row)
        else:  # 'sent' or 'viewed' — with the client
            if st == "viewed":
                viewed_ct += 1
            (stale if age >= 7 else awaiting).append(row)

    _E = 20  # display cap; counts below reflect the FULL set
    stale_worst = sorted(stale, key=lambda x: x.get("_age_days", 0), reverse=True)
    return {
        "ok": True,
        "brand": brand,
        "as_of": _today(),
        "open_statuses": list(OPEN_ESTIMATE_STATUSES),
        "total_in_flight": len(rows),
        "draft_count": len(drafts),
        "awaiting_count": len(awaiting),   # sent/viewed, <7d
        "viewed_count": viewed_ct,         # client opened, hasn't decided
        "stale_count": len(stale),         # sent/viewed, >=7d, no decision
        "truncated": len(rows) >= 500,
        "drafts": drafts[:_E],
        "awaiting": awaiting[:_E],
        "stale_estimates": stale_worst[:_E],
        # back-compat keys (pre-2026-07-02 consumers)
        "sent_waiting": awaiting[:_E],
        "sent_waiting_count": len(awaiting),
        "action_needed": len(drafts) + len(stale),
    }


# ════════════════════════════════════════════════════════════════════════════
# TOOL 5 — get_dealer_scorecard
# ════════════════════════════════════════════════════════════════════════════

def get_dealer_scorecard(dealer: str = None, brand: str = "all",
                          since_days: int = 90) -> dict:
    """
    Per-dealer intelligence: volume, open AR, last activity.

    Use to answer: "How is Source COI doing?", "Which dealers owe us money?",
    "Who's been quiet lately?"

    If dealer is provided, filters to that dealer only (substring match on client_company).
    """
    S = _supa()
    wss = _workspaces(brand)
    ws_filter = f"({','.join(wss)})"
    cutoff = _days_ago(since_days)

    # Pull ALL non-cancelled jobs (not just the last `since_days`), so last_job_date reflects
    # REAL history — a dealer with open AR but no recent job (e.g. Swinerton, last job 3/24)
    # must still show its true last job, not null. job_count below stays a RECENT-window metric.
    jobs_r = S.supa_get(
        "installations",
        filter=f"workspace_id=in.{ws_filter}&status=neq.cancelled",
        select="id,workspace_id,client_company,status,scheduled_date,created_at,linked_pos",  # no 'total' col on installations (42703)
        order="scheduled_date.desc",
        limit=800,
    )

    # Pull open invoices — full OPEN set, not just 'sent' (2026-07-02 AR-undercount fix).
    ar_r = S.supa_get(
        "invoices",
        filter=f"workspace_id=in.{ws_filter}&status={_OPEN_INV_IN}",
        select="id,workspace_id,client_company,total_amount,balance_due,created_at,doc_number",
        order="created_at.asc",
        limit=500,
    )

    jobs = _drop_test(jobs_r.get("rows", []) if jobs_r.get("ok") else [])
    ar_rows = _drop_test(ar_r.get("rows", []) if ar_r.get("ok") else [])

    # Filter by dealer if provided
    if dealer:
        dl = dealer.lower()
        jobs = [j for j in jobs if dl in (j.get("client_company") or "").lower()]
        ar_rows = [a for a in ar_rows if dl in (a.get("client_company") or "").lower()]

    today_iso = _today()

    # ── 1. Job groups, keyed by EXACT client_company ─────────────────────────
    job_groups: dict = {}
    for j in jobs:
        co = _resolve_dealer_name(j.get("client_company") or "Unknown")
        g = job_groups.setdefault(co, {"name": co, "wsid": j.get("workspace_id"),
                                       "recent": 0, "total": 0, "last": None, "next": None})
        g["total"] += 1
        if (j.get("created_at") or "")[:10] >= cutoff:
            g["recent"] += 1
        sd = j.get("scheduled_date")
        if sd:
            if sd <= today_iso and (not g["last"] or sd > g["last"]):
                g["last"] = sd
            elif sd > today_iso and (not g["next"] or sd < g["next"]):
                g["next"] = sd

    # ── 2. AR by EXACT invoice name (money is NEVER merged by canon) ─────────
    ar_groups: dict = {}
    for a in ar_rows:
        co = _resolve_dealer_name(a.get("client_company") or "Unknown")
        g = ar_groups.setdefault(co, {"name": co, "wsid": a.get("workspace_id"), "ar": 0.0, "cnt": 0})
        g["ar"] += float(a.get("balance_due") if a.get("balance_due") is not None
                         else (a.get("total_amount") or 0))
        g["cnt"] += 1

    # ── 3. Link a dealer's jobs to its AR: exact -> canonical -> UNIQUE distinctive
    #        substring containment (>=5 chars). Only ADDS job stats to an AR row; it
    #        never moves AR. Records how the match was made for auditability.
    job_canon = {name: _canon_dealer(name) for name in job_groups}

    def _find_jobs(ar_name):
        if ar_name in job_groups:
            return ar_name, None
        ck = _canon_dealer(ar_name)
        exact_canon = [n for n, c in job_canon.items() if c == ck]
        if len(exact_canon) == 1:
            return exact_canon[0], job_groups[exact_canon[0]]["name"]
        if len(ck) >= 5:
            contains = [n for n, c in job_canon.items() if (ck in c or c in ck)]
            if len(contains) == 1:
                return contains[0], job_groups[contains[0]]["name"]
            # tier 3: the dealer name is BURIED in the raw job name, e.g. the AR dealer
            # 'Kinnarps' whose jobs are filed under 'Trelleborg (Kinnarps)'. Word-bounded,
            # unique match only — the canon strip removed the very token that matches.
            raw_hits = [n for n in job_groups
                        if re.search(r"\b" + re.escape(ck) + r"\b", n.lower())]
            if len(raw_hits) == 1:
                return raw_hits[0], job_groups[raw_hits[0]]["name"]
        return None, None

    used = set()
    cards = []
    for name, ag in ar_groups.items():
        jkey, via = _find_jobs(name)
        jg = job_groups.get(jkey) if jkey else None
        if jkey:
            used.add(jkey)
        card = {"company": name, "brand": WS_LABEL.get(ag["wsid"] or "", "?"),
                "open_ar_usd": round(ag["ar"], 2), "open_invoice_count": ag["cnt"],
                "job_count": jg["recent"] if jg else 0, "total_jobs": jg["total"] if jg else 0,
                "last_job_date": jg["last"] if jg else None,
                "next_scheduled_date": jg["next"] if jg else None}
        if via and via != name:
            card["jobs_matched_via"] = via   # linked across a name variant
        if ag["ar"] > 0 and jg is None:
            card["unmatched_jobs"] = True     # open AR but NO job history found — verify dealer name
        cards.append(card)

    # job-only dealers (activity but no open AR) that weren't linked to an AR row
    for name, jg in job_groups.items():
        if name in used:
            continue
        cards.append({"company": name, "brand": WS_LABEL.get(jg["wsid"] or "", "?"),
                      "open_ar_usd": 0.0, "open_invoice_count": 0,
                      "job_count": jg["recent"], "total_jobs": jg["total"],
                      "last_job_date": jg["last"], "next_scheduled_date": jg["next"]})

    scorecards = sorted(cards, key=lambda x: x["open_ar_usd"], reverse=True)
    unmatched = [c["company"] for c in cards if c.get("unmatched_jobs")]

    return {
        "ok": True,
        "brand": brand,
        "since_days": since_days,
        "dealer": dealer or "all",
        "as_of": today_iso,
        "job_count_window_days": since_days,   # job_count is RECENT-window; last_job_date is all-time
        "dealer_count": len(scorecards),
        "scorecards": scorecards,
        "total_open_ar": round(sum(c["open_ar_usd"] for c in cards), 2),
        "unmatched_ar_dealers": unmatched,     # open AR, no job history matched (name variant / new dealer)
    }


# ════════════════════════════════════════════════════════════════════════════
# DEAL RISK ANALYSIS — pattern-based deal intelligence (Phase 2A.58)
#
# Goes beyond threshold checks. Reasons about deal trajectories:
#   - Stale estimate age tiers with scope-change indicators
#   - Combined risk: stale estimate + open AR from same dealer
#   - Collection risk: multiple invoices aging simultaneously
#   - Churn signal: critical AR + no new jobs from dealer
# ════════════════════════════════════════════════════════════════════════════

_SCOPE_KEYWORDS = (
    "scope", "revised", "change order", "budget", "alternative",
    "modify", "adjust", "renegotiate", "hold", "pending approval",
)


def analyze_deal_risk(brand: str = "all") -> dict:
    """
    Pattern-based deal risk analysis for Vector/BMG.

    Returns risk_signals list, each with:
      type: STALE_ESTIMATE | COLLECTION_RISK | CHURN_SIGNAL
      level: CRITICAL | WARNING | CAUTION
      client: dealer name
      reasoning: plain-English explanation of why this is flagged
    """
    try:
        S = _supa()
        wss = _workspaces(brand)
        ws_filter = f"({','.join(wss)})"
        today = _today()
        signals = []

        # --- Pull raw data ---
        est_r = S.supa_get(
            "estimates",
            filter=f"workspace_id=in.{ws_filter}&status={_WITH_CLIENT_EST_IN}",  # sent+viewed (was sent-only)
            select="id,workspace_id,doc_number,client_company,project_name,total,created_at,reference_number,notes",
            order="created_at.asc",
            limit=200,
        )
        estimates = est_r.get("rows", []) if est_r.get("ok") else []

        ar_r = S.supa_get(
            "invoices",
            filter=f"workspace_id=in.{ws_filter}&status={_OPEN_INV_IN}",  # full open set (was sent-only)
            select="id,workspace_id,client_company,doc_number,total_amount,balance_due,created_at",
            order="created_at.asc",
            limit=300,
        )
        ar_rows = ar_r.get("rows", []) if ar_r.get("ok") else []

        cutoff60 = _days_ago(60)
        jobs_r = S.supa_get(
            "installations",
            filter=f"workspace_id=in.{ws_filter}&created_at=gte.{cutoff60}T00:00:00",
            select="id,workspace_id,client_company,status,created_at,scheduled_date",
            order="created_at.desc",
            limit=200,
        )
        recent_jobs = jobs_r.get("rows", []) if jobs_r.get("ok") else []

        # --- Build dealer-level indexes ---
        dealer_ar: dict = {}
        for inv in ar_rows:
            co = inv.get("client_company") or "Unknown"
            age = _age_days(inv.get("created_at", ""))
            amount = float(inv.get("balance_due") if inv.get("balance_due") is not None
                           else (inv.get("total_amount") or 0))
            d = dealer_ar.setdefault(co, {"total_ar": 0.0, "invoice_count": 0, "oldest_days": 0})
            d["total_ar"] += amount
            d["invoice_count"] += 1
            if age > d["oldest_days"]:
                d["oldest_days"] = age

        dealer_last_job: dict = {}
        for job in recent_jobs:
            co = job.get("client_company") or "Unknown"
            jdate = job.get("scheduled_date") or job.get("created_at", "")[:10]
            if co not in dealer_last_job or jdate > dealer_last_job[co]:
                dealer_last_job[co] = jdate

        # --- Signal 1: Tiered stale estimates with context reasoning ---
        LEVEL_ORDER = {"CRITICAL": 0, "WARNING": 1, "CAUTION": 2}
        for est in estimates:
            age = _age_days(est.get("created_at", ""))
            if age < 7:
                continue
            co = est.get("client_company") or "Unknown"
            doc = est.get("doc_number") or "?"
            amount = float(est.get("total") or 0)
            project = (est.get("project_name") or "").lower()
            notes_text = (est.get("notes") or "").lower()
            brand_label = WS_LABEL.get(est.get("workspace_id", ""), "?")

            if age >= 21:
                risk_level = "CRITICAL"
            elif age >= 14:
                risk_level = "WARNING"
            else:
                risk_level = "CAUTION"

            scope_flag = any(kw in notes_text or kw in project for kw in _SCOPE_KEYWORDS)
            ar_info = dealer_ar.get(co)

            reasons = [f"sent {age}d ago, no approval"]
            if scope_flag:
                reasons.append("scope/budget language in notes — decision likely stalled")
            if ar_info and ar_info["oldest_days"] >= 30:
                reasons.append(
                    f"dealer carries ${ar_info['total_ar']:,.0f} AR aging "
                    f"{ar_info['oldest_days']}d — combined financial exposure"
                )
            if age >= 14 and scope_flag:
                reasons.append("14+ days + scope discussion = elevated cancellation risk")

            signals.append({
                "type": "STALE_ESTIMATE",
                "level": risk_level,
                "client": co,
                "doc": doc,
                "amount_usd": round(amount, 2),
                "brand": brand_label,
                "age_days": age,
                "reasoning": "; ".join(reasons),
            })

        # --- Signal 2: Collection risk — multiple invoices aging simultaneously ---
        for co, info in dealer_ar.items():
            if info["invoice_count"] < 2 or info["oldest_days"] < 30:
                continue
            last_job = dealer_last_job.get(co)
            days_since_job = _age_days(last_job) if last_job else 999
            risk_level = "CRITICAL" if info["oldest_days"] >= 60 else "WARNING"

            reason = (
                f"{info['invoice_count']} invoices outstanding, "
                f"oldest {info['oldest_days']}d, ${info['total_ar']:,.0f} total"
            )
            if days_since_job >= 30:
                reason += f"; no new jobs in {days_since_job}d — relationship cooling"

            signals.append({
                "type": "COLLECTION_RISK",
                "level": risk_level,
                "client": co,
                "total_ar_usd": round(info["total_ar"], 2),
                "invoice_count": info["invoice_count"],
                "oldest_days": info["oldest_days"],
                "reasoning": reason,
            })

        # --- Signal 3: Churn signal — critical AR + prolonged job silence ---
        for co, info in dealer_ar.items():
            if info["oldest_days"] < 60:
                continue
            last_job = dealer_last_job.get(co)
            days_since_job = _age_days(last_job) if last_job else 999
            if days_since_job < 45:
                continue
            signals.append({
                "type": "CHURN_SIGNAL",
                "level": "CRITICAL",
                "client": co,
                "total_ar_usd": round(info["total_ar"], 2),
                "days_since_last_job": days_since_job,
                "reasoning": (
                    f"${info['total_ar']:,.0f} AR aging {info['oldest_days']}d "
                    f"with no new jobs in {days_since_job}d — "
                    "stalled AR + job silence is the pattern that precedes relationship breakdown"
                ),
            })

        signals.sort(key=lambda s: LEVEL_ORDER.get(s.get("level", "CAUTION"), 2))

        return {
            "ok": True,
            "as_of": today,
            "brand": brand,
            "signal_count": len(signals),
            "critical": sum(1 for s in signals if s.get("level") == "CRITICAL"),
            "warning": sum(1 for s in signals if s.get("level") == "WARNING"),
            "caution": sum(1 for s in signals if s.get("level") == "CAUTION"),
            "signals": signals,
        }

    except Exception as e:
        _LOG(f"[CRM_OPS] analyze_deal_risk error: {e}")
        return {"ok": False, "error": str(e), "signals": []}


# ════════════════════════════════════════════════════════════════════════════
# PROACTIVE SIGNAL — called from v6 proactive watcher
# Returns a compact signal string if there's something worth surfacing,
# or None if everything looks clean.
# ════════════════════════════════════════════════════════════════════════════

def proactive_crm_signal() -> str | None:
    """
    Pattern-based CRM health check for the proactive watcher.
    Uses analyze_deal_risk() for intelligent signal detection rather than
    raw threshold checks. Surfaces CRITICAL signals preferentially.
    """
    try:
        lines = []

        # --- Deal risk analysis (stale estimates, collection risk, churn) ---
        risk = analyze_deal_risk(brand="vecbmg")   # Vector+BMG only (never Stucco), explicit
        if risk.get("ok"):
            for sig in risk.get("signals", []):
                level = sig.get("level", "")
                stype = sig.get("type", "")
                client = sig.get("client", "?")
                reasoning = sig.get("reasoning", "")

                # Only surface WARNING+ to avoid noise
                if level == "CAUTION":
                    continue

                if stype == "STALE_ESTIMATE":
                    doc = sig.get("doc", "?")
                    amount = sig.get("amount_usd", 0)
                    lines.append(
                        f"[{level}] Estimate {doc} ({client}) ${amount:,.0f}: {reasoning}"
                    )
                elif stype == "COLLECTION_RISK":
                    lines.append(f"[{level}] Collection risk — {client}: {reasoning}")
                elif stype == "CHURN_SIGNAL":
                    lines.append(f"[{level}] Churn signal — {client}: {reasoning}")

        # --- Operational: jobs tomorrow missing calendar event ---
        S = _supa()
        tomorrow = _days_ahead(1)
        wss = _workspaces("all")
        ws_filter = f"({','.join(wss)})"
        tmr_r = S.supa_get(
            "installations",
            filter=f"workspace_id=in.{ws_filter}&scheduled_date=eq.{tomorrow}&status=neq.cancelled",
            select="id,linked_pos,client_company,dispatch_id,workspace_id",
            limit=30,
        )
        if tmr_r.get("ok"):
            missing_cal = [j for j in tmr_r.get("rows", []) if not j.get("dispatch_id")]
            if missing_cal:
                lines.append(
                    f"[CRITICAL] {len(missing_cal)} job(s) tomorrow without calendar event: "
                    + ", ".join(
                        (j.get("linked_pos") or ["?"])[0]
                        for j in missing_cal[:3]
                    )
                )

        if not lines:
            return None

        return "CRM SIGNALS:\n" + "\n".join(f"  - {l}" for l in lines)

    except Exception as e:
        _LOG(f"[CRM_OPS] proactive_crm_signal error (non-fatal): {e}")
        return None


# ════════════════════════════════════════════════════════════════════════════
# TOOL REGISTRY
# ════════════════════════════════════════════════════════════════════════════

CRM_OPS_TOOL_IMPLS = {
    "get_crm_snapshot":      lambda **kw: get_crm_snapshot(**kw),
    "get_ar_aging":          lambda **kw: get_ar_aging(**kw),
    "get_jobs_schedule":     lambda **kw: get_jobs_schedule(**kw),
    "get_pending_estimates": lambda **kw: get_pending_estimates(**kw),
    "get_dealer_scorecard":  lambda **kw: get_dealer_scorecard(**kw),
    "analyze_deal_risk":     lambda **kw: analyze_deal_risk(**kw),
}

CRM_OPS_TOOL_SCHEMAS = [
    {
        "name": "get_crm_snapshot",
        "description": (
            "Full current-state snapshot of Vector/BMG operations. "
            "Returns: active jobs next 7 days, overdue AR (>14 days), pending estimates, "
            "stale estimates (sent >7 days no approval), and totals. "
            "Use this for any 'what's going on?' or 'what do we have this week?' question. "
            "brand: 'vector' | 'bmg' | 'all'"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "brand": {"type": "string",
                          "description": "Business to query: vector, bmg, or all",
                          "enum": ["vector", "bmg", "all"]},
            },
            "required": [],
        },
    },
    {
        "name": "get_ar_aging",
        "description": (
            "AR aging analysis with buckets: current (0-14d), aging (14-30d), "
            "overdue (30-60d), critical (60+ days). Per-client breakdown. "
            "Use for: 'who owes us money?', 'what's our AR situation?', collections follow-up. "
            "brand: 'vector' | 'bmg' | 'all'"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "brand": {"type": "string",
                          "description": "Business to query",
                          "enum": ["vector", "bmg", "all"]},
            },
            "required": [],
        },
    },
    {
        "name": "get_jobs_schedule",
        "description": (
            "Jobs scheduled in the next N days grouped by date. "
            "Flags jobs missing calendar events (dispatch_id) or scheduled time. "
            "Use for: 'what's on the schedule?', 'what jobs do we have this week?', "
            "crew planning, checking tomorrow's workload. "
            "brand: 'vector' | 'bmg' | 'all'. days: 1-30 (default 7)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "brand": {"type": "string",
                          "description": "Business to query",
                          "enum": ["vector", "bmg", "all"]},
                "days":  {"type": "integer",
                          "description": "How many days ahead to look (default 7, max 30)"},
            },
            "required": [],
        },
    },
    {
        "name": "get_pending_estimates",
        "description": (
            "In-flight estimates: draft (not sent), sent/viewed awaiting a decision (<7d), and "
            "stale (sent OR VIEWED >7d, no decision). Counts cover the FULL pipeline "
            "(viewed included — it's the largest bucket); lists are capped to the worst 20. "
            "Use for: 'what estimates are pending?', 'what's the estimate pipeline?'. "
            "Read-only awareness — we do NOT chase estimates. brand: 'vector' | 'bmg' | 'all'"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "brand": {"type": "string",
                          "description": "Business to query",
                          "enum": ["vector", "bmg", "all"]},
            },
            "required": [],
        },
    },
    {
        "name": "get_dealer_scorecard",
        "description": (
            "Per-dealer intelligence: job volume, open AR balance, last activity date. "
            "Sorted by open AR (who owes the most, first). "
            "Use for: 'how is Source COI doing?', 'which dealers have open invoices?', "
            "'who's been quiet lately?', relationship health checks. "
            "dealer: optional substring to filter one company. "
            "brand: 'vector' | 'bmg' | 'all'. "
            "since_days: lookback window (default 90)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "dealer":     {"type": "string",
                               "description": "Dealer name substring to filter (optional)"},
                "brand":      {"type": "string",
                               "description": "Business to query",
                               "enum": ["vector", "bmg", "all"]},
                "since_days": {"type": "integer",
                               "description": "Lookback window in days (default 90)"},
            },
            "required": [],
        },
    },
    {
        "name": "analyze_deal_risk",
        "description": (
            "Pattern-based deal risk analysis for Vector/BMG. Goes beyond thresholds — "
            "reasons about deal trajectories and surfaces what's likely to go wrong. "
            "Signals: STALE_ESTIMATE (sent N days ago, scope flags, combined AR exposure), "
            "COLLECTION_RISK (multiple invoices aging simultaneously from same dealer), "
            "CHURN_SIGNAL (critical AR + job silence = relationship at risk). "
            "Each signal includes a plain-English reasoning statement. "
            "Use for: 'what deals are at risk?', 'any dealers going cold?', "
            "'which estimates should I follow up on?', weekly deal review. "
            "brand: 'vector' | 'bmg' | 'all'"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "brand": {"type": "string",
                          "description": "Business to query: vector, bmg, or all",
                          "enum": ["vector", "bmg", "all"]},
            },
            "required": [],
        },
    },
]
