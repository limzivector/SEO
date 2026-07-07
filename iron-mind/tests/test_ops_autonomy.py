"""Graduated/earned autonomy engine — the capability Hermes Agent lacks. Locks: tier
defaults, the immovable hard-locked money/destructive floor (arming REFUSED), earned
promotion via arming, fail-closed on unknown classes. Pure — armed state to temp file.
"""
from __future__ import annotations
import iron_mind_ops_autonomy as A


def _redirect(tmp_path, monkeypatch):
    monkeypatch.setattr(A, "_ARMED_F", str(tmp_path / "armed.json"))


def test_default_tiers(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    assert A.decide("log_lesson")["allow_auto"] is True          # internal -> AUTO
    assert A.decide("estimate_drafted")["must_draft"] is True    # customer -> SUPERVISED
    assert A.decide("invoice_sent")["must_ask"] is True          # money -> HUMAN_LED


def test_money_and_destructive_floor_is_immovable(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    for ac in ("invoice_sent", "sms_sent", "payment_applied", "record_deleted",
               "bulk_action", "push_to_main"):
        d = A.decide(ac)
        assert d["hard_locked"] and d["must_ask"], ac
        # arming a hard-locked class must be REFUSED — the rail 'full approval' can't move
        r = A.arm_autonomy(ac, True)
        assert r["ok"] is False and "HARD-LOCKED" in r["error"]
        assert A.decide(ac)["must_ask"] is True   # still locked after the attempt


def test_earned_promotion_and_revert(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    assert A.decide("estimate_drafted")["tier"] == "SUPERVISED"
    r = A.arm_autonomy("estimate_drafted", True)
    assert r["ok"] and r["effective_tier"] == "AUTO"
    assert A.decide("estimate_drafted")["allow_auto"] is True    # now auto
    A.arm_autonomy("estimate_drafted", False)
    assert A.decide("estimate_drafted")["must_draft"] is True    # reverted in one call


def test_unknown_class_fails_closed(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    d = A.decide("some_new_thing")
    assert d["must_ask"] is True and d["tier"] == "HUMAN_LED"    # never silently auto
    assert A.arm_autonomy("some_new_thing", True)["ok"] is False


def test_status_surfaces_floor_and_armed(tmp_path, monkeypatch):
    _redirect(tmp_path, monkeypatch)
    A.arm_autonomy("email_drafted", True)
    s = A.autonomy_status()
    assert "email_drafted" in s["armed_classes"]
    assert "invoice_sent" in s["hard_locked_floor"]
    assert "sms_sent" in s["hard_locked_floor"]
