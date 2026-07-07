"""2026-06-18 — scheduled-task trigger aliases.

5 module SCHEDULER_TASKs (universe scanner, screener, dip-alert, 2 earnings briefs)
declared their fire time as hour_pt/minute_pt/day_of_week, but _compute_next_run only
read "at"/"day" — so they silently defaulted to 09:00 / Monday. The fix teaches
_compute_next_run those aliases (and resync_schedules() heals already-persisted tasks).
"""
from __future__ import annotations
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_tasks as TK

PACIFIC = ZoneInfo("America/Los_Angeles")
_NOW = datetime(2026, 6, 18, 10, 0, tzinfo=PACIFIC)  # Thursday 10:00 AM


def test_daily_hour_pt_alias_honored():
    # daily 12:30 PM via hour_pt/minute_pt
    nr = datetime.fromisoformat(TK._compute_next_run(
        {"type": "daily", "hour_pt": 12, "minute_pt": 30}, _NOW))
    assert (nr.hour, nr.minute) == (12, 30)


def test_daily_at_still_works():
    nr = datetime.fromisoformat(TK._compute_next_run(
        {"type": "daily", "at": "04:30"}, _NOW))
    assert (nr.hour, nr.minute) == (4, 30)
    # 04:30 is before 10:00 now -> tomorrow
    assert nr.day == 19


def test_weekly_day_of_week_alias_honored():
    # weekly Sunday 07:00 via day_of_week/hour_pt — the universe scanner's shape
    nr = datetime.fromisoformat(TK._compute_next_run(
        {"type": "weekly", "day_of_week": "sunday", "hour_pt": 7, "minute_pt": 0}, _NOW))
    assert nr.weekday() == 6  # Sunday
    assert (nr.hour, nr.minute) == (7, 0)
    # next Sunday from Thursday 6/18 is 6/21
    assert nr.day == 21


def test_at_takes_precedence_over_hour_pt():
    nr = datetime.fromisoformat(TK._compute_next_run(
        {"type": "daily", "at": "06:00", "hour_pt": 12}, _NOW))
    assert nr.hour == 6


def test_resync_corrects_stale_next_run(monkeypatch, tmp_path):
    store = str(tmp_path / "tasks.json")
    monkeypatch.setattr(TK, "TASKS_FILE", store)
    # Seed a task with a deliberately wrong next_run (as if computed by old logic).
    import json
    seed = [{
        "id": "abc123", "name": "universe_scan",
        "prompt": "x",
        "trigger": {"type": "weekly", "day_of_week": "sunday", "hour_pt": 7, "minute_pt": 0},
        "created": _NOW.isoformat(), "last_run": None,
        "next_run": "2026-06-22T09:00:00-07:00",  # wrong: Monday 09:00 (old default)
        "enabled": True, "history": [],
    }]
    with open(store, "w", encoding="utf-8") as f:
        json.dump(seed, f)
    res = TK.resync_schedules()
    assert res["resynced"] == 1
    fixed = TK.list_tasks().get("tasks")[0]
    nr = datetime.fromisoformat(fixed["next_run"])
    assert nr.weekday() == 6 and nr.hour == 7  # now Sunday 07:00


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
