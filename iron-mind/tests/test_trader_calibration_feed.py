"""2026-06-29 — Feed the verifier: every armed BUY fill logs a horizoned forecast.

The Law 15 autonomy gate accrues on horizon-resolved forecasts in the central
calibration store. Until this wire, a filled buy's forecast lived ONLY in
state['theses'] and never reached data/calibration.jsonl, so calibration_summary
stayed starved (3 graded predictions in 180 days). _record_buy_thesis is the single
chokepoint both the autonomous cycle and the chat-staged executor route every armed
buy through. Pins:
  - the thesis is recorded + the position marked unsettled (unchanged behavior),
  - a deterministic SPY-relative forecast is logged with the right shape,
  - outperform_prob accepts the 0-1 OR the 0-100 convention,
  - a malformed order (no prob) records the thesis but logs NO calibration row,
  - a calibration-store failure NEVER blocks the fill (best-effort).
"""
from __future__ import annotations
import os
import sys

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR
import iron_mind_calibration as CAL


def _capture(monkeypatch):
    calls = []
    monkeypatch.setattr(CAL, "log_prediction",
                        lambda **kw: calls.append(kw) or {"ok": True, "id": "p-test"})
    return calls


def test_record_buy_thesis_feeds_calibration(monkeypatch):
    calls = _capture(monkeypatch)
    state = {}
    o = {"ticker": "nvda", "thesis": "Monopoly compounder", "exit_trigger": "ROIC < 20%",
         "conviction": "high", "sector": "megacap_tech", "lens": "compounder",
         "outperform_prob": 0.62, "horizon_days": 365}
    TR._record_buy_thesis(state, o, 120.5, "2026-06-29")

    th = state["theses"]["NVDA"]
    assert th["entry_price"] == 120.5 and th["horizon_days"] == 365
    assert "NVDA" in state["unsettled_today"]

    assert len(calls) == 1
    kw = calls[0]
    assert kw["ticker"] == "NVDA"
    assert kw["entry_price"] == 120.5
    assert kw["direction"] == "long"
    assert kw["benchmark"] == "SPY"
    assert kw["domain"] == "trading_thesis_30d"   # single canonical bucket -> n accrues in one place
    assert kw["deadline_days"] == 365             # TRUE horizon, not the bucket label
    assert kw["confidence_pct"] == 62             # 0.62 -> 62


def test_confidence_accepts_percentage_convention(monkeypatch):
    calls = _capture(monkeypatch)
    o = {"ticker": "MSFT", "sector": "megacap_tech", "thesis": "x",
         "outperform_prob": 70, "horizon_days": 180}
    TR._record_buy_thesis({}, o, 400.0, "2026-06-29")
    assert calls[0]["confidence_pct"] == 70        # 0-100 form passed through unscaled


def test_no_prob_records_thesis_but_skips_calibration(monkeypatch):
    calls = _capture(monkeypatch)
    state = {}
    o = {"ticker": "AMZN", "sector": "megacap_tech", "thesis": "x"}  # no outperform_prob
    TR._record_buy_thesis(state, o, 200.0, "2026-06-29")
    assert state["theses"]["AMZN"]["entry_price"] == 200.0
    assert calls == []                              # no malformed calibration row


def test_calibration_failure_never_blocks_fill(monkeypatch):
    def _boom(**_kw):
        raise RuntimeError("calibration store down")
    monkeypatch.setattr(CAL, "log_prediction", _boom)
    state = {}
    o = {"ticker": "AVGO", "sector": "semis", "thesis": "x",
         "outperform_prob": 0.6, "horizon_days": 365}
    TR._record_buy_thesis(state, o, 50.0, "2026-06-29")   # must not raise
    assert state["theses"]["AVGO"]["entry_price"] == 50.0


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
