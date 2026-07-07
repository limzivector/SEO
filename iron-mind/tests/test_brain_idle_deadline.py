"""2026-06-16 — the brain runs until DONE, not until a clock (Alex: "no more hard
limits, work like you"). _run_claude_p was rebuilt from a total-wall-clock kill to
an IDLE kill: a turn lives as long as it emits output (progress), and dies only on
a genuine silent hang. These drive real subprocesses to prove the behavior.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T

PY = sys.executable


def test_completes_when_making_progress():
    # emits, pauses < idle, emits again, exits -> completes cleanly, all output kept
    code = "import time,sys\nprint('a',flush=True)\ntime.sleep(1)\nprint('b',flush=True)"
    out, err, rc = T._run_claude_p([PY, "-c", code], "", os.environ.copy(),
                                   timeout=30, idle_timeout=4)
    assert rc == 0, (rc, err)
    assert "a" in out and "b" in out


def test_idle_hang_is_killed():
    # zero output for longer than idle_timeout -> killed (rc -9), fast (not the backstop)
    code = "import time\ntime.sleep(20)"
    import time as _t
    t0 = _t.time()
    out, err, rc = T._run_claude_p([PY, "-c", code], "", os.environ.copy(),
                                   timeout=60, idle_timeout=2)
    elapsed = _t.time() - t0
    assert rc == -9
    assert elapsed < 12, f"idle kill should be ~2-4s, took {elapsed:.1f}s"


def test_long_but_active_survives_past_old_wall():
    # 6s of work emitting every 1s -> idle (3s) never fires; the turn is NOT killed
    # even though it runs far longer than a short total wall would have allowed.
    code = "import time,sys\nfor i in range(6):\n print(i,flush=True)\n time.sleep(1)"
    out, err, rc = T._run_claude_p([PY, "-c", code], "", os.environ.copy(),
                                   timeout=120, idle_timeout=3)
    assert rc == 0, (rc, err)
    assert all(str(i) in out for i in range(6))


def test_on_line_callback_streams():
    seen = []
    code = "import sys\nfor i in range(3):\n print('L%d'%i,flush=True)"
    out, err, rc = T._run_claude_p([PY, "-c", code], "", os.environ.copy(),
                                   timeout=30, idle_timeout=5,
                                   on_line=lambda ln: seen.append(ln))
    assert rc == 0
    assert sum("L" in s for s in seen) == 3   # every line surfaced live


def test_tool_inflight_survives_past_normal_idle(monkeypatch):
    # 2026-06-17: a long SILENT tool call (emits tool_use, then quiet while it runs)
    # must NOT be idle-killed -- that killed a live compounder_rank turn. With a tool
    # in flight, the budget is the longer _TOOL_INFLIGHT_IDLE_SEC, not idle_timeout.
    monkeypatch.setattr(T, "_TOOL_INFLIGHT_IDLE_SEC", 6)
    code = ('import time,sys\n'
            'print(\'{"type":"tool_use","name":"compounder_rank"}\',flush=True)\n'
            'time.sleep(4)\n'   # > idle_timeout(2) but < tool budget(6): a running tool
            'print(\'{"type":"tool_result"}\',flush=True)\n'
            'print("done",flush=True)')
    out, err, rc = T._run_claude_p([PY, "-c", code], "", os.environ.copy(),
                                   timeout=30, idle_timeout=2)
    assert rc == 0 and "done" in out, (rc, out[-120:])


def test_silent_hang_with_no_tool_still_dies_fast(monkeypatch):
    # no tool in flight -> the tight idle budget still catches a real hang quickly
    monkeypatch.setattr(T, "_TOOL_INFLIGHT_IDLE_SEC", 6)
    code = "import time\ntime.sleep(20)"
    import time as _t
    t0 = _t.time()
    out, err, rc = T._run_claude_p([PY, "-c", code], "", os.environ.copy(),
                                   timeout=60, idle_timeout=2)
    assert rc == -9 and (_t.time() - t0) < 10


def test_constants_no_total_wall():
    # the brain backstop is far above any real turn; outer wall sits above it.
    assert T.BRAIN_IDLE_KILL_SEC <= 300
    assert T.BRAIN_ABS_BACKSTOP_SEC >= 900
    assert T.MAX_TURN_SEC > T.BRAIN_ABS_BACKSTOP_SEC


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
