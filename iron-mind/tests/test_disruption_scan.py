"""Forward disruption / thesis-fragility (2026-07-01). Locks the honesty contract:
fragility_level is set ONLY by observed data signals (never by the opinion vectors);
a curated structural vector flips to 'signal_present' only when a data signal
corroborates it; a clean compounder reads NONE; an ungradeable name still lists its
structural vectors as watch-items. Compounder/Bloodhound/concentration stubbed.
"""
from __future__ import annotations
import iron_mind_disruption as D


class _Comp:
    def __init__(self, res): self._res = res
    def compounder_score(self, tk, *a, **k): return self._res


class _BH:
    def __init__(self, v): self._v = v
    def capex_bloodhound(self, tk):
        return {"ok": True, "verdict": self._v, "leading_flag": self._v in ("BLEEDING_MOAT", "CAPITAL_INTENSITY_WARNING"),
                "intensity_rise_pp": 12, "roic_fall_pp": -30}


class _Conc:
    def __init__(self, theme): self._t = theme
    def _theme_for(self, tk): return self._t


def _score(grade="A+", vel="A+", dur="A+", gm_slope=1.0, growth=40.0):
    return {"grade": grade, "velocity_grade": vel, "durability_grade": dur,
            "velocity": {"realized_growth_pct": growth},
            "scores": {"pricing_power": {"value": {"slope_pp_per_yr": gm_slope}}}}


def _cfg(score_res, bh="BUILDING", theme="AI_SEMIS"):
    D.configure(compounder_module=_Comp(score_res), bloodhound_module=_BH(bh),
                concentration_module=_Conc(theme))


def test_clean_compounder_reads_none():
    _cfg(_score(dur="A+", gm_slope=1.2, growth=45), bh="BUILDING")
    r = D.disruption_scan("NVDA")
    assert r["ok"] and r["fragility_level"] == "NONE"
    # NVDA still has structural vectors, all as 'watch' (nothing corroborated)
    assert r["structural_vectors"] and all(v["status"] == "watch" for v in r["structural_vectors"])


def test_observed_signals_set_the_level_not_opinion():
    # margin eroding + growth stalling + non-durable = HIGH (3 observed signals)
    _cfg(_score(dur="C", gm_slope=-1.5, growth=3.0), bh="BUILDING")
    r = D.disruption_scan("NVDA")
    assert r["fragility_level"] == "HIGH"
    kinds = {o["signal"] for o in r["observed_signals"]}
    assert {"gm_erosion", "growth_stall", "non_durable"} <= kinds


def test_vector_flips_to_signal_present_only_when_corroborated():
    # NVDA's top vector keys on gm_erosion; supply eroding margin -> it must corroborate
    _cfg(_score(dur="A", gm_slope=-2.0, growth=30), bh="BUILDING")
    r = D.disruption_scan("NVDA")
    assert any(v["status"] == "signal_present" for v in r["structural_vectors"])
    # and the corroborated one sorts first
    assert r["structural_vectors"][0]["status"] == "signal_present"


def test_bloodhound_bleed_is_an_observed_signal():
    _cfg(_score(dur="A", gm_slope=1.0, growth=30), bh="BLEEDING_MOAT", theme="AI_SOFTWARE_HYPERSCALER")
    r = D.disruption_scan("MSFT")
    assert any(o["signal"] == "capex_bleed" for o in r["observed_signals"])
    assert r["fragility_level"] in ("LOW", "ELEVATED", "HIGH")


def test_theme_fallback_for_unmapped_ticker():
    _cfg(_score(), bh="BUILDING", theme="PAYMENTS")
    r = D.disruption_scan("V")   # not in by-ticker map -> theme vectors
    assert r["structural_vectors"] and "rails" in r["structural_vectors"][0]["threat"].lower()


def test_ungradeable_name_still_lists_watch_vectors():
    _cfg({"_error": "no data"}, bh="BUILDING", theme="AI_SEMIS")
    r = D.disruption_scan("NVDA")
    assert r["ok"] and r["fragility_level"] == "NONE"     # no observed data -> no level
    assert r["structural_vectors"] and r["what_to_watch"]  # but threats still surfaced
