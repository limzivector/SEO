"""2026-06-18 — add-on-quality engine (the buy side of the compounding cycle).

Finds quality names ON SALE (down off their 50-day high) that still grade high with
an intact thesis, and SEPARATES them from falling knives (drawdown on a broken or
low-grade name). Pins: drawdown parse, the quality-vs-knife classification, stale
suppression, STRONG-conviction tagging, ranking, and the silent-unless-strong scan.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_add_engine as AE


def _fin(quotes: dict):
    return type("F", (), {"finviz_quote": staticmethod(lambda t: quotes.get(t, {}))})


def _comp(scores: dict):
    return type("C", (), {"compounder_score": staticmethod(
        lambda t: scores.get(t, {"_error": "no data"}))})


def _thesis(states: dict):
    return type("T", (), {"thesis_review": staticmethod(
        lambda t: {"ok": True, "state": states.get(t, "intact")})})


def test_pct_parse():
    assert AE._pct("-10.93%") == -10.93
    assert AE._pct("") is None
    assert AE._pct("-") is None


def test_drawdown_off_high(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin({"NVDA": {"50-Day High": "-10.93%"}}))
    assert AE._drawdown_off_50d_high("NVDA") == 10.93
    # at the high -> 0 drawdown
    monkeypatch.setattr(AE, "FIN", _fin({"X": {"50-Day High": "0.00%"}}))
    assert AE._drawdown_off_50d_high("X") == 0.0


def test_quality_on_sale_is_add_knife_is_avoid(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin({
        "GOOD": {"50-Day High": "-15%"},
        "KNIFE": {"50-Day High": "-30%"},
        "LOWQ": {"50-Day High": "-12%"},
    }))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({
        "GOOD": {"composite": 82, "grade": "A-"},
        "KNIFE": {"composite": 80, "grade": "A-"},   # high grade but thesis broken
        "LOWQ": {"composite": 45, "grade": "D"},     # cheap for a reason
    }))
    monkeypatch.setattr(AE, "THESIS", _thesis({
        "GOOD": "intact", "KNIFE": "thesis_break_imminent", "LOWQ": "intact"}))
    r = AE.scan_add_candidates(["GOOD", "KNIFE", "LOWQ"])
    add_tk = [a["ticker"] for a in r["add_candidates"]]
    avoid_tk = {a["ticker"] for a in r["avoid"]}
    assert add_tk == ["GOOD"]
    assert avoid_tk == {"KNIFE", "LOWQ"}
    # GOOD is deep + A -> STRONG conviction
    assert r["add_candidates"][0]["conviction"] == "STRONG"


def test_below_drawdown_threshold_ignored(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin({"MILD": {"50-Day High": "-3%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({"MILD": {"composite": 90, "grade": "A"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"MILD": "intact"}))
    r = AE.scan_add_candidates(["MILD"])
    assert r["add_candidates"] == [] and r["avoid"] == []  # not on sale enough


def test_stale_grade_suppressed(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin({"OLD": {"50-Day High": "-20%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({
        "OLD": {"composite": 85, "grade": "A", "stale": True, "grade_basis": "fresh_annual"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"OLD": "intact"}))
    r = AE.scan_add_candidates(["OLD"])
    assert r["add_candidates"] == [] and r["skipped"] == 1


def test_hybrid_live_stale_allowed(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin({"TSM": {"50-Day High": "-14%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({
        "TSM": {"composite": 81, "grade": "B+", "stale": True, "grade_basis": "hybrid_live"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"TSM": "intact"}))
    r = AE.scan_add_candidates(["TSM"])
    assert [a["ticker"] for a in r["add_candidates"]] == ["TSM"]


def test_ranking_strong_first(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin({
        "DEEP_A": {"50-Day High": "-18%"},   # strong
        "MILD_A": {"50-Day High": "-9%"},    # normal (not deep enough for strong)
    }))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({
        "DEEP_A": {"composite": 85, "grade": "A"},
        "MILD_A": {"composite": 85, "grade": "A"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"DEEP_A": "intact", "MILD_A": "intact"}))
    r = AE.scan_add_candidates(["MILD_A", "DEEP_A"])
    assert [a["ticker"] for a in r["add_candidates"]] == ["DEEP_A", "MILD_A"]


def test_daily_scan_silent_without_strong(monkeypatch):
    pings = []
    monkeypatch.setattr(AE, "_TG", lambda *a, **k: pings.append(a))
    monkeypatch.setattr(AE, "FIN", _fin({"MILD_A": {"50-Day High": "-9%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({"MILD_A": {"composite": 70, "grade": "B"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"MILD_A": "intact"}))
    monkeypatch.setattr(AE, "_default_universe", lambda: ["MILD_A"])
    AE.run_daily_scan()  # a normal (non-strong) add must not ping
    assert pings == []


def test_daily_scan_pings_on_strong(monkeypatch):
    pings = []
    monkeypatch.setattr(AE, "_TG", lambda *a, **k: pings.append(a))
    monkeypatch.setattr(AE, "FIN", _fin({"DEEP_A": {"50-Day High": "-18%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({"DEEP_A": {"composite": 85, "grade": "A"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"DEEP_A": "intact"}))
    monkeypatch.setattr(AE, "_default_universe", lambda: ["DEEP_A"])
    AE.run_daily_scan()
    assert len(pings) == 1 and "DEEP_A" in pings[0][0]


def test_wash_sale_frozen_name_routed_out_of_adds(monkeypatch):
    # A quality name deeply on sale with an intact thesis, but under an active
    # wash-sale freeze, must NOT be an actionable add (the trade gate would reject
    # a rebuy) and must NOT be an avoid (it's not a falling knife) -- it goes to its
    # own 'frozen' bucket. An identical name with no freeze stays a normal add.
    monkeypatch.setattr(AE, "FIN", _fin({
        "FROZEN": {"50-Day High": "-18%"},
        "OPEN": {"50-Day High": "-18%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({
        "FROZEN": {"composite": 90, "grade": "A+"},
        "OPEN": {"composite": 90, "grade": "A+"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"FROZEN": "intact", "OPEN": "intact"}))
    monkeypatch.setattr(AE, "_wash_sale_frozen",
                        lambda t: "2099-01-01" if t == "FROZEN" else None)
    r = AE.scan_add_candidates(["FROZEN", "OPEN"])
    assert [a["ticker"] for a in r["add_candidates"]] == ["OPEN"]
    assert {a["ticker"] for a in r["avoid"]} == set()
    assert [a["ticker"] for a in r["frozen"]] == ["FROZEN"]
    assert r["frozen"][0]["frozen_until"] == "2099-01-01"


def test_daily_scan_does_not_ping_frozen(monkeypatch):
    # A STRONG-grade name on sale but wash-sale frozen must not trigger the ping.
    pings = []
    monkeypatch.setattr(AE, "_TG", lambda *a, **k: pings.append(a))
    monkeypatch.setattr(AE, "FIN", _fin({"FROZEN": {"50-Day High": "-18%"}}))
    monkeypatch.setattr(AE, "COMPOUNDER", _comp({"FROZEN": {"composite": 90, "grade": "A+"}}))
    monkeypatch.setattr(AE, "THESIS", _thesis({"FROZEN": "intact"}))
    monkeypatch.setattr(AE, "_wash_sale_frozen", lambda t: "2099-01-01")
    monkeypatch.setattr(AE, "_default_universe", lambda: ["FROZEN"])
    AE.run_daily_scan()
    assert pings == []


def test_wash_sale_frozen_reader_expiry(monkeypatch, tmp_path):
    # The reader is expiry-aware: a past date is not a live freeze; a future one is.
    f = tmp_path / "wash_sale_freezes.json"
    f.write_text('{"PAST": "2000-01-01", "FUT": "2099-01-01"}', encoding="utf-8")
    monkeypatch.setattr(AE, "_WASH_FREEZES_PATH", f)
    assert AE._wash_sale_frozen("FUT") == "2099-01-01"
    assert AE._wash_sale_frozen("fut") == "2099-01-01"   # case-insensitive
    assert AE._wash_sale_frozen("PAST") is None
    assert AE._wash_sale_frozen("NONE") is None


def _fin_hilo(hilo: dict, quotes: dict | None = None):
    """FIN stub exposing BOTH the new pct_off_high primary and the legacy finviz_quote,
    so the drawdown resolver's source priority can be pinned."""
    quotes = quotes or {}
    return type("F", (), {
        "pct_off_high": staticmethod(lambda t, window=50: hilo.get(t, {})),
        "finviz_quote": staticmethod(lambda t: quotes.get(t, {})),
    })


def test_drawdown_prefers_pct_off_high(monkeypatch):
    # 2026-07-05 regression guard: the 7/4 Finviz retirement dropped finviz_quote's
    # "50-Day High" field and silently blinded this scan. The drawdown now comes from
    # the recomputed Yahoo-chart high (FIN.pct_off_high) FIRST; the legacy finviz field
    # must NOT be consulted when the chart source has a value (contradictory here to prove it).
    fin = _fin_hilo({"NVDA": {"pct_off_50d_high": -12.88, "pct_off_52w_high": -20.0}},
                    quotes={"NVDA": {"50-Day High": "-99%"}})
    monkeypatch.setattr(AE, "FIN", fin)
    assert AE._drawdown_off_50d_high("NVDA") == 12.88


def test_drawdown_pct_off_high_52w_fallback(monkeypatch):
    # 50-day missing -> fall back to the 52-week distance (same two-tier intent).
    monkeypatch.setattr(AE, "FIN", _fin_hilo(
        {"X": {"pct_off_50d_high": None, "pct_off_52w_high": -8.5}}))
    assert AE._drawdown_off_50d_high("X") == 8.5


def test_drawdown_at_high_zero_via_pct_off_high(monkeypatch):
    monkeypatch.setattr(AE, "FIN", _fin_hilo({"X": {"pct_off_50d_high": 0.0}}))
    assert AE._drawdown_off_50d_high("X") == 0.0


def test_drawdown_falls_back_to_finviz_when_chart_dark(monkeypatch):
    # Chart source empty ({}) -> legacy finviz field still resolves (token-live path).
    monkeypatch.setattr(AE, "FIN", _fin_hilo(
        {"X": {}}, quotes={"X": {"50-Day High": "-11%"}}))
    assert AE._drawdown_off_50d_high("X") == 11.0


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
