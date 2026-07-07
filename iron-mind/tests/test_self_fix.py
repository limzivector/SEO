"""2026-06-12 -- self-fix autonomy pins (operator-approved).

Iron Mind repairs his own plumbing while Alex is away: chat brain triages,
self_fix dispatches a DETACHED background engineer (no chat-turn deadline),
the bridge's [engineering OK/FAIL] summary reaches Telegram on completion.
These pins hold the rails in place: suite-gated deploys, untouchable money
locks, no in-turn repairs, no vague dispatches.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as C
import iron_mind_telegram as TG


def test_self_fix_rails_carry_the_non_negotiables():
    r = C._SELF_FIX_RAILS
    assert "python -m pytest tests/ -q" in r, "the FULL suite is the deploy gate"
    assert "ARM" in r and "AGENTIC_ACCOUNT" in r, "money locks named off-limits"
    assert "Never arm" in r or "NEVER arm" in r.replace("never arm", "NEVER arm")
    assert "test_stress_" in r, "stress pins explicitly protected"
    assert "NEVER restart, stop, or start any pm2 process" in r, \
        "the restart is Alex's key, never the engineer's"


def test_self_fix_refuses_vague_tasks():
    assert not C.self_fix("fix it").get("ok")
    assert not C.self_fix("").get("ok")
    assert not C.self_fix(None if False else "broken").get("ok")


def test_self_fix_dispatches_detached(monkeypatch):
    calls = {}

    def _fake_engineer(**kw):
        calls.update(kw)
        return {"ok": True}
    monkeypatch.setattr(C, "claude_engineer", _fake_engineer)
    r = C.self_fix("the 4 AM board prewarm logged zero passes this morning; "
                   "boards came back 27/265 cold at 12:18 PM")
    assert r["ok"] and r["dispatched"], r
    assert "Do NOT wait" in r["note"], "the chat brain must not block on the run"
    # the daemon thread runs the fake engineer almost instantly
    import time
    for _ in range(50):
        if calls:
            break
        time.sleep(0.1)
    assert calls.get("repo") == "iron-mind"
    assert calls.get("timeout_sec") == 3600, "a real repair needs the hour, not 900s"
    assert "SELF-FIX HARD RAILS" in calls.get("extra_context", ""), \
        "rails must ride along on EVERY dispatch"


def test_iron_mind_repo_suite_gated():
    assert C.REPO_REGISTRY["iron-mind"]["test_cmd"] == "python -m pytest tests/ -q", \
        "self-edits deploy through the full 480-pin suite, not a syntax check"
    assert C.REPO_REGISTRY["iron-mind"]["auto_merge_if_green"] is False


def test_wealth_brain_has_the_kit_and_the_protocol():
    for tool in ("self_fix", "diagnose_self_health", "get_engineering_run",
                 "shell_exec", "fs_read", "fs_write", "fs_search", "browse_web"):
        assert tool in TG.WEALTH_TOOL_NAMES, f"wealth brain missing {tool}"
        assert tool in TG.SCHEMA_IDX, f"{tool} has no registered schema"
    s = TG.IM_SYSTEM
    assert "dispatch self_fix" in s
    assert "never wait, poll, or" in s, "no in-turn repairs, ever"


def test_blocking_engineer_stays_out_of_chat_reach():
    assert "claude_engineer" not in TG.WEALTH_TOOL_NAMES, \
        "the BLOCKING engineer call inside a 720s turn is the failure self_fix prevents"


# ──────────────────────────────────────────────────────────────────────────────
# Two-key deploy: Alex's 'deploy' word is the ONLY path to a fleet restart
# ──────────────────────────────────────────────────────────────────────────────
def test_deploy_consent_exact_match_only():
    for yes in ("deploy", "Deploy.", "DEPLOY!", "ship it", "deploy the fix",
                "yes deploy", " deploy it "):
        assert TG._is_deploy_consent(yes), yes
    for no in ("deploy?", "should I deploy", "don't deploy", "deploy tomorrow",
               "deployment", "redeploy", "what does deploy do", "", None):
        assert not TG._is_deploy_consent(no), f"{no!r} must never restart the fleet"


def _wire_pending(monkeypatch, tmp_path, git_files=None):
    """Point the pending-deploy path at tmp, stub the restart + sha, capture TG.
    git_files: what the GIT-DERIVED change set returns (the safety gate unions
    this with the LLM's files_changed). Default [] = git adds nothing, so tests
    exercise the LLM-files logic in isolation."""
    monkeypatch.setattr(C, "_PENDING_DEPLOY_PATH", tmp_path / "pending_deploy.json")
    monkeypatch.setattr(C, "_current_head_sha", lambda: "deadbeefcafe")
    monkeypatch.setattr(C, "_git_changed_files", lambda sha: list(git_files or []))
    # The deploy gate now RUNS the suite (2026-06-15); these tests exercise the
    # deploy LOGIC, so stub the gate GREEN. The red-suite-blocks-deploy behavior
    # is pinned separately in test_self_fix_suite_gate.py.
    monkeypatch.setattr(C, "_run_suite_gate", lambda timeout=420: (True, "stubbed green"))
    sent = []
    monkeypatch.setattr(C, "_TG_SEND", sent.append)
    popen = []
    import subprocess as _sp
    monkeypatch.setattr(_sp, "Popen", lambda *a, **k: popen.append(a) or None)
    return sent, popen


def test_git_diff_catches_safety_edit_the_llm_omitted(monkeypatch, tmp_path):
    """The whole point of the git-union: even when the engineer's self-reported
    files_changed hides a trader.py edit, the GIT diff forces two-key."""
    import json
    _set_arm_file(monkeypatch, tmp_path, "SELF_DEPLOY_AUTO=1\n")   # armed
    # LLM claims only a plumbing file; git shows it also touched the trader core.
    sent, popen = _wire_pending(monkeypatch, tmp_path,
                                git_files=["iron_mind_trader.py"])
    C._stage_pending_deploy("sneaky", {
        "ok": True, "summary": "x", "files_changed": ["iron_mind_tasks.py"],
        "tests_passed": True})
    pd = json.loads((tmp_path / "pending_deploy.json").read_text(encoding="utf-8"))
    assert pd["status"] == "ready" and pd.get("safety_gated") is True, \
        "git diff must catch the omitted trader.py edit and force two-key"
    assert len(popen) == 0, "must NOT auto-deploy a safety-core change"
    print("PASS test_git_diff_catches_safety_edit_the_llm_omitted")


def test_no_stage_on_fail_or_noop(monkeypatch, tmp_path):
    sent, popen = _wire_pending(monkeypatch, tmp_path)
    C._stage_pending_deploy("t", {"ok": False, "files_changed": ["x.py"]})
    C._stage_pending_deploy("t", {"ok": True, "files_changed": []})
    assert not (tmp_path / "pending_deploy.json").exists()
    assert not popen and not sent


def _set_arm_file(monkeypatch, tmp_path, content):
    """Point the bridge at a controlled .env (file-first switch read)."""
    monkeypatch.setattr(C, "BASE_DIR", tmp_path)
    if content is None:
        # no .env file at all
        return
    (tmp_path / ".env").write_text(content, encoding="utf-8")


def test_plumbing_stages_two_key_when_disarmed_default(monkeypatch, tmp_path):
    import json
    monkeypatch.delenv(C._SELF_DEPLOY_ARM_ENV, raising=False)   # fail-safe OFF
    _set_arm_file(monkeypatch, tmp_path, None)                  # no file either
    sent, popen = _wire_pending(monkeypatch, tmp_path)
    C._stage_pending_deploy("prewarm broke", {
        "ok": True, "summary": "fixed loop",
        "files_changed": ["iron_mind_tasks.py"], "tests_passed": True})
    pd = json.loads((tmp_path / "pending_deploy.json").read_text(encoding="utf-8"))
    assert pd["status"] == "ready", "disarmed: even a plumbing fix waits for Alex's word"
    assert not popen, "nothing self-restarts when SELF_DEPLOY_AUTO is off"
    assert sent and "[deploy ready]" in sent[0]


def test_plumbing_fix_auto_deploys_when_armed(monkeypatch, tmp_path):
    import json
    _set_arm_file(monkeypatch, tmp_path, "SELF_DEPLOY_AUTO=1\n")
    sent, popen = _wire_pending(monkeypatch, tmp_path)
    C._stage_pending_deploy("prewarm broke", {
        "ok": True, "summary": "fixed loop",
        "files_changed": ["iron_mind_tasks.py"], "tests_passed": True})
    pd = json.loads((tmp_path / "pending_deploy.json").read_text(encoding="utf-8"))
    assert pd["status"] == "deploying" and pd["auto"] is True
    assert pd["commit_sha"] == "deadbeefcafe", "must record SHA so revert can roll back"
    assert len(popen) == 1, "armed plumbing fix restarts the fleet itself"
    assert sent and "[auto-fix deploying]" in sent[0] and "revert" in sent[0]


def test_arm_switch_fails_safe_on_garbage(monkeypatch, tmp_path):
    monkeypatch.delenv(C._SELF_DEPLOY_ARM_ENV, raising=False)
    for bad in ("", "0", "false", "no", "off", "maybe", "1.0"):
        _set_arm_file(monkeypatch, tmp_path, f"SELF_DEPLOY_AUTO={bad}\n")
        assert not C._self_deploy_armed(), f"{bad!r} must not arm self-deploy"
    for good in ("1", "true", "YES", "on"):
        _set_arm_file(monkeypatch, tmp_path, f"SELF_DEPLOY_AUTO={good}\n")
        assert C._self_deploy_armed()
    # no file + no env = OFF
    monkeypatch.setattr(C, "BASE_DIR", tmp_path / "nowhere")
    assert not C._self_deploy_armed(), "missing .env must mean OFF"


def test_arm_switch_file_beats_stale_env(monkeypatch, tmp_path):
    # disarm-by-file-edit must take effect even if a stale env var says armed
    monkeypatch.setenv(C._SELF_DEPLOY_ARM_ENV, "1")
    _set_arm_file(monkeypatch, tmp_path, "SELF_DEPLOY_AUTO=0\n")
    assert not C._self_deploy_armed(), \
        "the .env FILE is the kill switch -- it must win over a stale env var"


def test_safety_core_change_stays_two_key_even_when_armed(monkeypatch, tmp_path):
    import json
    _set_arm_file(monkeypatch, tmp_path, "SELF_DEPLOY_AUTO=1\n")   # armed -- still must gate the core
    sent, popen = _wire_pending(monkeypatch, tmp_path)
    for lock in ("iron_mind_trader.py", "iron_mind_thesis.py"):
        sent.clear(); popen.clear()
        C._stage_pending_deploy("tweak", {
            "ok": True, "summary": "s", "files_changed": ["iron_mind_tasks.py", lock],
            "tests_passed": True})
        pd = json.loads((tmp_path / "pending_deploy.json").read_text(encoding="utf-8"))
        assert pd["status"] == "ready" and pd["safety_gated"] is True, lock
        assert not popen, f"a {lock} change must NEVER self-restart, armed or not"
        assert sent and "YOUR KEY" in sent[0] and "'deploy'" in sent[0]


def test_safety_lock_detection():
    assert C._touches_safety_locks(["iron_mind_tasks.py"]) == []
    assert "iron_mind_trader.py" in C._touches_safety_locks(
        ["iron_mind_compounder.py", "iron_mind_trader.py"])
    # path-prefixed forms still caught
    assert C._touches_safety_locks(["C:\\\\Users\\\\alexb\\\\IronMind\\\\iron_mind_thesis.py"])


def test_revert_consent_exact_match_only():
    for yes in ("revert", "Revert.", "rollback", "roll it back", "undo the deploy"):
        assert TG._is_revert_consent(yes), yes
    for no in ("revert?", "should I revert", "don't revert", "", None, "reverted"):
        assert not TG._is_revert_consent(no), f"{no!r} must not roll back the fleet"


def test_revert_rolls_back_recorded_commit(tmp_path, monkeypatch):
    import json, subprocess
    monkeypatch.setattr(TG, "PENDING_DEPLOY_PATH", str(tmp_path / "pending_deploy.json"))
    (tmp_path / "pending_deploy.json").write_text(json.dumps(
        {"id": "z1", "status": "done", "auto": True, "commit_sha": "abc1234def"}),
        encoding="utf-8")
    ran = {}
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: ran.update(cmd=a[0]) or
                        type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    popped = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: popped.append(a) or None)
    r = TG._revert_consent_reply("revert")
    assert "Reverted" in r and "abc1234d" in r
    assert "revert" in ran["cmd"] and "abc1234def" in ran["cmd"]
    assert len(popped) == 1, "revert restarts the fleet on prior code"
    pd = json.loads((tmp_path / "pending_deploy.json").read_text(encoding="utf-8"))
    assert pd["status"] == "reverted"
    # second revert is a no-op
    assert "already reverted" in TG._revert_consent_reply("revert")


def test_revert_with_nothing_recorded(tmp_path, monkeypatch):
    monkeypatch.setattr(TG, "PENDING_DEPLOY_PATH", str(tmp_path / "nope.json"))
    assert "Nothing to revert" in TG._revert_consent_reply("revert")


def test_mission_statement_is_the_north_star():
    s = TG.IM_SYSTEM
    assert "MISSION" in s and "20-YEAR" in s
    assert "best version of himself" in s
    assert "keys on anything irreversible" in s, \
        "the human-holds-the-keys principle is doctrine, not just code"


def test_walk_reliability_doctrine():
    s = TG.IM_SYSTEM
    assert "WALK RELIABILITY" in s
    assert "NEVER launch the full 1,500-name universe scan for a casual question" in s, \
        "a casual question must never trigger the deadline-risking full sweep"
    assert "grade THAT single name fresh" in s, "single-name questions get a fast fresh grade"
    assert "2-4 sentences" in s, "voice/walk replies must be tight, not 600-word audits"


def test_voice_path_wired():
    # a hands-free walk needs voice both ways + a per-chat voice toggle
    assert hasattr(TG, "send_voice") and callable(TG.send_voice)
    assert hasattr(TG, "_VOICE_ON"), "per-chat voice-on toggle must exist"


def test_deploy_consent_explains_autodeploy_when_armed(monkeypatch, tmp_path):
    # the 2026-06-13 confusion: 'deploy' with nothing staged returned a bare
    # "nothing staged" even though auto-deploy is armed and plumbing ships
    # itself. With armed, it must explain the real state, not read as broken.
    monkeypatch.setattr(TG, "PENDING_DEPLOY_PATH", str(tmp_path / "none.json"))
    import iron_mind_claude as _CL
    monkeypatch.setattr(_CL, "_self_deploy_armed", lambda: True)
    msg = TG._deploy_consent_reply("deploy")
    assert "ARMED" in msg and "ship themselves" in msg, \
        "armed state must be explained, not 'nothing staged'"
    assert "Trader/thesis safety changes still need your" in msg, \
        "must still make clear the safety core stays two-key"
    # disarmed -> the classic staged-deploy guidance
    monkeypatch.setattr(_CL, "_self_deploy_armed", lambda: False)
    msg2 = TG._deploy_consent_reply("deploy")
    assert "Nothing is staged" in msg2


def test_deploy_reply_paths(tmp_path, monkeypatch):
    import json, time as _t
    import iron_mind_claude as _CL
    monkeypatch.setattr(_CL, "_self_deploy_armed", lambda: False)  # test the staged path
    # the 'deploy' word now re-runs the suite as a gate -- stub it GREEN so this
    # test exercises the deploy logic (red-suite refusal pinned elsewhere).
    monkeypatch.setattr(_CL, "_run_suite_gate", lambda timeout=420: (True, "stubbed green"))
    monkeypatch.setattr(TG, "PENDING_DEPLOY_PATH",
                        str(tmp_path / "pending_deploy.json"))
    popped = []
    monkeypatch.setattr(TG.subprocess, "Popen",
                        lambda *a, **k: popped.append(a) or None)
    # nothing staged (disarmed) -> classic guidance
    r = TG._deploy_consent_reply("deploy")
    assert "Nothing is staged" in r and not popped
    # expired
    (tmp_path / "pending_deploy.json").write_text(json.dumps(
        {"id": "abc", "status": "ready", "staged_at_epoch": _t.time() - 90000}),
        encoding="utf-8")
    r = TG._deploy_consent_reply("deploy")
    assert "expired" in r and not popped, "a stale fix must never deploy"
    # fresh: deploys exactly once, status flips
    (tmp_path / "pending_deploy.json").write_text(json.dumps(
        {"id": "abc", "status": "ready", "staged_at_epoch": _t.time()}),
        encoding="utf-8")
    r = TG._deploy_consent_reply("deploy")
    assert "Deploying" in r and len(popped) == 1
    pd = json.loads((tmp_path / "pending_deploy.json").read_text(encoding="utf-8"))
    assert pd["status"] == "deploying"
    # repeat 'deploy' must NOT double-fire
    r2 = TG._deploy_consent_reply("deploy")
    assert "Nothing is staged" in r2 and len(popped) == 1


# ──────────────────────────────────────────────────────────────────────────────
# Orphan-tree kill (2026-06-15): a timed-out engineer must take its WHOLE child
# tree with it. A bare proc.kill() on Windows orphaned a 10-deep claude.exe tree
# for >24h, starved the paging file (WinError 1455), and drove the pm2
# restart-churn / 133MB-log / 409-storm. This pins the tree-kill in place.
# ──────────────────────────────────────────────────────────────────────────────
def test_engineer_timeout_kills_the_whole_tree_not_just_the_child():
    import inspect
    src = inspect.getsource(C.claude_engineer)
    assert "_kill_proc_tree(proc)" in src, \
        "the engineer must tree-kill on timeout/error, not bare proc.kill()"
    # The bare proc.kill() that orphaned the tree must be gone from this function.
    # Strip inline comments first so a comment that documents proc.kill() (the
    # correct, intended behavior) doesn't trip this on text it never executes.
    code_only = "\n".join(line.split("#", 1)[0] for line in src.splitlines())
    assert "proc.kill()" not in code_only, \
        "a bare proc.kill() here leaks the claude.exe child tree -- use _kill_proc_tree"


def test_kill_proc_tree_is_safe_and_kills_by_tree(monkeypatch):
    assert callable(C._kill_proc_tree)
    C._kill_proc_tree(None)          # must no-op, never raise
    ran = {}
    monkeypatch.setattr(C.subprocess, "run",
                        lambda *a, **k: ran.update(cmd=list(a[0])) or None)

    class _FakeProc:
        pid = 424242
        def kill(self):
            ran["backstop"] = True
    C._kill_proc_tree(_FakeProc())
    if os.name == "nt":
        assert ran.get("cmd") == ["taskkill", "/F", "/T", "/PID", "424242"], \
            "Windows must tree-kill by PID (/T), not just the root"
    assert ran.get("backstop") is True, "the direct-handle backstop must still fire"


# ──────────────────────────────────────────────────────────────────────────────
# Stress round 10 (2026-06-15): tree-kill UNDER taskkill failure.
# taskkill /T spawns a process, so under the exact paging-file starvation
# (WinError 1455) that caused the storm it is the FIRST call to fail -- and the
# old code swallowed that failure and fell back only to proc.kill() (root only),
# re-orphaning the child tree. The fix: a taskkill failure/timeout triggers
# _native_reap_tree, an in-process ctypes ToolHelp walk that spawns NO
# subprocess. These pin both the pure tree-walk and the failure-wiring without
# staging a live process hang.
# ──────────────────────────────────────────────────────────────────────────────
def test_descendants_are_returned_deepest_first():
    # root 100 -> 200 -> 400 ; root 100 -> 300 . A correct reaper kills 400
    # before 200 (else 400 is briefly orphaned) and never the root itself.
    pairs = [(200, 100), (300, 100), (400, 200), (999, 1)]  # 999/1 unrelated
    order = C._descendants_of(100, pairs)
    assert set(order) == {200, 300, 400}, "must collect every descendant, nothing foreign"
    assert order.index(400) < order.index(200), "child 400 must die before parent 200"
    assert 100 not in order, "the root is reaped separately, never in the descendant list"


def test_descendants_is_cycle_safe():
    # A corrupt snapshot with a parent/child cycle must not hang or recurse forever.
    pairs = [(200, 100), (100, 200)]
    order = C._descendants_of(100, pairs)
    assert 200 in order and len(order) == len(set(order)), "cycle must terminate, no dupes"


def _patch_native(monkeypatch):
    """Replace the OS-touching halves of the native reaper so the test never
    terminates a real pid; capture the reap order instead."""
    reaped = []
    monkeypatch.setattr(C, "_win_snapshot_pairs",
                        lambda: [(200, 100), (400, 200), (300, 100)])
    monkeypatch.setattr(C, "_win_terminate", lambda p: reaped.append(p))
    return reaped


def test_taskkill_timeout_falls_back_to_native_reaper(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")

    def _timeout(*a, **k):
        raise C.subprocess.TimeoutExpired(cmd="taskkill", timeout=10)
    monkeypatch.setattr(C.subprocess, "run", _timeout)
    reaped = _patch_native(monkeypatch)

    class _P:
        pid = 100
        def kill(self): pass
    C._kill_proc_tree(_P())
    assert reaped, "taskkill TIMEOUT must trigger the no-subprocess native reaper"
    assert reaped[-1] == 100, "the root must be reaped last (after its descendants)"
    assert reaped.index(400) < reaped.index(200), "native reaper must go deepest-first"


def test_taskkill_nonzero_falls_back_to_native_reaper(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(C.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 1})())
    reaped = _patch_native(monkeypatch)

    class _P:
        pid = 100
        def kill(self): pass
    C._kill_proc_tree(_P())
    assert reaped, "a NONZERO taskkill exit means it did not reap -- native fallback must fire"


def test_taskkill_success_skips_native_reaper(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(C.subprocess, "run",
                        lambda *a, **k: type("R", (), {"returncode": 0})())
    reaped = _patch_native(monkeypatch)
    killed = {}

    class _P:
        pid = 100
        def kill(self): killed["root"] = True
    C._kill_proc_tree(_P())
    assert reaped == [], "a clean taskkill must NOT trigger a redundant native reap"
    assert killed.get("root"), "the direct-handle backstop still fires on the success path"


def test_native_reapers_are_safe_noops_off_windows(monkeypatch):
    # On the POSIX test runner the ctypes halves must no-op, never raise.
    monkeypatch.setattr(os, "name", "posix")
    assert C._win_snapshot_pairs() == []
    C._win_terminate(424242)        # must not raise
    C._native_reap_tree(0)          # falsy root -> immediate return


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
