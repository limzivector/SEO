"""
iron_mind_verifier_health.py — VERIFY-THE-VERIFIER (2026-06-29)

The 6/27 failure class, generalized and watched. Every scoring lane (calibration,
attribution, grade-outcomes, council) is a deterministic loop that turns a recorded
prediction into a graded outcome — the feedstock of Law 15's autonomy ledger. When a
lane silently STOPS grading (the scorer isn't called, a heartbeat dies, a state field
stops stamping), the system still LOOKS instrumented: rows accumulate, nothing grades,
and calibration_summary reads empty for months before anyone notices. That is exactly
what happened to the calibration lane before 6/27, and the memory gardener cron is
still inert — so the failure class is LIVE, not theoretical.

This module is the watchdog that makes that failure loud. It does NOT re-grade anything
(that is the learning-loop's job) — it checks that grading is HAPPENING, on two precise
signals so it never false-alarms on a healthy quiet period:

  1. HEARTBEAT (master). The learning-loop's once-per-day deterministic resolution
     (iron_mind_learning_loop.run_if_due) is the one always-on driver of trading-thesis
     grading. It stamps `learning_loop_resolved_date` on the trader state every day it
     runs. A stale/absent stamp means the whole resolution heartbeat is down — the
     single highest-value signal, and the one that catches the 6/27 class directly.

  2. OVERDUE-UNGRADED (per lane). A row whose horizon elapsed several days ago and is
     STILL ungraded means that lane's scorer isn't doing its job. This is precise: it
     fires ONLY when there is real, gradeable, overdue work left undone — never on a
     quiet period where nothing was due (which is healthy and stays silent).

Silent by default (the surgery doctrine — keep Alex's phone clean): it pings ONLY on a
real alarm and returns a healthy result (NO_ACTION at the scheduler) otherwise. Runs
daily as a deterministic direct task (no LLM, can't time out / empty-reply) after the
day's scorers and the learning-loop have run.

Public API
==========
  run_verifier_health(notify=True) -> dict   # direct-task entry; pings on alarm
  assess(now, learning_loop_date, lanes_rows, ...) -> dict   # pure, testable core
  configure(log_fn=None, tg_fn=None)
  SCHEDULER_TASK
  VERIFIER_HEALTH_TOOL_IMPLS / VERIFIER_HEALTH_TOOL_SCHEMAS
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATE_FILE = os.path.join(DATA_DIR, "agentic_trader_state.json")

_LOG = print
_TG = None

# A daily resolution should run every day the trader cycle is alive; 2 days of slack
# absorbs a market-closed gap / a late boot before we call the heartbeat down.
HEARTBEAT_STALE_DAYS = 2
# Tolerate weekends + transient price-fetch defers before an overdue row is an alarm.
LANE_GRACE_DAYS = 3

# (filename, timestamp_field, horizon_field_or_None, graded_flag, only_resolve, label)
#   horizon_field None  -> timestamp_field already holds the ABSOLUTE due date.
#   only_resolve True   -> count only deterministic rows that carry a `resolve` block
#                          (manual-grade business predictions are a different lane and
#                          legitimately wait on a human; not a scorer failure).
_LANES = [
    ("calibration.jsonl", "deadline", None, "graded", True, "calibration"),
    ("attribution.jsonl", "ts", "horizon_days", "scored", False, "attribution"),
    ("grade_outcomes.jsonl", "ts", "horizon_days", "scored", False, "grade_outcomes"),
    ("council_outcomes.jsonl", "ts", "horizon_days", "scored", False, "council"),
]

# ── Check C (2026-07-01): RECURRING-OUTPUT freshness ────────────────────────────
# The 7/1 audit found the weekly Monday board silently dark for FOUR weeks (its
# brain-path task couldn't call its own tool; every run "succeeded" as NO_ACTION).
# The scoring-lane checks above couldn't see it — the board isn't a graded lane,
# it's a recurring ARTIFACT. This watches those artifacts directly: a deterministic
# recurring output whose file hasn't been touched within its cadence (+slack) is a
# dark loop, alarm-worthy in week one instead of month two.
#   (filename, max_age_days, label, human description)
_RECURRING_OUTPUTS = [
    ("compounder_history.jsonl", 9, "weekly_board",
     "the Monday compounder board (weekly rank history)"),
    # Sleep-time memory consolidation stamps nightly at 01:30; 3d slack absorbs a
    # reboot window before we call the loop dark.
    ("consolidation_last_run.txt", 3, "memory_consolidation",
     "the nightly memory consolidation (episodes -> graph distill)"),
]


def configure(log_fn=None, tg_fn=None):
    global _LOG, _TG
    if log_fn:
        _LOG = log_fn
    if tg_fn:
        _TG = tg_fn


# ════════════════════════════════════════════════════════════════
# IO helpers
# ════════════════════════════════════════════════════════════════

def _load_jsonl(path):
    rows = []
    if not os.path.exists(path):
        return rows
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as e:
        _LOG(f"[VERIFIER-HEALTH] load failed {path}: {e}")
    return rows


def _parse_dt(s):
    try:
        dt = datetime.fromisoformat(str(s))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PACIFIC)
        return dt
    except Exception:
        return None


def _tg(msg, tag):
    """Surface to Alex. Prefer the injected sender; fall back to the v6 rail so the
    module works whether or not configure() ran (never raises)."""
    try:
        if _TG is not None:
            _TG(msg, tag=tag)
            return
        import iron_mind_v6 as _V6
        _V6.tg_send(msg, tag=tag)
    except Exception as e:
        _LOG(f"[VERIFIER-HEALTH] tg send failed: {e}")


# ════════════════════════════════════════════════════════════════
# Pure assessment core (no disk / no network — fully testable)
# ════════════════════════════════════════════════════════════════

def _lane_overdue(rows, ts_field, horizon_field, graded_flag, now, grace_days,
                  only_resolve=False):
    """Count rows that are past their horizon by more than `grace_days` and STILL
    ungraded. Returns (overdue_count, oldest_overdue_days)."""
    overdue = 0
    oldest = 0
    for r in rows:
        if r.get(graded_flag):
            continue
        if only_resolve and not r.get("resolve"):
            continue
        ts = _parse_dt(r.get(ts_field))
        if ts is None:
            continue
        if horizon_field is None:
            due = ts
        else:
            try:
                due = ts + timedelta(days=int(r.get(horizon_field) or 0))
            except (TypeError, ValueError):
                continue
        days_over = (now - due).days
        if days_over > grace_days:
            overdue += 1
            oldest = max(oldest, days_over)
    return overdue, oldest


def assess(now, learning_loop_date, lanes_rows, *,
           heartbeat_stale_days=HEARTBEAT_STALE_DAYS, grace_days=LANE_GRACE_DAYS,
           recurring_ages=None):
    """Pure health assessment.

    now: timezone-aware datetime.
    learning_loop_date: the trader state's `learning_loop_resolved_date` (YYYY-MM-DD
        str) or None.
    lanes_rows: dict {label: [row dicts]} for each lane in _LANES.
    recurring_ages: dict {label: age_days (float) | None-if-file-missing} for each
        entry in _RECURRING_OUTPUTS; omit/None to skip Check C (pure-core callers).

    Returns {ok, healthy, alarms:[str], heartbeat_days, learning_loop_date, lanes:{},
    recurring:{}}. Stays healthy (no alarms) when the whole verifier is empty — a
    brand-new system with nothing to grade is not a failure.
    """
    alarms = []
    lanes = {}
    any_rows = any(lanes_rows.get(lbl) for *_x, lbl in _LANES)

    # ── Check A: learning-loop heartbeat (only meaningful once work exists) ──
    hb_days = None
    if learning_loop_date:
        d = _parse_dt(learning_loop_date)
        if d is not None:
            hb_days = (now.date() - d.date()).days
    if any_rows:
        if not learning_loop_date or hb_days is None:
            alarms.append("Learning-loop heartbeat: no resolution stamp on the trader "
                          "state — the daily deterministic grading may never have run.")
        elif hb_days > heartbeat_stale_days:
            alarms.append(
                f"Learning-loop heartbeat DOWN: last deterministic resolution was "
                f"{learning_loop_date} ({hb_days}d ago). The trader cycle that drives "
                f"daily grading isn't stamping — Law 15's ledger is going dark.")

    # ── Check B: per-lane overdue-ungraded ──
    for fname, ts_field, horizon_field, graded_flag, only_resolve, label in _LANES:
        rows = lanes_rows.get(label, [])
        overdue, oldest = _lane_overdue(rows, ts_field, horizon_field, graded_flag,
                                        now, grace_days, only_resolve=only_resolve)
        lanes[label] = {"rows": len(rows), "overdue_ungraded": overdue,
                        "oldest_overdue_days": oldest}
        if overdue > 0:
            alarms.append(
                f"{label}: {overdue} row(s) overdue & ungraded (oldest {oldest}d past "
                f"horizon) — the {label} scorer isn't grading due work.")

    # ── Check C: recurring-output freshness (the 7/1 dark-board class) ──
    recurring = {}
    if recurring_ages is not None:
        for fname, max_age, label, desc in _RECURRING_OUTPUTS:
            age = recurring_ages.get(label)
            recurring[label] = {"age_days": age, "max_age_days": max_age}
            if age is None:
                alarms.append(f"{label}: {desc} has NEVER been written — the loop that "
                              f"produces it may not be running at all.")
            elif age > max_age:
                alarms.append(
                    f"{label}: {desc} is {age:.0f}d stale (cadence allows {max_age}d) — "
                    f"the loop is running dark; its task 'succeeds' but produces nothing.")

    return {"ok": True, "healthy": not alarms, "alarms": alarms,
            "heartbeat_days": hb_days, "learning_loop_date": learning_loop_date,
            "lanes": lanes, "recurring": recurring}


# ════════════════════════════════════════════════════════════════
# Runtime entry (direct task + on-demand tool)
# ════════════════════════════════════════════════════════════════

def _read_learning_loop_date():
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return (json.load(f) or {}).get("learning_loop_resolved_date")
    except Exception as e:
        _LOG(f"[VERIFIER-HEALTH] state read failed: {e}")
    return None


def run_verifier_health(notify: bool = True) -> dict:
    """Run the full check NOW. Pings Alex on a real alarm when notify=True (the daily
    direct-task path); the on-demand tool calls with notify=False so a live chat turn
    doesn't double-surface. Always returns ok:True so the scheduler stays silent unless
    THIS function chose to ping — the ping is controlled here, not by the summarizer."""
    now = datetime.now(PACIFIC)
    ll_date = _read_learning_loop_date()
    lanes_rows = {label: _load_jsonl(os.path.join(DATA_DIR, fname))
                  for fname, _t, _h, _g, _o, label in _LANES}
    recurring_ages = {}
    for fname, _max, label, _d in _RECURRING_OUTPUTS:
        p = os.path.join(DATA_DIR, fname)
        try:
            recurring_ages[label] = ((now.timestamp() - os.path.getmtime(p)) / 86400.0
                                     if os.path.exists(p) else None)
        except Exception:
            recurring_ages[label] = None
    res = assess(now, ll_date, lanes_rows, recurring_ages=recurring_ages)
    if res["healthy"]:
        _LOG(f"[VERIFIER-HEALTH] all lanes current: {res['lanes']}")
        return res
    _LOG(f"[VERIFIER-HEALTH] ALARM: {res['alarms']}")
    if notify:
        msg = ("Verifier health: a scoring lane has gone dark (Law 15 ledger at risk).\n\n"
               + "\n".join(f"- {a}" for a in res["alarms"])
               + "\n\nThe verifiers turn predictions into graded outcomes; a dark lane "
                 "means the autonomy ledger stops accruing. Check the learning-loop and "
                 "the trader cycle.")
        _tg(msg, "verifier_health")
    return res


SCHEDULER_TASK = {
    "name": "verifier_health_check",
    "prompt": (
        "[VERIFIER HEALTH — daily 10:30 PM PT]\n\n"
        "Call iron_mind_verifier_health.run_verifier_health(). Confirms every scoring "
        "lane (calibration, attribution, grade-outcomes, council) is actually grading "
        "due work and the learning-loop heartbeat is alive. Pings Alex ONLY on a real "
        "dark-lane alarm; output exactly NO_ACTION otherwise."
    ),
    "trigger": {"type": "daily", "at": "22:30"},
    "window_note": "Verify-the-verifier — daily 10:30 PM PT",
}


VERIFIER_HEALTH_TOOL_IMPLS = {
    "verifier_health": lambda **_kw: run_verifier_health(notify=False),
}

VERIFIER_HEALTH_TOOL_SCHEMAS = [
    {
        "name": "verifier_health",
        "description": (
            "Verify-the-verifier: check that every deterministic scoring lane "
            "(calibration, attribution, grade-outcomes, council) is actively grading "
            "due work and the learning-loop heartbeat is alive. Returns per-lane "
            "overdue-ungraded counts + any dark-lane alarms. Read-only. The Law 15 "
            "autonomy ledger depends on these lanes not going silently dark — call to "
            "confirm the verifier is being fed and is grading."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


if __name__ == "__main__":
    print(json.dumps(run_verifier_health(notify=False), indent=2, default=str))
