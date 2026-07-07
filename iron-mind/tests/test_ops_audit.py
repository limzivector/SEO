"""Ops action audit trail — append-only governance record. Locks: controlled vocab,
append-only behavior, gate tally, and that an uncatalogued action is recorded as an
anomaly (never silently dropped). Pure — writes to a temp file via monkeypatch.
"""
from __future__ import annotations
import iron_mind_ops_audit as A


def _redirect(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "_AUDIT_F", str(tmp_path / "ops_audit.jsonl"))


def test_write_and_query(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    assert A.write_audit("sms_sent", brand="vector", target="+1555", gate="operator_authorized",
                         outcome="sid SM1")["ok"]
    assert A.write_audit("invoice_built", brand="bmg", gate="draft")["ok"]
    r = A.ops_audit_report(limit=10)
    assert r["total"] == 2
    assert r["by_gate"]["operator_authorized"] == 1 and r["by_gate"]["draft"] == 1
    assert r["recent"][0]["action"] == "invoice_built"   # newest first


def test_filter_by_action_and_brand(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    A.write_audit("sms_sent", brand="vector", gate="operator_authorized")
    A.write_audit("sms_sent", brand="bmg", gate="operator_authorized")
    A.write_audit("estimate_drafted", brand="vector", gate="draft")
    assert A.ops_audit_report(action="sms_sent")["total"] == 2
    assert A.ops_audit_report(brand="vector")["total"] == 2
    assert A.ops_audit_report(action="sms_sent", brand="bmg")["total"] == 1


def test_uncatalogued_action_recorded_not_dropped(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    A.write_audit("frobnicate", brand="vector")   # not in ACTIONS
    r = A.ops_audit_report()
    assert r["total"] == 1
    assert r["recent"][0]["action"] == "uncatalogued"
    assert "frobnicate" in r["recent"][0]["detail"]


def test_bad_gate_defaults_to_draft(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    A.write_audit("sms_sent", brand="vector", gate="yolo")
    assert A.ops_audit_report()["recent"][0]["gate"] == "draft"


def test_append_only_accumulates(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    for i in range(5):
        A.write_audit("lesson_logged", brand="vector", gate="auto", detail=f"n{i}")
    assert A.ops_audit_report()["total"] == 5   # every write appends, nothing overwrites


def test_audit_vocab_covers_autonomy_hardlocked_floor():
    # Drift guard (verification sweep 2026-06-28): every hard-locked autonomy class MUST be
    # in the audit vocab, or a real write_audit records it as 'uncatalogued' and the oversight
    # rail-bypass CRITICAL check (which keys on the real class name) silently misses it.
    import iron_mind_ops_autonomy as AUT
    hard = {ac for ac, p in AUT._POLICY.items() if p.get("hard_locked")}
    missing = hard - A.ACTIONS
    assert not missing, f"audit vocab missing hard-locked classes: {missing}"


def test_hardlocked_recorded_as_itself_not_uncatalogued(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    A.write_audit("invoice_sent", brand="vector", gate="auto", outcome="ok")  # the bypass case
    rec = A.ops_audit_report()["recent"][0]
    assert rec["action"] == "invoice_sent"   # itself, so oversight can catch it (not 'uncatalogued')
