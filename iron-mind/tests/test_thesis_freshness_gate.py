"""Phase 2A.44 — thesis-review data-age freshness gate.

thesis_review() pulls compounder_score() and flags moat erosion off the
sub-scores (ROIC, revenue growth, FCF trend, composite). compounder_score()
now stamps `stale` when its newest fiscal year is past the data-age limit.
Without a gate here, a stale score (e.g. MU graded on FY2023 trough numbers)
would trip "CRITICAL composite < 50" + "ROIC degraded" and route to
state=thesis_break_imminent — the exact 2026-06-03 MU failure class in the
thesis surface. These tests prove the gate short-circuits to state=stale_data
and that thesis_weekly_review surfaces (never silently drops) stale holdings.

Run: python tests/test_thesis_freshness_gate.py
"""
from __future__ import annotations

import os
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_thesis as T


class _FakeCompounder:
    """Stand-in for iron_mind_compounder with a scripted score result."""

    def __init__(self, score):
        self._score = score

    def compounder_score(self, ticker):
        return dict(self._score)


# A stale score that, ungated, would scream thesis-break: trough composite
# and a collapsed ROIC sub-score — exactly MU-on-FY2023.
_STALE_SCORE = {
    "ticker": "MU", "composite": 19.0, "grade": "F",
    "scores": {"roic": {"score": 5.0}, "revenue_growth": {"score": 0.0}},
    "stale": True, "data_as_of": "2023-08-31", "data_age_days": 1007,
}
_FRESH_SCORE = {
    "ticker": "MU", "composite": 78.0, "grade": "B+",
    "scores": {"roic": {"score": 80.0}, "revenue_growth": {"score": 70.0}},
    "stale": False, "data_as_of": "2025-08-28", "data_age_days": 120,
}


class _Patch:
    def setUp(self):
        self._orig_comp = T.COMPOUNDER
        self._orig_load = T._load_holding
        T._load_holding = lambda ticker: {
            "ticker": ticker, "entry_date": "2024-01-01",
            "entry_thesis": "memory super-cycle", "kill_triggers": [],
            "shares": 10, "cost_basis": 50.0,
        }

    def tearDown(self):
        T.COMPOUNDER = self._orig_comp
        T._load_holding = self._orig_load


class ThesisReviewFreshnessTests(_Patch, unittest.TestCase):
    def test_stale_score_short_circuits_to_stale_state(self):
        T.COMPOUNDER = _FakeCompounder(_STALE_SCORE)
        out = T.thesis_review("MU")
        self.assertTrue(out.get("ok"))
        self.assertEqual(out["state"], "stale_data")
        self.assertTrue(out["stale"])
        self.assertEqual(out["data_as_of"], "2023-08-31")
        # Must NOT manufacture a thesis-break off the stale trough numbers.
        self.assertNotEqual(out["state"], "thesis_break_imminent")
        self.assertFalse(any("ROIC degraded" in f for f in out["flags"]))
        self.assertTrue(any("STALE" in f for f in out["flags"]))

    def test_fresh_score_reviews_normally(self):
        T.COMPOUNDER = _FakeCompounder(_FRESH_SCORE)
        out = T.thesis_review("MU")
        self.assertTrue(out.get("ok"))
        self.assertEqual(out["state"], "intact")
        self.assertNotIn("stale", [out.get("state")])


class ThesisWeeklyStaleSurfacingTests(_Patch, unittest.TestCase):
    def test_weekly_digest_surfaces_stale_not_silent(self):
        T.COMPOUNDER = _FakeCompounder(_STALE_SCORE)
        # thesis_status() drives the weekly review across registered holdings;
        # point it at one holding so the digest has a stale row to surface.
        orig_list = T.list_holdings
        orig_status = T.thesis_status
        T.list_holdings = lambda include_removed=False: [
            {"ticker": "MU", "shares": 10, "cost_basis": 50.0}]
        T.thesis_status = lambda ticker=None: {
            "ok": True, "reviews": [T.thesis_review("MU")]}
        try:
            out = T.thesis_weekly_review()
        finally:
            T.list_holdings = orig_list
            T.thesis_status = orig_status
        self.assertTrue(out.get("ok"))
        self.assertEqual(out.get("stale_count"), 1)
        self.assertEqual(out.get("critical_count"), 0)
        self.assertIn("STALE", out["digest"])
        self.assertIn("MU", out["digest"])


if __name__ == "__main__":
    unittest.main()
