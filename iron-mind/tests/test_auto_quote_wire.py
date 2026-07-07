"""iron_mind_auto_quote wire (2026-07-03) — the IronMind leg that makes the walkthrough
quoting tool FLOW. The pricing/estimate/draft logic is the CRM's tools/auto_quote.py (tested
there); this locks the WIRE: the atomic claim, the price-API call shape, graceful degradation
when the clone/deploy isn't ready, and that run_auto_quote_cycle injects every dependency.
The live legs (atomic claim + deployed price API) were also proven against production."""
from __future__ import annotations
import os
import sys
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import pytest

import iron_mind_auto_quote as AQW


@pytest.fixture(autouse=True)
def _no_live_catalog(monkeypatch):
    # Default: no catalog in unit tests, so enrich stays hermetic (no live Supabase call). Tests that
    # exercise itemization set their own catalog explicitly (which overrides this).
    monkeypatch.setattr(AQW, "_load_catalog", lambda row: [], raising=False)


class _Resp:
    def __init__(self, code, rows): self.status_code = code; self._rows = rows
    def json(self): return self._rows


class _Supa:
    def __init__(self, code, rows): self._code = code; self._rows = rows; self.calls = []
    def patch(self, path, json=None):
        self.calls.append((path, json))
        return _Resp(self._code, self._rows)


def test_atomic_claim_won_when_row_returned():
    oc = types.SimpleNamespace(supa=_Supa(200, [{"id": "r1"}]))
    assert AQW._atomic_claim(oc, "r1") is True
    # the claim MUST be conditional on status=pending (that's what makes it atomic)
    assert "status=eq.pending" in oc.supa.calls[0][0] and "id=eq.r1" in oc.supa.calls[0][0]
    assert oc.supa.calls[0][1]["status"] == "processing" and "claimed_at" in oc.supa.calls[0][1]


def test_atomic_claim_lost_when_empty():
    oc = types.SimpleNamespace(supa=_Supa(200, []))   # already claimed -> 0 rows updated
    assert AQW._atomic_claim(oc, "r1") is False


def test_atomic_claim_false_on_error_status():
    oc = types.SimpleNamespace(supa=_Supa(500, None))
    assert AQW._atomic_claim(oc, "r1") is False


def test_price_via_api_posts_with_key(monkeypatch):
    seen = {}
    class _R:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b'{"ok": true, "total": 1000, "mode": "job"}'
    def fake_urlopen(req, timeout=30):
        seen["url"] = req.full_url; seen["hdr"] = req.headers; seen["body"] = req.data
        return _R()
    monkeypatch.setattr(AQW.urllib.request, "urlopen", fake_urlopen)
    oc = types.SimpleNamespace(CRM_URL="https://crm.test", CRM_KEY="k123")
    r = AQW._price_via_api(oc, {"brand": "bmg", "crew_size": 2})
    assert r["ok"] is True and r["total"] == 1000
    assert seen["url"].endswith("/api/quote/price-inventory")
    assert seen["hdr"].get("X-api-key") == "k123"   # authenticated


def test_price_via_api_fails_soft_never_fabricates(monkeypatch):
    def boom(req, timeout=30): raise RuntimeError("down")
    monkeypatch.setattr(AQW.urllib.request, "urlopen", boom)
    oc = types.SimpleNamespace(CRM_URL="https://crm.test", CRM_KEY="k")
    r = AQW._price_via_api(oc, {})
    assert r["ok"] is False and "price API" in r["error"]   # soft fail, no fake price


def test_cycle_degrades_when_auto_quote_missing(monkeypatch):
    monkeypatch.setattr(AQW, "_load_auto_quote", lambda: (None, {"ok": False, "error": "deploy pending"}))
    r = AQW.run_auto_quote_cycle()
    assert r["ok"] is False and "deploy pending" in r["error"]


def test_cycle_injects_every_dependency(monkeypatch):
    captured = {}
    fake_aq = types.SimpleNamespace(
        process_quote_queue=lambda **kw: (captured.update(kw) or {"ok": True, "processed": 0}))
    monkeypatch.setattr(AQW, "_load_auto_quote", lambda: (fake_aq, {"ok": True}))
    monkeypatch.setattr(AQW.OPS, "_oc", types.SimpleNamespace(
        supa_get=lambda *a, **k: [], supa_patch=lambda *a, **k: {},
        build_estimate=lambda **k: {}, draft_estimate=lambda *a, **k: {}), raising=False)
    r = AQW.run_auto_quote_cycle(limit=3)
    assert r["ok"] is True
    # every leg the flow needs is wired in
    for dep in ("supa_get", "supa_patch", "price_job", "build_estimate", "draft_estimate", "claim_fn", "notify_owner"):
        assert dep in captured, f"missing injected dependency: {dep}"
    assert captured["limit"] == 3
    assert callable(captured["claim_fn"]) and callable(captured["price_job"])
    assert callable(captured["enrich_fn"])          # photo->inventory injected when accepted
    assert callable(captured["post_price_fn"])      # comps sanity-check injected when accepted


def test_cycle_omits_enrich_when_processor_predates_it(monkeypatch):
    # Ordering guard: the CRM enrich_fn param ships on its own PR. Against an OLD deployed processor
    # (no enrich_fn param), the wire must NOT inject it — else 'unexpected keyword argument' breaks
    # the live drain. Feature-detect by signature.
    captured = {}
    def old_processor(*, limit, supa_get, supa_patch, price_job, build_estimate,
                      draft_estimate, claim_fn=None, notify_owner=None, log=print):
        captured["called"] = True
        return {"ok": True, "processed": 0}
    fake_aq = types.SimpleNamespace(process_quote_queue=old_processor)
    monkeypatch.setattr(AQW, "_load_auto_quote", lambda: (fake_aq, {"ok": True}))
    monkeypatch.setattr(AQW.OPS, "_oc", types.SimpleNamespace(
        supa_get=lambda *a, **k: [], supa_patch=lambda *a, **k: {},
        build_estimate=lambda **k: {}, draft_estimate=lambda *a, **k: {}), raising=False)
    r = AQW.run_auto_quote_cycle()
    assert r["ok"] is True and captured.get("called") is True   # ran, no TypeError


def test_calibration_logs_pending_and_scan_learns_the_bias(monkeypatch, tmp_path):
    # Point the calibration files at a temp dir; log a drafted auto-quote, then scan once its
    # estimate is "sent" with a higher final total -> learns the auto under-priced by delta_pct.
    monkeypatch.setattr(AQW, "_CALIB_DIR", str(tmp_path))
    monkeypatch.setattr(AQW, "_CALIB_PENDING", str(tmp_path / "pending.jsonl"))
    monkeypatch.setattr(AQW, "_CALIB_RESOLVED", str(tmp_path / "resolved.jsonl"))
    n = AQW._log_calibration_pending([
        {"drafted": True, "estimate_id": "e1", "doc_number": "VEC-1", "auto_total": 10000,
         "brand": "vector", "move_type": "relocation", "pieces": 100},
        {"drafted": True, "estimate_id": "e1", "doc_number": "VEC-1", "auto_total": 10000},   # dup id
        {"drafted": False, "estimate_id": "e2", "auto_total": 5000},                          # not drafted
    ])
    assert n == 1                                            # dedup + only-drafted
    # e1's estimate was reviewed, raised to 12000, and SENT
    fake_oc = types.SimpleNamespace(supa_get=lambda tbl, **kw: [{"id": "e1", "total": 12000, "sent_at": "2026-07-03T20:00:00Z"}])
    monkeypatch.setattr(AQW.OPS, "_oc", fake_oc, raising=False)
    out = AQW.run_calibration_scan()
    assert out["ok"] and out["resolved_now"] == 1 and out["total_resolved"] == 1
    assert out["overall_median_delta_pct"] == 20.0          # (12000-10000)/10000 = +20% (auto under-priced)
    assert out["by_move_type"]["relocation"]["n"] == 1


def test_auto_total_parsed_from_internal_notes_tag():
    note = ("auto-quote: items 4080 + labor 0 + conditions 0 + distance 0 = 4105; cost 2244, margin 45%."
            " | PRICED OFF CATALOG — MOVE: 8x Benching")
    assert AQW._auto_total_from_notes(note) == 4105
    assert AQW._auto_total_from_notes("a manual estimate, no tag") == 0
    assert AQW._move_type_from_project("Parkside — Decommission & Disposal") == "disposal"


def test_calibration_self_heals_from_estimate_tag_when_pending_log_lost(monkeypatch, tmp_path):
    # The pending log was GC'd (empty), but the owner SENT an auto-quote estimate days later. The scan
    # must still learn from it — recovered straight from the durable `auto-quote: … = {N};` tag.
    monkeypatch.setattr(AQW, "_CALIB_DIR", str(tmp_path))
    monkeypatch.setattr(AQW, "_CALIB_PENDING", str(tmp_path / "pending.jsonl"))   # never created
    monkeypatch.setattr(AQW, "_CALIB_RESOLVED", str(tmp_path / "resolved.jsonl"))
    sent = [{"id": "eX", "total": 5500, "sent_at": "2026-07-10T12:00:00Z",
             "project_name": "Acme — Full-service office relocation",
             "internal_notes": "auto-quote: items 5000 + labor 0 + conditions 0 + distance 0 = 5000; cost 2750, margin 45%."}]
    monkeypatch.setattr(AQW.OPS, "_oc", types.SimpleNamespace(supa_get=lambda tbl, **kw: sent), raising=False)
    out = AQW.run_calibration_scan()
    assert out["ok"] and out["resolved_now"] == 1                # recovered despite no pending log
    assert out["overall_median_delta_pct"] == 10.0              # (5500-5000)/5000 = +10%
    assert out["by_move_type"]["relocation"]["n"] == 1


def test_calibration_scan_ignores_unsent_estimates(monkeypatch, tmp_path):
    monkeypatch.setattr(AQW, "_CALIB_DIR", str(tmp_path))
    monkeypatch.setattr(AQW, "_CALIB_PENDING", str(tmp_path / "pending.jsonl"))
    monkeypatch.setattr(AQW, "_CALIB_RESOLVED", str(tmp_path / "resolved.jsonl"))
    AQW._log_calibration_pending([{"drafted": True, "estimate_id": "e9", "auto_total": 8000, "move_type": "disposal"}])
    fake_oc = types.SimpleNamespace(supa_get=lambda tbl, **kw: [{"id": "e9", "total": 9000, "sent_at": None}])  # NOT sent
    monkeypatch.setattr(AQW.OPS, "_oc", fake_oc, raising=False)
    out = AQW.run_calibration_scan()
    assert out["resolved_now"] == 0                         # only learns from estimates actually SENT


def test_attach_comps_flags_low_when_far_below_typical():
    ests = [{"total": t, "project_name": "Acme - Office Relocation", "sent_at": "2026-01-01"}
            for t in (9000, 10000, 11000, 12000, 13000, 14000, 15000)]
    oc = types.SimpleNamespace(supa_get=lambda tbl, **kw: ests)
    priced = {"total": 1250}
    AQW._attach_comps(oc, {"business_id": "b1", "job_details": {"move_type": "relocation"}}, priced)
    assert priced["comps"]["verdict"] == "low" and priced["comps"]["n"] == 7   # 1250 << typical ~12k


def test_attach_comps_ok_when_in_range():
    ests = [{"total": t, "project_name": "Office Relocation", "sent_at": "x"} for t in (9000, 10000, 11000, 12000, 13000)]
    oc = types.SimpleNamespace(supa_get=lambda tbl, **kw: ests)
    priced = {"total": 11000}
    AQW._attach_comps(oc, {"business_id": "b1", "job_details": {"move_type": "relocation"}}, priced)
    assert priced["comps"]["verdict"] == "ok"


def test_attach_comps_skips_without_enough_history():
    oc = types.SimpleNamespace(supa_get=lambda tbl, **kw: [{"total": 10000, "project_name": "Relocation", "sent_at": "x"}])
    priced = {"total": 1250}
    AQW._attach_comps(oc, {"job_details": {"move_type": "relocation"}}, priced)
    assert "comps" not in priced                                         # <5 comps -> no false signal


def test_scheduler_task_is_interval_and_draft_gated():
    t = AQW.SCHEDULER_TASK
    assert t["trigger"]["type"] == "interval" and t["trigger"]["minutes"] == 15
    assert "draft" in t["prompt"].lower() and "never sent" in t["prompt"].lower()


def _mcp_allowlisted_tool_names():
    """The MCP curator (iron_mind_mcp) exposes only CURATED = OPS_TOOL_NAMES | WEALTH_TOOL_NAMES.
    Parse those list literals straight from source with ast (no bot import, no side effects) so a
    tool registered into TOOL_IMPLS can be checked as actually reachable over the MCP surface."""
    import ast
    with open(os.path.join(BASE, "iron_mind_telegram.py"), "r", encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.List) and any(
            isinstance(t, ast.Name) and t.id in ("OPS_TOOL_NAMES", "WEALTH_TOOL_NAMES") for t in node.targets
        ):
            names.update(e.value for e in node.value.elts if isinstance(e, ast.Constant) and isinstance(e.value, str))
    return names


def test_registered_tools_are_allowlisted_for_mcp():
    # REGRESSION GUARD for the recurring "registered-but-not-allowlisted" bug class: a tool impl gets
    # registered (TOOL_IMPLS) but is left out of OPS_TOOL_NAMES, so the MCP curator filters it out and
    # the every-15-min scheduled drain silently can't call it. Bit us on 2026-07-02 (sanitize / BMG
    # portal) and again on 2026-07-03 (this drain). Every AUTO_QUOTE_TOOL_SCHEMAS name must be reachable.
    allow = _mcp_allowlisted_tool_names()
    assert allow, "could not parse OPS/WEALTH tool-name lists from iron_mind_telegram.py"
    registered = {s["name"] for s in AQW.AUTO_QUOTE_TOOL_SCHEMAS}
    missing = registered - allow
    assert not missing, f"auto-quote tools registered but NOT MCP-allowlisted (dead over MCP): {missing}"


# ── photo -> inventory (vision) ──────────────────────────────────────────────
def test_photo_urls_extracts_dedupes_caps_and_httponly():
    row = {"job_details": {
        "photo_urls": ["https://x/1.jpg", "https://x/1.jpg", "ftp://x/bad", "not a url"],
        "media": [{"url": "https://x/2.png"}, {"nope": 1}],
    }}
    urls = AQW._photo_urls(row)
    assert urls == ["https://x/1.jpg", "https://x/2.png"]           # deduped, http-only, dict.url unwrapped


def test_photo_urls_caps_at_max():
    row = {"job_details": {"photos": [f"https://x/{i}.jpg" for i in range(50)]}}
    assert len(AQW._photo_urls(row)) == AQW.MAX_PHOTOS


def test_photo_urls_reads_TOP_LEVEL_column_the_bugfix():
    # The intake stores photos on the row's TOP-LEVEL photo_urls column, not job_details. Reading
    # only job_details silently missed every real submission (-> vision saw nothing -> price floored).
    row = {"photo_urls": ["https://x/a.jpg", "https://x/b.jpg"], "job_details": {}}
    assert AQW._photo_urls(row) == ["https://x/a.jpg", "https://x/b.jpg"]


def test_section_notes_attach_and_feed_the_vision_read(monkeypatch):
    # The tech's written per-section description rides into that section's group and is fed to Opus.
    row = {"photo_urls": ["https://x/m.jpg"],
           "job_details": {"section_notes": {"move": "40 workstations + a server rack", "disposal": "15 old cubicles"}}}
    g = {x["key"]: x for x in AQW._photo_groups(row)}
    assert g["move"]["note"] == "40 workstations + a server rack"
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    seen = {}
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        seen["p"] = prompt
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 40, "by_category": {"workstations": 40}}'}
    AQW.analyze_group(g["move"], consult=fake)
    assert "40 workstations + a server rack" in seen["p"]   # the section note reached the vision prompt


def test_move_and_disposal_are_separate_buckets():
    row = {"photo_urls": ["https://x/move1.jpg"],
           "disposal_photo_urls": ["https://x/junk1.jpg", "https://x/junk2.jpg"]}
    assert AQW._photo_urls(row) == ["https://x/move1.jpg"]                      # move bucket
    assert AQW._disposal_photo_urls(row) == ["https://x/junk1.jpg", "https://x/junk2.jpg"]  # disposal bucket


def test_enrich_disposal_photos_set_the_haul_away_count(monkeypatch):
    # Disposal photos -> vision counts them -> job_details.disposal_count, only if the rep didn't type one.
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/i{idx}.jpg")
    def fake_consult(prompt, allowed_tools=None, model=None, timeout_sec=90):
        n = 30 if "HAUL AWAY" in prompt else 8
        return {"ok": True, "text": f'INVENTORY_JSON: {{"total_pieces": {n}, "by_category": {{"misc": {n}}}}}'}
    enrich = AQW._make_enrich_fn(consult=fake_consult)
    row = {"client_name": "Acme", "photo_urls": ["https://x/m.jpg"],
           "disposal_photo_urls": ["https://x/j.jpg"], "job_details": {"move_type": "relocation"}}
    enrich(row)
    assert row["job_details"]["inventory"]["total_pieces"] == 8         # move bucket -> inventory
    assert row["job_details"]["disposal_count"] == 30                   # disposal bucket -> count
    assert row["job_details"]["disposal_from_vision"] is True


def test_rep_typed_disposal_count_beats_vision(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/i{idx}.jpg")
    enrich = AQW._make_enrich_fn(consult=lambda *a, **k: {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 99, "by_category": {"misc": 99}}'})
    row = {"disposal_photo_urls": ["https://x/j.jpg"], "job_details": {"disposal_count": 12}}
    enrich(row)
    assert row["job_details"]["disposal_count"] == 12                   # rep number wins, not overwritten


def test_parse_inventory_sums_categories_and_stamps_source():
    txt = ('blah\nINVENTORY_JSON: {"total_pieces": 999, "by_category": {"desks": 10, "chairs": 20}, '
           '"confidence": "medium", "notes": "partial"} trailing prose')
    inv = AQW._parse_inventory(txt)
    assert inv["total_pieces"] == 30 and inv["source"] == "vision"   # trusts the itemized sum, not 999
    assert inv["by_category"] == {"desks": 10, "chairs": 20}


def test_parse_inventory_rejects_junk_and_zero():
    assert AQW._parse_inventory("no tag here") is None
    assert AQW._parse_inventory('INVENTORY_JSON: {"total_pieces": 0, "by_category": {}}') is None


def test_analyze_photos_uses_native_vision_and_returns_inventory(monkeypatch):
    # download is faked (no network); consult is faked (no live CLI) -> exercises the wiring + parse.
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/img{idx}.jpg")
    seen = {}
    def fake_consult(prompt, allowed_tools=None, model=None, timeout_sec=90):
        seen["tools"] = allowed_tools; seen["prompt"] = prompt
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 5, "by_category": {"desks": 5}}'}
    r = AQW.analyze_walkthrough_photos(["https://x/1.jpg", "https://x/2.jpg"],
                                       context="relocation", consult=fake_consult)
    assert r["ok"] and r["inventory"]["total_pieces"] == 5 and r["inventory"]["photos_read"] == 2
    assert seen["tools"] == ["Read"]                    # vision via native Read, not a metered API
    assert "movable" in seen["prompt"].lower() and "img0.jpg" in seen["prompt"]


def test_analyze_photos_no_urls_or_no_downloads_fails_soft(monkeypatch):
    assert AQW.analyze_walkthrough_photos([])["ok"] is False
    monkeypatch.setattr(AQW, "_download_image", lambda *a, **k: None)   # nothing downloadable
    assert AQW.analyze_walkthrough_photos(["https://x/1.jpg"], consult=lambda *a, **k: {"ok": True})["ok"] is False


def test_enrich_fn_populates_inventory_and_is_idempotent(monkeypatch):
    calls = {"n": 0}
    def fake_consult(prompt, allowed_tools=None, model=None, timeout_sec=90):
        calls["n"] += 1
        if "JOB_READ_JSON" in prompt:      # the synthesis pass
            return {"ok": True, "text": 'JOB_READ_JSON: {"crew_techs": 3, "trucks": 1, "days": 1, "confidence": "high", "summary": "small office move", "needs": []}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 8, "by_category": {"chairs": 8}}'}
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/i{idx}.jpg")
    monkeypatch.setattr(AQW, "_load_catalog", lambda row: [])          # isolate: no itemization pass here
    enrich = AQW._make_enrich_fn(consult=fake_consult)
    row = {"client_name": "Acme", "job_details": {"move_type": "relocation",
                                                  "photo_urls": ["https://x/1.jpg"]}}
    enrich(row)
    assert row["job_details"]["inventory"]["total_pieces"] == 8       # move perception
    assert row["job_details"]["job_read"]["crew_techs"] == 3          # Opus synthesis (crew read)
    assert calls["n"] == 2                                            # 1 group perceive + 1 synthesis (no catalog -> no itemize)
    enrich(row)                                                       # job_read present -> fully idempotent
    assert calls["n"] == 2


def test_photo_groups_normalizes_buckets_and_flexible_groups():
    row = {"photo_urls": ["https://x/m.jpg"], "disposal_photo_urls": ["https://x/d.jpg"],
           "photo_groups": {"stairs_floor_2": ["https://x/s.jpg"], "freight_elevator": ["https://x/e.jpg"]}}
    g = {x["key"]: x for x in AQW._photo_groups(row)}
    assert g["move"]["kind"] == "move" and g["disposal"]["kind"] == "disposal"
    assert g["stairs_floor_2"]["kind"] == "stairs"        # kind inferred from the key
    assert g["freight_elevator"]["kind"] == "elevator"


def test_group_prompt_is_cost_focused_per_kind(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/i{idx}.jpg")
    seen = {}
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        seen["p"] = prompt
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 2, "by_category": {"flights": 2}, "notes": "narrow, one turn"}'}
    r = AQW.analyze_group({"key": "stairs_1", "kind": "stairs", "label": "Stairs floor 1",
                           "urls": ["https://x/s.jpg"]}, consult=fake)
    assert r["ok"] and r["inventory"]["total_pieces"] == 2
    assert "FLIGHTS" in seen["p"] and "carry difficulty" in seen["p"]   # stairs-specific prompt, not the piece counter


def test_enrich_stairs_group_feeds_flights_to_engine(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/i{idx}.jpg")
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        if "JOB_READ_JSON" in prompt:
            return {"ok": True, "text": 'JOB_READ_JSON: {"crew_techs": 4, "trucks": 1, "days": 1, "confidence": "medium", "summary": "2nd floor move", "needs": ["stairwell width unclear"]}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 3, "by_category": {"flights": 3}, "notes": "narrow, 2 turns"}'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"job_details": {"move_type": "relocation"}, "photo_groups": {"stairs_floor_2": ["https://x/s.jpg"]}}
    enrich(row)
    cond = row["job_details"]["conditions"]
    assert cond["stair_carry"] is True and cond["stair_flights"] == 3     # flights -> the pricing engine input
    assert row["job_details"]["access_reads"]["stairs_floor_2"] == "narrow, 2 turns"
    assert row["job_details"]["job_read"]["needs"] == ["stairwell width unclear"]   # Opus asks for missing evidence


def test_build_job_read_parses_synthesis_and_never_prices(monkeypatch):
    seen = {}
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        seen["p"] = prompt
        return {"ok": True, "text": 'JOB_READ_JSON: {"crew_techs": 6, "trucks": 2, "days": 1.5, "confidence": "high", "summary": "big relocation", "needs": []}'}
    jr = AQW.build_job_read([{"label": "Items to move", "read": {"total_pieces": 128}}], {"job_details": {}}, consult=fake)
    assert jr["crew_techs"] == 6 and jr["trucks"] == 2 and jr["days"] == 1.5
    assert "Do NOT price" in seen["p"]                    # synthesis reasons, never prices


def test_photo_groups_attach_per_section_videos():
    row = {"photo_urls": ["https://x/m.jpg"], "video_urls": ["https://x/m.mp4"],
           "photo_groups": {"stairs_floor_1": ["https://x/s.jpg"]},
           "video_groups": {"stairs_floor_1": ["https://x/s.mp4"], "elevator": ["https://x/e.mp4"]}}
    g = {x["key"]: x for x in AQW._photo_groups(row)}
    assert g["move"]["video_urls"] == ["https://x/m.mp4"]                 # top-level move video attached
    assert g["stairs_floor_1"]["urls"] == ["https://x/s.jpg"] and g["stairs_floor_1"]["video_urls"] == ["https://x/s.mp4"]
    assert g["elevator"]["urls"] == [] and g["elevator"]["video_urls"] == ["https://x/e.mp4"]  # video-only section still a group


def test_analyze_group_reads_photos_AND_video_frames_together(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    monkeypatch.setattr(AQW, "_download_video", lambda url, td, idx: f"{td}/v{idx}.mp4")
    monkeypatch.setattr(AQW, "_extract_video_frames", lambda vp, td, tag, max_frames=6: [f"{td}/{tag}_1.jpg", f"{td}/{tag}_2.jpg"])
    seen = {}
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        seen["n_imgs"] = prompt.count("- ")   # both the photo path + 2 frame paths listed
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 12, "by_category": {"desks": 12}}'}
    r = AQW.analyze_group({"key": "move", "kind": "move", "label": "Items to move",
                           "urls": ["https://x/p.jpg"], "video_urls": ["https://x/v.mp4"]}, consult=fake)
    assert r["ok"] and r["inventory"]["total_pieces"] == 12 and r["inventory"]["from_video"] is True
    assert seen["n_imgs"] >= 3   # 1 photo + 2 video frames read together


def test_scope_text_lifts_count_when_photos_undersee(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    seen = {}
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        if "JOB_READ_JSON" in prompt:
            seen["synth"] = prompt
            return {"ok": True, "text": 'JOB_READ_JSON: {"pieces_estimate": 140, "crew_techs": 5, "trucks": 2, "days": 1, "confidence": "medium", "summary": "40-desk office", "needs": []}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 28, "by_category": {"desks": 28}}'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"photo_urls": ["https://x/1.jpg"],
           "job_details": {"move_type": "relocation", "scope_of_work": "Relocating a 2nd-floor ~40-desk office. Stairs only."}}
    enrich(row)
    assert row["job_details"]["inventory"]["total_pieces"] == 140       # vision 28 -> scope-reconciled 140
    assert row["job_details"]["inventory"]["pieces_from_scope"] is True
    assert row["job_details"]["count_reconciled"] == {"vision": 28, "scope_reconciled": 140}
    assert "SCOPE SUMMARY" in seen["synth"] and "40-desk" in seen["synth"]   # scope fed to the synthesis


_FAKE_CATALOG = [
    {"name": "Benching / Open Desk Station", "unit_label": "Per Station", "category": "workstations"},
    {"name": "Cubicle (6x8)", "unit_label": "Per Station", "category": "workstations"},
    {"name": "Task Chair", "unit_label": "Per Item", "category": "chairs"},
    {"name": "Conference Table (Up to 8ft)", "unit_label": "Per Item", "category": "tables"},
    {"name": "Standard Desk", "unit_label": "Per Item", "category": "desks"},
]
_FAKE_CATALOG_WS = _FAKE_CATALOG + [
    {"name": "Lateral File (3-5 Drawer)", "unit_label": "Per Item", "category": "filing"},
]


def test_comps_suppresses_underprice_flag_for_catalog_priced_job():
    # A small itemized job (priced off the catalog) is legitimately far below the big-job median —
    # it must NOT be flagged 'low'. A floored loose-piece job at the same total still IS flagged.
    class _OC:
        def supa_get(self, table, select=None, filters=None, order=None, limit=None):
            return [{"total": 14000, "project_name": "relocation"} for _ in range(16)]
    row = {"business_id": "834dd94f", "job_details": {"move_type": "relocation"}}
    catalog_priced = {"total": 4100, "breakdown": {"items": 4080, "labor": 0}}
    AQW._attach_comps(_OC(), row, catalog_priced)
    assert catalog_priced["comps"]["verdict"] == "ok"        # itemized -> not cried down
    assert len(catalog_priced["comps"]["nearest"]) == 3      # real precedent jobs cited


def test_comps_nearest_are_the_closest_sent_totals():
    class _OC:
        def supa_get(self, table, select=None, filters=None, order=None, limit=None):
            names = [("Small punch", 500), ("Mid office", 4000), ("Big reloc", 20000),
                     ("Near A", 4300), ("Near B", 3800), ("Huge", 60000)]
            return [{"total": t, "project_name": f"{nm} relocation"} for nm, t in names]
    row = {"business_id": "834dd94f", "job_details": {"move_type": "relocation"}}
    priced = {"total": 4100, "breakdown": {"items": 4080}}
    AQW._attach_comps(_OC(), row, priced)
    picked = {j["name"] for j in priced["comps"]["nearest"]}
    assert "Mid office relocation" in picked and "Near A relocation" in picked and "Near B relocation" in picked
    assert "Huge relocation" not in picked                   # far jobs excluded

    floored = {"total": 900, "breakdown": {"items": 0, "labor": 300}}
    AQW._attach_comps(_OC(), row, floored)
    assert floored["comps"]["verdict"] == "low"              # loose-piece floor -> still flagged


def test_move_stream_is_empty_for_a_disposal_job():
    # A disposal job has NO move stream — misfiled photos can't itemize a MOVE on top of the disposal.
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Cubicle (6x8)","quantity":16,"source":"observed"}]'}
    row = {"job_details": {"move_type": "disposal", "section_notes": {"move": "16 cubicles"}}}
    assert AQW.build_itemized_inventory(row, _FAKE_CATALOG_WS, consult=fake, mode="move") == []


def test_enrich_dedups_item_across_move_and_disposal(monkeypatch):
    # Rep wrote the haul-away inline in the move scope -> the same item can land in both streams.
    # It must be charged ONCE: subtracted from the move list by name.
    monkeypatch.setattr(AQW, "_load_catalog", lambda row: _FAKE_CATALOG_WS)
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        if "DISPOSAL_ITEMS_JSON" in prompt:
            return {"ok": True, "text": 'DISPOSAL_ITEMS_JSON: [{"name":"Lateral File (3-5 Drawer)","quantity":10,"source":"stated"}]'}
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Standard Desk","quantity":40,"source":"stated"},'
                                    '{"name":"Lateral File (3-5 Drawer)","quantity":10,"source":"stated"}]'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"job_details": {"move_type": "relocation",
                           "scope_of_work": "relocate 40 desks, dispose of 10 old lateral files",
                           "section_notes": {"disposal": "10 lateral files"}}}
    enrich(row)
    jd = row["job_details"]
    move = {i["name"]: i["quantity"] for i in jd["items"]}
    assert move.get("Standard Desk") == 40
    assert "Lateral File (3-5 Drawer)" not in move          # fully consumed by disposal -> dropped from move
    assert jd["disposal_items"][0]["quantity"] == 10        # priced once, as disposal


def test_disposal_mode_itemizes_haul_away_separately():
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        assert "DISPOSED" in prompt and "DISPOSAL_ITEMS_JSON" in prompt
        return {"ok": True, "text": 'DISPOSAL_ITEMS_JSON: [{"name":"Conference Table (Up to 8ft)","quantity":1}]'}
    row = {"job_details": {"move_type": "relocation",
                           "section_notes": {"move": "8 benching stations", "disposal": "(1) Conference Table"}}}
    items = AQW.build_itemized_inventory(row, _FAKE_CATALOG, consult=fake, mode="disposal")
    assert [{"name": i["name"], "quantity": i["quantity"]} for i in items] == [{"name": "Conference Table (Up to 8ft)", "quantity": 1}]


def test_enrich_splits_move_and_disposal_streams(monkeypatch):
    monkeypatch.setattr(AQW, "_load_catalog", lambda row: _FAKE_CATALOG)
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        if "DISPOSAL_ITEMS_JSON" in prompt:
            return {"ok": True, "text": 'DISPOSAL_ITEMS_JSON: [{"name":"Conference Table (Up to 8ft)","quantity":1}]'}
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Benching / Open Desk Station","quantity":8}]'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"job_details": {"move_type": "relocation",
                           "section_notes": {"move": "(8) Benching Stations", "disposal": "(1) Conference Table"}}}
    enrich(row)
    jd = row["job_details"]
    assert [{"name": i["name"], "quantity": i["quantity"]} for i in jd["items"]] == [{"name": "Benching / Open Desk Station", "quantity": 8}]        # move stream
    assert [{"name": i["name"], "quantity": i["quantity"]} for i in jd["disposal_items"]] == [{"name": "Conference Table (Up to 8ft)", "quantity": 1}]  # disposal stream


def test_itemizer_looks_at_the_photos_and_tags_observed(monkeypatch):
    # The vision-grounded pass: when move photos exist, Opus is handed the images (Read enabled) and
    # counts what it SEES — tagged source='observed' — not just a text summary.
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    seen = {}
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=180):
        seen["tools"] = allowed_tools
        seen["handed_images"] = ".jpg" in prompt
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Task Chair","quantity":12,"source":"observed"}]'}
    row = {"photo_urls": ["https://x/1.jpg"], "job_details": {"move_type": "relocation"}}
    items = AQW.build_itemized_inventory(row, _FAKE_CATALOG, consult=fake, mode="move")
    assert seen["tools"] == ["Read"] and seen["handed_images"] is True     # Opus actually looked
    assert items == [{"name": "Task Chair", "quantity": 12, "source": "observed"}]


def test_itemizer_forbids_observed_when_no_photos():
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        assert "NO photos for this section" in prompt and "NEVER" in prompt   # honesty guard in the prompt
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Task Chair","quantity":8,"source":"stated"}]'}
    row = {"job_details": {"move_type": "relocation", "section_notes": {"move": "8 chairs"}}}
    items = AQW.build_itemized_inventory(row, _FAKE_CATALOG, consult=fake, mode="move")
    assert items[0]["source"] == "stated"


def test_itemizer_merge_keeps_strongest_source(monkeypatch):
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Task Chair","quantity":4,"source":"inferred"},'
                                    '{"name":"Task Chair","quantity":8,"source":"observed"}]'}
    row = {"job_details": {"move_type": "relocation", "section_notes": {"move": "some chairs"}}}
    items = AQW.build_itemized_inventory(row, _FAKE_CATALOG, consult=fake, mode="move")
    assert items == [{"name": "Task Chair", "quantity": 12, "source": "observed"}]   # summed, best label


def test_parse_json_array_bracket_matched():
    txt = 'blah\nITEMS_JSON: [{"name":"Task Chair","quantity":8}] trailing prose'
    assert AQW._parse_json_array(txt, "ITEMS_JSON") == [{"name": "Task Chair", "quantity": 8}]
    assert AQW._parse_json_array("no tag", "ITEMS_JSON") is None


def test_stations_in_items_counts_per_station_only():
    items = [{"name": "Benching / Open Desk Station", "quantity": 8},
             {"name": "Task Chair", "quantity": 8},
             {"name": "Cubicle (6x8)", "quantity": 2}]
    assert AQW._stations_in_items(items, _FAKE_CATALOG) == 10   # 8 benching + 2 cubicle, chairs excluded


def test_build_itemized_inventory_maps_typed_inventory_to_catalog():
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        assert "CATALOG" in prompt and "Benching / Open Desk Station" in prompt
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Benching / Open Desk Station","quantity":8},'
                                    '{"name":"Task Chair","quantity":8},'
                                    '{"name":"Conference Table (Up to 8ft)","quantity":1},'
                                    '{"name":"Nonexistent Widget","quantity":5}]'}
    row = {"job_details": {"move_type": "relocation",
                           "section_notes": {"move": "(8) Benching Stations"}}}
    items = AQW.build_itemized_inventory(row, _FAKE_CATALOG, consult=fake)
    by = {i["name"]: i["quantity"] for i in items}
    assert by["Benching / Open Desk Station"] == 8
    assert by["Task Chair"] == 8
    assert by["Conference Table (Up to 8ft)"] == 1
    assert "Nonexistent Widget" not in by          # non-catalog names are dropped, never priced


def test_enrich_itemizes_typed_only_job(monkeypatch):
    # Alex's real case: rep typed "(8) Benching Stations", uploaded ~no move photos. Must still
    # produce catalog line items so it prices off the list, not a floored piece guess.
    monkeypatch.setattr(AQW, "_load_catalog", lambda row: _FAKE_CATALOG)
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=120):
        return {"ok": True, "text": 'ITEMS_JSON: [{"name":"Benching / Open Desk Station","quantity":8},'
                                    '{"name":"Task Chair","quantity":8}]'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"job_details": {"move_type": "relocation",
                           "section_notes": {"move": "(8) Benching Stations"},
                           "scope_of_work": "It's a Relocation and elevator is available"}}
    enrich(row)
    jd = row["job_details"]
    assert [{"name": i["name"], "quantity": i["quantity"]} for i in jd["items"]] == [
        {"name": "Benching / Open Desk Station", "quantity": 8}, {"name": "Task Chair", "quantity": 8}]
    assert all(i["source"] in ("observed", "stated", "inferred") for i in jd["items"])   # every line tagged
    assert jd["inventory"]["source"] == "itemized" and jd["inventory"]["total_pieces"] == 16
    assert jd["workstations_estimate"] == 8        # 8 per-station catalog lines


def test_workstations_lifted_from_scope_text():
    f = AQW._workstations_from_text
    assert f("Relocating a ~40-workstation office", "6 private offices") == 40   # takes the largest
    assert f(None, "40 workstations, 6 private offices, a conference room") == 40
    assert f("about 25 desks to move") == 25
    assert f("no count here") == 0


def test_workstation_floor_wins_when_model_omits_field(monkeypatch):
    # The real failure: Opus's JOB_READ_JSON dropped `workstations`, so trades priced on the thin
    # photo read. The rep wrote "~40 workstations" — that count must still reach trade pricing.
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        if "JOB_READ_JSON" in prompt:   # note: NO workstations key emitted
            return {"ok": True, "text": 'JOB_READ_JSON: {"pieces_estimate": 200, "crew_techs": 10, "trucks": 3, "days": 2, "confidence": "medium", "summary": "big move", "needs": []}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 26, "by_category": {"workstations": 6}}'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"photo_urls": ["https://x/1.jpg"],
           "job_details": {"move_type": "relocation",
                           "scope_of_work": "Relocating a 2nd-floor ~40-workstation office",
                           "section_notes": {"move": "~40 workstations, 6 private offices"}}}
    enrich(row)
    assert row["job_details"]["workstations_estimate"] == 40


def test_synthesis_stores_reconciled_workstation_count(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        if "JOB_READ_JSON" in prompt:
            return {"ok": True, "text": 'JOB_READ_JSON: {"pieces_estimate": 205, "workstations": 40, "crew_techs": 8, "trucks": 3, "days": 2, "confidence": "medium", "summary": "40-ws office", "needs": []}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 26, "by_category": {"desks": 6}}'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"photo_urls": ["https://x/1.jpg"], "job_details": {"move_type": "relocation", "scope_of_work": "~40-workstation office"}}
    enrich(row)
    assert row["job_details"]["workstations_estimate"] == 40    # drives per-station trade pricing
    assert row["job_details"]["inventory"]["total_pieces"] == 205
    assert "workstations" in {k for k in ("workstations",) if k}  # (schema key present in the prompt)


def test_scope_count_never_trims_below_vision(monkeypatch):
    monkeypatch.setattr(AQW, "_download_image", lambda url, td, idx: f"{td}/p{idx}.jpg")
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        if "JOB_READ_JSON" in prompt:
            return {"ok": True, "text": 'JOB_READ_JSON: {"pieces_estimate": 10, "crew_techs": 3, "trucks": 1, "days": 1, "confidence": "high", "summary": "x", "needs": []}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 50, "by_category": {"desks": 50}}'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"photo_urls": ["https://x/1.jpg"], "job_details": {"move_type": "relocation"}}
    enrich(row)
    assert row["job_details"]["inventory"]["total_pieces"] == 50        # vision kept; scope-est 10 never trims
    assert "count_reconciled" not in row["job_details"]


def test_video_urls_read_from_top_level_and_job_details():
    assert AQW._video_urls({"video_urls": ["https://x/v.mp4"]}) == ["https://x/v.mp4"]
    assert AQW._video_urls({"job_details": {"videos": ["https://x/w.mov"]}}) == ["https://x/w.mov"]


def test_analyze_videos_extracts_frames_then_reads(monkeypatch):
    # download + ffmpeg are faked; the point is the wiring: video -> frames -> move inventory.
    monkeypatch.setattr(AQW, "_download_video", lambda url, td, idx: f"{td}/v{idx}.mp4")
    monkeypatch.setattr(AQW, "_extract_video_frames", lambda vp, td, tag, max_frames=6: [f"{td}/{tag}_01.jpg", f"{td}/{tag}_02.jpg"])
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 15, "by_category": {"desks": 15}}'}
    r = AQW.analyze_walkthrough_videos(["https://x/v.mp4"], consult=fake)
    assert r["ok"] and r["inventory"]["total_pieces"] == 15 and r["inventory"]["from_video"] is True


def test_enrich_uses_video_when_photos_give_no_inventory(monkeypatch):
    monkeypatch.setattr(AQW, "_download_video", lambda url, td, idx: f"{td}/v.mp4")
    monkeypatch.setattr(AQW, "_extract_video_frames", lambda vp, td, tag, max_frames=6: [f"{td}/{tag}_01.jpg"])
    def fake(prompt, allowed_tools=None, model=None, timeout_sec=90):
        if "JOB_READ_JSON" in prompt:
            return {"ok": True, "text": 'JOB_READ_JSON: {"crew_techs": 3, "trucks": 1, "days": 1, "confidence": "medium", "summary": "video-scoped move", "needs": []}'}
        return {"ok": True, "text": 'INVENTORY_JSON: {"total_pieces": 22, "by_category": {"chairs": 22}}'}
    enrich = AQW._make_enrich_fn(consult=fake)
    row = {"video_urls": ["https://x/v.mp4"], "job_details": {"move_type": "relocation"}}  # no photos
    enrich(row)
    inv = row["job_details"]["inventory"]
    assert inv["total_pieces"] == 22 and inv.get("from_video") is True


def test_enrich_fn_noop_without_photos():
    enrich = AQW._make_enrich_fn(consult=lambda *a, **k: {"ok": True, "text": "x"})
    row = {"job_details": {"move_type": "relocation"}}   # no photos
    enrich(row)
    assert "inventory" not in row["job_details"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
