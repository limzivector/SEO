"""
Iron Mind — Decision Journal (V3 import from COMMANDER_IMPORT_PLAN.md §V3)

Per-decision journal with deferred verdict-grading. Every meaningful "should
I" decision is logged at the moment with the state-of-world snapshot, and a
review_date 90/180 days out triggers a daily-22:30 PT scheduled task that
grades the REASONING PROCESS (not just outcome).

Surface:
    log_decision(question, recommendation, alex_decision, reasoning,
                 state_of_world?, tags?, customers?, businesses?,
                 review_date_days?=180)
    list_decisions(matured_only=False, tags=[])
    review_decision(id)
    get_decision_calibration(domain, since_days)

Storage: data/decisions.jsonl (append-only) + data/decisions_index.json
(rolling status / counts for fast recall).

The grading prompt (DECISION_REVIEW_TASK_PROMPT) is fed to the agent at the
scheduled-task fire time. The agent has full tool access — it pulls supabase
rows, email threads, episodes, and external news to grade what actually
happened.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DECISIONS_LOG = os.path.join(DATA_DIR, "decisions.jsonl")

_lock = threading.Lock()
_LOG = print


def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn


# ════════════════════════════════════════════════════════════════
# STORAGE HELPERS
# ════════════════════════════════════════════════════════════════

def _iso_now() -> str:
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def _load_all() -> list:
    if not os.path.exists(DECISIONS_LOG):
        return []
    out = []
    try:
        with open(DECISIONS_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line: continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as ex:
        _LOG(f"[DECISIONS] load failed: {ex}")
        return []
    return out


def _append(entry: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(DECISIONS_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            f.flush()
            try: os.fsync(f.fileno())
            except OSError: pass


def _rewrite_all(entries: list):
    """Used when grade information is added — rewrite the whole jsonl atomically."""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = DECISIONS_LOG + ".tmp"
    with _lock:
        with open(tmp, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False, default=str) + "\n")
            f.flush()
            try: os.fsync(f.fileno())
            except OSError: pass
        os.replace(tmp, DECISIONS_LOG)


# ════════════════════════════════════════════════════════════════
# CORE TOOLS
# ════════════════════════════════════════════════════════════════

def log_decision(question: str, recommendation: str = "", alex_decision: str = "",
                 reasoning: str = "", state_of_world: dict = None,
                 tags: list = None, customers: list = None,
                 businesses: list = None, review_date_days: int = 180,
                 domain: str = "") -> dict:
    """Log a decision for deferred grading. The scheduled task at 22:30 PT
    grades any entry whose review_date <= today.

    Returns {ok, id, summary}.
    """
    if not question or not isinstance(question, str):
        return {"ok": False, "error": "question is required"}
    try:
        days = int(review_date_days or 180)
    except (TypeError, ValueError):
        days = 180
    if days < 1: days = 30
    if days > 730: days = 730
    now = datetime.now(PACIFIC)
    review_date = (now + timedelta(days=days)).date().isoformat()
    entry_id = f"d-{now.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    entry = {
        "id": entry_id,
        "logged_at": _iso_now(),
        "question": question[:1500],
        "recommendation": (recommendation or "")[:1500],
        "alex_decision": (alex_decision or "")[:1500],
        "reasoning": (reasoning or "")[:2000],
        "state_of_world": state_of_world or {},
        "tags": tags or [],
        "customers": customers or [],
        "businesses": businesses or [],
        "domain": domain or "",
        "review_date": review_date,
        "review_date_days": days,
        "graded": False,
        "verdict": None,
    }
    _append(entry)
    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("DECISION_LOGGED", id=entry_id,
                         question=question[:160],
                         review_date=review_date, domain=domain)
    except Exception:
        pass
    try:
        import iron_mind_memory_graph as GRAPH
        _dc = " | ".join(p for p in (question, recommendation, alex_decision) if p)
        GRAPH.mirror_decision(entry_id, _dc[:6000], ts=entry["logged_at"])
    except Exception:
        pass
    return {"ok": True, "id": entry_id,
            "summary": f"logged decision {entry_id} (review on {review_date})"}


def list_decisions(matured_only: bool = False, tags=None,
                   domain: str = "", since_days: int = None) -> dict:
    """List decisions, optionally filtered. Use matured_only=True to see entries
    whose review_date has passed and which haven't been graded yet."""
    entries = _load_all()
    today = datetime.now(PACIFIC).date().isoformat()
    if matured_only:
        entries = [e for e in entries
                   if (not e.get("graded")) and e.get("review_date", "9999-99-99") <= today]
    if tags:
        tag_set = set(tags)
        entries = [e for e in entries if tag_set.intersection(set(e.get("tags") or []))]
    if domain:
        entries = [e for e in entries if (e.get("domain") or "") == domain]
    if since_days:
        try:
            cutoff = (datetime.now(PACIFIC) - timedelta(days=int(since_days))).isoformat()
            entries = [e for e in entries if e.get("logged_at", "") >= cutoff]
        except (TypeError, ValueError):
            pass
    return {"ok": True, "count": len(entries), "decisions": entries[-50:]}


def review_decision(id: str, verdict: dict = None) -> dict:
    """Manually attach a verdict to a decision. Normally the scheduled task
    fires the LLM grading prompt and calls this tool with the resulting JSON.

    verdict shape (matches V3 grading prompt):
      {verdict, outcome_known, process_quality, luck_role, evidence,
       what_would_be_different, lesson_extractable, lesson_text}
    """
    if not id:
        return {"ok": False, "error": "id is required"}
    entries = _load_all()
    found = None
    for e in entries:
        if e.get("id") == id:
            found = e
            break
    if not found:
        return {"ok": False, "error": f"decision {id} not found"}
    if verdict is not None and isinstance(verdict, dict):
        found["graded"] = True
        found["graded_at"] = _iso_now()
        found["verdict"] = verdict
        _rewrite_all(entries)
        try:
            import iron_mind_safety as SAFETY
            SAFETY.log_audit("DECISION_REVIEWED", id=id,
                             verdict=verdict.get("verdict"),
                             process_quality=verdict.get("process_quality"))
        except Exception:
            pass
    return {"ok": True, "decision": found,
            "summary": f"decision {id} reviewed (verdict={(verdict or {}).get('verdict','none')})"}


def get_decision_calibration(domain: str = "", since_days: int = 365) -> dict:
    """Aggregate verdict counts (right/wrong/mixed) over the last `since_days`,
    optionally filtered by domain. Cheap rollup the system prompt and the
    /whoami slash command can read."""
    entries = _load_all()
    try:
        cutoff = (datetime.now(PACIFIC) - timedelta(days=int(since_days))).isoformat()
    except (TypeError, ValueError):
        cutoff = ""
    if cutoff:
        entries = [e for e in entries if e.get("logged_at", "") >= cutoff]
    if domain:
        entries = [e for e in entries if (e.get("domain") or "") == domain]
    graded = [e for e in entries if e.get("graded") and isinstance(e.get("verdict"), dict)]
    counts = {"right": 0, "wrong": 0, "mixed": 0, "n/a": 0}
    process = {"good": 0, "acceptable": 0, "poor": 0}
    for e in graded:
        v = (e["verdict"].get("verdict") or "n/a").lower()
        counts[v] = counts.get(v, 0) + 1
        pq = (e["verdict"].get("process_quality") or "").lower()
        if pq in process:
            process[pq] += 1
    n = len(graded)
    right_rate = (counts["right"] / n) if n else 0.0
    return {
        "ok": True,
        "domain": domain or "(all)",
        "since_days": since_days,
        "n_logged": len(entries),
        "n_graded": n,
        "verdict_counts": counts,
        "process_quality": process,
        "right_rate": round(right_rate, 3),
        "summary": (f"{n} graded, right_rate={right_rate:.0%}, process="
                    f"{process['good']}/{process['acceptable']}/{process['poor']}"),
    }


# ════════════════════════════════════════════════════════════════
# AUTO-LOGGING HOOK (called from agent_chat post-response)
# ════════════════════════════════════════════════════════════════

_DECISION_TRIGGERS = [
    "should i",
    "going to",
    "decided to",
    "going with",
    "going to hire",
    "going to drop",
]

_RECOMMENDATION_MARKERS = [
    "i recommend", "my recommendation", "i'd say", "i would say",
    "go with", "pick ", "choose ", "the right move", "the right call",
    "i'd hire", "i'd drop", "i'd go", "do it", "hold off",
    "wait on", "don't", "do not", "yes —", "no —",
]


def _looks_like_decision(user_msg: str) -> bool:
    if not user_msg or not isinstance(user_msg, str):
        return False
    low = user_msg.lower()
    return any(trig in low for trig in _DECISION_TRIGGERS)


def _looks_like_recommendation(bot_reply: str) -> bool:
    if not bot_reply or not isinstance(bot_reply, str):
        return False
    low = bot_reply.lower()
    return any(m in low for m in _RECOMMENDATION_MARKERS)


def maybe_auto_log_decision(user_msg: str, bot_reply: str,
                            tools_made: list = None) -> dict:
    """Hook for agent_chat: if the user message contains decision-trigger
    language AND the bot's reply included a recommendation, log a decision
    journal entry automatically. Returns {ok, logged, id?}."""
    if not _looks_like_decision(user_msg):
        return {"ok": True, "logged": False, "reason": "no_decision_trigger"}
    if not _looks_like_recommendation(bot_reply):
        return {"ok": True, "logged": False, "reason": "no_recommendation_marker"}
    # Trim to keep the entry tight; the full transcript is in episodes.jsonl.
    question = user_msg.strip()[:1500]
    recommendation = bot_reply.strip()[:1500]
    state = {"tools_made_this_turn": [t.get("name") for t in (tools_made or [])][:25]}
    r = log_decision(
        question=question,
        recommendation=recommendation,
        alex_decision="(pending — auto-logged at recommendation time)",
        reasoning="(auto-extracted from bot reply; review at maturity)",
        state_of_world=state,
        tags=["auto_logged"],
        review_date_days=180,
    )
    if r.get("ok"):
        return {"ok": True, "logged": True, "id": r.get("id"),
                "summary": r.get("summary")}
    return {"ok": False, "logged": False, "error": r.get("error")}


# ════════════════════════════════════════════════════════════════
# SCHEDULED-TASK PROMPT (verbatim from §V3)
# ════════════════════════════════════════════════════════════════

DECISION_REVIEW_TASK_NAME = "decision_review"
DECISION_REVIEW_TASK_TIME = "22:30"
DECISION_REVIEW_TASK_PROMPT = """[DECISION_REVIEW — daily 22:30 Pacific]

Run the decision-journal grading sweep. Steps:

1. Call list_decisions(matured_only=True). For every entry whose review_date
   has passed and graded=False, you grade it.

2. For each matured entry, build the grading prompt below substituting the
   entry's fields, then call call_lite (or use your own reasoning) and parse
   the JSON verdict. After you have the verdict, call review_decision(id=<id>,
   verdict=<json>) to attach it.

3. LESSON FILING GATE — only if ALL conditions met:
   - verdict.outcome_known = true (outcome actually confirmed, not guessed)
   - verdict.lesson_extractable = true
   - verdict.lesson_text non-empty
   If ALL met, call:
   update_preference('lessons', '<auto-key>', '<lesson_text>',
   origin='graded_outcome', confidence=0.7,
   evidence=['decision_id:<id>'], source_quote=verdict.evidence).
   If outcome_known=false: DO NOT file any lesson.

4. Write a SHORT (under 80 words) Telegram summary of the grading sweep:
   how many graded, distribution (right/wrong/mixed), any lesson auto-filed.
   If zero entries matured today, output exactly: NO_ACTION.

================================================================
GRADING PROMPT (apply per-entry; substitute the {placeholders}):
================================================================

You are auditing a business decision Alex made on {logged_date}.

Original question: {question}
Iron Mind's recommendation: {recommendation}
Alex's actual decision: {alex_decision}
Reasoning given: {reasoning}
Customers/vendors named: {customers}
Businesses involved: {businesses}
Tags: {tags}
State of world at the time: {state_of_world}

It is now {today}. {days_elapsed} days have passed.

Use tools to find what has actually happened since:
  - supa_get on the named customers/jobs to see job status, AR status, churn
  - email_search for recent thread activity with named counterparties
  - recall_episodes(query=<key terms from the decision>, k=10,
                    scope='decisions') for any relevant follow-up.
    Phase 2A.16 — pass scope='decisions' so this grading sweep doesn't pull
    in unrelated reputation / engineering / trading episodes that would
    distort the verdict.
  - web_search_grounded for any external event (industry, vendor, market)

Evaluate the REASONING PROCESS, not just the outcome. Good process + bad luck =
right. Bad process + lucky outcome = wrong. Mixed = parts of both.

Return ONLY this JSON:
{
  "verdict": "right|wrong|mixed|n/a",
  "outcome_known": true|false,
  "process_quality": "good|acceptable|poor",
  "luck_role": "low|medium|high",
  "evidence": "<2-3 sentences summarizing what happened>",
  "what_would_be_different": "<one sentence: with the benefit of hindsight, the single thing that would change in the reasoning>",
  "lesson_extractable": true|false,
  "lesson_text": "<if extractable, a sentence-form pattern that could be filed as a permanent rule, otherwise empty>"
}

If lesson_extractable=true AND outcome_known=true, the calling task will file
the lesson via update_preference with origin='graded_outcome' (Step 12.5).
If outcome_known=false, no lesson is filed regardless of lesson_extractable.
"""


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

DECISIONS_TOOL_IMPLS = {
    "log_decision": log_decision,
    "list_decisions": list_decisions,
    "review_decision": review_decision,
    "get_decision_calibration": get_decision_calibration,
}

DECISIONS_TOOL_SCHEMAS = [
    {"name": "log_decision", "description": "Log a meaningful 'should I' business decision for deferred grading. The scheduled task at 22:30 PT grades any entry whose review_date has passed (default 180 days). Use for hires, vendor moves, service-line bets, customer commitments, pricing decisions — anything Alex would benefit from auditing in 6 months.",
     "parameters": {"type": "object", "properties": {
         "question": {"type": "string", "description": "The decision question — verbatim from the conversation."},
         "recommendation": {"type": "string", "description": "Iron Mind's recommendation (or external advisor's). Optional but strongly preferred."},
         "alex_decision": {"type": "string", "description": "What Alex actually chose. Optional if not yet decided."},
         "reasoning": {"type": "string", "description": "Why this decision was made — 1-3 sentences. The grading task will compare this against what actually happened."},
         "state_of_world": {"type": "object", "description": "Snapshot of relevant state (AR aging, capacity, cash position, etc.). Free-form dict."},
         "tags": {"type": "array", "items": {"type": "string"}, "description": "Tags for filtering: ['hire','vendor','customer','pricing','expand','cut']."},
         "customers": {"type": "array", "items": {"type": "string"}, "description": "Named customers/vendors involved."},
         "businesses": {"type": "array", "items": {"type": "string"}, "description": "Which businesses: ['vector','bmg']."},
         "review_date_days": {"type": "integer", "description": "Days until review (default 180). Hire/vendor 90; service-line 365."},
         "domain": {"type": "string", "description": "Optional domain tag for calibration aggregation: 'estimate_close', 'hire_retention', etc."},
     }, "required": ["question"]}},

    {"name": "list_decisions", "description": "List logged decisions, optionally filtered. matured_only=true returns entries whose review_date has passed and which haven't been graded — used by the daily 22:30 grading sweep.",
     "parameters": {"type": "object", "properties": {
         "matured_only": {"type": "boolean"},
         "tags": {"type": "array", "items": {"type": "string"}},
         "domain": {"type": "string"},
         "since_days": {"type": "integer"},
     }, "required": []}},

    {"name": "review_decision", "description": "Attach a grading verdict to a logged decision. Called by the daily decision_review task after the LLM produces a verdict JSON. verdict shape: {verdict, outcome_known, process_quality, luck_role, evidence, what_would_be_different, lesson_extractable, lesson_text}.",
     "parameters": {"type": "object", "properties": {
         "id": {"type": "string"},
         "verdict": {"type": "object"},
     }, "required": ["id"]}},

    {"name": "get_decision_calibration", "description": "Aggregate verdict counts (right/wrong/mixed) over a window — for /whoami and the system prompt.",
     "parameters": {"type": "object", "properties": {
         "domain": {"type": "string"},
         "since_days": {"type": "integer"},
     }, "required": []}},
]


if __name__ == "__main__":
    print(f"Tools: {len(DECISIONS_TOOL_IMPLS)}")
    print(f"Task: {DECISION_REVIEW_TASK_NAME} @ {DECISION_REVIEW_TASK_TIME}")
    assert len(DECISIONS_TOOL_IMPLS) == len(DECISIONS_TOOL_SCHEMAS)
