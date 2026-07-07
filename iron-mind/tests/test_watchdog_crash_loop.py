"""2026-06-15: a crash-looping app was invisible to the watchdog.

mcp orphan/port war respawned ~100x over 48 MINUTES silently -- it boots then
dies every ~30s, so it shows 'online' between crashes and BOTH the not-online
check and the hung-heartbeat check miss it. A crash-looping mcp = the brain's
tools intermittently down = the fabrication/"no tools" failures. The watchdog
now watches the pm2 restart-count delta and ALERTS (a plain restart can't fix a
crash loop -- it needs stop/sweep/start or a code fix).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_watchdog as W


def _reset():
    W._restart_baseline.clear()
    W._last_crashloop_alert.clear()


def test_crash_loop_fires_an_alert(monkeypatch):
    _reset()
    alerts = []
    monkeypatch.setattr(W, "_alert", alerts.append)
    monkeypatch.setattr(W, "_mcp_serving", lambda: False)  # 2026-07-05: real crash = port NOT serving (2868159 guard)
    app = "iron-mind-mcp"
    W._check_crash_loops({app: 100})            # establish baseline -- no alert
    assert not alerts
    looping = W._check_crash_loops({app: 106})   # +6 >= threshold(5) within window
    assert app in looping and alerts and "CRASH-LOOPING" in alerts[0]
    print("PASS test_crash_loop_fires_an_alert")


def test_below_threshold_does_not_alert(monkeypatch):
    _reset()
    alerts = []
    monkeypatch.setattr(W, "_alert", alerts.append)
    monkeypatch.setattr(W, "_mcp_serving", lambda: False)  # 2026-07-05: real crash = port NOT serving (2868159 guard)
    app = "iron-mind-mcp"
    W._check_crash_loops({app: 100})
    W._check_crash_loops({app: 102})            # +2 < threshold -- normal churn
    W._check_crash_loops({app: 104})            # +4 cumulative, still < 5
    assert not alerts, "ordinary restarts must NOT be flagged as a crash loop"
    print("PASS test_below_threshold_does_not_alert")


def test_alert_is_cooldown_limited(monkeypatch):
    _reset()
    alerts = []
    monkeypatch.setattr(W, "_alert", alerts.append)
    monkeypatch.setattr(W, "_mcp_serving", lambda: False)  # 2026-07-05: real crash = port NOT serving (2868159 guard)
    app = "iron-mind-mcp"
    W._check_crash_loops({app: 100})
    W._check_crash_loops({app: 110})            # alert #1
    W._check_crash_loops({app: 120})            # would alert again but cooldown holds
    assert len(alerts) == 1, "at most one crash-loop alert per cooldown window"
    print("PASS test_alert_is_cooldown_limited")


def test_crash_loop_alerts_not_restarts(monkeypatch):
    # crash-loop handling must NEVER call _restart (a restart can't fix the loop
    # and can worsen an orphan war).
    _reset()
    monkeypatch.setattr(W, "_alert", lambda *a, **k: None)
    restarted = []
    monkeypatch.setattr(W, "_restart", lambda *a, **k: restarted.append(a))
    W._check_crash_loops({"iron-mind-mcp": 100})
    W._check_crash_loops({"iron-mind-mcp": 110})
    assert not restarted, "a crash loop is alerted, never auto-restarted"
    print("PASS test_crash_loop_alerts_not_restarts")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_serving_mcp_suppresses_churn_alert(monkeypatch):
    """2868159 false-alarm guard: a restart-count climb while the port is SERVING is
    benign deferring-twin churn -- never a CRASH-LOOPING alert (the boy-who-cried-wolf
    failure that buried the real 915-restart orphan churn in noise)."""
    _reset()
    alerts = []
    monkeypatch.setattr(W, "_alert", alerts.append)
    monkeypatch.setattr(W, "_mcp_serving", lambda: True)
    app = "iron-mind-mcp"
    W._check_crash_loops({app: 100})
    looping = W._check_crash_loops({app: 120})       # huge climb, but server is healthy
    assert not looping and not alerts                 # suppressed, window reset
