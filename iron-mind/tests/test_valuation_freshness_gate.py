"""Phase 2A.44 — DCF / reverse-DCF data-age freshness gate.

Extends the 2026-06-03 MU stale-data fix to the valuation path. Both
dcf_fair_value and reverse_dcf pull their FCF series from the SAME
xbrl_capital_allocation / fmp_capital_allocation feed that produced the
MU miss. A fair value or reverse-DCF verdict built on a 33-month-old FCF
series is the identical failure class — so the same fail-closed gate now
guards both, surfacing STALE_DATA via the _error sentinel.

These tests prove (offline, no network):
  1. A stale newest FCF period blocks dcf_fair_value (STALE_DATA error).
  2. A stale newest FCF period blocks reverse_dcf (STALE_DATA error).
  3. A fresh series flows through and stamps data_as_of / stale=False.
  4. A missing as-of date fails closed (stale), never reads as fresh.

Run: python tests/test_valuation_freshness_gate.py
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_freshness as F
import iron_mind_valuation as V


def _days_ago(n):
    return (datetime.now(F.PACIFIC).date() - timedelta(days=n)).isoformat()


def _cap_rows(as_of, n=5):
    """n annual capital-allocation rows, newest-first, each a year apart,
    with a rising FCF series so CAGR is well-defined."""
    base = datetime.strptime(as_of, "%Y-%m-%d").date()
    rows = []
    for i in range(n):
        d = base.replace(year=base.year - i)
        rows.append({"date": d.isoformat(), "fcf": 1.0e10 * (n - i),
                     "diluted_shares": 1.0e9})
    return {"years": rows}


class _Patch:
    """Patch valuation's SEC/FIN data sources with offline fakes."""

    def setUp(self):
        self._orig_sec = V.SEC
        self._orig_fin = V.FIN

        # FIN must be truthy (guards check `FIN is None`) and serve price.
        class _FIN:
            @staticmethod
            def fmp_capital_allocation(t, years=5):
                return self.cap

            @staticmethod
            def fmp_historical_prices(t, days=5):
                # a dated, FRESH bar: the 2026-06-12 price-age gate fail-closes
                # any "newest" bar older than a week (the MEDP $28.14 bug)
                from datetime import date
                return {"bars": [{"date": date.today().isoformat(), "close": 100.0}]}

        class _SEC:
            @staticmethod
            def xbrl_capital_allocation(t, years=5):
                return self.cap

        V.FIN = _FIN()
        V.SEC = _SEC()

    def tearDown(self):
        V.SEC = self._orig_sec
        V.FIN = self._orig_fin


class DcfFreshnessTests(_Patch, unittest.TestCase):
    def test_stale_fcf_blocks_dcf(self):
        self.cap = _cap_rows(_days_ago(1000))   # ~33mo, like MU FY2023
        out = V.dcf_fair_value("MU")
        self.assertTrue(out.get("stale"))
        self.assertIn("STALE_DATA", out.get("_error", ""))
        self.assertNotIn("fair_value_mid", out)

    def test_fresh_fcf_flows_and_stamps(self):
        self.cap = _cap_rows(_days_ago(120))
        out = V.dcf_fair_value("MU")
        self.assertNotIn("_error", out)
        self.assertFalse(out["stale"])
        self.assertEqual(out["data_age_days"], 120)
        self.assertIn("fair_value_mid", out)

    def test_missing_date_fails_closed(self):
        self.cap = {"years": [{"fcf": 1e10, "diluted_shares": 1e9},
                              {"fcf": 9e9, "diluted_shares": 1e9}]}
        out = V.dcf_fair_value("MU")
        self.assertTrue(out.get("stale"))
        self.assertIn("STALE_DATA", out.get("_error", ""))


class ReverseDcfFreshnessTests(_Patch, unittest.TestCase):
    def test_stale_fcf_blocks_reverse_dcf(self):
        self.cap = _cap_rows(_days_ago(1000))
        out = V.reverse_dcf("MU", current_price=100.0)
        self.assertTrue(out.get("stale"))
        self.assertIn("STALE_DATA", out.get("_error", ""))
        self.assertNotIn("verdict", out)

    def test_fresh_fcf_flows_and_stamps(self):
        self.cap = _cap_rows(_days_ago(90))
        out = V.reverse_dcf("MU", current_price=100.0)
        self.assertNotIn("_error", out)
        self.assertFalse(out["stale"])
        self.assertEqual(out["data_age_days"], 90)
        self.assertIn("verdict", out)


class SharesSourceSplitTests(unittest.TestCase):
    """2026-07-02 — FCF (SEC xbrl, preferred/fresh) and shares (FMP capital-allocation)
    come from DIFFERENT feeds that can lag independently. The FCF leg was gated; the shares
    leg was not, so a fresh FCF value could divide by a stale share count (a heavy buyback
    name's count moves yearly). The shares leg is now gated too — proven here by feeding a
    FRESH FCF series and a STALE share count and asserting a fail-closed STALE_DATA verdict."""

    def setUp(self):
        self._orig_sec, self._orig_fin = V.SEC, V.FIN

    def tearDown(self):
        V.SEC, V.FIN = self._orig_sec, self._orig_fin

    def _wire(self, fcf_days, shares_days):
        fresh_fcf, stale_shares = _cap_rows(_days_ago(fcf_days)), _cap_rows(_days_ago(shares_days))

        class _SEC:
            @staticmethod
            def xbrl_capital_allocation(t, years=5):
                return fresh_fcf   # FCF leg — fresh

        class _FIN:
            @staticmethod
            def fmp_capital_allocation(t, years=5):
                return stale_shares   # shares leg — independently stale
            @staticmethod
            def fmp_historical_prices(t, days=5):
                from datetime import date
                return {"bars": [{"date": date.today().isoformat(), "close": 100.0}]}

        V.SEC, V.FIN = _SEC(), _FIN()

    def test_fresh_fcf_stale_shares_blocks_dcf(self):
        self._wire(fcf_days=120, shares_days=1000)
        out = V.dcf_fair_value("MU")
        self.assertTrue(out.get("stale"))
        self.assertIn("STALE_DATA", out.get("_error", ""))
        self.assertIn("share count", out.get("_error", ""))
        self.assertNotIn("fair_value_mid", out)

    def test_fresh_fcf_stale_shares_blocks_reverse_dcf(self):
        self._wire(fcf_days=120, shares_days=1000)
        out = V.reverse_dcf("MU", current_price=100.0)
        self.assertTrue(out.get("stale"))
        self.assertIn("share count", out.get("_error", ""))
        self.assertNotIn("verdict", out)

    def test_both_fresh_flows_through(self):
        self._wire(fcf_days=120, shares_days=120)
        out = V.dcf_fair_value("MU")
        self.assertNotIn("_error", out)
        self.assertIn("fair_value_mid", out)


if __name__ == "__main__":
    unittest.main()
