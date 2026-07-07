"""2026-06-16: "ensure Iron Mind can actually do what it's told and fix what's
not working from the field."

Two reliability holes that made a dispatched self-fix unreliable/untrustworthy:

1. SILENT COMPLETION: claude_engineer's final report-to-Alex was a literal `pass`.
   On a FAIL or NO-OP run, _stage_pending_deploy also stays silent (it only
   messages on ok+files), so a dispatched fix that didn't cleanly succeed-with-
   deploy vanished -- the "dispatched but nothing happened" symptom. Now every
   completed run reports an honest [engineering OK/FAIL/no-op] line.

2. PHANTOM DISPATCH: the brain could SAY "dispatched an engineer / fixing it in
   the background" without ever calling self_fix -> nothing running, but Alex (in
   the field) thinks a repair is in flight. Now the fab guard catches that.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as C
import iron_mind_telegram as TG


# ---- 1. every completed run reports an honest outcome ----------------------
def test_failed_run_reports_fail_not_silence():
    line = C._engineer_report_line({"ok": False, "error": "engineer_skipped_commit",
                                    "summary": "tried to patch X"}, "abcd1234ef")
    assert line.startswith("[engineering FAIL]") and "Nothing was changed" in line
    print("PASS test_failed_run_reports_fail_not_silence")


def test_noop_run_reports_noop():
    line = C._engineer_report_line({"ok": True, "no_op": True,
                                    "summary": "already done in a prior session"}, "abcd1234ef")
    assert line.startswith("[engineering no-op]")
    print("PASS test_noop_run_reports_noop")


def test_success_with_files_reports_ok_and_defers_deploy():
    line = C._engineer_report_line({"ok": True, "files_changed": ["a.py", "b.py"],
                                    "summary": "patched it"}, "abcd1234ef")
    assert line.startswith("[engineering OK]") and "2 file(s)" in line and "Deploy status follows" in line
    print("PASS test_success_with_files_reports_ok_and_defers_deploy")


def test_success_no_files_is_explicit():
    line = C._engineer_report_line({"ok": True, "files_changed": [], "summary": "nothing to change"},
                                   "abcd1234ef")
    assert line.startswith("[engineering OK]") and "nothing to deploy" in line.lower()
    print("PASS test_success_no_files_is_explicit")


def test_report_line_always_returns_something():
    # the cardinal property: a completed run is NEVER silent.
    for r in ({}, {"ok": True}, {"ok": False}, {"ok": True, "no_op": True}):
        assert C._engineer_report_line(r, "x"), f"completion must never be silent for {r}"
    print("PASS test_report_line_always_returns_something")


# ---- 2. phantom dispatch (claim without the tool call) is caught ------------
def test_phantom_dispatch_detected():
    for claim in ("Dispatched an engineer to fix it now.",
                  "Self-fix is running in the background.",
                  "I've kicked off the self-fix engineer.",
                  "Building the fix in the background now."):
        assert TG._claimed_dispatch_without_calling(claim, []), f"{claim!r} with no tool = phantom"
    print("PASS test_phantom_dispatch_detected")


def test_real_dispatch_not_flagged():
    assert not TG._claimed_dispatch_without_calling(
        "Dispatched the self-fix engineer.", [{"name": "mcp__ironmind__self_fix"}]), \
        "a real dispatch (self_fix called) must NOT be flagged"
    print("PASS test_real_dispatch_not_flagged")


def test_ordinary_reply_not_flagged():
    for ok in ("Here's the grade for INTU.", "I'll hold the position.",
               "The right move is to do nothing today."):
        assert not TG._claimed_dispatch_without_calling(ok, [])
    print("PASS test_ordinary_reply_not_flagged")


# ---- the capability is actually wired for the Iron Mind bot -----------------
def test_self_fix_is_in_the_wealth_lane():
    assert "self_fix" in TG.WEALTH_TOOL_NAMES, "Iron Mind must be able to self-fix"
    assert "diagnose_self_health" in TG.WEALTH_TOOL_NAMES
    print("PASS test_self_fix_is_in_the_wealth_lane")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
