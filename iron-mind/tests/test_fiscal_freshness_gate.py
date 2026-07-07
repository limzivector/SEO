"""Phase 2A.44 — fiscal freshness gate.

Proves the durable fix for the 2026-06-03 MU incident: a compounder
grade computed on a stale capital-allocation snapshot can never again be
emitted as "current." The newest fiscal end-date is read directly and,
past the freshness limit, the result is flagged STALE so no downstream
verdict acts on it.

No network: SEC/FIN module globals are monkeypatched with fakes.
Run: python -m unittest tests.test_fiscal_freshness_gate -v
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as comp


def _years(latest_date, n=5):
    """n annual rows, latest-first, each a calendar year apart. Minimal
    fields — the freshness gate only reads `date`, and the scorers degrade
    to INSUFFICIENT rather than crash on sparse rows."""
    base = datetime.strptime(latest_date, "%Y-%m-%d").date()
    rows = []
    for i in range(n):
        d = base.replace(year=base.year - i)
        rows.append({"fiscal_year": d.year, "date": d.isoformat(),
                     "roic": 20.0, "fcf": 1.0, "revenue": 10.0,
                     "gross_margin_pct": 50.0})
    return rows


class FreshnessHelperTests(unittest.TestCase):
    def test_old_data_is_stale(self):
        r = comp._fiscal_freshness(_years("2023-08-31"))
        self.assertTrue(r["stale"])
        self.assertEqual(r["data_as_of"], "2023-08-31")
        self.assertGreater(r["data_age_days"], comp.STALE_FISCAL_DAYS)

    def test_recent_data_is_fresh(self):
        recent = (datetime.now(comp.PACIFIC).date()
                  - timedelta(days=100)).isoformat()
        r = comp._fiscal_freshness(_years(recent))
        self.assertFalse(r["stale"])
        self.assertLess(r["data_age_days"], comp.STALE_FISCAL_DAYS)

    def test_boundary_just_inside_limit_is_fresh(self):
        edge = (datetime.now(comp.PACIFIC).date()
                - timedelta(days=comp.STALE_FISCAL_DAYS - 1)).isoformat()
        self.assertFalse(comp._fiscal_freshness(_years(edge))["stale"])

    def test_boundary_just_past_limit_is_stale(self):
        edge = (datetime.now(comp.PACIFIC).date()
                - timedelta(days=comp.STALE_FISCAL_DAYS + 1)).isoformat()
        self.assertTrue(comp._fiscal_freshness(_years(edge))["stale"])

    def test_missing_date_fails_closed(self):
        # Silence must never read as fresh.
        self.assertTrue(comp._fiscal_freshness([{"fiscal_year": 2023}])["stale"])
        self.assertTrue(comp._fiscal_freshness([])["stale"])

    def test_unparseable_date_fails_closed(self):
        self.assertTrue(comp._fiscal_freshness([{"date": "FY2023"}])["stale"])


class _FakeSEC:
    """Returns a capital_allocation feed whose newest year is `latest`."""
    def __init__(self, latest):
        self._latest = latest

    def xbrl_capital_allocation(self, ticker, years=5):
        return {"years": _years(self._latest), "totals": {},
                "_source": "sec_xbrl", "insights": []}


class _FakeFIN:
    """Minimal finance surface so compounder_score runs offline."""
    def finviz_quote(self, ticker):
        return {"_error": "stubbed"}

    def _parse_finviz_pct(self, raw):
        return None

    def fmp_key_metrics_ttm(self, ticker):
        return {}

    def fmp_capital_allocation(self, ticker, years=5):
        return {"_error": "should not be reached when SEC succeeds"}


class CompounderScoreStaleStampTests(unittest.TestCase):
    def setUp(self):
        self._orig_sec, self._orig_fin = comp.SEC, comp.FIN
        # 2026-06-09: isolate the per-(ticker,day) score cache. A LIVE board
        # scan earlier the same day caches a clean MU/MSFT grade on disk, and a
        # cache hit short-circuits the fake feeds entirely -- the fake-stale
        # test then reads production's fresh grade (same isolation-leak class
        # as the step31 _finviz_cache bug).
        self._orig_get, self._orig_put = comp._score_cache_get, comp._score_cache_put
        comp._score_cache_get = lambda *a, **k: None
        comp._score_cache_put = lambda *a, **k: None

    def tearDown(self):
        comp.SEC, comp.FIN = self._orig_sec, self._orig_fin
        comp._score_cache_get, comp._score_cache_put = self._orig_get, self._orig_put

    def test_stale_feed_stamps_stale_true(self):
        comp.SEC, comp.FIN = _FakeSEC("2023-08-31"), _FakeFIN()
        out = comp.compounder_score("MU")
        self.assertNotIn("_error", out)
        self.assertTrue(out["stale"])
        self.assertEqual(out["data_as_of"], "2023-08-31")
        self.assertTrue((out.get("integrity") or {}).get("stale_data"))

    def test_fresh_feed_stamps_stale_false(self):
        recent = (datetime.now(comp.PACIFIC).date()
                  - timedelta(days=120)).isoformat()
        comp.SEC, comp.FIN = _FakeSEC(recent), _FakeFIN()
        out = comp.compounder_score("MSFT")
        self.assertNotIn("_error", out)
        self.assertFalse(out["stale"])


if __name__ == "__main__":
    unittest.main()
