"""2026-06-18 — the unified board composer.

Composes thesis watch + edge + adds + concentration + tax + calibration into one view
from READ-ONLY engine calls. Pins: composition, per-section resilience (one engine
flaking doesn't sink the board), the read-only thesis path (must NOT call the mutating
daily sentinel), and the empty-board fallback.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_briefing as BR


def test_composes_all_sections(monkeypatch):
    monkeypatch.setattr(BR, "THESIS", type("T", (), {
        "thesis_status": staticmethod(lambda: {"ok": True, "reviews": [
            {"ticker": "MU", "state": "thesis_break_imminent", "composite_now": 42,
             "flags": ["CRITICAL: composite 42 < 50 floor"]},
            {"ticker": "NVDA", "state": "intact", "composite_now": 95, "flags": []}]})}))
    monkeypatch.setattr(BR, "EDGE", type("E", (), {
        "load_edge_candidates": staticmethod(lambda **k: {"candidates": [
            {"ticker": "DMLP", "edge_score": 31, "edge_reasons": ["opportunistic insider buy"]}]})}))
    monkeypatch.setattr(BR, "ADD", type("A", (), {
        "scan_add_candidates": staticmethod(lambda: {"ok": True, "add_candidates": [
            {"ticker": "META", "drawdown_pct": 17, "composite": 92,
             "thesis_state": "intact", "conviction": "STRONG"}]})}))
    monkeypatch.setattr(BR, "CONC", type("C", (), {
        "concentration_xray": staticmethod(lambda: {"ok": True, "ai_complex_pct": 85.0,
            "effective_bets": 2.6, "top_name": {"ticker": "NVDA", "weight_pct": 15.0},
            "flags": ["AI complex = 85% ... one macro bet."]})}))
    monkeypatch.setattr(BR, "TAX", type("X", (), {
        "tax_aware_rotation": staticmethod(lambda: {"ok": True,
            "roth_rotation_capacity": 11242.0, "harvestable_loss_total": -2571.0,
            "tax_locked": [{"ticker": "ASML", "est_tax_if_sold": 12637.0}]})}))
    monkeypatch.setattr(BR, "GRADE", type("G", (), {
        "calibration_prompt_line": staticmethod(lambda: "")}))  # no signal yet

    r = BR.morning_briefing()
    assert r["ok"]
    d = r["digest"]
    assert "Thesis watch" in d and "MU" in d
    assert "Edge field" in d and "DMLP" in d
    assert "Quality on sale" in d and "META" in d
    assert "Concentration" in d and "85" in d
    assert "Tax map" in d and "ASML" in d
    # calibration empty -> no calibration line
    assert "GRADE CALIBRATION" not in d
    # sections dict populated
    assert r["sections"]["thesis_watch"][0]["ticker"] == "MU"


def test_uses_readonly_thesis_status_not_daily_check(monkeypatch):
    # the board must NOT call thesis_daily_check (which mutates monitor state)
    called = {"daily": False, "status": False}

    def _daily():
        called["daily"] = True
        return {"ok": True, "changed": []}

    def _status():
        called["status"] = True
        return {"ok": True, "reviews": []}

    monkeypatch.setattr(BR, "THESIS", type("T", (), {
        "thesis_daily_check": staticmethod(_daily),
        "thesis_status": staticmethod(_status)}))
    for m in ("EDGE", "ADD", "CONC", "TAX", "GRADE"):
        monkeypatch.setattr(BR, m, None)
    BR.morning_briefing()
    assert called["status"] and not called["daily"]


def test_resilient_to_one_engine_failing(monkeypatch):
    monkeypatch.setattr(BR, "THESIS", type("T", (), {
        "thesis_status": staticmethod(lambda: (_ for _ in ()).throw(RuntimeError("boom")))}))
    monkeypatch.setattr(BR, "ADD", type("A", (), {
        "scan_add_candidates": staticmethod(lambda: {"ok": True, "add_candidates": [
            {"ticker": "META", "drawdown_pct": 17, "composite": 92,
             "thesis_state": "intact"}]})}))
    for m in ("EDGE", "CONC", "TAX", "GRADE"):
        monkeypatch.setattr(BR, m, None)
    r = BR.morning_briefing()
    assert r["ok"] and "META" in r["digest"]  # add section still rendered


def test_empty_board_fallback(monkeypatch):
    monkeypatch.setattr(BR, "THESIS", type("T", (), {
        "thesis_status": staticmethod(lambda: {"ok": True, "reviews": []})}))
    for m in ("EDGE", "ADD", "CONC", "TAX", "GRADE"):
        monkeypatch.setattr(BR, m, None)
    r = BR.morning_briefing()
    # thesis section renders "all intact"; nothing else -> still ok
    assert r["ok"] and "intact" in r["digest"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
