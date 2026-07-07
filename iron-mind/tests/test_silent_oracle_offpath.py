"""
tests/test_silent_oracle_offpath.py — pins the 2026-07-01 latency win.

Alex: "we don't need a second opinion" + "max compounding." The advisory
footer is dead, so the Stage-2 oracle no longer touches what Alex sees — it
only logs flags to disk for the oversight watcher. This suite locks that the
oracle truth-net was moved OFF the money answer's critical path:

  - The synchronous wire ships on the fast deterministic guards only
    (Stage-1 suppress + spine check via oracle_fn=None) — the oracle no
    longer blocks the answer.
  - The oracle net still FIRES (in a daemon thread) so its flags reach disk.
  - Static wire checks: prod path passes oracle_fn=None (fast) and the
    off-path helper exists + is spawned; footer-debug keeps it synchronous.
"""
from __future__ import annotations

import os
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


def _v6_source():
    with open(os.path.join(BASE_DIR, "iron_mind_v6.py"), "r",
              encoding="utf-8") as fh:
        return fh.read()


# ─── Static: the off-path move is wired ─────────────────────────────────────

def test_helper_exists():
    src = _v6_source()
    assert "def _spawn_silent_oracle_net(" in src, (
        "the off-path oracle-net helper must exist"
    )
    print("PASS test_helper_exists")


def test_sync_wire_is_deterministic_only():
    """The synchronous review call must run with the fast dormancy path in
    prod (oracle_fn resolved to None unless footer-debug), so the oracle can
    never block Alex's answer again."""
    src = _v6_source()
    idx = src.find("_GUARD29B.review_response")
    assert idx > 0
    call_block = src[idx:idx + 400]
    assert "oracle_fn=_sync_oracle_fn" in call_block, (
        "sync wire must pass the footer-debug-gated _sync_oracle_fn, not the "
        "raw oracle (which would re-block the answer path)"
    )
    # the gate that makes it None in prod
    pre_block = src[max(0, idx - 600):idx]
    assert "_sync_oracle_fn = _oracle_fn if _footer_debug else None" in pre_block, (
        "prod must resolve the sync oracle to None (fast path); real oracle "
        "only when GUARD29B_ADVISORY_FOOTER=1"
    )
    print("PASS test_sync_wire_is_deterministic_only")


def test_offpath_net_is_spawned():
    src = _v6_source()
    assert "_spawn_silent_oracle_net(" in src.split(
        "def _spawn_silent_oracle_net", 1)[1], (
        "the helper must actually be CALLED from the wire, not just defined"
    )
    # spawned only when not footer-debug and a real oracle is available
    assert "not _footer_debug and _oracle_fn is not None" in src, (
        "off-path net must be gated to prod + oracle-available"
    )
    print("PASS test_offpath_net_is_spawned")


# ─── Behavioral: the helper fires the oracle and logs, off the caller path ──

def test_helper_fires_oracle_in_background_and_logs():
    """The helper must invoke the oracle (so the truth-net stays armed) and,
    on a flag, hit log_event_to_disk — all without raising in the caller."""
    import iron_mind_v6 as V6

    fired = threading.Event()
    logged = threading.Event()

    def fake_oracle(question, context="", timeout_sec=60):
        fired.set()
        # FLAG:YES shape so the guard marks it flagged
        return {"ok": True,
                "answer": "FLAG:YES\nSEVERITY:moderate\nCONCERN:test concern\nEVIDENCE:x"}

    import iron_mind_fabrication_detector as GUARD
    orig_log = GUARD.log_event_to_disk

    def fake_log(result):
        logged.set()

    GUARD.log_event_to_disk = fake_log
    try:
        # concrete-recommendation draft so Stage 2 actually engages
        V6._spawn_silent_oracle_net(
            "build me a portfolio",
            "NVDA at 30%, AVGO at 25%, ASML at 20%, MSFT at 25%",
            [],
            fake_oracle,
        )
        assert fired.wait(timeout=10), "oracle net never fired the oracle"
        assert logged.wait(timeout=10), "flagged review never logged to disk"
    finally:
        GUARD.log_event_to_disk = orig_log
    print("PASS test_helper_fires_oracle_in_background_and_logs")


def test_helper_never_raises_on_bad_oracle():
    """A crashing oracle must never surface in the caller — the net is
    best-effort and off-path."""
    import iron_mind_v6 as V6

    def boom(question, context="", timeout_sec=60):
        raise RuntimeError("oracle died")

    # must return immediately without raising
    V6._spawn_silent_oracle_net("q", "NVDA at 30%, AVGO at 25%", [], boom)
    time.sleep(0.5)  # let the daemon thread run + swallow
    print("PASS test_helper_never_raises_on_bad_oracle")


if __name__ == "__main__":
    tests = [
        test_helper_exists,
        test_sync_wire_is_deterministic_only,
        test_offpath_net_is_spawned,
        test_helper_fires_oracle_in_background_and_logs,
        test_helper_never_raises_on_bad_oracle,
    ]
    passed = failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            failed += 1
        except Exception as e:
            import traceback
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
            traceback.print_exc()
            failed += 1
    print(f"\nTotal: {passed} passed, {failed} failed (of {len(tests)})")
    sys.exit(0 if failed == 0 else 1)
