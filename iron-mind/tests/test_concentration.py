"""2026-06-18 — concentration X-ray.

Buckets the household into correlated theme clusters so a pig sees when many tickers
are one bet. Pins: theme mapping + sector fallback, AI super-cluster aggregation,
HHI / effective-bets math, the hidden-correlation flags, and graceful failure.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_concentration as CX


def _wealth(positions, invested):
    return type("W", (), {"get_household": staticmethod(lambda: {
        "ok": True, "household_invested_value": invested,
        "positions": positions, "prices_as_of": "2026-06-18"})})


def test_theme_map_and_fallback(monkeypatch):
    assert CX._theme_for("NVDA") == "AI_SEMIS"
    assert CX._theme_for("VRT") == "AI_POWER_INFRA"
    assert CX._theme_for("MSFT") == "AI_SOFTWARE_HYPERSCALER"
    # unmapped -> sector fallback
    monkeypatch.setattr(CX, "FIN", type("F", (), {
        "finviz_sector": staticmethod(lambda t: "Utilities")}))
    assert CX._theme_for("ZZZZ") == "SECTOR:UTILITIES"
    # no FIN -> unclassified
    monkeypatch.setattr(CX, "FIN", None)
    assert CX._theme_for("ZZZZ") == "UNCLASSIFIED"


def test_ai_complex_aggregation_and_flag(monkeypatch):
    # 6 AI names = 70% across semis/power/software -> one macro bet
    positions = [
        {"ticker": "NVDA", "value": 30}, {"ticker": "AVGO", "value": 15},
        {"ticker": "TSM", "value": 10}, {"ticker": "VRT", "value": 8},
        {"ticker": "MSFT", "value": 7},
        {"ticker": "LLY", "value": 18}, {"ticker": "V", "value": 12},
    ]
    monkeypatch.setattr(CX, "WEALTH", _wealth(positions, 100.0))
    monkeypatch.setattr(CX, "FIN", None)
    r = CX.concentration_xray()
    assert r["ok"]
    assert r["ai_complex_pct"] == 70.0
    assert any("AI complex" in f for f in r["flags"])
    # themes present
    themes = {t["theme"] for t in r["by_theme"]}
    assert {"AI_SEMIS", "AI_POWER_INFRA", "AI_SOFTWARE_HYPERSCALER",
            "HEALTHCARE", "PAYMENTS"} <= themes


def test_single_name_concentration_flag(monkeypatch):
    positions = [{"ticker": "NVDA", "value": 40}, {"ticker": "LLY", "value": 20},
                 {"ticker": "V", "value": 20}, {"ticker": "COST", "value": 20}]
    monkeypatch.setattr(CX, "WEALTH", _wealth(positions, 100.0))
    monkeypatch.setattr(CX, "FIN", None)
    r = CX.concentration_xray()
    assert any("NVDA alone is 40.0%" in f for f in r["flags"])


def test_effective_bets_and_verdict(monkeypatch):
    # one theme 100% -> HHI 1.0 -> 1 effective bet -> highly concentrated
    positions = [{"ticker": "NVDA", "value": 50}, {"ticker": "AVGO", "value": 50}]
    monkeypatch.setattr(CX, "WEALTH", _wealth(positions, 100.0))
    monkeypatch.setattr(CX, "FIN", None)
    r = CX.concentration_xray()
    assert r["effective_bets"] == 1.0
    assert "Highly concentrated" in r["verdict"]


def test_diversified_book(monkeypatch):
    # 5 equal themes -> HHI 0.2 -> 5 effective bets -> diversified
    positions = [{"ticker": "NVDA", "value": 20}, {"ticker": "LLY", "value": 20},
                 {"ticker": "V", "value": 20}, {"ticker": "COST", "value": 20},
                 {"ticker": "CPRT", "value": 20}]
    monkeypatch.setattr(CX, "WEALTH", _wealth(positions, 100.0))
    monkeypatch.setattr(CX, "FIN", None)
    r = CX.concentration_xray()
    assert r["effective_bets"] == 5.0
    assert "Diversified" in r["verdict"]


def test_graceful_when_no_positions(monkeypatch):
    # A cleanly-empty book is a REAL state — LKG must never mask it,
    # even when a prior successful x-ray is cached.
    monkeypatch.setattr(CX, "WEALTH", _wealth([], 0.0))
    r = CX.concentration_xray()
    assert r["ok"] is False


def test_graceful_when_household_errors(monkeypatch):
    # No LKG available -> a feed failure surfaces as the raw error.
    monkeypatch.setattr(CX, "_LKG_XRAY", None)
    monkeypatch.setattr(CX, "_LKG_XRAY_TS", 0.0)
    monkeypatch.setattr(CX, "WEALTH", type("W", (), {
        "get_household": staticmethod(lambda: {"ok": False, "error": "broker down"})}))
    r = CX.concentration_xray()
    assert r["ok"] is False and "broker down" in r["error"]


def test_lkg_serves_age_stamped_on_feed_failure(monkeypatch):
    # 2026-07-01: a transient feed failure serves the LAST-KNOWN-GOOD x-ray,
    # loudly flagged cached=True + age-stamped — never a silent null.
    positions = [{"ticker": "NVDA", "value": 60}, {"ticker": "LLY", "value": 40}]
    monkeypatch.setattr(CX, "WEALTH", _wealth(positions, 100.0))
    monkeypatch.setattr(CX, "FIN", None)
    good = CX.concentration_xray()
    assert good["ok"] is True and not good.get("cached")
    monkeypatch.setattr(CX, "WEALTH", type("W", (), {
        "get_household": staticmethod(lambda: {"ok": False, "error": "broker down"})}))
    r = CX.concentration_xray()
    assert r["ok"] is True and r["cached"] is True
    assert r["effective_bets"] == good["effective_bets"]
    assert "broker down" in r["live_error"]
    assert "LAST-KNOWN-GOOD" in r["note"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
