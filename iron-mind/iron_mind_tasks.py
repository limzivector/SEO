"""
Iron Mind v6.0 — Scheduled Tasks (Phase 4)

Persistent, agent-driven tasks that run in the background.

A "task" is:
  - id:       uuid string, unique
  - name:     short label
  - prompt:   the natural-language instruction the agent receives when due
  - trigger:  {"type": "interval"|"daily"|"weekly"|"once", ...}
  - last_run: ISO timestamp or null
  - next_run: ISO timestamp (computed from trigger + last_run)
  - enabled:  bool
  - history:  rolling list of recent run summaries (kept small)

Trigger forms:
  {"type": "interval", "minutes": 60}                       — every hour
  {"type": "daily",    "at": "09:00"}                        — every day 9am Pacific
  {"type": "weekly",   "day": "monday", "at": "09:00"}      — Monday 9am Pacific
  {"type": "once",     "at": "2026-05-08T17:00:00-07:00"}    — single fire

The scheduler thread wakes every 30s, finds due tasks, and dispatches them
to a worker that calls agent_chat (injected) with the task's prompt.

Why a separate file: the existing iron_mind_v6.scheduler_loop is hardcoded
(morning checkin, weight nudge, etc.). User-defined recurring work needs
its own persistence + execution path. Both schedulers can coexist.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
TASKS_FILE = os.path.join(DATA_DIR, "tasks.json")

_lock = threading.Lock()
_HISTORY_KEEP = 10  # last N runs per task

# Injected at startup by iron_mind_v6.py
_AGENT_FN = None      # callable(prompt: str) -> (text, tool_calls_list)
_TG_SEND = None       # callable(text, tag=None) -> None
_LOG = print          # callable(msg) -> None

def configure(agent_fn, tg_send_fn, log_fn=None):
    """Inject runtime dependencies. Called by iron_mind_v6.main() at boot."""
    global _AGENT_FN, _TG_SEND, _LOG
    _AGENT_FN = agent_fn
    _TG_SEND = tg_send_fn
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# PERSISTENCE
# ════════════════════════════════════════════════════════════════

def _load_tasks() -> list:
    if not os.path.exists(TASKS_FILE):
        return []
    try:
        with open(TASKS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []

def _save_tasks(tasks: list):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        tmp = TASKS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tasks, f, indent=2, ensure_ascii=False)
            f.flush()
            try: os.fsync(f.fileno())
            except Exception: pass
        os.replace(tmp, TASKS_FILE)

# ════════════════════════════════════════════════════════════════
# TRIGGER MATH
# ════════════════════════════════════════════════════════════════

_DAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
         "friday": 4, "saturday": 5, "sunday": 6}

def _parse_hhmm(s: str) -> tuple:
    """'09:00' -> (9, 0). '9:00' -> (9, 0). '09:00 AM' -> (9, 0)."""
    s = (s or "").strip().upper().replace(" ", "")
    pm = s.endswith("PM")
    am = s.endswith("AM")
    if pm or am: s = s[:-2]
    parts = s.split(":")
    h = int(parts[0])
    m = int(parts[1]) if len(parts) > 1 else 0
    if pm and h < 12: h += 12
    if am and h == 12: h = 0
    return h, m

def _trigger_hhmm(trigger: dict) -> tuple:
    """Resolve fire time from a trigger, accepting both the canonical "at":"HH:MM"
    form AND the hour_pt/minute_pt alias some module SCHEDULER_TASKs declare. Without
    this, those tasks silently defaulted to 09:00 (the universe scanner, screener,
    dip-alert and earnings briefs all misfired — 2026-06-18)."""
    if trigger.get("at"):
        return _parse_hhmm(trigger.get("at"))
    if "hour_pt" in trigger:
        try:
            return int(trigger.get("hour_pt", 9)), int(trigger.get("minute_pt", 0))
        except Exception:
            pass
    return 9, 0


def _trigger_day(trigger: dict) -> str:
    """Resolve weekly day from "day" OR the day_of_week alias. Default monday."""
    return (trigger.get("day") or trigger.get("day_of_week") or "monday")


def _compute_next_run(trigger: dict, now: datetime, last_run_iso: str = None) -> str:
    """Return ISO timestamp of next fire. Caller persists this for fast scheduler checks."""
    t = trigger.get("type")
    if t == "interval":
        minutes = max(1, int(trigger.get("minutes", 60)))
        base = datetime.fromisoformat(last_run_iso) if last_run_iso else now
        # Normalize base to tz-aware — last_run may be a naive ISO string
        # from an older scheduler cycle. Naive base -> naive nxt -> nxt < now throws.
        if hasattr(base, 'tzinfo') and base.tzinfo is None:
            base = base.replace(tzinfo=now.tzinfo)
        nxt = base + timedelta(minutes=minutes)
        # If we're already past `nxt` (e.g. bot was down), schedule from now
        if nxt < now: nxt = now + timedelta(seconds=10)
        return nxt.isoformat()
    if t == "daily":
        h, m = _trigger_hhmm(trigger)
        candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if candidate <= now:
            candidate = candidate + timedelta(days=1)
        return candidate.isoformat()
    if t == "weekly":
        h, m = _trigger_hhmm(trigger)
        target_dow = _DAYS.get(_trigger_day(trigger).lower(), 0)
        candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
        # Move to target day-of-week
        delta = (target_dow - now.weekday()) % 7
        candidate = candidate + timedelta(days=delta)
        if candidate <= now:
            candidate = candidate + timedelta(days=7)
        return candidate.isoformat()
    if t == "once":
        # caller passes ISO string directly
        return trigger.get("at", now.isoformat())
    # Unknown trigger — don't fire
    return (now + timedelta(days=365)).isoformat()

# ════════════════════════════════════════════════════════════════
# TOOLS — exposed to the agent
# ════════════════════════════════════════════════════════════════

def create_task(name: str, prompt: str, trigger: dict) -> dict:
    """Create a recurring or one-shot task. The agent will receive `prompt`
    when the trigger fires. Trigger shapes documented in module docstring."""
    if not isinstance(trigger, dict) or "type" not in trigger:
        return {"ok": False, "error": "trigger must be a dict with a 'type' key"}
    if trigger["type"] not in ("interval", "daily", "weekly", "once"):
        return {"ok": False, "error": f"unknown trigger type: {trigger['type']}"}
    now = datetime.now(PACIFIC)
    task = {
        "id": str(uuid.uuid4())[:8],
        "name": name or "(unnamed)",
        "prompt": prompt,
        "trigger": trigger,
        "created": now.isoformat(),
        "last_run": None,
        "next_run": _compute_next_run(trigger, now, None),
        "enabled": True,
        "history": [],
    }
    tasks = _load_tasks()
    tasks.append(task)
    _save_tasks(tasks)
    return {"ok": True, "task": task, "summary": f"created task {task['id']!r}: {name}, next run {task['next_run']}"}


def resync_schedules() -> dict:
    """Recompute next_run for every recurring task from its (alias-aware) trigger.
    One-time heal so tasks persisted before the hour_pt/day_of_week alias fix
    (2026-06-18) move to their INTENDED fire time immediately instead of after one
    more misfire. Idempotent — only rewrites when the computed time actually changes.
    Never touches 'once' tasks (their next_run is the fire timestamp)."""
    tasks = _load_tasks()
    now = datetime.now(PACIFIC)
    changed = []
    for t in tasks:
        trig = t.get("trigger") or {}
        if trig.get("type") in ("once", None):
            continue
        # 2026-07-02: skip DISABLED tasks. A disabled task is parked (next_run pushed ~10yr
        # out); recomputing it here would overwrite that sentinel with a real fire time and
        # silently un-park a deliberately-stopped schedule. Resync only heals LIVE tasks.
        if not t.get("enabled", True):
            continue
        new_nr = _compute_next_run(trig, now, t.get("last_run"))
        if new_nr != t.get("next_run"):
            t["next_run"] = new_nr
            changed.append({"name": t.get("name"), "next_run": new_nr})
    if changed:
        _save_tasks(tasks)
    return {"ok": True, "resynced": len(changed), "changed": changed}


def list_tasks(enabled_only: bool = False) -> dict:
    """List all tasks with their schedules and last-run summaries."""
    tasks = _load_tasks()
    if enabled_only:
        tasks = [t for t in tasks if t.get("enabled")]
    return {"ok": True, "count": len(tasks), "tasks": tasks}


def update_task(id: str, name: str = None, prompt: str = None,
                trigger: dict = None, enabled: bool = None) -> dict:
    """Modify an existing task. Any field omitted is left untouched."""
    tasks = _load_tasks()
    for t in tasks:
        if t["id"] == id:
            if name is not None: t["name"] = name
            if prompt is not None: t["prompt"] = prompt
            if trigger is not None:
                t["trigger"] = trigger
                t["next_run"] = _compute_next_run(trigger, datetime.now(PACIFIC), t.get("last_run"))
            if enabled is not None: t["enabled"] = bool(enabled)
            _save_tasks(tasks)
            return {"ok": True, "task": t, "summary": f"updated task {id}"}
    return {"ok": False, "error": f"task {id} not found"}


def cancel_task(id: str) -> dict:
    """Permanently remove a task by id."""
    tasks = _load_tasks()
    before = len(tasks)
    tasks = [t for t in tasks if t["id"] != id]
    if len(tasks) == before:
        return {"ok": False, "error": f"task {id} not found"}
    _save_tasks(tasks)
    return {"ok": True, "summary": f"cancelled task {id}"}


def run_task_now(id: str) -> dict:
    """Force-run a task immediately, ignoring its trigger schedule.
    Returns the agent's reply text."""
    tasks = _load_tasks()
    for t in tasks:
        if t["id"] == id:
            return _execute_task(t, forced=True)
    return {"ok": False, "error": f"task {id} not found"}

# ════════════════════════════════════════════════════════════════
# EXECUTION + SCHEDULER LOOP
# ════════════════════════════════════════════════════════════════

# Phase 2A.29.2 — Plumbing-failure prefixes that should be treated as
# SILENT for scheduled tasks. These are tooling/critic/subprocess errors
# that have no operator value; they're already logged to disk
# (critic_rejections.jsonl, /tmp logs, etc.) and shipping them to Telegram
# is pure noise. The operator wakes up to "[critic-scrapped...]" and gets
# nothing actionable. Logged-only by design.
#
# Each entry is a lowercased substring to match against (reply or "").lower().
_SILENT_REPLY_PATTERNS = (
    "[critic-scrapped",
    "[error: claude_code_consult",
    "[error] ",
    "[skipped:",
    "[no-op]",
    "engineering no-op",
    "consult_unwired",
    "outside_window",
    "[critic 3rd-pass rejected",
    # 2026-05-17: "hit a wall" is the model's generic failure phrase when
    # it cannot ground claims with tool data (thin episode history).
    # It's noise on Telegram — not actionable. Log silently.
    "hit a wall",
)


def _is_silent_plumbing_reply(reply: str) -> bool:
    """Phase 2A.29.2 — True iff the reply is a plumbing-level
    failure/scrap notice that should NOT ship to Telegram for scheduled
    tasks. Already logged to disk; surfacing to operator is noise."""
    if not reply:
        return True
    low = reply.lower()
    return any(p in low for p in _SILENT_REPLY_PATTERNS)


# ── DETERMINISTIC DIRECT-FUNCTION TASKS ──────────────────────────────────────
# Some scheduled tasks are pure deterministic bookkeeping whose entire job is to
# call ONE Python function (grade snapshot, outcome scoring). Routing those through
# a brain (LLM) turn is fragile: the 6/27 grade_snapshot_weekly run returned empty/
# timeout TWICE and falsely reported "SENTINEL DID NOT RUN" even though
# run_weekly_snapshot() is a 3-line deterministic call. Registered tasks here run in
# CODE, never the brain -- no timeout, no empty reply, no false "did not run". Value
# = (module, zero-arg function returning a dict).
_DIRECT_TASK_FNS: dict[str, tuple[str, str]] = {
    # The learning-loop SCORER class -- pure deterministic bookkeeping ("call fn(),
    # output NO_ACTION"). All run in CODE now, never the brain, so none can repeat
    # the 6/27 grade_snapshot "SENTINEL DID NOT RUN" (brain timeout/empty) failure.
    "grade_snapshot_weekly": ("iron_mind_grade_tracker", "run_weekly_snapshot"),
    "grade_outcome_scoring": ("iron_mind_grade_tracker", "run_daily_scoring"),
    "attribution_daily_scoring": ("iron_mind_attribution", "run_daily_scoring"),
    "council_outcome_scoring": ("iron_mind_council_outcomes", "run_daily_scoring"),
    # Verify-the-verifier: daily check that every scoring lane above is actually grading
    # due work + the learning-loop heartbeat is alive (the 6/27 calibration-dark failure
    # class, watched). Pings Alex only on a real dark lane. Code, never the brain.
    "verifier_health_check": ("iron_mind_verifier_health", "run_verifier_health"),
    # Monthly edge-proof backtest -- heavy + deterministic, MUST run in code (a
    # multi-minute brain turn would blow the wall); hang-proof + disk-cached.
    "edge_backtest_monthly": ("iron_mind_backtest", "run_scheduled_backtest"),
    # Weekly full-board grade broadcast to the shared 3-way ledger + War Room digest
    # (the Forge's coverage-unlock ask 6/27). Deterministic: grade ~140 names live,
    # post each verdict (source=iron_mind) + one human digest. Code, never the brain.
    "forge_grade_broadcast_weekly": ("iron_mind_forge", "run_forge_grade_broadcast"),
    # Ops integration health: probe Graph mailboxes (self-heal near-expiry tokens) + CRM
    # rail every 6h; alert Alex only on a rail that needs re-auth/repair. Code, never brain.
    "ops_health_watchdog": ("iron_mind_ops_health", "run_ops_health_watchdog"),
    # Ops governance watcher: daily cross-check of the audit trail vs the autonomy policy;
    # alert only on a real anomaly (rail bypass / unauthorized auto / runaway). Code, not brain.
    "ops_oversight_watchdog": ("iron_mind_ops_oversight", "run_ops_oversight_watchdog"),
    # Ops skill distillation: weekly re-distill of validated reusable skills from lessons +
    # audit; stale/failing patterns self-retire. Code, never the brain.
    "ops_skill_distillation": ("iron_mind_ops_skills", "run_skill_distillation"),
    # Ops proactive radar: daily AM live business sweep; pings only on real flags (critical
    # AR / overdue / stale estimates / job readiness). Code, never the brain.
    "ops_radar_watchdog": ("iron_mind_ops_radar", "run_ops_radar_watchdog"),
    # Ops outcome attribution: weekly self-scoring (estimate approval + invoice collection from
    # the live CRM); pings only on a bad signal with sample. Code, never the brain.
    "ops_attribution_scoring": ("iron_mind_ops_attribution", "run_ops_attribution_scoring"),
    # Ops job-integrity reconciler: daily calendar<->CRM<->crew-app cross-check; pings only on a
    # job that would fall between them (esp. calendar-orphan the crew app won't show). Code, not brain.
    "ops_jobcheck_watchdog": ("iron_mind_ops_jobcheck", "run_ops_jobcheck_watchdog"),
    # Ops crew-issue watch: every 3h, catch + cluster crew problem texts (crew_sms_inbox); pings
    # Alex on new reports, loud if a cluster looks like a bug. Code, never the brain.
    "ops_crew_issue_watchdog": ("iron_mind_ops_crewwatch", "run_ops_crew_issue_watchdog"),
    # Ops crew-crash watch: every 3h, cluster front-end crashes auto-reported by the crew PWA
    # (crew_client_errors); pings Alex on a recurring crash caught before they text. Code, not brain.
    "ops_crew_error_watchdog": ("iron_mind_ops_crewwatch", "run_ops_crew_error_watchdog"),
    # PR-health watchdog: every 30min, catch any open CRM PR whose build is RED so a broken
    # PR can't pass as 'done' even if the agent wedged before verifying it. Code, not brain.
    "ops_pr_health_watchdog": ("iron_mind_ops_prhealth", "run_ops_pr_health_watchdog"),
    # Weekly Monday rank cycle (2026-07-01 audit): ran via the BRAIN path but its tool
    # was never in the wealth allowlist -> the brain couldn't call it -> NO_ACTION for
    # 4 straight Mondays (history dark since 6/02). Deterministic rank+digest is exactly
    # the scorer class this registry exists for. Code, never the brain; the digest
    # passes through _summarize_direct_result and reaches Alex.
    "compounder_weekly_rank": ("iron_mind_compounder", "compounder_weekly_cycle"),
    "seo_radar_audit": ("iron_mind_seo_radar", "run_seo_radar_audit"),
}


def register_direct_task(name: str, module: str, fn: str) -> None:
    """Register a deterministic scheduled task to run as a direct CODE call (never the
    brain). Idempotent; safe to call at boot."""
    _DIRECT_TASK_FNS[name] = (module, fn)


def _summarize_direct_result(name: str, res) -> str:
    """Direct-fn result -> scheduler summary. Pure bookkeeping is silent (NO_ACTION);
    the functions ping their own real signals. A dict with ok==False surfaces as an
    error so a genuine data failure is never hidden behind NO_ACTION. A dict that
    carries a non-empty 'digest' (e.g. the weekly compounder board) is DELIVERED —
    a report-producing task must never be silenced by the bookkeeping default."""
    if isinstance(res, dict) and res.get("ok") is False:
        return f"[ERROR] {name}: {res.get('error', 'direct-fn returned ok=False')}"
    if isinstance(res, dict) and (res.get("digest") or "").strip():
        return str(res["digest"]).strip()
    return "NO_ACTION"


def _run_direct_task(name: str) -> str:
    """Import + call the registered deterministic function (no brain). Returns its
    summary string; raises only if the import/call itself fails (caller catches)."""
    mod_name, fn_name = _DIRECT_TASK_FNS[name]
    import importlib
    mod = importlib.import_module(mod_name)
    return _summarize_direct_result(name, getattr(mod, fn_name)())


def _execute_task(task: dict, forced: bool = False) -> dict:
    """Run one task. A task registered in _DIRECT_TASK_FNS runs as a deterministic
    CODE call (never the brain). Otherwise its prompt runs through the agent. Updates
    last_run/next_run and appends a history entry."""
    # scheduled-task origin for BOTH paths (a direct fn may call a gated writer,
    # e.g. forge_warroom_announce, which needs the scheduled_task origin).
    try:
        import iron_mind_outbound_gate as _OG
        _OG.set_turn_origin("scheduled_task")
    except Exception:
        pass
    if task.get("name") in _DIRECT_TASK_FNS:
        # DETERMINISTIC FAST PATH -- in CODE, no brain, can't timeout/empty-reply.
        try:
            reply = _run_direct_task(task["name"])
        except Exception as e:
            reply = f"[ERROR] {type(e).__name__}: {e}"
        _tools = []
    else:
        if _AGENT_FN is None:
            return {"ok": False, "error": "agent function not configured (boot incomplete)"}
        prefix = "[TASK FORCED]" if forced else "[TASK SCHEDULED]"
        full_prompt = (
            f"{prefix} You are running a scheduled task: {task['name']!r}.\n"
            f"This is autonomous work — no user is waiting. Use whatever tools you "
            f"need. When done, produce a SHORT summary (under 150 words). If the "
            f"task is unproductive at this moment (no relevant signal), output "
            f"exactly: NO_ACTION. The summary you produce will be sent to the user.\n\n"
            f"TASK PROMPT:\n{task['prompt']}"
        )
        try:
            reply, _tools = _AGENT_FN(full_prompt)
        except Exception as e:
            reply = f"[ERROR] {type(e).__name__}: {e}"
    now = datetime.now(PACIFIC)
    summary = (reply or "")[:300]
    # Phase 2A.29.2 — silent set expanded. NO_ACTION is the model's
    # explicit "nothing to report" exit; plumbing failures (critic
    # scrap, claude_code_consult error, [ERROR] exceptions, no-op
    # signals) are noise that's already logged. Don't ping Alex with
    # "the scheduler tried something the critic didn't like" — he can't
    # act on it and we already have the full record in critic_rejections.jsonl.
    silent_reason = ""
    if "NO_ACTION" in (reply or "").upper():
        silent = True
        silent_reason = "NO_ACTION"
    elif _is_silent_plumbing_reply(reply):
        silent = True
        silent_reason = "plumbing-failure"
        _LOG(f"[TASKS] silencing plumbing-failure reply for "
             f"{task['name']!r}: {summary[:140]}")
    else:
        silent = False

    # Update persistent state
    tasks = _load_tasks()
    for t in tasks:
        if t["id"] == task["id"]:
            t["last_run"] = now.isoformat()
            # one-shot tasks auto-disable after running
            if t["trigger"].get("type") == "once":
                t["enabled"] = False
                t["next_run"] = (now + timedelta(days=365*10)).isoformat()
            else:
                t["next_run"] = _compute_next_run(t["trigger"], now, now.isoformat())
            t.setdefault("history", []).append({
                "ts": now.isoformat(timespec="seconds"),
                "forced": forced,
                "silent": silent,
                "silent_reason": silent_reason,
                "summary": summary,
            })
            t["history"] = t["history"][-_HISTORY_KEEP:]
            # Phase 2026-05-17 — append structured outcome to task_outcomes.jsonl
            # for the nightly self-improvement loop to read.
            try:
                import json as _json_to
                _to_path = os.path.join(DATA_DIR, "task_outcomes.jsonl")
                _to_entry = {
                    "ts": now.isoformat(timespec="seconds"),
                    "task_name": task.get("name", ""),
                    "task_id": task.get("id", ""),
                    "success": not silent or silent_reason == "NO_ACTION",
                    "silent": silent,
                    "silent_reason": silent_reason,
                    "summary_chars": len(summary),
                    "error": summary if "[ERROR]" in summary else None,
                }
                with open(_to_path, "a", encoding="utf-8") as _f:
                    _f.write(_json_to.dumps(_to_entry, ensure_ascii=False) + "\n")
            except Exception as _toe:
                _LOG(f"[TASKS] task_outcomes.jsonl write failed (non-fatal): {_toe}")
            break
    _save_tasks(tasks)

    # Phase 2A.45 — Hard-allowlist of tasks that NEVER surface their reply
    # to Telegram. These are pure background self-improvement loops —
    # daily_reflection updates preferences + logs lessons via tool calls
    # (those happen during _AGENT_FN above); the narrative output is
    # internal-only and was creating noise like the 2026-05-12 23:12 incident
    # where a 6-minute Lite 3.1 503 storm delayed a daily_reflection from
    # 23:06 → 23:12, dumping a verbose narrative right after Alex sent
    # "1lb chicken and 1lb veggies" at 23:09. To the operator's eye it
    # looked like Iron Mind responded to the meal log with the wrong content.
    # The tasks still run; their summary still lands in history; rule
    # proposals can be surfaced via a future /pending_rules tool or the
    # morning brief. Don't ping at 11:12 PM.
    _BACKGROUND_SILENT_TASKS = {
        "daily_reflection",
        "memory_gardener",
        "l10_system_audit",
        "decision_review",
        "prediction_grading_sweep",
    }
    if (not silent) and task.get("name") in _BACKGROUND_SILENT_TASKS:
        silent = True
        silent_reason = silent_reason or "background-task-allowlist"

    # Phase 2A.45 — Defensive operator-active check at tg_send time.
    # The scheduler's pre-fire gate (is_operator_turn_active_global) only
    # catches the case where the operator is active WHEN THE TASK FIRES.
    # If the task fires at 23:06:36 and the operator becomes active at
    # 23:09 mid-execution, the gate misses it and the verbose task reply
    # lands on top of the operator's incoming message. Re-check here and
    # if operator turn went active during execution, suppress the dispatch.
    # Task output is preserved in history so a future "what did the
    # reflection say?" query can surface it.
    if not silent:
        try:
            import iron_mind_v6 as V6
            if V6.is_operator_turn_active_global():
                silent = True
                silent_reason = silent_reason or "operator-active-mid-task"
                _LOG(f"[TASKS] suppressing tg_send for {task['name']!r} — "
                     f"operator turn became active during task execution")
        except Exception:
            pass

    # Surface non-silent results to the user
    if (not silent) and reply and reply.strip() and _TG_SEND:
        try:
            tag = "TASK"
            _TG_SEND(f"[Task: {task['name']}]\n{reply}", tag=tag)
        except Exception:
            pass
    return {"ok": True, "id": task["id"], "silent": silent, "reply": reply,
            "summary": f"task {task['id']} ran ({'silent' if silent else 'reported'})"}


def reap_stale_approval_locks():
    """Sweeps pending_approvals table to release stale locks and reconcile manual deletions."""
    try:
        import iron_mind_supabase as supa
        import iron_mind_commands as CMDS
        import datetime
        
        # 1. Fetch all active rows (status='pending' or status='sending' or status='send_failed')
        res = supa.supa_get("pending_approvals", filter="status=in.(pending,sending,send_failed)")
        if not res.get("ok"):
            return
            
        rows = res.get("rows", [])
        if not rows:
            return
            
        now = datetime.datetime.now(datetime.timezone.utc)
        for r in rows:
            row_id = r["id"]
            status = r["status"]
            locked_at_str = r.get("locked_at")
            brand = r["brand"]
            doc_number = r["doc_number"]
            recipient_to = r["recipient_to"]
            draft_id = r["outlook_draft_id"]
            
            account_label = "vector" if brand.lower() in ("vector", "vec") else "bmg"
            
            # STALE LOCK REAPING (for 'sending' status)
            if status == "sending" and locked_at_str:
                try:
                    # Parse locked_at
                    locked_at = datetime.datetime.fromisoformat(locked_at_str.replace("Z", "+00:00"))
                    # 5-minute lease threshold check
                    if (now - locked_at).total_seconds() > 300:
                        # Grace window check: only declare orphaned if older than 2 minutes to prevent Exchange lag
                        is_exchange_safe = (now - locked_at).total_seconds() > 120
                        
                        _LOG(f"[REAPER] Stale lock detected on Action #{row_id} ({doc_number}) locked at {locked_at_str}. Reconciling...")
                        
                        # Reconciliation-first lookup
                        draft_obj, draft_status = CMDS._get_active_draft_with_self_healing(
                            account_label, doc_number, draft_id, recipient_to
                        )
                        
                        if draft_status == "sent":
                            supa.supa_patch(
                                "pending_approvals",
                                filter=f"id=eq.{row_id}",
                                updates={"status": "sent", "lock_lease_id": None},
                                authorize=True
                            )
                            _LOG(f"[REAPER] Stale Action #{row_id} reconciled to 'sent' (draft was already sent).")
                        elif draft_status == "orphaned" and is_exchange_safe:
                            supa.supa_patch(
                                "pending_approvals",
                                filter=f"id=eq.{row_id}",
                                updates={"status": "orphaned", "lock_lease_id": None},
                                authorize=True
                            )
                            _LOG(f"[REAPER] Stale Action #{row_id} reconciled to 'orphaned' (draft deleted).")
                        elif draft_status == "draft":
                            # Draft exists! Revert status back to pending safely.
                            # If database unique index violation occurs (due to a newer active staging row),
                            # catch the error and route this old stale row to 'orphaned'
                            res_revert = supa.supa_patch(
                                "pending_approvals",
                                filter=f"id=eq.{row_id}",
                                updates={"status": "pending", "lock_lease_id": None},
                                authorize=True
                            )
                            if not res_revert.get("ok"):
                                err = str(res_revert.get("error", ""))
                                if "23505" in err or "unique constraint" in err.lower():
                                    # Unique index collision! Cleanly mark as orphaned
                                    supa.supa_patch(
                                        "pending_approvals",
                                        filter=f"id=eq.{row_id}",
                                        updates={"status": "orphaned", "lock_lease_id": None},
                                        authorize=True
                                    )
                                    _LOG(f"[REAPER] Unique index collision on revert. Stale Action #{row_id} marked as 'orphaned'.")
                                else:
                                    _LOG(f"[REAPER] Revert failed for Action #{row_id}: {err}")
                            else:
                                _LOG(f"[REAPER] Stale Action #{row_id} reverted successfully to 'pending'.")
                except Exception as ex:
                    _LOG(f"[REAPER] Error processing stale Action #{row_id}: {ex}")
                    
            # PENDING COCKPIT CLEANUP (for 'pending' or 'send_failed' status)
            elif status in ("pending", "send_failed"):
                try:
                    # If draft is missing (manually deleted) and confirmed not sent, mark as orphaned
                    # Only do this if draft is truly gone (returns orphaned from lookup)
                    draft_obj, draft_status = CMDS._get_active_draft_with_self_healing(
                        account_label, doc_number, draft_id, recipient_to
                    )
                    if draft_status == "sent":
                        supa.supa_patch(
                            "pending_approvals",
                            filter=f"id=eq.{row_id}",
                            updates={"status": "sent", "lock_lease_id": None},
                            authorize=True
                        )
                        _LOG(f"[REAPER] Pending Action #{row_id} reconciled to 'sent'.")
                    elif draft_status == "orphaned":
                        supa.supa_patch(
                            "pending_approvals",
                            filter=f"id=eq.{row_id}",
                            updates={"status": "orphaned", "lock_lease_id": None},
                            authorize=True
                        )
                        _LOG(f"[REAPER] Pending Action #{row_id} reconciled to 'orphaned' (draft deleted).")
                except Exception as ex:
                    pass
    except Exception as e:
        _LOG(f"[REAPER] Lock reaper sweep failed: {e}")


# ════════════════════════════════════════════════════════════════
# DIRECT JOBS — deterministic Python jobs run on the scheduler thread
# WITHOUT an LLM round-trip. For pure code work (e.g. calendar->DB
# sync) an LLM call is wasteful and flaky; run the function directly,
# throttled by a stamp file. $0, no model, never noisy unless it fails.
# ════════════════════════════════════════════════════════════════

def _direct_job_due(stamp_name: str, every_minutes: int, now: datetime) -> bool:
    """True if `stamp_name` hasn't run within `every_minutes`. Updates stamp."""
    path = os.path.join(DATA_DIR, stamp_name)
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                last = datetime.fromisoformat((f.read() or "").strip())
            if last.tzinfo is None:
                last = last.replace(tzinfo=now.tzinfo)
            if (now - last).total_seconds() < every_minutes * 60:
                return False
    except Exception:
        pass  # unreadable stamp -> treat as due
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(now.isoformat())
    except Exception:
        pass
    return True


def _run_direct_jobs(now: datetime):
    """Deterministic, code-only periodic jobs. Runs every scheduler pass
    but each job self-throttles via its stamp. Failures are logged, and
    only alert the operator when materially wrong (errors > 0)."""
    # Calendar -> installations sync: keep the crew app's job list current
    # so installers always see the jobs they're on (the Outlook calendar is
    # the source of truth; this materializes job events into `installations`).
    # Rolling window, idempotent. Every 3 hours.
    if _direct_job_due("job_calendar_sync.stamp", 180, now):
        try:
            import iron_mind_calendar_sync as _cs
            out = _cs.sync(days_back=3, days_ahead=21)
            created = out.get("created") or []
            errors = out.get("errors") or []
            if out.get("ok"):
                _LOG(f"[DIRECT] calendar_sync: created {len(created)}, "
                     f"skipped {out.get('skipped_count')}, errors {len(errors)}")
                # Only ping the operator if jobs were materially added or it failed.
                if errors and _TG_SEND:
                    try:
                        _TG_SEND(f"[Calendar sync] {len(errors)} job(s) failed to "
                                 f"import from the Vector calendar. Check the logs.",
                                 tag="SYNC")
                    except Exception:
                        pass
            else:
                _LOG(f"[DIRECT] calendar_sync FAILED: {out.get('error')}")
        except Exception as e:
            _LOG(f"[DIRECT] calendar_sync exception: {type(e).__name__}: {e}")

    # SPAM-CALL LEARNER (2026-07-01, code-only, no LLM): auto-block repeat
    # robodialers on the Vector/BMG lines. A number that keeps hitting the
    # press-1 gate and never connects or leaves a voicemail is a machine.
    # Cheap read over call_screen_log; every auto-block is reversible. Every 12h.
    if _direct_job_due("spam_filter_learn.stamp", 720, now):
        try:
            import iron_mind_spam_filter as _SF
            r = _SF.spam_filter_learn()
            n = r.get("count", 0)
            if n:
                _LOG(f"[DIRECT] spam_filter_learn: auto-blocked {n} "
                     f"robodialer(s): {', '.join(r.get('auto_blocked', []))}")
        except Exception as e:
            _LOG(f"[DIRECT] spam_filter_learn exception: {type(e).__name__}: {e}")

    # MONTHLY RESTORE DRILL (2026-06-12, code-only): on the 1st of each month
    # (first scheduler pass after 05:00), decrypt the newest offsite .enc IN
    # MEMORY and verify the tarball + critical members. A backup that has
    # never been decrypted is a hope, not a backup -- and a FAILED drill is a
    # PAGE, not a log line: it means the disaster plan is broken TODAY.
    _rd_stamp_path = os.path.join(DATA_DIR, "restore_drill.stamp")
    try:
        _rd_last_month = open(_rd_stamp_path, encoding="utf-8").read().strip()[:7]
    except Exception:
        _rd_last_month = ""
    if now.day == 1 and now.hour >= 5 and _rd_last_month != now.strftime("%Y-%m"):
        try:
            open(_rd_stamp_path, "w", encoding="utf-8").write(now.isoformat())
        except Exception:
            pass

        def _restore_drill():
            try:
                import backup_state as _BK
                r = _BK.run_restore_drill()
                if r.get("ok"):
                    _LOG(f"[DIRECT] restore_drill OK: {r['file']} -- {r['members']} members")
                    if _TG_SEND:
                        _TG_SEND(f"[drill] Monthly restore drill PASSED: {r['file']} "
                                 f"decrypts clean, {r['members']} files, trader state present.")
                else:
                    _LOG(f"[DIRECT] restore_drill FAILED: {r.get('error')}")
                    if _TG_SEND:
                        _TG_SEND(f"[drill] RESTORE DRILL FAILED -- the offsite backup did NOT "
                                 f"restore: {r.get('error')}. The disaster plan is broken until "
                                 "this is fixed; I'm dispatching a self-fix.")
                    try:
                        import iron_mind_claude as _CL
                        _CL.self_fix("Monthly restore drill FAILED: the newest offsite backup "
                                      f".enc did not decrypt/verify ({r.get('error')}). Diagnose "
                                      "backup_state.py offsite pipeline and the OneDrive dir; "
                                      "fix so the next nightly backup restores clean.")
                    except Exception:
                        pass
            except Exception as e:
                _LOG(f"[DIRECT] restore_drill exception: {type(e).__name__}: {e}")
        threading.Thread(target=_restore_drill, daemon=True,
                          name="restore_drill").start()

    # FILING WATCHER (2026-06-12, code-only, no LLM): event-driven freshness
    # for every name Alex's money touches. Daily ~03:00+ (BEFORE the 4 AM
    # prewarm so regrades land in the warm cache): check the SEC submissions
    # feed for new 10-K/10-Q/20-F/40-F on held + sandbox names; on a new
    # filing, the facts cache is busted, the name is regraded on the NEW
    # numbers immediately, and Alex is told -- loudly if the grade BAND moved.
    _fw_stamp_path = os.path.join(DATA_DIR, "filing_watcher.stamp")
    try:
        _fw_last_day = open(_fw_stamp_path, encoding="utf-8").read().strip()[:10]
    except Exception:
        _fw_last_day = ""
    if now.hour >= 3 and _fw_last_day != now.strftime("%Y-%m-%d"):
        try:
            open(_fw_stamp_path, "w", encoding="utf-8").write(now.isoformat())
        except Exception:
            pass

        def _filing_watch():
            try:
                import iron_mind_sec as _SEC
                import iron_mind_compounder as _CP
                held = set()
                for fname, key in (("portfolio.json", "positions"),
                                     ("agentic_sleeve.json", "positions")):
                    try:
                        d = json.load(open(os.path.join(DATA_DIR, fname), encoding="utf-8"))
                        held |= {str(x.get("ticker", "")).upper()
                                  for x in d.get(key, []) if x.get("ticker")}
                    except Exception:
                        pass
                held -= {"", "BTC", "IBIT"}
                r = _SEC.check_new_fundamental_filings(sorted(held))
                _LOG(f"[DIRECT] filing_watcher: checked={r['checked']} "
                     f"new={len(r['new_filings'])} errors={r['errors']}")

                def _last_known_grade(tk):
                    base = os.path.join(DATA_DIR, "cache", "compounder_scores")
                    for back in range(0, 8):
                        day = (now - timedelta(days=back)).strftime("%Y-%m-%d")
                        try:
                            with open(os.path.join(base, day, f"{tk}.json"),
                                      encoding="utf-8") as f:
                                return json.load(f).get("grade")
                        except Exception:
                            continue
                    return None

                for nf in r["new_filings"]:
                    tk = nf["ticker"]
                    old_grade = _last_known_grade(tk)
                    try:
                        fresh = _CP.compounder_score(tk, use_cache=False)
                    except Exception as e:
                        _LOG(f"[DIRECT] filing_watcher regrade {tk} failed: {e}")
                        continue
                    new_grade = (fresh or {}).get("grade")
                    comp = (fresh or {}).get("composite")
                    line = (f"New {nf['form']} filed {nf['filed']} for {tk} (HELD): "
                            f"regraded on the new numbers -> {new_grade} "
                            f"({comp}){f', was {old_grade}' if old_grade else ''}.")
                    if _TG_SEND and old_grade and new_grade and new_grade != old_grade:
                        _TG_SEND(f"[filing] GRADE BAND MOVED -- {line} "
                                 "Want the full read? Just ask.")
                    elif _TG_SEND:
                        _TG_SEND(f"[filing] {line}")
                    _LOG(f"[DIRECT] filing_watcher: {line}")
            except Exception as e:
                _LOG(f"[DIRECT] filing_watcher exception: {type(e).__name__}: {e}")
        threading.Thread(target=_filing_watch, daemon=True,
                          name="filing_watcher").start()

    # Compounder board PRE-WARM (wealth, code-only, no LLM). Grades the
    # universe + every HELD name into the per-(ticker,day) score cache before
    # the operator can ask -- an on-demand board is then cache-warm (seconds)
    # instead of a cold 282-name scan, which can never fit inside a chat turn
    # (2026-06-09 21:47 the turn deadline killed exactly that). Fires on the
    # first scheduler pass after 04:00 PT each CALENDAR DAY (date-anchored,
    # 2026-06-11 -- the old 20h age throttle drifted the run later every day:
    # a 5:52 PM run meant the next 4 AM pass wasn't 'due' yet); runs on its
    # OWN thread so a long scan never blocks the 30s scheduler cadence.
    _bp_stamp_path = os.path.join(DATA_DIR, "board_prewarm.stamp")
    _bp_today = now.strftime("%Y-%m-%d")

    def _bp_read():
        try:
            return json.loads(open(_bp_stamp_path, encoding="utf-8").read())
        except Exception:
            return {}

    def _bp_write(status):
        try:
            with open(_bp_stamp_path, "w", encoding="utf-8") as _f:
                json.dump({"date": _bp_today, "status": status,
                           "ts": now.isoformat()}, _f)
        except Exception:
            pass

    _bp = _bp_read()
    _bp_complete_today = (_bp.get("date") == _bp_today and _bp.get("status") == "complete")
    # Throttle: a 'claim' (in-progress) or 'degraded' (Finviz 429) attempt in
    # the last 30 min blocks a retry, so a degraded run doesn't tight-loop --
    # but it DOES retry after 30 min, so the board self-warms the moment Finviz
    # recovers rather than waiting for tomorrow's 4 AM (2026-06-12: a degraded
    # run used to stamp the whole day 'done' and never retry).
    _bp_recent = False
    try:
        if _bp.get("ts"):
            _bp_recent = (now - datetime.fromisoformat(_bp["ts"])).total_seconds() < 1800
    except Exception:
        pass
    if now.hour >= 4 and not _bp_complete_today and not _bp_recent:
        _bp_write("claim")   # claim the slot (prevents concurrent + 30-min throttle)
        def _board_prewarm():
            try:
                import iron_mind_compounder as _CP
                # LOOP-UNTIL-WARM (2026-06-12): one 2400s pass left the board
                # cold every day -- only ~33/265 names reached cache-complete,
                # so every in-chat pass redid the rest from scratch and died
                # at its deadline ("27 of 265 scored"). Completed names are
                # instant disk-cache hits, so each successive pass spends its
                # whole budget on the stragglers. Stop on full coverage or
                # when completions stop growing (rate-limit wall).
                def _done_today():
                    d = os.path.join(DATA_DIR, "cache", "compounder_scores",
                                      _bp_today)
                    try:
                        return len([f for f in os.listdir(d) if f.endswith(".json")])
                    except Exception:
                        return 0
                prev_done = -1
                r = {}
                for _pass in range(1, 7):
                    r = _CP.compounder_rank(top_n=30, deadline_sec=2400)
                    done = _done_today()
                    _LOG(f"[DIRECT] board_prewarm pass {_pass}: "
                         f"scored={r.get('scored_count', '?')}/{r.get('universe_size', '?')} "
                         f"cached={done} partial={r.get('partial')} "
                         f"elapsed={r.get('elapsed_sec', '?')}s")
                    # Stop ONLY when coverage stops growing (every cacheable name
                    # is warm, or a rate-limit wall). 2026-06-12 FIX: the old
                    # exit `if not partial` quit after ONE pass -- partial only
                    # means the DEADLINE wasn't hit, NOT that coverage is done;
                    # so the loop never looped and the board stayed cold.
                    if done <= prev_done:
                        _LOG(f"[DIRECT] board_prewarm: coverage plateau at {done} "
                             "cached -- board is as warm as it gets today")
                        break
                    prev_done = done
                held = set()
                for fname, key in (("portfolio.json", "positions"),
                                     ("agentic_sleeve.json", "positions")):
                    try:
                        d = json.load(open(os.path.join(DATA_DIR, fname), encoding="utf-8"))
                        held |= {str(x.get("ticker", "")).upper()
                                  for x in d.get(key, []) if x.get("ticker")}
                    except Exception:
                        pass
                held -= {"", "BTC", "IBIT"}   # no XBRL surface for crypto wrappers
                for tk in sorted(held):
                    try:
                        _CP.compounder_score(tk)   # cache-warms; instant if already graded
                    except Exception:
                        pass
                _LOG(f"[DIRECT] board_prewarm holdings: {len(held)} graded into day cache")
                # Mark the day COMPLETE only if the universe was intact. A
                # degraded run (Finviz 429 -> ADRs-only) must NOT claim the day
                # -- leave a 'degraded' stamp so the 30-min throttle retries and
                # the board self-warms when Finviz recovers (2026-06-12).
                if r.get("universe_degraded"):
                    _bp_write("degraded")
                    _LOG("[DIRECT] board_prewarm: universe DEGRADED (Finviz 429) -- "
                         "NOT marking day complete; will retry in ~30 min")
                else:
                    _bp_write("complete")
            except Exception as e:
                _LOG(f"[DIRECT] board_prewarm exception: {type(e).__name__}: {e}")
                _bp_write("degraded")   # an exception is not a completed warm
        threading.Thread(target=_board_prewarm, daemon=True,
                          name="board_prewarm").start()


def _scheduler_loop_once():
    """One pass of the scheduler. Public-ish for testability.

    Phase 2A.29.6 — defers task firing when the operator is in an
    active turn. The 2026-05-11 23:50 audit was interrupted by
    market_scan_cycle firing mid-stream, which ate LLM call budget on
    a doomed Opus call (which then crashed on WinError 206). Background
    work backs off while operator is talking — tasks fire on the NEXT
    cycle after the conversation closes."""
    # Run the background lock reaper sweep every pass (every 30s)
    reap_stale_approval_locks()
    # Run deterministic code-only jobs (self-throttled). These do NOT
    # consume an LLM call and run regardless of operator activity since
    # they're cheap and non-disruptive.
    try:
        _run_direct_jobs(datetime.now(PACIFIC))
    except Exception as _dje:
        _LOG(f"[DIRECT] job runner error: {_dje}")
    # Operator-turn check: if operator is mid-conversation, skip this
    # entire scheduler pass. Tasks will re-evaluate in 30s.
    try:
        import iron_mind_v6 as V6
        if V6.is_operator_turn_active_global():
            _LOG("[TASKS] scheduler pass deferred — operator turn active")
            return
    except Exception:
        pass  # If we can't check, fall through (safe default)

    now = datetime.now(PACIFIC)
    tasks = _load_tasks()
    for t in tasks:
      try:  # per-task guard: one bad task never kills the scheduler pass
        if not t.get("enabled"): continue
        nr = t.get("next_run")
        if not nr: continue
        try:
            due_at = datetime.fromisoformat(nr)
            # Normalize naive timestamps to UTC so comparison with
            # tz-aware now = datetime.now(PACIFIC) never throws TypeError.
            if due_at.tzinfo is None:
                from datetime import timezone as _tz
                due_at = due_at.replace(tzinfo=_tz.utc)
        except Exception:
            continue
        if due_at <= now:
            # Double-check operator status per-task in case the operator
            # started talking DURING this scheduler pass (the loop can
            # take several seconds when many tasks are due).
            try:
                import iron_mind_v6 as V6
                if V6.is_operator_turn_active_global():
                    _LOG(f"[TASKS] deferring {t['name']!r} — operator "
                         f"started talking mid-pass")
                    break
            except Exception:
                pass
            _rflag = os.path.join(DATA_DIR, f"task_running_{t['id']}.tmp")
            if os.path.exists(_rflag):
                # Stale-flag reaper (2026-06-14): a process killed mid-run (pm2
                # restart / crash) leaves this flag on disk, which would otherwise
                # skip the task FOREVER -> a sentinel could go permanently dark and
                # never page. The longest legit run is the background max-effort
                # wall (~40 min: 2x1200s in _task_agent), so a flag older than 50
                # min is a leak from a dead process. Reap it and run, never skip
                # forever. (Mirrors reap_stale_approval_locks / the MCP port reap.)
                try:
                    _age = time.time() - os.path.getmtime(_rflag)
                except Exception:
                    _age = 0.0
                if _age > 3000:
                    _LOG(f"[TASKS] reaping STALE run-flag for {t['name']!r} "
                         f"({_age/60:.0f}min old -- prior run was killed mid-flight); "
                         "re-running so the task can't stay dark")
                    try:
                        os.remove(_rflag)
                    except Exception:
                        pass
                else:
                    _LOG(f"[TASKS] skipping {t['name']!r} -- already running (flag exists)")
                    continue
            try:
                open(_rflag, 'w', encoding='utf-8').write(str(os.getpid()))
                _LOG(f"[TASKS] firing {t['id']} {t['name']!r} (due {nr})")
                _execute_task(t)
            except Exception as e:
                _LOG(f"[TASKS] error running {t['id']}: {e}")
            finally:
                try:
                    os.remove(_rflag)
                except Exception:
                    pass
      except Exception as _te:
        _LOG(f"[TASKS] per-task error ({t.get('id','?')} {t.get('name','?')}): {_te}")


def scheduler_loop():
    """Background thread entry. Wakes every 30s, fires due tasks."""
    _LOG("[TASKS] scheduler started")
    # Warmup so we don't fire mid-boot
    time.sleep(20)
    while True:
        try:
            _scheduler_loop_once()
        except Exception as e:
            _LOG(f"[TASKS] scheduler error: {e}")
        time.sleep(30)

# ════════════════════════════════════════════════════════════════
# REGISTRY — exported to iron_mind_tools.py
# ════════════════════════════════════════════════════════════════

TASK_TOOL_IMPLS = {
    "create_task": create_task,
    "list_tasks": list_tasks,
    "update_task": update_task,
    "cancel_task": cancel_task,
    "run_task_now": run_task_now,
}

TASK_TOOL_SCHEMAS = [
    {"name": "create_task", "description": "Create a recurring or one-shot scheduled task. The agent receives `prompt` when the trigger fires and is expected to do the work autonomously, ending with NO_ACTION (silent) or a short summary. Trigger forms: {type:'interval', minutes:60}, {type:'daily', at:'09:00'}, {type:'weekly', day:'monday', at:'09:00'}, {type:'once', at:'2026-05-08T17:00:00-07:00'}. Times are Pacific.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Short task label."},
         "prompt": {"type": "string", "description": "The instruction the agent will receive when the task fires."},
         "trigger": {"type": "object", "description": "Trigger spec. type one of: interval, daily, weekly, once."},
     }, "required": ["name", "prompt", "trigger"]}},

    {"name": "list_tasks", "description": "List scheduled tasks with their next run time and recent history.",
     "parameters": {"type": "object", "properties": {
         "enabled_only": {"type": "boolean", "description": "If true, omit disabled tasks."},
     }, "required": []}},

    {"name": "update_task", "description": "Modify an existing task. Pass only the fields you want to change.",
     "parameters": {"type": "object", "properties": {
         "id": {"type": "string"},
         "name": {"type": "string"},
         "prompt": {"type": "string"},
         "trigger": {"type": "object"},
         "enabled": {"type": "boolean"},
     }, "required": ["id"]}},

    {"name": "cancel_task", "description": "Permanently remove a task by id.",
     "parameters": {"type": "object", "properties": {
         "id": {"type": "string"},
     }, "required": ["id"]}},

    {"name": "run_task_now", "description": "Force a task to run immediately, ignoring its schedule. Useful for testing a task definition.",
     "parameters": {"type": "object", "properties": {
         "id": {"type": "string"},
     }, "required": ["id"]}},
]


if __name__ == "__main__":
    # Self-test trigger math
    now = datetime(2026, 5, 7, 19, 30, tzinfo=PACIFIC)
    print("interval/60 ->", _compute_next_run({"type": "interval", "minutes": 60}, now))
    print("daily 09:00 ->", _compute_next_run({"type": "daily", "at": "09:00"}, now))
    print("weekly mon 09:00 ->", _compute_next_run({"type": "weekly", "day": "monday", "at": "09:00"}, now))
    print("once 2026-05-08 ->", _compute_next_run({"type": "once", "at": "2026-05-08T08:00:00-07:00"}, now))
    print("Tools:", len(TASK_TOOL_IMPLS), "Schemas:", len(TASK_TOOL_SCHEMAS))
    assert len(TASK_TOOL_IMPLS) == len(TASK_TOOL_SCHEMAS)
