"""Fable-5 full-audit fixes (2026-07-01). Locks:
1) the weekly compounder cycle runs as a DIRECT code task (the brain-allowlist gap
   that darked 4 Mondays) and its digest is DELIVERED, not silenced;
2) portfolio_stress ignores degraded/thin grades (no junk-CAGR amplification);
3) compounder_rank surfaces holdings_known so a missing holdings cache can't
   masquerade as clean discovery.
"""
from __future__ import annotations
import iron_mind_tasks as T
import iron_mind_stress as S


def test_weekly_cycle_is_direct_code_task():
    assert "compounder_weekly_rank" in T._DIRECT_TASK_FNS, \
        "weekly rank must run in CODE, never the brain (4 dark Mondays)"
    mod, fn = T._DIRECT_TASK_FNS["compounder_weekly_rank"]
    import importlib
    assert hasattr(importlib.import_module(mod), fn)


def test_direct_digest_is_delivered_not_silenced():
    out = T._summarize_direct_result("compounder_weekly_rank",
                                     {"ok": True, "digest": "WEEKLY BOARD: NVDA #1"})
    assert out == "WEEKLY BOARD: NVDA #1"
    # bookkeeping without a digest stays silent; failures stay loud
    assert T._summarize_direct_result("x", {"ok": True}) == "NO_ACTION"
    assert T._summarize_direct_result("x", {"ok": False, "error": "boom"}).startswith("[ERROR]")


def test_weekly_cycle_tool_is_allowlisted_for_chat():
    import re
    src = open("iron_mind_telegram.py", encoding="utf-8").read()
    m = re.search(r"WEALTH_TOOL_NAMES\s*=\s*\[(.*?)\n\]", src, re.DOTALL)
    assert '"compounder_weekly_cycle"' in m.group(1)


class _W:
    def get_household(self):
        return {"ok": True, "positions": [{"ticker": "NVDA", "weight_pct": 100.0}]}


class _C:
    CYCLICAL_NAMES = set()
    def __init__(self, g): self._g = g
    def compounder_score_batch(self, tickers, fresh=False):
        return {"grades": [self._g]}


class _Th:
    def _theme_for(self, tk): return "AI_SEMIS"


def _stress_dd(grade_row):
    S.configure(wealth_module=_W(), compounder_module=_C(grade_row),
                concentration_module=_Th())
    r = S.portfolio_stress()
    return next(s for s in r["scenarios"] if s["scenario"] == "rate_spike")["est_drawdown_pct"]


def test_stress_ignores_degraded_grade():
    clean = {"ticker": "NVDA", "composite": 95, "velocity_grade": "A+",
             "est_intrinsic_cagr_pct": 68}
    degraded = dict(clean, finviz_degraded=True)
    dd_clean = _stress_dd(clean)
    dd_degraded = _stress_dd(degraded)
    # degraded grade -> treated as ungraded: base cluster shock only, no junk-CAGR
    # amplifier and no quality dampener -> materially different from the clean read
    assert dd_degraded != dd_clean
    assert dd_degraded == _stress_dd({"ticker": "NVDA"})   # same as no grade at all


def test_rank_surfaces_holdings_known(monkeypatch):
    import iron_mind_compounder as C
    monkeypatch.setattr(C, "compounder_universe",
                        lambda **kw: {"tickers": ["FAKEA"], "degraded": False,
                                      "source": "screen_live"})
    monkeypatch.setattr(C, "compounder_score",
                        lambda t, *a, **k: {"ticker": t, "composite": 80, "grade": "A",
                                            "velocity_grade": "A", "durability_grade": "A",
                                            "est_intrinsic_cagr_pct": 20, "scoreable": True,
                                            "scores": {}, "integrity": {"n_available": 8}})
    r = C.compounder_rank(top_n=5, min_composite=50, max_universe=5, deadline_sec=30)
    assert "holdings_known" in r and isinstance(r["holdings_known"], bool)


def test_verifier_watches_recurring_outputs():
    # The 7/1 dark-board class: a recurring artifact going stale past its cadence
    # must alarm; fresh stays healthy; a never-written artifact alarms too.
    from datetime import datetime
    from zoneinfo import ZoneInfo
    import iron_mind_verifier_health as V
    now = datetime(2026, 7, 1, 22, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
    empty = {lbl: [] for *_x, lbl in V._LANES}
    fresh = V.assess(now, None, empty, recurring_ages={"weekly_board": 2.0, "memory_consolidation": 0.5})
    assert fresh["healthy"]
    stale = V.assess(now, None, empty, recurring_ages={"weekly_board": 29.0, "memory_consolidation": 0.5})
    assert not stale["healthy"] and any("weekly_board" in a for a in stale["alarms"])
    missing = V.assess(now, None, empty, recurring_ages={"weekly_board": None, "memory_consolidation": 0.5})
    assert not missing["healthy"] and any("NEVER been written" in a for a in missing["alarms"])
    # pure-core callers that omit recurring_ages are unaffected (back-compat)
    legacy = V.assess(now, None, empty)
    assert legacy["healthy"] and legacy["recurring"] == {}


def test_verifier_live_run_is_healthy_now():
    # After today's backfill the board is fresh — the live check must be green
    # (also proves the runtime mtime plumbing works end-to-end).
    import iron_mind_verifier_health as V
    r = V.run_verifier_health(notify=False)
    assert r["ok"] and "weekly_board" in r.get("recurring", {})
    assert r["recurring"]["weekly_board"]["age_days"] is not None
    assert r["recurring"]["weekly_board"]["age_days"] < 9
