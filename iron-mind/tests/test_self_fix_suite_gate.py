"""2026-06-15 stress red-team: the self-fix deploy gate was honor-system.

The strongest stated guarantee -- "the full suite gates every deploy" -- was a
PROMPT instruction to the engineer plus a self-reported `tests_passed` flag that
the gate never even read. Neither the auto-deploy path nor the human 'deploy'
path ran pytest. So a green-LOOKING fix whose suite was actually red (or skipped)
could ship to the live fleet.

Fix: _run_suite_gate() runs the real suite, fail-closed, and BOTH deploy paths
gate on it. Also: iron_mind_robinhood.py (2nd account wall + live-order submit)
added to the two-key safety-lock list.
"""
from __future__ import annotations
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as C


def _setup(monkeypatch, suite_ok, armed=True):
    monkeypatch.setattr(C, "_self_deploy_armed", lambda: armed)
    monkeypatch.setattr(C, "_run_suite_gate",
                        lambda timeout=420: (suite_ok, "1 passed" if suite_ok else "1 failed, 1 error"))
    monkeypatch.setattr(C, "_current_head_sha", lambda: "abc1234")
    monkeypatch.setattr(C, "_git_changed_files", lambda sha: [])
    written = {}
    monkeypatch.setattr(C, "_write_pending", lambda p: written.update(p))
    monkeypatch.setattr(C, "_TG_SEND", lambda *a, **k: None)
    popens = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: popens.append(a) or None)
    return written, popens


def test_red_suite_blocks_autodeploy(monkeypatch):
    written, popens = _setup(monkeypatch, suite_ok=False)
    C._stage_pending_deploy("fix the dispatch retry",
                            {"ok": True, "files_changed": ["iron_mind_tasks.py"], "tests_passed": True})
    assert written.get("status") == "ready", "a red suite must NOT auto-deploy"
    assert not popens, "no fleet restart may fire on a red suite"
    print("PASS test_red_suite_blocks_autodeploy")


def test_green_suite_autodeploys(monkeypatch):
    written, popens = _setup(monkeypatch, suite_ok=True)
    C._stage_pending_deploy("fix the dispatch retry",
                            {"ok": True, "files_changed": ["iron_mind_tasks.py"], "tests_passed": True})
    assert written.get("status") == "deploying", "a verified-green plumbing fix auto-deploys"
    assert popens, "green suite fires the fleet restart"
    print("PASS test_green_suite_autodeploys")


def test_lying_tests_passed_cannot_ship_a_red_suite(monkeypatch):
    # engineer claims tests_passed True but the REAL suite is red -> blocked.
    written, popens = _setup(monkeypatch, suite_ok=False)
    C._stage_pending_deploy("x", {"ok": True, "files_changed": ["iron_mind_web.py"], "tests_passed": True})
    assert not popens and written.get("status") == "ready", \
        "the gate runs the suite itself -- a lying tests_passed is irrelevant"
    print("PASS test_lying_tests_passed_cannot_ship_a_red_suite")


def test_robinhood_is_two_key_safety_locked(monkeypatch):
    assert C._touches_safety_locks(["iron_mind_robinhood.py"]), \
        "robinhood layer (account wall + live submit) must be a safety lock"
    # even green + armed, a safety-core change stages for the key, never auto-ships
    written, popens = _setup(monkeypatch, suite_ok=True)
    C._stage_pending_deploy("tweak the broker layer",
                            {"ok": True, "files_changed": ["iron_mind_robinhood.py"], "tests_passed": True})
    assert written.get("status") == "ready" and written.get("safety_gated") is True
    assert not popens, "a safety-core change never auto-deploys, suite-green or not"
    print("PASS test_robinhood_is_two_key_safety_locked")


def test_suite_gate_fails_closed_on_error(monkeypatch):
    # if pytest can't even run, the gate must report NOT passed.
    def _boom(*a, **k):
        raise OSError("python not found")
    monkeypatch.setattr(subprocess, "run", _boom)
    ok, summ = C._run_suite_gate(timeout=5)
    assert ok is False and "fail" in summ.lower()
    print("PASS test_suite_gate_fails_closed_on_error")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
