"""2026-06-16 — quick_fix: in-turn surgical self-repair ("fix it in front of you").

Iron Mind's own edit→test→deploy loop as one tool: deterministic single edit, full
suite gate, AUTO-REVERT on red/syntax-error, and the SAME safety gate as self_fix
(trader/thesis/robinhood can only stage). These pin the safety-critical behaviors:
nothing broken ever ships, money-safety files never auto-deploy.
"""
from __future__ import annotations
import os
import sys
import subprocess

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as C

_TMP = os.path.join(str(C.BASE_DIR), "_qf_tmp_probe.py")


def _seed(text="x = 1\n"):
    with open(_TMP, "w", encoding="utf-8") as f:
        f.write(text)


def _clean():
    try:
        os.remove(_TMP)
    except FileNotFoundError:
        pass


def _no_git(monkeypatch):
    # neutralize git + restart so tests never touch the real repo/fleet
    def _run(cmd, *a, **k):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", _run)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: None)
    monkeypatch.setattr(C, "_current_head_sha", lambda: "deadbeef")
    monkeypatch.setattr(C, "_git_changed_files", lambda sha: [])
    monkeypatch.setattr(C, "_write_pending", lambda p: None)


def test_old_string_not_found(monkeypatch):
    _seed()
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "NOPE", "y = 2")
        assert r["ok"] is False and "not found" in r["error"]
        assert open(_TMP).read() == "x = 1\n"   # untouched
    finally:
        _clean()


def test_non_unique_refused(monkeypatch):
    _seed("a = 1\na = 1\n")
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "a = 1", "a = 2")
        assert r["ok"] is False and "×" in r["error"]
    finally:
        _clean()


def test_syntax_error_reverts(monkeypatch):
    _seed("x = 1\n")
    monkeypatch.setattr(C, "_run_suite_gate", lambda *a, **k: (True, "should not reach"))
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "x = 1", "x = (1")   # broken syntax
        assert r["ok"] is False and r.get("reverted") is True
        assert open(_TMP).read() == "x = 1\n"   # reverted
    finally:
        _clean()


def test_red_suite_reverts(monkeypatch):
    _seed("x = 1\n")
    monkeypatch.setattr(C, "_run_suite_gate", lambda *a, **k: (False, "1 failed"))
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "x = 1", "x = 2")
        assert r["ok"] is False and r.get("reverted") is True and "RED" in r["error"]
        assert open(_TMP).read() == "x = 1\n"   # reverted, nothing shipped
    finally:
        _clean()


def test_green_plumbing_armed_deploys(monkeypatch):
    _seed("x = 1\n")
    monkeypatch.setattr(C, "_run_suite_gate", lambda *a, **k: (True, "762 passed"))
    monkeypatch.setattr(C, "_self_deploy_armed", lambda: True)
    monkeypatch.setattr(C, "_touches_safety_locks", lambda files: [])
    _no_git(monkeypatch)
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "x = 1", "x = 2", why="probe")
        assert r["ok"] is True and r.get("deployed") is True and r["commit"] == "deadbeef"
        assert open(_TMP).read() == "x = 2\n"   # the edit stays (shipped)
    finally:
        _clean()


def test_green_but_not_armed_stages(monkeypatch):
    _seed("x = 1\n")
    monkeypatch.setattr(C, "_run_suite_gate", lambda *a, **k: (True, "762 passed"))
    monkeypatch.setattr(C, "_self_deploy_armed", lambda: False)
    monkeypatch.setattr(C, "_touches_safety_locks", lambda files: [])
    _no_git(monkeypatch)
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "x = 1", "x = 2")
        assert r["ok"] is True and r.get("staged") is True and r.get("deployed") is False
    finally:
        _clean()


def test_safety_lock_only_stages_even_when_armed(monkeypatch):
    _seed("x = 1\n")
    monkeypatch.setattr(C, "_run_suite_gate", lambda *a, **k: (True, "762 passed"))
    monkeypatch.setattr(C, "_self_deploy_armed", lambda: True)
    # simulate the edit touching a money-safety file
    monkeypatch.setattr(C, "_touches_safety_locks", lambda files: ["iron_mind_trader.py"])
    _no_git(monkeypatch)
    try:
        r = C.quick_fix("_qf_tmp_probe.py", "x = 1", "x = 2")
        assert r["ok"] is True and r.get("staged") is True and r.get("deployed") is False
        assert "two-key" in r["note"].lower()
    finally:
        _clean()


def test_path_escape_refused(monkeypatch):
    r = C.quick_fix("../../etc/passwd", "a", "b")
    assert r["ok"] is False and "escape" in r["error"]


def test_registered_as_tool():
    assert "quick_fix" in C.ENGINEERING_TOOL_IMPLS


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
