"""2026-06-16 valuation/DCF + data precision red-team (real money).

- DCF mixed native-currency FCF with a USD price -> a non-USD filer (ASML=EUR,
  NVO=DKK, TSM=TWD) produced a ~30x fake discount = a FALSE BUY. Now the SEC
  layer surfaces reporting_currency and the DCF / FCF-yield refuse non-USD.
- Gordon terminal value diverges when wacc <= terminal growth -> the DCF silently
  returned fair value 0 / -100% discount. Now it's rejected explicitly.
- A negative FCF yield (heavy-reinvestment phase) scored 0 = "priced for
  perfection" (wrong direction). Now -> insufficient.
- The capex_missing flag was advisory-only -> capex-untagged filers scored
  capital_intensity 100 (the BEST). Now both affected dims are forced insufficient.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_valuation as V
import iron_mind_compounder as C


def test_dcf_rejects_wacc_below_terminal_growth():
    # offline: the guard returns before any network fetch.
    r = V.dcf_fair_value("MSFT", wacc_pct=2.0, terminal_growth_pct=2.5)
    assert r.get("_error") and "wacc" in r["_error"].lower(), \
        "wacc <= terminal growth must error, not silently return fair value 0"
    print("PASS test_dcf_rejects_wacc_below_terminal_growth")


def test_dcf_refuses_non_usd_filer(monkeypatch):
    # a EUR filer must NOT get a currency-mixed fair value.
    import iron_mind_sec as S
    monkeypatch.setattr(V, "SEC", S)
    monkeypatch.setattr(S, "xbrl_capital_allocation",
                        lambda t, years=5: {"reporting_currency": "EUR",
                                            "years": [{"fcf": 9e9, "date": "2025-12-31"}]})
    fcfs, as_of = V._get_fcf_series("ASML")
    assert fcfs is None, "non-USD FCF must be refused (no currency-mixed DCF)"
    print("PASS test_dcf_refuses_non_usd_filer")


def test_dcf_accepts_usd_filer(monkeypatch):
    import iron_mind_sec as S
    monkeypatch.setattr(V, "SEC", S)
    monkeypatch.setattr(S, "xbrl_capital_allocation",
                        lambda t, years=5: {"reporting_currency": "USD",
                                            "years": [{"fcf": 5e9, "date": "2025-09-30"},
                                                      {"fcf": 4e9, "date": "2024-09-30"}]})
    fcfs, as_of = V._get_fcf_series("MSFT")
    assert fcfs == [5e9, 4e9], "USD filer FCF flows through normally"
    print("PASS test_dcf_accepts_usd_filer")


def test_negative_fcf_yield_is_insufficient_not_zero():
    # USD filer, no Finviz/FMP, negative XBRL FCF -> insufficient, not score 0.
    yrs = [{"fcf": -3e9, "diluted_shares": 1e9, "reporting_currency": "USD"}]
    r = C._score_valuation(yrs, {}, {"Market Cap": "100B"}, "X")
    assert r.get("insufficient_data") is True, \
        "negative FCF yield (reinvestment phase) must be insufficient, not 'priced for perfection' 0"
    print("PASS test_negative_fcf_yield_is_insufficient_not_zero")


def test_capex_missing_gating_is_wired():
    import inspect
    src = inspect.getsource(C.compounder_score) if hasattr(C, "compounder_score") else ""
    if "capex_missing" not in src:
        src = open(C.__file__, encoding="utf-8").read()
    assert 'scores["capital_intensity"] = _insufficient' in src and "capex_missing" in src, \
        "capex_missing must force capital_intensity + cash_conversion to insufficient"
    print("PASS test_capex_missing_gating_is_wired")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
