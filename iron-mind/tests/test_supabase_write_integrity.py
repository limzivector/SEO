"""Supabase write-integrity rails (2026-06-29 ops audit). Locks:
- a PATCH that matches 0 rows FAILS (the "Done, crew cleared" lie) + surfaces rows_affected
- a successful PATCH/POST surfaces rows_affected
- the agent can NEVER set crew/foreman on an installations row (dispatch rail)
Pure: _request + perms gate stubbed.
"""
from __future__ import annotations
import iron_mind_supabase as S


def _stub_request(monkeypatch, data):
    monkeypatch.setattr(S, "_request", lambda method, table, **kw: {"ok": True, "data": data})


def _echo_body(monkeypatch):
    # return the body actually sent so we can assert crew/foreman were stripped
    monkeypatch.setattr(S, "_request", lambda method, table, **kw: {"ok": True, "data": [kw.get("body")]})


def _allow_gate(monkeypatch):
    import iron_mind_perms as P
    monkeypatch.setattr(P, "gate", lambda *a, **k: None)


def test_patch_zero_rows_fails(monkeypatch):
    _stub_request(monkeypatch, [])   # PostgREST returns [] when filter matches nothing
    r = S.supa_patch("crew_sms_inbox", "id=eq.5", {"status": "read"})
    assert r["ok"] is False and r.get("rows_affected") == 0 and "did NOT land" in r["error"]


def test_patch_surfaces_rows_affected_on_success(monkeypatch):
    _stub_request(monkeypatch, [{"id": 5, "status": "read"}])
    r = S.supa_patch("crew_sms_inbox", "id=eq.5", {"status": "read"})
    assert r["ok"] is True and r["rows_affected"] == 1


def test_installations_patch_strips_crew_and_foreman(monkeypatch):
    _echo_body(monkeypatch); _allow_gate(monkeypatch)
    r = S.supa_patch("installations", "id=eq.11111111-1111-1111-1111-111111111111",
                     {"crew": ["x", "y"], "foreman": "danny", "status": "scheduled"})
    assert r["ok"] is True
    sent = r["rows"][0]
    assert "crew" not in sent and "foreman" not in sent      # rail stripped them
    assert sent.get("status") == "scheduled"                  # other fields survive


def test_installations_patch_only_crew_is_refused(monkeypatch):
    # strip runs before the gate/request -> a crew-only patch is refused outright
    r = S.supa_patch("installations", "id=eq.abc", {"crew": ["x"], "foreman": "y"})
    assert r["ok"] is False and "owner-only" in r["error"]


def test_post_installations_strips_crew_and_foreman(monkeypatch):
    _echo_body(monkeypatch)
    r = S.supa_post("installations", {"project_name": "ARCO", "crew": ["a", "b"], "foreman": "danny"})
    assert r["ok"] is True
    sent = r["rows"][0]
    assert "crew" not in sent and "foreman" not in sent and sent["project_name"] == "ARCO"
    assert r["rows_affected"] == 1


def test_non_installations_writes_untouched(monkeypatch):
    _echo_body(monkeypatch)
    r = S.supa_post("crew_sms_inbox", {"body": "hi", "crew": "noop"})  # 'crew' on a non-installations table is NOT stripped
    assert r["ok"] is True and r["rows"][0].get("crew") == "noop"


# ── Stucco read-wall (supa_get) — this agent is Vector+BMG ONLY ────────────────

_VEC = "44444444-4444-4444-8444-444444444444"
_BMG = "33333333-3333-4333-8333-333333333333"
_STU = S._STUCCO_WS


def _capture_get(monkeypatch, inscope=(_VEC, _BMG)):
    """Stub _request to capture the query supa_get builds; pin the in-scope workspace set."""
    cap = {}
    def fake(method, table, **kw):
        cap["method"], cap["table"], cap["query"] = method, table, kw.get("query")
        return {"ok": True, "data": []}
    monkeypatch.setattr(S, "_request", fake)
    monkeypatch.setattr(S, "_inscope_workspaces", lambda: list(inscope))
    return cap


def _flat(cap):
    return "&".join(f"{k}={v}" for k, v in (cap.get("query") or []))


def test_stucco_wall_injects_inscope_on_unfiltered_scoped_table(monkeypatch):
    cap = _capture_get(monkeypatch)
    S.supa_get("invoices")
    q = _flat(cap)
    assert f"workspace_id=in.({_VEC},{_BMG})" in q
    assert _STU not in q                          # Stucco is never in the injected scope


def test_stucco_wall_refuses_explicit_stucco_read(monkeypatch):
    cap = _capture_get(monkeypatch)
    called = {"hit": False}
    monkeypatch.setattr(S, "_request", lambda *a, **k: called.__setitem__("hit", True))
    r = S.supa_get("contacts", filter=f"workspace_id=eq.{_STU}")
    assert r["ok"] is True and r["count"] == 0 and r["rows"] == [] and "blocked" in r
    assert called["hit"] is False                 # short-circuited — never hit the DB


def test_stucco_wall_preserves_explicit_vecbmg_filter(monkeypatch):
    cap = _capture_get(monkeypatch)
    S.supa_get("estimates", filter=f"workspace_id=eq.{_VEC}")
    q = _flat(cap)
    assert f"workspace_id={('eq.' + _VEC)}" in q
    assert "in.(" not in q                         # no double-injection when already scoped


def test_stucco_wall_passes_through_nonscoped_table(monkeypatch):
    cap = _capture_get(monkeypatch)
    S.supa_get("doc_number_sequences", filter="workspace_id=x")   # not a walled table
    q = _flat(cap)
    assert "in.(" not in q and "not.eq" not in q   # untouched


def test_stucco_wall_fallback_excludes_stucco_when_crm_unavailable(monkeypatch):
    cap = _capture_get(monkeypatch, inscope=())    # crm_ops down -> empty in-scope set
    S.supa_get("leads")
    q = _flat(cap)
    assert f"workspace_id=not.eq.{_STU}" in q       # fail-safe still excludes Stucco
