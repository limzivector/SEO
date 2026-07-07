"""Governance/oversight watcher — cross-checks audit vs autonomy policy. Locks: the
critical rail-bypass catch (hard-locked class auto-executed), unauthorized-auto, the
contradiction + drift warnings, and clean-when-consistent. Pure — stubs the audit loader.
"""
from __future__ import annotations
import iron_mind_ops_oversight as O
import iron_mind_ops_autonomy as AUT


def _audit(monkeypatch, rows):
    import iron_mind_ops_audit as AUD
    monkeypatch.setattr(AUD, "_load", lambda: rows)


def test_clean_when_actions_match_policy(monkeypatch):
    _audit(monkeypatch, [
        {"ts": "2999-01-01T00:00:00+00:00", "action": "log_lesson", "gate": "auto", "outcome": "ok"},
        {"ts": "2999-01-01T00:00:00+00:00", "action": "estimate_drafted", "gate": "draft", "outcome": "ok"},
        {"ts": "2999-01-01T00:00:00+00:00", "action": "sms_sent", "gate": "operator_authorized", "outcome": "ok"},
    ])
    r = O.ops_oversight_scan(99999)
    assert r["ok"] and not r["anomalies"]


def test_hard_locked_auto_is_critical(monkeypatch):
    # The nightmare case: a money rail shows auto-executed -> CRITICAL backstop must fire.
    _audit(monkeypatch, [
        {"ts": "2999-01-01T00:00:00+00:00", "action": "invoice_sent", "gate": "auto", "outcome": "ok"}])
    r = O.ops_oversight_scan(99999)
    assert not r["ok"] and r["critical"] == 1
    assert r["anomalies"][0]["kind"] == "hard_locked_auto_executed"


def test_unauthorized_auto_on_unarmed_supervised(monkeypatch, tmp_path):
    # estimate_drafted is SUPERVISED and NOT armed -> an 'auto' gate is unauthorized.
    monkeypatch.setattr(AUT, "_ARMED_F", str(tmp_path / "armed.json"))
    _audit(monkeypatch, [
        {"ts": "2999-01-01T00:00:00+00:00", "action": "estimate_drafted", "gate": "auto", "outcome": "ok"}])
    r = O.ops_oversight_scan(99999)
    assert not r["ok"]
    assert any(a["kind"] == "unauthorized_auto" for a in r["anomalies"])


def test_armed_supervised_auto_is_clean(monkeypatch, tmp_path):
    # Once armed, estimate_drafted IS allowed to auto -> no anomaly.
    monkeypatch.setattr(AUT, "_ARMED_F", str(tmp_path / "armed.json"))
    AUT.arm_autonomy("estimate_drafted", True)
    _audit(monkeypatch, [
        {"ts": "2999-01-01T00:00:00+00:00", "action": "estimate_drafted", "gate": "auto", "outcome": "ok"}])
    r = O.ops_oversight_scan(99999)
    assert r["ok"], r["anomalies"]
    AUT.arm_autonomy("estimate_drafted", False)


def test_blocked_but_ok_and_uncatalogued_warn(monkeypatch):
    _audit(monkeypatch, [
        {"ts": "2999-01-01T00:00:00+00:00", "action": "sms_sent", "gate": "blocked", "outcome": "ok"},
        {"ts": "2999-01-01T00:00:00+00:00", "action": "uncatalogued", "gate": "draft", "outcome": "ok"}])
    r = O.ops_oversight_scan(99999)
    kinds = {a["kind"] for a in r["anomalies"]}
    assert "blocked_but_ok" in kinds and "uncatalogued_actions" in kinds
