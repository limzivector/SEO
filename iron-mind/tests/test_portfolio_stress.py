"""Portfolio tail-stress engine (2026-07-01). Locks: scenarios produce sane drawdowns, the AI
complex drives the AI scenarios, memory names take the memory-cycle hit, quality dampens, and an
ungradeable name still gets its cluster shock (no coverage-hidden risk). Sources stubbed.
"""
from __future__ import annotations
import iron_mind_stress as S


class _Wealth:
    def __init__(self, positions): self._p = positions
    def get_household(self): return {"ok": True, "positions": self._p}


class _Compounder:
    CYCLICAL_NAMES = {"MU"}
    def __init__(self, g): self._g = g
    def compounder_score_batch(self, tickers, fresh=False):
        return {"grades": [self._g[t] for t in tickers if t in self._g]}


class _Conc:
    def __init__(self, themes): self._t = themes
    def _theme_for(self, tk): return self._t.get(tk.upper(), "UNCLASSIFIED")


def _g(tk, comp, vel, cagr):
    return {"ticker": tk, "composite": comp, "velocity_grade": vel, "est_intrinsic_cagr_pct": cagr}


def _setup(positions, grades, themes):
    S.configure(wealth_module=_Wealth(positions), compounder_module=_Compounder(grades),
                concentration_module=_Conc(themes))
    return S.portfolio_stress()


def _ai_book():
    positions = [{"ticker": "NVDA", "weight_pct": 40.0}, {"ticker": "MU", "weight_pct": 20.0},
                 {"ticker": "MELI", "weight_pct": 20.0}, {"ticker": "BTC", "weight_pct": 20.0}]
    grades = {"NVDA": _g("NVDA", 95, "A+", 68), "MU": _g("MU", 81, "A+", 46),
              "MELI": _g("MELI", 90, "A+", 32)}   # BTC ungraded on purpose
    themes = {"NVDA": "AI_SEMIS", "MU": "AI_SEMIS", "MELI": "ECOMMERCE_INTL", "BTC": "CRYPTO"}
    return _setup(positions, grades, themes)


def test_runs_and_shapes():
    r = _ai_book()
    assert r["ok"] and r["scenarios"] and r["worst_case"]
    assert all(s["est_drawdown_pct"] < 0 for s in r["scenarios"])


def test_ai_complex_weight_and_share():
    r = _ai_book()
    assert r["ai_complex_weight_pct"] == 60.0   # NVDA+MU
    tw = next(s for s in r["scenarios"] if s["scenario"] == "taiwan_export_shock")
    assert tw["ai_complex_share_of_drawdown_pct"] >= 50   # semis dominate the Taiwan hit


def test_memory_scenario_hits_memory_name_hardest():
    r = _ai_book()
    mem = next(s for s in r["scenarios"] if s["scenario"] == "memory_cycle_rollover")
    top = mem["top_contributors"][0]
    assert top["ticker"] == "MU" and top["shock_pct"] <= -30   # memory shock lands on MU


def test_quality_dampens_drawdown():
    # same cluster + weight, different quality -> the fortress draws down less (smaller magnitude)
    hi = _setup([{"ticker": "AAA", "weight_pct": 100.0}], {"AAA": _g("AAA", 98, "B", 12)},
                {"AAA": "AI_SEMIS"})
    lo = _setup([{"ticker": "BBB", "weight_pct": 100.0}], {"BBB": _g("BBB", 66, "B", 12)},
                {"BBB": "AI_SEMIS"})
    hp = next(s for s in hi["scenarios"] if s["scenario"] == "ai_capex_pause")["est_drawdown_pct"]
    lp = next(s for s in lo["scenarios"] if s["scenario"] == "ai_capex_pause")["est_drawdown_pct"]
    assert hp > lp   # hi-quality drawdown is less negative


def test_ungraded_name_still_shocked():
    # BTC has no grade but must still contribute its CRYPTO cluster shock (risk not hidden)
    r = _ai_book()
    ro = next(s for s in r["scenarios"] if s["scenario"] == "broad_riskoff")
    tickers_hit = [c["ticker"] for c in ro["top_contributors"]]
    assert "BTC" in tickers_hit
