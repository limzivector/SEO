"""Job-integrity reconciler — calendar ↔ CRM ↔ crew app. Locks: the key calendar-orphan
catch (job on calendar, not in CRM -> crew can't see it), CRM-incomplete passthrough,
no-address flag, walkthrough/non-job filtering, and clean-when-aligned. Pure — readers stubbed.
"""
from __future__ import annotations
import iron_mind_ops_jobcheck as J


def _stub(monkeypatch, installs_by_date, install_flags, cal_events):
    import iron_mind_crm_ops as CRM
    monkeypatch.setattr(J, "CRM", CRM, raising=False)
    monkeypatch.setattr(CRM, "get_jobs_schedule",
                        lambda brand="all", days=7: {"ok": True, "by_date": installs_by_date, "flags": install_flags},
                        raising=False)
    # calendar events returned per-account; same list for simplicity
    monkeypatch.setattr(J, "_events", lambda account, days: cal_events)


def test_calendar_orphan_is_critical(monkeypatch):
    # VEC-200 is on the calendar but NOT in the CRM -> crew app won't show it -> CRITICAL
    _stub(monkeypatch,
          installs_by_date={"2026-06-29": [{"linked_pos": ["VEC-100"], "site_address": "1 Main", "client_company": "A"}]},
          install_flags=[],
          cal_events=[{"subject": "VEC-100 | A — Install | CFS"},
                      {"subject": "VEC-200 | B — Install | NBF"}])
    r = J.ops_jobcheck("all", 7)
    orphans = [d for d in r["drift"] if d["kind"] == "calendar_orphan"]
    assert r["critical"] == 1 and len(orphans) == 1 and "VEC-200" in orphans[0]["detail"]


def test_walkthrough_and_unknown_po_not_flagged(monkeypatch):
    _stub(monkeypatch,
          installs_by_date={"2026-06-29": [{"linked_pos": ["VEC-100"], "site_address": "1 Main"}]},
          install_flags=[],
          cal_events=[{"subject": "VEC-100 | A — Install | CFS"},
                      {"subject": "WALKTHROUGH | C — Estimate | City"},       # not a job
                      {"subject": "Dentist appt"}])                          # not a PO
    r = J.ops_jobcheck("all", 7)
    assert not any(d["kind"] == "calendar_orphan" for d in r["drift"])       # neither is drift


def test_crm_incomplete_and_no_address(monkeypatch):
    _stub(monkeypatch,
          installs_by_date={"2026-06-29": [{"linked_pos": ["VEC-300"], "client_company": "D", "scheduled_date": "2026-06-29"}]},  # no site_address
          install_flags=["VEC-300 — no calendar event (dispatch_id missing)"],
          cal_events=[])
    r = J.ops_jobcheck("all", 7)
    kinds = {d["kind"] for d in r["drift"]}
    assert "crm_incomplete" in kinds and "no_address" in kinds


def test_clean_when_aligned(monkeypatch):
    _stub(monkeypatch,
          installs_by_date={"2026-06-29": [{"linked_pos": ["VEC-100"], "site_address": "1 Main"}]},
          install_flags=[],
          cal_events=[{"subject": "VEC-100 | A — Install | CFS"}])
    r = J.ops_jobcheck("all", 7)
    assert r["ok"] and not r["drift"] and "reconcile" in r["summary"]
