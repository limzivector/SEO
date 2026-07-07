"""
tests/test_step29b_stage2_live_wire.py -- Step 29B regression suite.

Locks the live wire-up of Stage 2 (Claude oracle peer review) in
iron_mind_v6.py production response path.

Coverage:
  - Static check: v6.py wire site actually passes oracle_fn (not None).
  - Oracle failure (exception) → draft ships with unavailability footer.
  - Oracle timeout → draft ships with timed-out footer.
  - Oracle approves → ships clean (no footer clutter).
  - Indicator notification is sent only when Stage 2 will actually run.
"""
from __future__ import annotations

import os
import re
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as GUARD


# ─── Static wire-site check ─────────────────────────────────────────────────

def test_wire_site_passes_oracle_fn_not_none():
    """v6.py's response-guard wire must pass a real oracle_fn (or
    fall back gracefully when ORACLE_MOD isn't loaded). The Step 29B
    intent is Stage 2 LIVE, so the call must not hardcode oracle_fn=None.
    """
    v6_path = os.path.join(BASE_DIR, "iron_mind_v6.py")
    with open(v6_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    # Find the GUARD29B.review_response call
    idx = source.find("_GUARD29B.review_response")
    assert idx > 0, "no _GUARD29B.review_response call in iron_mind_v6.py"
    # Look at the next ~600 chars (the call's argument list)
    call_block = source[idx:idx + 600]
    assert "oracle_fn=" in call_block, (
        "wire site doesn't pass oracle_fn at all"
    )
    # The call must not pass a literal None; either ORACLE_MOD.claude_oracle
    # or a variable resolved from the module-scope try-import.
    assert "oracle_fn=None" not in call_block, (
        "wire site hardcodes oracle_fn=None; Step 29B is supposed to "
        "wire Stage 2 LIVE. If oracle is unavailable, the fallback "
        "should happen via the resolved variable, not a literal None."
    )
    print("PASS test_wire_site_passes_oracle_fn_not_none")


def test_wire_site_pre_check_uses_has_concrete_recommendations():
    """2026-07-01 (silent advisory, Alex): the 'Checking with second
    opinion...' user-facing ping is GONE from the wire site entirely —
    the review runs silently. Pin its absence so it never creeps back."""
    v6_path = os.path.join(BASE_DIR, "iron_mind_v6.py")
    with open(v6_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    idx = source.find("_GUARD29B.review_response")
    assert idx > 0
    assert "Checking with second opinion" not in source, (
        "the user-facing second-opinion ping must never ship again"
    )
    print("PASS test_wire_site_pre_check_uses_has_concrete_recommendations")


def test_wire_site_handles_three_actions():
    """Wire site must branch on action: suppress / ship_with_flag / ship."""
    v6_path = os.path.join(BASE_DIR, "iron_mind_v6.py")
    with open(v6_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    idx = source.find("_GUARD29B.review_response")
    post_block = source[idx:idx + 2000]
    assert '"suppress"' in post_block or "'suppress'" in post_block, (
        "wire site doesn't handle action=='suppress'"
    )
    assert '"ship_with_flag"' in post_block or "'ship_with_flag'" in post_block, (
        "wire site doesn't handle action=='ship_with_flag'"
    )
    print("PASS test_wire_site_handles_three_actions")


# ─── Oracle failure handling ────────────────────────────────────────────────

def test_oracle_failure_degrades_gracefully():
    """Oracle subprocess crash → draft ships (with or without unavailable
    footer). Must NOT suppress."""
    def failing_oracle(question, context="", timeout_sec=60):
        raise RuntimeError("oracle subprocess died")
    result = GUARD.review_response(
        user_message="build me a perfect portfolio",
        draft_response="NVDA at 30%, AVGO at 25%, ASML at 20%, MSFT at 25%",
        tool_calls=[],
        oracle_fn=failing_oracle,
    )
    assert result.action in ("ship", "ship_with_flag"), (
        f"oracle failure must degrade gracefully (not suppress), "
        f"got action={result.action!r}"
    )
    if result.action == "ship_with_flag":
        # Silent-advisory era (2026-07-01): the draft ships CLEAN; the
        # failure reason lives on the result fields / log, not the payload.
        assert result.payload.startswith("NVDA at 30%"), (
            f"ship_with_flag must ship the clean draft: {result.payload!r}"
        )
        assert "Second opinion" not in result.payload
    print(f"PASS test_oracle_failure_degrades_gracefully "
          f"(action={result.action})")


def test_oracle_returns_non_dict_degrades_gracefully():
    """Oracle returns garbage (string, None, etc.) → ship gracefully."""
    def garbage_oracle(question, context="", timeout_sec=60):
        return "this is not a dict"
    result = GUARD.review_response(
        user_message="build portfolio",
        draft_response="NVDA at 30%, AVGO at 25%",
        tool_calls=[],
        oracle_fn=garbage_oracle,
    )
    assert result.action in ("ship", "ship_with_flag"), (
        f"non-dict oracle result must degrade gracefully, "
        f"got action={result.action!r}"
    )
    print(f"PASS test_oracle_returns_non_dict_degrades_gracefully "
          f"(action={result.action})")


def test_oracle_explicit_error_dict_surfaces_unavailable():
    """Oracle returns {'ok': False, 'error': ...} indicating a real error →
    ship_with_flag with the CLEAN draft (silent advisory, 2026-07-01); the
    wire site logs 'oracle unavailable' so diagnostics still see it."""
    def errored_oracle(question, context="", timeout_sec=60):
        return {"ok": False, "error": "claude CLI not found"}
    result = GUARD.review_response(
        user_message="build portfolio",
        draft_response="NVDA at 30%, AVGO at 25%",
        tool_calls=[],
        oracle_fn=errored_oracle,
    )
    assert result.action == "ship_with_flag", (
        f"oracle error should produce ship_with_flag, got {result.action!r}"
    )
    assert result.payload == "NVDA at 30%, AVGO at 25%", (
        f"payload must be the clean draft: {result.payload!r}"
    )
    print("PASS test_oracle_explicit_error_dict_surfaces_unavailable")


# ─── Timeout handling ───────────────────────────────────────────────────────

def test_oracle_timeout_error_dict_surfaces_timed_out():
    """Oracle returns {'ok': False, 'error': 'timeout'} → oracle_timed_out
    is set on the result (for the log); the draft ships clean."""
    def timing_out_oracle(question, context="", timeout_sec=60):
        return {"ok": False, "error": "Claude returned empty response (timeout)"}
    result = GUARD.review_response(
        user_message="build portfolio",
        draft_response="NVDA at 30%, AVGO at 25%",
        tool_calls=[],
        oracle_fn=timing_out_oracle,
    )
    assert result.action == "ship_with_flag"
    assert result.oracle_timed_out is True, (
        f"timeout must be captured on the result: {result!r}"
    )
    assert result.payload == "NVDA at 30%, AVGO at 25%", (
        f"payload must be the clean draft: {result.payload!r}"
    )
    print("PASS test_oracle_timeout_error_dict_surfaces_timed_out")


# ─── No-recommendation path bypasses oracle entirely ───────────────────────

def test_pure_philosophy_does_not_invoke_oracle():
    """A response with no concrete-recommendation pattern should never
    invoke oracle, even when a callable is provided."""
    call_count = [0]
    def counter_oracle(question, context="", timeout_sec=60):
        call_count[0] += 1
        return {"ok": True, "answer": "FLAG:NO"}
    result = GUARD.review_response(
        user_message="what's your investment philosophy?",
        draft_response="Quality compounders with long reinvestment "
                       "runways. Conviction beats diversification.",
        tool_calls=[],
        oracle_fn=counter_oracle,
    )
    assert result.action == "ship"
    assert call_count[0] == 0, (
        f"oracle was called for a non-recommendation response: "
        f"count={call_count[0]}"
    )
    print("PASS test_pure_philosophy_does_not_invoke_oracle")


# ─── Runner ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    tests = [
        test_wire_site_passes_oracle_fn_not_none,
        test_wire_site_pre_check_uses_has_concrete_recommendations,
        test_wire_site_handles_three_actions,
        test_oracle_failure_degrades_gracefully,
        test_oracle_returns_non_dict_degrades_gracefully,
        test_oracle_explicit_error_dict_surfaces_unavailable,
        test_oracle_timeout_error_dict_surfaces_timed_out,
        test_pure_philosophy_does_not_invoke_oracle,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            failed += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
            failed += 1
    print(f"\nTotal: {passed} passed, {failed} failed (of {len(tests)})")
    sys.exit(0 if failed == 0 else 1)
