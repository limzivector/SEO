"""2026-06-15 stress round 7 -- dispatch-registry STARVATION.

Found LIVE this turn by stress-testing the freshly-shipped tree-kill fix
(commits 1bbe012 / 484c670). The orphan storm was the dispatch registry
FLOODING; this is its mirror image -- STARVATION:

  claude_engineer() records a dispatch IN-FLIGHT (end_ts=None) at the dedupe
  gate, with a comment promising "Will be marked completed in finally." There
  is no such finally. Five early-return paths past that point returned WITHOUT
  clearing the in-flight entry:
    - rate cap reached
    - claude CLI not on PATH
    - subprocess.Popen FileNotFoundError
    - subprocess.Popen generic failure
    - stdin write failure
  The pruner keeps any end_ts=None entry FOREVER (it only expires COMPLETED
  entries by age). So a single transient failure on one of those paths wedged
  that fingerprint in-flight permanently -- every identical re-dispatch was
  refused as "prior dispatch still running" when nothing was running, until
  the process restarted. Same user-visible symptom as the contract-gate
  silent-refusal: a fix that looks dispatched but never runs.

All five now clear the entry. These pins fail the build if any early return
past the in-flight record leaks a phantom again. Pure functions, no spawn.

2026-06-15 stress round 8 -- the structural backstop + a path round 7 missed:
  * The pruner kept in-flight entries FOREVER, so any unenumerated exit (uncaught
    exception, hard crash, future return) still wedged a fingerprint permanently.
    Fixed: in-flight entries older than _IN_FLIGHT_STALE_CEILING_SEC are reaped.
  * The pre-spawn contract BLOCKER marked the entry COMPLETED, parking it in the
    30-min window and silently skipping an identical re-dispatch. Fixed: it now
    DROPs (never-ran -> no footprint), matching the cap/CLI/spawn paths.
"""
from __future__ import annotations
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as E


def _in_flight_count():
    return sum(1 for s in E._RECENT_ENGINEER_DISPATCHES if s[1] is None)


def _reset_registry():
    with E._ENGINEER_DEDUPE_LOCK:
        E._RECENT_ENGINEER_DISPATCHES[:] = []


def _dispatch(task="Fix the foo widget in iron_mind_v6.py step 7"):
    return E.claude_engineer(task, repo="iron-mind", skip_contract_review=True)


# ──────────────────────────────────────────────────────────────────────────────
# Each early-return path past the in-flight record must leave the registry clean
# ──────────────────────────────────────────────────────────────────────────────
def test_rate_cap_clears_in_flight(monkeypatch):
    _reset_registry()
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": False, "reason": "test cap"})
    r = _dispatch()
    assert r["error"] == "rate cap"
    assert _in_flight_count() == 0, "rate-cap return wedged a phantom in-flight entry"


def test_cli_missing_clears_in_flight(monkeypatch):
    _reset_registry()
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": True})
    monkeypatch.setattr(E.shutil, "which", lambda _: None)
    r = _dispatch()
    assert r.get("phase") == "preflight"
    assert _in_flight_count() == 0, "CLI-missing return wedged a phantom in-flight entry"


def test_popen_failure_clears_in_flight(monkeypatch):
    _reset_registry()
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": True})
    monkeypatch.setattr(E.shutil, "which", lambda _: "claude")

    def _boom(*a, **k):
        raise RuntimeError("spawn exploded")
    monkeypatch.setattr(E.subprocess, "Popen", _boom)
    r = _dispatch()
    assert r.get("phase") == "spawn"
    assert _in_flight_count() == 0, "Popen-failure return wedged a phantom in-flight entry"


def test_stdin_write_failure_clears_in_flight(monkeypatch):
    _reset_registry()
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": True})
    monkeypatch.setattr(E.shutil, "which", lambda _: "claude")
    monkeypatch.setattr(E, "_kill_proc_tree", lambda *a, **k: None)

    class _Stdin:
        def write(self, _):
            raise BrokenPipeError("pipe closed")
        def flush(self):
            pass
        def close(self):
            pass

    class _FakeProc:
        pid = 4242
        def __init__(self, *a, **k):
            self.stdin = _Stdin()
    monkeypatch.setattr(E.subprocess, "Popen", lambda *a, **k: _FakeProc())
    r = _dispatch()
    assert r.get("phase") == "stdin_write"
    assert _in_flight_count() == 0, "stdin-write-failure return wedged a phantom in-flight entry"


# ──────────────────────────────────────────────────────────────────────────────
# The end-to-end consequence: a transient failure must NOT block the re-dispatch
# ──────────────────────────────────────────────────────────────────────────────
def test_transient_failure_does_not_block_redispatch(monkeypatch):
    _reset_registry()
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": False, "reason": "test cap"})
    first = _dispatch()
    assert first["error"] == "rate cap"
    # A never-ran dispatch must leave NO footprint -- not in-flight (permanent
    # wedge) and not in the 30-min completed window (silent skip on retry).
    second = _dispatch()
    assert not second.get("duplicate_skipped"), \
        "identical fix refused as duplicate after a transient failure -- starvation"
    assert second["error"] == "rate cap", "second attempt must reach the same logic, not the dedupe wall"


# ──────────────────────────────────────────────────────────────────────────────
# STRESS ROUND 8 -- the structural backstop. Round 7 enumerated the known early
# RETURNs and dropped each. But the in-flight record's promised "finally" was
# never installed, so ANY unenumerated exit -- an uncaught exception in
# prompt-build / auth-inject / spawn, a hard process crash mid-run, a future
# return nobody annotates -- still leaves an end_ts=None entry that the pruner
# (as round 7 shipped it) kept FOREVER. Round 7's own test asserted that
# permanence as correct law; it was the latent bug. An in-flight entry older
# than the worst legit dispatch is a DEAD dispatch and must be reaped.
# ──────────────────────────────────────────────────────────────────────────────
def test_recent_in_flight_still_blocks():
    """A genuinely-running dispatch must still dedupe -- the reaper must not be
    so aggressive it reopens the flooding door round 7's tree-kill closed."""
    _reset_registry()
    with E._ENGINEER_DEDUPE_LOCK:
        E._RECENT_ENGINEER_DISPATCHES.append(
            (time.time(), None, "fp_live", "iid_live"))
    prior = E._check_recent_engineer_dispatch("fp_live", "someone_else")
    assert prior is not None and prior["status"] == "in_flight", \
        "a fresh in-flight dispatch must still block its duplicate"
    _reset_registry()


def test_stale_in_flight_is_reaped_not_permanent():
    """The fix: an in-flight entry older than the stale ceiling is a dead
    dispatch (crash / kill / uncaught exception before end-or-drop). It must be
    reaped so the fingerprint is NOT wedged forever -- self-healing the one
    failure class round 7 could only patch return-by-return."""
    _reset_registry()
    ancient = time.time() - (E._IN_FLIGHT_STALE_CEILING_SEC + 600)
    with E._ENGINEER_DEDUPE_LOCK:
        E._RECENT_ENGINEER_DISPATCHES.append((ancient, None, "fp_dead", "iid_dead"))
    prior = E._check_recent_engineer_dispatch("fp_dead", "someone_else")
    assert prior is None, \
        "an impossibly-old in-flight entry must be reaped, not block forever"
    assert _in_flight_count() == 0, "the dead entry must be pruned out of the registry"
    _reset_registry()


def test_contract_blocker_drops_no_silent_skip(monkeypatch):
    """A pre-spawn contract BLOCKER is a NEVER-RAN dispatch. Marking it
    completed parks it in the 30-min window and silently skips an identical
    re-dispatch (operator re-sends / flaky reviewer) -- the same symptom round 7
    killed on the cap/CLI/spawn paths. It must DROP, leaving no footprint."""
    _reset_registry()
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": True})
    monkeypatch.setattr(E.shutil, "which", lambda _: "claude")
    monkeypatch.setattr(E, "_log_pre_dispatch_review", lambda **k: None)
    monkeypatch.setattr(
        E, "review_dispatch_contract",
        lambda *a, **k: E.ReviewResult(
            verdict="BLOCKER", notes="missing risk tier",
            findings=["no RISK TIER"], source="opus"))
    # contract review must actually run (don't skip it)
    first = E.claude_engineer(
        "Fix the foo widget in iron_mind_v6.py step 7",
        repo="iron-mind", skip_contract_review=False)
    assert first["error"] == "dispatch_contract_blocked"
    assert len(E._RECENT_ENGINEER_DISPATCHES) == 0, \
        "a contract-blocked (never-ran) dispatch must leave NO dedupe footprint"
    # identical re-dispatch must reach the gate again, not be silently skipped
    second = E.claude_engineer(
        "Fix the foo widget in iron_mind_v6.py step 7",
        repo="iron-mind", skip_contract_review=False)
    assert not second.get("duplicate_skipped"), \
        "identical fix silently skipped after a contract BLOCKER -- starvation"
    assert second["error"] == "dispatch_contract_blocked"
    _reset_registry()


def test_end_record_is_idempotent():
    _reset_registry()
    E._record_engineer_dispatch_start("fp1", "iid1")
    E._record_engineer_dispatch_end("iid1")
    E._record_engineer_dispatch_end("iid1")  # second call must be a safe no-op
    assert _in_flight_count() == 0
    _reset_registry()


# ──────────────────────────────────────────────────────────────────────────────
# STRESS ROUND 9 -- the commit-hook v3 auto-redispatch leak. Rounds 7-8 swept the
# early-return paths (drop) and the unenumerable exception paths (4h reaper). They
# never touched the one NORMAL control-flow path that returns mid-function: the
# commit-hook v3 retry. When a dispatch RUNS, reports ok=true, but the post-task
# commit hook finds no fresh commit, claude_engineer recursively re-dispatches the
# SAME logical task and `return retry_result` -- short-circuiting the end-marking
# at the bottom of the function. The OUTER dispatch's in-flight entry (the ORIGINAL
# task's fingerprint) is left unresolved; the pruner only reaps it at the 4h stale
# ceiling. So for up to 4h, an identical re-dispatch of the original task is refused
# as "prior still running" when nothing is -- the exact starvation symptom, on a
# path that fires on EVERY commit-skip retry (routine, not a rare crash).
# ──────────────────────────────────────────────────────────────────────────────
class _FakeStdin:
    def write(self, _):
        pass
    def flush(self):
        pass
    def close(self):
        pass


class _FakePipe:
    def readline(self):
        return ""   # EOF immediately -> _stream_reader thread exits at once
    def close(self):
        pass


class _FakeProc:
    """A claude subprocess that 'runs' and exits 0 with no streamed output."""
    def __init__(self, *a, **k):
        self.pid = 4242
        self.stdin = _FakeStdin()
        self.stdout = _FakePipe()
        self.stderr = _FakePipe()
        self.returncode = 0
    def wait(self, timeout=None):
        return 0
    def kill(self):
        pass


def _stub_full_run(monkeypatch, commit_ok_after_call):
    """Wire claude_engineer's spawn machinery so a dispatch runs to completion
    deterministically. `commit_ok_after_call` controls when the post-task commit
    hook starts passing -- the OUTER call fails it (forcing a retry), the INNER
    retry passes it (terminating the recursion)."""
    monkeypatch.setattr(E, "_check_caps", lambda: {"ok": True})
    monkeypatch.setattr(E.shutil, "which", lambda _: "claude")
    monkeypatch.setattr(E.subprocess, "Popen", lambda *a, **k: _FakeProc())
    # The commit-hook v3 retry re-dispatches WITHOUT skip_contract_review, so the
    # inner retry re-runs the contract gate. Force it PROCEED so the pin exercises
    # the full retry -> success path (otherwise the heuristic reviewer BLOCKs the
    # bare retry task and the inner never reaches its commit check).
    monkeypatch.setattr(E, "_log_pre_dispatch_review", lambda **k: None)
    monkeypatch.setattr(E, "review_dispatch_contract",
                        lambda *a, **k: E.ReviewResult(
                            verdict="PROCEED", notes="ok", findings=[],
                            source="stub"))
    monkeypatch.setattr(E, "_finalize", lambda *a, **k: None)
    monkeypatch.setattr(E, "_detect_engineer_noop", lambda *a, **k: None)
    monkeypatch.setattr(E, "_verify_engineer_verification_count",
                        lambda **k: {"ok": True})
    monkeypatch.setattr(E, "_log_engineer_skip", lambda *a, **k: None)
    calls = {"n": 0}
    def _commit(**k):
        calls["n"] += 1
        return {"ok": calls["n"] >= commit_ok_after_call,
                "reason": "engineer skipped commit"}
    monkeypatch.setattr(E, "_verify_post_engineer_commit", _commit)
    return calls


def test_commit_retry_resolves_outer_in_flight(monkeypatch):
    """THE PIN: a commit-hook v3 retry must NOT leave the outer dispatch wedged
    in-flight. Outer commit check fails (call 1) -> recursive retry; inner commit
    check passes (call 2) -> success. After the dust settles there must be ZERO
    in-flight entries: the outer resolved itself instead of leaking until 4h."""
    _reset_registry()
    calls = _stub_full_run(monkeypatch, commit_ok_after_call=2)
    task = "Fix the foo widget in iron_mind_v6.py step 7"
    r = E.claude_engineer(task, repo="iron-mind", skip_contract_review=True)

    assert calls["n"] == 2, "expected exactly outer-fail then inner-pass commit checks"
    assert r.get("commit_redispatched_from"), "the commit-hook retry never fired"
    assert r.get("ok"), "the inner retry committed and should report success"
    # The bug: the outer dispatch returns retry_result and never marks its own
    # entry completed, so it lingers in-flight until the 4h reaper.
    assert _in_flight_count() == 0, \
        "commit-hook retry leaked an in-flight dispatch -- starvation (round 9)"
    # And specifically the ORIGINAL task's fingerprint must be resolved
    # (completed), never wedged in-flight where it would refuse a legit re-run.
    fp = E._canonical_fingerprint(task, "iron-mind")
    outer = [s for s in E._RECENT_ENGINEER_DISPATCHES if s[2] == fp]
    assert outer, "the outer dispatch vanished from the registry entirely"
    assert all(s[1] is not None for s in outer), \
        ("the original task's fingerprint is wedged in-flight after a commit-"
         "retry -- it refuses a legit re-dispatch until the 4h reaper ceiling")
    _reset_registry()


def test_commit_retry_then_resend_is_completed_not_wedged(monkeypatch):
    """End-to-end consequence: after a commit-retry chain, an immediate re-send of
    the ORIGINAL task must be deduped as recently_completed (correct -- the work
    just ran), NOT refused as a phantom 'still running' in-flight (the wedge)."""
    _reset_registry()
    _stub_full_run(monkeypatch, commit_ok_after_call=2)
    task = "Fix the foo widget in iron_mind_v6.py step 7"
    E.claude_engineer(task, repo="iron-mind", skip_contract_review=True)

    fp = E._canonical_fingerprint(task, "iron-mind")
    prior = E._check_recent_engineer_dispatch(fp, "fresh_id")
    assert prior is not None, "the just-run original task should dedupe a re-send"
    assert prior["status"] == "recently_completed", \
        ("re-send must hit the 30-min completed window, not a phantom in-flight "
         "wedge -- in-flight here is the round-9 starvation bug")
    _reset_registry()


# ──────────────────────────────────────────────────────────────────────────────
# Heuristic pre-screen: positive RISK TIER declaration overrides substring match
# (2026-06-16 live failure: brain dispatch declared RISK TIER: MEDIUM but the
# body referenced the failure-mode phrase elsewhere -> blocked -> brain wedged
# in-turn -> 720s Telegram hard limit -> bot stopped answering Alex.)
# ──────────────────────────────────────────────────────────────────────────────
def test_risk_tier_declared_overrides_phrase_mention():
    """A dispatch that DECLARES RISK TIER must PROCEED even when the body
    contains the substring 'no risk tier' elsewhere (e.g. quoting the gate's
    own error, naming the failure mode in a context line). The declaration
    is ground truth; the substring is only a hint when nothing is declared."""
    body = (
        "RISK TIER: MEDIUM (read-path cache warmth only; no trading-safety "
        "core, no money path).\n"
        "CONTEXT: prior dispatches failed with 'no risk tier present' because "
        "the heuristic was too strict.\n"
        "VERIFICATION (1):\n"
        "1. pytest tests/test_stress_dispatch_starvation.py\n"
    )
    r = E._dispatch_heuristic_check(body)
    assert r.verdict == "PROCEED", (
        f"declared RISK TIER but blocked on phrase mention: {r.findings}")
    assert r.findings == []


def test_no_declaration_with_phrase_blocks_with_specific_message():
    body = (
        "This dispatch has no risk tier specified.\n"
        "VERIFICATION (1):\n"
        "1. pytest\n"
    )
    r = E._dispatch_heuristic_check(body)
    assert r.verdict == "BLOCKER"
    assert any("no risk tier present" in f for f in r.findings)


def test_no_declaration_no_phrase_blocks_with_generic_message():
    body = "Forgot to declare anything.\nVERIFICATION (1):\n1. pytest\n"
    r = E._dispatch_heuristic_check(body)
    assert r.verdict == "BLOCKER"
    assert any("No RISK TIER" in f for f in r.findings)


def test_clean_dispatch_passes():
    body = "RISK TIER: LOW\nVERIFICATION (1):\n1. pytest\n"
    r = E._dispatch_heuristic_check(body)
    assert r.verdict == "PROCEED"
    assert r.findings == []


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
