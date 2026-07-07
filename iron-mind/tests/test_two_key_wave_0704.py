"""2026-07-04 two-key trader wave (Alex-approved): four risk-TIGHTENING rails.
(a) regime data-dark = HALF throttle; (b) Law-14 line stale-flagged; (c) wash-freeze
fail-closed without an exec price; (d) stale valuation surfaced, never blurred."""
from __future__ import annotations
import os, sys
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
import iron_mind_regime as R
import iron_mind_trader as TR


def test_regime_dark_data_half_throttle(monkeypatch):
    class _DarkFred:                              # same dark mechanism test_regime.py uses
        def __getattr__(self, _n):
            return lambda *a, **k: None
    monkeypatch.setattr(R, "FRED", _DarkFred())
    g = R.regime_gate()
    assert g.get("regime") == "NEUTRAL"
    assert g.get("deploy_posture") == "selective"          # not "normal"
    assert g.get("add_multiplier") == 0.5                  # sensor dark != full throttle


def test_stale_book_flags_law14_line():
    port = {"ok": True, "stale": True, "stale_reason": "t", "total_value": 100000,
            "by_ticker": {"NVDA": {"value": 30000, "accounts": ["x"]}}}
    assert "STALE BOOK" in TR._household_summary(port)     # headroom never asserted off stale


def test_fresh_book_has_no_stale_flag():
    port = {"ok": True, "total_value": 100000,
            "by_ticker": {"NVDA": {"value": 30000, "accounts": ["x"]}}}
    assert "STALE BOOK" not in TR._household_summary(port)


def test_wash_freeze_fail_closed_without_exec_price(monkeypatch):
    calls = []
    monkeypatch.setattr(TR, "set_wash_freeze",
                        lambda tk, d, source=None: calls.append(source) or {"ok": True, "frozen_until": "x"})
    monkeypatch.setattr(TR, "notify", lambda *a, **k: None)
    snap = {"positions": {"TSM": {"avg_cost": 100.0, "price": 150.0}}}   # snapshot shows a GAIN
    TR._maybe_auto_wash_freeze({}, "TSM", snap, sell_px=None)            # but no exec price
    assert calls and "fail-closed" in calls[0]             # freezes anyway (safe tax direction)


def test_wash_freeze_normal_path_still_uses_exec_price(monkeypatch):
    calls = []
    monkeypatch.setattr(TR, "set_wash_freeze",
                        lambda tk, d, source=None: calls.append(source) or {"ok": True, "frozen_until": "x"})
    monkeypatch.setattr(TR, "notify", lambda *a, **k: None)
    snap = {"positions": {"TSM": {"avg_cost": 100.0, "price": 90.0}}}
    TR._maybe_auto_wash_freeze({}, "TSM", snap, sell_px=120.0)           # real exec = GAIN
    assert not calls                                        # no freeze on a real gain
