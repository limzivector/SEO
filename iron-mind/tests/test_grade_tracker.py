"""2026-06-18 — grade→outcome learning loop (feature #3 of the big build).

Snapshots grade+price, scores forward returns past the horizon, and calibrates
whether the compounder's letter actually predicts returns (the A−C spread). Pins:
stale grades never snapshotted, dedup, outcome scoring math, by-family aggregation,
verdict thresholds (edge / inverted / weak / insufficient), and the prompt line.
"""
from __future__ import annotations
import json
import os
import sys
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_grade_tracker as GT


def _fin(prices: dict):
    return type("F", (), {"finviz_quote": staticmethod(
        lambda t: {"Price": prices.get(t)} if prices.get(t) is not None else {})})


def _comp(scores: dict):
    # scores: ticker -> dict(composite, grade, stale?, grade_basis?)
    def _score(t):
        s = scores.get(t)
        return s if s else {"_error": "no data"}
    return type("C", (), {"compounder_score": staticmethod(_score)})


def _isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(GT, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(GT, "OUTCOMES_LOG", str(tmp_path / "grade_outcomes.jsonl"))


# ── snapshot ───────────────────────────────────────────────────────────────────
def test_record_grades_writes_and_skips_stale(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(GT, "COMPOUNDER", _comp({
        "AAA": {"composite": 85, "grade": "A", "grade_basis": "fresh_annual"},
        "STALE": {"composite": 30, "grade": "F", "stale": True, "grade_basis": "fresh_annual"},
    }))
    monkeypatch.setattr(GT, "FIN", _fin({"AAA": 100.0, "STALE": 5.0}))
    r = GT.record_grades(["AAA", "STALE"])
    assert r["recorded"] == 1 and r["recorded_tickers"] == ["AAA"]
    rows = GT._load_all()
    assert len(rows) == 1 and rows[0]["ticker"] == "AAA" and rows[0]["price0"] == 100.0


def test_hybrid_live_stale_is_allowed(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(GT, "COMPOUNDER", _comp({
        "TSM": {"composite": 81, "grade": "B+", "stale": True, "grade_basis": "hybrid_live"}}))
    monkeypatch.setattr(GT, "FIN", _fin({"TSM": 200.0}))
    r = GT.record_grades(["TSM"])
    assert r["recorded"] == 1  # hybrid_live carries live numbers -> trackable


def test_dedup_within_window(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(GT, "COMPOUNDER", _comp({"AAA": {"composite": 85, "grade": "A"}}))
    monkeypatch.setattr(GT, "FIN", _fin({"AAA": 100.0}))
    GT.record_grades(["AAA"])
    r2 = GT.record_grades(["AAA"])
    assert r2["recorded"] == 0  # already snapshotted within the dedup window


# ── outcome scoring ──────────────────────────────────────────────────────────────
def test_score_due_outcomes_math_and_alpha(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    old_ts = (GT._now() - timedelta(days=100)).isoformat(timespec="seconds")
    GT._append({"id": "AAA-1", "ticker": "AAA", "ts": old_ts, "composite": 85,
                "grade": "A", "grade_family": "A", "price0": 100.0, "spy0": 500.0,
                "horizon_days": 90, "scored": False})
    # not-due entry stays unscored
    new_ts = GT._now().isoformat(timespec="seconds")
    GT._append({"id": "BBB-1", "ticker": "BBB", "ts": new_ts, "composite": 60,
                "grade": "C", "grade_family": "C", "price0": 50.0, "spy0": 500.0,
                "horizon_days": 90, "scored": False})
    # AAA +20%, SPY 500->550 = +10% -> alpha +10pp
    monkeypatch.setattr(GT, "FIN", _fin({"AAA": 120.0, "BBB": 55.0, "SPY": 550.0}))
    r = GT.score_due_outcomes()
    assert r["scored"] == 1
    rows = {e["ticker"]: e for e in GT._load_all()}
    assert rows["AAA"]["scored"] and rows["AAA"]["fwd_return_pct"] == 20.0
    assert rows["AAA"]["spy_return_pct"] == 10.0 and rows["AAA"]["alpha_pct"] == 10.0
    assert not rows["BBB"]["scored"]


def test_snapshot_records_spy_leg(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(GT, "COMPOUNDER", _comp({"AAA": {"composite": 85, "grade": "A"}}))
    monkeypatch.setattr(GT, "FIN", _fin({"AAA": 100.0, "SPY": 500.0}))
    GT.record_grades(["AAA"])
    assert GT._load_all()[0]["spy0"] == 500.0


# ── calibration + verdicts ───────────────────────────────────────────────────────
def _seed_scored(family_returns: dict, tmp_path, alphas: dict | None = None):
    """family_returns: {'A':[..returns..], 'C':[..]} -> write scored rows.
    alphas (optional, same shape) attaches an alpha_pct per row."""
    rows = []
    ts = GT._now().isoformat(timespec="seconds")
    i = 0
    for fam, rets in family_returns.items():
        fam_alphas = (alphas or {}).get(fam)
        for j, r in enumerate(rets):
            i += 1
            row = {"id": f"{fam}-{i}", "ticker": f"T{i}", "ts": ts,
                   "composite": 80, "grade": fam, "grade_family": fam,
                   "price0": 100.0, "price1": 100 * (1 + r / 100),
                   "fwd_return_pct": r, "horizon_days": 90, "scored": True}
            if fam_alphas is not None:
                row["alpha_pct"] = fam_alphas[j]
            rows.append(row)
    with open(GT.OUTCOMES_LOG, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def test_verdict_grade_has_edge(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _seed_scored({"A": [12, 10, 14, 11, 13, 9], "C": [1, 2, 0, 3, -1, 2]}, tmp_path)
    cal = GT.grade_calibration()
    assert cal["verdict"] == "grade_has_edge"
    assert cal["a_minus_c_spread_pct"] > 5
    assert cal["total_scored"] == 12


def test_alpha_basis_overrides_absolute(monkeypatch, tmp_path):
    # Absolute returns all positive (bull tape, A and C both up) so the absolute
    # A−C spread is small — but in ALPHA terms A crushes C. With >=12 alpha legs
    # the verdict must switch to the alpha basis and read edge.
    _isolate(monkeypatch, tmp_path)
    _seed_scored(
        {"A": [22, 20, 24, 21, 23, 19], "C": [18, 19, 17, 20, 16, 18]},
        tmp_path,
        alphas={"A": [12, 10, 14, 11, 13, 9], "C": [1, 2, 0, 3, -1, 2]})
    cal = GT.grade_calibration()
    assert cal["verdict_basis"] == "alpha"
    assert cal["verdict"] == "grade_has_edge"
    assert cal["a_minus_c_alpha_spread_pct"] > 5
    line = GT.calibration_prompt_line()
    assert "ALPHA" in line


def test_verdict_inverted(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _seed_scored({"A": [-5, -3, -4, -6, -2, -4], "C": [4, 5, 3, 6, 2, 4]}, tmp_path)
    cal = GT.grade_calibration()
    assert cal["verdict"] == "grade_inverted"


def test_verdict_insufficient(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _seed_scored({"A": [12, 10], "C": [1]}, tmp_path)  # n=3 < 12
    assert GT.grade_calibration()["verdict"] == "insufficient_data"


def test_prompt_line_silent_until_signal(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _seed_scored({"A": [12, 10], "C": [1]}, tmp_path)
    assert GT.calibration_prompt_line() == ""  # insufficient -> say nothing
    _seed_scored({"A": [12, 10, 14, 11, 13, 9], "C": [1, 2, 0, 3, -1, 2]}, tmp_path)
    line = GT.calibration_prompt_line()
    assert "predictive power" in line


def test_grade_family():
    assert GT._grade_family("A+") == "A"
    assert GT._grade_family("C-") == "C"
    assert GT._grade_family("") == "?"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
