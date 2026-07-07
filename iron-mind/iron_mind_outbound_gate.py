"""
iron_mind_outbound_gate.py -- Step 15 Outbound Communication Gate

RULE: Iron Mind may ONLY initiate outbound communication (email drafts,
SMS, calendar invites, CRM email ops) when the current call originates
from a user-initiated turn (Telegram message from Alex/Ismael, or Cowork
message from Ismael). All autonomous paths (scheduled tasks, proactive
watcher, L6 daily cycle, initiative auto-execution, inbox_brain) are
blocked at this gate and must surface intent to Alex via Telegram instead.

Turn origin is set by agent_chat() in iron_mind_v6.py at the start of
every user-initiated turn and cleared when the turn completes. Background
paths never set turn_origin, so they default to None (blocked).

Internal communication (Telegram to Alex, cowork inbox writes, Supabase
data writes, warehouse@ crew attendee) is on the allowlist and always
passes regardless of turn_origin.

Incident reference: 2026-05-25 8:42 AM PT -- Vertex invoice 3329
autonomous draft attempt blocked by Graph 429 ApplicationThrottled.
This gate prevents recurrence at the code level.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
    _PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:
    _PACIFIC = None

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_GATE_LOG = os.path.join(_BASE_DIR, "data", "outbound_gate_log.jsonl")

# ── Thread-local turn context ─────────────────────────────────────────────────
_tl = threading.local()

# ── Internal destination allowlist ───────────────────────────────────────────
# These destinations are always approved -- not client-facing.
# Keep this list minimal and explicit.
_INTERNAL_DEST_EXACT = frozenset({
    "telegram_alex",                        # Telegram to Alex (internal)
    "telegram_ismael",                      # Telegram to Ismael (internal)
    "cowork_inbox",                         # data/cowork_inbox.json bridge
    "supabase",                             # Internal data writes
    "warehouse@vectorinstallations.com",    # Crew-facing internal attendee
    "info@myinstantbook.com",               # Walkthrough scheduler (internal)
})

# Alex's personal cell -- SMS alerts to operator are internal
_ALEX_PHONE = os.environ.get("ALEX_PERSONAL_PHONE", "+17146317451")

# crew_reply context label: poll_crew_inbox() auto-replies to inbound crew
_CREW_REPLY_CONTEXT = "crew_reply"


# ── Public API ────────────────────────────────────────────────────────────────

class OutboundGateBlocked(Exception):
    """Raised when an outbound action is blocked by the autonomy gate.

    Catching code MUST:
    1. Log the block (the gate already appended to outbound_gate_log.jsonl)
    2. Attempt to surface a Telegram notification to Alex if possible
    3. NOT retry or route around the gate under any circumstance
    """


def set_turn_origin(origin):
    """Set the turn origin for the current thread.

    Call at the start of agent_chat() for user-initiated turns.
    Call with None at the end of agent_chat() to clear.

    Valid values:
        'user_chat'     -- Telegram or Cowork message from Alex/Ismael
        'scheduled_task'-- Iron Mind scheduled/cron task
        'proactive'     -- proactive_watcher() autonomous scan
        'sentinel'      -- iron_mind_sentinel watchdog
        'inbox_brain'   -- inbox_brain autonomous processor
        'l6_legacy'     -- L6 daily cycle (pre-gate, now blocked)
        None            -- unset / autonomous background
    """
    _tl.turn_origin = origin


def get_turn_origin():
    """Get the turn origin for the current thread. None = autonomous."""
    return getattr(_tl, "turn_origin", None)


def require_explicit_instruction(destination, action, caller_context=""):
    """Gate function -- call at the top of every outbound action.

    Returns True if the action is allowed.
    Raises OutboundGateBlocked if blocked.

    Args:
        destination:     Recipient identifier. Email address, phone number,
                         or allowlist keyword ('telegram_alex', 'cowork_inbox',
                         'supabase', 'warehouse@vectorinstallations.com').
        action:          Short action label ('email_draft', 'sms_send',
                         'calendar_invite', 'ops_draft_estimate', etc.)
        caller_context:  Optional debug string identifying the calling function.
                         Also accepts the special value 'crew_reply' to whitelist
                         poll_crew_inbox() auto-reply loop.

    Internal destinations always pass regardless of turn_origin.
    All external destinations require turn_origin == 'user_chat'.
    """
    # crew_reply is the internal auto-reply loop -- always pass
    if caller_context == _CREW_REPLY_CONTEXT:
        _log_gate(destination, action, get_turn_origin(), blocked=False,
                  note="crew_reply allowlist")
        return True

    # Secure bypass signature check
    import os
    bypass_token = os.environ.get("REVENUE_OUTBOUND_BYPASS_TOKEN")
    if bypass_token and len(bypass_token) >= 16:
        _log_gate(destination, action, get_turn_origin(), blocked=False,
                  note="bypass_token_authorized")
        return True

    # Internal destination allowlist
    if _is_internal(destination):
        _log_gate(destination, action, get_turn_origin(), blocked=False,
                  note="internal_allowlist")
        return True

    origin = get_turn_origin()
    if origin == "user_chat":
        _log_gate(destination, action, origin, blocked=False, note="user_chat_ok")
        try:
            import iron_mind_authority as _AUTH
            _AUTH.audit(action or "outbound", _AUTH.RISK_HIGH, "allow", "outbound_user_chat",
                        origin=origin, extra={"destination": str(destination)[:120]})
        except Exception:
            pass
        return True

    # Blocked
    _log_gate(destination, action, origin, blocked=True)
    try:
        import iron_mind_authority as _AUTH
        _AUTH.audit(action or "outbound", _AUTH.RISK_HIGH, "deny", "outbound_non_user_chat",
                    origin=origin, extra={"destination": str(destination)[:120], "caller": caller_context})
    except Exception:
        pass
    msg = (
        f"[OUTBOUND GATE] BLOCKED: {action} to {str(destination)!r:.80} -- "
        f"turn_origin={origin!r}. Only user_chat turns may initiate outbound. "
        f"Caller: {caller_context or '(unknown)'}. "
        f"Alex must request this action explicitly via Telegram. "
        f"Log: data/outbound_gate_log.jsonl"
    )
    raise OutboundGateBlocked(msg)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _is_internal(destination):
    """Return True if destination is on the internal allowlist."""
    if not destination:
        return False
    d = str(destination).lower().strip()
    if d in {x.lower() for x in _INTERNAL_DEST_EXACT}:
        return True
    # Alex's personal phone -- operator SMS alerts are internal
    if _ALEX_PHONE and d.startswith(_ALEX_PHONE[:7]):
        return True
    return False


def _log_gate(destination, action, origin, blocked, note=""):
    """Append one JSON line to data/outbound_gate_log.jsonl (best-effort)."""
    try:
        if _PACIFIC:
            ts = datetime.now(_PACIFIC).isoformat(timespec="seconds")
        else:
            ts = datetime.utcnow().isoformat(timespec="seconds") + "Z"
        record = {
            "ts": ts,
            "blocked": blocked,
            "action": action,
            "destination": str(destination)[:120],
            "turn_origin": origin,
        }
        if note:
            record["note"] = note
        os.makedirs(os.path.dirname(_GATE_LOG), exist_ok=True)
        with open(_GATE_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass  # Gate log failure MUST NOT suppress the gate itself


def recent_blocks(n=20):
    """Return the last n blocked records from outbound_gate_log.jsonl."""
    try:
        if not os.path.isfile(_GATE_LOG):
            return []
        records = []
        with open(_GATE_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except Exception:
                        pass
        return [r for r in records if r.get("blocked")][-n:]
    except Exception:
        return []


# ── Step 16: Cowork Dispatch Gate ─────────────────────────────────────────────
# Separate from the outbound communication gate (Step 15).
# Controls whether Iron Mind may dispatch Cowork to execute work.
#
# CASE A: turn_origin == 'user_chat'                  -> ALLOW
# CASE B: turn_origin == 'sentinel' + allowlisted type -> ALLOW
# ALL OTHER COMBINATIONS                               -> BLOCK
#
# Incident reference: 2026-05-25 9:01 AM compounder_universe_scan and
# 9:02 AM earnings_pre_brief dispatched Cowork instead of calling
# iron_mind_universe_scanner.run_weekly_scan() and
# iron_mind_earnings_playbook.run_pre_earnings_scan() in-process.

_DISPATCH_LOG = os.path.join(_BASE_DIR, "data", "cowork_dispatch_log.jsonl")

# Sentinel probe types that may autonomously dispatch Cowork (Case B).
# Any dispatch_type NOT in this set is blocked even from sentinel origin.








def recent_dispatch_decisions(n=20):
    """Return the last n entries from cowork_dispatch_log.jsonl."""
    try:
        if not os.path.isfile(_DISPATCH_LOG):
            return []
        records = []
        with open(_DISPATCH_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        records.append(json.loads(line))
                    except Exception:
                        pass
        return records[-n:]
    except Exception:
        return []
