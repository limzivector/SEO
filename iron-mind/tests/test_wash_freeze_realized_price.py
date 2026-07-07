"""2026-06-15 -- wash-sale auto-freeze must use the REALIZED sell price.

_maybe_auto_wash_freeze used the pre-cycle snapshot's last market price as the
loss test (price < avg_cost). The snapshot is read BEFORE the fill, so it could
be stale in two ways:
  - false freeze: snapshot below cost but the sale actually filled at a GAIN ->
    wrongly blocks a legitimate household rebuy for 31 days.
  - MISSED freeze (the dangerous one): snapshot at/above cost but the sale
    realized a LOSS -> no freeze set -> a wash-sale-violation rebuy slips through.

The fix passes the actual execution price (the marketable limit we placed at,
which a sell fills at-or-better than) so the loss test reflects reality.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR


def _harness(monkeypatch):
    """Capture whether a freeze was set, without touching disk/Telegram."""
    calls = []
    monkeypatch.setattr(TR, "set_wash_freeze",
                        lambda tk, days=31, source="": (calls.append((tk, days, source))
                                                        or {"ok": True, "ticker": tk,
                                                            "frozen_until": "2099-01-01"}))
    monkeypatch.setattr(TR, "notify", lambda *a, **k: None)
    monkeypatch.setattr(TR, "_log", lambda *a, **k: None)
    return calls


# avg_cost 100. Snapshot shows 110 (a "gain") but the sale REALIZED 95 (a loss).
def test_realized_loss_freezes_even_when_snapshot_shows_a_gain(monkeypatch):
    calls = _harness(monkeypatch)
    snap = {"positions": {"X": {"avg_cost": 100.0, "price": 110.0, "shares": 10}}}
    TR._maybe_auto_wash_freeze({}, "X", snap, sell_px=95.0)
    assert calls and calls[0][0] == "X", \
        "a sale that realized a loss must freeze even if the stale snapshot looked green"
    print("PASS test_realized_loss_freezes_even_when_snapshot_shows_a_gain")


# avg_cost 100. Snapshot shows 90 (a "loss") but the sale REALIZED 105 (a gain).
def test_realized_gain_does_not_freeze_even_when_snapshot_shows_a_loss(monkeypatch):
    calls = _harness(monkeypatch)
    snap = {"positions": {"X": {"avg_cost": 100.0, "price": 90.0, "shares": 10}}}
    TR._maybe_auto_wash_freeze({}, "X", snap, sell_px=105.0)
    assert not calls, "a sale that realized a gain must NOT trigger a wash-sale freeze"
    print("PASS test_realized_gain_does_not_freeze_even_when_snapshot_shows_a_loss")


# No execution price available -> fall back to the snapshot price (legacy behavior).
def test_falls_back_to_snapshot_when_no_exec_price(monkeypatch):
    calls = _harness(monkeypatch)
    snap = {"positions": {"X": {"avg_cost": 100.0, "price": 90.0, "shares": 10}}}
    TR._maybe_auto_wash_freeze({}, "X", snap, sell_px=None)
    assert calls and calls[0][0] == "X", \
        "with no execution price, the snapshot loss must still freeze (fail-safe)"
    print("PASS test_falls_back_to_snapshot_when_no_exec_price")


def test_clear_gain_both_signals_never_freezes(monkeypatch):
    calls = _harness(monkeypatch)
    snap = {"positions": {"X": {"avg_cost": 100.0, "price": 130.0, "shares": 10}}}
    TR._maybe_auto_wash_freeze({}, "X", snap, sell_px=128.0)
    assert not calls
    print("PASS test_clear_gain_both_signals_never_freezes")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
