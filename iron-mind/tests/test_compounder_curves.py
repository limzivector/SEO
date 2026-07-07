"""2026-06-16 calibration red-team: two metric->score curve flaws (real money).

A live MSFT grade (full 8/8 coverage, composite 70.1 / B) surfaced two genuinely
mis-calibrated bands (NOT mere harshness — those were left intentionally strict):

- cash_conversion had a 30-POINT CLIFF at 85% FCF/NI: 84.9% -> 50 but 85.0% -> 80,
  so genuinely-good 82% conversion scored the same "mediocre" 50 as a borderline
  70%. SBC + growth working-capital legitimately depress FCF/NI; 82% is good
  quality-of-earnings. Smoothed: 82% -> 70, 100 reserved for >100% gushers,
  <50% still floored.
- reinvestment had a single 25-point step across the entire 10-15% range on the
  HEAVIEST-weighted dim (0.30), crushing durable low-double-digit compounders.
  Split at 12%: 13.8% -> 70 (was 60), sub-12% nudged down. No scale normalization
  (reinvestment RUNWAY is the deliberate edge).

These pin the bands AND the absence of the cliff (the actual bug).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def _cash_conv(avg_pct):
    # one positive year whose FCF/NI == avg_pct
    rows = [{"fcf": avg_pct, "net_income": 100.0}]
    return C._score_cash_conversion(rows)


def _reinvest(cagr_pct):
    # build a 2-point revenue series (newest-first) with the target 1y CAGR so the
    # accel bonus (needs 5y) never fires and we isolate the base band.
    rev_new = 100.0 * (1.0 + cagr_pct / 100.0)
    return C._score_reinvestment([{"revenue": rev_new}, {"revenue": 100.0}])


def test_cash_conversion_no_85pct_cliff():
    # the bug: a hair under 85 must not crater 30 points below a hair over.
    just_under = _cash_conv(84.9)["score"]
    just_over = _cash_conv(85.1)["score"]
    assert abs(just_over - just_under) <= 20, (just_under, just_over)


def test_cash_conversion_82pct_is_good_not_mediocre():
    assert _cash_conv(82.0)["score"] == 70.0


def test_cash_conversion_endpoints():
    assert _cash_conv(101.0)["score"] == 100.0   # true cash gusher
    assert _cash_conv(40.0)["score"] == 0.0      # GAAP-fantasy floor


def test_reinvestment_low_double_digit_band_split():
    # points kept off exact band edges (float CAGR reconstruction lands ~e-14 off).
    assert _reinvest(13.8)["score"] >= 70.0   # was 60 (pre-split)
    assert _reinvest(11.0)["score"] == 55.0   # sub-12 nudged down
    assert _reinvest(16.0)["score"] >= 85.0   # 15%+ unchanged elite
    assert _reinvest(26.0)["score"] == 100.0  # >25 still top


def test_reinvestment_monotonic_across_bands():
    pts = [_reinvest(c)["score"] for c in (-1, 2, 7, 10.5, 13, 16, 20, 26)]
    assert pts == sorted(pts), pts


# ── per-share compounding: buybacks count, dilution penalizes (2026-06-16) ──
def _series(rev_pairs):
    # rev_pairs newest-first: list of (revenue, diluted_shares)
    return C._score_reinvestment([{"revenue": r, "diluted_shares": s} for r, s in rev_pairs])


def test_buyback_engine_credited_azo():
    # AZO: revenue +6.7%/yr but shares 24.1M->17.2M (~7%/yr buyback) -> ~14% per-share.
    r = _series([(18.9e9, 17.245e6), (18.5e9, 17.803e6), (17.5e9, 19.103e6),
                 (16.3e9, 20.733e6), (14.6e9, 22.799e6), (12.6e9, 24.093e6)])
    assert r["score"] >= 70.0, r        # was 30 (revenue-only) -> now sees the buyback engine
    assert "buyback" in r["evidence"]


def test_dilution_penalized():
    # 20%/yr revenue growth but 10%/yr share issuance -> ~9% per-share, NOT 100.
    dl = [(100 * (1.2 ** i), 10 * (1.1 ** i)) for i in range(5, -1, -1)]
    r = _series(dl)
    assert r["score"] <= 30.0 and "DILUTION" in r["evidence"], r


def test_falls_back_to_revenue_cagr_without_shares():
    r = C._score_reinvestment([{"revenue": 18.9e9}, {"revenue": 12.6e9}])
    assert "revenue CAGR" in r["evidence"] and "buyback" not in r["evidence"]


def test_stock_split_does_not_read_as_dilution():
    # NVDA 10:1 split: as-reported shares jump ~10x in one year. Must NOT crush the
    # score as "dilution" -- ignore the share artifact, use revenue CAGR (68%/yr).
    nvda = [(130e9, 24.6e9), (60e9, 24.9e9), (27e9, 2.5e9), (26.9e9, 2.5e9), (16.7e9, 2.5e9)]
    r = _series(nvda)
    assert r["score"] == 100.0, r
    assert "DILUTION" not in r["evidence"] and "revenue CAGR" in r["evidence"]
    assert "split" in r["evidence"].lower()


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
