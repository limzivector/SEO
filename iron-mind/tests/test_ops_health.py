"""Proactive ops integration health + self-healing watchdog. Locks: per-brand Graph
probe classification, the false-alert guard (ops_client-not-loaded != rail down), and
the watchdog dedup/recovery logic. Pure — stubs Graph + ops_status, no network.
"""
from __future__ import annotations
import iron_mind_ops_health as H


def test_healthy_when_tokens_ok(monkeypatch):
    monkeypatch.setattr(H.G, "_ensure_token", lambda acct: {"ok": True, "token": "x"})
    monkeypatch.setattr(H.G, "list_accounts", lambda: {"accounts": [
        {"label": "vector", "expires_at": "2026-06-29T00:00:00+00:00"},
        {"label": "bmg", "expires_at": "2026-06-29T00:00:00+00:00"}]})
    import iron_mind_ops_client as O
    monkeypatch.setattr(O, "ops_status", lambda: {"ok": True, "loaded": True, "version": "x"})
    r = H.ops_health()
    assert r["ok"] and not r["degraded"]
    rails = {i["rail"]: i["status"] for i in r["integrations"]}
    assert rails["graph:vector"] == "healthy" and rails["graph:bmg"] == "healthy"
    assert rails["crm_ops"] == "healthy"


def test_dead_token_flags_degraded(monkeypatch):
    def fake_ensure(acct):
        return {"ok": False, "error": "re-auth needed"} if acct == "vector" else {"ok": True, "token": "x"}
    monkeypatch.setattr(H.G, "_ensure_token", fake_ensure)
    monkeypatch.setattr(H.G, "list_accounts", lambda: {"accounts": []})
    import iron_mind_ops_client as O
    monkeypatch.setattr(O, "ops_status", lambda: {"ok": True, "loaded": True})
    r = H.ops_health()
    assert not r["ok"]
    assert any(d["rail"] == "graph:vector" and d["status"] == "dead" for d in r["degraded"])


def test_ops_client_not_loaded_is_not_a_false_alert(monkeypatch):
    monkeypatch.setattr(H.G, "_ensure_token", lambda acct: {"ok": True, "token": "x"})
    monkeypatch.setattr(H.G, "list_accounts", lambda: {"accounts": []})
    import iron_mind_ops_client as O
    monkeypatch.setattr(O, "ops_status", lambda: {"ok": False, "loaded": False, "summary": "not cold-started"})
    r = H.ops_health()
    # crm 'unknown' must NOT count as degraded (it loads in the agent's own process)
    assert r["ok"]
    assert {i["rail"]: i["status"] for i in r["integrations"]}["crm_ops"] == "unknown"


def test_watchdog_alerts_once_then_recovers(monkeypatch):
    pings = []
    monkeypatch.setattr(H, "_load_seen", lambda: getattr(H, "_T_SEEN", {}))
    monkeypatch.setattr(H, "_save_seen", lambda d: setattr(H, "_T_SEEN", d))
    # route the alert
    import sys, types
    fake_v6 = types.ModuleType("iron_mind_v6")
    fake_v6.tg_send = lambda msg, tag=None: pings.append((tag, msg))
    monkeypatch.setitem(sys.modules, "iron_mind_v6", fake_v6)

    # 1) degraded -> one alert
    monkeypatch.setattr(H, "ops_health", lambda tenant_id=None: {"ok": False,
        "degraded": [{"rail": "graph:vector", "status": "dead", "detail": "re-auth"}]})
    H.run_ops_health_watchdog()
    # 2) still same degradation -> NO second alert (dedup)
    H.run_ops_health_watchdog()
    assert sum(1 for t, _ in pings if t == "ops_health_degraded") == 1
    # 3) recovered -> recovery note
    monkeypatch.setattr(H, "ops_health", lambda tenant_id=None: {"ok": True, "degraded": []})
    H.run_ops_health_watchdog()
    assert any(t == "ops_health_back" for t, _ in pings)
