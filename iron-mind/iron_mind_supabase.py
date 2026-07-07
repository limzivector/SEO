"""
Iron Mind v9.5 — Supabase REST module

Direct REST access to the Becerra CRM Supabase instance. Iron Mind has
full computer autonomy and uses this module to drive the CRM end-to-end:
read installations, create estimates, patch invoices, etc.

Service role key reads from env var SUPABASE_SERVICE_ROLE.
Set it once in PowerShell:
  [Environment]::SetEnvironmentVariable("SUPABASE_SERVICE_ROLE", "<key>", "User")

Iron Mind never logs the key, never echoes it. If the key is missing,
all tools return ok=false with a clear error telling Alex to set the var.

Safety:
  - §0.3 SEARCH-AND-DESTROY rule enforced. supa_delete refuses any call
    that lacks a SPECIFIC primary-key filter (id eq '...' or similar).
    Bulk delete via $search/$filter is structurally blocked here.
  - Trip-wires also fire on suspicious patterns at the safety layer.
  - blast-radius caps apply to writes via the existing perms layer.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from requests.adapters import HTTPAdapter

_SESSION = None

def _get_session():
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
        _SESSION.mount("https://", adapter)
        _SESSION.mount("http://", adapter)
    return _SESSION


PACIFIC = ZoneInfo("America/Los_Angeles")
SUPABASE_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
BASE_URL = f"https://{SUPABASE_HOST}/rest/v1"

# Workspace + business UUIDs (canonical from §1.4 of the skill)
WORKSPACE_TO_BUSINESS = {
    "11111111-1111-4111-8111-111111111111": "834dd94f-9b25-4d93-a460-198b3660880f",  # Vector Ops
    "44444444-4444-4444-8444-444444444444": "834dd94f-9b25-4d93-a460-198b3660880f",  # Vector Sales
    "33333333-3333-4333-8333-333333333333": "c8f11297-5828-413b-a0dc-43a1e999e39d",  # BMG
}

BRAND_TO_WORKSPACE = {
    "vector": "11111111-1111-4111-8111-111111111111",
    "vector_sales": "44444444-4444-4444-8444-444444444444",
    "bmg": "33333333-3333-4333-8333-333333333333",
}

_LOG = print

def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# LWW CONFLICT TELEMETRY (v11.8)
# ════════════════════════════════════════════════════════════════

LWW_CONFLICT_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "lww_conflicts.jsonl")
_LWW_TG_THROTTLE = {}            # table -> last_alert_epoch
_LWW_TG_THROTTLE_SEC = 300       # at most one Telegram ping per table / 5 min


def _record_lww_conflict(table, filter, live_ts, prop_ts, updates):
    """Persist a superseded write + surface it to the operator. Never raises.

    The dropped patch is small (a few changed columns) so a per-conflict
    JSONL line is cheap and gives a replay source. Telegram pings are
    throttled per-table so a hot row can't flood the channel."""
    entry = {
        "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        "table": table, "filter": filter,
        "live_updated_at": live_ts, "proposed_updated_at": prop_ts,
        "dropped_payload": updates,        # full raw patch -> recoverable / replayable
    }
    try:
        os.makedirs(os.path.dirname(LWW_CONFLICT_LOG), exist_ok=True)
        with open(LWW_CONFLICT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")
    except Exception as e:
        _LOG(f"[SUPABASE/LWW] persist failed: {e}")
    # Throttled operator ping (best-effort; never blocks the write path)
    import time as _t
    now = _t.time()
    if now - _LWW_TG_THROTTLE.get(table, 0) < _LWW_TG_THROTTLE_SEC:
        return
    _LWW_TG_THROTTLE[table] = now
    try:
        import iron_mind_v6 as V6
        V6.tg_send(
            f"⚠️ *LWW conflict* — `{table}` ({filter})\n"
            f"Live row is newer than the patch; change *held, not lost*.\n"
            f"Dropped fields: `{', '.join(sorted(updates))}`\n"
            f"Replay/inspect: `data/lww_conflicts.jsonl` (last entry).",
            tag="lww_conflict",
        )
    except Exception:
        pass


def ping_chat() -> None:
    """Send content-free broadcast ping to the PWA client to refetch messages."""
    key = _get_key()
    if not key:
        return
    url = f"https://{SUPABASE_HOST}/realtime/v1/api/broadcast"
    headers = {
        "Content-Type": "application/json",
        "apikey": key,
        "Authorization": f"Bearer {key}",
    }
    body = {"messages": [{"topic": "chat-pings", "event": "new", "payload": {}}]}
    try:
        session = _get_session()
        session.post(url, json=body, headers=headers, timeout=5)
    except Exception:
        pass


# ════════════════════════════════════════════════════════════════
# AUTH
# ════════════════════════════════════════════════════════════════

def _get_key() -> str:
    """Read service-role key from env. Iron Mind never persists it to disk."""
    return os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()


def _require_key() -> dict:
    k = _get_key()
    if not k:
        return {"ok": False, "error": (
            "SUPABASE_SERVICE_ROLE env var not set. In PowerShell:\n"
            "  [Environment]::SetEnvironmentVariable(\"SUPABASE_SERVICE_ROLE\", \"<key>\", \"User\")\n"
            "Then restart Iron Mind."
        )}
    return {"ok": True, "key": k}

# ════════════════════════════════════════════════════════════════
# §0.3 SAFETY: bulk-delete prevention
# ════════════════════════════════════════════════════════════════

# Acceptable filter patterns for DELETE — must include a specific id-equals
# clause. Generic search/contains/in-list filters are refused.


def _delete_filter_is_safe(filter_query: str) -> bool:
    """A DELETE is allowed ONLY if the filter pins exactly one record by primary key (id or uuid)
    and has no other predicates or operators."""
    if not filter_query: return False
    parts = filter_query.split("&")
    if len(parts) != 1: return False
    part = parts[0]
    if "=" not in part: return False
    k, v = part.split("=", 1)
    if k not in ("id", "uuid"): return False
    if not v.startswith("eq."): return False
    val = v[3:]
    uuid_re = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
    return bool(uuid_re.match(val) or val.isdigit())


def _patch_filter_is_safe(filter_query: str) -> bool:
    """A PATCH is allowed ONLY if the filter pins exactly one record by primary key (id/uuid)
    or by a confirmed-unique business key (reference_number/doc_number)."""
    if not filter_query: return False
    parts = filter_query.split("&")
    if len(parts) != 1: return False
    part = parts[0]
    if "=" not in part: return False
    k, v = part.split("=", 1)
    if k not in ("id", "uuid", "reference_number", "doc_number"): return False
    if not v.startswith("eq."): return False
    val = v[3:]
    if k in ("id", "uuid"):
        uuid_re = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
        return bool(uuid_re.match(val))
    elif k == "doc_number":
        return val.isdigit()
    elif k == "reference_number":
        ref_re = re.compile(r"^[A-Za-z0-9-_]+$")
        return bool(ref_re.match(val))
    return False

# ════════════════════════════════════════════════════════════════
# CORE REST HELPERS
# ════════════════════════════════════════════════════════════════

def _request(method: str, table: str, query: dict = None, body=None,
             prefer: str = None, single: bool = False) -> dict:
    """Low-level REST. Returns {ok, status, data, error}."""
    rk = _require_key()
    if not rk["ok"]: return rk
    url = f"{BASE_URL}/{table}"
    if query:
        url += "?" + urllib.parse.urlencode(query, safe="=,()*.")
    headers = {
        "apikey": rk["key"],
        "Authorization": f"Bearer {rk['key']}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if prefer:
        headers["Prefer"] = prefer
    elif method in ("POST", "PATCH"):
        # Default: return the inserted/updated row(s) to caller
        headers["Prefer"] = "return=representation"
    if single:
        headers["Accept"] = "application/vnd.pgrst.object+json"
    
    try:
        session = _get_session()
        data_payload = json.dumps(body).encode("utf-8") if body is not None else None
        resp = session.request(
            method=method,
            url=url,
            data=data_payload,
            headers=headers,
            timeout=30
        )
        if 200 <= resp.status_code < 300:
            text = resp.text or ""
            parsed = json.loads(text) if text.strip() else None
            return {"ok": True, "status": resp.status_code, "data": parsed}
        else:
            return {"ok": False, "status": resp.status_code, "error": resp.text[:500]}
    except Exception as e:
        return {"ok": False, "error": str(e)}



# ── STUCCO READ-WALL (2026-07-04) ─────────────────────────────────────────────
# This agent is Vector+BMG ONLY — zero Stucco scope. Curated ops tools always pass a
# workspace filter, but raw supa_get is AGENT-CALLABLE (it's in TOOL_IMPLS), so a brain
# slip or a crafted query could read a brand-scoped table with no filter and sweep in
# Stucco rows. Code rail: for the client/financial/operational tables that carry a
# Vector/BMG workspace_id, if the caller didn't constrain workspace_id we inject the
# in-scope (Vector+BMG) set, and we REFUSE any query that explicitly targets the Stucco
# workspace. Non-scoped tables (doc_number_sequences, etc.) and catalog/config tables
# (products, brand_configs — may be globally scoped) pass through untouched. Closes the
# "raw supa_get can reach Stucco" gap flagged 2026-07-02.
_STUCCO_WS = "22222222-2222-4222-8222-222222222222"
_BRAND_SCOPED_TABLES = {
    "invoices", "estimates", "bmg_estimates", "installations", "contacts",
    "workflows", "pending_approvals", "crew_sms_inbox", "crew_client_errors", "leads",
}


def _inscope_workspaces() -> list:
    """Vector+BMG workspace ids (never Stucco). Canonical from crm_ops ('all' already
    excludes Stucco at the data layer); [] if crm_ops is unavailable (caller then falls
    back to a Stucco-exclusion filter)."""
    try:
        import iron_mind_crm_ops as C
        return [w for w in (C._workspaces("all") or []) if w and w != _STUCCO_WS]
    except Exception:
        return []


def _stucco_wall(table: str, filter: str):
    """Returns (blocked, filter'). blocked=True => refuse (explicit Stucco target). Else
    filter' is the (possibly workspace-injected) filter for a brand-scoped table."""
    t = (table or "").strip().lower()
    if t not in _BRAND_SCOPED_TABLES:
        return False, filter
    if _STUCCO_WS in (filter or ""):
        return True, filter                      # explicit Stucco read -> zero scope, refuse
    if "workspace_id=" in (filter or ""):
        return False, filter                     # already brand-constrained -> trust it
    inscope = _inscope_workspaces()
    inj = (f"workspace_id=in.({','.join(inscope)})" if inscope
           else f"workspace_id=not.eq.{_STUCCO_WS}")
    return False, (f"{filter}&{inj}" if filter else inj)


def supa_get(table: str, filter: str = "", select: str = "*",
             order: str = None, limit: int = 50) -> dict:
    """SELECT from a Supabase table.
    filter: PostgREST filter string, e.g. 'id=eq.abc' or 'reference_number=eq.VEC-2026-00001'
    select: column projection, e.g. 'id,subject,total_amount'
    order: 'created_at.desc' or similar"""
    # Stucco read-wall: brand-scope the filter (or refuse an explicit Stucco read).
    _blocked, filter = _stucco_wall(table, filter)
    if _blocked:
        return {"ok": True, "table": table, "count": 0, "rows": [],
                "blocked": "Stucco is out of scope for this agent (Vector+BMG only)"}
    # Build as a LIST of tuples, not a dict: PostgREST range filters use the
    # SAME column twice (e.g. scheduled_date=gte.X & scheduled_date=lte.Y). A
    # dict would overwrite the first condition with the second, silently
    # dropping the lower bound and breaking every range query. urlencode()
    # accepts a list of 2-tuples and preserves duplicate keys.
    q = [("select", select), ("limit", str(int(limit)))]
    if filter:
        for piece in filter.split("&"):
            if "=" in piece:
                k, v = piece.split("=", 1)
                q.append((k, v))
    if order:
        q.append(("order", order))
    r = _request("GET", table, query=q)
    if not r.get("ok"): return r
    return {"ok": True, "table": table, "count": len(r.get("data") or []),
            "rows": r.get("data") or []}


# ── DISPATCH RAIL ────────────────────────────────────────────────────────────
# Alex does ALL crew dispatching — the agent must NEVER set crew/foreman on a job.
# Jobs land crew-empty, ready for him. This was prompt-only doctrine the brain violated
# 2026-06-29 (created jobs with a 9- then 5-person crew). Now it's a CODE RAIL: strip
# these from any installations write through this layer. No legitimate internal caller
# sets real crew/foreman here (calendar_sync writes crew=[]; get_crew_registry is a read).
_OWNER_DISPATCH_FIELDS = ("crew", "foreman", "crew_ids")

def _strip_dispatch_fields(table: str, payload):
    """Strip owner-only dispatch fields from an installations write. Returns
    (clean_payload, stripped_keys). Handles a dict or a list of dicts (bulk insert)."""
    if table != "installations":
        return payload, []
    def _one(d):
        if not isinstance(d, dict):
            return d, []
        hit = [k for k in _OWNER_DISPATCH_FIELDS if k in d]
        if not hit:
            return d, []
        return {k: v for k, v in d.items() if k not in _OWNER_DISPATCH_FIELDS}, hit
    if isinstance(payload, list):
        out, stripped = [], []
        for d in payload:
            nd, h = _one(d); out.append(nd); stripped += h
        return out, sorted(set(stripped))
    return _one(payload)


def supa_post(table: str, row, return_inserted: bool = True) -> dict:
    """INSERT one or more rows. Returns inserted row(s) by default. Surfaces rows_affected
    so a caller (and the brain) can confirm the insert landed, not just that HTTP was 2xx."""
    row, stripped = _strip_dispatch_fields(table, row)
    if stripped:
        _LOG(f"[SUPABASE/RAIL] refused owner-only field(s) {stripped} on {table} INSERT "
             f"— Alex assigns crew/foreman, not the agent")
    prefer = "return=representation" if return_inserted else "return=minimal"
    r = _request("POST", table, body=row, prefer=prefer)
    if not r.get("ok"): return r
    rows = r.get("data") or []
    return {"ok": True, "rows": rows, "rows_affected": len(rows),
            "summary": f"inserted {len(rows)} row(s) into {table}"
                       + (f" — stripped {stripped} (owner-only)" if stripped else "")}


def supa_patch(table: str, filter: str, updates: dict, authorize: bool = False) -> dict:
    """UPDATE rows matching filter. filter MUST be specific. Enforces LWW checks on common tables.

    For critical tables (estimates/invoices/installations/contacts) the patch is
    routed through the RISK_HIGH authority gate. In balanced/strict autonomy the
    gate returns a needs_confirmation dict; the operator-confirmed re-call passes
    authorize=True (mirrors supa_delete) so the patch can actually complete."""
    if not filter:
        return {"ok": False, "error": "supa_patch requires a filter (do not bulk-update)"}

    # Dispatch rail: never let the agent set crew/foreman on an installations row.
    updates, _stripped_disp = _strip_dispatch_fields(table, updates)
    if _stripped_disp:
        _LOG(f"[SUPABASE/RAIL] refused owner-only field(s) {_stripped_disp} on {table} PATCH "
             f"— Alex assigns crew/foreman, not the agent")
        if not updates:
            return {"ok": False, "rows_affected": 0,
                    "error": f"refused: {_stripped_disp} are owner-only (Alex dispatches crew/foreman); "
                             f"nothing else to update"}

    # Strict single-PK or business-key check + gate(RISK_HIGH) for critical tables
    if table in ("estimates", "invoices", "installations", "contacts"):
        if not _patch_filter_is_safe(filter):
            return {"ok": False, "error": f"PATCH to {table} requires a single-PK or confirmed-unique business key filter."}
        try:
            import iron_mind_perms as PERMS
            g = PERMS.gate("supa_patch",
                           {"table": table, "filter": filter, "updates": updates, "authorize": authorize},
                           PERMS.RISK_HIGH, f"PATCH {table} where {filter}")
            if g: return g
        except Exception as exc:
            return {"ok": False, "error": f"perms gate unavailable: {exc}"}

    # Conditional PATCH query: L1 Connection Pool + L2 Collapsed round-trip (updated_at=lte.<proposed_ts>)
    patch_filter = filter
    is_lww = (table in ("estimates", "invoices", "installations", "contacts") and "updated_at" in updates)
    if is_lww:
        proposed_updated_at_str = updates.get("updated_at")
        if proposed_updated_at_str:
            patch_filter = f"{filter}&updated_at=lte.{proposed_updated_at_str}"

    q = {}
    for piece in patch_filter.split("&"):
        if "=" in piece:
            k, v = piece.split("=", 1)
            q[k] = v

    r = _request("PATCH", table, query=q, body=updates,
                 prefer="return=representation")

    if not r.get("ok"): 
        return r

    # If LWW was active and we got 0 rows back (or empty list in data), check if it's a conflict vs not found
    if is_lww and not r.get("data"):
        try:
            proposed_updated_at_str = updates.get("updated_at")
            # Lazy GET to disambiguate stale-conflict from row-not-found
            current = supa_get(table, filter=filter, select="updated_at", limit=1)
            if current.get("ok") and current.get("rows"):
                live_row = current["rows"][0]
                live_updated_at_str = live_row.get("updated_at")
                if not live_updated_at_str:
                    _LOG(f"[SUPABASE/LWW] Present row has NULL/None updated_at for {table} where {filter}. Retrying without conditional.")
                    q_orig = {}
                    for piece in filter.split("&"):
                        if "=" in piece:
                            k, v = piece.split("=", 1)
                            q_orig[k] = v
                    r_raw = _request("PATCH", table, query=q_orig, body=updates, prefer="return=representation")
                    if not r_raw.get("ok"): return r_raw
                    return {"ok": True, "rows": r_raw.get("data") or [], "summary": f"patched {table} where {filter} (LWW bypassed due to NULL updated_at)"}
                if live_updated_at_str and proposed_updated_at_str:
                    live_ts = datetime.fromisoformat(live_updated_at_str.replace("Z", "+00:00"))
                    prop_ts = datetime.fromisoformat(proposed_updated_at_str.replace("Z", "+00:00"))
                    if live_ts > prop_ts:
                        _LOG(f"[SUPABASE/LWW] Rejected patch to {table} where {filter}: live record is newer ({live_updated_at_str} > {proposed_updated_at_str})")
                        _record_lww_conflict(table, filter, live_updated_at_str,
                                             proposed_updated_at_str, updates)
                        return {
                            "ok": False,
                            "lww_conflict": True,
                            "error": f"LWW Conflict: proposed update is stale. Live database record is newer ({live_updated_at_str} > {proposed_updated_at_str}).",
                            "recovery": "data/lww_conflicts.jsonl",
                        }
            else:
                # Row not found (not a conflict)
                return {"ok": False, "error": f"Record not found for filter: {filter}"}
        except Exception as lww_err:
            _LOG(f"[SUPABASE/LWW] LWW check failed on exception (fail-closed): {lww_err}")
            return {"ok": False, "error": f"LWW safety check failed (fail-closed): {lww_err}"}

    # VERIFY-BEFORE-DONE: a PATCH that matched 0 rows did NOT do what was asked — PostgREST
    # returns [] (HTTP 200) when the filter matches nothing, the column/value is wrong, or RLS
    # hides the row. Collapsing that into ok:True is the literal "Done, crew cleared" lie
    # (2026-06-29). Fail it, and surface rows_affected so the brain can assert "N rows updated."
    rows = r.get("data") or []
    if not rows:
        return {"ok": False, "rows_affected": 0,
                "error": f"PATCH matched 0 rows in {table} where {filter} — the change did NOT land "
                         f"(check the filter/column/RLS). A 2xx is not proof the row changed."}
    return {"ok": True, "rows": rows, "rows_affected": len(rows),
            "summary": f"patched {len(rows)} row(s) in {table} where {filter}"}


def supa_delete(table: str, filter: str, confirm_id: str,
                authorize: bool = False) -> dict:
    """DELETE rows. §0.3 enforced — filter MUST pin a specific id (id=eq.<uuid>).
    Bulk patterns ($search-style) refused at the function level."""
    if not filter:
        return {"ok": False, "error": "DELETE requires explicit id=eq.<uuid> filter (§0.3)"}
    if not _delete_filter_is_safe(filter):
        return {
            "ok": False,
            "error": (f"DELETE filter {filter!r} is not pinned to a single primary key. "
                      "§0.3 requires id=eq.<uuid>. Build candidate list, surface to Alex, "
                      "then call supa_delete one ID at a time."),
            "rule": "search-and-destroy prevention (Apr 30, 2026 incident)",
        }
    # Second-line check: caller passes confirm_id matching the filter
    if f"id=eq.{confirm_id}" not in filter and f"uuid=eq.{confirm_id}" not in filter:
        return {"ok": False, "error": f"confirm_id {confirm_id!r} does not match filter {filter!r}"}
    # Through perms gate (HIGH risk for any delete)
    try:
        import iron_mind_perms as PERMS
        g = PERMS.gate("supa_delete",
                       {"table": table, "filter": filter, "authorize": authorize},
                       PERMS.RISK_HIGH,
                       f"DELETE from {table} where {filter}")
        if g: return g
    except Exception as exc:
        return {"ok": False, "error": f"perms gate unavailable — refusing destructive delete: {exc}"}
    q = {}
    for piece in filter.split("&"):
        if "=" in piece:
            k, v = piece.split("=", 1)
            q[k] = v
    r = _request("DELETE", table, query=q, prefer="return=representation")
    if not r.get("ok"): return r
    deleted = r.get("data") or []
    # Record undo if SAFETY available
    try:
        import iron_mind_safety as SAFETY
        SAFETY.record_undo("supa_delete", {
            "table": table, "filter": filter,
            "rows_deleted_summary": [str(row.get("id", "?"))[:50] for row in deleted[:5]],
            "summary": f"deleted from {table} where {filter}",
        })
    except Exception:
        pass
    return {"ok": True, "rows_deleted": len(deleted),
            "summary": f"deleted {len(deleted)} row(s) from {table}"}

# ════════════════════════════════════════════════════════════════
# HIGHER-LEVEL SHORTHAND FOR COMMON QUERIES
# ════════════════════════════════════════════════════════════════

def find_installation_by_po(po: str) -> dict:
    """Look up an installation by reference number OR linked_pos array membership."""
    if not po: return {"ok": False, "error": "po required"}
    # Try reference_number first
    r = supa_get("installations",
                 filter=f"reference_number=eq.{po}",
                 select="id,reference_number,linked_pos,workspace_id,business_id,doc_number,dispatch_id,status,client_company,project_name",
                 limit=5)
    if r.get("ok") and r.get("count"):
        return {"ok": True, "via": "reference_number", "installations": r["rows"]}
    # Then try linked_pos array
    r2 = supa_get("installations",
                  filter=f"linked_pos=cs.{{{po}}}",
                  select="id,reference_number,linked_pos,workspace_id,business_id,doc_number,dispatch_id,status,client_company,project_name",
                  limit=5)
    if r2.get("ok") and r2.get("count"):
        return {"ok": True, "via": "linked_pos", "installations": r2["rows"]}
    return {"ok": True, "installations": [], "summary": f"no installation found for PO {po}"}


def find_estimate_by_ref(reference_number: str) -> dict:
    if not reference_number: return {"ok": False, "error": "reference_number required"}
    r = supa_get("estimates",
                 filter=f"reference_number=eq.{reference_number}",
                 select="id,doc_number,reference_number,client_company,total,status,public_token,created_at",
                 order="created_at.desc",
                 limit=5)
    return r


def find_invoice_by_doc_number(doc_number) -> dict:
    if doc_number is None: return {"ok": False, "error": "doc_number required"}
    r = supa_get("invoices",
                 filter=f"doc_number=eq.{doc_number}",
                 select="id,doc_number,reference_number,client_company,total,total_amount,subtotal,balance_due,status,public_token,due_date,sent_at",
                 limit=5)
    return r


def find_contact_by_email(email: str, workspace_id: str = None) -> dict:
    if not email: return {"ok": False, "error": "email required"}
    flt = f"email=eq.{email}"
    if workspace_id: flt += f"&workspace_id=eq.{workspace_id}"
    return supa_get("contacts", filter=flt,
                    select="id,first_name,last_name,email,phone,company,workspace_id,account_type,tags",
                    limit=10)


def find_contact_by_company(company_substr: str, workspace_id: str = None) -> dict:
    if not company_substr: return {"ok": False, "error": "company_substr required"}
    flt = f"company=ilike.*{company_substr}*"
    if workspace_id: flt += f"&workspace_id=eq.{workspace_id}"
    return supa_get("contacts", filter=flt,
                    select="id,first_name,last_name,email,phone,company,workspace_id",
                    limit=10)


def get_business_id_for_brand(brand: str) -> dict:
    """brand: vector|bmg → workspace_id + business_id"""
    b = (brand or "").lower()
    if b == "vector": ws = BRAND_TO_WORKSPACE["vector"]
    elif b == "vector_sales": ws = BRAND_TO_WORKSPACE["vector_sales"]
    elif b == "bmg": ws = BRAND_TO_WORKSPACE["bmg"]
    else: return {"ok": False, "error": f"unknown brand {brand!r}"}
    return {"ok": True, "brand": b, "workspace_id": ws,
            "business_id": WORKSPACE_TO_BUSINESS[ws]}


def get_lessons(limit: int = 20) -> dict:
    """Read recent lessons from claude_lessons (the durable lesson store recall reads).
    2026-07-06: was reading a nonexistent `lessons` table (PGRST205); repointed to the
    real `claude_lessons` table so logged lessons are actually retrievable."""
    return supa_get("claude_lessons", select="*", order="created_at.desc", limit=limit)


def log_lesson(category: str, content: str, severity: str = "info") -> dict:
    """Append a lesson to the durable claude_lessons store.

    2026-07-06 SILENT-DATA-LOSS FIX (found by Iron Mind while persisting the Mexico-book
    lessons): this posted to a `lessons` table that DOESN'T EXIST (PGRST205 404) with a
    `content` column claude_lessons lacks -- so EVERY lesson logged through this tool was
    dropped. Now writes to the real `claude_lessons` table with its actual columns
    (summary/detail/source_agent) so the learning loop compounds instead of leaking."""
    if not category or not content:
        return {"ok": False, "error": "category and content required"}
    content = str(content)
    # claude_lessons.category is a STRICT enum; the caller's free-form label is really the
    # TOPIC, which belongs in `domain`. Map the label to the enum if it matches, else 'pattern'.
    _CAT_ENUM = ("mistake", "bug", "gotcha", "pattern", "config", "deprecation")
    cat = category.strip().lower()
    enum_cat = cat if cat in _CAT_ENUM else "pattern"
    _SEV = {"info": "low", "warn": "medium", "warning": "medium", "error": "high"}
    sev = _SEV.get(str(severity).lower(), str(severity).lower())
    if sev not in ("critical", "high", "medium", "low"):
        sev = "medium"
    return supa_post("claude_lessons", {
        "category": enum_cat,
        "domain": (category[:40] or "general"),   # NOT NULL, free-form topic
        "summary": content[:280],
        "detail": content[:4000],
        "severity": sev,
        "status": "active",
        "scope": "agent",
        "source_agent": "iron_mind",
        "created_at": datetime.now(PACIFIC).isoformat(timespec="seconds"),
    })

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

SUPABASE_TOOL_IMPLS = {
    "supa_get": supa_get,
    "supa_post": supa_post,
    "supa_patch": supa_patch,
    "supa_delete": supa_delete,
    "find_installation_by_po": find_installation_by_po,
    "find_estimate_by_ref": find_estimate_by_ref,
    "find_invoice_by_doc_number": find_invoice_by_doc_number,
    "find_contact_by_email": find_contact_by_email,
    "find_contact_by_company": find_contact_by_company,
    "get_business_id_for_brand": get_business_id_for_brand,
    "get_lessons": get_lessons,
    "log_lesson": log_lesson,
}

SUPABASE_TOOL_SCHEMAS = [
    {"name": "supa_get", "description": "SELECT rows from a Becerra CRM Supabase table. filter is PostgREST shape e.g. 'reference_number=eq.VEC-2026-00001' (combine multiple with &). select projects columns. order like 'created_at.desc'.",
     "parameters": {"type": "object", "properties": {
         "table": {"type": "string"},
         "filter": {"type": "string"},
         "select": {"type": "string", "description": "Default '*'."},
         "order": {"type": "string"},
         "limit": {"type": "integer", "description": "Default 50."},
     }, "required": ["table"]}},

    {"name": "supa_post", "description": "INSERT row(s) into a Supabase table. Pass a single object or list of objects. Returns inserted rows (Prefer: return=representation). NEVER set doc_number — the DB trigger mints atomically.",
     "parameters": {"type": "object", "properties": {
         "table": {"type": "string"},
         "row": {"description": "Object or array of objects."},
         "return_inserted": {"type": "boolean"},
     }, "required": ["table", "row"]}},

    {"name": "supa_patch", "description": "UPDATE rows matching a filter. Filter is REQUIRED — do not bulk-update. Patches to estimates/invoices/installations/contacts are RISK_HIGH: in balanced/strict autonomy they return needs_confirmation; after the operator confirms, re-call with authorize=true.",
     "parameters": {"type": "object", "properties": {
         "table": {"type": "string"},
         "filter": {"type": "string", "description": "PostgREST filter, e.g. 'id=eq.abc'. Critical tables require a single-PK (id/uuid) or confirmed-unique business key (reference_number/doc_number)."},
         "updates": {"type": "object"},
         "authorize": {"type": "boolean", "description": "Operator confirmation for HIGH-risk patches to financial tables. Only set true after the operator explicitly confirms."},
     }, "required": ["table", "filter", "updates"]}},

    {"name": "supa_delete", "description": "DELETE one specific row by primary-key filter. §0.3 SEARCH-AND-DESTROY prevention is hard-enforced — only id=eq.<uuid> style filters allowed. Bulk delete is structurally impossible. HIGH risk; gated by perms layer.",
     "parameters": {"type": "object", "properties": {
         "table": {"type": "string"},
         "filter": {"type": "string", "description": "Must include id=eq.<uuid> or uuid=eq.<uuid>."},
         "confirm_id": {"type": "string", "description": "Explicit id matching the filter."},
         "authorize": {"type": "boolean"},
     }, "required": ["table", "filter", "confirm_id"]}},

    {"name": "find_installation_by_po", "description": "Look up an installation by PO. Checks both reference_number column and the linked_pos array. Returns up to 5 candidates.",
     "parameters": {"type": "object", "properties": {"po": {"type": "string"}}, "required": ["po"]}},

    {"name": "find_estimate_by_ref", "description": "Find estimates by reference_number (e.g. dealer PO).",
     "parameters": {"type": "object", "properties": {"reference_number": {"type": "string"}}, "required": ["reference_number"]}},

    {"name": "find_invoice_by_doc_number", "description": "Find an invoice by its plain-integer doc_number (3279+ as of May 2026).",
     "parameters": {"type": "object", "properties": {"doc_number": {"type": "integer"}}, "required": ["doc_number"]}},

    {"name": "find_contact_by_email", "description": "Look up a CRM contact by email address. Optional workspace_id filter.",
     "parameters": {"type": "object", "properties": {
         "email": {"type": "string"},
         "workspace_id": {"type": "string"},
     }, "required": ["email"]}},

    {"name": "find_contact_by_company", "description": "Look up CRM contacts by company name (case-insensitive substring).",
     "parameters": {"type": "object", "properties": {
         "company_substr": {"type": "string"},
         "workspace_id": {"type": "string"},
     }, "required": ["company_substr"]}},

    {"name": "get_business_id_for_brand", "description": "Resolve brand (vector|bmg) to its workspace_id + business_id pair. Use this BEFORE any INSERT to set both correctly.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string", "enum": ["vector", "vector_sales", "bmg"]},
     }, "required": ["brand"]}},

    {"name": "get_lessons", "description": "Read recent rows from the CRM lessons table.",
     "parameters": {"type": "object", "properties": {"limit": {"type": "integer"}}, "required": []}},

    {"name": "log_lesson", "description": "Append a lesson to the CRM lessons table for future reference.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "content": {"type": "string"},
         "severity": {"type": "string", "enum": ["info", "warning", "critical"]},
     }, "required": ["category", "content"]}},
]


if __name__ == "__main__":
    # Self-test the §0.3 enforcement
    cases = [
        ("id=eq.abc-123", True),
        ("uuid=eq.7c116dede52d", True),
        ("reference_number=eq.VEC-2026-00001", False),  # not pk
        ("subject=ilike.*lunch*", False),
        ("id=in.(a,b,c)", False),
        ("status=eq.draft", False),
        ("", False),
    ]
    for flt, expected in cases:
        ok = _delete_filter_is_safe(flt)
        mark = "PASS" if ok == expected else "FAIL"
        print(f"  [{mark}] delete filter {flt!r}: safe={ok} expected={expected}")
    print(f"\nTools: {len(SUPABASE_TOOL_IMPLS)} | Schemas: {len(SUPABASE_TOOL_SCHEMAS)}")
    assert len(SUPABASE_TOOL_IMPLS) == len(SUPABASE_TOOL_SCHEMAS)
    print("BRAND map:", {k: v[:8] for k, v in BRAND_TO_WORKSPACE.items()})
