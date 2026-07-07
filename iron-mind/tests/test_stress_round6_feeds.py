"""2026-06-12 stress round 6 -- price-feed ordering, valuation freshness gate,
prewarm loop, self-fix doctrine.

Found LIVE in production (the 6/12 transcript Alex pasted):
  - finviz_historical_prices compared MM/DD/YYYY dates LEXICOGRAPHICALLY to
    guess series orientation: "08/17/2016" > "06/12/2026" on month digits,
    so any ticker whose first-bar month outranked the current month got its
    series reversed and trimmed at the WRONG END -- MEDP's "current" price
    came back $28.14 from its 2016 IPO week (real: $469). Every DCF verdict
    downstream was garbage. Dates are now parsed to ISO and sorted
    explicitly newest-first; the valuation consumer fail-closes on any
    "newest" bar older than a week.
  - the board prewarm ran ONE 2400s pass and left ~230/265 names uncached
    every day; now loops until coverage or a rate-limit wall.
Pure functions, no network.
"""
from __future__ import annotations
import os
import sys
from datetime import date

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as FIN
import iron_mind_telegram as TG
import iron_mind_valuation as VAL


# ──────────────────────────────────────────────────────────────────────────────
# 1. Bar ordering: explicit sort, ISO dates, both raw formats, any input order
# ──────────────────────────────────────────────────────────────────────────────
def _fake_csv_response(monkeypatch, csv_text):
    class _R:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return csv_text.encode()
    monkeypatch.setattr(FIN.urllib.request, "urlopen", lambda req, timeout=20: _R())
    monkeypatch.setattr(FIN, "FINVIZ_AUTH_TOKEN", "test-token")


def test_medp_class_bug_oldest_first_csv_cross_month(monkeypatch):
    # oldest-first CSV spanning Aug-2016 -> Jun-2026: the EXACT shape that
    # used to return IPO-week bars as current
    csv = ("Date,Open,High,Low,Close,Volume\n"
           "08/17/2016,29.4,29.8,28.1,28.14,500000\n"
           "08/18/2016,28.2,29.0,28.0,28.90,400000\n"
           "06/11/2026,470.0,475.0,465.0,469.38,300000\n"
           "06/12/2026,476.9,479.3,466.4,467.34,297000\n")
    r = FIN.finviz_historical_prices("MEDP", days=2, period="d")
    assert "_error" not in r, r
    bars = r["bars"]
    assert bars[0]["date"] == "2026-06-12" and bars[0]["close"] == 467.34, \
        f"newest bar must be the 2026 close, got {bars[0]}"
    assert all(b["date"].startswith("2026") for b in bars), \
        "IPO-week 2016 bars must never be served as current"


def test_newest_first_csv_also_correct(monkeypatch):
    csv = ("Date,Open,High,Low,Close,Volume\n"
           "06/12/2026,476.9,479.3,466.4,467.34,297000\n"
           "06/11/2026,470.0,475.0,465.0,469.38,300000\n"
           "01/05/2020,100.0,101.0,99.0,100.50,200000\n")
    r = FIN.finviz_historical_prices("XYZ", days=2, period="d")
    assert r["bars"][0]["date"] == "2026-06-12"
    assert len(r["bars"]) == 2


def test_dates_normalized_to_iso(monkeypatch):
    csv = ("Date,Open,High,Low,Close,Volume\n"
           "06/12/2026,1,1,1,1.0,100\n")
    r = FIN.finviz_historical_prices("XYZ", days=5, period="d")
    assert r["bars"][0]["date"] == "2026-06-12", \
        "the documented YYYY-MM-DD contract must be real"


# inject the fixture into both ordering tests
def pytest_collection_modifyitems(items):
    pass


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _wire_csv(request, monkeypatch):
    csvs = {
        "test_medp_class_bug_oldest_first_csv_cross_month":
            ("Date,Open,High,Low,Close,Volume\n"
             "08/17/2016,29.4,29.8,28.1,28.14,500000\n"
             "08/18/2016,28.2,29.0,28.0,28.90,400000\n"
             "06/11/2026,470.0,475.0,465.0,469.38,300000\n"
             "06/12/2026,476.9,479.3,466.4,467.34,297000\n"),
        "test_newest_first_csv_also_correct":
            ("Date,Open,High,Low,Close,Volume\n"
             "06/12/2026,476.9,479.3,466.4,467.34,297000\n"
             "06/11/2026,470.0,475.0,465.0,469.38,300000\n"
             "01/05/2020,100.0,101.0,99.0,100.50,200000\n"),
        "test_dates_normalized_to_iso":
            ("Date,Open,High,Low,Close,Volume\n"
             "06/12/2026,1,1,1,1.0,100\n"),
    }
    if request.node.name in csvs:
        _fake_csv_response(monkeypatch, csvs[request.node.name])
    yield


# ──────────────────────────────────────────────────────────────────────────────
# 2. Valuation price gate: an ancient "newest" bar reads as NO price
# ──────────────────────────────────────────────────────────────────────────────
def test_stale_newest_bar_fail_closes(monkeypatch):
    monkeypatch.setattr(VAL.FIN, "fmp_historical_prices", lambda t, days=5: {
        "ticker": t, "bars": [{"date": "2016-08-17", "close": 28.14}]})
    assert VAL._get_current_price("MEDP") is None, \
        "a ten-year-old close must read MISSING, never 'current'"


def test_fresh_bar_passes(monkeypatch):
    today = date.today().isoformat()
    monkeypatch.setattr(VAL.FIN, "fmp_historical_prices", lambda t, days=5: {
        "ticker": t, "bars": [{"date": today, "close": 467.34}]})
    assert VAL._get_current_price("MEDP") == 467.34


# ──────────────────────────────────────────────────────────────────────────────
# 3. Doctrine: self-fix protocol + prewarm loop present
# ──────────────────────────────────────────────────────────────────────────────
def test_self_fix_protocol_in_chat_brain():
    # upgraded to full self-deploy autonomy (operator-approved 2026-06-12):
    # plumbing auto-deploys, safety core stays two-key
    s = TG.IM_SYSTEM
    assert "SELF-FIX REQUESTS" in s
    assert "dispatch self_fix" in s
    assert "SELF-DEPLOY AUTONOMY" in s
    assert "AUTO-DEPLOYS" in s and "trading-safety core" in s


def test_prewarm_loops_until_warm():
    import io
    src = io.open(os.path.join(BASE_DIR, "iron_mind_tasks.py"), encoding="utf-8").read()
    assert "LOOP-UNTIL-WARM" in src, "prewarm must multi-pass, not one-shot"
    assert "scored_count" in src, "prewarm must log the real coverage number"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
