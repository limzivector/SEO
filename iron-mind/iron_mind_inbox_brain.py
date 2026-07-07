"""
Iron Mind v10.0 — Inbox Brain

Always-on email triage that runs every 15 min across all three accounts.
Each new inbound message gets:
  1. CLASSIFIED into one of 9 categories
  2. PRIORITIZED by sender, dollar value, urgency keywords
  3. ROUTED to the right specialist (or just acknowledged in queue)
  4. DRAFTED — specialist composes a reply on the original thread
  5. SURFACED — only urgent items Telegram-ping Alex; routine drafts wait silently

State persists at data/inbox_brain.json so we never double-process and
we know which threads already have a draft.

Categories:
  estimate_request    — dealer/customer asking for a quote
  dispatch            — job scheduling, PO updates, dispatch ops
  dealer_ops          — dealer-side operations (calendars, COIs, AP)
  vendor              — supplier/vendor invoice or update
  customer            — direct end-customer (post-sale, complaint, schedule)
  walkthrough         — request for a walkthrough/site visit
  ar_or_invoice       — payment, invoice, statement, AR collections
  internal            — Ismael/team/personal context (low priority)
  spam_or_marketing   — promo, bulk, irrelevant
  unclear             — needs human triage
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATE_FILE = os.path.join(DATA_DIR, "inbox_brain.json")

_lock = threading.Lock()
_LOG = print

# Injected at boot
_AGENT_FN = None
_INVOKE_SPECIALIST_FN = None
_TG_SEND = None
_DISPATCH_FN = None  # for tool calls
_CALL_LITE_FN = None  # NEVER re-import iron_mind_v6 — that re-executes __main__

def configure(agent_fn=None, invoke_specialist_fn=None, tg_send_fn=None,
              dispatch_fn=None, call_lite_fn=None, log_fn=None):
    global _AGENT_FN, _INVOKE_SPECIALIST_FN, _TG_SEND, _DISPATCH_FN, _CALL_LITE_FN, _LOG
    if agent_fn: _AGENT_FN = agent_fn
    if invoke_specialist_fn: _INVOKE_SPECIALIST_FN = invoke_specialist_fn
    if tg_send_fn: _TG_SEND = tg_send_fn
    if dispatch_fn: _DISPATCH_FN = dispatch_fn
    if call_lite_fn: _CALL_LITE_FN = call_lite_fn
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# CATEGORY CONFIG
# ════════════════════════════════════════════════════════════════

CATEGORIES = (
    "estimate_request", "dispatch", "dealer_ops", "vendor", "customer",
    "walkthrough", "ar_or_invoice", "internal", "spam_or_marketing", "unclear",
)

# Map category → which specialist handles it (or None for "queue silently")
SPECIALIST_FOR_CATEGORY = {
    "estimate_request": "estimate_specialist",
    "walkthrough": "walkthrough_specialist",
    "dispatch": "dispatch_specialist",
    "ar_or_invoice": None,  # Surface to Alex; he decides if invoice_specialist or AR statement
    "dealer_ops": None,     # Most are read-only; Iron Mind drafts a brief reply if needed
    "vendor": None,
    "customer": None,
    "internal": None,
    "spam_or_marketing": None,
    "unclear": None,
}

# Urgency signals — if any match, ping Alex immediately
URGENCY_PATTERNS = [
    r"\burgent\b", r"\basap\b", r"\bemergency\b", r"\btoday\b",
    r"\b(?:re)?scheduled? (?:for|to)\b.*\btoday\b",
    r"\bcheck (?:has |is )?bounce", r"\bdispute\b",
    r"\boverdue\b", r"\b(?:past|over) due\b", r"\bcollection\b",
    r"\blawsuit\b", r"\bcomplaint\b", r"\binjury\b", r"\baccident\b",
    r"\bcancel(?:lation|ling|led)?\b",
]
URGENCY_RE = re.compile("|".join(URGENCY_PATTERNS), re.IGNORECASE)

# Dollar-amount detector — anything $1k+ gets flagged

# ════════════════════════════════════════════════════════════════
# STATE PERSISTENCE
# ════════════════════════════════════════════════════════════════

def _now_iso():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")

def _load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"accounts": {}, "drafts_queue": [], "stats": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("accounts", {})
        d.setdefault("drafts_queue", [])
        d.setdefault("stats", {})
        return d
    except Exception as e:
        _LOG(f"[INBOX] state load failed: {e}")
        return {"accounts": {}, "drafts_queue": [], "stats": {}}

def _save_state(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)

# ════════════════════════════════════════════════════════════════
# CLASSIFIER
# ════════════════════════════════════════════════════════════════

CLASSIFIER_SYSTEM = """You are an email triage classifier for Becerra Inc. — two businesses:
Vector Installation Services, Business Moving Group.

You will see ONE email (subject + sender + first 800 chars of body).

Return ONLY this JSON object (no prose, no markdown):
{
  "category": "<one of: estimate_request | dispatch | dealer_ops | vendor | customer | walkthrough | ar_or_invoice | internal | spam_or_marketing | unclear>",
  "priority": "<urgent | normal | low>",
  "dollar_amount": <number or null — if email mentions a clear dollar value>,
  "from_known_dealer": <true/false>,
  "summary": "<one sentence, under 25 words>",
  "suggested_action": "<draft_reply | acknowledge_only | flag_alex | ignore>"
}

Known dealers (from_known_dealer=true if from any @these): vertexbus.com,
sourcecoi.com, cfsinstall.com, nbf.com, exemplis.com, emeraldblue.com,
unitedinteriors.com, wbmason.com, everything2go.com, mien.com, soaring.com,
toofon.com.

Estimate requests usually mention: PO, quote, estimate, pricing, scope,
bid, proposal. Dispatch usually mentions: schedule, install date, crew,
delivery, will-call, walk-through (if it's about an existing job).
Walkthrough is usually NEW lead asking for site visit / consultation.
AR/invoice mentions: payment, overdue, paid, invoice, statement,
remittance, ACH, check.

Spam/marketing: any cold pitch, newsletter, promotional content. Be aggressive
about classifying these as spam — Alex doesn't want to see them.
"""


def _classify(email: dict, call_lite_fn) -> dict:
    """Run a single Lite-model classification call. Returns parsed dict or fallback."""
    sender = (email.get("from") or "").lower()
    sender_name = email.get("from_name") or ""
    subject = email.get("subject") or ""
    preview = (email.get("preview") or "")[:800]
    prompt = f"""FROM: {sender_name} <{sender}>
SUBJECT: {subject}
BODY (first 800 chars):
{preview}

Classify."""
    try:
        raw = call_lite_fn(prompt, CLASSIFIER_SYSTEM, 512)
        if not raw: return _fallback_classification(email)
        # Strip markdown fences
        raw = re.sub(r"```(?:json)?", "", raw).strip()
        s, e = raw.find("{"), raw.rfind("}") + 1
        if s < 0: return _fallback_classification(email)
        verdict = json.loads(raw[s:e])
        # Sanity defaults
        if verdict.get("category") not in CATEGORIES:
            verdict["category"] = "unclear"
        verdict.setdefault("priority", "normal")
        verdict.setdefault("dollar_amount", None)
        verdict.setdefault("from_known_dealer", False)
        verdict.setdefault("summary", "")
        verdict.setdefault("suggested_action", "acknowledge_only")
        return verdict
    except Exception as e:
        _LOG(f"[INBOX] classifier error: {e}")
        return _fallback_classification(email)


def _fallback_classification(email: dict) -> dict:
    """Heuristic fallback when the LLM is unavailable. Conservative — defaults to flag_alex."""
    body = (email.get("preview") or "").lower()
    subject = (email.get("subject") or "").lower()
    text = subject + " " + body
    cat = "unclear"
    if URGENCY_RE.search(text): pri = "urgent"
    else: pri = "normal"
    return {"category": cat, "priority": pri, "dollar_amount": None,
            "from_known_dealer": False,
            "summary": email.get("subject", "")[:100],
            "suggested_action": "flag_alex"}

# ════════════════════════════════════════════════════════════════
# PER-MESSAGE PROCESSING
# ════════════════════════════════════════════════════════════════

def _build_specialist_input(email: dict, account: str, classification: dict) -> str:
    """Compose the task input for a specialist invocation. Includes everything
    the specialist needs to draft on-thread: account label, message_id for createReply,
    classification context, and the body."""
    return f"""[INBOX BRAIN — auto-routed]
ACCOUNT: {account}
MESSAGE_ID (for reply_to_message_id on email_draft): {email.get('id')}
FROM: {email.get('from_name') or ''} <{email.get('from')}>
RECEIVED: {email.get('received')}
SUBJECT: {email.get('subject')}
CLASSIFICATION: {classification.get('category')} (priority {classification.get('priority')})
{f"FROM_KNOWN_DEALER: yes" if classification.get('from_known_dealer') else ""}
{f"DOLLAR_AMOUNT: ${classification['dollar_amount']}" if classification.get('dollar_amount') else ""}

CONTEXT FROM CLASSIFIER:
{classification.get('summary', '')}

BODY (preview):
{(email.get('preview') or '')[:1500]}

YOUR JOB:
- Read the full message via email_get if you need more than the preview.
- Draft a reply on this thread (use email_draft with reply_to_message_id={email.get('id')}, account='{account}').
- Follow §5.3 (estimate) or §5.5 (invoice) or §5.2 (walkthrough) gold-standard.
- STOP at draft — Alex sends. Report draft id + web_link in your summary.
"""


def _process_one_message(email: dict, account: str, classification: dict,
                          state: dict, call_lite_fn) -> dict:
    """Process a single classified message: route to specialist OR queue silently OR ping Alex."""
    msg_id = email.get("id")
    cat = classification.get("category")
    suggested = classification.get("suggested_action", "acknowledge_only")
    pri = classification.get("priority", "normal")

    record = {
        "msg_id": msg_id,
        "account": account,
        "from": email.get("from"),
        "subject": email.get("subject"),
        "category": cat,
        "priority": pri,
        "summary": classification.get("summary", ""),
        "ts": _now_iso(),
        "draft_id": None,
        "specialist": None,
    }

    # Decision tree
    if suggested == "ignore" or cat == "spam_or_marketing":
        record["action"] = "ignored"
        return record

    if suggested == "flag_alex" or pri == "urgent":
        # Surface to Alex via Telegram immediately
        if _TG_SEND:
            try:
                msg = (
                    f"[INBOX URGENT — {account}]\n"
                    f"From: {email.get('from_name') or ''} <{email.get('from')}>\n"
                    f"Subject: {email.get('subject', '')[:140]}\n"
                    f"Category: {cat}, priority: {pri}\n"
                    f"Summary: {classification.get('summary','')[:240]}"
                )
                _TG_SEND(msg, tag="INBOX_URGENT")
            except Exception as e:
                _LOG(f"[INBOX] tg_send failed: {e}")
        record["action"] = "flagged_to_alex"
        return record

    # Suggested = draft_reply (or default acknowledge_only)
    specialist = SPECIALIST_FOR_CATEGORY.get(cat)
    if suggested == "draft_reply" and specialist and _INVOKE_SPECIALIST_FN:
        try:
            task_input = _build_specialist_input(email, account, classification)
            r = _INVOKE_SPECIALIST_FN(specialist, task_input)
            record["specialist"] = specialist
            record["specialist_ok"] = bool(r.get("ok"))
            record["specialist_summary"] = r.get("summary", "")[:200]
            # Try to extract draft_id from the specialist's reply text
            reply_text = r.get("reply") or ""
            m = re.search(r"draft[_\- ]?id[:\s]+([\w=+/\-]+)", reply_text, re.IGNORECASE)
            if m: record["draft_id"] = m.group(1)
            record["action"] = "draft_attempted"
        except Exception as e:
            _LOG(f"[INBOX] specialist invoke failed: {e}")
            record["action"] = "specialist_error"
            record["error"] = str(e)
    else:
        record["action"] = "queued_silent"

    return record

# ════════════════════════════════════════════════════════════════
# THE TICK — one full pass across all accounts
# ════════════════════════════════════════════════════════════════

def tick(call_lite_fn=None) -> dict:
    """Process new emails across all connected accounts. Returns summary dict.
    Called by the inbox_brain scheduled task or manually for testing."""
    state = _load_state()
    # Use the configure-injected fn — NEVER re-import iron_mind_v6 (it's __main__,
    # re-importing re-executes module-level code and duplicates TOOL_SCHEMAS).
    if call_lite_fn is None:
        call_lite_fn = _CALL_LITE_FN
    if call_lite_fn is None:
        return {"ok": False, "error": "call_lite_fn not configured (boot incomplete?)"}

    try:
        import iron_mind_msgraph as G
    except Exception as e:
        return {"ok": False, "error": f"msgraph not available: {e}"}

    tokens = G._load_tokens()
    if not tokens:
        return {"ok": True, "no_accounts": True}

    counts = {"processed": 0, "drafted": 0, "urgent": 0, "queued": 0,
              "ignored": 0, "errors": 0}
    by_account = {}
    new_records = []

    for account_label in tokens.keys():
        # Pull recent inbox
        r = G.email_read_recent(account=account_label, limit=20, folder="Inbox",
                                 unread_only=False)
        if not r.get("ok"):
            _LOG(f"[INBOX] {account_label} read failed: {r.get('error')}")
            counts["errors"] += 1
            continue
        msgs = r.get("messages", [])
        seen_ids = set(state["accounts"].get(account_label, {}).get("seen_ids", []))
        first_run = not seen_ids

        new_count = 0
        for m in msgs:
            mid = m.get("id")
            if not mid: continue
            if mid in seen_ids: continue  # already processed
            # On first run, mark all as seen but don't process — avoid floodgate
            if first_run:
                seen_ids.add(mid)
                continue
            # Classify
            classification = _classify(m, call_lite_fn)
            # Process
            rec = _process_one_message(m, account_label, classification, state, call_lite_fn)
            new_records.append(rec)
            seen_ids.add(mid)
            new_count += 1
            counts["processed"] += 1
            if rec.get("action") == "draft_attempted": counts["drafted"] += 1
            elif rec.get("action") == "flagged_to_alex": counts["urgent"] += 1
            elif rec.get("action") == "queued_silent": counts["queued"] += 1
            elif rec.get("action") == "ignored": counts["ignored"] += 1
            elif "error" in rec: counts["errors"] += 1
        # Trim seen_ids to last 500 to bound memory
        if len(seen_ids) > 500:
            seen_ids = set(list(seen_ids)[-500:])
        state["accounts"].setdefault(account_label, {})
        state["accounts"][account_label]["seen_ids"] = list(seen_ids)
        state["accounts"][account_label]["last_tick"] = _now_iso()
        state["accounts"][account_label]["last_processed_count"] = new_count
        if first_run:
            state["accounts"][account_label]["first_run_done"] = True
        by_account[account_label] = new_count

    # Persist
    state["drafts_queue"].extend(new_records)
    # Cap queue size at 200
    state["drafts_queue"] = state["drafts_queue"][-200:]
    state["stats"]["last_tick"] = _now_iso()
    state["stats"]["lifetime_processed"] = state["stats"].get("lifetime_processed", 0) + counts["processed"]
    _save_state(state)

    return {"ok": True, "counts": counts, "by_account": by_account,
            "summary": f"inbox_brain tick: {counts['processed']} new ({counts['drafted']} drafted, {counts['urgent']} urgent, {counts['queued']} queued, {counts['ignored']} ignored)"}

# ════════════════════════════════════════════════════════════════
# QUERY TOOLS — for Alex to inspect
# ════════════════════════════════════════════════════════════════

def inbox_brain_status() -> dict:
    """Show current state: per-account last tick, lifetime stats, drafts queue size."""
    state = _load_state()
    return {
        "ok": True,
        "accounts": {label: {
            "last_tick": acc.get("last_tick"),
            "last_processed_count": acc.get("last_processed_count", 0),
            "seen_ids_count": len(acc.get("seen_ids", [])),
        } for label, acc in state.get("accounts", {}).items()},
        "drafts_queue_size": len(state.get("drafts_queue", [])),
        "lifetime_processed": state.get("stats", {}).get("lifetime_processed", 0),
        "last_tick": state.get("stats", {}).get("last_tick"),
    }


def inbox_brain_recent(limit: int = 20, category: str = None,
                       priority: str = None) -> dict:
    """Show recent processed messages with their categorization + action taken."""
    state = _load_state()
    queue = state.get("drafts_queue", [])
    if category:
        queue = [r for r in queue if r.get("category") == category]
    if priority:
        queue = [r for r in queue if r.get("priority") == priority]
    queue = queue[-limit:]
    return {"ok": True, "count": len(queue), "messages": queue}


def inbox_brain_force_tick() -> dict:
    """Trigger an immediate inbox-brain pass (for testing or on-demand)."""
    return tick()

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

INBOX_BRAIN_TOOL_IMPLS = {
    "inbox_brain_status": inbox_brain_status,
    "inbox_brain_recent": inbox_brain_recent,
    "inbox_brain_force_tick": inbox_brain_force_tick,
}

INBOX_BRAIN_TOOL_SCHEMAS = [
    {"name": "inbox_brain_status", "description": "Show inbox brain state — per-account last tick, lifetime processed count, drafts queue size.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "inbox_brain_recent", "description": "List recent inbox-brain-processed messages with category, priority, action taken (drafted / urgent / queued / ignored). Filter by category or priority.",
     "parameters": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "Default 20."},
         "category": {"type": "string", "description": "Optional filter."},
         "priority": {"type": "string", "enum": ["urgent", "normal", "low"]},
     }, "required": []}},

    {"name": "inbox_brain_force_tick", "description": "Run an immediate inbox-brain pass across all connected MS accounts. Normally runs every 15 min via scheduler.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
]

# The scheduled-task prompt that fires every 15 min

if __name__ == "__main__":
    print(f"Tools: {len(INBOX_BRAIN_TOOL_IMPLS)}")
    print(f"Categories: {len(CATEGORIES)}")
    print(f"Specialists wired: {sum(1 for v in SPECIALIST_FOR_CATEGORY.values() if v)}")
