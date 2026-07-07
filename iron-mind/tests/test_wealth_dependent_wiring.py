"""Ordering-regression guard (2026-07-01). iron_mind_wealth imports ~450 lines AFTER
the Position Sizer / Portfolio Construction / Portfolio Stress blocks configure, so
those three were handed wealth_module=None and returned 'not configured' live (the
marginal-dollar plan + tail-stress were dead in production). A rewire block re-wires
them once WEALTH exists. This test fails if that wiring regresses -- the three
wealth-dependent engines must have a live wealth module after a full v6 import.
"""
from __future__ import annotations
import os, sys
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def test_wealth_dependent_engines_are_wired_after_import():
    import iron_mind_v6  # noqa: F401  (full boot wiring runs on import)
    import iron_mind_position_sizer as SIZER
    import iron_mind_portfolio_construction as PC
    import iron_mind_stress as STRESS
    assert SIZER.WEALTH is not None, "Position Sizer lost its wealth module (ordering regression)"
    assert PC.WEALTH is not None, "Portfolio Construction lost its wealth module (ordering regression)"
    assert STRESS.WEALTH is not None, "Portfolio Stress lost its wealth module (ordering regression)"
    # and they must still hold their compounder/concentration wiring (rewire is wealth-only)
    assert PC.COMPOUNDER is not None and STRESS.COMPOUNDER is not None, \
        "the wealth-only rewire must not have wiped the compounder wiring"
