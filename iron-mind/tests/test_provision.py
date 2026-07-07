"""Need-acquisition pipeline — 'they can get anything they need', gated. Locks: safe
self-serve, sensitive→operator request, unknown fails safe, operator-only grant/deny, and
that grant records authorization (doesn't itself move money/hand a credential). Pure —
needs file + tg + turn-origin all stubbed (no real pings).
"""
from __future__ import annotations
import iron_mind_provision as P
import iron_mind_outbound_gate as OG


def _setup(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "_NEEDS_F", str(tmp_path / "needs.json"))
    monkeypatch.setattr(P, "_tg", lambda msg, tag: None)   # no real Telegram pings in tests
    monkeypatch.setattr(P, "_audit", lambda *a, **k: None)


def test_safe_kinds_self_serve(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    for k in ("retry", "more_time", "more_compute", "rewarm_feed", "read_own_data", "scratch_space"):
        r = P.request_resource(k, "x", agent="iron_mind")
        assert r["self_serve"] is True, k
    assert P.pending_needs()["count"] == 0   # nothing queued — agent just proceeds


def test_sensitive_kinds_file_a_request_not_blocked(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    for k in ("credential", "api_key", "money", "install_dependency", "delete_data", "security_change"):
        r = P.request_resource(k, f"need {k}", agent="ops")
        assert r["self_serve"] is False and r["pending"] is True   # filed, but agent NOT blocked
    assert P.pending_needs()["count"] == 6


def test_unknown_kind_fails_safe_to_operator(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    r = P.request_resource("frobnicate", "weird", agent="ops")
    assert r["self_serve"] is False and r["pending"] is True
    assert P.pending_needs()["needs"][0]["classified"] == "unknown->sensitive"


def test_grant_is_operator_only(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    nid = P.request_resource("api_key", "vendor", agent="ops")["need_id"]
    OG.set_turn_origin(None)
    assert P.grant_need(nid)["ok"] is False          # no agent/scheduled self-grant
    OG.set_turn_origin("scheduled_task")
    assert P.grant_need(nid)["ok"] is False           # scheduled loop can't self-grant either
    OG.set_turn_origin("user_chat")
    g = P.grant_need(nid)
    assert g["ok"] and g["status"] == "granted"
    assert P.pending_needs()["count"] == 0
    OG.set_turn_origin(None)


def test_deny_and_double_resolve_guard(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    nid = P.request_resource("money", "spend $X", agent="iron_mind")["need_id"]
    OG.set_turn_origin("user_chat")
    assert P.deny_need(nid, "not now")["status"] == "denied"
    assert P.grant_need(nid)["ok"] is False   # already resolved — can't flip
    OG.set_turn_origin(None)
