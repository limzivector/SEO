"""2026-06-18 — tax-aware rotation helper (after-tax compounding on the real book).

Splits each position by account, classifies into roth_free (rotate tax-free) /
harvest (taxable losers) / tax_locked (taxable winners costly to trim), and estimates
the tax to trim a winner by LT/ST. Pins: per-account split, the three buckets, LT vs
ST drag, Roth = zero tax, Agentic exclusion, and graceful failure on a stale book.
"""
from __future__ import annotations
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_tax_rotation as TR

P = ZoneInfo("America/Los_Angeles")


def _wealth(positions, ok=True):
    return type("W", (), {"get_portfolio": staticmethod(lambda: {
        "ok": ok, "positions": positions, "as_of": "2026-06-18",
        **({} if ok else {"error": "stale"})})})


def _thesis(entry_dates=None, tax=None):
    ed = entry_dates or {}
    return type("T", (), {
        "list_holdings": staticmethod(lambda: [
            {"ticker": k, "entry_date": v} for k, v in ed.items()]),
        "get_ips": staticmethod(lambda: {"tax_assumptions": tax} if tax else {})})


def _pos(ticker, price, avg, accounts):
    return {"ticker": ticker, "current_price": price, "avg_cost": avg,
            "shares": sum(a["shares"] for a in accounts), "accounts": accounts}


def test_roth_lot_is_tax_free(monkeypatch):
    monkeypatch.setattr(TR, "WEALTH", _wealth([
        _pos("AMZN", 244, 190, [{"type": "taxable", "shares": 100},
                                {"type": "roth_ira", "shares": 50}])]))
    monkeypatch.setattr(TR, "THESIS", _thesis())
    r = TR.tax_aware_rotation()
    assert r["ok"]
    roth = [x for x in r["roth_free"] if x["ticker"] == "AMZN"]
    assert roth and roth[0]["gain"] == round(50 * (244 - 190), 2)
    # the taxable lot has a big gain -> tax_locked
    assert any(x["ticker"] == "AMZN" for x in r["tax_locked"])


def test_harvest_bucket(monkeypatch):
    monkeypatch.setattr(TR, "WEALTH", _wealth([
        _pos("LOSER", 50, 100, [{"type": "taxable", "shares": 100}])]))  # -$5000
    monkeypatch.setattr(TR, "THESIS", _thesis())
    r = TR.tax_aware_rotation()
    h = [x for x in r["harvest"] if x["ticker"] == "LOSER"]
    assert h and h[0]["loss"] == -5000.0
    assert r["harvestable_loss_total"] == -5000.0


def test_lt_vs_st_drag(monkeypatch):
    # same gain, one long-term one short-term -> LT tax < ST tax
    lt_entry = (datetime.now(P) - timedelta(days=800)).isoformat()
    st_entry = (datetime.now(P) - timedelta(days=100)).isoformat()
    monkeypatch.setattr(TR, "WEALTH", _wealth([
        _pos("LT", 200, 100, [{"type": "taxable", "shares": 100}]),    # +10k LT
        _pos("ST", 200, 100, [{"type": "taxable", "shares": 100}])]))  # +10k ST
    monkeypatch.setattr(TR, "THESIS", _thesis({"LT": lt_entry, "ST": st_entry}))
    r = TR.tax_aware_rotation()
    lt = next(x for x in r["tax_locked"] if x["ticker"] == "LT")
    st = next(x for x in r["tax_locked"] if x["ticker"] == "ST")
    assert lt["treatment"] == "LTCG" and st["treatment"] == "STCG"
    assert lt["est_tax_if_sold"] < st["est_tax_if_sold"]


def test_agentic_excluded(monkeypatch):
    monkeypatch.setattr(TR, "WEALTH", _wealth([
        _pos("AGN", 200, 100, [{"type": "agentic", "shares": 100}])]))
    monkeypatch.setattr(TR, "THESIS", _thesis())
    r = TR.tax_aware_rotation()
    assert r["roth_free"] == [] and r["tax_locked"] == [] and r["harvest"] == []


def test_small_gain_not_tax_locked(monkeypatch):
    monkeypatch.setattr(TR, "WEALTH", _wealth([
        _pos("MILD", 102, 100, [{"type": "taxable", "shares": 100}])]))  # +$200
    monkeypatch.setattr(TR, "THESIS", _thesis())
    r = TR.tax_aware_rotation()
    assert r["tax_locked"] == []  # below the $5k materiality threshold


def test_stale_book_fails_closed(monkeypatch):
    monkeypatch.setattr(TR, "WEALTH", _wealth([], ok=False))
    monkeypatch.setattr(TR, "THESIS", _thesis())
    r = TR.tax_aware_rotation()
    assert r["ok"] is False


def test_custom_ips_tax_rates(monkeypatch):
    # zero-tax IPS -> tax estimate 0 even on a big LT gain
    lt_entry = (datetime.now(P) - timedelta(days=800)).isoformat()
    monkeypatch.setattr(TR, "WEALTH", _wealth([
        _pos("X", 200, 100, [{"type": "taxable", "shares": 100}])]))
    monkeypatch.setattr(TR, "THESIS", _thesis({"X": lt_entry}, tax={
        "federal_ltcg_pct": 0, "state_cap_gains_pct": 0, "niit_pct": 0,
        "federal_stcg_pct": 0, "ltcg_holding_days": 366}))
    r = TR.tax_aware_rotation()
    assert r["tax_locked"][0]["est_tax_if_sold"] == 0.0


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
