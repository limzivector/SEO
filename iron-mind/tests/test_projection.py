"""2026-06-13 -- deterministic projection math.

Born from a real failure: the wealth brain wrote "$5M in ~15 years at 12-15%"
while its own table said 12% takes 17.4 years, and the oracle's correction was
ALSO wrong (dropped the $36k/yr contributions -> said 19-20 years). Three LLM
numbers, three answers, only arithmetic was right. These pins lock the
arithmetic so the brain quotes it instead of guessing.

Ground truth (start 434k, +36k/yr, goal 5M), verified independently:
  12% -> 17.4yr ; 15% -> 14.7yr ; 18% -> 12.7yr ; 22% -> 10.8yr
  20yr FV: 12% -> 6.8M ; 15% -> 10.8M ; 22% -> 31.7M
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_projection as P


def test_future_value_with_contributions():
    # the exact case the brain mis-stated
    fv15 = P.future_value(434000, 36000, 12, 15)
    assert abs(fv15 - 3_717_000) < 5000, f"12%/15yr should be ~$3.72M, got {fv15:,.0f}"
    fv20 = P.future_value(434000, 36000, 12, 20)
    assert abs(fv20 - 6_800_000) < 50_000, f"12%/20yr ~$6.8M, got {fv20:,.0f}"
    fv20_22 = P.future_value(434000, 36000, 22, 20)
    assert abs(fv20_22 - 31_700_000) < 300_000, f"22%/20yr ~$31.7M, got {fv20_22:,.0f}"


def test_future_value_zero_rate():
    assert P.future_value(100000, 10000, 0, 5) == 150000   # pure additions


def test_years_to_goal_matches_ground_truth():
    cases = {12: 17.4, 15: 14.7, 18: 12.7, 22: 10.8}
    for rate, expect in cases.items():
        got = P.years_to_goal(434000, 36000, 5_000_000, rate)
        assert abs(got - expect) < 0.3, f"{rate}%: expected ~{expect}yr, got {got}"


def test_years_to_goal_edges():
    assert P.years_to_goal(5_000_000, 0, 5_000_000, 10) == 0.0   # already there
    assert P.years_to_goal(1000, 0, 1e12, 1, max_years=50) is None  # unreachable


def test_required_rate_inverts_cleanly():
    # $5M in 11 years from 434k + 36k/yr needs ~22%
    r = P.required_rate(434000, 36000, 5_000_000, 11)
    assert r is not None and abs(r - 22) < 1.5, f"~22% expected, got {r}"


def test_goal_table_shape_and_truth():
    t = P.goal_table(434000, 5_000_000, 36000)
    assert t["ok"] and t["rows"]
    row12 = next(r for r in t["rows"] if r["rate_pct"] == 12)
    assert abs(row12["years_to_goal"] - 17.4) < 0.3
    assert abs(row12["fv_by_horizon"][20] - 6_800_000) < 50_000


def test_no_contribution_is_the_oracles_wrong_number():
    # documents WHY the oracle was wrong: no-contribution 12% takes ~21.6yr,
    # not the ~17.4yr the real (with-contribution) case gives.
    no_contrib = P.years_to_goal(434000, 0, 5_000_000, 12)
    with_contrib = P.years_to_goal(434000, 36000, 5_000_000, 12)
    assert abs(no_contrib - 21.6) < 0.4
    assert with_contrib < no_contrib - 3, "contributions materially shorten the timeline"


def test_tools_registered_and_in_wealth_set():
    import iron_mind_telegram as TG
    for t in ("project_growth", "goal_table"):
        assert t in TG.WEALTH_TOOL_NAMES, f"{t} must be in the wealth toolset"
        assert t in TG.SCHEMA_IDX, f"{t} must have a registered schema"
    assert "NEVER DO COMPOUNDING MATH IN YOUR HEAD" in TG.IM_SYSTEM, \
        "doctrine must forbid prose compounding math and point to the engine"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
