"""
iron_mind_ops_recycle.py — the ops agent's REVERSIBLE delete (recycle bin) — 2026-07-03

Alex wants the ops agent to have full CRM parity, including delete. Raw supa_delete is already
guarded (single-id only, confirm_id match, HIGH-risk perms gate with confirmation + behavioral
refusal) — but its built-in undo logs only the row IDs, so it can't truly restore. This wrapper
closes that: it snapshots the FULL row to a local recycle bin the instant before a delete lands,
so "undo that delete" re-inserts the exact row (same id, same data). Money/relational records are
steered to void/cancel (reversible + audit-preserving) unless force=True.

Result: the agent can delete anything you can, but a delete is never permanent-by-accident.

Public: ops_recycle_delete, ops_restore_deleted, ops_list_recycle_bin + TOOL_IMPLS/_SCHEMAS.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import iron_mind_supabase as SB

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
RECYCLE_FILE = os.path.join(DATA_DIR, "ops_recycle_bin.jsonl")

# Financial / relational-parent records: "removing" these should VOID/CANCEL (reversible + keeps
# the audit trail your accounting/disputes need), not hard-delete. Hard-delete is allowed only
# with force=True (and it's still snapshotted, so even that is reversible).
PROTECTED_TABLES = {
    "estimates", "invoices", "installations", "contacts",
    "engagements", "payments", "workflows",
}
# The status-flip a protected table should use instead of a delete.
_VOID_HINT = {
    "estimates": "status='voided'", "invoices": "status='voided'",
    "installations": "status='cancelled'", "engagements": "status='cancelled'",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _archive(table: str, row_id: str, row: dict, reason: str) -> None:
    """Append the full pre-delete snapshot to the local recycle bin (the undo buffer)."""
    os.makedirs(DATA_DIR, exist_ok=True)
    rec = {"ts": _now(), "table": table, "row_id": str(row_id),
           "reason": reason or "", "row_data": row, "restored_at": None}
    with open(RECYCLE_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, default=str) + "\n")


def _read_bin() -> list:
    if not os.path.exists(RECYCLE_FILE):
        return []
    out = []
    with open(RECYCLE_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    return out


def _rewrite_bin(records: list) -> None:
    tmp = RECYCLE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, default=str) + "\n")
    os.replace(tmp, RECYCLE_FILE)


def ops_recycle_delete(table: str, row_id: str, reason: str = "",
                       force: bool = False, authorize: bool = False) -> dict:
    """Delete a CRM row REVERSIBLY: snapshot -> delete. Restore later with ops_restore_deleted.

    - Single row by id only (supa_delete enforces this + the HIGH-risk confirmation gate).
    - Protected money/relational tables (estimates, invoices, installations, contacts, ...) are
      steered to a void/cancel status-flip unless force=True — those are what you actually want
      "removed" without losing the audit trail. Even a force-delete is snapshotted (reversible).
    - The snapshot is written ONLY after the delete actually lands, so a blocked/aborted delete
      never leaves an orphan undo record."""
    if not table or not row_id:
        return {"ok": False, "error": "table and row_id are required"}
    rows = SB.supa_get(table, filter=f"id=eq.{row_id}", limit=1)
    row_list = rows.get("data") if isinstance(rows, dict) else rows
    if not row_list:
        return {"ok": True, "note": f"{table}/{row_id} not found — already gone", "deleted": False}
    row = row_list[0]

    if table in PROTECTED_TABLES and not force:
        return {
            "ok": False,
            "steer": (f"'{table}' is a financial/relational record — remove it by flipping status "
                      f"({_VOID_HINT.get(table, 'status=voided/cancelled')}) via supa_patch, which "
                      "is reversible and keeps the audit trail. To hard-delete anyway, call again "
                      "with force=true (it's still snapshotted, so it's reversible)."),
            "found": {"id": row_id, "table": table},
        }

    res = SB.supa_delete(table, filter=f"id=eq.{row_id}", confirm_id=str(row_id), authorize=authorize)
    if not (isinstance(res, dict) and res.get("ok")):
        # Blocked, needs confirmation, or failed — surface it verbatim; NOTHING was archived.
        return res if isinstance(res, dict) else {"ok": False, "error": "delete failed"}

    _archive(table, row_id, row, reason)
    return {"ok": True, "deleted": True, "table": table, "row_id": str(row_id),
            "reversible": True,
            "undo": f"ops_restore_deleted('{row_id}') — restores the exact row (same id)"}


def ops_restore_deleted(row_id: str, table: str = "") -> dict:
    """Undo a recycle-bin delete: re-insert the exact snapshotted row (same id). If a row_id was
    deleted more than once, the most recent un-restored snapshot is used; pass `table` to
    disambiguate."""
    if not row_id:
        return {"ok": False, "error": "row_id required"}
    records = _read_bin()
    idx = None
    for i in range(len(records) - 1, -1, -1):   # most recent first
        r = records[i]
        if r.get("row_id") == str(row_id) and not r.get("restored_at") and (not table or r.get("table") == table):
            idx = i
            break
    if idx is None:
        return {"ok": False, "error": f"no restorable snapshot for {row_id} in the recycle bin"}
    rec = records[idx]
    ins = SB.supa_post(rec["table"], rec["row_data"])
    if not (isinstance(ins, dict) and ins.get("ok", True) and "error" not in ins):
        return {"ok": False, "error": f"restore insert failed: {(ins or {}).get('error', ins)}"}
    records[idx]["restored_at"] = _now()
    _rewrite_bin(records)
    return {"ok": True, "restored": True, "table": rec["table"], "row_id": str(row_id)}


def ops_list_recycle_bin(limit: int = 20) -> dict:
    """Show recent recycle-bin deletions (what was deleted, when, and whether it's been restored)
    so 'what did I delete' / 'undo the last one' is answerable."""
    records = _read_bin()
    items = [{"table": r.get("table"), "row_id": r.get("row_id"), "deleted_at": r.get("ts"),
              "reason": r.get("reason"), "restored": bool(r.get("restored_at"))}
             for r in records[-int(limit or 20):][::-1]]
    return {"ok": True, "count": len(items), "recent_first": items}


OPS_RECYCLE_TOOL_IMPLS = {
    "ops_recycle_delete": ops_recycle_delete,
    "ops_restore_deleted": ops_restore_deleted,
    "ops_list_recycle_bin": ops_list_recycle_bin,
}
OPS_RECYCLE_TOOL_SCHEMAS = [
    {"name": "ops_recycle_delete",
     "description": ("Delete ONE CRM row by id, REVERSIBLY (snapshot -> delete; undo with "
                     "ops_restore_deleted). Money/relational tables (estimates, invoices, "
                     "installations, contacts...) are steered to a void/cancel status-flip unless "
                     "force=true. Runs the same HIGH-risk confirmation gate as supa_delete."),
     "parameters": {"type": "object", "properties": {
         "table": {"type": "string", "description": "CRM table name"},
         "row_id": {"type": "string", "description": "the row's id (uuid) — single row only"},
         "reason": {"type": "string", "description": "why (for the recycle-bin log)"},
         "force": {"type": "boolean", "description": "hard-delete a protected/financial table anyway (still reversible)"},
         "authorize": {"type": "boolean", "description": "operator-confirmed this specific delete (passes the perms gate)"},
     }, "required": ["table", "row_id"]}},
    {"name": "ops_restore_deleted",
     "description": "Undo a recycle-bin delete — re-insert the exact snapshotted row (same id).",
     "parameters": {"type": "object", "properties": {
         "row_id": {"type": "string"},
         "table": {"type": "string", "description": "optional, to disambiguate if the id was deleted twice"},
     }, "required": ["row_id"]}},
    {"name": "ops_list_recycle_bin",
     "description": "List recent recycle-bin deletions (table, id, when, restored?) — answers 'what did I delete'.",
     "parameters": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "how many recent entries (default 20)"},
     }, "required": []}},
]
