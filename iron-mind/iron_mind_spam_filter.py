"""
iron_mind_spam_filter.py — inbound-call SPAM FILTER control + learning layer (2026-07-01)

The enforcement lives at the Twilio edge (twilio_voice_webhook/): known CRM contacts
ring straight through, blocked numbers get a busy signal, unknown callers hit a
"press 1 to connect" gate, and non-pressers go to a transcribed voicemail. This module
is the brain around that edge:

    • block_number / unblock_number / list_blocklist  — Alex controls the list in chat
      ("block that number", "who's on the blocklist?").
    • spam_report        — screening stats so the filter's work is visible.
    • spam_filter_learn  — auto-blocks repeat robodialers: a number that keeps hitting
      the gate and bailing (never presses 1, never leaves a voicemail) is a machine.
      Runs on a light schedule; every auto-block is logged and fully reversible.

Storage: Supabase spam_blocklist + call_screen_log (see twilio_voice_webhook/voice_screen.sql).

Registration:
    SPAM_FILTER_TOOL_IMPLS   → TOOLS.TOOL_IMPLS
    SPAM_FILTER_TOOL_SCHEMAS → TOOLS.TOOL_SCHEMAS
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

SUPABASE_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
SUPABASE_URL = f"https://{SUPABASE_HOST}/rest/v1"

# Learner thresholds. A human presses 1 or leaves a voicemail; a robodialer keeps
# hitting the gate and dropping. Conservative on purpose — only auto-block a number
# that has clearly, repeatedly self-identified as a machine.
_LEARN_WINDOW_DAYS = 14
_LEARN_MIN_HITS = 3           # gate hits with no human signal before auto-block

_LOG = print


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


# ── Supabase helpers (service role) ───────────────────────────────────────────
def _key() -> str:
    k = os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()
    if not k:
        raise RuntimeError("SUPABASE_SERVICE_ROLE not set in .env")
    return k


def _headers(write=False, prefer=None) -> dict:
    h = {"apikey": _key(), "Authorization": f"Bearer {_key()}"}
    if write:
        h["Content-Type"] = "application/json"
    if prefer:
        h["Prefer"] = prefer
    return h


def _get(table: str, params: dict) -> list:
    url = f"{SUPABASE_URL}/{table}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else ""
        _LOG(f"[spam] GET {table} HTTP {e.code}: {body[:200]}")
        if e.code == 404 and "does not exist" in body:
            _LOG("[spam] SETUP REQUIRED: run twilio_voice_webhook/voice_screen.sql "
                 "(python iron_mind_apply_migration.py twilio_voice_webhook/voice_screen.sql)")
        return []
    except Exception as e:
        _LOG(f"[spam] GET {table} error: {e}")
        return []


def _post(table: str, rows, prefer="return=minimal") -> bool:
    url = f"{SUPABASE_URL}/{table}"
    body = json.dumps(rows, default=str).encode()
    req = urllib.request.Request(url, data=body, headers=_headers(write=True, prefer=prefer), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=12):
            return True
    except Exception as e:
        _LOG(f"[spam] POST {table} error: {e}")
        return False


def _delete(table: str, params: dict) -> bool:
    url = f"{SUPABASE_URL}/{table}?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=_headers(prefer="return=minimal"), method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=12):
            return True
    except Exception as e:
        _LOG(f"[spam] DELETE {table} error: {e}")
        return False


def _normalize_phone(phone: str) -> str:
    """Normalize to E.164 (+1XXXXXXXXXX). Mirrors iron_mind_twilio._normalize_phone."""
    p = (phone or "").strip().replace(" ", "").replace("-", "").replace("(", "").replace(")", "")
    if not p:
        return ""
    if not p.startswith("+"):
        if p.startswith("1") and len(p) == 11:
            p = "+" + p
        else:
            p = "+1" + p
    return p


def _last10(phone: str) -> str:
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return digits[-10:]


# ── public tools ──────────────────────────────────────────────────────────────
def block_number(phone: str, reason: str = "", source: str = "manual") -> dict:
    """Add a number to the call blocklist. Blocked numbers get a busy signal and never
    reach Alex's cell. Idempotent (upsert on the number)."""
    e164 = _normalize_phone(phone)
    if len(_last10(e164)) != 10:
        return {"ok": False, "error": f"'{phone}' is not a valid 10-digit US number"}
    ok = _post("spam_blocklist",
               {"phone": e164, "reason": (reason or "").strip() or None, "source": source},
               prefer="resolution=merge-duplicates,return=minimal")
    if ok:
        _LOG(f"[spam] blocked {e164} ({source}) — {reason or 'no reason'}")
        return {"ok": True, "phone": e164, "reason": reason, "source": source}
    return {"ok": False, "error": "block failed (see logs)"}


def unblock_number(phone: str) -> dict:
    """Remove a number from the blocklist — it can ring through the normal gate again."""
    e164 = _normalize_phone(phone)
    if not e164:
        return {"ok": False, "error": "phone required"}
    ok = _delete("spam_blocklist", {"phone": f"eq.{e164}"})
    if ok:
        _LOG(f"[spam] unblocked {e164}")
        return {"ok": True, "phone": e164}
    return {"ok": False, "error": "unblock failed (see logs)"}


def list_blocklist() -> dict:
    """List every blocked number, noisiest first (manual + auto-learned)."""
    rows = _get("spam_blocklist", {"select": "phone,reason,source,hit_count,last_seen",
                                    "order": "hit_count.desc"})
    return {"ok": True, "count": len(rows), "blocked": rows}


def spam_report(days: int = 7) -> dict:
    """Screening stats over the last `days`: how many calls were blocked, screened,
    passed the gate, went to voicemail, or rang straight through as known contacts."""
    try:
        days = max(1, min(int(days), 90))
    except Exception:
        days = 7
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    rows = _get("call_screen_log",
                {"select": "from_number,disposition,created_at",
                 "created_at": f"gte.{since}", "order": "created_at.desc", "limit": "5000"})
    tally: dict = {}
    for r in rows:
        d = r.get("disposition") or "?"
        tally[d] = tally.get(d, 0) + 1
    spam_blocked = tally.get("blocked", 0)
    filtered = spam_blocked + tally.get("no_input", 0)
    return {
        "ok": True,
        "window_days": days,
        "total_calls": len(rows),
        "by_disposition": tally,
        "reached_you": tally.get("allowed", 0) + tally.get("passed_gate", 0),
        "spam_stopped": filtered,
        "voicemails": tally.get("voicemail", 0),
    }


def spam_filter_learn() -> dict:
    """Auto-block repeat robodialers. A number that hit the gate >= _LEARN_MIN_HITS
    times in the window and NEVER pressed 1 or left a voicemail is a machine. Runs on a
    light schedule. Every auto-block is reversible with unblock_number()."""
    since = (datetime.now(timezone.utc) - timedelta(days=_LEARN_WINDOW_DAYS)).isoformat()
    rows = _get("call_screen_log",
                {"select": "from_number,disposition",
                 "created_at": f"gte.{since}", "limit": "5000"})
    # Aggregate per caller: gate hits with no human signal vs. any human signal.
    stats: dict = {}
    for r in rows:
        num = r.get("from_number") or ""
        if not num or len(_last10(num)) != 10:
            continue
        s = stats.setdefault(num, {"gate": 0, "human": 0})
        d = r.get("disposition")
        if d in ("screened", "no_input"):
            s["gate"] += 1
        elif d in ("passed_gate", "voicemail", "allowed"):
            s["human"] += 1

    already = {r.get("phone") for r in _get("spam_blocklist", {"select": "phone"})}
    already10 = {_last10(p) for p in already}

    newly = []
    for num, s in stats.items():
        if s["human"] == 0 and s["gate"] >= _LEARN_MIN_HITS and _last10(num) not in already10:
            res = block_number(num, reason=f"auto: {s['gate']} gate hits, never pressed 1",
                               source="auto")
            if res.get("ok"):
                newly.append(num)
    if newly:
        _LOG(f"[spam] learner auto-blocked {len(newly)}: {', '.join(newly)}")
    return {"ok": True, "auto_blocked": newly, "count": len(newly)}


# ── tool registry ─────────────────────────────────────────────────────────────
SPAM_FILTER_TOOL_IMPLS = {
    "block_number":     block_number,
    "unblock_number":   unblock_number,
    "list_blocklist":   list_blocklist,
    "spam_report":      spam_report,
    "spam_filter_learn": spam_filter_learn,
}

SPAM_FILTER_TOOL_SCHEMAS = [
    {
        "name": "block_number",
        "description": ("Add a phone number to the inbound-call spam blocklist. Blocked "
                        "callers get a busy signal and never reach the cell. Use when Alex "
                        "says to block a number."),
        "parameters": {
            "type": "object",
            "properties": {
                "phone":  {"type": "string", "description": "Number to block (any US format)."},
                "reason": {"type": "string", "description": "Optional note, e.g. 'car warranty robocall'."},
            },
            "required": ["phone"],
        },
    },
    {
        "name": "unblock_number",
        "description": "Remove a number from the call blocklist so it can ring through the normal gate again.",
        "parameters": {
            "type": "object",
            "properties": {"phone": {"type": "string", "description": "Number to unblock (any US format)."}},
            "required": ["phone"],
        },
    },
    {
        "name": "list_blocklist",
        "description": "List every blocked inbound-call number, noisiest first (both manual and auto-learned).",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "spam_report",
        "description": ("Show inbound-call screening stats over the last N days: how many calls "
                        "were blocked, screened, reached you, or went to voicemail."),
        "parameters": {
            "type": "object",
            "properties": {"days": {"type": "integer", "description": "Lookback window (1-90, default 7)."}},
            "required": [],
        },
    },
    {
        "name": "spam_filter_learn",
        "description": ("Auto-block repeat robodialers — numbers that keep hitting the press-1 "
                        "gate and never connect or leave a voicemail. Runs on a schedule; safe to call manually."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


if __name__ == "__main__":
    print("normalize:", _normalize_phone("(714) 631-7451"), _normalize_phone("7146317451"))
    print("last10:", _last10("+17146317451"))
    print("report:", json.dumps(spam_report(7), indent=2))
