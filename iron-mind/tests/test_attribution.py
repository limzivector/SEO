"""2026-06-18 — Signal Attribution & Decision Intelligence.

The fund that knows itself: every module's recommendation is tagged, marked to forward
P&L (alpha vs SPY), and attributed by source. Pins: the STANCE trick (a correctly-
avoided crasher scores positive like a long that rips), recording + dedup, P&L marking
math, the scorecard verdicts, the cyclical-override lane from grade_outcomes, and the
unified consolidated view.
"""
from __future__ import annotations
import json
import os
import sys
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_attribution as AT


def _iso(days_ago=0):
    return (AT._now() - timedelta(days=days_ago)).isoformat(timespec="seconds")


def _fin(prices):
    return type("F", (), {"finviz_quote": staticmethod(
        lambda t: {"Price": prices.get(t)} if prices.get(t) is not None else {})})


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(AT, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(AT, "ATTR_LOG", str(tmp_path / "attribution.jsonl"))


# ── record + dedup ────────────────────────────────────────────────────────────────
def test_record_and_dedup(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(AT, "FIN", _fin({"WING": 100.0, "SPY": 500.0}))
    eid = AT.record("edge", "WING", "long")
    assert eid and AT._read_jsonl(AT.ATTR_LOG)[0]["price0"] == 100.0
    # same source+ticker within dedup window -> no second row
    assert AT.record("edge", "WING", "long") is None
    assert len(AT._read_jsonl(AT.ATTR_LOG)) == 1


def test_record_needs_price(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(AT, "FIN", _fin({}))  # no price
    assert AT.record("edge", "ZZZZ", "long") is None


# ── the stance trick: avoid that craters scores POSITIVE ──────────────────────────
def test_stance_long_vs_avoid_pnl(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    # seed two matured decisions directly
    AT._append({"id": "L", "ts": _iso(100), "source": "edge", "ticker": "UP",
                "stance": "long", "horizon_days": 90, "price0": 100.0, "spy0": 500.0,
                "scored": False})
    AT._append({"id": "A", "ts": _iso(100), "source": "bunker", "ticker": "DOWN",
                "stance": "avoid", "horizon_days": 90, "price0": 100.0, "spy0": 500.0,
                "scored": False})
    # UP +20% (SPY +10 -> alpha +10 -> long contribution +10)
    # DOWN -20% (SPY +10 -> alpha -30 -> avoid contribution +30: correctly dodged)
    monkeypatch.setattr(AT, "FIN", _fin({"UP": 120.0, "DOWN": 80.0, "SPY": 550.0}))
    AT.score_due()
    rows = {e["id"]: e for e in AT._read_jsonl(AT.ATTR_LOG)}
    assert rows["L"]["alpha_pct"] == 10.0 and rows["L"]["edge_contribution_pct"] == 10.0
    assert rows["A"]["alpha_pct"] == -30.0 and rows["A"]["edge_contribution_pct"] == 30.0


def test_not_due_stays_unscored(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    AT._append({"id": "X", "ts": _iso(10), "source": "edge", "ticker": "X",
                "stance": "long", "horizon_days": 90, "price0": 100.0, "spy0": 500.0,
                "scored": False})
    monkeypatch.setattr(AT, "FIN", _fin({"X": 130.0, "SPY": 550.0}))
    assert AT.score_due()["scored"] == 0


# ── scorecard verdicts ────────────────────────────────────────────────────────────
def _seed_scored(monkeypatch, tmp_path, source, contribs, stance="long"):
    _isolate(monkeypatch, tmp_path)
    rows = []
    for i, c in enumerate(contribs):
        rows.append({"id": f"{source}{i}", "ts": _iso(95), "source": source,
                     "ticker": f"T{i}", "stance": stance, "horizon_days": 90,
                     "price0": 100.0, "scored": True, "fwd_return_pct": c,
                     "alpha_pct": c, "edge_contribution_pct": c})
    with open(AT.ATTR_LOG, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_scorecard_printing_vs_bleeding(monkeypatch, tmp_path):
    _seed_scored(monkeypatch, tmp_path, "edge", [8, 10, 6, 12, 9, 7, 11, 5])  # n8, avg~8.5
    # also seed a bleeder
    with open(AT.ATTR_LOG, "a", encoding="utf-8") as f:
        for i in range(8):
            f.write(json.dumps({"id": f"b{i}", "ts": _iso(95), "source": "macro_overlay",
                                "ticker": f"B{i}", "stance": "long", "horizon_days": 90,
                                "price0": 100.0, "scored": True, "fwd_return_pct": -5,
                                "alpha_pct": -5, "edge_contribution_pct": -5}) + "\n")
    sc = AT.signal_scorecard()
    by = {s["source"]: s for s in sc["by_source"]}
    assert by["edge"]["verdict"] == "PRINTING"
    assert by["macro_overlay"]["verdict"] == "BLEEDING"
    # printing ranks above bleeding
    assert sc["by_source"][0]["source"] == "edge"


def test_scorecard_thin_sample_is_building(monkeypatch, tmp_path):
    _seed_scored(monkeypatch, tmp_path, "edge", [9, 10, 11])  # n3 < 8
    sc = AT.signal_scorecard()
    assert sc["by_source"][0]["verdict"].startswith("building")


# ── cyclical-override lane comes from grade_outcomes ──────────────────────────────
def test_cyclical_lane_from_grade_outcomes(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    go = str(tmp_path / "grade_outcomes.jsonl")
    monkeypatch.setitem(AT._LEGACY_LOGS, "grade_outcomes", "grade_outcomes.jsonl")
    with open(go, "w", encoding="utf-8") as f:
        for i in range(8):
            f.write(json.dumps({"ts": _iso(95), "ticker": f"C{i}", "grade_basis": "cyclical_forward",
                                "scored": True, "fwd_return_pct": 12, "alpha_pct": 9}) + "\n")
    sc = AT.signal_scorecard()
    by = {s["source"]: s for s in sc["by_source"]}
    assert "cyclical_override" in by and by["cyclical_override"]["n"] == 8


# ── consolidated view unifies the logs ────────────────────────────────────────────
def test_consolidated_view(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    AT._append({"id": "a", "ts": _iso(1), "source": "edge", "ticker": "WING",
                "stance": "long", "scored": True, "alpha_pct": 5, "edge_contribution_pct": 5})
    for name in ("decisions", "episodes", "calibration", "performance", "grade_outcomes"):
        with open(str(tmp_path / f"{name}.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _iso(1), "ticker": "X"}) + "\n")
    v = AT.consolidated_view()
    assert v["ok"] and v["total"] >= 6
    assert "attribution" in v["by_log"] and "decisions" in v["by_log"]
    assert v["pnl_bearing"] >= 1


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
