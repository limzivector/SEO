"""2026-07-02 stress-test regressions — the ops agent found these live:

1. get_ar_aging + get_crm_snapshot counted status=sent ONLY, dropping overdue/viewed/
   partial (~90% of real AR). Must scope to the full OPEN set.
2. get_crm_snapshot/get_ar_aging leaked Stucco on brand='all' — only get_pending_estimates
   was force-scoped in the MCP. Every aggregate read must be in _SCOPE_BRAND_TOOLS.
3. ops_attribution's open-invoice set omitted 'viewed'.
4. ops_status failed with 'not loaded' instead of cold-starting.
"""
from __future__ import annotations
import json
import os
import re
import subprocess
import sys
import types
from datetime import datetime, timezone, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


class _CapSupa:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []

    def supa_get(self, table, **kw):
        self.filters.append(kw.get("filter", ""))
        return {"ok": True, "rows": self.rows}


def _inv(days_ago, status, total=1000, wsid="ws-1"):
    return {"id": f"i{days_ago}{status}", "workspace_id": wsid, "doc_number": "D1",
            "client_company": "Acme", "client_email": "a@b.com", "total_amount": total,
            "balance_due": total, "due_date": "2026-06-01", "status": status,
            "created_at": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()}


# ── 1. AR reads count the full OPEN set, not just 'sent' ──────────────────────
def test_get_ar_aging_uses_open_status_set(monkeypatch):
    import iron_mind_crm_ops as C
    rows = [_inv(5, "sent"), _inv(40, "overdue"), _inv(20, "viewed"), _inv(80, "partial")]
    cap = _CapSupa(rows)
    monkeypatch.setattr(C, "_supa", lambda: cap)
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_ar_aging("all")
    assert r["ok"]
    f = cap.filters[0]
    assert "eq.sent" not in f, "must NOT be scoped to status=sent only"
    for s in ("sent", "overdue", "viewed", "partial"):
        assert s in f, f"open status {s!r} missing from AR filter: {f}"
    assert r["total_open_invoices"] == 4
    assert r["grand_total_usd"] == 4000.0
    print("PASS test_get_ar_aging_uses_open_status_set")


def test_get_crm_snapshot_totals_full_open_book(monkeypatch):
    import iron_mind_crm_ops as C
    # 3 supa_get calls (jobs, invoices, estimates). Feed the same rows to all; only
    # invoices matter for AR. Two open invoices totaling 3000.
    inv_rows = [_inv(30, "overdue", total=2000), _inv(5, "viewed", total=1000)]
    calls = {"n": 0}

    class _Multi:
        def supa_get(self, table, **kw):
            calls["n"] += 1
            return {"ok": True, "rows": inv_rows if table == "invoices" else []}

    monkeypatch.setattr(C, "_supa", lambda: _Multi())
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_crm_snapshot("all")
    assert r["ok"]
    assert r["totals"]["open_invoices"] == 2
    assert r["totals"]["ar_total_usd"] == 3000.0
    assert "overdue_invoices" in r["totals"], "back-compat key for ops_radar must persist"
    assert r["totals"]["overdue_invoices"] == 1  # only the 30-day one is >14d
    assert "open_ar" in r
    print("PASS test_get_crm_snapshot_totals_full_open_book")


# ── 2. Stucco firewall covers every aggregate read ───────────────────────────
def test_mcp_scope_brand_tools_cover_aggregate_reads():
    src = open(os.path.join(BASE_DIR, "iron_mind_mcp.py"), encoding="utf-8").read()
    m = re.search(r"_SCOPE_BRAND_TOOLS\s*=\s*\{(.*?)\}", src, re.DOTALL)
    assert m, "_SCOPE_BRAND_TOOLS set not found"
    block = m.group(1)
    # ops_dunning_cycle dropped 2026-07-06: the brain-side dunning ladder was killed
    # (commit 32073d9, Ismael directive) — the tool is a disabled stub, so it no longer
    # needs firewall-scoping. Every LIVE aggregate read still must be vecbmg-forced.
    for name in ("get_crm_snapshot", "get_ar_aging", "get_jobs_schedule",
                 "get_pending_estimates", "ops_attribution"):
        assert f'"{name}"' in block, f"{name} must be force-scoped to vecbmg (Stucco leak risk)"
    print("PASS test_mcp_scope_brand_tools_cover_aggregate_reads")


# ── 3. attribution open set includes 'viewed' + scorer is vecbmg ─────────────
def test_attribution_open_set_and_scope():
    import iron_mind_ops_attribution as A
    assert "viewed" in A.INV_OPEN, "attribution must count 'viewed' invoices as open"
    src = open(os.path.join(BASE_DIR, "iron_mind_ops_attribution.py"), encoding="utf-8").read()
    assert 'ops_attribution(90, "vecbmg")' in src, "weekly scorer must exclude Stucco (vecbmg)"
    print("PASS test_attribution_open_set_and_scope")


# ── 4. ops_status auto-cold-starts instead of failing ────────────────────────
def test_ops_status_auto_cold_starts(monkeypatch):
    import iron_mind_ops_client as O

    def _fake_cold(*a, **k):
        O._oc = types.SimpleNamespace(__version__="test-ver")
        return {"ok": True}

    monkeypatch.setattr(O, "_oc", None)
    monkeypatch.setattr(O, "_oc_loaded_at", None, raising=False)
    monkeypatch.setattr(O, "cold_start_ops_client", _fake_cold)
    r = O.ops_status()
    assert r.get("ok") is True and r.get("loaded") is True, r
    print("PASS test_ops_status_auto_cold_starts")


# ── 5. dealer scorecard + deal risk use the OPEN set, not sent-only (round 2) ──
def test_dealer_scorecard_uses_open_status(monkeypatch):
    import iron_mind_crm_ops as C
    rows = [_inv(40, "overdue", total=5000), _inv(3, "sent", total=1000)]
    cap = _CapSupa(rows)
    monkeypatch.setattr(C, "_supa", lambda: cap)
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_dealer_scorecard(brand="all")
    assert r["ok"]
    ar_filter = [f for f in cap.filters if "invoices" or "status" in f]
    joined = " ".join(cap.filters)
    assert "eq.sent" not in joined and "overdue" in joined, f"scorecard AR must use open set: {cap.filters}"
    print("PASS test_dealer_scorecard_uses_open_status")


def test_analyze_deal_risk_open_sets(monkeypatch):
    import iron_mind_crm_ops as C
    cap = _CapSupa([])
    monkeypatch.setattr(C, "_supa", lambda: cap)
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    C.analyze_deal_risk("all")
    joined = " ".join(cap.filters)
    assert "eq.sent" not in joined, f"deal-risk must not use sent-only: {cap.filters}"
    assert "overdue" in joined and "viewed" in joined, f"deal-risk must include open/viewed: {cap.filters}"
    print("PASS test_analyze_deal_risk_open_sets")


# ── 6. pending estimates now count VIEWED (the biggest bucket) ────────────────
def test_pending_estimates_includes_viewed(monkeypatch):
    import iron_mind_crm_ops as C
    rows = ([{"id": f"v{i}", "workspace_id": "ws-1", "status": "viewed", "doc_number": "E",
              "client_company": "Acme", "total": 100,
              "created_at": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()} for i in range(50)]
            + [{"id": "d1", "workspace_id": "ws-1", "status": "draft", "doc_number": "E",
                "client_company": "Acme", "total": 100,
                "created_at": datetime.now(timezone.utc).isoformat()}])
    cap = _CapSupa(rows)
    monkeypatch.setattr(C, "_supa", lambda: cap)
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_pending_estimates("all")
    assert r["ok"]
    assert "viewed" in cap.filters[0], f"must query viewed estimates: {cap.filters[0]}"
    assert r["viewed_count"] == 50 and r["total_in_flight"] == 51
    assert r["stale_count"] == 50  # all 50 viewed are 30d old -> stale
    print("PASS test_pending_estimates_includes_viewed")


# ── 7. 'all' scope excludes Stucco at the data layer ─────────────────────────
def test_all_scope_excludes_stucco():
    import iron_mind_crm_ops as C
    stu = "22222222-2222-4222-8222-222222222222"
    allw = C._workspaces("all")
    assert stu not in allw, f"'all' must never include the Stucco workspace: {allw}"
    src = open(os.path.join(BASE_DIR, "iron_mind_crm_ops.py"), encoding="utf-8").read()
    assert 'analyze_deal_risk(brand="vecbmg")' in src, "proactive signal must pass vecbmg explicitly"
    print("PASS test_all_scope_excludes_stucco")


# ── 8. snapshot fails LOUD (partial flag) when a pull errors ──────────────────
def test_snapshot_flags_partial_on_failed_pull(monkeypatch):
    import iron_mind_crm_ops as C

    class _Flaky:
        def supa_get(self, table, **kw):
            if table == "invoices":
                return {"ok": False, "error": "db timeout"}
            return {"ok": True, "rows": []}

    monkeypatch.setattr(C, "_supa", lambda: _Flaky())
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_crm_snapshot("all")
    assert r.get("partial") is True, "a failed pull must set partial=True, never look like 'all clear'"
    assert any("invoices" in e for e in r.get("errors", []))
    print("PASS test_snapshot_flags_partial_on_failed_pull")


# ── 9. ops_build_invoice has an idempotency guard (duplicate-invoice safety) ──
def test_ops_build_invoice_idempotent(monkeypatch):
    import iron_mind_ops_client as O
    calls = {"n": 0}

    class _Stub:
        def build_invoice(self, **kw):
            calls["n"] += 1
            return {"ok": True, "invoice_id": "inv-999", "doc_number": "3999"}

    monkeypatch.setattr(O, "_ensure_loaded", lambda: {"ok": True})
    monkeypatch.setattr(O, "_oc", _Stub())
    # fresh cache
    import tempfile
    monkeypatch.setattr(O, "_IDEM_CACHE", os.path.join(tempfile.gettempdir(), "inv_idem_test.json"))
    try:
        os.remove(O._IDEM_CACHE)
    except OSError:
        pass
    a = O.ops_build_invoice(brand="vector", client_company="Acme", total=1000)
    b = O.ops_build_invoice(brand="vector", client_company="Acme", total=1000)  # retry
    assert a.get("ok") and b.get("ok")
    assert calls["n"] == 1, "identical invoice build within window must NOT hit upstream twice"
    assert b.get("idempotent_replay") is True
    print("PASS test_ops_build_invoice_idempotent")


# ── 10. dealer_health stamps freshness + distinguishes empty model ────────────
def test_dealer_health_freshness(monkeypatch):
    import iron_mind_world_model as W
    monkeypatch.setattr(W, "_load_model", lambda: {"meta": {"last_refresh": None}, "dealers": {}})
    r = W.get_dealer_health("Source COI")
    assert r["ok"] is False and r["stale"] is True
    assert "unavailable" in r["error"], "empty model must read as data-outage, not a clean miss"
    assert "as_of" in r
    print("PASS test_dealer_health_freshness")


# ── 11. dealer scorecard job aggregation (bad 'total' column crashed the jobs pull) ──
def test_dealer_scorecard_aggregates_jobs(monkeypatch):
    import iron_mind_crm_ops as C

    class _TableSupa:
        def __init__(self): self.selects = {}
        def supa_get(self, table, **kw):
            self.selects[table] = kw.get("select", "")
            if table == "installations":
                return {"ok": True, "rows": [
                    {"id": "j1", "workspace_id": "ws-1", "client_company": "Acme Dealer",
                     "status": "completed", "scheduled_date": "2026-06-01",
                     "created_at": "2026-06-01T00:00:00", "linked_pos": ["P1"]}]}
            if table == "invoices":
                return {"ok": True, "rows": [
                    {"id": "i1", "workspace_id": "ws-1", "client_company": "Acme Dealer",
                     "total_amount": 5000, "balance_due": 5000, "created_at": "2026-05-01T00:00:00",
                     "doc_number": "3001"}]}
            return {"ok": True, "rows": []}

    st = _TableSupa()
    monkeypatch.setattr(C, "_supa", lambda: st)
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_dealer_scorecard(brand="all")
    assert "total" not in st.selects.get("installations", ""), "must NOT select nonexistent installations.total (42703)"
    sc = {x["company"]: x for x in r["scorecards"]}
    assert sc["Acme Dealer"]["job_count"] == 1, "jobs must aggregate (was 0 for everyone)"
    assert sc["Acme Dealer"]["last_job_date"], "last_job_date must populate"
    print("PASS test_dealer_scorecard_aggregates_jobs")


# ── 12. MCP payload fix — totals survive as valid JSON (subprocess boot) ──────
_MCP_CHECK = (
    "import sys,os,json\n"
    "sys.path.insert(0, r'{base}')\n"
    "sys.stdout=open(os.devnull,'w')\n"
    "import iron_mind_mcp as M\n"
    "sys.stdout=sys.__stdout__\n"
    "big={{'ok':True,'totals':{{'ar':590454.11,'n':204}},'open_ar':[{{'d':i,'x':'y'*80}} for i in range(400)]}}\n"
    "out=M._fit_payload(big); d=json.loads(out)\n"
    "print('JSON_START'+json.dumps({{"
    "'dh_out': 'get_dealer_health' not in M._SCOPE_BRAND_TOOLS,"
    "'cap_ok': M._MAX_TOOL_CHARS>=20000,"
    "'totals_survived': d.get('totals')=={{'ar':590454.11,'n':204}},"
    "'under_cap': len(out)<=M._MAX_TOOL_CHARS}})+'JSON_END')\n"
)


def test_mcp_payload_and_scope_fixes():
    out = subprocess.run([sys.executable, "-c", _MCP_CHECK.format(base=BASE_DIR)],
                         capture_output=True, text=True, timeout=240, cwd=BASE_DIR).stdout
    p = json.loads(out.split("JSON_START", 1)[1].split("JSON_END", 1)[0])
    assert p["dh_out"], "get_dealer_health must be OUT of _SCOPE_BRAND_TOOLS (no brand param -> crash)"
    assert p["cap_ok"], "payload cap must be raised from the JSON-corrupting 9000"
    assert p["totals_survived"], "totals must survive truncation as valid JSON"
    assert p["under_cap"], "fitted payload must be under the cap"
    print("PASS test_mcp_payload_and_scope_fixes")


def test_mcp_brand_firewall_preserves_explicit_brand():
    """The firewall must coerce only aggregate/empty brand to vecbmg, NOT clobber vector/bmg."""
    src = open(os.path.join(BASE_DIR, "iron_mind_mcp.py"), encoding="utf-8").read()
    assert '"brand" in props' in src, "must only inject brand on tools that declare one"
    assert ('in ("", "all")' in src or "in ('', 'all')" in src), \
        "must coerce only aggregate/empty brand (preserve explicit vector|bmg)"
    print("PASS test_mcp_brand_firewall_preserves_explicit_brand")


# ── 13. scorecard last_job_date is never a FUTURE date ───────────────────────
def test_scorecard_last_job_date_not_future(monkeypatch):
    import iron_mind_crm_ops as C
    today = C._today()
    from datetime import date
    future = "2026-12-31"; past = "2026-03-24"

    class _Supa:
        def supa_get(self, table, **kw):
            if table == "installations":
                return {"ok": True, "rows": [
                    {"id": "j1", "workspace_id": "ws-1", "client_company": "Acme",
                     "status": "scheduled", "scheduled_date": future, "created_at": today + "T00:00:00"},
                    {"id": "j2", "workspace_id": "ws-1", "client_company": "Acme",
                     "status": "completed", "scheduled_date": past, "created_at": "2026-03-24T00:00:00"}]}
            return {"ok": True, "rows": []}

    monkeypatch.setattr(C, "_supa", lambda: _Supa())
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_dealer_scorecard(brand="all")
    acme = {x["company"]: x for x in r["scorecards"]}["Acme"]
    assert acme["last_job_date"] == past, f"last_job_date must be the last PAST job, not future: {acme}"
    assert acme["last_job_date"] <= today
    assert acme["next_scheduled_date"] == future, "future job belongs in next_scheduled_date"
    print("PASS test_scorecard_last_job_date_not_future")


# ── 14. world_model keys dealers by client_company (not project_name regex) ───
def test_world_model_keys_by_client_company(monkeypatch):
    import iron_mind_world_model as W

    rows = [{"client_company": "Source Creative Office Interiors", "status": "completed",
             "created_at": "2026-06-01T00:00:00", "scheduled_date": "2026-06-01"} for _ in range(90)]
    rows += [{"client_company": "Source Creative Office Interiors", "status": "completed",
              "created_at": "2026-06-15T00:00:00", "scheduled_date": "2026-06-15"}]

    def _supa(table=None, select=None, limit=None, filter=None, **kw):
        if table == "installations":
            return {"ok": True, "rows": rows}
        return {"ok": True, "rows": []}

    saved = {}
    monkeypatch.setattr(W, "_SUPA_FN", _supa)
    monkeypatch.setattr(W, "_save_model", lambda m: saved.update(m))
    monkeypatch.setattr(W, "_load_model", lambda: {"meta": {}, "dealers": {}, "contacts": {},
                                                   "jobs": {}, "opportunities": {}})
    W.refresh_world_model()
    dealers = saved.get("dealers", {})
    assert "Source Creative Office Interiors" in dealers, f"must key by client_company: {list(dealers)[:5]}"
    assert dealers["Source Creative Office Interiors"]["recent_jobs_180d"] == 91, \
        "must count ALL of the dealer's installs, not 1 (the regex-key bug)"
    print("PASS test_world_model_keys_by_client_company")


# ── 15. scorecard links jobs across dealer-name variants; flags unmatched; drops test ─
def test_scorecard_name_linking_and_hygiene(monkeypatch):
    import iron_mind_crm_ops as C
    today = C._today()

    def _inst(co, sched):
        return {"id": co + sched, "workspace_id": "ws-1", "client_company": co,
                "status": "completed", "scheduled_date": sched, "created_at": sched + "T00:00:00"}

    def _invc(co, amt):
        return {"id": "i" + co, "workspace_id": "ws-1", "client_company": co,
                "total_amount": amt, "balance_due": amt, "created_at": "2026-05-01T00:00:00",
                "doc_number": "D" + co}

    class _Supa:
        def supa_get(self, table, **kw):
            if table == "installations":
                return {"ok": True, "rows": [
                    _inst("Trelleborg (Kinnarps)", "2026-03-25"),      # dealer buried in parens
                    _inst("Corporate Facility Solutions", "2026-04-17"),  # suffix variant
                    _inst("Acme Corp", "2026-06-01")]}
            if table == "invoices":
                return {"ok": True, "rows": [
                    _invc("Kinnarps", 1160),                             # AR under bare name
                    _invc("Corporate Facility Solutions (CFS)", 37500),  # AR under (CFS)
                    _invc("Lonely Dealer LLC", 9000),                    # AR, no jobs -> unmatched
                    _invc("ZZ TEST CLIENT - DO NOT USE", 1)]}            # test pollution -> dropped
            return {"ok": True, "rows": []}

    monkeypatch.setattr(C, "_supa", lambda: _Supa())
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_dealer_scorecard(brand="all")
    byn = {x["company"]: x for x in r["scorecards"]}
    # test client excluded from AR entirely
    assert "ZZ TEST CLIENT - DO NOT USE" not in byn
    assert r["total_open_ar"] == 47660.0, f"AR must exclude the $1 test client: {r['total_open_ar']}"
    # Kinnarps linked via the buried parenthetical name (tier-3 word-boundary match)
    assert byn["Kinnarps"]["total_jobs"] == 1
    assert byn["Kinnarps"]["jobs_matched_via"] == "Trelleborg (Kinnarps)"
    # CFS linked via canonical (suffix) match
    assert byn["Corporate Facility Solutions (CFS)"]["total_jobs"] == 1
    # genuine no-jobs dealer flagged, not silently zeroed
    assert byn["Lonely Dealer LLC"].get("unmatched_jobs") is True
    assert "Lonely Dealer LLC" in r["unmatched_ar_dealers"]
    print("PASS test_scorecard_name_linking_and_hygiene")


def test_canon_dealer_never_overmerges():
    """Canonicalizer must merge formatting variants but NOT distinct dealers."""
    import iron_mind_crm_ops as C
    assert C._canon_dealer("United Interiors Inc.") == C._canon_dealer("United Interiors")
    assert C._canon_dealer("Corporate Facility Solutions (CFS)") == C._canon_dealer("Corporate Facility Solutions")
    assert C._canon_dealer("Swinerton") != C._canon_dealer("Swinerton Builders Group")
    print("PASS test_canon_dealer_never_overmerges")


def test_dealer_alias_resolves_acronym_whole_name_only(monkeypatch):
    """'Source COI' (acronym) resolves to canonical; a DIFFERENT entity that merely
    contains it ('Academy Fire (Source COI)') is NOT aliased."""
    import iron_mind_crm_ops as C
    assert C._resolve_dealer_name("Source COI") == "Source Creative Office Interiors"
    assert C._resolve_dealer_name("source coi") == "Source Creative Office Interiors"
    assert C._resolve_dealer_name("Academy Fire (Source COI)") == "Academy Fire (Source COI)"
    assert C._resolve_dealer_name("Swinerton") == "Swinerton"  # not aliased

    def _inst(co):
        return {"id": co, "workspace_id": "ws-1", "client_company": co, "status": "completed",
                "scheduled_date": "2026-06-01", "created_at": "2026-06-01T00:00:00"}

    class _Supa:
        def supa_get(self, table, **kw):
            if table == "installations":
                return {"ok": True, "rows": [_inst("Source Creative Office Interiors"), _inst("Source COI")]}
            if table == "invoices":
                return {"ok": True, "rows": [{"id": "i1", "workspace_id": "ws-1",
                        "client_company": "Source Creative Office Interiors", "total_amount": 100,
                        "balance_due": 100, "created_at": "2026-05-01T00:00:00", "doc_number": "D1"}]}
            return {"ok": True, "rows": []}

    monkeypatch.setattr(C, "_supa", lambda: _Supa())
    monkeypatch.setattr(C, "_workspaces", lambda b: ["ws-1"])
    r = C.get_dealer_scorecard(brand="all")
    byn = {x["company"]: x for x in r["scorecards"]}
    assert "Source COI" not in byn, "acronym must fold into the canonical dealer row"
    assert byn["Source Creative Office Interiors"]["total_jobs"] == 2
    print("PASS test_dealer_alias_resolves_acronym_whole_name_only")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q", "-s"]))
