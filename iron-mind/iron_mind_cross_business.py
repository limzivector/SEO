"""
Iron Mind v10.0 — Cross-Business Intelligence

The unique advantage that NO competitor can replicate: Iron Mind sees all
Becerra businesses (Vector, BMG) in one head and finds
opportunities humans (and other agents) miss.

Runs as a weekly scheduled task — Monday 7am Pacific. Surfaces 3-5 high-
leverage cross-pollination opportunities:

  1. Customers in MULTIPLE businesses — flag as "expand the relationship"
     ("Mattel: Vector did signage 3 times, BMG moved them once. Worth a
      consolidated facilities-wide pitch.")

  2. Geographic clusters — same city, multiple jobs across businesses.
     Local marketing / route optimization opportunities.

  3. Customer behavior patterns — dealers who pay fast for one business
     might be predictable for another. Customers who scope-creep in one
     might be flagged.

  4. Inactive clients — were active in one business 6+ months ago, gone
     silent. Re-engagement opportunity, especially if recent activity in
     a sister business shows they're still operating.

  5. Cross-sell intent signals — emails to one business mentioning a
     service the other businesses provide.

Output: a Telegram-shippable opportunities digest + persisted to
data/cross_business_intel/<date>.json so Alex can refer back.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
INTEL_DIR = os.path.join(DATA_DIR, "cross_business_intel")

_LOG = print
_AGENT_FN = None
_TG_SEND = None

def configure(agent_fn=None, tg_send_fn=None, log_fn=None):
    global _AGENT_FN, _TG_SEND, _LOG
    if agent_fn: _AGENT_FN = agent_fn
    if tg_send_fn: _TG_SEND = tg_send_fn
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# DETECTION QUERIES — pure SQL/REST against Supabase
# ════════════════════════════════════════════════════════════════

WORKSPACE_LABELS = {
    "11111111-1111-4111-8111-111111111111": "vector",
    "44444444-4444-4444-8444-444444444444": "vector",
    "33333333-3333-4333-8333-333333333333": "bmg",
}


def _all_recent_jobs(supa_get, since_days: int = 365) -> dict:
    """Pull installations across all workspaces, last N days."""
    cutoff = (datetime.now(PACIFIC) - timedelta(days=since_days)).date().isoformat()
    flt = f"created_at=gte.{cutoff}T00:00:00"
    sel = "id,workspace_id,business_id,client_company,project_name,reference_number,doc_number,total,status,created_at,site_address"
    r = supa_get("installations", filter=flt, select=sel,
                 order="created_at.desc", limit=2000)
    return r if r.get("ok") else {"ok": False, "rows": []}


def _all_recent_estimates(supa_get, since_days: int = 365) -> dict:
    cutoff = (datetime.now(PACIFIC) - timedelta(days=since_days)).date().isoformat()
    flt = f"created_at=gte.{cutoff}T00:00:00"
    sel = "id,workspace_id,client_company,client_email,project_name,total,status,doc_number,created_at"
    r = supa_get("estimates", filter=flt, select=sel,
                 order="created_at.desc", limit=2000)
    return r if r.get("ok") else {"ok": False, "rows": []}


def _all_invoices(supa_get) -> dict:
    sel = "id,workspace_id,client_company,client_email,total_amount,balance_due,status,doc_number,sent_at,due_date"
    r = supa_get("invoices", select=sel, order="sent_at.desc", limit=2000)
    return r if r.get("ok") else {"ok": False, "rows": []}


def _normalize_company(name: str) -> str:
    """Lowercase + strip common suffixes for matching."""
    if not name: return ""
    s = name.lower().strip()
    s = re.sub(r"\b(inc|llc|corp|corporation|company|co|ltd|limited|group)\b\.?", "", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

# ════════════════════════════════════════════════════════════════
# OPPORTUNITY DETECTORS
# ════════════════════════════════════════════════════════════════

def _detect_multi_business_customers(jobs: list, estimates: list) -> list:
    """Find clients that appear in 2+ workspaces."""
    by_company = {}
    for j in jobs + estimates:
        ws = j.get("workspace_id")
        biz = WORKSPACE_LABELS.get(ws)
        if not biz: continue
        company = _normalize_company(j.get("client_company") or "")
        if not company or len(company) < 3: continue
        rec = by_company.setdefault(company, {"display_name": j.get("client_company"),
                                                "businesses": set(), "jobs": []})
        rec["businesses"].add(biz)
        rec["jobs"].append({"biz": biz, "ref": j.get("doc_number") or j.get("reference_number"),
                            "total": j.get("total"), "created": j.get("created_at"),
                            "type": "job" if j in jobs else "estimate"})
    out = []
    for company, rec in by_company.items():
        if len(rec["businesses"]) >= 2:
            total_value = sum((j.get("total") or 0) for j in rec["jobs"] if j.get("total"))
            out.append({
                "company": rec["display_name"],
                "normalized": company,
                "businesses": sorted(rec["businesses"]),
                "job_count": len(rec["jobs"]),
                "total_value": round(total_value, 2),
                "recent_jobs": sorted(rec["jobs"], key=lambda j: j.get("created", ""), reverse=True)[:5],
            })
    out.sort(key=lambda r: (-len(r["businesses"]), -r["total_value"]))
    return out[:10]


def _detect_geographic_clusters(jobs: list) -> list:
    """Group recent jobs by city (extracted from site_address)."""
    by_city = {}
    for j in jobs:
        addr = j.get("site_address") or ""
        m = re.search(r",\s*([A-Za-z\s]+?),?\s*[A-Z]{2}\s*\d{5}", addr)
        if not m: continue
        city = m.group(1).strip().lower()
        ws = j.get("workspace_id")
        biz = WORKSPACE_LABELS.get(ws, "?")
        rec = by_city.setdefault(city, {"city": city.title(), "businesses": set(), "jobs": []})
        rec["businesses"].add(biz)
        rec["jobs"].append(j)
    out = []
    for city, rec in by_city.items():
        # Only flag clusters with 3+ jobs OR 2+ businesses
        if len(rec["jobs"]) >= 3 or len(rec["businesses"]) >= 2:
            out.append({
                "city": rec["city"],
                "businesses": sorted(rec["businesses"]),
                "job_count": len(rec["jobs"]),
                "sample_clients": list({j.get("client_company") for j in rec["jobs"][:5] if j.get("client_company")})[:5],
            })
    out.sort(key=lambda r: (-r["job_count"]))
    return out[:8]


def _detect_inactive_customers(jobs: list, estimates: list) -> list:
    """Find clients active in 2024 but silent in 2026 — possible re-engagement."""
    cutoff_silent = datetime.now(PACIFIC) - timedelta(days=180)
    by_company = {}
    for j in jobs + estimates:
        company = _normalize_company(j.get("client_company") or "")
        if not company: continue
        ts = j.get("created_at") or ""
        try: dt = datetime.fromisoformat(ts.replace("Z","+00:00"))
        except Exception: continue
        rec = by_company.setdefault(company, {"display_name": j.get("client_company"),
                                                "last_active": dt, "first_active": dt,
                                                "count": 0, "businesses": set()})
        rec["count"] += 1
        if dt > rec["last_active"]: rec["last_active"] = dt
        if dt < rec["first_active"]: rec["first_active"] = dt
        rec["businesses"].add(WORKSPACE_LABELS.get(j.get("workspace_id"), "?"))
    out = []
    for company, rec in by_company.items():
        if rec["count"] >= 2 and rec["last_active"] < cutoff_silent:
            days_silent = (datetime.now(PACIFIC) - rec["last_active"]).days
            out.append({
                "company": rec["display_name"],
                "businesses": sorted(rec["businesses"]),
                "total_jobs": rec["count"],
                "last_active": rec["last_active"].isoformat()[:10],
                "days_silent": days_silent,
            })
    out.sort(key=lambda r: -r["total_jobs"])
    return out[:8]


def _detect_ar_aging_cross_business(invoices: list) -> list:
    """Per-customer AR aged across all businesses."""
    cutoff_60 = datetime.now(PACIFIC) - timedelta(days=60)
    by_customer = {}
    for inv in invoices:
        if (inv.get("status") or "").lower() != "sent": continue
        balance = inv.get("balance_due") or inv.get("total_amount") or 0
        if balance <= 0: continue
        sent_at = inv.get("sent_at") or ""
        try: dt = datetime.fromisoformat(sent_at.replace("Z","+00:00"))
        except Exception: continue
        if dt > cutoff_60: continue
        company = _normalize_company(inv.get("client_company") or "")
        if not company: continue
        rec = by_customer.setdefault(company, {"display_name": inv.get("client_company"),
                                                 "businesses": set(),
                                                 "open_invoices": [],
                                                 "total_open": 0})
        rec["businesses"].add(WORKSPACE_LABELS.get(inv.get("workspace_id"), "?"))
        rec["open_invoices"].append({
            "doc": inv.get("doc_number"),
            "balance": balance,
            "sent_at": sent_at[:10],
            "days_old": (datetime.now(PACIFIC) - dt).days,
        })
        rec["total_open"] += balance
    out = []
    for c, rec in by_customer.items():
        out.append({
            "company": rec["display_name"],
            "businesses": sorted(rec["businesses"]),
            "open_invoices": len(rec["open_invoices"]),
            "total_open": round(rec["total_open"], 2),
            "oldest_days": max((i["days_old"] for i in rec["open_invoices"]), default=0),
            "examples": rec["open_invoices"][:3],
        })
    out.sort(key=lambda r: -r["total_open"])
    return out[:10]

# ════════════════════════════════════════════════════════════════
# THE WEEKLY RUN
# ════════════════════════════════════════════════════════════════

def _now_iso():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def cross_business_intel_run() -> dict:
    """Pull data from Supabase, run all detectors, ship a digest to Telegram."""
    try:
        from iron_mind_supabase import supa_get
    except Exception as e:
        return {"ok": False, "error": f"supabase module not available: {e}"}

    jobs_r = _all_recent_jobs(supa_get, since_days=365)
    estimates_r = _all_recent_estimates(supa_get, since_days=365)
    invoices_r = _all_invoices(supa_get)

    jobs = jobs_r.get("rows", []) if jobs_r.get("ok") else []
    estimates = estimates_r.get("rows", []) if estimates_r.get("ok") else []
    invoices = invoices_r.get("rows", []) if invoices_r.get("ok") else []

    multi_biz = _detect_multi_business_customers(jobs, estimates)
    geo = _detect_geographic_clusters(jobs)
    inactive = _detect_inactive_customers(jobs, estimates)
    ar_cross = _detect_ar_aging_cross_business(invoices)

    payload = {
        "ts": _now_iso(),
        "data_sizes": {"jobs": len(jobs), "estimates": len(estimates), "invoices": len(invoices)},
        "multi_business_customers": multi_biz,
        "geographic_clusters": geo,
        "inactive_re_engagement": inactive,
        "ar_aging_cross_business": ar_cross,
    }

    # Persist
    try:
        os.makedirs(INTEL_DIR, exist_ok=True)
        fn = os.path.join(INTEL_DIR, datetime.now(PACIFIC).strftime("%Y-%m-%d") + ".json")
        with open(fn, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
    except Exception as e:
        _LOG(f"[XBIZ] save failed: {e}")

    # Render Telegram digest
    lines = ["━━━ Cross-Business Intelligence Weekly ━━━",
             f"Data: {len(jobs)} jobs · {len(estimates)} estimates · {len(invoices)} invoices",
             ""]
    if multi_biz:
        lines.append(f"MULTI-BUSINESS CUSTOMERS ({len(multi_biz)}):")
        for r in multi_biz[:5]:
            lines.append(f"  • {r['company']} — in {', '.join(r['businesses'])} — {r['job_count']} jobs, ${r['total_value']:,.0f}")
    if geo:
        lines.append(f"\nGEOGRAPHIC CLUSTERS ({len(geo)}):")
        for r in geo[:4]:
            lines.append(f"  • {r['city']}: {r['job_count']} jobs across {', '.join(r['businesses'])}")
    if inactive:
        lines.append(f"\nRE-ENGAGEMENT TARGETS ({len(inactive)}):")
        for r in inactive[:5]:
            lines.append(f"  • {r['company']} — {r['total_jobs']} prior jobs, silent {r['days_silent']}d")
    if ar_cross:
        lines.append(f"\nAR AGING > 60 DAYS ({len(ar_cross)}):")
        for r in ar_cross[:5]:
            lines.append(f"  • {r['company']} — ${r['total_open']:,.0f} open ({r['open_invoices']} invoices, oldest {r['oldest_days']}d)")
    lines.append("\nFull report saved to data/cross_business_intel/")
    digest = "\n".join(lines)

    if _TG_SEND:
        try: _TG_SEND(digest, tag="XBIZ_INTEL")
        except Exception: pass

    return {"ok": True, "summary": f"cross-biz intel: {len(multi_biz)} multi-biz, {len(geo)} clusters, {len(inactive)} inactive, {len(ar_cross)} ar-aging",
            "digest": digest, "payload": payload}


def get_recent_intel(n: int = 4) -> dict:
    """Recent weekly intel reports."""
    if not os.path.isdir(INTEL_DIR):
        return {"ok": True, "count": 0, "reports": []}
    files = sorted([f for f in os.listdir(INTEL_DIR) if f.endswith(".json")], reverse=True)[:n]
    out = []
    for fn in files:
        try:
            with open(os.path.join(INTEL_DIR, fn), "r", encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:
            continue
    return {"ok": True, "count": len(out), "reports": out}


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

XBIZ_TOOL_IMPLS = {
    "cross_business_intel_run": cross_business_intel_run,
    "get_recent_xbiz_intel": get_recent_intel,
}

XBIZ_TOOL_SCHEMAS = [
    {"name": "cross_business_intel_run", "description": "Run the weekly cross-business intelligence pass: scans Supabase across vector + bmg, surfaces multi-business customers, geographic clusters, re-engagement targets, and cross-business AR aging. Auto-runs Mondays 7am.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "get_recent_xbiz_intel", "description": "Read recent weekly cross-business intelligence reports.",
     "parameters": {"type": "object", "properties": {
         "n": {"type": "integer"},
     }, "required": []}},
]


if __name__ == "__main__":
    print(f"Tools: {len(XBIZ_TOOL_IMPLS)}")
    print(f"Workspace map: {WORKSPACE_LABELS}")
