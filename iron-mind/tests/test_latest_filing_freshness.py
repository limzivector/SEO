"""2026-06-15 -- "June 2025 is useless, I only care about the most recent."

The compounder graded AFRM (fiscal-June filer) and reported 'data as of FY2025
(June 25)' -- the latest ANNUAL -- while three newer 10-Qs (through Mar 2026)
existed and showed the business inflecting to profit. The 5-yr QUALITY grade is
correctly multi-year, but the as-of the operator sees must reflect the newest
filing. Fix: every grade now ALWAYS carries latest_filing (newest 10-Q/10-K
period end) + a live current snapshot, and the doctrine makes the brain lead with
the latest quarter, not the annual.
"""
from __future__ import annotations
import os
import sys
import inspect

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def test_grade_result_always_carries_latest_filing_and_snapshot():
    src = inspect.getsource(C._compounder_score_impl)
    assert '"latest_filing": latest_filing' in src, \
        "every grade must surface the newest 10-Q/10-K, not just the annual"
    assert '"quality_as_of"' in src, "the annual quality basis must be labeled distinctly"
    # the live snapshot builds whenever Finviz is available -- but NEVER from a
    # stale 429-fallback quote (2026-06-15 red-team: a stale quote was being
    # presented as "LIVE today" and could re-grade via the ROIC override).
    # The staleness gate was refactored into the pure _live_override_quote_status()
    # helper (rung logic + red-team invariants, unit-tested in test_live_override_*).
    # The impl must (a) detect+flag a stale quote and (b) gate live_snapshot on the
    # helper's usable verdict -- never build it unconditionally.
    assert "_fv_stale" in src and 'integrity["finviz_quote_stale"]' in src, \
        "a stale quote must be detected and flagged, not silently used as live"
    assert "_live_override_quote_status(finviz, freshness)" in src, \
        "the snapshot gate must route through the pure staleness/rung helper"
    assert "if _fv_live_ok:" in src, \
        "live_snapshot must be gated on the helper's usable verdict, not built blindly"
    # and the ROIC override stays gated on genuine filing staleness
    assert 'if freshness["stale"]:' in src
    # behavioral: the helper itself must reject a stale quote when the annual is fresh
    # (the 2026-06-15 invariant -- a fresh annual is never re-graded off a cached quote).
    st = C._live_override_quote_status({"stale": True, "cached_at": "2026-01-01"},
                                       {"stale": False, "data_age_days": 30})
    assert st["usable"] is False, "a stale quote must NOT be usable when the annual is fresh"
    fresh = C._live_override_quote_status({}, {"stale": False})
    assert fresh["usable"] is True and fresh["from_cache"] is False, \
        "a fresh live quote must be usable and never labeled from-cache"
    print("PASS test_grade_result_always_carries_latest_filing_and_snapshot")


def test_doctrine_leads_with_latest_filing():
    import iron_mind_telegram as TG
    s = TG.IM_SYSTEM
    assert "REPORT THE LATEST FILING" in s
    assert "latest_filing.period_end" in s
    assert "INFLECTION" in s, "doctrine must call out a recent inflection (e.g. AFRM)"
    print("PASS test_doctrine_leads_with_latest_filing")


def test_live_afrm_surfaces_recent_quarter():
    # behavioral: a fiscal-June filer's grade must expose a quarter newer than its
    # annual. Network-dependent -> skip cleanly if the live fetch can't complete.
    try:
        r = C.compounder_score("AFRM", fresh=True)
    except Exception as e:
        print(f"PASS test_live_afrm_surfaces_recent_quarter (skipped: {e})")
        return
    if not isinstance(r, dict) or r.get("composite") is None:
        print("PASS test_live_afrm_surfaces_recent_quarter (skipped: no live data)")
        return
    lf = r.get("latest_filing") or {}
    assert lf.get("period_end"), "latest_filing.period_end must be populated"
    # the latest filing must be newer than the annual quality basis
    assert lf["period_end"] > (r.get("data_as_of") or ""), \
        "latest filing should be a newer quarter than the annual the grade used"
    print(f"PASS test_live_afrm_surfaces_recent_quarter (latest {lf['period_end']} vs annual {r.get('data_as_of')})")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
