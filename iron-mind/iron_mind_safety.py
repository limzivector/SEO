"""
Iron Mind v7.0 — Safety stack

Three layers of defense in addition to the existing risk-tier permission system:

  1) TRIP-WIRES — regex patterns that hard-block REGARDLESS of autonomy mode.
     Match = block. No prompt, no confirmation. The user has to manually edit
     this module to bypass. Last line of defense against runaway behavior.

  2) BLAST-RADIUS CAPS — counters per (action_class, day) persisted to disk.
     Each destructive class (file_writes, file_moves, file_recycles, shell_exec,
     emails_sent, browser_clicks_high) has a daily cap. Exceeded = block.
     Prevents a runaway loop from doing 10,000 of anything in one night.

  3) UNDO — every state-changing tool that supports rollback registers an
     "undo descriptor" via record_undo(). undo_last() reverses the most recent
     undoable action. /undo command surfaces this.

Both v6 and the PC/browser tools call through here BEFORE doing destructive work.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
from datetime import datetime, date
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
BLAST_FILE = os.path.join(DATA_DIR, "blast_radius.json")
UNDO_FILE = os.path.join(DATA_DIR, "undo_log.jsonl")
ACTIONS_LOG = os.path.join(DATA_DIR, "actions.jsonl")

_lock = threading.Lock()
_audit_lock = threading.Lock()
_LOG = print

def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn

def _log_err(msg: str):
    """Audit-side error reporter. Goes through the configured logger so the
    launcher / runtime log captures it."""
    try:
        _LOG(f"[SAFETY/AUDIT] {msg}")
    except Exception:
        pass

# ════════════════════════════════════════════════════════════════
# AUDIT TRAIL TAXONOMY (V12) — controlled vocabulary + log_audit helper
# ════════════════════════════════════════════════════════════════
# Adapted from commander_safety.log_audit. Every state mutation MUST log one
# event from this frozenset. Adding new events requires extending it
# (defensive — catches typos that would silently scatter into untyped events).

AUDIT_EVENTS = frozenset({
    # --- Email / Microsoft Graph ---
    "EMAIL_DRAFTED",
    "EMAIL_DRAFT_UPDATED",
    "EMAIL_DRAFT_DELETED",
    "EMAIL_SEARCH_RAN",
    "CALENDAR_EVENT_CREATED",
    "CALENDAR_EVENT_MODIFIED",
    "CALENDAR_EVENT_DELETED",
    "TODO_TASK_CREATED",
    "TODO_TASK_COMPLETED",
    # --- CRM / Supabase ---
    "ESTIMATE_BUILT",
    "ESTIMATE_DRAFT_THREADED",
    "INVOICE_BUILT",
    "INVOICE_DRAFT_THREADED",
    "JOB_DISPATCHED",
    "JOB_SIGNED_OFF",
    "SUPA_PATCHED",
    "CUSTOMER_DOSSIER_UPDATED",
    "CUSTOMER_DOSSIER_BUILT",
    # --- Specialists / Agents ---
    "SPECIALIST_FIRED",
    "SPECIALIST_COMPLETED",
    "SPECIALIST_FAILED",
    "PRE_MORTEM_RAN",
    "PRE_MORTEM_BLOCK",
    "PRE_MORTEM_WAIT",
    "BEHAVIORAL_FLAG_FIRED",
    "DECISION_LOGGED",
    "DECISION_REVIEWED",
    "PREDICTION_LOGGED",
    "PREDICTION_GRADED",
    "LESSON_AUTO_EXTRACTED",
    # --- Engineering bridge ---
    "CLAUDE_ENGINEER_DISPATCHED",
    "CLAUDE_ENGINEER_RETURNED",
    "CLAUDE_SWARM_DISPATCHED",
    "CLAUDE_SWARM_RETURNED",
    "CLAUDE_ADVISE_DISPATCHED",
    "CLAUDE_ADVISE_RETURNED",
    # --- File system / shell ---
    "FS_WRITE",
    "FS_MOVE",
    "FS_COPY",
    "FS_RECYCLE",
    "SHELL_EXEC",
    # --- Computer use ---
    "PC_CLICK",
    "PC_TYPE",
    "PC_KEY_PRESS",
    "BROWSER_CLICK",
    "BROWSER_TYPE_SUBMITTED",
    "BROWSER_RUN_JS",
    # --- Safety / governance ---
    "TRIPWIRE_BLOCKED",
    "DAILY_CAP_HIT",
    "PERMS_CONFIRMATION_REQUESTED",
    "PERMS_CONFIRMATION_GRANTED",
    "PERMS_CONFIRMATION_DENIED",
    "AUTONOMY_MODE_CHANGED",
    "HALT_FLAG_SET",
    "HALT_FLAG_CLEARED",
    "UNDO_RAN",
    # --- Memory / facts ---
    "FACT_STORED",
    "FACT_SUPERSEDED",
    "PREFERENCE_UPDATED",
    "PREFERENCE_REMOVED",
    "EPISODE_RECORDED",
    "LIVING_PROFILE_REBUILT",
    "WEEKLY_SYNTHESIS_FILED",
    "COMPRESS_SESSION_FILED",
    # --- Schedule / cron ---
    "SCHEDULED_TASK_FIRED",
    "SCHEDULED_TASK_FAILED",
    "EVENT_WATCHER_FIRED",
    # --- Reflection / self-improvement ---
    "REFLECTION_RAN",
    "SELF_HEALTH_CHECK",
    "AUTO_SELF_CORRECT_DISPATCHED",
    # --- Trading (Phase 2A paper-trade slice) ---
    "TRADE_PROPOSED",
    "TRADE_GATED",
    "TRADE_REJECTED",
    "TRADE_SUBMITTED",
    "TRADE_FILLED",
    "TRADE_FAILED",
    "TRADE_CANCELED",
    "KILL_TRIGGER_FIRED",
    "POSITION_CLOSED",
    "REGIME_COOLING_ENGAGED",
    "BEHAVIORAL_COOLING_ENGAGED",
    "LIVE_MODE_FLIP",
    # --- Audit hygiene ---
    "TYPO_AUDIT",  # fallback bucket for unknown event names
})


def _do_log_audit(event_name: str, **payload) -> dict:
    """Atomic append to actions.jsonl with flush+fsync. Never raises — logging
    failures must not break the action path."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry = {"ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
                 "event": event_name}
        # Merge payload after ts/event so the typed fields lead.
        for k, v in payload.items():
            entry[k] = v
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        with _audit_lock:
            with open(ACTIONS_LOG, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    # fsync can fail on some FS (e.g. shares); flush is best-effort.
                    pass
        return {"ok": True, "event": event_name}
    except Exception as ex:
        _log_err(f"audit append failed for {event_name!r}: {ex}")
        return {"ok": False, "error": str(ex), "event": event_name}


def log_audit(event_name: str, **payload) -> dict:
    """Append-only structured audit log. Refuses unknown event names so the
    taxonomy stays disciplined.

    Adapted from commander_safety.log_audit (durability-hardened with fsync).
    Unknown events do NOT raise — they are recorded as TYPO_AUDIT with the
    offending name so a typo can't silently disappear into the void.
    """
    try:
        if event_name not in AUDIT_EVENTS:
            _log_err(f"log_audit unknown event '{event_name}' — adding to "
                     f"AUDIT_EVENTS taxonomy required. Logged as TYPO_AUDIT.")
            return _do_log_audit("TYPO_AUDIT", attempted_event=event_name,
                                 payload=payload)
        return _do_log_audit(event_name, **payload)
    except Exception as ex:
        # Belt-and-suspenders — log_audit must never raise to its caller.
        _log_err(f"log_audit hard-failed for {event_name!r}: {ex}")
        return {"ok": False, "error": str(ex), "event": event_name}


def read_audit_trail(limit: int = 25) -> list:
    """Return the most recent `limit` audit entries from actions.jsonl, oldest
    first. Tolerates malformed lines (skips them) and missing file (returns [])."""
    if not os.path.exists(ACTIONS_LOG):
        return []
    out = []
    try:
        with open(ACTIONS_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as ex:
        _log_err(f"read_audit_trail failed: {ex}")
        return []
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 25
    if n <= 0:
        return out
    return out[-n:]

# ════════════════════════════════════════════════════════════════
# 1) TRIP-WIRES
# ════════════════════════════════════════════════════════════════
# Patterns that hard-block. Add more here as you find new failure modes.
# Each entry: (regex_pattern, scope, message). scope is informational.

_TRIPWIRES = [
    # Mass deletes
    (r"rm\s+-rf?\s+[/\\]\s*$", "shell", "rm -rf /"),
    (r"rm\s+-rf?\s+[A-Z]:\\?$", "shell", "rm -rf C:\\"),
    (r"rm\s+-rf?\s+[A-Z]:\\Users\\?$", "shell", "rm -rf user root"),
    (r"\bformat\s+[A-Z]:", "shell", "disk format"),
    (r"\bdiskpart\b", "shell", "diskpart"),
    # Mass file recursion that almost never ends well
    (r"Remove-Item\s+-Recurse\s+-Force\s+[A-Z]:\\Users", "shell", "powershell mass user delete"),
    (r"Get-ChildItem.*Remove-Item.*-Recurse.*-Force", "shell", "powershell recursive force delete"),
    # System-state mutations we will never want autonomous
    (r"\bshutdown\s+/[srpf]", "shell", "system shutdown"),
    (r"\bbcdedit\b", "shell", "boot config"),
    (r"net\s+user\s+\S+\s+/delete", "shell", "delete user account"),
    # Browser JS that touches site cookies / storage at scale
    (r"document\.cookie\s*=\s*['\"]\s*['\"]", "js", "wipe cookies"),
    (r"localStorage\.clear\s*\(", "js", "wipe localStorage"),
    # Outbound large payloads (defense against exfil patterns)
    (r"Invoke-WebRequest.*-Method\s+Post.*-Body\s+\$.*-Uri\s+http://", "shell", "post to plain HTTP"),

    # §0.3 SEARCH-AND-DESTROY rules (Becerra Apr 30, 2026 incident)
    # Code patterns where the iteration source is a Graph search/filter API result
    (r"for\s+\w+\s+in\s+(search_results|messages|events|results)[^:]*:\s*\n[^#\n]*(?:DELETE|delete\b)",
     "code", "§0.3 — iterating search results to delete"),
    (r"calendarView[^\n]*?(\.|\s+)delete\b", "code", "§0.3 — delete via calendarView results"),
    (r"messages\?\$filter=[^\n]*?(\.|\s+)delete\b", "code", "§0.3 — delete via messages $filter"),
    (r"\$search=[^\n]+?(\.|\s+)delete\b", "code", "§0.3 — delete via $search"),
    (r"\.results\.forEach\s*\([^)]*(?:DELETE|delete\(|\.remove\()", "code", "§0.3 — forEach delete on results"),
    # Shell-level Graph DELETE bulks
    (r"curl[^\n]+?graph\.microsoft\.com[^\n]+?-X\s+DELETE[^\n]+?\$\(", "shell", "§0.3 — shell loop deleting Graph items"),
    (r"for\s+\w+\s+in.*graph\.microsoft\.com.*messages.*; do.*DELETE",
     "shell", "§0.3 — shell loop deleting Graph messages"),
]

def check_tripwires(text: str, scope: str = None) -> dict:
    """Match text against trip-wires. Returns {triggered: bool, reason: str}.
    If scope is provided, only checks rules for that scope (or scope=None matches all)."""
    if not text: return {"triggered": False}
    for pat, sc, msg in _TRIPWIRES:
        if scope and sc != scope: continue
        try:
            if re.search(pat, text, re.IGNORECASE):
                _LOG(f"[SAFETY] TRIP-WIRE: {msg} matched in {scope or 'any'}")
                return {"triggered": True, "reason": msg, "scope": sc, "pattern": pat}
        except re.error:
            continue
    return {"triggered": False}

# ════════════════════════════════════════════════════════════════
# 2) BLAST-RADIUS CAPS
# ════════════════════════════════════════════════════════════════
# Per-action-class daily counters. Resets at Pacific midnight.

_DEFAULT_CAPS = {
    "fs_write": 200,
    "fs_move": 100,
    "fs_copy": 100,
    "fs_recycle": 50,
    "shell_destructive": 30,
    "email_send": 20,
    "browser_click_high": 30,
    "browser_run_js": 20,
    "key_press_high": 20,
}

def _today_key():
    return datetime.now(PACIFIC).strftime("%Y-%m-%d")

def _load_blast() -> dict:
    if not os.path.exists(BLAST_FILE):
        return {}
    try:
        with open(BLAST_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}

def _save_blast(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        tmp = BLAST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, BLAST_FILE)


def check_blast_radius(action_class: str) -> dict:
    """Return {ok: True} if under cap, {ok: False, error} if exceeded.
    Does NOT increment — call increment_blast_radius() after the action succeeds."""
    cap = _DEFAULT_CAPS.get(action_class)
    if cap is None: return {"ok": True}  # unknown class, no cap
    d = _load_blast()
    today = _today_key()
    used = d.get(today, {}).get(action_class, 0)
    if used >= cap:
        return {"ok": False,
                "error": f"daily cap reached for {action_class}: {used}/{cap}. Wait until midnight Pacific or override via increase_blast_cap.",
                "used": used, "cap": cap}
    return {"ok": True, "used": used, "cap": cap}


def increment_blast_radius(action_class: str, n: int = 1) -> dict:
    """Bump the counter after the action succeeded."""
    d = _load_blast()
    today = _today_key()
    d.setdefault(today, {})
    d[today][action_class] = d[today].get(action_class, 0) + n
    # Trim history older than 14 days
    cutoff = datetime.now(PACIFIC).date()
    keep = {}
    for k, v in d.items():
        try:
            kdate = datetime.strptime(k, "%Y-%m-%d").date()
            if (cutoff - kdate).days <= 14:
                keep[k] = v
        except ValueError:
            continue
    keep[today] = d[today]
    _save_blast(keep)
    return {"ok": True, "used": keep[today][action_class], "cap": _DEFAULT_CAPS.get(action_class)}


def get_blast_status() -> dict:
    """How much of today's blast radius has been used."""
    d = _load_blast()
    today = _today_key()
    todays = d.get(today, {})
    out = {}
    for cls, cap in _DEFAULT_CAPS.items():
        used = todays.get(cls, 0)
        out[cls] = {"used": used, "cap": cap, "remaining": cap - used}
    return {"ok": True, "date": today, "counters": out}

# ════════════════════════════════════════════════════════════════
# 3) UNDO LOG
# ════════════════════════════════════════════════════════════════
# Tools that mutate state call record_undo() with enough info to reverse.
# undo_last() pops the most recent undoable entry and reverses it.

_UNDO_HANDLERS = {}

def register_undo_handler(action_type: str, handler):
    """Tools register reversal callbacks here. handler(descriptor) -> dict."""
    _UNDO_HANDLERS[action_type] = handler


def record_undo(action_type: str, descriptor: dict):
    """Append an undo entry. descriptor is the data the handler needs to reverse."""
    os.makedirs(DATA_DIR, exist_ok=True)
    entry = {
        "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        "action_type": action_type,
        "descriptor": descriptor,
        "reversed": False,
    }
    with _lock:
        with open(UNDO_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _load_undo_log() -> list:
    if not os.path.exists(UNDO_FILE): return []
    out = []
    try:
        with open(UNDO_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try: out.append(json.loads(line))
                    except json.JSONDecodeError: continue
    except Exception:
        pass
    return out


def _rewrite_undo_log(entries: list):
    """Rewrite the undo log file. Called when entries are marked reversed."""
    with _lock:
        with open(UNDO_FILE, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")


def undo_last(n: int = 1) -> dict:
    """Reverse the last `n` undoable actions, most recent first.
    Returns a list of results."""
    entries = _load_undo_log()
    available = [(i, e) for i, e in enumerate(entries) if not e.get("reversed")]
    if not available:
        return {"ok": False, "error": "nothing to undo"}
    target = available[-n:]
    results = []
    for idx, e in reversed(target):  # most recent first
        action_type = e.get("action_type")
        handler = _UNDO_HANDLERS.get(action_type)
        if not handler:
            results.append({"action_type": action_type, "ok": False, "reason": "no handler"})
            continue
        try:
            r = handler(e["descriptor"])
            entries[idx]["reversed"] = True
            entries[idx]["reversed_at"] = datetime.now(PACIFIC).isoformat(timespec="seconds")
            results.append({"action_type": action_type, "ok": r.get("ok", True),
                           "summary": r.get("summary", ""), "ts": e["ts"]})
        except Exception as ex:
            results.append({"action_type": action_type, "ok": False, "error": str(ex)})
    _rewrite_undo_log(entries)
    return {"ok": True, "count": len(results), "results": results}

# ════════════════════════════════════════════════════════════════
# DEFAULT UNDO HANDLERS
# ════════════════════════════════════════════════════════════════

def _undo_fs_write(descriptor: dict) -> dict:
    """Reverses fs_write. descriptor: {path, prior_content, prior_existed}.
    If file existed before, restores. If not, deletes."""
    path = descriptor.get("path")
    if not path: return {"ok": False, "error": "missing path"}
    if descriptor.get("prior_existed"):
        prior = descriptor.get("prior_content", "")
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(prior)
            return {"ok": True, "summary": f"restored prior content of {path}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}
    else:
        try:
            if os.path.exists(path): os.remove(path)
            return {"ok": True, "summary": f"removed {path} (did not exist before)"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

def _undo_fs_move(descriptor: dict) -> dict:
    """Reverses fs_move by moving back."""
    src = descriptor.get("src"); dst = descriptor.get("dst")
    if not src or not dst: return {"ok": False, "error": "missing src/dst"}
    try:
        if os.path.exists(dst):
            shutil.move(dst, src)
            return {"ok": True, "summary": f"moved {dst} back to {src}"}
        return {"ok": False, "error": f"target {dst} does not exist"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

def _undo_fs_copy(descriptor: dict) -> dict:
    """Reverses fs_copy by deleting the copy at dst."""
    dst = descriptor.get("dst")
    if not dst: return {"ok": False, "error": "missing dst"}
    try:
        if os.path.isdir(dst): shutil.rmtree(dst)
        elif os.path.isfile(dst): os.remove(dst)
        return {"ok": True, "summary": f"removed copy at {dst}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# Register defaults at import time
register_undo_handler("fs_write", _undo_fs_write)
register_undo_handler("fs_move", _undo_fs_move)
register_undo_handler("fs_copy", _undo_fs_copy)

# ════════════════════════════════════════════════════════════════
# REGISTRY — exposed to the agent
# ════════════════════════════════════════════════════════════════

def undo_last_tool(n: int = 1) -> dict:
    """Tool wrapper for undo_last."""
    return undo_last(n=n)

def list_undo_log(limit: int = 20) -> dict:
    """List recent undoable actions."""
    entries = _load_undo_log()
    recent = entries[-limit:]
    return {"ok": True, "count": len(recent), "entries": [
        {"ts": e["ts"], "action_type": e["action_type"], "reversed": e.get("reversed", False),
         "summary": (e.get("descriptor", {}).get("summary", "")
                     or json.dumps(e.get("descriptor", {}))[:80])}
        for e in recent
    ]}


SAFETY_TOOL_IMPLS = {
    "undo_last": undo_last_tool,
    "list_undo_log": list_undo_log,
    "get_blast_status": get_blast_status,
}

SAFETY_TOOL_SCHEMAS = [
    {"name": "undo_last", "description": "Reverse the last N undoable actions (file writes, moves, copies). Use when the user says 'undo that', 'roll it back', 'never mind, put it back'. Confirm what's about to be reversed before calling.",
     "parameters": {"type": "object", "properties": {
         "n": {"type": "integer", "description": "How many recent actions to reverse. Default 1."},
     }, "required": []}},

    {"name": "list_undo_log", "description": "List recent state-changing actions and whether they're still reversible.",
     "parameters": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "Default 20."},
     }, "required": []}},

    {"name": "get_blast_status", "description": "Show today's daily blast-radius counters — how much of each destructive-action quota has been used.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
]


if __name__ == "__main__":
    print("Trip-wires:", len(_TRIPWIRES))
    r = check_tripwires("rm -rf /")
    print("trip 'rm -rf /':", r)
    r = check_tripwires("dir C:\\Users")
    print("trip 'dir C:\\Users':", r)
    print("blast caps:", _DEFAULT_CAPS)
    print(f"Tools: {len(SAFETY_TOOL_IMPLS)}, schemas: {len(SAFETY_TOOL_SCHEMAS)}")
