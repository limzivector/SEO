"""2026-06-28 — the PROACTIVE self-upgrade scout (operator-approved full autonomy).

Alex's mandate: keep Iron Mind at the cutting edge WITHOUT him having to update it.
The scout scans the frontier weekly, distills "what got better that we're not
using," and acts inside the SAME safety architecture as self-deploy. These pins
hold the load-bearing invariants:

  - a NEW MODEL is SURFACED for Alex's key, NEVER auto-swapped (the fable-5 scar);
  - only a CLI-ACCEPTED (probe rc=0) model reaches him as "available";
  - a plumbing upgrade dispatches self_fix (which owns the deploy gate);
  - findings dedupe — Alex is pinged ONCE per release, never every Sunday;
  - a clean week is SILENT (no fake motion);
  - nothing raises — the cron stays alive.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_upgrade_scout as S


def _wire(monkeypatch, tmp_path, *, gap, probe_ok=True, search_ok=True):
    """Stub every external edge of the scout and return the recorders."""
    rec = {"tg": [], "self_fix": [], "probed": []}

    # state file -> isolated tmp
    monkeypatch.setattr(S, "STATE_PATH", str(tmp_path / "scout_state.json"))

    # tg send recorder
    S.configure(log_fn=lambda m: None, tg_send_fn=lambda t: rec["tg"].append(t))

    # web_search -> canned non-empty results (or empty to simulate total failure)
    import iron_mind_web as W
    def _fake_search(q, max_results=5):
        if not search_ok:
            return {"ok": False, "error": "429"}
        return {"ok": True, "results": [{"title": "x", "url": "https://x", "snippet": "s"}]}
    monkeypatch.setattr(W, "web_search", _fake_search)

    # brain consult -> canned JSON gap report
    import model_router as MR
    monkeypatch.setattr(MR, "claude_code_consult",
                        lambda *a, **k: gap, raising=False)
    monkeypatch.setattr(MR, "STRATEGIC_PRIMARY_MODEL", "claude-opus-4-8", raising=False)

    # model probe -> (text, sig); ok => available
    def _fake_consult_once(prompt, *, timeout_sec=60, model="", **k):
        rec["probed"].append(model)
        return ("ok", "") if probe_ok else ("", "issue with the selected model")
    monkeypatch.setattr(MR, "_consult_once", _fake_consult_once, raising=False)

    # self_fix recorder
    import iron_mind_claude as C
    def _fake_self_fix(task, extra_context=""):
        rec["self_fix"].append({"task": task, "extra": extra_context})
        return {"ok": True, "dispatched": True}
    monkeypatch.setattr(C, "self_fix", _fake_self_fix, raising=False)

    return rec


_GAP_BOTH = (
    '{"summary":"new opus + a Claude Code feature",'
    '"model_candidates":[{"name":"claude-opus-4-9","why":"smarter","source_url":"https://a"}],'
    '"plumbing_upgrades":[{"key":"cc-subagents-v2","title":"Subagents v2",'
    '"what_changed":"nested agents","why_it_helps":"deeper fan-out","actionable":true,'
    '"concrete_task":"adopt the new subagent API","source_url":"https://b"}]}'
)
_GAP_CLEAN = '{"summary":"nothing new","model_candidates":[],"plumbing_upgrades":[]}'


def test_finds_model_and_plumbing_and_acts(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_BOTH)
    r = S.run_scout()
    assert r["ok"], r
    assert [m["name"] for m in r["new_models"]] == ["claude-opus-4-9"]
    assert [p["title"] for p in r["new_plumbing"]] == ["Subagents v2"]
    # the model was PROBED before being surfaced
    assert "claude-opus-4-9" in rec["probed"]
    # exactly ONE self_fix, for the PLUMBING item — never the model swap
    assert len(rec["self_fix"]) == 1, "one dispatch, the actionable plumbing item"
    assert "Subagents v2" in rec["self_fix"][0]["task"]
    assert "claude-opus-4-9" not in rec["self_fix"][0]["task"], \
        "the model swap must NEVER ride into a self_fix dispatch"
    # Alex was notified, and the digest says the model is his key
    assert rec["tg"], "a new finding notifies Alex"
    assert "your key" in rec["tg"][0].lower() and "claude-opus-4-9" in rec["tg"][0]


def test_dedupes_on_second_run(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_BOTH)
    S.run_scout()
    assert len(rec["self_fix"]) == 1
    # second run, identical findings -> nothing new, no re-notify, no re-dispatch
    r2 = S.run_scout()
    assert r2["ok"]
    assert r2["new_models"] == [] and r2["new_plumbing"] == []
    assert r2["notified"] is False
    assert len(rec["self_fix"]) == 1, "no second dispatch on a repeat finding"


def test_unavailable_model_is_not_surfaced(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_BOTH, probe_ok=False)
    r = S.run_scout()
    assert r["ok"]
    assert r["new_models"] == [], "a CLI-rejected model never reaches Alex as available"
    # but the plumbing item still flows
    assert [p["title"] for p in r["new_plumbing"]] == ["Subagents v2"]
    # and a rejected model is NOT remembered -> it can resurface once it's real
    import json
    st = json.load(open(str(tmp_path / "scout_state.json"), encoding="utf-8"))
    assert not any(k.startswith("model:") for k in st.get("seen", []))


def test_model_swap_never_auto_dispatched(monkeypatch, tmp_path):
    # a model-only finding (no plumbing) must produce ZERO self_fix dispatches
    gap = ('{"summary":"newer opus","model_candidates":'
           '[{"name":"claude-opus-4-9","why":"x","source_url":"https://a"}],'
           '"plumbing_upgrades":[]}')
    rec = _wire(monkeypatch, tmp_path, gap=gap)
    r = S.run_scout()
    assert r["ok"] and r["new_models"], r
    assert rec["self_fix"] == [], "a model swap is Alex's key — never an auto-dispatch"
    assert r["dispatched"] is None


def test_clean_week_is_silent(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_CLEAN)
    r = S.run_scout()
    assert r["ok"]
    assert r["new_models"] == [] and r["new_plumbing"] == []
    assert rec["tg"] == [], "no findings -> no Telegram (no fake motion)"
    assert rec["self_fix"] == []


def test_no_dispatch_flag_scans_but_never_fires(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_BOTH)
    r = S.run_scout(dispatch=False)
    assert r["ok"] and r["new_plumbing"]
    assert rec["self_fix"] == [], "dispatch=False is a dry run"
    assert r["dispatched"] is None


def test_total_search_failure_is_clean(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_BOTH, search_ok=False)
    r = S.run_scout()
    assert r["ok"] is False
    assert r["error"] and "search" in r["error"].lower()
    assert rec["tg"] == [] and rec["self_fix"] == []


def test_force_resurfaces_seen_findings(monkeypatch, tmp_path):
    rec = _wire(monkeypatch, tmp_path, gap=_GAP_BOTH)
    S.run_scout()
    r2 = S.run_scout(force=True)
    assert r2["new_models"] and r2["new_plumbing"], "force ignores the dedupe memory"
    assert len(rec["self_fix"]) == 2, "force re-dispatches"
