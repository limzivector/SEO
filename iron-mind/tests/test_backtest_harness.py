"""Guard tests for the point-in-time backtest harness (the Law-15 edge proof).

Locks the scoring bands, the no-lookahead price lookup, and the non-USD exclusion.
Pure/stubbed — no network.
"""
from __future__ import annotations
import iron_mind_backtest as BT


def _yr(roic, fcfm, rev, sh, rd=8.0, debt=0.0, cash=0.0, fcf=100.0, date="2020-12-31"):
    return {"roic": roic, "fcf_margin_pct": fcfm, "revenue": rev, "diluted_shares": sh,
            "rd_to_revenue_pct": rd, "total_debt": debt, "cash_and_st": cash, "fcf": fcf,
            "date": date}


def test_elite_fundamentals_grade_high():
    # high steady ROIC + FCF margin + per-share growth -> A/A+
    years = [_yr(30, 30, rev, 100) for rev in (200, 180, 160, 140, 120)]  # rev growing, newest first
    s = BT.asof_quality_score(years)
    assert not s.get("_error")
    assert s["composite"] >= 80 and s["grade"] in ("A", "A+")


def test_weak_fundamentals_grade_low():
    # low ROIC, negative FCF margin, flat per-share -> C or worse
    years = [_yr(6, -5, 100, 100) for _ in range(5)]
    s = BT.asof_quality_score(years)
    assert not s.get("_error")
    assert s["composite"] < 62 and s["grade"] in ("C", "D", "F")


def test_insufficient_history_errors():
    assert BT.asof_quality_score([{"roic": 30}]).get("_error")
    assert BT.asof_quality_score([]).get("_error")


def test_price_on_no_lookahead(monkeypatch):
    # bars newest-first; price_on(date) returns the close ON OR BEFORE the date
    bars = [{"date": "2026-06-01", "close": 300}, {"date": "2021-07-05", "close": 150},
            {"date": "2021-06-28", "close": 140}, {"date": "2018-07-02", "close": 50}]
    monkeypatch.setattr(BT, "_bars", lambda t: bars)
    assert BT.price_on("X", None) == 300                 # latest = exit
    assert BT.price_on("X", "2021-07-01") == 140         # on-or-before, NOT the 07-05 future bar
    assert BT.price_on("X", "2018-07-02") == 50          # exact oldest bar is fine
    # date BEFORE the earliest bar -> None. We have NO data that far back; never
    # fabricate an entry from a price that didn't exist yet (the 146/146/146 QQQ bug).
    assert BT.price_on("X", "2018-07-01") is None


def test_non_usd_filer_excluded(monkeypatch):
    monkeypatch.setattr(BT.SEC, "xbrl_capital_allocation",
                        lambda t, years=6, as_of_filed=None: {"reporting_currency": "TWD",
                                                              "years": [_yr(40, 40, 100, 10)] * 5})
    r = BT.grade_asof("TSM", "2020-07-01")
    assert r.get("_error") and "non-USD" in r["_error"]


def test_window_reports_survivorship_neutral_skill(monkeypatch):
    # The Forge's control: backtest_window must report alpha_vs_universe (elite picks vs
    # equal-weight SAME survivor set), not just the survivorship-inflated alpha_vs_spy.
    grades = {"WIN": 90.0, "MID": 85.0, "DOG": 50.0}
    monkeypatch.setattr(BT, "grade_asof",
                        lambda tk, asof: {"ticker": tk, "composite": grades.get(tk, 70.0),
                                          "grade": "A", "_error": None})
    # WIN +100%, MID +20%, DOG -10%; bench SPY +30, QQQ +40
    prices = {"WIN": (100, 200), "MID": (100, 120), "DOG": (100, 90),
              "SPY": (100, 130), "QQQ": (100, 140)}
    monkeypatch.setattr(BT, "price_on",
                        lambda tk, d: (prices.get(tk, (100, 100))[0] if d == "2020-07-01"
                                       else prices.get(tk, (100, 100))[1]))
    w = BT.backtest_window("2020-07-01", ["WIN", "MID", "DOG"], min_composite=80.0,
                           hold_to="2026-06-27")
    assert w["ok"]
    # elite band = WIN+MID (>=80) -> basket (100+20)/2 = 60.0
    assert w["basket_return_pct"] == 60.0
    # equal-weight SAME universe = WIN+MID+DOG -> (100+20-10)/3 = 36.67 -> 36.7
    assert w["universe_ew_return_pct"] == 36.7
    # SKILL = basket - universe = 60 - 36.7 = 23.3 (the survivorship-neutral number)
    assert w["alpha_vs_universe_pp"] == 23.3
    # inflated still present but distinct: basket - SPY(30) = 30.0
    assert w["alpha_vs_spy_pp"] == 30.0


def test_grade_asof_usd_happy(monkeypatch):
    monkeypatch.setattr(BT.SEC, "xbrl_capital_allocation",
                        lambda t, years=6, as_of_filed=None: {"reporting_currency": "USD",
                                                              "years": [_yr(30, 30, rev, 100)
                                                                        for rev in (200, 180, 160, 140, 120)]})
    r = BT.grade_asof("AAA", "2020-07-01")
    assert not r.get("_error") and r["ticker"] == "AAA" and r["composite"] >= 80
