"""Law 18 price tag on the add-engine 'quality on sale' report.

Locks that an add annotated 'priced for perfection' surfaces the LAW18 scale-don't-
lump tag in the human ping, and that a missing/unavailable valuation renders clean.
"""
from __future__ import annotations
import iron_mind_add_engine as AE


def test_report_surfaces_law18_tag(monkeypatch):
    monkeypatch.setattr(AE, "scan_add_candidates", lambda **k: {
        "ok": True, "scanned": 40,
        "add_candidates": [
            {"ticker": "AAA", "drawdown_pct": 18.0, "composite": 95.0, "grade": "A+",
             "thesis_state": "intact", "conviction": "STRONG",
             "valuation": {"verdict": "PRICED FOR PERFECTION", "implied_fcf_cagr_pct": 39.0}},
            {"ticker": "BBB", "drawdown_pct": 16.0, "composite": 78.0, "grade": "B+",
             "thesis_state": "intact", "conviction": "normal",
             "valuation": "unavailable"},
        ],
        "frozen": [], "avoid": [],
        "thresholds": {"min_composite": 65, "min_drawdown_pct": 8},
        "regime": None,
    })
    rep = AE.add_candidates_report()
    body = "\n".join(rep["lines"]) if isinstance(rep.get("lines"), list) else str(rep)
    assert "AAA" in body and "LAW18" in body and "scale" in body.lower()
    # the unavailable-valuation add renders without a tag and without crashing
    assert "BBB" in body
