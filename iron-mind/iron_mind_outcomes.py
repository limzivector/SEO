"""
Iron Mind v6.0 — Outcome Tracking + Self-Learning Loop

The compounding mechanism that makes the bot get sharper week over week.

Architecture:
1. Every meaningful prescription is created via TOOLS.make_prescription() with a target_outcome
   and (optional) deadline.
2. A scheduled auto-checker runs daily at 07:00 PT — picks up prescriptions whose deadline
   has passed but haven't been checked, and asks the user about the outcome via Telegram.
3. User responses are parsed by check_outcome_from_message() and recorded via
   TOOLS.check_prescription(pid, did_it_work, evidence).
4. Periodically (weekly), TOOLS.get_prescription_history() builds a "what works for THIS user
   specifically" library that the main coach can query before issuing new prescriptions.

This is the v6.0 capability that takes Iron Mind from "smart coach who remembers" to
"coach who has run experiments on you and learned what specifically works."
"""
from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo
import iron_mind_tools as TOOLS

PACIFIC = ZoneInfo("America/Los_Angeles")

# ════════════════════════════════════════════════════════════════
# OUTCOME CHECK SCHEDULER — finds prescriptions ready for follow-up
# ════════════════════════════════════════════════════════════════

def get_pending_outcome_checks() -> list:
    """Returns prescriptions whose deadline has passed but haven't been checked.
    These are the ones we should ask the user about today."""
    presc = TOOLS._load(TOOLS.PRESCRIP_F, [])
    now = datetime.now(PACIFIC)
    pending = []
    for p in presc:
        if p.get("status") != "pending":
            continue
        deadline_str = p.get("deadline")
        if not deadline_str:
            # No deadline — check 24h after creation
            try:
                created = datetime.fromisoformat(p.get("created", ""))
                if (now - created).total_seconds() >= 24 * 3600:
                    pending.append(p)
            except Exception:
                continue
        else:
            try:
                deadline = datetime.fromisoformat(deadline_str.replace("Z", "+00:00"))
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=PACIFIC)
                if now >= deadline:
                    pending.append(p)
            except Exception:
                continue
    return pending


# ════════════════════════════════════════════════════════════════
# OUTCOME PARSER — turn user replies into structured check_prescription calls
# ════════════════════════════════════════════════════════════════



# ════════════════════════════════════════════════════════════════
# WHAT WORKS FOR HIM — personal evidence library
# ════════════════════════════════════════════════════════════════

def build_what_works_library(target_filter: str = None, limit: int = 20) -> dict:
    """Aggregate checked prescriptions into a 'what works / what fails' summary
    the main coach can read before making new recommendations.

    Returns: {
        worked: [list of prescriptions with did_it_work=true],
        failed: [list of prescriptions with did_it_work=false],
        success_rate: float,
        themes: [common patterns in what worked vs failed]
    }
    """
    presc = TOOLS._load(TOOLS.PRESCRIP_F, [])
    checked = [p for p in presc if p.get("status") == "checked"]
    if target_filter:
        checked = [p for p in checked if target_filter.lower() in p.get("target_outcome", "").lower()]

    worked = [p for p in checked if p.get("result") == "worked"]
    failed = [p for p in checked if p.get("result") == "did_not_work"]

    # Sort by recency
    worked.sort(key=lambda p: p.get("checked_at", ""), reverse=True)
    failed.sort(key=lambda p: p.get("checked_at", ""), reverse=True)

    success_rate = len(worked) / max(len(checked), 1)

    return {
        "total_checked": len(checked),
        "worked_count": len(worked),
        "failed_count": len(failed),
        "success_rate": round(success_rate, 2),
        "worked_examples": [
            {"action": p.get("action", "")[:200],
             "outcome": p.get("target_outcome", "")[:150],
             "evidence": p.get("evidence", "")[:200],
             "checked_at": p.get("checked_at", "")[:10]}
            for p in worked[:limit]
        ],
        "failed_examples": [
            {"action": p.get("action", "")[:200],
             "outcome": p.get("target_outcome", "")[:150],
             "evidence": p.get("evidence", "")[:200],
             "checked_at": p.get("checked_at", "")[:10]}
            for p in failed[:limit]
        ],
    }

# ════════════════════════════════════════════════════════════════
# AUTO-CHECK CRON — runs daily at 07:00 PT
# ════════════════════════════════════════════════════════════════


# ════════════════════════════════════════════════════════════════
# TOOL EXPORTS — what the main coach can call
# ════════════════════════════════════════════════════════════════

OUTCOME_IMPLS = {
    "get_pending_outcome_checks": get_pending_outcome_checks,
    "build_what_works_library": build_what_works_library,
}

OUTCOME_SCHEMAS = [
    {"name": "get_pending_outcome_checks",
     "description": "Find prescriptions whose deadline has passed but haven't been checked. Use to know what experiments need outcome data.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "build_what_works_library",
     "description": "Build a personal evidence library — 'what has worked for THIS user specifically vs what hasn't'. Read before making new prescriptions to avoid recommending things that have already failed for him. Returns success rate, worked examples, failed examples.",
     "parameters": {"type": "object", "properties": {
         "target_filter": {"type": "string", "description": "Optional: filter to one outcome category, e.g. 'sleep', 'protein timing', 'training volume'"},
         "limit": {"type": "integer"}
     }, "required": []}},
]

if __name__ == "__main__":
    print("Outcome tracking module loaded.")
    print(f"Tools: {list(OUTCOME_IMPLS.keys())}")
    pending = get_pending_outcome_checks()
    print(f"Pending outcome checks: {len(pending)}")
    library = build_what_works_library()
    print(f"Library: {library['total_checked']} checked, {library['worked_count']} worked, {library['failed_count']} failed")
