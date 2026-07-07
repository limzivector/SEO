"""2026-06-18 — living thesis-break monitor (feature #2 of the big build).

Structured machine-checkable kill-triggers + a DAILY sentinel that pings the day a
break happens (state worsening / newly-fired trigger / fresh filing) and stays
silent otherwise. Pins: metric resolution, trigger firing (and never firing falsely
off an unresolvable metric or stale data), state escalation, and the change-only
daily alerting with its persisted state cache.
"""
from __future__ import annotations
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_thesis as TH


def _score(composite=80.0, roic_value=55.0, roic_score=75.0, stale=False,
           grade_basis="fresh_annual", filed="2026-04-29"):
    return {
        "ok": True, "ticker": "AAA", "composite": composite, "grade": "A",
        "grade_basis": grade_basis, "stale": stale,
        "scores": {"roic": {"score": roic_score, "value": roic_value, "evidence": "x"}},
        "latest_filing": {"period_end": "2026-03-31", "filed": filed},
    }


# ── metric resolution ─────────────────────────────────────────────────────────
def test_resolve_composite_and_raw_value_and_score():
    s = _score()
    assert TH._resolve_metric(s, "composite")[0] == 80.0
    assert TH._resolve_metric(s, "roic")[0] == 55.0          # raw value
    assert TH._resolve_metric(s, "roic_score")[0] == 75.0    # 0-100 score
    assert TH._resolve_metric(s, "roic.score")[0] == 75.0
    assert TH._resolve_metric(s, "nonsense")[0] is None      # unresolvable


# ── trigger firing ────────────────────────────────────────────────────────────
def test_trigger_fires_on_raw_value():
    holding = {"trigger_metrics": [{"metric": "roic", "op": "<", "value": 60, "note": "moat"}]}
    fired = TH._eval_triggers(holding, _score(roic_value=55.0))
    assert len(fired) == 1 and "roic < 60" in fired[0]["desc"] and fired[0]["note"] == "moat"


def test_trigger_does_not_fire_when_healthy():
    holding = {"trigger_metrics": [{"metric": "roic", "op": "<", "value": 15}]}
    assert TH._eval_triggers(holding, _score(roic_value=55.0)) == []


def test_unresolvable_metric_never_fires():
    holding = {"trigger_metrics": [{"metric": "made_up_metric", "op": "<", "value": 100}]}
    assert TH._eval_triggers(holding, _score()) == []  # truth over a false alarm


def test_malformed_trigger_skipped():
    holding = {"trigger_metrics": [
        {"metric": "roic", "op": "??", "value": 100},      # bad op
        {"metric": "roic", "op": "<"},                      # no value
        "not-a-dict",
    ]}
    assert TH._eval_triggers(holding, _score(roic_value=5.0)) == []


# ── thesis_review escalates on a fired trigger ────────────────────────────────
def test_review_breaks_on_fired_trigger(monkeypatch, tmp_path):
    monkeypatch.setattr(TH, "HOLDINGS_DIR", tmp_path)
    monkeypatch.setattr(TH, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda tk: _score(composite=80.0, roic_value=10.0))}))
    TH.register_holding("AAA", weight_pct=20, entry_thesis="moat",
                        trigger_metrics=[{"metric": "roic", "op": "<", "value": 15}])
    rev = TH.thesis_review("AAA")
    assert rev["state"] == "thesis_break_imminent"
    assert rev["fired_triggers"] and "roic < 15" in rev["fired_triggers"][0]["desc"]
    # composite is healthy (80) so the ONLY reason is the structured trigger
    assert any("KILL-TRIGGER FIRED" in f for f in rev["flags"])


def test_review_stale_data_suppresses_triggers(monkeypatch, tmp_path):
    monkeypatch.setattr(TH, "HOLDINGS_DIR", tmp_path)
    # stale, non-hybrid -> review returns early as stale_data, no trigger fire
    monkeypatch.setattr(TH, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda tk: _score(roic_value=1.0, stale=True))}))
    TH.register_holding("AAA", weight_pct=20,
                        trigger_metrics=[{"metric": "roic", "op": "<", "value": 15}])
    rev = TH.thesis_review("AAA")
    assert rev["state"] == "stale_data"
    assert not rev.get("fired_triggers")  # never break off stale fundamentals


# ── daily sentinel: change-only alerting ──────────────────────────────────────
def _setup_daily(monkeypatch, tmp_path, score_fn):
    monkeypatch.setattr(TH, "HOLDINGS_DIR", tmp_path / "holdings")
    (tmp_path / "holdings").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(TH, "DATA_DIR", tmp_path)
    monkeypatch.setattr(TH, "MONITOR_STATE_PATH", tmp_path / "monitor_state.json")
    monkeypatch.setattr(TH, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(score_fn)}))


def test_daily_first_run_records_no_alert_then_alerts_on_break(monkeypatch, tmp_path):
    # healthy first
    _setup_daily(monkeypatch, tmp_path, lambda tk: _score(composite=80.0, roic_value=55.0))
    TH.register_holding("AAA", weight_pct=20,
                        trigger_metrics=[{"metric": "roic", "op": "<", "value": 15}])
    r1 = TH.thesis_daily_check()
    assert r1["changed"] == []  # first run: just records baseline, no noise

    # now ROIC collapses -> trigger fires -> alert
    monkeypatch.setattr(TH, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda tk: _score(composite=80.0, roic_value=10.0))}))
    r2 = TH.thesis_daily_check()
    assert len(r2["changed"]) == 1
    a = r2["changed"][0]
    assert a["ticker"] == "AAA" and a["state"] == "thesis_break_imminent"
    assert "THESIS BREAK" in r2["digest"]

    # third run, still broken but nothing NEW -> silent (no repeat ping)
    r3 = TH.thesis_daily_check()
    assert r3["changed"] == []


def test_daily_first_sight_of_broken_holding_is_silent(monkeypatch, tmp_path):
    # A holding that is ALREADY broken when the monitor first sees it must NOT
    # alert (weekly review covers standing state; daily reports CHANGES). No
    # deploy-day noise dump of pre-existing conditions.
    _setup_daily(monkeypatch, tmp_path, lambda tk: _score(composite=40.0, roic_value=5.0))
    TH.register_holding("AAA", weight_pct=20,
                        trigger_metrics=[{"metric": "roic", "op": "<", "value": 15}])
    r1 = TH.thesis_daily_check()
    assert r1["changed"] == []  # baseline recorded, silent
    # state was still recorded so a LATER new break elsewhere would diff correctly
    import json
    st = json.load(open(tmp_path / "monitor_state.json", encoding="utf-8"))
    assert st["AAA"]["state"] == "thesis_break_imminent"


def test_daily_alerts_on_new_filing(monkeypatch, tmp_path):
    _setup_daily(monkeypatch, tmp_path, lambda tk: _score(filed="2026-04-29"))
    TH.register_holding("AAA", weight_pct=20)
    TH.thesis_daily_check()  # baseline records filed 2026-04-29
    # a fresh 10-Q lands
    monkeypatch.setattr(TH, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda tk: _score(filed="2026-07-30"))}))
    r = TH.thesis_daily_check()
    assert len(r["changed"]) == 1
    assert "new filing" in " ".join(r["changed"][0]["reasons"])


def test_daily_no_holdings_is_silent(monkeypatch, tmp_path):
    _setup_daily(monkeypatch, tmp_path, lambda tk: _score())
    r = TH.thesis_daily_check()
    assert r["changed"] == [] and "no holdings" in r["summary"]


def test_register_preserves_triggers_on_update(monkeypatch, tmp_path):
    monkeypatch.setattr(TH, "HOLDINGS_DIR", tmp_path)
    TH.register_holding("AAA", weight_pct=20,
                        trigger_metrics=[{"metric": "roic", "op": "<", "value": 15}])
    # update weight only, omit trigger_metrics -> must keep the existing triggers
    TH.register_holding("AAA", weight_pct=25)
    h = TH._load_holding("AAA")
    assert h["trigger_metrics"] == [{"metric": "roic", "op": "<", "value": 15}]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
