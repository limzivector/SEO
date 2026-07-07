"""
tests/test_traceback_suppression.py — Step 7.7 (with Step 22B reconciliation)
Regression tests for Telegram traceback suppression.

Tests:
  1. test_nameerror_does_not_leak_to_tg
  2. test_replay_2026_05_24_12_02_pm_incident
  3. test_unknown_exception_falls_back_safely
  4. test_dedup_suppresses_after_threshold
  5. test_intentional_error_messages_not_double_wrapped
  6. test_errors_command_returns_recent_entries

2026-05-25 Step 22B note:
  Pre-22B these tests asserted that the exception class name (e.g.
  "NameError", "VeryCustomException") must NOT appear in the Telegram
  message — the Step 7.7 policy was "never expose Python internals."

  Step 22B consolidates the Step 7 English summary with the Step 18
  dispatch surface into ONE message whose header is, by design,
  `[error] <component>: <error_class>`. The class name is now
  intentionally visible because Alex needs it for triage and because
  the Step 18 surface already exposed it.

  The "class name leaked" assertions in tests 1 and 3 have been
  removed accordingly. All other safety properties — no raw
  traceback, no file paths, no exception MESSAGE (which can leak
  paths/keys/SQL) — remain enforced.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_error_handling as EH
import iron_mind_dispatch_broker as BROKER  # Step 22D: for broker state isolation


# ── helpers ────────────────────────────────────────────────────────────────────

def _make_tmp_errors(entries: list) -> str:
    """Write a temp cowork_errors.jsonl and return path."""
    tmp = tempfile.mktemp(suffix=".jsonl")
    with open(tmp, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")
    return tmp


def _reset_dedup():
    """Clear the dedup counter between tests."""
    with EH._dedup_lock:
        EH._dedup.clear()


def _isolate_broker_state():
    """Step 22D F4 closure: redirect BROKER.PENDING_DISPATCH_FILE to a
    tempfile so the decorator's broker.store_pending_dispatch() call lands
    on the tempfile and not on production data/pending_dispatch.json.

    Returns (tmp_path, restore_fn). Add this to any test that triggers an
    exception inside a function decorated with EH.suppress_user_traceback.
    Without it the test seeds real broker state that haunts the next
    agent_chat call (the original 2026-05-25 14:54 PT outage).
    """
    tmp = tempfile.mktemp(suffix=".json")
    orig = BROKER.PENDING_DISPATCH_FILE
    BROKER.PENDING_DISPATCH_FILE = tmp

    def restore():
        BROKER.PENDING_DISPATCH_FILE = orig
        if os.path.exists(tmp):
            os.unlink(tmp)
    return tmp, restore


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 1: NameError does not leak to Telegram
# ═══════════════════════════════════════════════════════════════════════════════

def test_nameerror_does_not_leak_to_tg():
    tg_calls = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err = tempfile.mktemp(suffix=".jsonl")
    orig_path = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp_err
    broker_tmp, broker_restore = _isolate_broker_state()  # Step 22D F4 closure
    _reset_dedup()

    try:
        @EH.suppress_user_traceback("dossier")
        def bad_fn():
            raise NameError("SEC is not defined")

        result = bad_fn()

        # tg_send was called
        assert len(tg_calls) == 1, f"Expected 1 tg call, got {len(tg_calls)}"
        msg = tg_calls[0]

        # No raw traceback in tg message
        assert "Traceback" not in msg, "Raw traceback leaked to Telegram"
        assert "File " not in msg, "Stack frame leaked to Telegram"
        # Step 22B: class name in `[error] component: NameError` header is
        # now intentional (see module docstring). The assertion that used
        # to forbid "NameError" appearing has been removed.

        # Human-readable content present
        assert "dossier" in msg.lower() or "internal" in msg.lower(), \
            f"No component name or 'internal' in message: {msg!r}"

        # Full traceback IS in the log file
        assert os.path.exists(tmp_err), "cowork_errors.jsonl not created"
        with open(tmp_err) as f:
            record = json.loads(f.read().strip())
        assert "NameError" in record["exception_type"]
        assert "SEC is not defined" in record["exception_msg"]
        assert "Traceback" in record["traceback"] or len(record["traceback"]) > 10

        # Structured result returned
        assert result["ok"] is False
        assert result["error"] == "internal error logged"

        print("PASS test_nameerror_does_not_leak_to_tg")
    finally:
        EH.COWORK_ERRORS_PATH = orig_path
        if os.path.exists(tmp_err):
            os.unlink(tmp_err)
        broker_restore()


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 2: Replay the 2026-05-24 12:02 PM SPGI incident
# ═══════════════════════════════════════════════════════════════════════════════

def test_replay_2026_05_24_12_02_pm_incident():
    """
    On 2026-05-24 12:02 PM, Alex received:
        SPGI dossier failed: compounder_score crashed: NameError: name 'SEC' is not defined
        Traceback (most recent call last):
          File "C:\\Users\\alexb\\IronMind\\iron_mind_dossier.py", line 3030, in dossier
          ...

    With suppress_user_traceback, Alex should have received:
        "dossier: Internal code error — a function was missing a reference. Logged for diagnosis."
    """
    tg_calls = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err = tempfile.mktemp(suffix=".jsonl")
    orig_path = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp_err
    broker_tmp, broker_restore = _isolate_broker_state()  # Step 22D F4 closure
    _reset_dedup()

    try:
        @EH.suppress_user_traceback("dossier")
        def compounder_score_stub(ticker):
            # Exact error from the incident
            raise NameError("name 'SEC' is not defined")

        result = compounder_score_stub("SPGI")

        assert len(tg_calls) == 1
        msg = tg_calls[0]

        # No traceback in the message
        assert "Traceback (most recent call last)" not in msg, \
            f"Traceback leaked: {msg!r}"
        assert "File " not in msg, f"Stack frame in message: {msg!r}"
        assert "iron_mind_dossier.py" not in msg, f"File path in message: {msg!r}"

        # English summary present
        assert "dossier" in msg, f"Component name missing: {msg!r}"
        assert "internal" in msg.lower() or "code error" in msg.lower(), \
            f"No English summary in message: {msg!r}"
        assert "Logged" in msg or "logged" in msg, \
            f"No 'Logged' reference in message: {msg!r}"

        print("PASS test_replay_2026_05_24_12_02_pm_incident")
    finally:
        EH.COWORK_ERRORS_PATH = orig_path
        if os.path.exists(tmp_err):
            os.unlink(tmp_err)
        broker_restore()


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 3: Unknown exception falls back to generic message
# ═══════════════════════════════════════════════════════════════════════════════

def test_unknown_exception_falls_back_safely():
    class VeryCustomException(Exception):
        pass

    tg_calls = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err = tempfile.mktemp(suffix=".jsonl")
    orig_path = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp_err
    broker_tmp, broker_restore = _isolate_broker_state()  # Step 22D F4 closure
    _reset_dedup()

    try:
        @EH.suppress_user_traceback("sentinel_probe")
        def bad():
            raise VeryCustomException("something very custom happened")

        result = bad()

        assert len(tg_calls) == 1
        msg = tg_calls[0]

        # Step 22B: class name in `[error] component: VeryCustomException`
        # header is now intentional (see module docstring). The assertion
        # that used to forbid "VeryCustomException" appearing has been
        # removed.

        # Exception MESSAGE still NOT in user message (this is the security-
        # critical one — exc messages can carry file paths, embedded keys,
        # and SQL fragments). The Step 22B consolidation explicitly avoids
        # str(exc) and uses EXCEPTION_TO_ENGLISH / _FALLBACK_ENGLISH only.
        assert "something very custom happened" not in msg, \
            f"Exception message leaked: {msg!r}"

        # Generic fallback used
        assert "Internal error" in msg or "internal" in msg.lower(), \
            f"No generic fallback in message: {msg!r}"

        print("PASS test_unknown_exception_falls_back_safely")
    finally:
        EH.COWORK_ERRORS_PATH = orig_path
        if os.path.exists(tmp_err):
            os.unlink(tmp_err)
        broker_restore()


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 4: Dedup suppresses after threshold
# ═══════════════════════════════════════════════════════════════════════════════

def test_dedup_suppresses_after_threshold():
    tg_calls = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err = tempfile.mktemp(suffix=".jsonl")
    orig_path = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp_err
    broker_tmp, broker_restore = _isolate_broker_state()  # Step 22D F4 closure
    _reset_dedup()

    try:
        @EH.suppress_user_traceback("scheduler")
        def looping_task():
            raise ValueError("loop error")

        # Fire 15 times within a few seconds
        for _ in range(15):
            looping_task()

        # Should be exactly 2 tg_send calls:
        # 1st: normal English summary (first occurrence)
        # 10th: loop alert (threshold crossed)
        assert len(tg_calls) == 2, \
            f"Expected 2 tg calls (first + loop alert), got {len(tg_calls)}: {tg_calls}"

        # First message: English summary
        assert "Traceback" not in tg_calls[0], "Traceback in first message"

        # Second message: loop alert
        loop_msg = tg_calls[1]
        assert "10+" in loop_msg or "loop" in loop_msg.lower(), \
            f"Loop alert missing: {loop_msg!r}"
        assert "scheduler" in loop_msg, f"Component missing from loop alert: {loop_msg!r}"

        # All 15 logged to file
        with open(tmp_err) as f:
            lines = [l for l in f if l.strip()]
        assert len(lines) == 15, \
            f"Expected 15 log entries, got {len(lines)}"

        print("PASS test_dedup_suppresses_after_threshold")
    finally:
        EH.COWORK_ERRORS_PATH = orig_path
        if os.path.exists(tmp_err):
            os.unlink(tmp_err)
        broker_restore()


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 5: Intentional error messages not double-wrapped
# ═══════════════════════════════════════════════════════════════════════════════

def test_intentional_error_messages_not_double_wrapped():
    """
    A function that already handles its own exceptions (INTENTIONAL_ERROR_MSG)
    and is also decorated with suppress_user_traceback:
      - if the inner handler catches the exception and returns normally,
        the decorator never fires (no double-send)
      - if a different exception escapes the inner handler,
        the decorator catches it once (single send)
    """
    tg_calls = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err = tempfile.mktemp(suffix=".jsonl")
    orig_path = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp_err
    broker_tmp, broker_restore = _isolate_broker_state()  # Step 22D F4 closure
    _reset_dedup()

    try:
        # Case A: inner handler fully catches the exception → decorator never fires
        @EH.suppress_user_traceback("weekly_brief")
        def fn_with_inner_handler():
            try:
                raise KeyError("missing_field")
            except KeyError:
                # Inner handler returns a friendly structured result
                return {"ok": False, "error": "field missing — briefing skipped"}

        result_a = fn_with_inner_handler()
        assert result_a["ok"] is False
        assert result_a["error"] == "field missing — briefing skipped"
        assert len(tg_calls) == 0, \
            f"Decorator should NOT fire when inner handler catches: {tg_calls}"

        # Case B: inner handler catches DIFFERENT exception, different one escapes
        @EH.suppress_user_traceback("weekly_brief")
        def fn_partial_inner():
            try:
                raise KeyError("x")
            except KeyError:
                pass  # caught
            raise RuntimeError("unexpected escape")  # this escapes to decorator

        result_b = fn_partial_inner()
        assert result_b["ok"] is False
        assert len(tg_calls) == 1, \
            f"Decorator should fire exactly once for escaped exception: {tg_calls}"
        # No traceback in the message
        assert "Traceback" not in tg_calls[0]

        print("PASS test_intentional_error_messages_not_double_wrapped")
    finally:
        EH.COWORK_ERRORS_PATH = orig_path
        if os.path.exists(tmp_err):
            os.unlink(tmp_err)
        broker_restore()


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 6: /errors command returns recent entries (no traceback)
# ═══════════════════════════════════════════════════════════════════════════════

def test_errors_command_returns_recent_entries():
    tmp_err = _make_tmp_errors([
        {
            "timestamp": f"2026-05-24T14:{i:02d}:00-07:00",
            "component": f"component_{i}",
            "exception_type": "NameError",
            "exception_msg": f"name 'X{i}' is not defined",
            "traceback": f"Traceback (most recent call last):\n  File 'x.py', line {i}",
            "args_repr": "()",
            "kwargs_repr": "{}",
            "user_visible_summary": f"component_{i}: Internal code error. Logged.",
        }
        for i in range(25)
    ])
    orig_path = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp_err

    try:
        # Default /errors — should return last 20
        output = EH.handle_errors_command("/errors")
        lines = output.split("\n")
        # Header + 20 data lines
        data_lines = [l for l in lines if "|" in l]
        assert len(data_lines) == 20, \
            f"Expected 20 data lines, got {len(data_lines)}"

        # No traceback content in output
        assert "Traceback" not in output, "Raw traceback in /errors output"
        assert "File 'x.py'" not in output, "Stack frame in /errors output"

        # /errors 5 — should return last 5
        output5 = EH.handle_errors_command("/errors 5")
        data_lines_5 = [l for l in output5.split("\n") if "|" in l]
        assert len(data_lines_5) == 5, \
            f"Expected 5 data lines for /errors 5, got {len(data_lines_5)}"

        # /errors 100 — capped at 50
        output50 = EH.handle_errors_command("/errors 100")
        data_lines_50 = [l for l in output50.split("\n") if "|" in l]
        assert len(data_lines_50) == 25, \
            f"Expected 25 data lines (cap 50, only 25 entries), got {len(data_lines_50)}"

        # Each row has timestamp, component, exception_type, summary
        first_row = data_lines[0]
        assert "NameError" in first_row, f"Exception type missing from row: {first_row}"
        assert "component_" in first_row, f"Component missing from row: {first_row}"

        print(f"PASS test_errors_command_returns_recent_entries "
              f"(20 default, 5 with arg, 25 with cap=50)")
    finally:
        EH.COWORK_ERRORS_PATH = orig_path
        if os.path.exists(tmp_err):
            os.unlink(tmp_err)


# ═══════════════════════════════════════════════════════════════════════════════
# Runner
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_nameerror_does_not_leak_to_tg,
        test_replay_2026_05_24_12_02_pm_incident,
        test_unknown_exception_falls_back_safely,
        test_dedup_suppresses_after_threshold,
        test_intentional_error_messages_not_double_wrapped,
        test_errors_command_returns_recent_entries,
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
