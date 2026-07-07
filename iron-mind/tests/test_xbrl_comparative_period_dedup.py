"""Root-cause regression for the 2026-06-03 MU stale-data incident.

`_xbrl_annual_series` must key its time series by the period END date, NOT
by the filing's `fy` cover-page tag. In SEC companyfacts every annual 10-K
restates 2 prior comparative years, and ALL THREE periods carry the SAME
`fy` (the report's fiscal year). The old code keyed by `fy`, collided the
three periods into one slot, and — because the oldest comparative sorts
first in the units array and ties on `filed` — kept the OLDEST value. For
MU that surfaced FY2023 as the "newest" fiscal year while the real FY2024
and FY2025 figures vanished, producing a grade on 33-month-old data.

This replays the exact MU revenue shape (no network) and proves:
  • every distinct period END is preserved (no silent year loss),
  • the newest period wins (FY2025, not the FY2023 comparative),
  • on a true END-date collision the latest `filed` (restatement) wins.

Run: python -m unittest tests.test_xbrl_comparative_period_dedup -v
"""
from __future__ import annotations

import os
import sys
import unittest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_sec as S


def _entry(fy, end, filed, val):
    """One companyfacts unit row, annual 10-K context."""
    return {"fp": "FY", "form": "10-K", "fy": fy,
            "end": end, "filed": filed, "val": val}


# The literal MU revenue rows as filed: each 10-K restates two prior years,
# so end=2023-08-31 appears under fy 2023, 2024 AND 2025; end=2024-08-29
# under fy 2024 and 2025. The comparative rows sort first in the array.
_MU_REVENUE_UNITS = [
    _entry(2023, "2023-08-31", "2023-10-06", 1.554e10),
    _entry(2024, "2023-08-31", "2024-10-04", 1.554e10),  # comparative
    _entry(2025, "2023-08-31", "2025-10-03", 1.554e10),  # comparative
    _entry(2024, "2024-08-29", "2024-10-04", 2.511e10),
    _entry(2025, "2024-08-29", "2025-10-03", 2.511e10),  # comparative
    _entry(2025, "2025-08-28", "2025-10-03", 3.738e10),
]


def _facts(units):
    return {"facts": {"us-gaap": {
        "RevenueFromContractWithCustomerExcludingAssessedTax": {
            "units": {"USD": units}}}}}


class ComparativePeriodDedupTests(unittest.TestCase):
    def test_newest_period_wins_not_oldest_comparative(self):
        series = S._xbrl_annual_series(
            _facts(_MU_REVENUE_UNITS),
            ("RevenueFromContractWithCustomerExcludingAssessedTax",))
        # Sorted ascending by end-date; newest is last.
        self.assertEqual(series[-1][0], "2025-08-28")
        self.assertAlmostEqual(series[-1][1], 3.738e10, delta=1e6)

    def test_all_distinct_periods_preserved(self):
        series = S._xbrl_annual_series(
            _facts(_MU_REVENUE_UNITS),
            ("RevenueFromContractWithCustomerExcludingAssessedTax",))
        ends = [e for e, _ in series]
        self.assertEqual(ends, ["2023-08-31", "2024-08-29", "2025-08-28"])
        # The FY2024 slot must hold the REAL FY2024 value, not the
        # FY2023 comparative that the old fy-keyed code leaked in.
        by_end = dict(series)
        self.assertAlmostEqual(by_end["2024-08-29"], 2.511e10, delta=1e6)

    def test_end_date_collision_keeps_latest_filed(self):
        # Same period END filed twice (original + restatement) — newest
        # filing's value must win.
        units = [
            _entry(2024, "2024-08-29", "2024-10-04", 2.500e10),  # original
            _entry(2025, "2024-08-29", "2025-10-03", 2.511e10),  # restated
        ]
        series = S._xbrl_annual_series(
            _facts(units),
            ("RevenueFromContractWithCustomerExcludingAssessedTax",))
        self.assertEqual(len(series), 1)
        self.assertAlmostEqual(series[0][1], 2.511e10, delta=1e6)


if __name__ == "__main__":
    unittest.main()
