"""2026-07-04 — the self-heal watchdog: makes detect->attempt->stage AUTONOMOUS.

The canary + auto_self_correct + staged-two-key machinery already existed but nothing ran
it on a clock, so a dark feed sat undetected until someone chatted. These pin the bounded
state machine: transient-proofing (2-strike confirm), the 6h per-issue cooldown, standing
down when a fix is already staged, and that it NEVER auto-dispatches on a healthy scan.
All side-effects (dispatch, ping, state file) are mocked -- hermetic.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as CL


def _wire(monkeypatch, diag, staged=False):
    """Isolate the watchdog: in-memory state, mocked health/dispatch/ping/pending."""
    state = {"d": {}}
    monkeypatch.setattr(CL, "_read_self_heal_state", lambda: state["d"])
    monkeypatch.setattr(CL, "_write_self_heal_state", lambda st: state.__setitem__("d", st))
    monkeypatch.setattr(CL, "diagnose_self_health", lambda: diag)
    monkeypatch.setattr(CL, "_pending_deploy_is_staged", lambda: staged)
    calls = {"dispatch": 0, "pings": []}
    monkeypatch.setattr(CL, "auto_self_correct", lambda force=False: calls.__setitem__("dispatch", calls["dispatch"] + 1) or {"ok": True, "dispatched": True})
    monkeypatch.setattr(CL, "_TG_SEND", lambda m: calls["pings"].append(m))
    return state, calls


_DARK = {"healthy": False, "issues": [{"severity": "high", "kind": "dark_live_feed", "evidence": "feed dark"}]}
_OK = {"healthy": True}


def test_healthy_scan_never_dispatches_and_clears_state(monkeypatch):
    state, calls = _wire(monkeypatch, _OK)
    state["d"] = {"kind": "dark_live_feed", "strikes": 1}   # stale strike from before
    r = CL.run_self_heal_watchdog()
    assert r["action"] == "none" and r["healthy"] is True
    assert calls["dispatch"] == 0 and state["d"] == {}       # strikes cleared on recovery


def test_first_strike_does_not_dispatch_transient_proof(monkeypatch):
    _, calls = _wire(monkeypatch, _DARK)
    r = CL.run_self_heal_watchdog()
    assert r["action"] == "watching" and r["strikes"] == 1
    assert calls["dispatch"] == 0                             # one blip != a dispatch


def test_second_consecutive_strike_dispatches_staged_fix(monkeypatch):
    state, calls = _wire(monkeypatch, _DARK)
    CL.run_self_heal_watchdog()                               # strike 1
    r = CL.run_self_heal_watchdog()                           # strike 2 -> confirmed
    assert r["action"] == "dispatched" and r["kind"] == "dark_live_feed"
    assert calls["dispatch"] == 1                             # exactly one engineer
    assert any("self-heal" in p for p in calls["pings"])     # Alex was pinged
    assert state["d"]["last_dispatch_epoch"] > 0             # cooldown clock started


def test_cooldown_blocks_redispatch_but_still_pings(monkeypatch):
    state, calls = _wire(monkeypatch, _DARK)
    CL.run_self_heal_watchdog(); CL.run_self_heal_watchdog()  # -> dispatched (1)
    r = CL.run_self_heal_watchdog()                           # still dark, within 6h
    assert r["action"] == "cooldown"
    assert calls["dispatch"] == 1                             # NOT re-dispatched
    assert any("cooldown" in p for p in calls["pings"])


def test_stands_down_when_a_fix_is_already_staged(monkeypatch):
    _, calls = _wire(monkeypatch, _DARK, staged=True)
    CL.run_self_heal_watchdog(); r = CL.run_self_heal_watchdog()
    assert r["action"] == "await_deploy"
    assert calls["dispatch"] == 0                             # never stacks on a queued fix
    assert any("deploy" in p for p in calls["pings"])


def test_non_high_issue_does_not_dispatch(monkeypatch):
    _, calls = _wire(monkeypatch, {"healthy": False,
                                   "issues": [{"severity": "medium", "kind": "x", "evidence": "e"}]})
    r = CL.run_self_heal_watchdog()
    assert r["action"] == "none" and calls["dispatch"] == 0


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
