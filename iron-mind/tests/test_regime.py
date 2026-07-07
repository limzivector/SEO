"""2026-06-18 — Macro/Credit Regime Gate ("Bunker Mode") + add-engine throttle.

The blind spot: the add engine buys 15% dips mechanically — suicidal in a credit
blowout. The gate reads HY spreads (level + velocity) + VIX + curve + risk-free and
sets a deploy posture that throttles the add engine. Pins: regime classification
(incl. the blowout-velocity escalator), fail-safe on missing data (never silently
'aggressive'), and the add-engine bar raising / bunker suppression.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_regime as RG
import iron_mind_add_engine as AE


def _fred(series_map):
    """series_map: {series_id: [values newest-first]}."""
    class _F:
        @staticmethod
        def fred_series(sid, count=30):
            vals = series_map.get(sid)
            if vals is None:
                return {"observations": []}
            return {"observations": [{"date": f"d{i}", "value": v} for i, v in enumerate(vals)]}
    return _F


def _calm():
    # HY 2.6 flat, VIX 16, curve +0.5, rf 3.8
    return {"BAMLH0A0HYM2": [2.6] * 30, "VIXCLS": [16] * 30,
            "T10Y2Y": [0.5] * 30, "DGS3MO": [3.8] * 30, "BAMLC0A0CM": [0.8] * 30}


def test_risk_on_when_calm(monkeypatch):
    monkeypatch.setattr(RG, "FRED", _fred(_calm()))
    g = RG.regime_gate()
    assert g["regime"] == "RISK_ON" and g["deploy_posture"] == "aggressive"
    assert g["risk_free_rate_pct"] == 3.8


def test_crisis_on_wide_spreads(monkeypatch):
    m = _calm(); m["BAMLH0A0HYM2"] = [8.5] * 30  # crisis-wide
    monkeypatch.setattr(RG, "FRED", _fred(m))
    g = RG.regime_gate()
    assert g["regime"] == "CRISIS" and g["deploy_posture"] == "bunker"
    assert g["add_multiplier"] == 0.0


def test_crisis_on_blowout_velocity_even_if_level_ok(monkeypatch):
    # level only 4.2 (not crisis-wide) BUT +1.8pp over ~1mo = a blowout in progress
    m = _calm()
    m["BAMLH0A0HYM2"] = [4.2] + [4.2] * 19 + [2.4] * 10  # newest 4.2, 20-back 2.4 -> +1.8
    monkeypatch.setattr(RG, "FRED", _fred(m))
    g = RG.regime_gate()
    assert g["regime"] == "CRISIS"
    assert any("BLOWOUT" in r for r in g["reasons"])


def test_risk_off_on_widening(monkeypatch):
    m = _calm()
    m["BAMLH0A0HYM2"] = [3.6] + [3.6] * 19 + [2.7] * 10  # +0.9pp/1mo widening
    monkeypatch.setattr(RG, "FRED", _fred(m))
    g = RG.regime_gate()
    assert g["regime"] == "RISK_OFF" and g["deploy_posture"] == "selective"


def test_fail_safe_to_neutral_on_missing_data(monkeypatch):
    monkeypatch.setattr(RG, "FRED", _fred({}))  # no data
    g = RG.regime_gate()
    assert g["regime"] == "NEUTRAL"  # never silently 'aggressive'
    # 2026-07-04 (Alex-approved): sensor-dark = HALF throttle -- a risk throttle that
    # opens fully when its sensor dies is fail-open, not fail-safe.
    assert g["deploy_posture"] == "selective"
    assert g["add_multiplier"] == 0.5


# ── add-engine throttle ───────────────────────────────────────────────────────────
def _ae_setup(monkeypatch, regime_payload, drawdown, composite):
    monkeypatch.setattr(AE, "FIN", type("F", (), {
        "finviz_quote": staticmethod(lambda t: {"50-Day High": f"-{drawdown}%"})}))
    monkeypatch.setattr(AE, "COMPOUNDER", type("C", (), {
        "compounder_score": staticmethod(lambda t: {"composite": composite, "grade": "A"})}))
    monkeypatch.setattr(AE, "THESIS", type("T", (), {
        "thesis_review": staticmethod(lambda t: {"ok": True, "state": "intact"})}))
    monkeypatch.setattr(AE, "REGIME", type("R", (), {
        "regime_gate": staticmethod(lambda: regime_payload)}))


def test_risk_off_raises_the_bar(monkeypatch):
    # a -12% dip on a composite-70 name PASSES the normal bar (8%/65) but FAILS the
    # risk-off bar (15%/72) -> regime correctly rejects the marginal add.
    risk_off = {"ok": True, "regime": "RISK_OFF", "deploy_posture": "selective",
                "add_drawdown_floor_pct": 15.0, "add_min_composite": 72.0, "note": "x"}
    _ae_setup(monkeypatch, risk_off, drawdown=12, composite=70)
    r = AE.scan_add_candidates(["AAA"])
    assert r["add_candidates"] == []  # bar raised -> not an add in this regime
    assert r["regime"]["deploy_posture"] == "selective"


def test_normal_bar_passes_same_name(monkeypatch):
    normal = {"ok": True, "regime": "NEUTRAL", "deploy_posture": "normal",
              "add_drawdown_floor_pct": 8.0, "add_min_composite": 65.0, "note": "x"}
    _ae_setup(monkeypatch, normal, drawdown=12, composite=70)
    r = AE.scan_add_candidates(["AAA"])
    assert [a["ticker"] for a in r["add_candidates"]] == ["AAA"]


def test_bunker_suppresses_add_ping(monkeypatch):
    crisis = {"ok": True, "regime": "CRISIS", "deploy_posture": "bunker",
              "add_drawdown_floor_pct": 25.0, "add_min_composite": 80.0, "note": "bunker"}
    pings = []
    monkeypatch.setattr(AE, "_TG", lambda *a, **k: pings.append(a))
    monkeypatch.setattr(AE, "_default_universe", lambda: ["AAA"])
    # even a deep -30% A+ name: bunker must NOT fire a 'buy the dip' ping
    _ae_setup(monkeypatch, crisis, drawdown=30, composite=90)
    AE.run_daily_scan()
    assert pings == []  # cash is king; no blind-add ping in a crisis


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
