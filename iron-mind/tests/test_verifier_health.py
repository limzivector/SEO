"""2026-06-29 — Verify-the-verifier (the watchdog on the watchdogs).

Pins the load-bearing invariants of iron_mind_verifier_health.assess:
  - an all-graded / empty system is HEALTHY and silent (no false alarms on quiet),
  - a stale (or absent) learning-loop heartbeat alarms — but only once work exists,
  - a per-lane row overdue past its horizon + grace while still ungraded alarms,
  - the grace window absorbs a just-due row (no premature alarm),
  - only deterministic (resolve-carrying) calibration rows count toward the alarm,
  - run_verifier_health stays silent (no ping) when healthy and pings on a real alarm.
"""
from __future__ import annotations
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_verifier_health as VH

PACIFIC = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 6, 29, 22, 30, tzinfo=PACIFIC)


def _ago(days):
    return (NOW - timedelta(days=days)).isoformat()


def _today_str(days_ago=0):
    return (NOW - timedelta(days=days_ago)).date().isoformat()


# ── healthy / quiet ───────────────────────────────────────────────────────────
def test_empty_system_is_healthy_and_silent():
    res = VH.assess(NOW, None, {})
    assert res["healthy"] is True and res["alarms"] == []


def test_all_graded_is_healthy():
    lanes = {
        "calibration": [{"deadline": _ago(40), "graded": True,
                         "resolve": {"ticker": "NVDA"}}],
        "attribution": [{"ts": _ago(40), "horizon_days": 30, "scored": True}],
        "grade_outcomes": [{"ts": _ago(120), "horizon_days": 90, "scored": True}],
        "council": [{"ts": _ago(120), "horizon_days": 90, "scored": True}],
    }
    res = VH.assess(NOW, _today_str(0), lanes)
    assert res["healthy"] is True and res["alarms"] == []


# ── heartbeat ─────────────────────────────────────────────────────────────────
def test_stale_heartbeat_alarms_when_work_exists():
    lanes = {"attribution": [{"ts": _ago(1), "horizon_days": 30, "scored": False}]}
    res = VH.assess(NOW, _today_str(5), lanes)   # last resolution 5 days ago
    assert res["healthy"] is False
    assert any("heartbeat DOWN" in a for a in res["alarms"])
    assert res["heartbeat_days"] == 5


def test_missing_heartbeat_alarms_when_work_exists():
    lanes = {"attribution": [{"ts": _ago(1), "horizon_days": 30, "scored": False}]}
    res = VH.assess(NOW, None, lanes)
    assert res["healthy"] is False
    assert any("no resolution stamp" in a for a in res["alarms"])


def test_fresh_heartbeat_no_heartbeat_alarm():
    lanes = {"attribution": [{"ts": _ago(1), "horizon_days": 30, "scored": True}]}
    res = VH.assess(NOW, _today_str(1), lanes)   # 1 day ago < 2-day slack
    assert all("heartbeat" not in a for a in res["alarms"])


def test_empty_system_never_heartbeat_alarms():
    # No rows anywhere -> a missing stamp is brand-new, not a failure.
    res = VH.assess(NOW, None, {})
    assert res["alarms"] == []


# ── per-lane overdue ──────────────────────────────────────────────────────────
def test_overdue_ungraded_attribution_alarms():
    lanes = {"attribution": [{"ts": _ago(40), "horizon_days": 30, "scored": False}]}
    res = VH.assess(NOW, _today_str(0), lanes)
    assert res["healthy"] is False
    assert any("attribution:" in a and "overdue" in a for a in res["alarms"])
    assert res["lanes"]["attribution"]["overdue_ungraded"] == 1
    assert res["lanes"]["attribution"]["oldest_overdue_days"] == 10  # 40 - 30 horizon


def test_just_due_within_grace_does_not_alarm():
    # horizon elapsed only 1 day ago -> inside the 3-day grace -> healthy.
    lanes = {"grade_outcomes": [{"ts": _ago(91), "horizon_days": 90, "scored": False}]}
    res = VH.assess(NOW, _today_str(0), lanes)
    assert res["lanes"]["grade_outcomes"]["overdue_ungraded"] == 0
    assert res["healthy"] is True


def test_calibration_only_counts_resolve_rows():
    lanes = {"calibration": [
        # deterministic, overdue, ungraded -> should count
        {"deadline": _ago(10), "graded": False, "resolve": {"ticker": "NVDA"}},
        # manual business prediction (no resolve), overdue -> NOT a scorer failure
        {"deadline": _ago(10), "graded": False},
    ]}
    res = VH.assess(NOW, _today_str(0), lanes)
    assert res["lanes"]["calibration"]["overdue_ungraded"] == 1


def test_council_overdue_alarms():
    lanes = {"council": [{"ts": _ago(100), "horizon_days": 90, "scored": False}]}
    res = VH.assess(NOW, _today_str(0), lanes)
    assert any("council:" in a for a in res["alarms"])


# ── Check C: recurring-output freshness (the 7/1 dark-board class) ────────────
def test_recurring_fresh_is_silent():
    res = VH.assess(NOW, None, {}, recurring_ages={"weekly_board": 2.0, "memory_consolidation": 0.5})
    assert res["healthy"] is True
    assert res["recurring"]["weekly_board"]["age_days"] == 2.0


def test_recurring_stale_alarms():
    # 28d stale against a 9d cadence -> the loop is running dark.
    res = VH.assess(NOW, None, {}, recurring_ages={"weekly_board": 28.0, "memory_consolidation": 0.5})
    assert res["healthy"] is False
    assert any("weekly_board" in a and "stale" in a for a in res["alarms"])


def test_recurring_never_written_alarms():
    res = VH.assess(NOW, None, {}, recurring_ages={"weekly_board": None, "memory_consolidation": 0.5})
    assert res["healthy"] is False
    assert any("NEVER been written" in a for a in res["alarms"])


def test_recurring_omitted_skips_check_c():
    # Pure-core callers that don't touch disk must not be forced to fake ages.
    res = VH.assess(NOW, None, {})
    assert res["recurring"] == {} and res["healthy"] is True


def test_runtime_feeds_recurring_ages(monkeypatch, tmp_path):
    # run_verifier_health measures the artifact's real mtime and feeds Check C.
    monkeypatch.setattr(VH, "_read_learning_loop_date", lambda: _today_str(0))
    monkeypatch.setattr(VH, "_load_jsonl", lambda _p: [])
    monkeypatch.setattr(VH, "_tg", lambda msg, tag: None)
    board = tmp_path / "compounder_history.jsonl"
    board.write_text("{}\n")
    monkeypatch.setattr(VH, "DATA_DIR", str(tmp_path), raising=False)
    res = VH.run_verifier_health(notify=False)
    age = res["recurring"]["weekly_board"]["age_days"]
    assert age is not None and age < 1.0


# ── runtime: silent when healthy, pings on alarm, notify gate ─────────────────
def test_run_verifier_health_silent_when_healthy(monkeypatch):
    monkeypatch.setattr(VH, "_read_learning_loop_date", lambda: _today_str(0))
    monkeypatch.setattr(VH, "_load_jsonl", lambda _p: [])
    pings = []
    monkeypatch.setattr(VH, "_tg", lambda msg, tag: pings.append((msg, tag)))
    res = VH.run_verifier_health(notify=True)
    assert res["ok"] is True and res["healthy"] is True
    assert pings == []   # silent: clean phone


def test_run_verifier_health_pings_on_alarm_and_respects_notify(monkeypatch):
    monkeypatch.setattr(VH, "_read_learning_loop_date", lambda: None)
    monkeypatch.setattr(VH, "_load_jsonl", lambda _p: [])
    monkeypatch.setattr(VH, "assess", lambda *a, **k: {
        "ok": True, "healthy": False, "alarms": ["attribution: 2 row(s) overdue & ungraded"],
        "heartbeat_days": 9, "learning_loop_date": None, "lanes": {}})
    pings = []
    monkeypatch.setattr(VH, "_tg", lambda msg, tag: pings.append((msg, tag)))

    res = VH.run_verifier_health(notify=True)
    assert res["healthy"] is False
    assert len(pings) == 1 and pings[0][1] == "verifier_health"

    pings.clear()
    VH.run_verifier_health(notify=False)   # on-demand tool path -> no double-surface
    assert pings == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
