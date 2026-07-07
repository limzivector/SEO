"""The 6/27 'grade_snapshot_weekly SENTINEL DID NOT RUN' fix.

Two parts:
(1) the scheduler runs registered bookkeeping tasks as DETERMINISTIC code (no brain),
    so they can't timeout/empty-reply and falsely report 'did not run';
(2) record_grades batch-grades in parallel (with a serial fallback) so the snapshot
    is fast and robust.
"""
from __future__ import annotations
import sys
import types
import iron_mind_tasks as T


def test_grade_tasks_registered_as_direct():
    assert "grade_snapshot_weekly" in T._DIRECT_TASK_FNS
    assert "grade_outcome_scoring" in T._DIRECT_TASK_FNS


def test_all_direct_tasks_resolve_to_callables():
    # every registered (module, fn) must import to a real zero-arg callable, or the
    # scheduler would [ERROR] on it instead of doing the bookkeeping.
    import importlib
    for name, (mod_name, fn_name) in T._DIRECT_TASK_FNS.items():
        mod = importlib.import_module(mod_name)
        fn = getattr(mod, fn_name, None)
        assert callable(fn), f"{name} -> {mod_name}.{fn_name} not callable"


def test_summarize_direct_result():
    assert T._summarize_direct_result("x", {"ok": True, "recorded": 5}) == "NO_ACTION"
    assert T._summarize_direct_result("x", {"ok": False, "error": "boom"}).startswith("[ERROR]")
    assert T._summarize_direct_result("x", None) == "NO_ACTION"


def test_run_direct_task_calls_function_no_brain(monkeypatch):
    # stub a module with a zero-arg fn; register + run it. No _AGENT_FN involved.
    mod = types.ModuleType("fake_direct_mod")
    calls = []
    mod.snap = lambda: (calls.append(1) or {"ok": True, "recorded": 3})
    monkeypatch.setitem(sys.modules, "fake_direct_mod", mod)
    T.register_direct_task("fake_snapshot", "fake_direct_mod", "snap")
    out = T._run_direct_task("fake_snapshot")
    assert out == "NO_ACTION" and calls == [1]


def test_record_grades_uses_parallel_batch(monkeypatch):
    import iron_mind_grade_tracker as GT

    class _Comp:
        batch_calls = []
        def compounder_score_batch(self, tickers, fresh=True):
            _Comp.batch_calls.append(list(tickers))
            return {"ok": True, "grades": [
                {"ticker": t, "grade": "A", "composite": 90.0, "stale": False,
                 "grade_basis": "live"} for t in tickers]}
        def compounder_score(self, t):
            raise AssertionError("serial path used despite a working batch")

    monkeypatch.setattr(GT, "COMPOUNDER", _Comp())
    monkeypatch.setattr(GT, "_default_universe", lambda: ["AAA", "BBB", "CCC"])
    monkeypatch.setattr(GT, "_live_price", lambda t: 100.0)
    monkeypatch.setattr(GT, "_load_all", lambda: [])
    appended = []
    monkeypatch.setattr(GT, "_append", lambda e: appended.append(e))

    r = GT.record_grades()
    assert r["ok"] and r["recorded"] == 3
    assert len(_Comp.batch_calls) == 1                      # ONE parallel call, not 3 serial
    assert sorted(_Comp.batch_calls[0]) == ["AAA", "BBB", "CCC"]
    assert {e["ticker"] for e in appended} == {"AAA", "BBB", "CCC"}


def test_record_grades_serial_fallback_when_batch_missing(monkeypatch):
    import iron_mind_grade_tracker as GT

    class _Comp:  # no compounder_score_batch attribute -> serial fallback
        def compounder_score(self, t):
            return {"grade": "B", "composite": 75.0, "stale": False, "grade_basis": "live"}

    comp = _Comp()
    monkeypatch.setattr(GT, "COMPOUNDER", comp)
    monkeypatch.setattr(GT, "_default_universe", lambda: ["ZZZ"])
    monkeypatch.setattr(GT, "_live_price", lambda t: 50.0)
    monkeypatch.setattr(GT, "_load_all", lambda: [])
    appended = []
    monkeypatch.setattr(GT, "_append", lambda e: appended.append(e))
    r = GT.record_grades()
    assert r["recorded"] == 1 and appended[0]["ticker"] == "ZZZ"
