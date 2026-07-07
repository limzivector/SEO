"""
tests/test_step22_error_handling_init.py — Step 22 regression suite

Locks in the Architect-of-Iron-Mind fix to the error_handling boot
init-order bug (iron_mind_v6.py:1886). The fix replaces an eager
reference:

    ERR_HANDLING.init(tg_send)            # BROKEN — tg_send undefined at boot

with a lazy lambda that resolves tg_send via module globals at call time:

    ERR_HANDLING.init(lambda *_a, **_kw: tg_send(*_a, **_kw))   # FIXED

The most important new test is test_lazy_tg_send_callable_at_runtime,
which verifies the structural property that makes the fix correct:
the lambda captures tg_send by NAME (looked up at call time), not by
VALUE (looked up at lambda-creation time).

Tests (8):
  1. test_error_handling_module_imports_cleanly
  2. test_suppress_decorator_registered
  3. test_lazy_tg_send_callable_at_runtime
  4. test_decorator_catches_exception
  5. test_decorator_logs_to_cowork_errors
  6. test_errors_command_returns_recent
  7. test_module_loads_at_boot
  8. test_decorator_sends_single_consolidated_message   (Step 22B regression)
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import textwrap

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_error_handling as EH
import iron_mind_dispatch_broker as BROKER  # Step 22D: for state-file isolation


# ── helpers ───────────────────────────────────────────────────────────────────

def _reset_dedup():
    """Clear the dedup counter between tests so the first tg call always fires."""
    with EH._dedup_lock:
        EH._dedup.clear()


def _isolate_errors_log():
    """Redirect EH's cowork_errors path AND broker's pending_dispatch path
    to tempfiles. Returns (tmp_path, restore_fn).

    The returned tmp_path is the EH cowork_errors tempfile (callers of this
    helper inspect it for assertion content). The broker pending_dispatch
    tempfile is created, redirected, and cleaned up transparently -- the
    helper does not return it because no existing test reads broker state
    directly; they only need the production file NOT to be written.

    Step 22D F4 closure: the decorator path that the tests exercise calls
    BROKER.store_pending_dispatch() via the Step 22B consolidated branch.
    Without this isolation that write would land on production
    data/pending_dispatch.json and haunt the next agent_chat call.
    """
    eh_tmp = tempfile.mktemp(suffix=".jsonl")
    eh_orig = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = eh_tmp

    broker_tmp = tempfile.mktemp(suffix=".json")
    broker_orig = BROKER.PENDING_DISPATCH_FILE
    BROKER.PENDING_DISPATCH_FILE = broker_tmp

    def restore():
        EH.COWORK_ERRORS_PATH = eh_orig
        if os.path.exists(eh_tmp):
            os.unlink(eh_tmp)
        BROKER.PENDING_DISPATCH_FILE = broker_orig
        if os.path.exists(broker_tmp):
            os.unlink(broker_tmp)
    return eh_tmp, restore


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: Module imports cleanly
# ═════════════════════════════════════════════════════════════════════════════

def test_error_handling_module_imports_cleanly():
    """iron_mind_error_handling.py must import without side-effect errors."""
    # Re-import in a sub-namespace to guarantee a fresh load
    import importlib
    mod = importlib.reload(EH)
    assert mod is not None
    # Required public surface
    assert hasattr(mod, "init")
    assert hasattr(mod, "suppress_user_traceback")
    assert hasattr(mod, "handle_errors_command")
    assert hasattr(mod, "tg_safe_err")
    assert hasattr(mod, "strip_traceback")
    print("PASS test_error_handling_module_imports_cleanly")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: Decorator is callable and wraps functions correctly
# ═════════════════════════════════════════════════════════════════════════════

def test_suppress_decorator_registered():
    assert callable(EH.suppress_user_traceback)

    @EH.suppress_user_traceback("step22_smoke")
    def add(a, b):
        return a + b

    # Decorator does NOT change behaviour for successful calls
    assert add(2, 3) == 5
    # Decorator preserves callable identity well enough for use
    assert callable(add)
    print("PASS test_suppress_decorator_registered")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3 (CRITICAL): Lazy tg_send is resolved at call time, not at lambda
#                   creation time. This is the structural property that
#                   makes the v6.py:1886 fix correct.
# ═════════════════════════════════════════════════════════════════════════════

def test_lazy_tg_send_callable_at_runtime():
    """
    Simulates the v6.py boot order:
        1. error_handling module loaded
        2. ERR_HANDLING.init(lambda *_a, **_kw: tg_send(*_a, **_kw)) runs
           while tg_send is NOT YET defined in the surrounding namespace
        3. ~4,300 lines later, def tg_send(...) executes
        4. Later still, an exception fires inside a decorator wrapper,
           which calls the stored lambda — that's when tg_send is finally
           looked up.

    The bug was: the old code passed `tg_send` itself, so Python tried
    to dereference it at step 2 → NameError → except clause swallows →
    boot warning. The lazy lambda defers the lookup to step 4.

    This test verifies that *exact* sequence works end-to-end.
    """
    # Build a synthetic "v6 module" namespace.
    fake_v6_ns: dict = {}

    # STEP 1 + 2 (boot, pre-tg_send): create the lazy lambda inside a
    # namespace where tg_send is undefined. Crucially we use exec() so
    # the lambda closes over fake_v6_ns, not over this test function's
    # local scope. That makes the test faithful to v6.py.
    exec(
        "lazy_tg = lambda *_a, **_kw: tg_send(*_a, **_kw)",
        fake_v6_ns,
    )
    lazy_tg = fake_v6_ns["lazy_tg"]
    assert callable(lazy_tg), "Lazy lambda must be callable"

    # Calling it NOW (with tg_send still undefined) must raise NameError —
    # this is the exact failure mode the eager-binding bug exhibited at
    # boot. It proves the lookup is deferred.
    nameerror_raised = False
    try:
        lazy_tg("call before tg_send exists")
    except NameError as e:
        nameerror_raised = True
        assert "tg_send" in str(e), f"Wrong NameError target: {e!r}"
    assert nameerror_raised, (
        "Lazy lambda should raise NameError when tg_send is undefined — "
        "if this fails, the lambda is closing over an unexpected scope."
    )

    # STEP 3 (post-tg_send): define tg_send in the same namespace, mimicking
    # the late def in v6.py at line ~6241.
    captured: list = []
    fake_v6_ns["tg_send"] = lambda msg, **kw: captured.append(msg)

    # STEP 4: the lambda is the same object, but now resolves tg_send.
    lazy_tg("first message after tg_send defined")
    assert captured == ["first message after tg_send defined"], (
        f"Lazy lambda did not route to the post-hoc tg_send: {captured!r}"
    )

    # End-to-end: feed the same lazy lambda to EH.init and trigger an
    # exception via the real decorator pathway.
    EH.init(lazy_tg)
    tmp_err, restore = _isolate_errors_log()
    _reset_dedup()
    try:
        @EH.suppress_user_traceback("step22_lazy_chain")
        def will_fail():
            raise ValueError("synthetic-step22")

        result = will_fail()
        assert result["ok"] is False
        # Captured should now contain at least the pre-test message plus the
        # exception summary routed via the lazy lambda.
        assert len(captured) >= 2, (
            f"Lazy lambda did not route the exception summary: {captured!r}"
        )
        summary = captured[-1]
        assert "Traceback" not in summary, "Raw traceback leaked through lazy lambda"
        assert ("step22_lazy_chain" in summary
                or "internal" in summary.lower()), (
            f"Summary missing component/English text: {summary!r}"
        )
    finally:
        restore()

    print("PASS test_lazy_tg_send_callable_at_runtime")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: Decorator catches exceptions and returns clean summary
# ═════════════════════════════════════════════════════════════════════════════

def test_decorator_catches_exception():
    tg_calls: list = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err, restore = _isolate_errors_log()
    _reset_dedup()
    try:
        @EH.suppress_user_traceback("step22_catch")
        def kaboom():
            raise RuntimeError("kaboom-internal-details")

        result = kaboom()
        # 1. Structured result returned (NOT raw exception, NOT a re-raise)
        assert isinstance(result, dict), f"Expected dict, got {type(result)}"
        assert result["ok"] is False
        assert result["error"] == "internal error logged"
        assert result["error_class"] == "RuntimeError"

        # 2. Exactly one Telegram call (no double-send, no missed send)
        assert len(tg_calls) == 1, f"Expected 1 tg call, got {tg_calls!r}"

        # 3. No raw traceback in the user-facing summary
        msg = tg_calls[0]
        assert "Traceback" not in msg
        assert "kaboom-internal-details" not in msg, (
            f"Internal exc message leaked: {msg!r}"
        )
        assert "step22_catch" in msg
    finally:
        restore()
    print("PASS test_decorator_catches_exception")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: Decorator persists full traceback to cowork_errors.jsonl
# ═════════════════════════════════════════════════════════════════════════════

def test_decorator_logs_to_cowork_errors():
    EH.init(lambda *a, **kw: None)  # silent tg
    tmp_err, restore = _isolate_errors_log()
    _reset_dedup()
    try:
        @EH.suppress_user_traceback("step22_logging")
        def fail():
            raise KeyError("missing_key_step22")

        fail()
        assert os.path.exists(tmp_err), "cowork_errors.jsonl not created"
        with open(tmp_err, encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        assert len(lines) == 1, f"Expected 1 log entry, got {len(lines)}"
        rec = json.loads(lines[0])
        assert rec["component"] == "step22_logging"
        assert rec["exception_type"] == "KeyError"
        assert "missing_key_step22" in rec["exception_msg"]
        # Traceback IS in the log file (full diagnostic preserved server-side)
        assert ("Traceback" in rec["traceback"]
                or len(rec["traceback"]) > 10), (
            f"Traceback not preserved in log: {rec['traceback']!r}"
        )
        assert "user_visible_summary" in rec
        assert "Traceback" not in rec["user_visible_summary"]
    finally:
        restore()
    print("PASS test_decorator_logs_to_cowork_errors")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 6: /errors command returns recent entries (smoke for handler wiring)
# ═════════════════════════════════════════════════════════════════════════════

def test_errors_command_returns_recent():
    tmp = tempfile.mktemp(suffix=".jsonl")
    seeded = {
        "timestamp": "2026-05-25T09:00:00-07:00",
        "component": "step22_seed",
        "exception_type": "ValueError",
        "exception_msg": "seeded-for-test",
        "traceback": "Traceback (most recent call last):\n  File 'x', line 1",
        "args_repr": "()",
        "kwargs_repr": "{}",
        "user_visible_summary": "step22_seed: Internal validation error. Logged.",
    }
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(seeded) + "\n")
    orig = EH.COWORK_ERRORS_PATH
    EH.COWORK_ERRORS_PATH = tmp
    try:
        out = EH.handle_errors_command("/errors")
        assert "step22_seed" in out, f"Seeded component missing from /errors: {out!r}"
        assert "ValueError" in out, f"Exception type missing from /errors: {out!r}"
        # No raw traceback leakage in the user-facing output
        assert "Traceback" not in out
        assert "File 'x'" not in out
    finally:
        EH.COWORK_ERRORS_PATH = orig
        if os.path.exists(tmp):
            os.unlink(tmp)
    print("PASS test_errors_command_returns_recent")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 7: Boot block in iron_mind_v6.py contains the fixed pattern
#         AND does not still contain the broken pattern.
#
# This is a source-text assertion (not a live-process boot test) — it locks
# in the fix at the line where Architect of Iron Mind applied it, so any
# future revert is caught by CI.
# ═════════════════════════════════════════════════════════════════════════════

def test_module_loads_at_boot():
    """
    2026-06-09 update: the step23 refactor replaced the lazy-lambda fix
    with a structurally simpler one — the import stays early (~v6.py:1887)
    but ERR_HANDLING.init(tg_send) is DEFERRED until after tg_send is
    defined (~v6.py:6657), so the eager reference is now safe. The
    invariant that matters: init is called with tg_send, and that call
    site appears AFTER the def tg_send line in source order.
    """
    v6_path = os.path.join(BASE_DIR, "iron_mind_v6.py")
    assert os.path.exists(v6_path), f"iron_mind_v6.py not at expected path: {v6_path}"
    with open(v6_path, encoding="utf-8") as f:
        src = f.read()

    # 1. The deferred init call site is present (step23 contract).
    init_pattern = re.compile(r"ERR_HANDLING\.init\(\s*tg_send\s*\)")
    init_match = init_pattern.search(src)
    assert init_match, (
        "ERR_HANDLING.init(tg_send) call site missing from iron_mind_v6.py "
        "— error handling is no longer initialized at boot (regression!)"
    )

    # 2. Source-order invariant: init must come AFTER tg_send is defined.
    #    (The original Step 22 bug was init running BEFORE def tg_send.)
    def_match = re.search(r"^def tg_send\(", src, re.M)
    assert def_match, "def tg_send not found in iron_mind_v6.py"
    assert init_match.start() > def_match.start(), (
        "ERR_HANDLING.init(tg_send) appears BEFORE def tg_send — the "
        "Step 22 init-order bug is back (init would see tg_send undefined)."
    )

    # 3. The boot signal prints are present (so a clean boot shows both
    #    the deferred import and the successful wire-in).
    assert "init deferred until tg_send is defined" in src, (
        "Deferred-import boot print missing — clean-boot signal disappeared."
    )
    assert "error_handling.init wired to tg_send" in src, (
        "Init-wired boot print missing — clean-boot signal disappeared."
    )
    print("PASS test_module_loads_at_boot")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 8 (Step 22B regression): suppress_user_traceback sends exactly ONE
#         consolidated Telegram message per caught exception — not two.
#         Pre-22B the decorator sent the Step 7 English summary AND the
#         Step 18 broker surface as separate messages, spamming Telegram.
#         This test locks the consolidation as a structural property and
#         verifies all required fields are present in the single message.
# ═════════════════════════════════════════════════════════════════════════════

def test_decorator_sends_single_consolidated_message():
    tg_calls: list = []
    EH.init(lambda msg, **kw: tg_calls.append(msg))
    tmp_err, restore = _isolate_errors_log()
    _reset_dedup()
    try:
        @EH.suppress_user_traceback("step22b_consolidated")
        def will_raise():
            raise RuntimeError("internal-detail-should-not-leak-step22b")

        will_raise()

        # CORE INVARIANT: exactly one Telegram call per caught exception.
        assert len(tg_calls) == 1, (
            f"Step 22B regression: expected 1 consolidated tg call, got "
            f"{len(tg_calls)}: {tg_calls!r}"
        )
        msg = tg_calls[0]

        # Required fields in the consolidated message:

        # 1. Component identifier
        assert "step22b_consolidated" in msg, (
            f"Component missing from consolidated message: {msg!r}"
        )

        # 2. Error class
        assert "RuntimeError" in msg, (
            f"Error class missing from consolidated message: {msg!r}"
        )

        # 3. English summary phrase (from EXCEPTION_TO_ENGLISH for RuntimeError)
        assert ("Internal runtime error" in msg
                or "Logged for diagnosis" in msg), (
            f"English summary phrase missing from consolidated message: {msg!r}"
        )

        # 4. DISPATCH DIAGNOSTIC prompt (the broker recognises this phrase
        #    via _YES_PHRASES in iron_mind_dispatch_broker.py)
        assert "DISPATCH DIAGNOSTIC" in msg, (
            f"DISPATCH DIAGNOSTIC prompt missing from consolidated message: {msg!r}"
        )

        # 5. NO / skip prompt
        assert "NO" in msg, (
            f"NO prompt missing from consolidated message: {msg!r}"
        )

        # 6. DETAILS prompt (broker recognises 'details', 'full trace', etc.
        #    via _DETAILS_PHRASES — was missing from the surface text pre-22B)
        assert "DETAILS" in msg, (
            f"DETAILS prompt missing from consolidated message: {msg!r}"
        )

        # SAFETY INVARIANT: the consolidated message must NOT leak the raw
        # exception message. EXCEPTION_TO_ENGLISH gives a safe paraphrase;
        # str(exc) can contain file paths, embedded keys, SQL fragments,
        # etc. The old Step 18 surface leaked str(exc) — this property
        # is what makes consolidation a net UX *and* security win.
        assert "internal-detail-should-not-leak-step22b" not in msg, (
            f"Raw exception message leaked into consolidated message: {msg!r}"
        )

        # SAFETY INVARIANT: no raw Python traceback in the user-facing msg.
        assert "Traceback (most recent call last)" not in msg
        assert 'File "' not in msg, (
            f"Stack frame leaked into consolidated message: {msg!r}"
        )

        # SIZE INVARIANT: under Telegram's 4096-char limit (we cap at 4000)
        assert len(msg) <= 4000, (
            f"Consolidated message exceeds 4000-char cap: {len(msg)} chars"
        )

        print("PASS test_decorator_sends_single_consolidated_message")
    finally:
        restore()


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_error_handling_module_imports_cleanly,
        test_suppress_decorator_registered,
        test_lazy_tg_send_callable_at_runtime,
        test_decorator_catches_exception,
        test_decorator_logs_to_cowork_errors,
        test_errors_command_returns_recent,
        test_module_loads_at_boot,
        test_decorator_sends_single_consolidated_message,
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
