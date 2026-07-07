"""
iron_mind_cc_decisions.py — Phase 14: Universal Decision Router
==============================================================
Single entry point for ANY Iron Mind module to push a decision to the
Command Center Decision Queue (im_decisions Supabase table).

Replaces the ad-hoc _create_decision() in iron_mind_wealth.py and gives
every module a clean, consistent path to the queue.

Decision types and what they mean:
  trade_hold       Iron Mind firewall blocked a trade — Alex must approve/reject
  advisory         Opus strategic recommendation — Iron Mind consulted Claude, here's the memo
  self_correction  ContinuousMirror HIGH finding — Iron Mind caught its own mistake
  ops              Business decision: AR hold, vendor, hire, contract, pricing
  alert            Urgent intelligence: market event, thesis threat, breaking news
  morning_brief    Daily proactive summary — 3 things Alex should act on today

All decisions surface in the Command Center ◉ Decisions channel.
Alex approves, rejects, or notes — Iron Mind tracks outcomes.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
SUPABASE_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
BASE_URL      = f"https://{SUPABASE_HOST}/rest/v1"
TABLE         = "im_decisions"

_log  = print
_lock = threading.Lock()

DECISION_TYPES = {
    "trade_hold":      "💼 Trade Hold",
    "advisory":        "🧠 Advisory",
    "self_correction": "⚡ Self-Correction",
    "ops":             "⚙️ Ops",
    "alert":           "🚨 Alert",
    "morning_brief":   "☀️ Brief",
}


def configure(log_fn=None):
    global _log
    if log_fn:
        _log = log_fn


def _get_key() -> str:
    return os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()


def _headers() -> dict:
    key = _get_key()
    return {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Prefer": "return=representation",
    }


def push_decision(
    title: str,
    description: str,
    urgency: str = "medium",
    decision_type: str = "ops",
    submitted_by: str = "iron_mind",
    suggested_action: str | None = None,
) -> dict:
    """
    Push any decision to the Command Center Decision Queue.

    Returns {ok, decision_id, title} on success or {ok: False, error} on failure.
    Thread-safe — can be called from any background thread.
    """
    key = _get_key()
    if not key:
        _log("[DECISIONS] SUPABASE_SERVICE_ROLE not set — skipping")
        return {"ok": False, "error": "no key"}

    valid_urgency = urgency if urgency in ("high", "medium", "low") else "medium"
    valid_type    = decision_type if decision_type in DECISION_TYPES else "ops"

    row: dict = {
        "title":         str(title)[:200],
        "description":   str(description)[:2000],
        "urgency":       valid_urgency,
        "decision_type": valid_type,
        "submitted_by":  submitted_by,
        "status":        "pending",
    }
    if suggested_action:
        row["suggested_action"] = str(suggested_action)[:500]

    with _lock:
        body = json.dumps(row).encode("utf-8")
        url  = f"{BASE_URL}/{TABLE}"
        try:
            req = urllib.request.Request(url, data=body, headers=_headers(), method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                result = json.loads(r.read())
                dec_id = result[0].get("id") if result else None
                _log(f"[DECISIONS] pushed [{valid_type}/{valid_urgency}] {title[:70]}")
                return {"ok": True, "decision_id": dec_id, "title": title}
        except Exception as e:
            import urllib.error as _ue
            if isinstance(e, _ue.HTTPError):
                _body = e.read().decode("utf-8", errors="replace")[:300]
                _log(f"[DECISIONS] push failed: {e} — body: {_body}")
            else:
                _log(f"[DECISIONS] push failed: {e}")
            return {"ok": False, "error": str(e)}


# ── Fetch decisions from queue ────────────────────────────────────────────────



# ── Typed convenience shorthands ──────────────────────────────────────────────








# ── Tool surface (Gemini-callable) ────────────────────────────────────────────

def _tool_push(**kw) -> dict:
    return push_decision(
        title          = kw.get("title", "Untitled"),
        description    = kw.get("description", ""),
        urgency        = kw.get("urgency", "medium"),
        decision_type  = kw.get("decision_type", "ops"),
        submitted_by   = kw.get("submitted_by", "iron_mind"),
        suggested_action = kw.get("suggested_action"),
    )

DECISION_TOOL_IMPLS = {"push_decision": lambda **kw: _tool_push(**kw)}

DECISION_TOOL_SCHEMAS = [
    {
        "name": "push_decision",
        "description": (
            "Push any important decision, advisory, alert, or recommendation to the "
            "Command Center Decision Queue. Alex reviews it in the ◉ Decisions channel "
            "and can approve or reject. Use for: trade holds, strategic recommendations, "
            "ops decisions (hire/vendor/pricing), urgent intelligence alerts, Opus advisory "
            "memos that need Alex's approval. "
            "Do NOT use for routine updates — use post_cc_message for those."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "Short decision headline. Be specific: 'TRADE HOLD 48h: SELL NVDA — panic 82/100' not 'Trade decision'",
                },
                "description": {
                    "type": "string",
                    "description": "Full context: what triggered this, what's at stake, relevant data. Alex needs enough to make the call.",
                },
                "urgency": {
                    "type": "string",
                    "enum": ["high", "medium", "low"],
                    "description": "high=Alex should see today, medium=within 48h, low=when convenient",
                },
                "decision_type": {
                    "type": "string",
                    "enum": ["trade_hold", "advisory", "self_correction", "ops", "alert", "morning_brief"],
                    "description": (
                        "trade_hold=portfolio trade blocked by firewall, "
                        "advisory=Opus strategic memo needing approval, "
                        "self_correction=Iron Mind caught its own error, "
                        "ops=business decision, alert=urgent market/business intelligence, "
                        "morning_brief=daily proactive action items"
                    ),
                },
                "submitted_by": {
                    "type": "string",
                    "enum": ["iron_mind", "cowork", "alex"],
                },
                "suggested_action": {
                    "type": "string",
                    "description": "Concrete recommendation. 'Wait 48h then reassess vs thesis' not 'Consider your options'",
                },
            },
            "required": ["title", "description", "decision_type"],
        },
    },
]
