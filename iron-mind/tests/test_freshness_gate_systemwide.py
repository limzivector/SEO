"""Phase 2A.29.21 — system-wide data-age freshness chokepoint.

Generalizes the 2026-06-03 MU fix beyond the compounder fiscal path: the
SAME fail-closed staleness contract now stamps whale 13F ownership, the
FRED macro snapshot, and the finviz quote path used by price_monitor.

These tests prove four things, all offline (no network):
  1. The shared `iron_mind_freshness` primitive: boundaries + fail-closed.
  2. `whale_ownership` flags a stale newest 13F period and refuses to
     present it as current conviction.
  3. `macro_snapshot` flags a series whose newest datapoint is past its
     publication cadence (fresh FETCH, stale DATA).
  4. `price_monitor` does not fire an alert off a 429 stale-fallback quote.

Run: python -m unittest tests.test_freshness_gate_systemwide -v
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_freshness as F


def _days_ago(n):
    return (datetime.now(F.PACIFIC).date() - timedelta(days=n)).isoformat()


class PrimitiveTests(unittest.TestCase):
    def test_fresh_inside_limit(self):
        r = F.assess(_days_ago(10), 100)
        self.assertFalse(r["stale"])
        self.assertEqual(r["data_age_days"], 10)

    def test_stale_past_limit(self):
        r = F.assess(_days_ago(200), 100)
        self.assertTrue(r["stale"])
        self.assertIn("limit", r["reason"])

    def test_boundary_exact_limit_is_fresh(self):
        # age == limit is NOT stale (strictly greater trips it).
        self.assertFalse(F.assess(_days_ago(100), 100)["stale"])

    def test_boundary_one_past_limit_is_stale(self):
        self.assertTrue(F.assess(_days_ago(101), 100)["stale"])

    def test_missing_date_fails_closed(self):
        r = F.assess(None, 100)
        self.assertTrue(r["stale"])
        self.assertIsNone(r["data_age_days"])

    def test_unparseable_date_fails_closed(self):
        self.assertTrue(F.assess("FY2023", 100)["stale"])

    def test_future_date_not_stale(self):
        # Clock skew is not staleness.
        self.assertFalse(F.assess(_days_ago(-5), 100)["stale"])

    def test_assess_class_known(self):
        self.assertEqual(F.assess_class(_days_ago(0), "filing_13f")["data_age_days"], 0)

    def test_assess_class_unknown_raises(self):
        with self.assertRaises(KeyError):
            F.assess_class(_days_ago(0), "nope")


class WhaleFreshnessTests(unittest.TestCase):
    def setUp(self):
        import iron_mind_sec as sec
        self.sec = sec
        self._orig = sec._whale_fetch_13f_holdings
        # one curated filer is enough to exercise the stamp
        self._orig_filers = dict(sec._WHALE_FILERS)
        sec._WHALE_FILERS = {"Test Whale": "0001067983"}

    def tearDown(self):
        self.sec._whale_fetch_13f_holdings = self._orig
        self.sec._WHALE_FILERS = self._orig_filers

    def _patch(self, period):
        def fake(cik):
            return {"cik": cik, "filing_accession": "x", "period": period,
                    "holdings": [{"ticker": "MU", "name": "MICRON",
                                  "value_usd": 1e9, "shares": 100}]}
        self.sec._whale_fetch_13f_holdings = fake

    def test_stale_13f_is_flagged(self):
        self._patch(_days_ago(400))          # > filing_13f limit (165)
        out = self.sec.whale_ownership("MU")
        self.assertEqual(out["whale_count"], 1)
        self.assertTrue(out["stale"])
        self.assertIn("STALE 13F", out["summary"])

    def test_recent_13f_is_fresh(self):
        self._patch(_days_ago(60))
        out = self.sec.whale_ownership("MU")
        self.assertFalse(out["stale"])
        self.assertNotIn("STALE 13F", out["summary"])

    def test_no_holder_is_not_stale(self):
        # "no whale holds it" is a real result, not stale data.
        self._patch(_days_ago(400))
        out = self.sec.whale_ownership("ZZZZ")
        self.assertEqual(out["whale_count"], 0)
        self.assertFalse(out["stale"])


class MacroFreshnessTests(unittest.TestCase):
    def setUp(self):
        import iron_mind_fred as fred
        self.fred = fred
        self._orig_key = fred.FRED_API_KEY
        self._orig_series = fred.fred_series
        fred.FRED_API_KEY = "TEST"

    def tearDown(self):
        self.fred.FRED_API_KEY = self._orig_key
        self.fred.fred_series = self._orig_series

    def test_stale_monthly_series_flagged(self):
        # CPI (monthly, limit 75d) handed back a 200-day-old level despite
        # a fresh fetch -> must be flagged stale; daily series stay fresh.
        def fake(series_id, count=24):
            monthly = {"CPIAUCSL", "CPILFESL", "UNRATE"}
            date = _days_ago(200) if series_id in monthly else _days_ago(1)
            obs = [{"date": date, "value": 100.0 + i} for i in range(count)]
            return {"series_id": series_id, "observations": obs,
                    "latest_value": obs[0]["value"], "latest_date": date}
        self.fred.fred_series = fake
        snap = self.fred.macro_snapshot()
        stale_names = {s["series"] for s in snap["stale_series"]}
        self.assertIn("cpi_yoy", stale_names)
        self.assertIn("unemployment", stale_names)
        self.assertNotIn("fed_funds", stale_names)
        self.assertTrue(snap["cpi_yoy_stale"])
        self.assertFalse(snap["fed_funds_stale"])
        self.assertTrue(any("STALE MACRO DATA" in f for f in snap["regime_flags"]))

    def test_all_fresh_no_stale_flag(self):
        def fake(series_id, count=24):
            date = _days_ago(1)
            obs = [{"date": date, "value": 100.0 + i} for i in range(count)]
            return {"series_id": series_id, "observations": obs,
                    "latest_value": obs[0]["value"], "latest_date": date}
        self.fred.fred_series = fake
        snap = self.fred.macro_snapshot()
        self.assertEqual(snap["stale_series"], [])
        self.assertFalse(any("STALE MACRO DATA" in f for f in snap["regime_flags"]))


class PriceMonitorStaleQuoteTests(unittest.TestCase):
    def setUp(self):
        import iron_mind_price_monitor as pm
        import iron_mind_quote_cache_31 as qc
        self.pm, self.qc = pm, qc
        self._orig = {
            "_FIN": pm._FIN, "_tg": pm._tg, "_load": pm._load_positions,
            "fetch": qc.fetch_quote_cached,
        }
        pm._FIN = object()        # truthy: passes the "finance wired" guard
        pm._tg = None             # never actually send
        pm._load_positions = lambda: [
            {"ticker": "NVDA", "shares": 10, "market_value": 1000,
             "conviction": "high", "account": "brokerage"}]

    def tearDown(self):
        self.pm._FIN = self._orig["_FIN"]
        self.pm._tg = self._orig["_tg"]
        self.pm._load_positions = self._orig["_load"]
        self.qc.fetch_quote_cached = self._orig["fetch"]

    def test_stale_quote_does_not_alert(self):
        # A stale-fallback quote with a huge move would alert if unguarded.
        self.qc.fetch_quote_cached = lambda t, max_age_sec=300: {
            "Price": "100.00", "Change": "25.00%", "stale": True,
            "_stale_reason": "finviz 429"}
        res = self.pm._scan_positions()
        self.assertEqual(res["alerted"], 0)
        self.assertTrue(any("stale" in e.lower() for e in res["errors"]))

    def test_fresh_quote_alerts(self):
        # Control: same move, not stale -> alert fires (guard is specific).
        self.qc.fetch_quote_cached = lambda t, max_age_sec=300: {
            "Price": "100.00", "Change": "25.00%"}
        res = self.pm._scan_positions()
        self.assertEqual(res["alerted"], 1)


if __name__ == "__main__":
    unittest.main()
