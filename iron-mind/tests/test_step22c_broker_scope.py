"""
tests/test_step22c_broker_scope.py — Step 22C regression suite.

Locks in the Step 22C scope gate that prevents the dispatch broker
from hijacking incoming messages:

  - slash commands (e.g. /errors) bypass the interpreter
  - scheduled-task wrapped prompts (e.g. "[Task: name] ...") bypass
  - long free-text messages bypass
  - pending dispatches older than 30 minutes auto-expire on read
  - genuine YES replies to a recent dispatch still authorize

Tests target the pure gate function `should_interpreter_run` and the
auto-expiry inside `get_pending_dispatch` rather than the full
agent_chat handler path. The gate is the load-bearing piece; testing
the handler end-to-end would require mocking Gemini and is brittle.
A wiring assertion at the bottom of test_slash_commands_bypass_broker
confirms iron_mind_v6.py actually calls the gate at the broker site.

Tests (5 + 1 wiring assertion):
  1. test_slash_commands_bypass_broker
  2. test_scheduled_task_output_bypasses_broker
  3. test_long_free_text_bypasses_broker
  4. test_pending_dispatch_auto_expires
  5. test_clear_yes_to_recent_dispatch_still_works
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_dispatch_broker as BROKER


# ── helpers ───────────────────────────────────────────────────────────────────

def _make_pending(minutes_ago: int = 0) -> dict:
    """Build a pending-dispatch record dated `minutes_ago` from now."""
    now = datetime.now(BROKER._PACIFIC)
    created = now - timedelta(minutes=minutes_ago)
    expires = created + timedelta(hours=BROKER._PENDING_EXPIRY_HOURS)
    return {
        "dispatch_id":    "test-step22c-" + str(minutes_ago),
        "created_at":     created.isoformat(timespec="seconds"),
        "expires_at":     expires.isoformat(timespec="seconds"),
        "source":         "cowork_errors",
        "component":      "test_component",
        "exception_type": "RuntimeError",
        "reason":         "synthetic for scope tests",
        "proposed_fix":   None,
        "proposed_files": [],
        "smoke_test":     "",
        "error_record":   {},
        "scope_ok":       True,
    }


def _isolate_pending_file():
    """Redirect BROKER.PENDING_DISPATCH_FILE to a tempfile so we never
    touch the real production state. Returns (tmp_path, restore_fn)."""
    tmp = tempfile.mktemp(suffix=".json")
    orig = BROKER.PENDING_DISPATCH_FILE
    BROKER.PENDING_DISPATCH_FILE = tmp

    def restore():
        BROKER.PENDING_DISPATCH_FILE = orig
        if os.path.exists(tmp):
            os.unlink(tmp)
    return tmp, restore


def _write_pending(record: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(record, f)


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: Slash commands bypass the broker interpreter.
# ═════════════════════════════════════════════════════════════════════════════

def test_slash_commands_bypass_broker():
    pending = _make_pending(minutes_ago=2)  # fresh — would otherwise trigger

    # Plain slash command
    assert BROKER.should_interpreter_run("/errors", pending) is False, (
        "Slash command '/errors' must bypass the interpreter"
    )
    # Slash command with arguments
    assert BROKER.should_interpreter_run("/errors 50", pending) is False
    assert BROKER.should_interpreter_run("/dispatch_log", pending) is False
    assert BROKER.should_interpreter_run("/help me with something", pending) is False

    # WIRING CHECK (updated 2026-06-09): the STEP 18 Cowork approval
    # interpreter was deliberately RETIRED from iron_mind_v6.py in commit
    # 507b657 (it depended on the never-built iron_mind_collab and ran dead
    # code on every chat turn). The gate function lives on here as a tested
    # pure function, but v6 must no longer carry ANY un-gated
    # interpret_affirmation call -- the only acceptable states are "gated"
    # or "fully removed", never "present and un-gated".
    v6_path = os.path.join(BASE_DIR, "iron_mind_v6.py")
    with open(v6_path, encoding="utf-8") as f:
        src = f.read()
    if "interpret_affirmation(" in src:
        assert "should_interpreter_run(" in src, (
            "iron_mind_v6.py calls interpret_affirmation() without gating it "
            "through should_interpreter_run() — the Step 22C gate is bypassed."
        )
        bare_pattern = re.compile(
            r"if\s+_s18_pending\s*:\s*\n\s*_s18_intent\s*=\s*"
            r"_BROKER18\.interpret_affirmation"
        )
        assert not bare_pattern.search(src), (
            "Found an un-gated interpret_affirmation call after `if _s18_pending:` "
            "in iron_mind_v6.py — the Step 22C gate is bypassed at that site."
        )

    print("PASS test_slash_commands_bypass_broker")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: Scheduled-task / cron-wrapped prompts bypass the broker.
# ═════════════════════════════════════════════════════════════════════════════

def test_scheduled_task_output_bypasses_broker():
    pending = _make_pending(minutes_ago=2)

    task_inputs = [
        "[Task: goal_executor_advance] Advance the next goal step.",
        "[Task: morning_brief] Generate the brief.",
        "[Cron: weekly_summary] Weekly numbers please.",
    ]
    for msg in task_inputs:
        assert BROKER.should_interpreter_run(msg, pending) is False, (
            f"Scheduled-task wrapped prompt must bypass: {msg!r}"
        )
    print("PASS test_scheduled_task_output_bypasses_broker")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: Long free-text messages bypass the broker.
# ═════════════════════════════════════════════════════════════════════════════

def test_long_free_text_bypasses_broker():
    pending = _make_pending(minutes_ago=2)

    long_msg = (
        "fetch records from a Supabase table called "
        "nonexistent_table_xyz_step22 and tell me what columns it has "
        "and whether any rows exist matching status=active"
    )
    assert len(long_msg) > 30, f"Test setup expects >30-char msg, got {len(long_msg)}"
    assert BROKER.should_interpreter_run(long_msg, pending) is False, (
        f"Long free-text ({len(long_msg)} chars) must bypass: {long_msg!r}"
    )

    # 200-char message per spec
    very_long = "x " * 100  # 200 chars
    assert BROKER.should_interpreter_run(very_long, pending) is False

    print("PASS test_long_free_text_bypasses_broker")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: Pending older than 30 minutes auto-expires on read.
# ═════════════════════════════════════════════════════════════════════════════

def test_pending_dispatch_auto_expires():
    tmp, restore = _isolate_pending_file()
    try:
        # Seed a 45-min-old pending — older than _AUTO_EXPIRE_MINUTES (30)
        # but well within the legacy 24h expires_at window
        stale = _make_pending(minutes_ago=45)
        _write_pending(stale, tmp)
        assert os.path.exists(tmp)

        # Reading should auto-clear it
        result = BROKER.get_pending_dispatch()
        assert result is None, (
            f"45-min-old pending should auto-expire, got: {result!r}"
        )
        # And the file should be removed
        assert not os.path.exists(tmp), (
            "Auto-expiry should have cleared the pending file from disk"
        )

        # Defense in depth: even on the gate, a 45-min-old pending would
        # fail the recency check (which uses _INTERPRETER_RECENCY_MINUTES = 10).
        # Re-seed to verify the gate also says no.
        _write_pending(stale, tmp)
        assert BROKER.should_interpreter_run("YES", stale) is False, (
            "Gate must reject pending older than 10 minutes even if file "
            "still exists between checks"
        )
    finally:
        restore()
    print("PASS test_pending_dispatch_auto_expires")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: A clear YES to a recent dispatch still authorizes.
#         (Regression: don't over-tighten and break legitimate replies.)
# ═════════════════════════════════════════════════════════════════════════════

def test_clear_yes_to_recent_dispatch_still_works():
    tmp, restore = _isolate_pending_file()
    try:
        fresh = _make_pending(minutes_ago=2)
        _write_pending(fresh, tmp)

        # Read still returns it (under both expiry windows)
        p = BROKER.get_pending_dispatch()
        assert p is not None, "Fresh 2-min-old pending must be readable"
        assert p["dispatch_id"] == "test-step22c-2"

        # The gate passes a "YES" reply
        assert BROKER.should_interpreter_run("YES", p) is True
        assert BROKER.should_interpreter_run("yes", p) is True
        assert BROKER.should_interpreter_run("DISPATCH DIAGNOSTIC", p) is True
        assert BROKER.should_interpreter_run("no", p) is True
        assert BROKER.should_interpreter_run("details", p) is True

        # The interpreter then classifies "YES" as the YES intent
        assert BROKER.interpret_affirmation("YES") == "YES"
        assert BROKER.interpret_affirmation("yes") == "YES"
        assert BROKER.interpret_affirmation("no") == "NO"
        assert BROKER.interpret_affirmation("details") == "DETAILS"
        assert BROKER.interpret_affirmation("dispatch diagnostic") == "YES"

        # And the file is still there — the broker only clears on actual
        # dispatch, not on read of a fresh record.
        assert os.path.exists(tmp), "Fresh pending should not be cleared on read"
    finally:
        restore()
    print("PASS test_clear_yes_to_recent_dispatch_still_works")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_slash_commands_bypass_broker,
        test_scheduled_task_output_bypasses_broker,
        test_long_free_text_bypasses_broker,
        test_pending_dispatch_auto_expires,
        test_clear_yes_to_recent_dispatch_still_works,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            import traceback as _tb
            print(f"FAIL {t.__name__}: {e}")
            _tb.print_exc()
            failed += 1
    print(f"\nResults: {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
