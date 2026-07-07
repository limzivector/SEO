"""
iron_mind_learning_loop.py — THE DETERMINISTIC RESOLUTION ORCHESTRATOR (2026-06-27)

The blind spot this closes: Iron Mind RECORDS every decision (trading-thesis
predictions, per-engine attribution, weekly grade snapshots) but the scoring step —
the part that turns a recorded prediction into a graded, learned-from outcome — was
relying on an LLM-driven scheduled task that wasn't completing. The result was a
system that looked instrumented but had ZERO graded predictions: calibration_summary
read empty, the signal scorecard had nothing to say, and Law 15's scale-up gate could
never accrue.

Every scorer involved is already PURE PYTHON and deterministic — it just needs to be
*called*. This module is the single entry point that calls all three, and it is wired
into the always-on trader cycle (the one heartbeat we have verified runs every 30 min),
guarded to run at most once per day. No LLM, no scheduler dependency, no order ever
placed. Each lane is independently wrapped so one failing scorer can never starve the
others or abort the caller.

The three lanes:
  1. trading-thesis predictions  -> iron_mind_calibration.resolve_due_trading_predictions
  2. per-engine attribution      -> iron_mind_attribution.score_due
  3. compounder grade outcomes   -> iron_mind_grade_tracker.score_due_outcomes

Public API
==========
  run_all(price_fn=None, log_fn=None) -> dict      # run every lane once, now
  run_if_due(state, today, *, price_fn=None, log_fn=None) -> dict | None
        # once-per-day guard for the trader cycle; stamps state and returns None if
        # already run today (so the caller does no extra work)
  LEARNING_LOOP_TOOL_IMPLS / LEARNING_LOOP_TOOL_SCHEMAS
"""

from __future__ import annotations

from typing import Callable


def _noop(*_a, **_kw):
    return None


def run_all(price_fn: Callable | None = None, log_fn: Callable | None = None) -> dict:
    """Run all three deterministic scorers once, right now. Every lane is wrapped so a
    failure in one is recorded and skipped, never raised. Returns a structured result
    plus a one-line `summary` for logging/Telegram."""
    log = log_fn or _noop
    out: dict = {"ok": True, "lanes": {}}

    # 1. trading-thesis predictions (central calibration store)
    try:
        import iron_mind_calibration as CAL
        r = CAL.resolve_due_trading_predictions(price_fn=price_fn)
        out["lanes"]["trading_predictions"] = r
    except Exception as e:
        out["lanes"]["trading_predictions"] = {"ok": False, "error": str(e)}
        log(f"[LEARN-LOOP] trading-prediction resolution failed: {e}")

    # 2. per-engine attribution (edge / add-on / bunker / overrides)
    try:
        import iron_mind_attribution as ATTR
        r = ATTR.score_due()
        out["lanes"]["attribution"] = r
    except Exception as e:
        out["lanes"]["attribution"] = {"ok": False, "error": str(e)}
        log(f"[LEARN-LOOP] attribution scoring failed: {e}")

    # 3. compounder grade outcomes (does an A actually beat a C)
    try:
        import iron_mind_grade_tracker as GT
        r = GT.score_due_outcomes()
        out["lanes"]["grade_outcomes"] = r
    except Exception as e:
        out["lanes"]["grade_outcomes"] = {"ok": False, "error": str(e)}
        log(f"[LEARN-LOOP] grade-outcome scoring failed: {e}")

    tp = out["lanes"].get("trading_predictions", {})
    at = out["lanes"].get("attribution", {})
    go = out["lanes"].get("grade_outcomes", {})
    out["summary"] = (
        f"trading={tp.get('resolved', 0)} graded/{tp.get('deferred', 0)} deferred, "
        f"attribution={at.get('scored', 0)} scored, "
        f"grade_outcomes={go.get('scored', 0)} scored"
    )
    log(f"[LEARN-LOOP] {out['summary']}")
    return out


def run_if_due(state: dict, today: str, *, price_fn: Callable | None = None,
               log_fn: Callable | None = None) -> dict | None:
    """Once-per-day guard for the trader cycle. `state` is the trader state dict and
    `today` is the YYYY-MM-DD trading day. If resolution already ran today, returns
    None and does nothing. Otherwise runs all lanes, stamps
    state['learning_loop_resolved_date'] = today, and returns the run_all result.

    The caller persists `state` on its normal save path, so a crash mid-run simply
    retries next cycle (resolution is idempotent — already-graded rows are skipped)."""
    if not isinstance(state, dict):
        return None
    if state.get("learning_loop_resolved_date") == today:
        return None
    result = run_all(price_fn=price_fn, log_fn=log_fn)
    state["learning_loop_resolved_date"] = today
    return result


def run_all_report() -> dict:
    """Tool surface — run every lane now and return the result with its summary."""
    return run_all()


LEARNING_LOOP_TOOL_IMPLS: dict[str, Callable] = {
    "resolve_learning_loop": run_all_report,
}

LEARNING_LOOP_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "resolve_learning_loop",
        "description": (
            "Run all three deterministic outcome scorers NOW (trading-thesis "
            "predictions vs benchmark, per-engine attribution P&L, compounder "
            "grade outcomes). No LLM, no orders — pure mark-to-market off live "
            "prices. This is the closed-loop that makes calibration_summary, the "
            "signal scorecard, and Law 15 reflect real graded outcomes. Runs daily "
            "from the trader cycle; call to force an immediate sweep."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]


if __name__ == "__main__":
    print("Learning-loop orchestrator")
    res = run_all(log_fn=print)
    print(res["summary"])
