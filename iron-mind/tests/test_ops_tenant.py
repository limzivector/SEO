"""The ops config/ontology layer: business definition as swappable tenant data, with
loud validation so a half-defined business can't silently mis-route money or email.
Pure — no network.
"""
from __future__ import annotations
import iron_mind_ops_tenant as T


def test_becerra_tenant_valid():
    r = T.validate_tenant("becerra")
    assert r["ok"], r["errors"]
    assert T.validate_all()["becerra"]["ok"]


def test_brand_resolution_from_po():
    assert T.resolve_brand_from_po("VEC-2026-00114") == "vector"
    assert T.resolve_brand_from_po("BMG-070126") == "bmg"
    assert T.resolve_brand_from_po("MK123") == "vector"        # NBF
    assert T.resolve_brand_from_po("COI-555") == "vector"       # Source COI
    assert T.resolve_brand_from_po("SC-Ramirez") == "stucco"    # recognized, out of scope
    assert T.resolve_brand_from_po("ZZZ-1") is None             # unknown -> ask


def test_vtx_is_banned_not_routed():
    assert T.is_banned_po("VTX-1") is True
    # VTX must NOT resolve to a brand (it's banned; force a correction to VEC)
    assert T.resolve_brand_from_po("VTX-1") is None


def test_billing_map_locked_cc():
    b = T.billing_for("Source COI")
    assert b["brand"] == "vector"
    assert b["to"] == ["maria@sourcecoi.com"]
    assert set(b["cc"]) == {"lucien@sourcecoi.com", "accounting@sourcecoi.com"}
    assert b.get("cc_locked") is True


def test_brand_routing_fields():
    assert T.mailbox_for("vector") == "alex@vectorinstallations.com"
    assert T.mailbox_for("bmg") == "alex@businessmoving.com"
    assert T.graph_account_for("bmg") == "bmg"
    assert T.workspace_id("vector", "sales") == "44444444-4444-4444-8444-444444444444"
    assert T.business_id("bmg") == "c8f11297-5828-413b-a0dc-43a1e999e39d"
    assert T.signature_key("vector") == "vector"


def test_scope_gate():
    assert T.is_in_scope("vector") and T.is_in_scope("bmg")
    assert not T.is_in_scope("stucco")          # defined for safety, out of scope
    assert set(T.list_brands()) == {"vector", "bmg"}


def test_missing_brand_field_fails_loud(monkeypatch):
    # Simulate a half-defined new tenant -> validation must flag it, never pass silently.
    bad = {"id": "acme", "display_name": "Acme", "approval_authority": "Owner",
           "in_scope_brands": ["main"],
           "brands": {"main": {"name": "Acme Main"}}}  # missing mailbox/business_id/...
    monkeypatch.setitem(T._TENANTS, "acme", bad)
    r = T.validate_tenant("acme")
    assert not r["ok"]
    assert any("mailbox" in e for e in r["errors"])


def test_unknown_lookups_fail_soft():
    assert T.get_brand("nope") == {}
    assert T.billing_for("some random dealer") == {}
    assert T.mailbox_for("nope") is None
