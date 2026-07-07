"""Weekly board activation (2026-07-01): the Monday digest now carries DISCOVERY
(unheld growth leaders) + the held-book FRAGILITY sweep — the two newest engines
run on their own, not pull-only. Locks the honesty guards too."""
from __future__ import annotations
import iron_mind_compounder as C
import iron_mind_disruption as D


def _rank(holdings_known=True):
    return {
        "as_of": "2026-07-01T07:00:00", "universe_size": 1500, "passed_floor_count": 40,
        "top": [{"ticker": "ANET", "composite": 96.2, "grade": "A+"}],
        "portfolio_scores": [{"ticker": "NVDA", "composite": 95.0, "grade": "A+"}],
        "unheld_growth_leaders": [
            {"ticker": "ABX", "grade": "B", "velocity_grade": "A+",
             "durability_grade": "C", "est_intrinsic_cagr_pct": 41.0, "growth_score": 52.5}],
        "holdings_known": holdings_known, "errors": [],
    }


def test_digest_carries_discovery_section():
    d = C._format_weekly_digest(_rank(), {}, None)
    assert "Discovery — fastest durable compounders NOT in the book:" in d
    assert "ABX" in d and "~41%/yr" in d


def test_discovery_hidden_when_holdings_unknown():
    d = C._format_weekly_digest(_rank(holdings_known=False), {}, None)
    assert "Discovery" not in d   # can't claim 'not in the book' without the book


def test_digest_carries_fragility_watch():
    frag = {"ok": True, "scanned": 20, "errors": 0, "elevated": [
        {"ticker": "MELI", "level": "ELEVATED", "signals": ["non_durable"],
         "corroborated": ["E-commerce + fintech competition / FX"]}]}
    d = C._format_weekly_digest(_rank(), {}, frag)
    assert "Fragility watch (held book):" in d and "MELI" in d and "CONFIRMED:" in d


def test_fragility_all_clear_and_unavailable_are_distinct():
    clear = C._format_weekly_digest(_rank(), {}, {"ok": True, "scanned": 20, "errors": 0, "elevated": []})
    assert "no elevated fragility across 20 held names" in clear
    dark = C._format_weekly_digest(_rank(), {}, {"ok": True, "scanned": 0, "errors": 5, "elevated": []})
    assert "sweep unavailable" in dark   # 0 scanned must NEVER read as all-clear


def test_fragility_sweep_tolerates_errors():
    # disruption_scan absorbs a failing compounder BY DESIGN (name still scans,
    # vectors watch-only, no observed signals) -> sweep completes, nothing elevated,
    # and a broken grader can never fabricate a signal or a panic.
    class _Boom:
        def compounder_score(self, tk, *a, **k): raise RuntimeError("down")
    D.configure(compounder_module=_Boom())
    r = D.fragility_sweep(["NVDA", "TSM"])
    assert r["ok"] and r["scanned"] == 2 and r["elevated"] == []
