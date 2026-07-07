"""
tests/test_step22d_scope_and_isolation.py -- Step 22D regression suite.

Locks in the Step 22D fixes:

  - Scope gate now requires POSITIVE phrase match (not "<=30 chars OR
    known phrase"). The 22C heuristic let short non-reply messages
    like "hello", "thanks", "ok cool" trigger the interpreter,
    producing the 2026-05-25 15:30 PT post-restart hijack.
  - The broker state file is injectable per the 22D F4 closure;
    decorator tests must NOT pollute production data/pending_dispatch.json.

Tests (8):
  1. test_short_non_reply_message_bypasses_broker     ("hello")
  2. test_short_yes_reply_passes_gate                 ("yes" + variants)
  3. test_short_no_reply_passes_gate                  ("no" + variants)
  4. test_short_details_reply_passes_gate             ("details" + variants)
  5. test_short_abort_undo_replies_pass_gate          ("abort", "undo last fix")
  6. test_random_short_freetext_bypasses              ("thanks", "ok cool", ...)
  7. test_decorator_does_not_write_to_production_state (F4 closure)
  8. test_short_message_with_substring_match          ("yesterday" must NOT match "yes")
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_dispatch_broker as BROKER
import iron_mind_error_handling as EH


# ── helpers ───────────────────────────────────────────────────────────────────

def _recent_pending() -> dict:
    """Build a 2-min-old pending record so the recency check passes."""
    now = datetime.now(BROKER._PACIFIC)
    created = now - timedelta(minutes=2)
    expires = created + timedelta(hours=BROKER._PENDING_EXPIRY_HOURS)
    return {
        "dispatch_id":    "test-step22d-recent",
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


def _isolate_broker_state():
    """Redirect BROKER.PENDING_DISPATCH_FILE to a tempfile."""
    tmp = tempfile.mktemp(suffix=".json")
    orig = BROKER.PENDING_DISPATCH_FILE
    BROKER.PENDING_DISPATCH_FILE = tmp

    def restore():
        BROKER.PENDING_DISPATCH_FILE = orig
        if os.path.exists(tmp):
            os.unlink(tmp)
    return tmp, restore


def _isolate_errors_log():
    """Redirect EH.COWORK_ERRORS_PATH to a tempfile."""
    tmp = tempfile.mktemp(suffix=".jsonl")
    orig = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp

    def restore():
        EH.COWORK_ERRORS_PATH = orig
        if os.path.exists(tmp):
            os.unlink(tmp)
    return tmp, restore


def _reset_dedup():
    with EH._dedup_lock:
        EH._dedup.clear()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: Short non-reply message ("hello") bypasses the broker.
#         This is THE 22D regression case -- the 2026-05-25 15:30 PT
#         hijack happened because "hello" passed the <=30-char heuristic.
# ═════════════════════════════════════════════════════════════════════════════

def test_short_non_reply_message_bypasses_broker():
    pending = _recent_pending()
    assert BROKER.should_interpreter_run("hello", pending) is False, (
        "Step 22D regression: 'hello' (5 chars, not a reply phrase) must "
        "bypass the interpreter. Re-check should_interpreter_run for any "
        "residual length-based heuristic."
    )
    # Cap-variants and punctuated forms also bypass
    assert BROKER.should_interpreter_run("Hello", pending) is False
    assert BROKER.should_interpreter_run("HELLO!", pending) is False
    assert BROKER.should_interpreter_run("hello there", pending) is False
    print("PASS test_short_non_reply_message_bypasses_broker")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: "yes" and variants pass the gate.
# ═════════════════════════════════════════════════════════════════════════════

def test_short_yes_reply_passes_gate():
    pending = _recent_pending()
    for reply in ("yes", "YES", "yes!", "Yes.", "yeah", "yep", "y",
                  "ok", "okay", "go", "ship it", "do it"):
        assert BROKER.should_interpreter_run(reply, pending) is True, (
            f"Expected YES-variant {reply!r} to pass the gate"
        )
    print("PASS test_short_yes_reply_passes_gate")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: "no" and variants pass the gate.
# ═════════════════════════════════════════════════════════════════════════════

def test_short_no_reply_passes_gate():
    pending = _recent_pending()
    for reply in ("no", "NO", "no!", "No.", "nope", "nah", "n",
                  "skip", "cancel", "not now"):
        assert BROKER.should_interpreter_run(reply, pending) is True, (
            f"Expected NO-variant {reply!r} to pass the gate"
        )
    print("PASS test_short_no_reply_passes_gate")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: "details" and variants pass the gate.
# ═════════════════════════════════════════════════════════════════════════════

def test_short_details_reply_passes_gate():
    pending = _recent_pending()
    for reply in ("details", "DETAILS", "details!", "detail",
                  "full trace", "show me", "d", "why"):
        assert BROKER.should_interpreter_run(reply, pending) is True, (
            f"Expected DETAILS-variant {reply!r} to pass the gate"
        )
    print("PASS test_short_details_reply_passes_gate")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: ABORT and UNDO replies pass the gate.
# ═════════════════════════════════════════════════════════════════════════════

def test_short_abort_undo_replies_pass_gate():
    pending = _recent_pending()

    # ABORT: exact + prefix
    assert BROKER.should_interpreter_run("abort", pending) is True
    assert BROKER.should_interpreter_run("ABORT", pending) is True
    assert BROKER.should_interpreter_run("abort everything", pending) is True, (
        "interpret_affirmation special rule: startswith('abort') -> ABORT"
    )
    assert BROKER.should_interpreter_run("halt", pending) is True
    assert BROKER.should_interpreter_run("kill it", pending) is True

    # UNDO: exact + substring
    assert BROKER.should_interpreter_run("undo last fix", pending) is True
    assert BROKER.should_interpreter_run("UNDO", pending) is True
    assert BROKER.should_interpreter_run("roll back the last change", pending) is True, (
        "interpret_affirmation special rule: 'roll back' substring -> UNDO"
    )
    assert BROKER.should_interpreter_run("revert last", pending) is True

    print("PASS test_short_abort_undo_replies_pass_gate")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 6: Random short free-text messages bypass the gate.
#         These are the cases the 22C <=30-char heuristic let through.
# ═════════════════════════════════════════════════════════════════════════════

def test_random_short_freetext_bypasses():
    pending = _recent_pending()
    bypass_phrases = [
        "thanks", "ok cool", "lol", "what's up", "yo",
        "k", "sure thing", "wat", "huh", "interesting",
        # Extras that would have tripped 22C
        "hello there", "hi", "morning", "later", "got it",
    ]
    # Note: "later" is in _AMBIGUOUS_PHRASES, so it MUST pass the gate.
    # Tighten the assert list: only items NOT in any phrase set.
    bypass_phrases_strict = [
        "thanks", "ok cool", "lol", "what's up", "yo",
        "k", "sure thing", "wat", "huh", "interesting",
        "hello there", "hi", "morning", "got it",
    ]
    for phrase in bypass_phrases_strict:
        assert BROKER.should_interpreter_run(phrase, pending) is False, (
            f"Expected free-text {phrase!r} to BYPASS the gate, "
            f"but it triggered. The 22D scope tightening missed it."
        )
    # Sanity: "later" IS a known ambiguous phrase, so it does pass the gate.
    assert BROKER.should_interpreter_run("later", pending) is True, (
        "'later' is in _AMBIGUOUS_PHRASES; the gate should let it through "
        "so the interpreter can return None and the broker can clarify."
    )
    print("PASS test_random_short_freetext_bypasses")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 7: Decorator does not write to production broker state (F4 closure).
# ═════════════════════════════════════════════════════════════════════════════

def test_decorator_does_not_write_to_production_state():
    """The 22D structural fix for F4: when a test triggers the decorator,
    the broker's store_pending_dispatch call must land on the tempfile,
    NOT on production data/pending_dispatch.json.
    """
    # Snapshot production state BEFORE the test
    prod_path = os.path.join(BASE_DIR, "data", "pending_dispatch.json")
    pre_exists = os.path.exists(prod_path)
    pre_mtime = os.path.getmtime(prod_path) if pre_exists else None
    pre_contents = None
    if pre_exists:
        with open(prod_path, encoding="utf-8") as f:
            pre_contents = f.read()

    # Isolate broker + EH state, then trigger the decorator
    eh_tmp, eh_restore = _isolate_errors_log()
    broker_tmp, broker_restore = _isolate_broker_state()
    EH.init(lambda *a, **kw: None)  # silent tg
    _reset_dedup()
    try:
        @EH.suppress_user_traceback("step22d_isolation_test")
        def will_raise():
            raise ValueError("synthetic for F4 closure test")

        will_raise()

        # The tempfile MUST have received the pending dispatch.
        assert os.path.exists(broker_tmp), (
            "Broker tempfile not created -- store_pending_dispatch "
            "didn't fire, OR didn't write to the injected path."
        )
        with open(broker_tmp, encoding="utf-8") as f:
            tmp_record = json.load(f)
        assert tmp_record.get("component") == "step22d_isolation_test"
        assert tmp_record.get("exception_type") == "ValueError"

        # Production state MUST be untouched.
        if pre_exists:
            assert os.path.exists(prod_path), (
                "Production pending_dispatch.json was DELETED by the test"
            )
            assert os.path.getmtime(prod_path) == pre_mtime, (
                "Production pending_dispatch.json was MODIFIED by the test "
                "-- F4 closure failed; broker isolation isn't covering "
                "store_pending_dispatch."
            )
            with open(prod_path, encoding="utf-8") as f:
                assert f.read() == pre_contents, (
                    "Production pending_dispatch.json contents changed"
                )
        else:
            assert not os.path.exists(prod_path), (
                "Test CREATED production pending_dispatch.json -- F4 "
                "closure failed; broker isolation isn't covering "
                "store_pending_dispatch."
            )
    finally:
        broker_restore()
        eh_restore()
    print("PASS test_decorator_does_not_write_to_production_state")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 8: "yesterday" must NOT match "yes" (exact-match avoids substring trap).
# ═════════════════════════════════════════════════════════════════════════════

def test_short_message_with_substring_match():
    """Edge case the user's spec explicitly called out: if the gate used
    naive substring match (`phrase in lowered`), "yesterday I had a
    meeting" would match "yes" and trigger the interpreter. The 22D
    implementation uses exact match (after lower + strip trailing
    punctuation) which avoids this entire class of false positive
    without needing word-boundary regex.

    This test locks the behavior so a future refactor to "substring
    or word-boundary match" can't silently regress it.
    """
    pending = _recent_pending()

    # Each of these contains a known phrase as a substring but is NOT
    # the exact phrase. They MUST bypass.
    substring_traps = [
        ("yesterday I had a meeting",   "yes"),
        ("notepad is my favorite tool", "n"),
        ("the google search worked",    "go"),
        ("prefix this with X",          "fix"),
        ("we're doing a stockbroker review", "ok"),
        ("dispatcher logs are clean",   "dispatch"),
        ("can you analyze this?",       "y"),    # contains 'y'
        ("dynamite explosive analysis", "d"),    # contains 'd'
    ]
    for msg, trapped_phrase in substring_traps:
        result = BROKER.should_interpreter_run(msg, pending)
        assert result is False, (
            f"Substring trap fired: {msg!r} matched {trapped_phrase!r} "
            f"via substring instead of exact-match. The gate has "
            f"regressed to substring matching. Re-check "
            f"should_interpreter_run."
        )
    print("PASS test_short_message_with_substring_match")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_short_non_reply_message_bypasses_broker,
        test_short_yes_reply_passes_gate,
        test_short_no_reply_passes_gate,
        test_short_details_reply_passes_gate,
        test_short_abort_undo_replies_pass_gate,
        test_random_short_freetext_bypasses,
        test_decorator_does_not_write_to_production_state,
        test_short_message_with_substring_match,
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
