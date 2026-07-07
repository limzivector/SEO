"""2026-06-16 compounder scoring-math red-team.

The core math bug: ROIC = NetIncome / (Assets - Liabilities) = book equity. For
buyback-heavy elite compounders (AZO, MCD, HD, SBUX, PM, ABBV, BKNG) book equity
goes NEGATIVE, so book-ROIC is UNDEFINED -- but the engine fabricated it as 0%,
tanking the mandatory 0.22-weight ROIC dimension (a true A+ graded ~C/D) AND
feeding fake decline into VETO_THESIS_BREAK. Same `or 0` idiom leaked into
pricing-power (faked a moat collapse) and the veto.

Fix: undefined ROIC -> None (skipped + re-normalized), not 0; scorers/veto use
present-only real values; the veto needs a FULL real window before it can fire.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def test_roic_none_years_skipped_not_fabricated_zero():
    yrs = [{"roic": None}, {"roic": 30.0}, {"roic": None}, {"roic": 28.0}, {"roic": None}]
    r = C._score_roic(yrs)
    assert not r.get("insufficient_data"), "two real ROIC years are enough to score"
    assert abs(r["value"] - 29.0) < 0.01, "must average the PRESENT years, not fabricated 0s"
    assert r["score"] >= 80, "29% ROIC is elite, not a fabricated-0 failure"
    print("PASS test_roic_none_years_skipped_not_fabricated_zero")


def test_all_undefined_roic_is_insufficient_not_zero():
    r = C._score_roic([{"roic": None}] * 5)
    assert r.get("insufficient_data") is True, "all-undefined ROIC -> insufficient (composite re-normalizes)"
    print("PASS test_all_undefined_roic_is_insufficient_not_zero")


def _yrs(roics, gms):
    return [{"roic": r, "gross_margin_pct": g, "revenue": 1000.0 + i}
            for i, (r, g) in enumerate(zip(roics, gms))]


def test_no_false_thesis_break_veto_on_negative_equity_name():
    # negative-equity compounder: some years' ROIC undefined (None), GM strong+flat.
    yrs = _yrs([None, 45.0, None, 50.0, None], [71, 70, 71, 70, 71])
    flags = C._compute_veto_flags({}, yrs, None, None)
    assert "VETO_THESIS_BREAK" not in flags, "incomplete ROIC must never fire the structural-break veto"
    print("PASS test_no_false_thesis_break_veto_on_negative_equity_name")


def test_real_thesis_break_still_fires():
    # genuine collapse: 5 consecutive declining ROIC years AND >10pp GM decline.
    yrs = _yrs([40, 35, 30, 25, 20], [60, 55, 52, 50, 45])   # newest-first: 40 latest? build oldest->latest
    # years[0] is newest; make newest the WORST so reversed() = declining oldest->latest
    yrs = _yrs([20, 25, 30, 35, 40], [45, 50, 52, 55, 60])
    flags = C._compute_veto_flags({}, yrs, None, None)
    assert "VETO_THESIS_BREAK" in flags, "a real 5y ROIC decline + GM collapse must still veto"
    print("PASS test_real_thesis_break_still_fires")


def test_pricing_power_skips_fabricated_zero_gm_year():
    # a single sanity-failed 0 GM year (newest) must NOT read as a moat collapse.
    yrs = _yrs([30, 30, 30, 30, 30], [71, 70, 71, 70, 0])
    capped = C._score_pricing_power(yrs, None)["score"]
    assert capped > 30, "one unusable (0) GM year must NOT trigger the moat-collapse cap (30)"
    # with the live current GM present, the flat 70%+ history scores strongly.
    r = C._score_pricing_power(yrs, {"Gross Margin": "71%"})
    assert r["score"] >= 60, "a 70%-GM monopoly with one unusable year is not a collapsed moat"
    print("PASS test_pricing_power_skips_fabricated_zero_gm_year")


# ---- M4: management must not fabricate a pass on absent sub-metric data ----
_YRS5 = [{"revenue": v} for v in (1500, 1400, 1300, 1200, 1100)]


def test_management_excludes_absent_submetrics_not_fabricates_pass():
    # only insider data is real; M&A (no FCF base) + shareholder-return absent.
    r = C._score_management(_YRS5, {"total_m_and_a_5y": 50}, {"Insider Ownership": "12%"})
    assert not r.get("insufficient_data")
    assert "N/A" in r["evidence"], "absent sub-metrics shown as N/A, not a fabricated number"
    assert r["value"]["m_a_pct"] is None and r["value"]["shareholder_return_pct"] is None
    print("PASS test_management_excludes_absent_submetrics_not_fabricates_pass")


def test_management_all_submetrics_absent_is_insufficient():
    r = C._score_management(_YRS5, {"irrelevant": 1}, None)
    assert r.get("insufficient_data") is True, "no real sub-metric -> insufficient, not a fake score"
    print("PASS test_management_all_submetrics_absent_is_insufficient")


def test_management_real_data_still_scores():
    r = C._score_management(_YRS5, {"total_fcf_5y": 1000, "total_m_and_a_5y": 0,
                                    "shareholder_return_to_fcf_pct_5y": 55}, {"Insider Ownership": "12%"})
    assert r["score"] >= 90, "real organic + 55% sh-return + 12% insider is elite management"
    print("PASS test_management_real_data_still_scores")


# ---- M5: acceleration windows are non-overlapping ----
def test_reinvestment_acceleration_windows_are_non_overlapping():
    accel = [{"revenue": v} for v in (1690, 1300, 1000, 910, 827)]
    ev = C._score_reinvestment(accel).get("evidence", "")
    assert "prior2y" in ev and "prior3y" not in ev, \
        "the prior window must be 2y (non-overlapping), not the old overlapping 3y"
    print("PASS test_reinvestment_acceleration_windows_are_non_overlapping")


# ---- elite ROIC is clamped, not discarded; corruption still voids ----
def test_high_but_plausible_roic_is_elite_not_discarded():
    # HD-class: a 223% year (small-equity buyback machine) must NOT void the dim.
    r = C._score_roic([{"roic": 223.0}, {"roic": 30.0}, {"roic": 30.0}, {"roic": 30.0}, {"roic": 30.0}])
    assert not r.get("insufficient_data"), "a high-but-plausible ROIC must keep the dim gradeable"
    assert r["score"] >= 85, "elite-high ROIC clamps to the top band, not thrown away"
    print("PASS test_high_but_plausible_roic_is_elite_not_discarded")


def test_corrupt_roic_still_voids_dimension():
    r = C._score_roic([{"roic": 1500.0}, {"roic": 30.0}, {"roic": 30.0}, {"roic": 30.0}, {"roic": 30.0}])
    assert r.get("insufficient_data") is True, "an implausible >1000% ROIC is still treated as a data error"
    print("PASS test_corrupt_roic_still_voids_dimension")


# ---- leverage veto fires only on UNSERVICEABLE leverage ----
def _fcf_yrs(fcfs):
    return [{"fcf": f, "roic": 20.0, "gross_margin_pct": 50.0, "revenue": 1000.0} for f in fcfs]


def test_high_de_cash_generative_is_not_vetoed():
    # HD: D/E high (buyback artifact) but strong positive FCF -> serviceable -> no veto.
    flags = C._compute_veto_flags({}, _fcf_yrs([5000, 4500, 4000, 3500, 3000]),
                                  {"Debt/Equity": "30"}, None)
    assert "VETO_LEVERAGE" not in flags, "high D/E that cash flow easily services is not distress"
    print("PASS test_high_de_cash_generative_is_not_vetoed")


def test_high_de_not_cash_generative_is_vetoed():
    # genuinely distressed: high D/E AND negative recent FCF -> veto stands.
    flags = C._compute_veto_flags({}, _fcf_yrs([-200, -100, 50, 80, 90]),
                                  {"Debt/Equity": "3.2"}, None)
    assert "VETO_LEVERAGE" in flags, "high D/E with negative FCF is real, unserviceable leverage"
    print("PASS test_high_de_not_cash_generative_is_vetoed")


# ---- precise capital-employed ROIC machinery is wired (real money) ----
def test_precise_roic_machinery_is_wired():
    import iron_mind_sec as S
    src = open(S.__file__, encoding="utf-8").read()
    # direct equity (Liabilities tag is ABSENT for some filers e.g. MCD -> ta-tl wrong)
    assert "StockholdersEquity" in src and "eq_d = _by_fy" in src, \
        "must read StockholdersEquity directly (some filers don't tag total Liabilities)"
    # NOPAT-based ROIC on capital employed
    assert "OperatingIncomeLoss" in src and "nopat" in src and "invested_cap" in src, \
        "precise ROIC = NOPAT / invested capital must be present"
    # the mathematical safety floor: invested capital can never exceed assets
    assert "invested_cap <= ta" in src, "invested capital must be guarded <= total assets"
    print("PASS test_precise_roic_machinery_is_wired")


# ---- balance_sheet judges negative-equity names on cash-flow leverage ----
def _bs_yrs(debt, cash, fcf):
    return [{"total_debt": debt, "cash_and_st": cash, "fcf": fcf} for _ in range(3)]


def test_balance_sheet_negequity_uses_cashflow_not_insufficient():
    # D/E unusable (negative equity) -> judge by net debt / FCF, never INSUFFICIENT.
    r = C._score_balance_sheet({"Debt/Equity": "-15"}, _bs_yrs(5000, 200, 4000))
    assert not r.get("insufficient_data"), "negative-equity balance sheet must be scored on cash flow"
    assert r["value"].get("source") == "xbrl_cashflow"
    print("PASS test_balance_sheet_negequity_uses_cashflow_not_insufficient")


def test_balance_sheet_net_cash_scores_top():
    r = C._score_balance_sheet({}, _bs_yrs(100, 5000, 2000))   # cash >> debt
    assert r["score"] == 100.0, "net-cash (cash-flow basis) is a fortress"
    print("PASS test_balance_sheet_net_cash_scores_top")


def test_balance_sheet_heavy_debt_low_fcf_is_trap():
    r = C._score_balance_sheet({}, _bs_yrs(6000, 0, 500))      # 12y of FCF to repay
    assert r["score"] == 0.0, "net debt that takes >5y of FCF to repay is a leverage trap"
    print("PASS test_balance_sheet_heavy_debt_low_fcf_is_trap")


def test_balance_sheet_normal_de_still_uses_finviz():
    r = C._score_balance_sheet({"Debt/Equity": "0.26"}, _bs_yrs(0, 0, 0))
    assert r["value"].get("source") == "Finviz" and r["score"] >= 90
    print("PASS test_balance_sheet_normal_de_still_uses_finviz")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
