"""2026-07-02 — resync_schedules must skip DISABLED tasks.

A disabled recurring task is parked (its next_run pushed ~10yr out). resync_schedules
recomputes next_run for recurring tasks after a trigger-alias heal — but it used to do so
for EVERY recurring task, including disabled ones, overwriting the far-future park sentinel
with a real fire time and silently un-parking a deliberately-stopped schedule. It must only
heal LIVE tasks.
"""
from __future__ import annotations
import os
import sys
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_tasks as TK


def _wire(monkeypatch, tmp_path, tasks):
    f = tmp_path / "tasks.json"
    monkeypatch.setattr(TK, "TASKS_FILE", str(f))
    TK._save_tasks(tasks)
    return f


def test_disabled_parked_task_not_resynced(tmp_path, monkeypatch):
    now = datetime.now(TK.PACIFIC)
    parked = (now + timedelta(days=365 * 10)).isoformat()
    tasks = [{
        "id": "t1", "name": "parked daily", "enabled": False,
        "trigger": {"type": "daily", "at": "09:00"},
        "last_run": None, "next_run": parked,
    }]
    _wire(monkeypatch, tmp_path, tasks)
    r = TK.resync_schedules()
    after = TK._load_tasks()[0]
    assert after["next_run"] == parked, "a disabled/parked task must NOT be resynced (stays parked)"
    assert all(c["name"] != "parked daily" for c in r["changed"])


def test_enabled_task_still_resynced(tmp_path, monkeypatch):
    now = datetime.now(TK.PACIFIC)
    tasks = [{
        "id": "t2", "name": "live daily", "enabled": True,
        "trigger": {"type": "daily", "at": "09:00"},
        "last_run": None, "next_run": "1999-01-01T09:00:00-08:00",  # obviously stale
    }]
    _wire(monkeypatch, tmp_path, tasks)
    r = TK.resync_schedules()
    after = TK._load_tasks()[0]
    assert after["next_run"] != "1999-01-01T09:00:00-08:00", "a live task must be healed"
    assert r["resynced"] == 1


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
