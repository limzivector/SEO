"""2026-06-18 — the Cyclical Override (the cyclical-trap fix).

Deep cyclicals (memory/commodity semis) look bankrupt on trailing trough data, so the
engine flagged the cycle BOTTOM as a thesis break (MU composite 32 mid-HBM upswing).
The override re-grades TAGGED names on live + through-cycle truth WHEN forward estimates
confirm an upswing. These pin the truth-preserving gate (the abuse guard), the allowlist
discipline, and the live integration (MU corrected). Network-touching integration is
marked and skips cleanly offline.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as F
import iron_mind_compounder as C

F.configure()


# ── the gate: where in the cycle, from forward estimates ──────────────────────────
def test_trough_recovery_on_strong_forward():
    pos, ntm = C._cyclical_cycle_position({"EPS Growth Next Year": "86.9%"})
    assert pos == "trough_recovery" and ntm == 86.9


def test_trough_recovery_on_qoq_when_forward_not_negative():
    pos, _ = C._cyclical_cycle_position(
        {"EPS Growth Next Year": "5%", "EPS Growth Quarter Over Quarter": "200%"})
    assert pos == "trough_recovery"


def test_peak_risk_on_falling_forward():
    pos, ntm = C._cyclical_cycle_position({"EPS Growth Next Year": "-25%"})
    assert pos == "peak_risk" and ntm == -25.0


def test_declining_name_with_noisy_qoq_is_NOT_rescued():
    # the abuse guard: forward EPS falling hard, but a one-off Q/Q comp looks hot ->
    # must read peak_risk (no trough-rescue), never trough_recovery.
    pos, _ = C._cyclical_cycle_position(
        {"EPS Growth Next Year": "-30%", "EPS Growth Quarter Over Quarter": "120%"})
    assert pos == "peak_risk"


def test_mid_cycle():
    pos, _ = C._cyclical_cycle_position({"EPS Growth Next Year": "8%"})
    assert pos == "mid"


def test_no_forward_data_returns_none():
    assert C._cyclical_cycle_position({})[0] is None
    assert C._cyclical_cycle_position(None)[0] is None


# ── allowlist discipline ──────────────────────────────────────────────────────────
def test_allowlist_is_explicit_and_tight():
    assert "MU" in C.CYCLICAL_NAMES
    # linear compounders must NEVER be tagged cyclical (they'd dodge real moat breaks)
    for linear in ("MA", "V", "ANET", "MSFT", "GOOGL", "NVDA", "COST", "LLY"):
        assert linear not in C.CYCLICAL_NAMES, linear


# ── live integration (skips cleanly offline) ─────────────────────────────────────
def test_mu_trough_not_flagged_as_break():
    s = C.compounder_score("MU", use_cache=False)
    if not isinstance(s, dict) or s.get("_error") or s.get("composite") is None:
        import pytest
        pytest.skip("MU live grade unavailable (offline / data source down)")
    ig = s.get("integrity", {})
    # if the cyclical path engaged (live data present), the trough must not read F
    if ig.get("cyclical_override"):
        assert s["composite"] >= 55, "cyclical override must lift MU out of the break zone"
        assert s["grade_basis"] == "cyclical_forward"
        assert ig.get("cycle_position") == "trough_recovery"
        # the rescued dims must be marked, so the override is transparent
        assert s["scores"]["roic"].get("cyclical_override") is True


# ── partial-dark feed: fail LOUD, never a confident trough-F (2026-07-04) ─────────
def test_cyclical_partial_dark_feed_fails_loud(monkeypatch):
    """The 7/4 regression class: the quote SUCCEEDS (price/mcap) but carries NO
    forward-EPS field, so the cycle gate can't read and the override can't fire.
    The raw trailing grade is the TROUGH TRAP — it must be stamped stale (fail loud
    -> thesis monitor defers), NOT ship as a confident F on fresh_annual."""
    _orig = F.finviz_quote

    def _shallow(t, *a, **k):
        q = dict(_orig(t, *a, **k) or {})
        for kk in list(q):                       # strip exactly the forward-growth fields
            if "EPS Growth" in kk or "Quarter Over Quarter" in kk:
                q.pop(kk, None)
        return q

    monkeypatch.setattr(F, "finviz_quote", _shallow)
    monkeypatch.setattr(C.FIN, "finviz_quote", _shallow)
    s = C.compounder_score("MU", use_cache=False)
    if not isinstance(s, dict) or s.get("_error") or s.get("composite") is None:
        import pytest
        pytest.skip("MU live grade unavailable (offline / data source down)")
    ig = s.get("integrity", {})
    assert ig.get("cyclical_forward_feed_dark") is True       # the dark-feed flag is raised
    assert ig.get("cyclical_override") is not True            # override did NOT silently fire
    assert s.get("stale") is True                             # fails LOUD -> monitor defers
    assert s.get("grade_basis") != "cyclical_forward"         # not presented as a live cyclical read


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))


# ── cache must not poison a recovered feed with a feed-dark false-F (2026-07-04) ──
def test_feed_dark_cyclical_grade_is_not_cacheable():
    """The MU audit bug: a feed-dark F(30) got cached and leaked ALL DAY even after
    the feed recovered (fresh grade was C 58 cyclical_forward). A feed-dark cyclical
    grade must be refused from the day cache like finviz_degraded -> re-grade fresh."""
    dark = {"composite": 30, "scoreable": True,
            "integrity": {"cyclical_forward_feed_dark": True, "n_available": 7}}
    unavail = {"composite": 30, "scoreable": True,
               "integrity": {"cyclical_override_unavailable": True, "n_available": 7}}
    healthy = {"composite": 58, "scoreable": True, "integrity": {"n_available": 7}}
    assert C._score_cache_complete(dark) is False       # feed dark -> never cached
    assert C._score_cache_complete(unavail) is False     # 429 dark -> never cached
    assert C._score_cache_complete(healthy) is True      # clean grade still caches
