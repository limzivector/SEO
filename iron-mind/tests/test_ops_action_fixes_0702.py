"""2026-07-02 — action/write-layer stress-audit regressions.

Covers: calendar timezone normalization (offset-bearing dateTime mis-timed Graph
events), estimate idempotency key omitting recipient, dispatch/walkthrough missing
idempotency guards, and the photo-lead silent-drop on scope failure.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


# ── calendar: dateTime must not carry an offset when timeZone is set ──────────
def test_calendar_la_wall_clock_strips_offset():
    import iron_mind_msgraph as M
    assert M._la_wall_clock("2026-05-08T15:00:00-07:00") == "2026-05-08T15:00:00"
    assert M._la_wall_clock("2026-05-08T15:00:00") == "2026-05-08T15:00:00"
    # UTC converts to LA wall-clock (22:00Z = 15:00 PDT)
    assert M._la_wall_clock("2026-05-08T22:00:00Z") == "2026-05-08T15:00:00"
    print("PASS test_calendar_la_wall_clock_strips_offset")


# ── estimate idempotency key must include recipient identity ─────────────────
def test_estimate_idem_key_includes_recipient():
    import iron_mind_ops_client as O
    base = dict(brand="vector", client_company="Acme", project_name="HQ", total=5000)
    k1 = O._estimate_idempotency_key(**base, client_email="a@acme.com")
    k2 = O._estimate_idempotency_key(**base, client_email="b@acme.com")
    assert k1 != k2, "distinct recipients must produce distinct idem keys (no cross-recipient collision)"
    k3 = O._estimate_idempotency_key(**base, client_email="a@acme.com")
    assert k1 == k3, "same inputs must be stable"
    print("PASS test_estimate_idem_key_includes_recipient")


# ── dispatch + walkthrough now have idempotency guards ───────────────────────
def _wire(monkeypatch, O, fnname, stub):
    monkeypatch.setattr(O, "_ensure_loaded", lambda: {"ok": True})
    monkeypatch.setattr(O, "_oc", stub)
    import tempfile
    monkeypatch.setattr(O, "_IDEM_CACHE", os.path.join(tempfile.gettempdir(), f"{fnname}_idem_test.json"))
    try:
        os.remove(O._IDEM_CACHE)
    except OSError:
        pass


def test_dispatch_idempotent(monkeypatch):
    import iron_mind_ops_client as O
    calls = {"n": 0}

    class _Stub:
        def dispatch_via_agent(self, **kw):
            calls["n"] += 1
            return {"ok": True, "installation_id": "PO-1"}

    _wire(monkeypatch, O, "disp", _Stub())
    a = O.ops_dispatch_via_agent(po="PO-1", client="Acme")
    b = O.ops_dispatch_via_agent(po="PO-1", client="Acme")  # retry
    assert a.get("ok") and b.get("ok")
    assert calls["n"] == 1, "identical dispatch within window must not double-book"
    assert b.get("idempotent_replay") is True
    print("PASS test_dispatch_idempotent")


def test_walkthrough_idempotent(monkeypatch):
    import iron_mind_ops_client as O
    calls = {"n": 0}

    class _Stub:
        def create_walkthrough(self, **kw):
            calls["n"] += 1
            return {"ok": True, "contact_id": "c1", "event_id": "e1"}

    # walkthrough calls the outbound gate; make it a no-op success
    monkeypatch.setitem(sys.modules, "iron_mind_outbound_gate",
                        type("G", (), {"require_explicit_instruction": staticmethod(lambda *a, **k: None)})())
    _wire(monkeypatch, O, "walk", _Stub())
    a = O.ops_create_walkthrough(client="Acme", date="2026-07-10")
    b = O.ops_create_walkthrough(client="Acme", date="2026-07-10")  # retry
    assert a.get("ok") and b.get("ok")
    assert calls["n"] == 1, "identical walkthrough within window must not double-create contact+events"
    assert b.get("idempotent_replay") is True
    print("PASS test_walkthrough_idempotent")


# ── photo lead: scope failure must ping Alex + mark done, never silent ────────
def test_photo_scope_failure_pings_and_marks(monkeypatch):
    import iron_mind_photo_estimate as P
    pinged, patched = [], []

    row = {"id": "c1", "first_name": "Jane", "last_name": "Doe",
           "custom_values": {"photo_estimate_pending": {"at": "2026-07-02T10:00:00",
                                                        "brand": "vector", "photos": ["u1"]}}}
    monkeypatch.setattr(P, "scope_photos", lambda *a, **k: None)   # force scope failure
    P.process_pending(
        sb_get=lambda q: [row],
        sb_patch=lambda path, data: patched.append((path, data)),
        brain_fn=lambda *a, **k: "",
        tg_fn=lambda msg: pinged.append(msg),
        log_fn=lambda *a, **k: None,
    )
    assert pinged, "scope failure must PING Alex — never a silent drop"
    assert "couldn't" in pinged[0].lower() or "manual" in pinged[0].lower()
    assert patched and patched[0][1]["custom_values"]["photo_estimate_done"].get("failed") is True, \
        "must stamp done(failed) so it doesn't retry-spam"
    print("PASS test_photo_scope_failure_pings_and_marks")


# ── ops_update_doc_total now goes through the outbound gate + fails closed ────
def test_update_doc_total_gated(monkeypatch):
    import types
    import iron_mind_ops_client as O
    calls = {"gate": 0, "safe": 0}
    fake_og = types.SimpleNamespace(
        require_explicit_instruction=lambda *a, **k: calls.__setitem__("gate", calls["gate"] + 1))
    monkeypatch.setitem(sys.modules, "iron_mind_outbound_gate", fake_og)
    monkeypatch.setattr(O, "_safe_call",
                        lambda *a, **k: (calls.__setitem__("safe", calls["safe"] + 1), {"ok": True})[1])
    r = O.ops_update_doc_total("d1", "estimate", 5000)
    assert calls["gate"] == 1 and calls["safe"] == 1 and r["ok"], "must gate THEN mutate"

    # gate module can't load -> FAIL CLOSED (never mutates)
    monkeypatch.setitem(sys.modules, "iron_mind_outbound_gate", None)  # `import` now raises ImportError
    r2 = O.ops_update_doc_total("d1", "estimate", 5000)
    assert r2["ok"] is False and "fail-closed" in r2["error"], "must refuse to mutate if the gate is down"
    print("PASS test_update_doc_total_gated")


def test_stage_pending_fails_closed():
    """ops_stage_pending_approval must REFUSE (not silently skip the Stale-Estimate Firewall)
    when the outbound gate can't load — the old `_OG = None` path was fail-open."""
    src = open(os.path.join(BASE_DIR, "iron_mind_ops_client.py"), encoding="utf-8").read()
    assert "refusing to stage a pending approval (fail-closed)" in src, "must fail closed on ImportError"
    # the exact fail-open two-liner (import-except-None, then `if _OG is not None:` guard) is gone
    assert "_OG = None\n    if _OG is not None:" not in src, "the fail-open `_OG = None` guard must be removed"
    print("PASS test_stage_pending_fails_closed")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q", "-s"]))


# ── HARD SEND GATE (2026-07-04 audit): the one true client-send never rides the bypass ──
def test_bmg_portal_send_blocked_even_with_bypass_token(monkeypatch):
    """ops_send_bmg_portal_estimate IRREVERSIBLY emails a client. The soft gate
    (require_explicit_instruction) is bypassable by REVENUE_OUTBOUND_BYPASS_TOKEN so
    autonomous loops can DRAFT -- but a real SEND must read the origin directly and
    refuse outside a live user_chat turn, token or no token."""
    import iron_mind_ops_client as OC
    import iron_mind_outbound_gate as OG
    monkeypatch.setenv("REVENUE_OUTBOUND_BYPASS_TOKEN", "x" * 32)   # bypass ARMED
    monkeypatch.setattr(OG, "get_turn_origin", lambda: None)        # autonomous context
    called = {"n": 0}
    monkeypatch.setattr(OC, "_safe_call", lambda *a, **k: called.__setitem__("n", called["n"] + 1) or {"ok": True})
    import pytest
    with pytest.raises(OG.OutboundGateBlocked):
        OC.ops_send_bmg_portal_estimate("est_123")
    assert called["n"] == 0                                          # send never reached the wire


def test_bmg_portal_send_allowed_on_user_chat_turn(monkeypatch):
    import iron_mind_ops_client as OC
    import iron_mind_outbound_gate as OG
    monkeypatch.setenv("REVENUE_OUTBOUND_BYPASS_TOKEN", "x" * 32)
    monkeypatch.setattr(OG, "get_turn_origin", lambda: "user_chat")  # Alex's live turn
    monkeypatch.setattr(OC, "_safe_call", lambda *a, **k: {"ok": True, "sent": True})
    r = OC.ops_send_bmg_portal_estimate("est_123")
    assert r.get("ok") is True                                       # legit send still works
