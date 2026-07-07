"""Max-growth DISCOVERY ranking (2026-07-01). compounder_rank(rank_by='growth')
ranks by fastest DURABLE compounder (velocity/est-CAGR × durability, quality-floored),
surfaces velocity/durability/CAGR + held per row, and returns unheld_growth_leaders
(the opportunity set — fast durable names NOT owned). Universe + scoring stubbed.
"""
from __future__ import annotations
import iron_mind_compounder as C


def test_growth_score_orders_fast_durable_first():
    fast_durable = {"est_intrinsic_cagr_pct": 50, "durability_grade": "A+", "composite": 90}
    fast_fragile = {"est_intrinsic_cagr_pct": 50, "durability_grade": "D", "composite": 90}
    slow_durable = {"est_intrinsic_cagr_pct": 8, "durability_grade": "A+", "composite": 90}
    assert C._growth_score(fast_durable) > C._growth_score(fast_fragile)
    assert C._growth_score(fast_durable) > C._growth_score(slow_durable)


def test_growth_score_falls_back_to_velocity_grade():
    # no concrete CAGR -> use the velocity grade
    a = C._growth_score({"velocity_grade": "A+", "durability_grade": "A", "composite": 85})
    f = C._growth_score({"velocity_grade": "F", "durability_grade": "A", "composite": 85})
    assert a > f


def _stub(monkeypatch, grades: dict):
    # fake tickers (not in the real holdings cache) so every name is 'unheld'
    monkeypatch.setattr(C, "compounder_universe",
                        lambda **kw: {"tickers": list(grades.keys()), "degraded": False,
                                      "source": "screen_live"})

    def fake_score(t, *a, **k):
        g = grades[t]
        return {"ticker": t, "composite": g["composite"], "grade": g["grade"],
                "velocity_grade": g["velocity_grade"], "durability_grade": g["durability_grade"],
                "est_intrinsic_cagr_pct": g["cagr"], "scoreable": True, "scores": {},
                "integrity": {"n_available": 8}}
    monkeypatch.setattr(C, "compounder_score", fake_score)


def test_growth_rank_sorts_by_growth_and_surfaces_leaders(monkeypatch):
    grades = {
        "SLOWQ": {"composite": 95, "grade": "A+", "velocity_grade": "D",  "durability_grade": "A+", "cagr": 7},
        "FASTD": {"composite": 82, "grade": "A",  "velocity_grade": "A+", "durability_grade": "A+", "cagr": 55},
        "MIDMD": {"composite": 78, "grade": "B+", "velocity_grade": "B+", "durability_grade": "B",  "cagr": 20},
    }
    _stub(monkeypatch, grades)
    r = C.compounder_rank(top_n=10, min_composite=50, rank_by="growth",
                          max_universe=10, deadline_sec=30)
    assert r["ranked_by"] == "growth"
    # fastest durable compounder ranks first under the growth lens (not the 95-quality slowpoke)
    assert r["top"][0]["ticker"] == "FASTD"
    assert r["top"][0]["ticker"] != "SLOWQ"
    # every row carries the new lenses + held flag
    row = r["top"][0]
    for k in ("velocity_grade", "durability_grade", "est_intrinsic_cagr_pct", "held", "growth_score"):
        assert k in row
    # discovery set present, growth-ordered, and (fake tickers) all unheld
    leaders = r["unheld_growth_leaders"]
    assert leaders and leaders[0]["ticker"] == "FASTD"
    gs = [l["growth_score"] for l in leaders]
    assert gs == sorted(gs, reverse=True)


def test_quality_rank_is_default_and_unchanged(monkeypatch):
    grades = {
        "SLOWQ": {"composite": 95, "grade": "A+", "velocity_grade": "D",  "durability_grade": "A+", "cagr": 7},
        "FASTD": {"composite": 82, "grade": "A",  "velocity_grade": "A+", "durability_grade": "A+", "cagr": 55},
    }
    _stub(monkeypatch, grades)
    r = C.compounder_rank(top_n=10, min_composite=50, max_universe=10, deadline_sec=30)
    assert r["ranked_by"] == "quality"
    # default quality lens still puts the 95-composite name first
    assert r["top"][0]["ticker"] == "SLOWQ"
