"""Portfolio-construction engine (2026-07-01). Locks the doctrine-obeying reconciliation:
higher conviction -> higher target; never force-sell an intact winner; laggard->trim, F->exit;
marginal dollar = fastest under-target name in an under-cap failure mode; ungraded held aside.
All source engines stubbed -> pure logic test.
"""
from __future__ import annotations
import iron_mind_portfolio_construction as P


class _Wealth:
    def __init__(self, positions): self._p = positions
    def get_household(self): return {"ok": True, "positions": self._p}


class _Compounder:
    def __init__(self, g): self._g = g
    def compounder_score_batch(self, tickers, fresh=True):
        return {"grades": [self._g[t] for t in tickers if t in self._g]}


class _Conc:
    def __init__(self, themes, by_theme): self._t, self._bt = themes, by_theme
    def _theme_for(self, tk): return self._t.get(tk.upper(), "other")
    def concentration_xray(self):
        return {"ok": True, "effective_bets": 3.0, "by_theme": self._bt}


def _grade(tk, comp, q, v, cagr):
    return {"ticker": tk, "composite": comp, "grade": q, "velocity_grade": v,
            "est_intrinsic_cagr_pct": cagr}


def _setup():
    positions = [
        {"ticker": "NVDA", "weight_pct": 30.0},   # over-cap chain, intact A+
        {"ticker": "TSM", "weight_pct": 12.0},     # chain
        {"ticker": "MELI", "weight_pct": 3.0},     # under-target, fast, non-chain
        {"ticker": "VRT", "weight_pct": 2.0},      # quality laggard
        {"ticker": "DEADCO", "weight_pct": 1.0},   # thesis break
        {"ticker": "BTC", "weight_pct": 4.0},      # ungraded sleeve
    ]
    grades = {
        "NVDA": _grade("NVDA", 95, "A+", "A+", 68),
        "TSM": _grade("TSM", 88, "A", "A+", 32),
        "MELI": _grade("MELI", 90, "A+", "A+", 34),
        "VRT": _grade("VRT", 54, "C", "B", 15),
        "DEADCO": _grade("DEADCO", 30, "F", "F", 2),
        "BTC": {"ticker": "BTC", "composite": None, "grade": None, "error": "non-equity"},
    }
    themes = {"NVDA": "silicon_chain", "TSM": "silicon_chain", "MELI": "ecommerce",
              "VRT": "datacenter", "DEADCO": "other"}
    by_theme = [{"theme": "silicon_chain", "weight_pct": 47.0, "tickers": ["NVDA", "TSM"]},
                {"theme": "ecommerce", "weight_pct": 3.0, "tickers": ["MELI"]}]
    P.configure(wealth_module=_Wealth(positions), compounder_module=_Compounder(grades),
                concentration_module=_Conc(themes, by_theme))
    return P.portfolio_plan()


def test_plan_ok_and_shapes():
    r = _setup()
    assert r["ok"] and r["target_book"] and "marginal_dollar" in r


def test_intact_winner_never_force_sold():
    r = _setup()
    nvda = next(x for x in r["target_book"] if x["ticker"] == "NVDA")
    assert nvda["action"] == "hold"   # overweight A+ -> hold/ride, NOT trim/exit
    assert "never sell" in nvda["reason"].lower() or "ride" in nvda["reason"].lower()


def test_laggard_trims_and_break_exits():
    r = _setup()
    acts = {x["ticker"]: x["action"] for x in r["target_book"]}
    assert acts["VRT"] == "trim" and acts["DEADCO"] == "exit"


def test_marginal_dollar_is_fast_under_target_and_off_the_over_cap_cluster():
    r = _setup()
    md = r["marginal_dollar"]
    assert md and md["ticker"] == "MELI"      # fast, under-target, ecommerce (not the over-cap chain)


def test_ungraded_held_aside():
    r = _setup()
    assert any(u["ticker"] == "BTC" for u in r["ungraded"])
    assert all(x["ticker"] != "BTC" for x in r["target_book"])  # not force-weighted


def test_per_name_cap_respected():
    r = _setup()
    assert all((x["target_pct"] or 0) <= P.PER_NAME_CAP for x in r["target_book"])


def test_degraded_grade_never_trims_or_exits():
    # a holding whose grade was data-degraded this run (429/thin) must be HELD, not trimmed,
    # even if the degraded composite looks low (the MU-429 artifact, 2026-07-01).
    positions = [{"ticker": "MU", "weight_pct": 8.0}, {"ticker": "NVDA", "weight_pct": 20.0}]
    grades = {
        "MU": {"ticker": "MU", "composite": 42, "grade": "D", "velocity_grade": "F",
               "est_intrinsic_cagr_pct": 5, "finviz_degraded": True, "n_available": 8},
        "NVDA": _grade("NVDA", 95, "A+", "A+", 68),
    }
    P.configure(wealth_module=_Wealth(positions), compounder_module=_Compounder(grades),
                concentration_module=_Conc({"MU": "silicon_chain", "NVDA": "silicon_chain"},
                                           [{"theme": "silicon_chain", "weight_pct": 28.0,
                                             "tickers": ["MU", "NVDA"]}]))
    r = P.portfolio_plan()
    mu = next(x for x in r["target_book"] if x["ticker"] == "MU")
    assert mu["action"] == "hold" and "DEGRADED" in mu["reason"].upper()
    assert "MU" not in [t["ticker"] for t in r["trims"]]


def test_stale_annual_grade_never_trims_or_exits():
    # The SECOND live escape (2026-07-01): grade_basis='stale_annual' with the cyclical
    # override dark fired MU EXIT (F 35.1) off 307-day-old annual data while FMP sat in
    # 429 cooldown. finviz_degraded was False and n_available was full, so the first
    # guard missed it. stale/stale_annual must be held, never trimmed/exited.
    positions = [{"ticker": "MU", "weight_pct": 8.0}, {"ticker": "NVDA", "weight_pct": 20.0}]
    grades = {
        "MU": {"ticker": "MU", "composite": 35.1, "grade": "F", "velocity_grade": "F",
               "est_intrinsic_cagr_pct": 2, "finviz_degraded": False, "n_available": 8,
               "stale": True, "grade_basis": "stale_annual"},
        "NVDA": _grade("NVDA", 95, "A+", "A+", 68),
    }
    P.configure(wealth_module=_Wealth(positions), compounder_module=_Compounder(grades),
                concentration_module=_Conc({"MU": "silicon_chain", "NVDA": "silicon_chain"},
                                           [{"theme": "silicon_chain", "weight_pct": 28.0,
                                             "tickers": ["MU", "NVDA"]}]))
    r = P.portfolio_plan()
    mu = next(x for x in r["target_book"] if x["ticker"] == "MU")
    assert mu["action"] == "hold" and "DEGRADED" in mu["reason"].upper()
    assert "MU" not in [t["ticker"] for t in r["trims"]]
