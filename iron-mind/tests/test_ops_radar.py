"""Proactive ops radar — composes CRM readers into live state + prioritized flags. Locks:
critical 60+day AR, overdue/stale warnings, job-readiness passthrough, fail-soft on a reader
error, and all-clear. Pure — CRM readers stubbed, no network.
"""
from __future__ import annotations
import iron_mind_ops_radar as R


def _crm(monkeypatch, snap=None, aging=None, jobs=None):
    import iron_mind_crm_ops as CRM
    monkeypatch.setattr(R, "CRM", CRM, raising=False)
    monkeypatch.setattr(CRM, "get_crm_snapshot", lambda brand="all": snap or {"ok": False, "error": "x"}, raising=False)
    monkeypatch.setattr(CRM, "get_ar_aging", lambda brand="all": aging or {"ok": False, "error": "x"}, raising=False)
    monkeypatch.setattr(CRM, "get_jobs_schedule", lambda brand="all", days=2: jobs or {"ok": False, "error": "x"}, raising=False)


def test_all_clear(monkeypatch):
    _crm(monkeypatch,
         snap={"ok": True, "totals": {"active_jobs": 3, "overdue_invoices": 0, "ar_total_usd": 0,
                                      "pending_estimates": 2, "stale_estimates": 0}},
         aging={"ok": True, "buckets": {"critical": {"total_usd": 0}}},
         jobs={"ok": True, "total_jobs": 1, "flags": []})
    r = R.ops_radar("all")
    assert r["ok"] and not r["flags"] and "all clear" in r["summary"]


def test_critical_ar_60day(monkeypatch):
    _crm(monkeypatch,
         snap={"ok": True, "totals": {"overdue_invoices": 2, "ar_total_usd": 9000, "stale_estimates": 0}},
         aging={"ok": True, "buckets": {"critical": {"total_usd": 7500}}},
         jobs={"ok": True, "total_jobs": 0, "flags": []})
    r = R.ops_radar("all")
    assert r["critical"] == 1
    assert any(f["kind"] == "ar_critical" for f in r["flags"])
    assert any(f["kind"] == "overdue_ar" for f in r["flags"])


def test_stale_estimates_and_job_flags(monkeypatch):
    _crm(monkeypatch,
         snap={"ok": True, "totals": {"overdue_invoices": 0, "stale_estimates": 3}},
         aging={"ok": True, "buckets": {"critical": {"total_usd": 0}}},
         jobs={"ok": True, "total_jobs": 2, "flags": ["VEC-100 tomorrow has no crew assigned"]})
    r = R.ops_radar("all")
    kinds = {f["kind"] for f in r["flags"]}
    assert "stale_estimates" in kinds and "job_readiness" in kinds


def test_fail_soft_on_reader_error(monkeypatch):
    _crm(monkeypatch, snap={"ok": False, "error": "db down"},
         aging={"ok": True, "buckets": {"critical": {"total_usd": 0}}},
         jobs={"ok": True, "total_jobs": 0, "flags": []})
    r = R.ops_radar("all")          # must not raise; flags the blind spot
    assert r["ok"]
    assert any(f["kind"] == "radar_blind_spot" for f in r["flags"])
