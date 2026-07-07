"""
iron_mind_dispatch_broker.py -- Step 18 (2026-05-25)

Frictionless AFK dispatch: bridges error detection -> Alex approval -> Cowork execution.
Alex stays the authorizer. This layer makes his authorization fast, not automatic.

Data files:
  data/pending_dispatch.json    -- error surface awaiting YES/NO (expires 24h)
  data/cowork_active_task.json  -- in-flight Cowork task (for ABORT tracking)
  data/cowork_abort_flag.json   -- abort signal written here, Cowork polls this
  data/cowork_last_fix.json     -- most recent completed fix (for UNDO)

Flow:
  1. Error detected -> store_pending_dispatch() -> surface message (YES/NO/DETAILS)
  2. Alex replies -> interpret_affirmation() -> YES/NO/DETAILS/ABORT/UNDO/None
  3. YES -> build_cowork_brief() -> request_cowork_task() -> store_active_task()
  4. ABORT -> signal_abort() -> Cowork halts + reverts at next checkpoint
  5. UNDO -> build_undo_brief() -> new request_cowork_task() for rollback

Scope limits (18.6 -- hardcoded, even YES cannot override):
  - No .env, credentials, doctrine files
  - No Vercel deploy
  - No outbound comms (Step 15 gate still applies)
  - 30-minute execution max before re-approval
  - Scope expansion mid-fix requires new approval ask
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo as _ZI
except ImportError:
    from backports.zoneinfo import ZoneInfo as _ZI

_PACIFIC = _ZI("America/Los_Angeles")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

PENDING_DISPATCH_FILE  = os.path.join(DATA_DIR, "pending_dispatch.json")
ACTIVE_TASK_FILE       = os.path.join(DATA_DIR, "cowork_active_task.json")
ABORT_FLAG_FILE        = os.path.join(DATA_DIR, "cowork_abort_flag.json")
# Step 22D: these four constants are intentionally module-level and are
# referenced by name in every read/write function. Tests can isolate
# state by monkeypatching the relevant constant to a tempfile path,
# e.g. iron_mind_dispatch_broker.PENDING_DISPATCH_FILE = "/tmp/xxx.json".
# Python's globals lookup at function-call time picks up the patched
# value. This is what closes the F4 test-pollution finding.
TOOL_ANOMALIES_FILE    = os.path.join(DATA_DIR, "tool_anomalies.jsonl")
COWORK_ERRORS_FILE     = os.path.join(DATA_DIR, "cowork_errors.jsonl")

_PENDING_EXPIRY_HOURS   = 24
_MAX_EXECUTION_MINUTES  = 30

# Step 22C: two stricter windows for the interpreter call path.
#   _AUTO_EXPIRE_MINUTES — get_pending_dispatch returns None and clears
#     the file once a pending is older than this. Belt-and-suspenders
#     with _PENDING_EXPIRY_HOURS, defends against stale state surviving
#     restarts (e.g. test-seeded records like the 2026-05-25 weekly_brief
#     stale dispatch).
#   _INTERPRETER_RECENCY_MINUTES — the call-site gate
#     should_interpreter_run() refuses to act on a pending older than
#     this even if it still exists. Lets a brand-new error get an
#     approval reply while preventing a slightly-older pending from
#     hijacking unrelated chat.
_AUTO_EXPIRE_MINUTES           = 30
_INTERPRETER_RECENCY_MINUTES   = 10


# ============================================================
# SCOPE LIMITS (18.6) -- hardcoded, YES cannot override these
# ============================================================

_BLOCKED_FILE_PATTERNS = (
    ".env",
    "self_rules.json",
    "preferences.json",
    "living_profile.json",
    "doctrine",
    "credential",
    "token.json",
)

_BLOCKED_TASK_TYPES = frozenset({
    "vercel_deploy",
    "send_email",
    "send_sms",
    "calendar_create",
    "calendar_update",
})


def check_scope_limits(proposed_files: list, task_type: str = "code_fix") -> tuple:
    """
    Returns (allowed: bool, reason: str).
    Even with YES from Alex, these files/task types require explicit per-action approval.
    """
    if task_type in _BLOCKED_TASK_TYPES:
        return False, f"task_type '{task_type}' requires explicit per-action approval (18.6)"
    for f in proposed_files:
        fname = os.path.basename(str(f)).lower()
        for pattern in _BLOCKED_FILE_PATTERNS:
            if pattern in fname:
                return False, f"'{fname}' is protected (credentials/doctrine -- 18.6)"
    return True, "ok"


# ============================================================
# AFFIRMATION INTERPRETER (18.2)
# ============================================================

_YES_PHRASES = frozenset({
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "affirm", "affirmative",
    "do it", "doit", "go", "go ahead", "fix it", "fix", "approve", "approved",
    "ship it", "ship", "run it", "do that", "lets go", "let's go", "proceed",
    "confirmed", "confirm", "roger", "aye", "gogo", "y", "dispatch",
    "send it", "do this", "dispatch cowork", "dispatch diagnostic",
})

_NO_PHRASES = frozenset({
    "no", "nope", "nah", "skip", "cancel", "pass", "stop", "dont do it",
    "don't do it", "negative", "negatory", "nevermind", "never mind",
    "hold off", "not now", "not yet", "discard", "drop it", "ignore", "n",
})

_ABORT_PHRASES = frozenset({
    "abort", "stop now", "halt", "kill it", "kill", "abort abort",
    "emergency stop", "stop everything",
})

_UNDO_PHRASES = frozenset({
    "undo", "undo that", "undo last", "undo last fix", "reverse", "reverse last fix",
    "roll back", "rollback", "revert", "revert last", "undo last change",
})

_DETAILS_PHRASES = frozenset({
    "details", "detail", "full trace", "full diagnostic", "show me",
    "tell me more", "more info", "full report", "d", "why", "what happened",
    "explain", "show trace", "show error",
})

# Phrases too ambiguous to act on without clarification
_AMBIGUOUS_PHRASES = frozenset({
    "maybe", "perhaps", "i think so", "possibly", "later", "not sure",
    "we'll see", "hmm", "idk", "dunno", "let me think", "check", "ok maybe",
    "probably", "possibly yes",
})

# Step 22D: union of every phrase the interpreter could possibly classify
# as something. Used by should_interpreter_run to decide whether to even
# bother running the interpreter. If a cleaned user message is not in this
# set (and is not a special "abort *" prefix or "*roll back*" substring),
# the broker bypasses entirely and the message goes to the agent loop.
_ALL_INTERPRETER_PHRASES = frozenset(
    _YES_PHRASES | _NO_PHRASES | _DETAILS_PHRASES |
    _ABORT_PHRASES | _UNDO_PHRASES | _AMBIGUOUS_PHRASES
)


def interpret_affirmation(text: str) -> object:
    """
    Classify user message relative to a pending Cowork dispatch.

    Returns one of:
      "YES"     -- explicit authorization to dispatch
      "NO"      -- explicit rejection/skip
      "DETAILS" -- wants full diagnostic
      "ABORT"   -- stop an in-flight task and revert
      "UNDO"    -- roll back the last completed fix
      None      -- ambiguous OR unrelated (fall through to normal agent loop)

    The interpreter is intentionally conservative: ambiguous messages return
    None so the normal agent loop handles them. Only clear affirmations map
    to dispatch actions.
    """
    if not text or not text.strip():
        return None
    raw = text.strip().lower()
    # Strip trailing punctuation for matching
    clean = raw.rstrip("!.?,").strip()

    # UNDO takes priority over ABORT (both may contain "roll back")
    if clean in _UNDO_PHRASES:
        return "UNDO"
    if any(p in clean for p in ("undo last", "roll back", "rollback", "revert last")):
        return "UNDO"

    # ABORT
    if clean in _ABORT_PHRASES:
        return "ABORT"
    if clean.startswith("abort") or clean == "stop now":
        return "ABORT"

    # DETAILS
    if clean in _DETAILS_PHRASES:
        return "DETAILS"

    # YES (exact match)
    if clean in _YES_PHRASES:
        return "YES"

    # NO (exact match)
    if clean in _NO_PHRASES:
        return "NO"

    # Ambiguous -- don't dispatch, ask for clarification
    if clean in _AMBIGUOUS_PHRASES:
        return None

    # Anything else: not related to dispatch (fall through to normal agent)
    return None


# ============================================================
# FIX PROPOSER (18.1)
# Data-driven: maps real error patterns to concrete fixes.
# Returns None if not in map -> surface says "diagnose needed".
# NEVER fabricates a fix not derivable from actual error context.
# ============================================================

# (component_substring, error_key_substring) -> (one_line_fix, affected_files, smoke_test)
_FIX_MAP = {
    # Tool sanity halts on get_portfolio
    ("get_portfolio", "portfolio data zeroed"): (
        "Run price_monitor to refresh portfolio.json prices from Finviz.",
        ["data/portfolio.json"],
        "get_portfolio returns known_market_value > 0 with fresh last_price_update",
    ),
    ("get_portfolio", "market_values are none"): (
        "Run price_monitor to refresh portfolio.json prices from Finviz.",
        ["data/portfolio.json"],
        "get_portfolio returns position market_values != None",
    ),
    ("get_portfolio", "sanity"): (
        "Run price_monitor to refresh portfolio.json prices from Finviz.",
        ["data/portfolio.json"],
        "get_portfolio runs without triggering a sanity halt",
    ),
    # Import/NameError in compounder
    ("compounder", "nameerror"): (
        "Fix undefined variable reference in iron_mind_compounder.py and run tests.",
        ["iron_mind_compounder.py"],
        "compounder_score() runs without NameError",
    ),
    ("compounder", "importerror"): (
        "Add the missing import in iron_mind_compounder.py and run tests.",
        ["iron_mind_compounder.py"],
        "import iron_mind_compounder succeeds without ImportError",
    ),
    ("compounder", "modulenotfounderror"): (
        "Add the missing import in iron_mind_compounder.py and run tests.",
        ["iron_mind_compounder.py"],
        "import iron_mind_compounder succeeds without ModuleNotFoundError",
    ),
    # Dossier errors
    ("dossier", "nameerror"): (
        "Fix undefined variable in the dossier module and run tests.",
        ["iron_mind_dossier.py"],
        "dossier() runs without NameError",
    ),
    ("dossier", "importerror"): (
        "Add missing import in the dossier module and run tests.",
        ["iron_mind_dossier.py"],
        "dossier() runs without ImportError",
    ),
    # Generic file errors
    ("*", "filenotfounderror"): (
        "Diagnose missing file and restore or recreate from backup.",
        [],
        "Component runs without FileNotFoundError",
    ),
}


def propose_fix(component: str, exception_type: str, reason: str = "") -> tuple:
    """
    Derive a one-line fix from actual error context.
    Returns (fix_sentence or None, affected_files, smoke_test).
    None means unknown -- surface will say 'Cowork needs to diagnose'.

    IMPORTANT: Only returns a fix when it can be reliably derived from
    the error record. Returns (None, [], '') for unknown patterns.
    """
    comp  = (component or "").lower()
    exc   = (exception_type or "").lower()
    rsn   = (reason or "").lower()

    # Try specific component + error key
    for (comp_pat, key_pat), (fix, files, smoke) in _FIX_MAP.items():
        if comp_pat == "*":
            continue
        if comp_pat in comp and (key_pat in rsn or key_pat in exc):
            return fix, files, smoke

    # Try generic exception type (comp_pat == "*")
    for (comp_pat, key_pat), (fix, files, smoke) in _FIX_MAP.items():
        if comp_pat == "*":
            if key_pat in exc:
                return fix, files, smoke

    return None, [], ""


# ============================================================
# SURFACE MESSAGE FORMATTER (18.1, 18.7)
# Phone-friendly: one line per chunk, no code blocks, YES/NO/DETAILS in one tap.
# ============================================================

def format_error_surface(component: str, exception_type: str,
                          reason: str, proposed_fix) -> str:
    """
    Phone-readable YES/NO/DETAILS error surface (18.7 UX rules).
    No code blocks. Critical context leads. Detail behind DETAILS keyword.
    """
    comp_display = (component or "unknown")[:30]
    exc_display  = (exception_type or "unknown")[:30]
    reason_short = (reason or "")[:80]

    if proposed_fix:
        return (
            f"[error] {comp_display}: {exc_display}\n"
            f"Fix: {proposed_fix}\n"
            f"Reply YES to dispatch, NO to skip, DETAILS for full trace."
        )
    else:
        return (
            f"[error] {comp_display}: {exc_display}\n"
            f"Reason: {reason_short}\n"
            "Cowork needs to diagnose this one.\n"
            "Reply DISPATCH DIAGNOSTIC to send Cowork in, NO to skip."
        )




# ============================================================
# PENDING DISPATCH STATE
# ============================================================

def store_pending_dispatch(
    component: str,
    exception_type: str,
    reason: str,
    proposed_fix,
    proposed_files: list,
    smoke_test: str = "",
    error_record: dict = None,
    source: str = "cowork_errors",
) -> str:
    """
    Write the pending dispatch record. Returns dispatch_id.
    Scope-checks the files before storing -- blocked files get a note.
    """
    dispatch_id = str(uuid.uuid4())
    now     = datetime.now(_PACIFIC)
    expires = now + timedelta(hours=_PENDING_EXPIRY_HOURS)

    allowed, scope_note = check_scope_limits(proposed_files or [])
    if not allowed:
        proposed_fix   = f"[SCOPE BLOCKED -- {scope_note}] Manual approval required."
        proposed_files = []

    record = {
        "dispatch_id":    dispatch_id,
        "created_at":     now.isoformat(timespec="seconds"),
        "expires_at":     expires.isoformat(timespec="seconds"),
        "source":         source,
        "component":      component,
        "exception_type": exception_type,
        "reason":         (reason or "")[:200],
        "proposed_fix":   proposed_fix,
        "proposed_files": proposed_files or [],
        "smoke_test":     smoke_test or "",
        "error_record":   error_record or {},
        "scope_ok":       allowed,
    }
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(PENDING_DISPATCH_FILE, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)
    except Exception:
        pass
    return dispatch_id


def get_pending_dispatch() -> object:
    """Read pending dispatch. Returns None if absent or expired.

    Step 22C: a stale pending older than _AUTO_EXPIRE_MINUTES (30) is
    cleared and treated as absent, EVEN IF its expires_at hasn't fired
    yet. This bounds how long a haunted record can intercept messages.
    """
    if not os.path.exists(PENDING_DISPATCH_FILE):
        return None
    try:
        with open(PENDING_DISPATCH_FILE, encoding="utf-8") as f:
            record = json.load(f)

        # Original 24-hour hard expires_at check.
        expires_at = record.get("expires_at")
        if expires_at:
            exp = datetime.fromisoformat(expires_at)
            if datetime.now(_PACIFIC) > exp:
                clear_pending_dispatch()
                return None

        # Step 22C 30-minute age cap, computed from created_at. Catches
        # records (incl. test-seeded ones) whose expires_at is still in
        # the future under the legacy 24-hour policy.
        created_at = record.get("created_at")
        if created_at:
            try:
                created = datetime.fromisoformat(created_at)
                now = datetime.now(created.tzinfo) if created.tzinfo else \
                    datetime.now(_PACIFIC)
                if (now - created) > timedelta(minutes=_AUTO_EXPIRE_MINUTES):
                    clear_pending_dispatch()
                    return None
            except Exception:
                # Bad created_at — clear rather than haunt forever.
                clear_pending_dispatch()
                return None

        return record
    except Exception:
        return None


def clear_pending_dispatch() -> None:
    """Delete the pending dispatch file."""
    try:
        if os.path.exists(PENDING_DISPATCH_FILE):
            os.remove(PENDING_DISPATCH_FILE)
    except Exception:
        pass


# ============================================================
# INTERPRETER SCOPE GATE (22C.2b)
# ============================================================
# Called from iron_mind_v6.py at the top of agent_chat, AFTER
# get_pending_dispatch returns truthy. If this returns False the
# message bypasses the interpreter entirely and goes to the normal
# agent loop. All five conditions from the Step 22C spec are
# enforced here:
#   1. pending must exist  (caller already confirmed before calling us)
#   2. pending must be < _INTERPRETER_RECENCY_MINUTES old
#   3. message must NOT start with "/"  (slash commands bypass)
#   4. message must NOT start with "[Task:" or "[Cron:"  (scheduled-
#      task output bypasses)
#   5. message must look like a reply: short (<= 30 chars) or match
#      a known YES/NO/DETAILS/ABORT/UNDO phrase
# ============================================================

def should_interpreter_run(user_message, pending) -> bool:
    """Return True iff the broker's affirmation interpreter should
    classify this message. False means: bypass the interpreter and
    let the normal agent loop handle the message."""
    if not user_message or not str(user_message).strip():
        return False
    msg = str(user_message).strip()

    # 3. slash commands bypass
    if msg.startswith("/"):
        return False

    # 4. scheduled-task / cron-wrapped prompts bypass
    if msg.startswith("[Task:") or msg.startswith("[Cron:"):
        return False

    # 2. recency: only act on a fresh pending
    if not isinstance(pending, dict):
        return False
    created_at_str = pending.get("created_at")
    if not created_at_str:
        return False
    try:
        created = datetime.fromisoformat(created_at_str)
        now = datetime.now(created.tzinfo) if created.tzinfo else \
            datetime.now(_PACIFIC)
        if (now - created) > timedelta(minutes=_INTERPRETER_RECENCY_MINUTES):
            return False
    except Exception:
        return False

    # 5. POSITIVE PHRASE MATCH (Step 22D).
    # Pre-22D this had an "OR length <= 30 chars" fallback that let any
    # short message ("hello", "thanks", "ok cool") trigger the interpreter.
    # 22D removed the length heuristic. The gate now requires the cleaned
    # message to be one that interpret_affirmation could actually classify
    # as something specific. Anything else routes to the normal agent loop.
    #
    # Logic mirrors interpret_affirmation exactly so the gate fires iff
    # the interpreter has a non-None outcome:
    #   - exact match against any known phrase (incl. AMBIGUOUS, which
    #     interpret_affirmation also classifies)
    #   - prefix match for "abort *" (interpreter's special ABORT rule)
    #   - substring match for "undo last" / "roll back" / "rollback" /
    #     "revert last" (interpreter's special UNDO rules)
    #
    # Substring match across the whole phrase set would be too permissive
    # ("yesterday" contains "yes"; "ok cool" contains "ok"). Exact match
    # avoids both classes of false positive without needing regex
    # word-boundaries. See data/cowork_diagnostics/2026-05-25_step22d_
    # scope_tightening.md for the full design.
    clean = msg.lower().rstrip("!.?,").strip()
    if not clean:
        return False
    if clean in _ALL_INTERPRETER_PHRASES:
        return True
    if clean.startswith("abort"):
        return True
    if any(p in clean for p in (
        "undo last", "roll back", "rollback", "revert last"
    )):
        return True
    return False


# ============================================================
# COWORK BRIEF BUILDER (18.3)
# The structured contract Cowork receives on YES dispatch.
# ============================================================

def build_cowork_brief(pending: dict, affirmation_phrase: str,
                        message_id=None) -> dict:
    """
    Build the full Cowork brief from a pending dispatch record.
    Includes error context, proposed fix, files, smoke test,
    authorization metadata, scope limits, and progress reporting config.
    """
    tg_token   = os.environ.get("TELEGRAM_TOKEN", "")
    tg_chat_id = (os.environ.get("TELEGRAM_CHAT_ID", "")
                  or os.environ.get("TELEGRAM_DEFAULT_CHAT_ID", "-5104794331"))

    dispatch_id = pending["dispatch_id"]
    git_branch  = f"cowork/fix-{dispatch_id[:8]}"
    now         = datetime.now(_PACIFIC)
    deadline    = (now + timedelta(minutes=_MAX_EXECUTION_MINUTES)).isoformat(timespec="seconds")

    return {
        "dispatch_id":            dispatch_id,
        "authorized_by":          "Alex",
        "authorization_phrase":   affirmation_phrase,
        "authorization_message_id": message_id,
        "authorized_at":          now.isoformat(timespec="seconds"),
        "execution_deadline":     deadline,
        # ---- what broke ----
        "error_context": {
            "source":         pending.get("source"),
            "component":      pending.get("component"),
            "exception_type": pending.get("exception_type"),
            "reason":         pending.get("reason"),
        },
        # ---- what to do ----
        "proposed_fix":   pending.get("proposed_fix"),
        "affected_files": pending.get("proposed_files", []),
        "smoke_test":     (pending.get("smoke_test")
                           or "Verify the fixed component runs without error."),
        # ---- what NOT to do (18.6) ----
        "scope_limits": {
            "blocked_file_patterns":  list(_BLOCKED_FILE_PATTERNS),
            "blocked_task_types":     sorted(_BLOCKED_TASK_TYPES),
            "max_execution_minutes":  _MAX_EXECUTION_MINUTES,
            "no_vercel_deploy":       True,
            "no_outbound_comms":      True,
            "no_credentials_touch":   True,
            "scope_expansion_rule": (
                "If fix needs to touch files not in affected_files, "
                "STOP and send: 'Fix needs to also touch <X> because <Y>. "
                "Reply YES to expand scope, NO for partial fix, ABORT to revert.'"
            ),
        },
        # ---- progress reporting (18.4) ----
        "progress_reporting": {
            "telegram_token":   tg_token,
            "telegram_chat_id": tg_chat_id,
            "checkpoints": [
                "Cowork dispatched. Reading files. ETA ~2 min.",
                "Fix applied. Running tests. ETA ~30s.",
                "Tests pass. Restarting Iron Mind. ETA ~10s.",
                "Iron Mind back online. Fix verified.",
            ],
            "on_unexpected": (
                "Send: 'Cowork hit unexpected condition: <one-line>. "
                "Halting. Reply RESUME <instruction> or ABORT to revert.'"
            ),
            "abort_flag_file": ABORT_FLAG_FILE,
            "abort_poll_note": (
                "Poll data/cowork_abort_flag.json between each checkpoint. "
                "If it exists and abort_task_id matches this dispatch_id, "
                "halt immediately and revert."
            ),
        },
        # ---- rollback (18.5) ----
        "rollback": {
            "git_branch": git_branch,
            "instructions": (
                "1. Before ANY changes: git checkout -b " + git_branch + "\n"
                "2. After fix + tests pass: "
                "git checkout main && git merge " + git_branch + " && git push origin main\n"
                "3. Write this dispatch_id and git_branch to data/cowork_last_fix.json\n"
                "4. On ABORT signal: "
                "git checkout main && git branch -D " + git_branch + " (discard, no push)\n"
                "5. Report final status via Telegram."
            ),
        },
        "iron_mind_dir": BASE_DIR,
    }


def build_undo_brief(active_task: dict) -> dict:
    """Build a rollback brief for UNDO LAST FIX (18.5)."""
    tg_token   = os.environ.get("TELEGRAM_TOKEN", "")
    tg_chat_id = (os.environ.get("TELEGRAM_CHAT_ID", "")
                  or os.environ.get("TELEGRAM_DEFAULT_CHAT_ID", "-5104794331"))

    return {
        "dispatch_id":      str(uuid.uuid4()),
        "type":             "rollback",
        "rollback_task_id": active_task.get("task_id"),
        "git_branch":       active_task.get("git_branch"),
        "original_commit":  active_task.get("original_commit"),
        "instructions": (
            "1. git log --oneline -5  (confirm last Cowork commit)\n"
            "2. git revert HEAD --no-edit\n"
            "3. git push origin main\n"
            "4. Restart Iron Mind (run data/force_restart.bat or equivalent)\n"
            "5. Send Telegram: 'Rollback complete. Iron Mind restarted on pre-fix state.'"
        ),
        "progress_reporting": {
            "telegram_token":   tg_token,
            "telegram_chat_id": tg_chat_id,
        },
        "iron_mind_dir": BASE_DIR,
    }


# ============================================================
# ACTIVE TASK TRACKING (for ABORT / UNDO)
# ============================================================

def store_active_task(task_id: str, dispatch_id: str, git_branch: str) -> None:
    """Write the in-flight task record so ABORT/UNDO can reference it."""
    try:
        record = {
            "task_id":     task_id,
            "dispatch_id": dispatch_id,
            "git_branch":  git_branch,
            "started_at":  datetime.now(_PACIFIC).isoformat(timespec="seconds"),
            "status":      "running",
        }
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(ACTIVE_TASK_FILE, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2)
    except Exception:
        pass




def signal_abort(task_id: str) -> None:
    """Write the abort flag. Cowork polls this between checkpoints."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(ABORT_FLAG_FILE, "w", encoding="utf-8") as f:
            json.dump({
                "abort_task_id": task_id,
                "aborted_at":    datetime.now(_PACIFIC).isoformat(timespec="seconds"),
            }, f)
    except Exception:
        pass


# ============================================================
# FULL DIAGNOSTIC FORMATTER (DETAILS response)
# ============================================================



# ============================================================
# /tool_anomalies COMMAND HANDLER
# ============================================================

def handle_tool_anomalies_command(n: int = 10) -> str:
    """
    Handle /tool_anomalies command. Shows recent sanity halts and surfaces
    the most recent halt for dispatch if not already pending.
    """
    if not os.path.exists(TOOL_ANOMALIES_FILE):
        return "No tool anomalies logged. System clean."
    try:
        with open(TOOL_ANOMALIES_FILE, encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception as e:
        return f"Could not read tool_anomalies.jsonl: {type(e).__name__}"

    recent = lines[-n:]
    if not recent:
        return "No tool anomalies logged. System clean."

    rows = []
    latest_halt = None
    for raw in recent:
        try:
            rec = json.loads(raw)
            ts     = rec.get("ts", "?")[:16].replace("T", " ")
            tool   = rec.get("tool", "?")[:20]
            sev    = rec.get("severity", "?")[:8]
            reason = rec.get("reason", "?")[:60]
            rows.append(f"{ts} | {tool:<20} | {sev:<8} | {reason}")
            if rec.get("severity") in ("halt", "warn"):
                latest_halt = rec
        except Exception:
            rows.append(f"<malformed: {raw[:60]}>")

    result = f"Tool anomalies (last {len(rows)}):\n" + "\n".join(rows)

    # Surface latest halt for dispatch if no pending already
    if latest_halt and not os.path.exists(PENDING_DISPATCH_FILE):
        tool     = latest_halt.get("tool", "unknown")
        severity = latest_halt.get("severity", "warn")
        reason   = latest_halt.get("reason", "")
        fix, files, smoke = propose_fix(tool, f"sanity_{severity}", reason)
        store_pending_dispatch(
            component=tool,
            exception_type=f"sanity_{severity}",
            reason=reason,
            proposed_fix=fix,
            proposed_files=files,
            smoke_test=smoke,
            error_record=latest_halt,
            source="tool_anomalies",
        )
        surface = format_error_surface(tool, f"sanity_{severity}", reason, fix)
        result += "\n\n" + surface

    return result


# ============================================================
# SURFACE LATEST ERROR (called from /errors handler)
# ============================================================

def surface_latest_error_for_dispatch() -> object:
    """
    Read most recent entry from cowork_errors.jsonl, store as pending dispatch,
    and return the surface message. Returns None if no errors or already pending.
    """
    if os.path.exists(PENDING_DISPATCH_FILE):
        return None  # don't overwrite an existing pending
    if not os.path.exists(COWORK_ERRORS_FILE):
        return None
    try:
        with open(COWORK_ERRORS_FILE, encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception:
        return None
    if not lines:
        return None
    try:
        latest = json.loads(lines[-1])
    except Exception:
        return None

    component  = latest.get("component", "unknown")
    exc_type   = latest.get("exception_type", "unknown")
    reason     = latest.get("exception_msg", "")[:200]

    fix, files, smoke = propose_fix(component, exc_type, reason)
    smoke = smoke or f"{component} runs without {exc_type}"

    store_pending_dispatch(
        component=component,
        exception_type=exc_type,
        reason=reason,
        proposed_fix=fix,
        proposed_files=files,
        smoke_test=smoke,
        error_record=latest,
        source="cowork_errors",
    )
    return format_error_surface(component, exc_type, reason, fix)
