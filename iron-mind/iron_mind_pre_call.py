"""
Iron Mind v10.0 — Pre-Call Brief

Triggered ~15 min before any calendar event with attendees, this module
compiles a context dossier and ships it to Telegram so Alex walks into
every meeting briefed.

Contents of a brief:
  - Subject + time + attendees
  - Per-attendee: last 3 emails (subject + 1-line summary)
  - Per-attendee: last 3 jobs together (PO, status, total) if dealer
  - Current AR if applicable
  - Open promises / unresolved threads
  - One-paragraph "what they probably want to talk about"

The compiler runs as a focused agent invocation — Iron Mind has all the
tools it needs (email_search, find_invoice_by_doc_number, supa_get,
recall_episodes). This module just orchestrates.

Wired to the existing calendar_imminent event watcher type.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
BRIEFS_DIR = os.path.join(DATA_DIR, "pre_call_briefs")

_LOG = print
_AGENT_FN = None
_TG_SEND = None

def configure(agent_fn=None, tg_send_fn=None, log_fn=None):
    global _AGENT_FN, _TG_SEND, _LOG
    if agent_fn: _AGENT_FN = agent_fn
    if tg_send_fn: _TG_SEND = tg_send_fn
    if log_fn: _LOG = log_fn


PRE_CALL_BRIEF_PROMPT = """[PRE-CALL BRIEF — auto-fired 15 min before event]

You're prepping {name} for an upcoming meeting. Build a tight pre-call brief.

EVENT DETAILS:
  Subject: {subject}
  Start: {start} ({tz})
  Account: {account}
  Attendees: {attendees}
  Location: {location}
  Body preview: {body_preview}

DO THIS:
1. For each external attendee (skip warehouse@, info@myinstantbook, and other internal addresses):
   - email_search(account='{account}', query=their email or last name) — last 3 threads
   - find_contact_by_email(email=...) — pull CRM record + workspace
   - If they're a dealer (Vertex / Source COI / CFS / NBF / United Interiors / Emerald Blue / etc):
     supa_get('installations', 'client_company=ilike.*<dealer>*&order=created_at.desc&limit=3')
     supa_get('invoices', 'client_email=eq.<email>&order=created_at.desc&limit=5')
2. recall_episodes(query='<attendee name or company>', k=5) — surface any past lessons.
3. Synthesize ONE compressed brief, max 400 words, in this shape:

  📋 PRE-CALL BRIEF
  Meeting: <subject> at <time>
  Attendees: <list>

  CONTEXT:
  • Last we spoke: <date> — <topic>
  • Recent jobs together: <PO list with totals if dealer>
  • Open threads: <pending items>
  • AR: <if owe money — amount + age>

  LIKELY AGENDA:
  <1-2 sentences on what they probably want — based on recent emails>

  ALEX'S MOVES:
  <1-3 bullets — the negotiation/positioning angles based on past patterns>

If nothing relevant turns up, output exactly: NO_ACTION.
The brief ships to Alex via Telegram. He reads it walking into the meeting.
"""

def _now_iso():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def fire_pre_call_brief(event: dict, account: str = "vector") -> dict:
    """Build and ship a pre-call brief for the given calendar event.
    Called by the calendar_imminent watcher type."""
    if _AGENT_FN is None:
        return {"ok": False, "error": "agent_fn not configured"}

    attendees = event.get("attendees", []) or []
    # Filter out internal addresses we don't need to brief on
    internal = ("warehouse@vectorinstallations.com", "info@myinstantbook.com",
                "alex@vectorinstallations.com", "alex@businessmoving.com")
    external = [a for a in attendees if a and a.lower() not in internal]
    if not external:
        return {"ok": True, "skipped": "no external attendees", "summary": "internal-only event"}

    prompt = PRE_CALL_BRIEF_PROMPT.format(
        name="Alex",
        subject=event.get("subject", ""),
        start=event.get("start", ""),
        tz=event.get("tz", "America/Los_Angeles"),
        account=account,
        attendees=", ".join(external),
        location=event.get("location", ""),
        body_preview=(event.get("preview") or "")[:600],
    )

    started = datetime.now(PACIFIC)
    try:
        reply, _tools = _AGENT_FN(prompt)
    except Exception as e:
        return {"ok": False, "error": f"agent invocation failed: {e}"}

    # Save the brief
    try:
        os.makedirs(BRIEFS_DIR, exist_ok=True)
        brief_id = f"brief-{datetime.now(PACIFIC).strftime('%Y%m%dT%H%M%S')}"
        with open(os.path.join(BRIEFS_DIR, f"{brief_id}.json"), "w", encoding="utf-8") as f:
            json.dump({"id": brief_id, "ts": _now_iso(),
                       "event_id": event.get("id"), "subject": event.get("subject"),
                       "start": event.get("start"), "attendees": external,
                       "brief": reply}, f, indent=2, ensure_ascii=False)
    except Exception as e:
        _LOG(f"[PRECALL] brief save failed: {e}")

    silent = "NO_ACTION" in (reply or "").upper()
    if not silent and _TG_SEND and reply and reply.strip():
        try:
            _TG_SEND(reply, tag="PRECALL")
        except Exception:
            pass
    return {"ok": True, "silent": silent, "brief_chars": len(reply or ""),
            "summary": f"pre-call brief built for {event.get('subject', '')[:60]}"}


def list_recent_briefs(limit: int = 10) -> dict:
    """Read recent pre-call briefs."""
    if not os.path.isdir(BRIEFS_DIR):
        return {"ok": True, "count": 0, "briefs": []}
    files = sorted(
        [f for f in os.listdir(BRIEFS_DIR) if f.endswith(".json")],
        reverse=True,
    )[:limit]
    out = []
    for fn in files:
        try:
            with open(os.path.join(BRIEFS_DIR, fn), "r", encoding="utf-8") as f:
                out.append(json.load(f))
        except Exception:
            continue
    return {"ok": True, "count": len(out), "briefs": out}


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

PRE_CALL_TOOL_IMPLS = {
    "fire_pre_call_brief": fire_pre_call_brief,
    "list_recent_briefs": list_recent_briefs,
}

PRE_CALL_TOOL_SCHEMAS = [
    {"name": "fire_pre_call_brief", "description": "Compile + ship a pre-call brief for a calendar event. Use when user asks 'brief me on the X meeting' or when a calendar_imminent watcher fires.",
     "parameters": {"type": "object", "properties": {
         "event": {"type": "object", "description": "Calendar event dict with subject, start, attendees, etc."},
         "account": {"type": "string", "description": "Default 'vector'."},
     }, "required": ["event"]}},

    {"name": "list_recent_briefs", "description": "Read recent pre-call briefs (last N).",
     "parameters": {"type": "object", "properties": {
         "limit": {"type": "integer"},
     }, "required": []}},
]


if __name__ == "__main__":
    print(f"Tools: {len(PRE_CALL_TOOL_IMPLS)}")
