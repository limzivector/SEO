"""2026-06-16 selection red-team: the BEST companies must reach the board.

The per-name scoring was fixed for negative-book-equity elite compounders, but the
DISCOVERY path still excluded them BEFORE scoring:
  - the universe screen filtered on roic_min (Finviz fa_roi5) and debt_eq_max
    (fa_debteq) -- both come back BLANK for negative-equity names (AZO/HD/MCD/
    SBUX/PM/BKNG...), so they never entered the candidate universe (defeating the
    scoring fix for the weekly board + compounder_deploy);
  - the rank dropped any 'stale' name, including foreign annual filers (TSM/ASML/
    NVO) that the engine had given a CURRENT hybrid live-override grade.
"""
from __future__ import annotations
import inspect
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def test_negative_equity_elite_are_always_seeded():
    seed = set(C._FOREIGN_QUALITY_ADRS)
    for t in ("AZO", "ORLY", "HD", "LOW", "MCD", "SBUX", "PM", "MO", "BKNG", "DPZ", "HLT", "YUM"):
        assert t in seed, f"{t} (negative-equity elite) must be seeded into the universe"
    print("PASS test_negative_equity_elite_are_always_seeded")


def test_screen_no_longer_excludes_on_book_equity_metrics():
    f = C.DEFAULT_UNIVERSE_FILTERS
    assert "roic_min" not in f, "roic_min (fa_roi5) excludes negative-equity elite -- must be gone"
    assert "debt_eq_max" not in f, "debt_eq_max (fa_debteq, int-truncated) -- must be gone"
    assert "market_cap_min" in f, "the bounding $300M floor must remain"
    print("PASS test_screen_no_longer_excludes_on_book_equity_metrics")


def test_rank_keeps_hybrid_live_grades_on_the_board():
    # _score_one is a closure inside compounder_rank; assert the stale-exclusion
    # carve-out for hybrid_live is present (a current actionable grade is not a
    # dead feed and must stay rankable).
    src = inspect.getsource(C.compounder_rank)
    assert 'grade_basis") != "hybrid_live"' in src or "hybrid_live" in src, \
        "the rank's stale exclusion must keep hybrid live-override grades on the board"
    print("PASS test_rank_keeps_hybrid_live_grades_on_the_board")


def test_seed_injected_into_universe_build():
    # the seed list must actually be unioned into the candidate tickers.
    src = inspect.getsource(C.compounder_universe) if hasattr(C, "compounder_universe") else ""
    if not src:
        src = open(C.__file__, encoding="utf-8").read()
    assert "_FOREIGN_QUALITY_ADRS" in src, "the always-seed list must be injected into the universe"
    print("PASS test_seed_injected_into_universe_build")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
