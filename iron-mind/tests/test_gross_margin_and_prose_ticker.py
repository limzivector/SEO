"""2026-06-12 -- the V/MA/COST/BKNG 5-of-8 fix.

Two root causes found by instrumenting the dimension scorers:
  1. PROSE GUARD rejected real tickers: finviz_quote('V') returned
     "non-ticker prose token 'V'" -> Visa got NO Finviz data -> 3 of its
     8 dimensions went insufficient. Single letters (V, F, T, C, A, K, O...)
     and word-shaped symbols (ALL, ON, IT...) are real listings.
  2. XBRL GROSS-MARGIN gap: gross_margin_pct was derived ONLY from a
     GrossProfit subtotal, which payment networks (V, MA), services (BKNG)
     and some retailers do NOT tag -- so GM came back 0, the pricing_power
     dimension went insufficient, and the name stuck at 5/8 (below the
     >=6/8 cache bar -> never warmed). Now derived from Revenue - COGS
     when GrossProfit is absent.
Network-free: synthetic XBRL facts + pure prose-guard logic.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as FIN
import iron_mind_sec as SEC


# ──────────────────────────────────────────────────────────────────────────────
# 1. Prose guard never rejects a real ticker
# ──────────────────────────────────────────────────────────────────────────────
def test_real_tickers_pass_the_prose_guard():
    for tk in ("V", "F", "T", "C", "A", "K", "O", "ALL", "ON", "IT"):
        assert not FIN._is_prose_token(tk), f"{tk} is a REAL ticker, never prose"


def test_genuine_prose_still_rejected():
    for tk in ("BUY", "SELL", "THE", "ROIC", "FCF", "MOAT", "TEST", "Q1"):
        assert FIN._is_prose_token(tk), f"{tk} is prose and must still be refused"


def test_multi_letter_real_tickers_were_never_prose():
    # MA / COST / BKNG were never in the prose set -- their 5/8 was the GM gap,
    # not the guard. Confirm the guard lets them through.
    for tk in ("MA", "COST", "BKNG", "NVDA", "MSFT"):
        assert not FIN._is_prose_token(tk)


# ──────────────────────────────────────────────────────────────────────────────
# 2. XBRL gross margin derived from Revenue - COGS when GrossProfit absent
# ──────────────────────────────────────────────────────────────────────────────
def _usd(entries):
    return {"units": {"USD": entries}}


def _yr(end, val, fy):
    return {"end": end, "val": val, "form": "10-K", "fy": fy, "fp": "FY",
            "filed": f"{fy + 1}-02-15", "start": f"{fy}-01-01"}


def _facts_no_grossprofit():
    """A filer (payment-network shape) that tags Revenue + CostOfRevenue but
    NO GrossProfit subtotal -- the exact V/MA case."""
    def series(base):
        return [_yr(f"{fy}-12-31", base.get(fy), fy) for fy in (2021, 2022, 2023, 2024)]
    rev = {2021: 1000.0, 2022: 1100.0, 2023: 1200.0, 2024: 1300.0}
    cor = {2021: 200.0, 2022: 210.0, 2023: 215.0, 2024: 220.0}   # ~80% GM
    ni = {2021: 300.0, 2022: 340.0, 2023: 380.0, 2024: 420.0}
    ocf = {2021: 350.0, 2022: 390.0, 2023: 430.0, 2024: 470.0}
    assets = {2021: 2000.0, 2022: 2100.0, 2023: 2200.0, 2024: 2300.0}
    liab = {2021: 800.0, 2022: 820.0, 2023: 840.0, 2024: 860.0}
    return {"facts": {"us-gaap": {
        "Revenues": _usd(series(rev)),
        "CostOfRevenue": _usd(series(cor)),
        "NetIncomeLoss": _usd(series(ni)),
        "NetCashProvidedByUsedInOperatingActivities": _usd(series(ocf)),
        "Assets": _usd(series(assets)),
        "Liabilities": _usd(series(liab)),
    }}}


def test_gross_margin_derived_from_cogs(monkeypatch):
    monkeypatch.setattr(SEC, "_resolve_cik", lambda t: "0000000001")
    monkeypatch.setattr(SEC, "_xbrl_fetch_companyfacts",
                        lambda cik: _facts_no_grossprofit())
    out = SEC.xbrl_capital_allocation("FAKE", years=5)
    assert "_error" not in out, out
    yrs = out.get("years") or []
    assert yrs, "should produce year rows"
    # newest year: GM = (1300 - 220)/1300 * 100 = 83.08%
    newest = yrs[0]
    assert abs(newest["gross_margin_pct"] - 83.08) < 0.5, \
        f"GM must derive from Rev-COGS, got {newest['gross_margin_pct']}"
    assert all(y["gross_margin_pct"] > 50 for y in yrs), \
        "every year must have a real GM (the pricing_power dimension needs the series)"


def test_gross_margin_out_of_range_is_unusable(monkeypatch):
    # stress round 7: a corrupt GrossProfit > Revenue was yielding GM=130%
    # and handing pricing_power a perfect score on garbage. Must read as 0.
    facts = _facts_no_grossprofit()
    fys = (2021, 2022, 2023, 2024)
    rev = {2021: 1000.0, 2022: 1100.0, 2023: 1200.0, 2024: 1300.0}
    # GrossProfit reported as 1.3x revenue (impossible / unit error)
    facts["facts"]["us-gaap"]["GrossProfit"] = _usd(
        [_yr(f"{fy}-12-31", rev[fy] * 1.3, fy) for fy in fys])
    monkeypatch.setattr(SEC, "_resolve_cik", lambda t: "0000000003")
    monkeypatch.setattr(SEC, "_xbrl_fetch_companyfacts", lambda cik: facts)
    out = SEC.xbrl_capital_allocation("FAKE", years=5)
    for y in (out.get("years") or []):
        assert y["gross_margin_pct"] == 0, \
            f"GM>100% must be unusable (0), got {y['gross_margin_pct']}"


def test_cogs_exceeding_revenue_not_derived(monkeypatch):
    # the derive path must refuse COGS >= Revenue (would give negative GP)
    facts = _facts_no_grossprofit()
    fys = (2021, 2022, 2023, 2024)
    rev = {2021: 1000.0, 2022: 1100.0, 2023: 1200.0, 2024: 1300.0}
    facts["facts"]["us-gaap"]["CostOfRevenue"] = _usd(
        [_yr(f"{fy}-12-31", rev[fy] * 1.2, fy) for fy in fys])
    monkeypatch.setattr(SEC, "_resolve_cik", lambda t: "0000000004")
    monkeypatch.setattr(SEC, "_xbrl_fetch_companyfacts", lambda cik: facts)
    out = SEC.xbrl_capital_allocation("FAKE", years=5)
    for y in (out.get("years") or []):
        assert y["gross_margin_pct"] == 0, "COGS>=Rev must not derive a (negative) GM"


def test_grossprofit_subtotal_still_preferred_when_present(monkeypatch):
    facts = _facts_no_grossprofit()
    # add an explicit GrossProfit that differs from Rev-COGS; it must win
    gp = {2021: 700.0, 2022: 770.0, 2023: 840.0, 2024: 910.0}   # 70% GM
    facts["facts"]["us-gaap"]["GrossProfit"] = _usd(
        [_yr(f"{fy}-12-31", gp[fy], fy) for fy in (2021, 2022, 2023, 2024)])
    monkeypatch.setattr(SEC, "_resolve_cik", lambda t: "0000000002")
    monkeypatch.setattr(SEC, "_xbrl_fetch_companyfacts", lambda cik: facts)
    out = SEC.xbrl_capital_allocation("FAKE", years=5)
    newest = (out.get("years") or [{}])[0]
    assert abs(newest["gross_margin_pct"] - 70.0) < 0.5, \
        "an explicitly tagged GrossProfit subtotal must be used as-is"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
