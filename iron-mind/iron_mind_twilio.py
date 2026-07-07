"""
Iron Mind — Twilio SMS Module

Crew SMS channel: crew texts +15625536759 → Twilio webhook (myinstantbook.com/api/twilio/crew-sms)
→ Supabase crew_sms_inbox table → Iron Mind polls every 60s → agent processes
→ replies via Twilio REST API → marks record replied.

Also handles outbound urgent alerts: Iron Mind → Alex's real phone via SMS
when Telegram alone isn't enough (e.g., trade stop-loss hit, crew no-show).

Storage:
    data/crew_registry.json  — phone → name mapping (local, instant lookup)
    Supabase crew_sms_inbox  — inbound queue (append-only from webhook)

Auth env vars (required):
    TWILIO_ACCOUNT_SID   — Twilio account SID
    TWILIO_AUTH_TOKEN    — Twilio auth token
    TWILIO_FROM_NUMBER   — Iron Mind's number (+15625536759)
    SUPABASE_SERVICE_ROLE — already in .env

Public API:
    twilio_send_sms(to_number, message)        — send outbound SMS
    register_crew_member(phone, name, note)    — add crew to registry
    get_crew_registry()                        — list registered crew
    poll_crew_inbox()                          — process pending inbound messages

Registration:
    TWILIO_TOOL_IMPLS   — wire into TOOLS.TOOL_IMPLS
    TWILIO_TOOL_SCHEMAS — append to TOOLS.TOOL_SCHEMAS
"""
from __future__ import annotations

import base64
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CREW_REGISTRY_FILE = os.path.join(DATA_DIR, "crew_registry.json")

SUPABASE_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
SUPABASE_URL = f"https://{SUPABASE_HOST}/rest/v1"

_lock = threading.Lock()
_LOG = print
_AGENT_FN = None


def configure(log_fn=None, agent_fn=None):
    global _LOG, _AGENT_FN
    if log_fn:
        _LOG = log_fn
    if agent_fn:
        _AGENT_FN = agent_fn


# ════════════════════════════════════════════════════════════════
# INTERNAL HELPERS
# ════════════════════════════════════════════════════════════════

def _twilio_creds():
    """Return (account_sid, auth_token, from_number) or raise if missing."""
    sid   = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.environ.get("TWILIO_FROM_NUMBER", "+15625536759").strip()
    if not sid or not token:
        raise RuntimeError(
            "TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set in .env. "
            "Find them at console.twilio.com → Account Info."
        )
    return sid, token, from_num


def _supa_headers(for_get=False):
    key = os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()
    if not key:
        raise RuntimeError("SUPABASE_SERVICE_ROLE not set in .env")
    if for_get:
        # GET requests must NOT include Content-Type or Prefer — PostgREST
        # returns 400 Bad Request when those headers appear on SELECT queries.
        return {
            "apikey": key,
            "Authorization": f"Bearer {key}",
        }
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def _supa_get(table, params=None):
    url = f"{SUPABASE_URL}/{table}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_supa_headers(for_get=True))
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        # Surface PostgREST errors clearly — e.g. table not found (404),
        # auth failure (401/403), etc. These are structural, not transient.
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        _LOG(f"[twilio] supa_get {table} HTTP {e.code}: {body[:200]}")
        if e.code == 404 and "does not exist" in body:
            _LOG(f"[twilio] SETUP REQUIRED: table '{table}' missing. "
                 f"Run crew_sms_webhook/crew_sms_inbox.sql in Supabase SQL editor: "
                 f"https://supabase.com/dashboard/project/ilbrtyoeqrbkbbotoopu/sql")
        return []
    except Exception as e:
        _LOG(f"[twilio] supa_get {table} error: {e}")
        return []


def _supa_patch(table, params, data):
    url = f"{SUPABASE_URL}/{table}?" + urllib.parse.urlencode(params)
    body = json.dumps(data, ensure_ascii=False, default=str).encode()
    headers = {**_supa_headers(), "Prefer": "return=minimal"}
    req = urllib.request.Request(url, data=body, headers=headers, method="PATCH")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return True
    except Exception as e:
        _LOG(f"[twilio] supa_patch {table} error: {e}")
        return False


# ════════════════════════════════════════════════════════════════
# CREW REGISTRY — local JSON file (fast phone → name lookup)
# ════════════════════════════════════════════════════════════════

def _load_registry() -> dict:
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(CREW_REGISTRY_FILE):
        return {}
    try:
        with open(CREW_REGISTRY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_registry(registry: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(CREW_REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(registry, f, indent=2, ensure_ascii=False)


def _normalize_phone(phone: str) -> str:
    """Normalize to E.164. Handles +1XXXXXXXXXX, 1XXXXXXXXXX, XXXXXXXXXX."""
    phone = phone.strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if not phone.startswith("+"):
        if phone.startswith("1") and len(phone) == 11:
            phone = "+" + phone
        else:
            phone = "+1" + phone
    return phone


def _lookup_crew(phone: str) -> str:
    """Return crew member name from registry, or 'Unknown'."""
    registry = _load_registry()
    return registry.get(phone, {}).get("name", "Unknown")


def register_crew_member(phone: str, name: str, note: str = "") -> dict:
    """
    Register a crew member's phone number so Iron Mind identifies them by name
    when they text the Iron Mind number.

    Args:
        phone: Phone number (any common format — normalized to E.164 internally)
        name:  Full name, e.g. "Jose Ramirez"
        note:  Optional context: role, specialty, etc.

    Returns:
        {ok, phone, name}
    """
    if not phone or not name:
        return {"ok": False, "error": "phone and name are required"}
    phone = _normalize_phone(phone)
    registry = _load_registry()
    registry[phone] = {
        "name": name.strip(),
        "phone": phone,
        "note": note.strip(),
        "registered_at": datetime.now(PACIFIC).isoformat(timespec="seconds"),
    }
    _save_registry(registry)
    _LOG(f"[twilio] Crew registered: {name} ({phone})")
    return {"ok": True, "phone": phone, "name": name.strip()}


def get_crew_registry() -> dict:
    """Return all registered crew members."""
    registry = _load_registry()
    return {
        "ok": True,
        "count": len(registry),
        "crew": list(registry.values()),
    }


# ════════════════════════════════════════════════════════════════
# OUTBOUND SMS
# ════════════════════════════════════════════════════════════════

def twilio_send_sms(to_number: str, message: str,
                    _gate_caller_context: str = "") -> dict:
    """
    Send an SMS via Twilio REST API from the Iron Mind number (+15625536759).

    Use for:
    - Urgent alerts to Alex's real phone (trade alerts, crew no-shows, etc.)
    - Replies to crew members who texted Iron Mind
    - Any outbound SMS from Iron Mind

    Args:
        to_number:             Recipient in E.164 format (+17145551234) or 10-digit US number
        message:               SMS body. Keep under 160 chars for single segment; max 1600.
        _gate_caller_context:  Internal: pass 'crew_reply' for poll_crew_inbox() auto-replies.

    Returns:
        {ok, sid, status} on success | {ok: False, error} on failure
    """
    # OUTBOUND GATE (Step 15) -- block autonomous SMS except crew auto-replies
    # and operator alerts (Alex's phone is on the internal allowlist).
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(str(to_number), "sms_send",
                                         _gate_caller_context or "twilio_send_sms()")
    except ImportError:
        pass
    if not to_number or not message:
        return {"ok": False, "error": "to_number and message are required"}

    to_number = _normalize_phone(to_number)
    message   = message.strip()[:1600]

    try:
        sid, token, from_num = _twilio_creds()
    except RuntimeError as e:
        return {"ok": False, "error": str(e)}

    url  = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
    data = urllib.parse.urlencode({
        "From": from_num,
        "To":   to_number,
        "Body": message,
    }).encode()
    creds = base64.b64encode(f"{sid}:{token}".encode()).decode()

    req = urllib.request.Request(
        url, data=data,
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type":  "application/x-www-form-urlencoded",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.loads(r.read())
            _LOG(f"[twilio] SMS sent → {to_number} | sid={body.get('sid')} status={body.get('status')}")
            return {
                "ok":     True,
                "sid":    body.get("sid"),
                "status": body.get("status"),
            }
    except urllib.error.HTTPError as e:
        err = e.read().decode()
        _LOG(f"[twilio] SMS error {e.code}: {err}")
        return {"ok": False, "error": f"HTTP {e.code}: {err}"}
    except Exception as e:
        _LOG(f"[twilio] SMS exception: {e}")
        return {"ok": False, "error": str(e)}


# ════════════════════════════════════════════════════════════════
# CREW INBOX — poll Supabase + process + reply
# ════════════════════════════════════════════════════════════════

_CREW_PROMPT = """You are Apollo, the field dispatch assistant for Vector Installation Services and BMG.

A crew member just texted the Iron Mind number. Answer their question using CRM data.

Crew: {name} ({phone})
Message: "{body}"

━━━ WHAT YOU CAN SHARE ━━━
- Job address and site location
- Client first name and site contact name + phone number
- Job date, start time, and end time
- Scope of work (what needs to be installed or completed)
- PO number
- Foreman name and contact
- Number of pieces / items in scope (descriptions only, no prices)
- Parking or access instructions if in the notes
- Whether a job is confirmed, scheduled, or rescheduled

━━━ NEVER SHARE — HARD STOPS ━━━
- ANY pricing: unit prices, line item costs, totals, subtotals, hourly rates, labor costs, material costs
- Invoice amounts, estimate amounts, quote amounts, or payment status
- Dealer billing contacts or dealer payment terms
- Internal margins, markups, or profit figures
- What other crew members earn or are paid
- Internal notes that contain dollar amounts
- Any financial data whatsoever — if a field contains a $ sign or number that looks like money, do not share it

━━━ FORMAT ━━━
- SMS only — 1-4 short sentences, plain text, no markdown, no bullet points
- If the answer requires more than 4 sentences, give the most critical info and say "Text Alex for full details"
- If the question is unclear → ask one clarifying question
- If you cannot find the job → say so and tell them to call Alex at (714) 631-7451
- If they ask about anything financial → reply: "I can't share pricing info. Call Alex at (714) 631-7451 for that."
- Never mention that you are an AI or that you are Apollo — just answer like a sharp dispatcher"""


def poll_crew_inbox(agent_fn=None) -> dict:
    """
    Poll crew_sms_inbox for pending inbound messages, run each through Iron Mind,
    send SMS replies. Called every 60 seconds by the crew_sms_poller task.

    Returns:
        {ok, processed, errors, skipped}
    """
    fn = agent_fn or _AGENT_FN
    if fn is None:
        _LOG("[twilio] poll_crew_inbox: no agent_fn configured — skipping")
        return {"ok": False, "error": "No agent function — configure(agent_fn=agent_chat) first"}

    try:
        rows = _supa_get("crew_sms_inbox", {
            "status": "eq.pending",
            "order":  "created_at.asc",
            "limit":  10,
        })
    except Exception as e:
        return {"ok": False, "error": f"Supabase poll failed: {e}"}

    if not rows:
        return {"ok": True, "processed": 0, "errors": 0, "skipped": 0}

    processed = 0
    errors    = 0
    skipped   = 0

    for row in rows:
        row_id   = row.get("id")
        from_num = row.get("from_number", "").strip()
        body     = row.get("body", "").strip()

        if not row_id or not from_num or not body:
            skipped += 1
            continue

        crew_name = _lookup_crew(from_num)
        prompt    = _CREW_PROMPT.format(name=crew_name, phone=from_num, body=body)

        # Get Iron Mind reply
        try:
            reply = fn(prompt)
            if not isinstance(reply, str):
                reply = str(reply)
            reply = reply.strip()
            # Strip any conversation-format echo the model sometimes appends.
            # e.g. "Hey, got it.\nUser: This is Alex are you working properly?"
            # We only want the assistant's response, not the echoed input.
            for _echo_prefix in ("\nUser:", "\nCrew:", "\nAssistant:", "\nModel:"):
                if _echo_prefix in reply:
                    reply = reply[:reply.index(_echo_prefix)].strip()
                    break
            reply = reply[:1600]
        except Exception as e:
            _LOG(f"[twilio] agent error for {from_num}: {e}")
            reply  = "Got your message. Something went wrong on my end — call or text Alex at (714) 631-7451."
            errors += 1

        # Send SMS (crew_reply context bypasses outbound gate -- this is
        # an internal auto-reply loop, not an agent-initiated outbound)
        sms = twilio_send_sms(from_num, reply, _gate_caller_context="crew_reply")

        # Update Supabase record
        now = datetime.now(PACIFIC).isoformat(timespec="seconds")
        _supa_patch("crew_sms_inbox", {"id": f"eq.{row_id}"}, {
            "status":     "replied" if sms.get("ok") else "sms_failed",
            "reply_body": reply,
            "replied_at": now,
            "twilio_sid": sms.get("sid", ""),
        })

        if sms.get("ok"):
            _LOG(f"[twilio] Replied to {crew_name} ({from_num}): {reply[:80]}...")
            processed += 1
        else:
            _LOG(f"[twilio] SMS FAILED for {from_num}: {sms.get('error')}")
            errors += 1

    return {"ok": True, "processed": processed, "errors": errors, "skipped": skipped}


# ════════════════════════════════════════════════════════════════
# TOOL REGISTRY
# ════════════════════════════════════════════════════════════════

TWILIO_TOOL_IMPLS = {
    "twilio_send_sms":     twilio_send_sms,
    "register_crew_member": register_crew_member,
    "get_crew_registry":   get_crew_registry,
    "poll_crew_inbox":     poll_crew_inbox,
}

TWILIO_TOOL_SCHEMAS = [
    {
        "name": "twilio_send_sms",
        "description": (
            "Send an SMS from the Iron Mind Twilio number (+15625536759). "
            "Use for urgent alerts to Alex's real phone, crew notifications, "
            "or any outbound SMS. Returns Twilio SID and delivery status."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "to_number": {
                    "type": "string",
                    "description": "Recipient phone number. E.164 preferred (+17145551234) or plain 10-digit US number.",
                },
                "message": {
                    "type": "string",
                    "description": "SMS text. Under 160 chars = single segment. Max 1600 chars.",
                },
            },
            "required": ["to_number", "message"],
        },
    },
    {
        "name": "register_crew_member",
        "description": (
            "Register a crew member's phone number in Iron Mind's crew registry. "
            "Once registered, incoming texts from that number are identified by name "
            "and Iron Mind can look up their scheduled jobs automatically."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "phone": {
                    "type": "string",
                    "description": "Phone number in any US format — normalized to E.164 internally.",
                },
                "name": {
                    "type": "string",
                    "description": "Full name, e.g. 'Jose Ramirez'.",
                },
                "note": {
                    "type": "string",
                    "description": "Optional: role, specialty, or anything useful.",
                },
            },
            "required": ["phone", "name"],
        },
    },
    {
        "name": "get_crew_registry",
        "description": "List all crew members registered in Iron Mind's SMS crew registry.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "poll_crew_inbox",
        "description": (
            "Process pending inbound SMS messages from crew. Runs automatically every 60 seconds. "
            "Call manually to flush a backlog or test the pipeline."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


if __name__ == "__main__":
    # Smoke test — registry only (no Twilio creds needed)
    r = register_crew_member("+17145551234", "Jose Ramirez", "lead installer")
    print("Register:", r)
    print("Registry:", get_crew_registry())
    print("Lookup:", _lookup_crew("+17145551234"))
