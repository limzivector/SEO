"""2026-07-02 — proper-scoring calibration (Brier + ECE + de-bias).

hit_rate alone cannot distinguish a well-calibrated 70%-confident domain from a recklessly
overconfident one that also happens to hit 70%. calibration_summary now reports Brier score,
Expected Calibration Error, a signed overconfidence gap, and a Platt-lite debias_factor — the
proper-scoring foundation the verify-the-verifier loop needs. The prediction data
(confidence_pct + hit) was already logged; this only computes on it.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_calibration as CAL


def test_metrics_empty_never_fabricates():
    m = CAL._calibration_metrics([])
    assert m["brier"] is None and m["ece"] is None and m["overconfidence"] is None
    assert m["debias_factor"] == 1.0   # neutral: no data -> don't shrink anything


def test_metrics_perfectly_calibrated():
    # Confident-and-right + unconfident-and-wrong = perfect.
    m = CAL._calibration_metrics([(1.0, 1.0), (0.0, 0.0), (1.0, 1.0), (0.0, 0.0)])
    assert m["brier"] == 0.0 and m["ece"] == 0.0 and m["overconfidence"] == 0.0
    assert m["debias_factor"] == 1.0


def test_metrics_overconfident_flagged_and_debiased():
    # Says 90%, delivers 50% -> overconfident by 0.4; debias shrinks toward reality.
    m = CAL._calibration_metrics([(0.9, 1.0), (0.9, 0.0)])
    assert abs(m["brier"] - 0.41) < 1e-6
    assert abs(m["overconfidence"] - 0.4) < 1e-6
    assert abs(m["ece"] - 0.4) < 1e-6
    assert m["debias_factor"] == round(0.5 / 0.9, 3)   # ~0.556 < 1 => scale confidence down


def test_underconfident_never_scales_above_one():
    # Says 40%, delivers 100% -> under-confident; debias must clamp at 1.0 (never inflate).
    m = CAL._calibration_metrics([(0.4, 1.0), (0.4, 1.0)])
    assert m["debias_factor"] == 1.0
    assert m["overconfidence"] < 0


def test_summary_surfaces_calibration(monkeypatch):
    from datetime import datetime, timedelta
    now = datetime.now(CAL.PACIFIC)
    def _rows():
        out = []
        for conf, hit in [(90, True), (90, False), (90, False), (90, False)]:  # 90% stated, 25% real
            out.append({"logged_at": (now - timedelta(days=1)).isoformat(),
                        "graded": True, "domain": "trading",
                        "confidence_pct": conf, "hit": hit})
        return out
    monkeypatch.setattr(CAL, "_load_all", _rows)
    cs = CAL.calibration_summary(since_days=180)
    row = cs["by_domain"]["trading"]
    assert row["n"] == 4 and row["hit_rate"] == 0.25
    assert row["brier"] is not None and row["overconfidence"] > 0.6   # wildly overconfident
    assert cs["calibration"]["n"] == 4 and cs["calibration"]["brier"] is not None
    assert "brier=" in cs["summary"]


def _feed(monkeypatch, domain, conf, hits, n):
    """n graded predictions in `domain`, each stated `conf`%, with `hits` of them correct."""
    from datetime import datetime, timedelta
    now = datetime.now(CAL.PACIFIC)
    rows = []
    for i in range(n):
        rows.append({"logged_at": (now - timedelta(days=1)).isoformat(),
                     "graded": True, "domain": domain,
                     "confidence_pct": conf, "hit": i < hits})
    monkeypatch.setattr(CAL, "_load_all", lambda: rows)


def test_kelly_multiplier_uncapped_when_calibrated(monkeypatch):
    # states 80%, hits 83% -> under-confident -> debias clamps to 1.0 -> NO shrink (backward compat).
    _feed(monkeypatch, "trading", conf=80, hits=10, n=12)
    r = CAL._calibration_kelly_multiplier("trading")
    assert r["multiplier"] == 1.0 and r["base_multiplier"] == 1.0


def test_kelly_multiplier_capped_when_overconfident(monkeypatch):
    # states 95%, hits 75% -> base 1.0 by hit_rate, but calibration ceiling 0.75/0.95≈0.79 caps it.
    _feed(monkeypatch, "trading", conf=95, hits=9, n=12)
    r = CAL._calibration_kelly_multiplier("trading")
    assert r["base_multiplier"] == 1.0
    assert r["multiplier"] == round(0.75 / 0.95, 2)
    assert "capped" in r["reason"] and r["multiplier"] < 1.0


def test_kelly_multiplier_low_n_floor_unchanged(monkeypatch):
    _feed(monkeypatch, "trading", conf=90, hits=3, n=3)
    r = CAL._calibration_kelly_multiplier("trading")
    assert r["multiplier"] == 0.3 and "n<5" in r["reason"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
