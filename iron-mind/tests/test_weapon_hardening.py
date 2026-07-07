"""2026-06-14 -- holes found by the adversarial red-team of this session's changes.

Three fixes, pinned:
1. Billing lockdown was fail-OPEN: if _inject_claude_auth threw, claude_mcp fell
   through to the raw env (could inherit ANTHROPIC_API_KEY/BASE_URL and bill).
   Now billable vars are stripped UNCONDITIONALLY before the helper -> fail-closed.
2. No stale run-flag reaper: a task killed mid-run left task_running_*.tmp on
   disk, skipping that task FOREVER (a sentinel could go dark). The max-effort
   1200s background wall widened the kill window. Now stale flags (>50min) are reaped.
3. decision_frame wrapper mutated the live in-memory cache object. Now it builds
   the frame on a shallow copy -> the cached grade stays clean.
"""
from __future__ import annotations
import os
import sys
import inspect

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


def test_decision_frame_does_not_leak_into_cache():
    import iron_mind_compounder as C
    wrapped = C.compounder_score("AVGO")          # warm-cache path
    if wrapped.get("composite") is None:
        print("PASS test_decision_frame_does_not_leak_into_cache (skipped: not scoreable)")
        return
    assert "decision_frame" in wrapped            # caller gets the frame
    impl = C._compounder_score_impl("AVGO")        # the (possibly cached) raw object
    assert "decision_frame" not in impl, \
        "decision_frame leaked into the cached grade object -- wrapper must copy first"
    print("PASS test_decision_frame_does_not_leak_into_cache")


def test_billing_strip_is_unconditional_fail_closed():
    import iron_mind_telegram as TG
    src = inspect.getsource(TG.claude_mcp)
    # the billable-var strip loop must run BEFORE (and independent of) the helper
    # import, so a helper failure can't fall through to a raw, billable env
    strip_at = src.find("ANTHROPIC_BASE_URL")
    helper_at = src.find("from iron_mind_claude import _inject_claude_auth")
    assert strip_at != -1 and helper_at != -1
    assert strip_at < helper_at, \
        "billable-var strip must be UNCONDITIONAL, before the sanitizer import"
    assert "env.pop(_bk" in src
    print("PASS test_billing_strip_is_unconditional_fail_closed")


def test_stale_runflag_reaper_present():
    import iron_mind_tasks as T
    src = inspect.getsource(T._scheduler_loop_once)
    assert "getmtime" in src and "reaping STALE run-flag" in src, \
        "scheduler must reap a stale task_running flag, not skip the task forever"
    print("PASS test_stale_runflag_reaper_present")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
