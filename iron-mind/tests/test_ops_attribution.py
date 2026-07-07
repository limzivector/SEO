"""Outcome attribution / self-scoring — did the work land. Locks: schema-precise status
buckets, approval + collection rate math, days-to-pay, void excluded, and fail-closed (never
fabricate a rate on a read error). Pure — supa_get + _workspaces stubbed, no network.
"""
from __future__ import annotations
import iron_mind_ops_attribution as AT


def _stub(monkeypatch, estimates, invoices):
    monkeypatch.setattr(AT, "_workspaces", lambda brand: ["11111111-1111-4111-8111-111111111111"])
    class _S:
        @staticmethod
        def supa_get(table, filter="", select="*"):
            return {"data": estimates if table == "estimates" else invoices}
    monkeypatch.setattr(AT, "_supa", lambda: _S)


def test_estimate_approval_and_conversion(monkeypatch):
    ests = ([{"status": "approved"}] * 3 + [{"status": "won"}] * 1   # 4 won
            + [{"status": "rejected"}] * 2                            # 2 lost
            + [{"status": "sent"}] * 4)                               # 4 open
    _stub(monkeypatch, ests, [])
    r = AT.ops_attribution(90, "all")
    e = r["estimates"]
    assert e["won"] == 4 and e["lost"] == 2 and e["open"] == 4
    assert e["approval_rate_of_decided"] == round(4 / 6, 3)   # of those that got a verdict
    assert e["win_rate_of_all"] == round(4 / 10, 3)           # incl still-open


def test_invoice_collection_and_days_to_pay(monkeypatch):
    invs = [
        {"status": "paid", "created_at": "2026-06-01", "paid_at": "2026-06-11"},   # 10d
        {"status": "paid", "created_at": "2026-06-01", "paid_at": "2026-06-21"},   # 20d
        {"status": "sent", "created_at": "2026-06-15"},
        {"status": "overdue", "created_at": "2026-05-01"},
        {"status": "void", "created_at": "2026-04-01"},   # excluded from denominator
    ]
    _stub(monkeypatch, [], invs)
    r = AT.ops_attribution(90, "all")
    i = r["invoices"]
    assert i["paid"] == 2 and i["open"] == 2          # void excluded
    assert i["collection_rate"] == round(2 / 4, 3)
    assert i["avg_days_to_pay"] == 15.0               # (10+20)/2


def test_insufficient_sample_returns_none_rates_not_zero(monkeypatch):
    _stub(monkeypatch, [], [])
    r = AT.ops_attribution(90, "all")
    assert r["ok"]
    assert r["estimates"]["approval_rate_of_decided"] is None   # no decided -> None, not a fake 0
    assert r["invoices"]["collection_rate"] is None


def test_fail_closed_on_read_error(monkeypatch):
    monkeypatch.setattr(AT, "_workspaces", lambda brand: ["w1"])
    class _S:
        @staticmethod
        def supa_get(table, filter="", select="*"):
            raise RuntimeError("db down")
    monkeypatch.setattr(AT, "_supa", lambda: _S)
    r = AT.ops_attribution(90, "all")
    assert r["ok"] is False and "db down" in r["error"]   # never a fabricated rate
