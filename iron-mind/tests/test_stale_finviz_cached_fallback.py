"""2026-07-01 -- "no stocks should ever be graded with stale information" (Alex).

A foreign filer's live grade rides ONE source: Finviz Elite (FMP key-metrics-ttm is
plan-blocked on the account). When that call 429s during a parallel sweep, QC31 hands
back a stale-marked CACHED quote and the grader used to refuse it -- falling back to the
18-MONTH annual, i.e. the MORE stale source, and the name rendered "ungraded" (TSM did
this while ASML graded on the same sweep). The fix: freshest datum wins. A stale-marked
quote that is still within the cache-age ceiling AND fresher than the annual drives the
override (grade_basis 'hybrid_live'), labeled with its TRUE cache age -- never "today",
and never over a FRESH annual (the 2026-06-15 red-team invariant).

These pin: the age helper, the rung decision + its invariants, the real grader path
producing hybrid_live off a dark feed, and the honest audit render.
"""
from __future__ import annotations
import os
import sys
from datetime import datetime, timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C

_TODAY = datetime(2026, 7, 1).date()


# ── the age helper ────────────────────────────────────────────────────────────────
def test_age_from_cached_at():
    q = {"cached_at": "2026-06-28T09:00:00"}
    assert C._finviz_quote_age_days(q, today=_TODAY) == 3


def test_age_falls_back_to_fetched_at():
    q = {"_fetched_at": "2026-06-20 09:00:00"}
    assert C._finviz_quote_age_days(q, today=_TODAY) == 11


def test_age_none_when_no_stamp_or_unparseable():
    assert C._finviz_quote_age_days({}, today=_TODAY) is None
    assert C._finviz_quote_age_days({"cached_at": "garbage"}, today=_TODAY) is None
    assert C._finviz_quote_age_days(None, today=_TODAY) is None


# ── the rung decision + red-team invariants ───────────────────────────────────────
_STALE_ANNUAL = {"stale": True, "data_as_of": "2024-12-31", "data_age_days": 533}
_FRESH_ANNUAL = {"stale": False, "data_as_of": "2026-03-31", "data_age_days": 92}


def _cached(days_ago):
    d = (_TODAY - timedelta(days=days_ago)).isoformat()
    return {"Return on Invested Capital": "48%", "stale": True,
            "_stale_reason": "finviz HTTP 429", "cached_at": d + "T09:00:00"}


def test_rung1_fresh_live_quote():
    st = C._live_override_quote_status({"Return on Invested Capital": "48%"},
                                       _STALE_ANNUAL, today=_TODAY)
    assert st["usable"] and not st["from_cache"]
    assert st["as_of"] == "live (Finviz Elite TTM)"


def test_error_quote_never_usable():
    st = C._live_override_quote_status({"_error": "finviz HTTP 429"},
                                       _STALE_ANNUAL, today=_TODAY)
    assert not st["usable"]


def test_rung2_recent_cache_rescues_stale_annual():
    st = C._live_override_quote_status(_cached(3), _STALE_ANNUAL, today=_TODAY)
    assert st["usable"] and st["from_cache"]
    assert st["cache_age_days"] == 3
    # honest label: the TRUE cache date + age, NEVER "today"/"live"
    assert "cached" in st["as_of"] and "3d old" in st["as_of"]
    assert "live" not in st["as_of"].lower()


def test_invariant_fresh_annual_never_overridden_by_cache():
    # THE 6/15 red-team guard: a name whose annual is FRESH is graded off the annual,
    # never off a stale-marked cached Finviz quote.
    st = C._live_override_quote_status(_cached(3), _FRESH_ANNUAL, today=_TODAY)
    assert not st["usable"] and not st["from_cache"]


def test_cache_older_than_ceiling_is_refused():
    st = C._live_override_quote_status(_cached(45), _STALE_ANNUAL, today=_TODAY)
    assert not st["usable"]


def test_cache_at_ceiling_boundary_is_allowed():
    st = C._live_override_quote_status(
        _cached(C._LIVE_OVERRIDE_MAX_CACHE_AGE_DAYS), _STALE_ANNUAL, today=_TODAY)
    assert st["usable"] and st["from_cache"]


def test_cache_must_be_fresher_than_the_annual():
    # a "stale annual" that is somehow younger than the cached quote -> don't downgrade
    younger_annual = {"stale": True, "data_as_of": "2026-06-30", "data_age_days": 1}
    st = C._live_override_quote_status(_cached(10), younger_annual, today=_TODAY)
    assert not st["usable"]


def test_stale_quote_no_stamp_not_usable():
    st = C._live_override_quote_status({"Return on Invested Capital": "48%", "stale": True},
                                       _STALE_ANNUAL, today=_TODAY)
    assert not st["usable"]


# ── the real grader path: dark live feed -> hybrid_live off the cached quote ───────
def _year(fy, roic=32.0, gm=58.0):
    return {"fiscal_year": fy, "period_end": f"{fy}-12-31", "roic": roic,
            "gross_margin_pct": gm, "operating_cash_flow": 50_000e6, "capex": 10_000e6,
            "fcf": 40_000e6, "net_income": 38_000e6, "revenue": 90_000e6,
            "diluted_shares": 5_000e6, "total_debt": 20_000e6, "cash_and_st": 40_000e6}


_CAP = {
    "years": [_year(y) for y in (2024, 2023, 2022, 2021, 2020)],
    "totals": {"shareholder_return_to_fcf_pct_5y": 55.0,
               "total_fcf_5y": 200_000e6, "total_m_and_a_5y": 10_000e6},
    "_source": "fmp",
    "_filing_activity": {"latest_filed": "2026-05-15", "latest_period_end": "2026-03-31"},
}


def _dark_cached_quote():
    d = (datetime.now().date() - timedelta(days=3)).isoformat()
    return {"Ticker": "TSM", "Company": "TSMC", "Sector": "Technology",
            "Return on Invested Capital": "48.00%", "Gross Margin": "58.00%",
            "Operating Margin": "45.00%", "Profit Margin": "40.00%",
            "EPS Growth Past 5 Years": "25.00%", "Sales Growth Past 5 Years": "22.00%",
            "EPS Growth Next 5 Years": "20.00%", "FCF Yield": "3.50%", "P/E": "28.0",
            "Market Cap": "900.00B", "Total Debt/Equity": "0.25",
            "stale": True, "_stale_reason": "finviz HTTP 429: Too Many Requests",
            "cached_at": d + "T09:00:00", "_ticker": "TSM"}


def test_grader_produces_hybrid_live_off_cached_quote_when_feed_dark(monkeypatch):
    # SEC off -> cap_alloc comes from FMP (mocked). Live Finviz is DARK (stale cache).
    # Annual forced stale. The name must STILL grade -- hybrid_live off the cache --
    # never fall through to stale_annual / ungraded.
    monkeypatch.setattr(C, "SEC", None)
    monkeypatch.setattr(C.FIN, "fmp_capital_allocation", lambda t, **k: dict(_CAP))
    monkeypatch.setattr(C.FIN, "finviz_quote", lambda t: _dark_cached_quote())
    monkeypatch.setattr(C, "_fiscal_freshness",
                        lambda years, **k: {"stale": True, "data_as_of": "2024-12-31",
                                            "data_age_days": 533})
    r = C.compounder_score("TSM", fresh=True)
    assert isinstance(r, dict) and "_error" not in r, r
    assert r["composite"] is not None, "must grade, not fall through to ungraded"
    assert r["grade_basis"] == "hybrid_live", r.get("grade_basis")
    ig = r.get("integrity") or {}
    assert ig.get("roic_live_override") is True
    assert ig.get("live_override_from_cached_quote") is True
    assert ig.get("live_override_cache_age_days") == 3
    assert ig.get("full_live_grade") is not True   # cache != a full live "today" grade
    assert r["stale"] is True                       # honest: the read is a few days old
    # ROIC dim was overridden with the cached 48% and says so honestly
    assert r["scores"]["roic"].get("live_override") is True
    assert "cached" in r["scores"]["roic"]["evidence"].lower()


def test_grader_cold_cache_dark_feed_stays_honest_stale_annual(monkeypatch):
    # No cache to fall back to (hard error) -> genuinely no live data -> stale_annual,
    # reported honestly. The fix never fabricates a grade out of nothing.
    monkeypatch.setattr(C, "SEC", None)
    monkeypatch.setattr(C.FIN, "fmp_capital_allocation", lambda t, **k: dict(_CAP))
    monkeypatch.setattr(C.FIN, "finviz_quote",
                        lambda t: {"_error": "finviz HTTP 429: Too Many Requests"})
    monkeypatch.setattr(C, "_fiscal_freshness",
                        lambda years, **k: {"stale": True, "data_as_of": "2024-12-31",
                                            "data_age_days": 533})
    r = C.compounder_score("TSM", fresh=True)
    assert isinstance(r, dict) and "_error" not in r, r
    assert r["grade_basis"] == "stale_annual", r.get("grade_basis")
    assert (r.get("integrity") or {}).get("live_override_from_cached_quote") is not True


# ── the audit render: honest "feed rate-limited, cached" note, not STALE_DATA ──────
def _row_score(grade_basis, from_cache, composite=79.0, grade="B+"):
    integ = {"stale_data": True}
    if from_cache:
        integ["live_override_from_cached_quote"] = True
        integ["live_override_cache_age_days"] = 3
    return {"ticker": "TSM", "composite": composite, "grade": grade,
            "classification": "compounder",
            "scores": {"roic": {"score": 90}, "reinvestment": {"score": 85}},
            "data_source": "fmp", "data_as_of": "2024-12-31", "data_age_days": 533,
            "stale": True, "grade_basis": grade_basis, "integrity": integ,
            "insider_discretionary_m": 0, "sector": "Technology"}


def test_audit_renders_cached_hybrid_as_actionable_with_ratelimited_note(monkeypatch):
    monkeypatch.setattr(C, "compounder_score",
                        lambda t, **k: _row_score("hybrid_live", from_cache=True))
    r = C.compounder_audit({"TSM": 100.0}, include_add_candidates=False,
                           include_macro=False, fresh=True)
    tsm = {p["ticker"]: p for p in (r.get("raw") or {}).get("positions", [])}["TSM"]
    assert tsm["verdict"] != "STALE_DATA", tsm["verdict"]
    note = (tsm.get("freshness_note") or "").lower()
    assert "rate-limited" in note and "cached" in note, tsm.get("freshness_note")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
