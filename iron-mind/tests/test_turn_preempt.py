"""F1 preemption (2026-06-29 ops audit). Locks: the cancel registry round-trips, and a SET
cancel event makes _run_claude_p kill a running brain subprocess FAST (instead of riding the
idle/backstop) — the mechanism that lets a new message preempt a wedged turn.
"""
from __future__ import annotations
import sys
import time
import threading
import iron_mind_telegram as TG


def test_cancel_registry_roundtrip():
    key = ("opsbot", 999001)
    ev = TG._register_cancel(key)
    got = TG._inflight_cancel(key)
    assert got is not None and got["ev"] is ev and "started" in got
    TG._clear_cancel(key)
    assert TG._inflight_cancel(key) is None


def test_run_claude_p_preempts_a_running_subprocess():
    # Register an ALREADY-SET cancel event under THIS thread's ident — _run_claude_p reads
    # _WORKER_CANCEL.get(threading.get_ident()) (it runs in the worker thread in prod).
    ident = threading.get_ident()
    ev = threading.Event(); ev.set()
    TG._WORKER_CANCEL[ident] = ev
    try:
        cmd = [sys.executable, "-c", "import time; time.sleep(30)"]  # would hang 30s
        t0 = time.time()
        out, err, rc = TG._run_claude_p(cmd, "", dict(__import__("os").environ),
                                        timeout=30, idle_timeout=30)
        elapsed = time.time() - t0
        assert rc == -9                 # killed, not a clean exit
        assert elapsed < 10             # preempted near-immediately, not after 30s
    finally:
        TG._WORKER_CANCEL.pop(ident, None)


def test_run_claude_p_not_preempted_when_event_clear():
    # No cancel set -> a fast command runs to completion normally (rc 0), proving the
    # preempt check doesn't fire spuriously.
    ident = threading.get_ident()
    TG._WORKER_CANCEL.pop(ident, None)
    cmd = [sys.executable, "-c", "print('ok')"]
    out, err, rc = TG._run_claude_p(cmd, "", dict(__import__("os").environ),
                                    timeout=30, idle_timeout=30)
    assert rc == 0 and "ok" in out
