"""
Iron Mind v11.0 — Persistent World Model (AGI Feature 3)

A living, continuously-updated map of every relationship, job, dealer,
and opportunity that Iron Mind tracks for Becerra Inc.

Data lives in data/world_model.json. Refreshed from Supabase daily at 05:15 PT.
Iron Mind reads it on boot and injects high-priority context automatically.

Structure:
  dealers:      {name, last_po_date, po_frequency_days, relationship_health,
                 outstanding_ar, next_action, contact_name}
  contacts:     {id, name, company, last_touch_date, relationship_health,
                 outstanding_balance, tags}
  jobs:         {po, client, status, next_action, scheduled_date, total_amount}
  opportunities:{id, type, description, signal_date, urgency, proposed_action}

This module does NOT call the LLM — it only reads/writes structured data.
The LLM (via the agent loop) calls these tools to get context.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
WORLD_MODEL_FILE = os.path.join(DATA_DIR, "world_model.json")

_LOG = print
_SUPA_FN = None   # supa_get tool implementation

DEALER_SILENCE_THRESHOLD_DAYS = 45    # flag if dealer hasn't sent PO in this long
DEALER_CRITICAL_THRESHOLD_DAYS = 60   # critical flag at this point


def configure(log_fn=None, supa_fn=None):
    global _LOG, _SUPA_FN
    if log_fn:  _LOG = log_fn
    if supa_fn: _SUPA_FN = supa_fn


# ─── persistence ─────────────────────────────────────────────────────────────

def _load_model() -> dict:
    try:
        if os.path.exists(WORLD_MODEL_FILE):
            with open(WORLD_MODEL_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {
        "meta": {"last_refresh": None, "refresh_count": 0},
        "dealers": {},
        "contacts": {},
        "jobs": {},
        "opportunities": {},
    }


def _save_model(model: dict):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = WORLD_MODEL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(model, f, indent=2, ensure_ascii=False, default=str)
        os.replace(tmp, WORLD_MODEL_FILE)
    except Exception as e:
        _LOG(f"[WORLD] save failed: {e}")


# ─── refresh (pulls from Supabase) ───────────────────────────────────────────

# Known dealers and their canonical names

def refresh_world_model() -> dict:
    """
    Pull fresh data from Supabase and rebuild the world model.
    Called daily at 05:15 PT via scheduler task.
    Returns {"ok": True, "summary": "..."} or {"ok": False, "error": "..."}
    """
    if _SUPA_FN is None:
        return {"ok": False, "error": "supa_get not configured"}

    model = _load_model()
    now = datetime.now(PACIFIC)
    today_str = now.strftime("%Y-%m-%d")
    errors = []

    # ── 1. Refresh dealer health from recent estimates/installations ──────────
    try:
        # Get most recent installation per dealer to compute last PO date
        installs = _SUPA_FN(
            table="installations",
            select="client_company,status,created_at,scheduled_date",
            limit=2000,   # was 200 — truncated below the ~262 installs/90d, undercounting every dealer
            # exclude cancelled so recent_jobs_180d matches get_dealer_scorecard exactly
            # (the 96-vs-93 gap was 3 cancelled Source COI installs).
            filter=f"created_at=gte.{(now - timedelta(days=180)).strftime('%Y-%m-%d')}&status=neq.cancelled",
        )
        if installs.get("ok") and installs.get("rows"):  # [T33]
            # 2026-07-02 fix: key dealers by CLIENT_COMPANY (same as get_dealer_scorecard),
            # NOT a regex on project_name's first word — that scattered one dealer's jobs
            # across bogus keys and reported recent_jobs_180d=1 for Source COI (real: 90+).
            try:
                from iron_mind_crm_ops import _resolve_dealer_name as _alias
            except Exception:
                _alias = lambda x: x
            dealer_map = {}
            for inst in installs["rows"]:
                dealer = _alias((inst.get("client_company") or "").strip())
                if not dealer:
                    continue
                created = (inst.get("created_at") or "")[:10]
                entry = dealer_map.setdefault(
                    dealer, {"last_po_date": "", "recent_jobs": 0, "last_amount": 0})
                entry["recent_jobs"] += 1
                if created > entry["last_po_date"]:
                    entry["last_po_date"] = created

            # REBUILD the dealers dict fresh so stale keys from the old project_name-regex
            # era ("Source", "Mattel", ...) are PRUNED — otherwise get_dealer_health's fuzzy
            # match keeps hitting the stale short key (reported 1 job for Source COI vs 92).
            # Carry over advisory fields (next_action/contact/notes) only for keys that survive.
            prev_dealers = model.get("dealers", {})
            fresh_dealers = {}
            for dealer, info in dealer_map.items():
                last_po = info.get("last_po_date", "")
                days_since = (now.date() - datetime.strptime(last_po, "%Y-%m-%d").date()).days if last_po else 999

                if days_since >= DEALER_CRITICAL_THRESHOLD_DAYS:
                    health = "critical"
                elif days_since >= DEALER_SILENCE_THRESHOLD_DAYS:
                    health = "at_risk"
                elif days_since <= 14:
                    health = "active"
                else:
                    health = "normal"

                existing = prev_dealers.get(dealer, {})
                fresh_dealers[dealer] = {
                    "name": dealer,
                    "last_po_date": last_po,
                    "days_since_last_po": days_since,
                    "recent_jobs_180d": info.get("recent_jobs", 0),
                    "relationship_health": health,
                    "last_amount": info.get("last_amount", 0),
                    "next_action": existing.get("next_action"),
                    "contact_name": existing.get("contact_name"),
                    "notes": existing.get("notes"),
                }
            model["dealers"] = fresh_dealers
    except Exception as e:
        errors.append(f"dealers: {e}")
        _LOG(f"[WORLD] dealer refresh failed: {e}")

    # ── 2. Refresh recent active jobs ─────────────────────────────────────────
    try:
        active_statuses = "in.(scheduled,in_progress,pending)"  # [T32] real CRM statuses
        active_jobs = _SUPA_FN(
            table="installations",
            select="project_name,client_company,linked_pos,reference_number,status,scheduled_date,created_at",  # [T32]
            filter=f"status={active_statuses}",  # [T31]
            limit=50,
        )
        if active_jobs.get("ok") and active_jobs.get("rows"):  # [T33]
            model["jobs"] = {}
            for job in active_jobs["rows"]:
                _jpos32 = job.get("linked_pos") or []
                po = job.get("reference_number") or (_jpos32[0] if _jpos32 else "")  # [T32]
                if not po:
                    continue
                _jpn32 = (job.get("project_name") or "")  # [T32]
                model["jobs"][po] = {
                    "po": po,
                    "client": job.get("client_company", "") or _jpn32[:60],
                    "project": _jpn32[:80],
                    "status": job.get("status", ""),
                    "scheduled_date": job.get("scheduled_date", ""),
                    "created_at": job.get("created_at", "")[:10],
                }
    except Exception as e:
        errors.append(f"jobs: {e}")
        _LOG(f"[WORLD] jobs refresh failed: {e}")

    # ── 3. Refresh outstanding AR contacts ───────────────────────────────────
    try:
        overdue_invoices = _SUPA_FN(
            table="invoices",
            select="id,client_name,client_company,total_amount,balance_due,sent_at,status",
            filter="status=eq.sent",  # [T31]
            limit=100,
        )
        if overdue_invoices.get("ok") and overdue_invoices.get("rows"):  # [T33]
            contact_ar = {}
            for inv in overdue_invoices["rows"]:
                company = (inv.get("client_company") or inv.get("client_name") or "").strip()
                if not company:
                    continue
                bal = float(inv.get("balance_due") or inv.get("total_amount") or 0)
                sent = inv.get("sent_at", "")[:10]
                days_out = 0
                if sent:
                    try:
                        days_out = (now.date() - datetime.strptime(sent, "%Y-%m-%d").date()).days
                    except Exception:
                        pass
                if company not in contact_ar or bal > contact_ar[company]["outstanding_balance"]:
                    contact_ar[company] = {
                        "company": company,
                        "outstanding_balance": bal,
                        "oldest_invoice_days": days_out,
                        "last_invoice_date": sent,
                    }

            # Merge into contacts
            for company, ar_info in contact_ar.items():
                existing = model["contacts"].get(company, {})
                model["contacts"][company] = {
                    **existing,
                    "company": company,
                    "outstanding_balance": ar_info["outstanding_balance"],
                    "oldest_invoice_days": ar_info["oldest_invoice_days"],
                    "last_invoice_date": ar_info["last_invoice_date"],
                    "last_updated": today_str,
                }
    except Exception as e:
        errors.append(f"contacts_ar: {e}")
        _LOG(f"[WORLD] contacts/AR refresh failed: {e}")

    # ── 4. Update opportunities based on signals ──────────────────────────────
    # Auto-generate opportunity records for dealers with health=critical/at_risk
    try:
        opps = model.get("opportunities", {})
        for dealer_name, dealer_info in model["dealers"].items():
            health = dealer_info.get("relationship_health", "normal")
            if health in ("critical", "at_risk"):
                opp_id = f"dealer_silence_{dealer_name.lower().replace(' ', '_')}"
                if opp_id not in opps:
                    days = dealer_info.get("days_since_last_po", 0)
                    opps[opp_id] = {
                        "id": opp_id,
                        "type": "dealer_reactivation",
                        "dealer": dealer_name,
                        "description": f"{dealer_name} hasn't sent a PO in {days} days ({health})",
                        "signal_date": today_str,
                        "urgency": "high" if health == "critical" else "medium",
                        "proposed_action": f"Check in with {dealer_name} — any upcoming projects?",
                        "status": "open",
                    }
        model["opportunities"] = opps
    except Exception as e:
        errors.append(f"opportunities: {e}")

    # ── Save ─────────────────────────────────────────────────────────────────
    model["meta"]["last_refresh"] = now.isoformat()
    model["meta"]["refresh_count"] = model["meta"].get("refresh_count", 0) + 1
    model["meta"]["last_errors"] = errors
    _save_model(model)

    n_dealers = len(model["dealers"])
    n_jobs = len(model["jobs"])
    n_contacts = len(model["contacts"])
    n_opps = len(model["opportunities"])
    at_risk = sum(1 for d in model["dealers"].values() if d["relationship_health"] in ("at_risk", "critical"))

    summary = (
        f"World model refreshed: {n_dealers} dealers ({at_risk} at risk), "
        f"{n_jobs} active jobs, {n_contacts} contacts w/ AR, "
        f"{n_opps} open opportunities"
    )
    _LOG(f"[WORLD] {summary}")
    if errors:
        _LOG(f"[WORLD] refresh errors: {errors}")
    return {"ok": True, "summary": summary, "errors": errors}


# ─── query tools ─────────────────────────────────────────────────────────────

def get_world_snapshot(domain: str = "all") -> dict:
    """
    Return a snapshot of the world model for a given domain.
    domain: 'all' | 'dealers' | 'jobs' | 'contacts' | 'opportunities'
    Always highlights at-risk items first.
    """
    model = _load_model()
    meta = model.get("meta", {})
    last_refresh = meta.get("last_refresh", "never")

    if domain in ("dealers", "all"):
        dealers_sorted = sorted(
            model.get("dealers", {}).values(),
            key=lambda d: d.get("days_since_last_po", 0),
            reverse=True,
        )
    else:
        dealers_sorted = []

    if domain in ("jobs", "all"):
        jobs = list(model.get("jobs", {}).values())
    else:
        jobs = []

    if domain in ("contacts", "all"):
        contacts_sorted = sorted(
            model.get("contacts", {}).values(),
            key=lambda c: c.get("oldest_invoice_days", 0),
            reverse=True,
        )[:20]
    else:
        contacts_sorted = []

    if domain in ("opportunities", "all"):
        opps = [o for o in model.get("opportunities", {}).values() if o.get("status") == "open"]
    else:
        opps = []

    return {
        "ok": True,
        "last_refresh": last_refresh,
        "domain": domain,
        "dealers": dealers_sorted,
        "jobs": jobs,
        "contacts_with_ar": contacts_sorted,
        "opportunities": opps,
    }


def _freshness(last_refresh) -> dict:
    """Stamp how old the world-model snapshot is so the agent never treats a 24h-old
    (or never-refreshed) read as live. stale=True at >24h or when never refreshed."""
    now = datetime.now(PACIFIC)
    if not last_refresh:
        return {"as_of": now.isoformat(timespec="seconds"),
                "last_refresh": None, "age_hours": None, "stale": True}
    try:
        d = datetime.fromisoformat(str(last_refresh))
        if d.tzinfo is None:
            d = d.replace(tzinfo=PACIFIC)
        age_h = (now - d).total_seconds() / 3600.0
        return {"as_of": now.isoformat(timespec="seconds"),
                "last_refresh": str(last_refresh), "age_hours": round(age_h, 1),
                "stale": age_h > 24}
    except Exception:
        return {"as_of": now.isoformat(timespec="seconds"),
                "last_refresh": str(last_refresh), "age_hours": None, "stale": True}


def get_dealer_health(dealer_name: str) -> dict:
    """
    Get health status for a specific dealer.
    Fuzzy match on dealer name (case-insensitive substring).
    Stamps snapshot freshness (world_model.json refreshes daily ~05:15 PT) so the
    agent can tell live data from a stale/empty snapshot — never act on stale data.
    """
    model = _load_model()
    fresh = _freshness((model.get("meta") or {}).get("last_refresh"))
    dealers = model.get("dealers", {})
    if not dealers:
        # Distinguish a DATA OUTAGE (empty/never-refreshed model) from a genuine miss.
        return {"ok": False, "error": "world model empty or never refreshed — dealer data "
                "unavailable (not a 'dealer not found' miss)", "known_dealers": [], **fresh}
    # Resolve known short-name aliases (e.g. 'Source COI' -> 'Source Creative Office
    # Interiors') so a health lookup by acronym hits the canonical dealer, not an orphan.
    try:
        from iron_mind_crm_ops import _resolve_dealer_name as _alias
        dealer_name = _alias(dealer_name)
    except Exception:
        pass
    dealer_name_lower = dealer_name.lower()
    matches = {
        name: info for name, info in dealers.items()
        if dealer_name_lower in name.lower() or name.lower() in dealer_name_lower
    }
    if not matches:
        return {"ok": False, "error": f"dealer '{dealer_name}' not found in world model",
                "known_dealers": list(dealers.keys()), **fresh}
    return {"ok": True, "matches": list(matches.values()), **fresh}


def update_world_entity(entity_type: str, entity_id: str, updates: dict) -> dict:
    """
    Update a specific entity in the world model.
    entity_type: 'dealer' | 'contact' | 'job' | 'opportunity'
    entity_id: the key (dealer name, company, PO, opp_id)
    updates: dict of fields to update
    """
    model = _load_model()
    key_map = {
        "dealer": "dealers",
        "contact": "contacts",
        "job": "jobs",
        "opportunity": "opportunities",
    }
    collection_key = key_map.get(entity_type)
    if not collection_key:
        return {"ok": False, "error": f"unknown entity_type '{entity_type}'"}
    collection = model.get(collection_key, {})
    if entity_id not in collection:
        collection[entity_id] = {}
    collection[entity_id].update(updates)
    collection[entity_id]["last_updated"] = datetime.now(PACIFIC).isoformat()
    model[collection_key] = collection
    _save_model(model)
    return {"ok": True, "entity_type": entity_type, "entity_id": entity_id, "updated": updates}


def get_at_risk_signals() -> dict:
    """
    Return all high-urgency signals from the world model.
    Used by the initiative engine to identify proactive opportunities.
    """
    model = _load_model()
    signals = []

    # Dealers at risk
    for dealer_name, info in model.get("dealers", {}).items():
        if info.get("relationship_health") in ("at_risk", "critical"):
            days = info.get("days_since_last_po", 0)
            signals.append({
                "type": "dealer_silence",
                "entity": dealer_name,
                "urgency": "high" if info["relationship_health"] == "critical" else "medium",
                "detail": f"{dealer_name}: {days} days since last PO ({info['relationship_health']})",
                "proposed_action": f"Check in with {dealer_name} — any upcoming projects for Vector?",
            })

    # Contacts with large overdue AR
    for company, info in model.get("contacts", {}).items():
        days_out = info.get("oldest_invoice_days", 0)
        balance = info.get("outstanding_balance", 0)
        if days_out > 30 and balance > 1000:
            signals.append({
                "type": "overdue_ar",
                "entity": company,
                "urgency": "high" if days_out > 60 else "medium",
                "detail": f"{company}: ${balance:,.0f} outstanding, {days_out} days old",
                "proposed_action": f"Send payment reminder to {company} for ${balance:,.0f}",
            })

    # Open opportunities
    for opp_id, opp in model.get("opportunities", {}).items():
        if opp.get("status") == "open" and opp.get("urgency") == "high":
            signals.append({
                "type": "opportunity",
                "entity": opp_id,
                "urgency": "high",
                "detail": opp.get("description", ""),
                "proposed_action": opp.get("proposed_action", ""),
            })

    # Sort by urgency
    urgency_order = {"high": 0, "medium": 1, "low": 2}
    signals.sort(key=lambda s: urgency_order.get(s["urgency"], 2))

    return {
        "ok": True,
        "signal_count": len(signals),
        "signals": signals,
        "last_refresh": model.get("meta", {}).get("last_refresh", "never"),
    }


def get_world_context_for_prompt(max_chars: int = 600) -> str:
    """
    Return a compact text summary of the world model for injection
    into the system prompt. Prioritizes at-risk items.
    """
    model = _load_model()
    last_refresh = model.get("meta", {}).get("last_refresh", "never")
    lines = [f"WORLD MODEL (refreshed: {last_refresh[:10] if last_refresh != 'never' else 'never'})"]

    # At-risk dealers
    at_risk_dealers = [
        (name, info) for name, info in model.get("dealers", {}).items()
        if info.get("relationship_health") in ("at_risk", "critical")
    ]
    if at_risk_dealers:
        lines.append(f"AT-RISK DEALERS ({len(at_risk_dealers)}):")
        for name, info in sorted(at_risk_dealers, key=lambda x: x[1].get("days_since_last_po", 0), reverse=True)[:3]:
            lines.append(f"  {name}: {info.get('days_since_last_po', '?')}d silent ({info['relationship_health']})")

    # Active jobs count
    active_jobs = model.get("jobs", {})
    if active_jobs:
        lines.append(f"ACTIVE JOBS: {len(active_jobs)}")

    # Top AR
    contacts_with_ar = [
        c for c in model.get("contacts", {}).values()
        if c.get("outstanding_balance", 0) > 0
    ]
    if contacts_with_ar:
        top_ar = sorted(contacts_with_ar, key=lambda c: c.get("outstanding_balance", 0), reverse=True)[:2]
        lines.append("TOP AR:")
        for c in top_ar:
            lines.append(f"  {c['company']}: ${c.get('outstanding_balance',0):,.0f} ({c.get('oldest_invoice_days',0)}d)")

    result = "\n".join(lines)
    return result[:max_chars]


# ─── scheduler task spec ─────────────────────────────────────────────────────



# ─── tool registry ────────────────────────────────────────────────────────────

WORLD_TOOL_IMPLS = {
    "get_world_snapshot": get_world_snapshot,
    "get_dealer_health": get_dealer_health,
    "update_world_entity": update_world_entity,
    "get_at_risk_signals": get_at_risk_signals,
    "refresh_world_model": refresh_world_model,
}

WORLD_TOOL_SCHEMAS = [
    {
        "name": "get_world_snapshot",
        "description": (
            "Get a structured snapshot of Iron Mind's world model — dealers, active jobs, "
            "contacts with outstanding AR, and open opportunities. Always current because it's "
            "refreshed daily from Supabase. Use instead of ad-hoc supa_get calls when you need "
            "a relationship or business health overview."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "domain": {
                    "type": "string",
                    "enum": ["all", "dealers", "jobs", "contacts", "opportunities"],
                    "description": "Which domain to query. Default 'all'.",
                    "default": "all",
                },
            },
        },
    },
    {
        "name": "get_dealer_health",
        "description": "Get relationship health for a specific dealer — last PO date, days silent, AR, health status.",
        "parameters": {
            "type": "object",
            "properties": {
                "dealer_name": {"type": "string", "description": "Dealer name (partial match works)"},
            },
            "required": ["dealer_name"],
        },
    },
    {
        "name": "update_world_entity",
        "description": (
            "Update an entity in the world model — add notes, set next_action, "
            "mark an opportunity as resolved, etc."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "entity_type": {"type": "string", "enum": ["dealer", "contact", "job", "opportunity"]},
                "entity_id": {"type": "string", "description": "The entity key (dealer name, company, PO, opportunity ID)"},
                "updates": {"type": "object", "description": "Fields to update"},
            },
            "required": ["entity_type", "entity_id", "updates"],
        },
    },
    {
        "name": "get_at_risk_signals",
        "description": (
            "Return all high-priority signals from the world model: silent dealers, overdue AR, "
            "open opportunities. Used by the initiative engine — also call this when you want "
            "a business health summary."
        ),
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "refresh_world_model",
        "description": "Manually trigger a fresh pull from Supabase to rebuild the world model. Normally runs daily.",
        "parameters": {"type": "object", "properties": {}},
    },
]


if __name__ == "__main__":
    print(f"World Model: {len(WORLD_TOOL_IMPLS)} tools")
    print(f"Model file: {WORLD_MODEL_FILE}")
