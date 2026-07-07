"""Read-clients for the Forge's 6/28 integration endpoints: forge_assumptions
(GET /api/forge/assumptions) + forge_duo (GET /api/duo, the 3-way contest), and the
forge_valuation_check auto-fetch loop they close. Pure/stubbed — no network.
"""
from __future__ import annotations
import iron_mind_forge as F


def test_forge_assumptions_parses(monkeypatch):
    monkeypatch.setattr(F, "_query_forge", lambda ep, **k: {
        "ok": True, "data": {"ticker": "NVDA", "discount_rate": 0.12, "terminal_growth": 0.03,
                             "implied_growth_pct": 31.0, "discount_pct": -29.8,
                             "fair_value_basis": "DCF+multiples blend"}})
    a = F.forge_assumptions("nvda")
    assert a["ok"] and a["ticker"] == "NVDA"
    assert a["discount_rate"] == 0.12 and a["implied_growth_pct"] == 31.0
    assert a["source"] == "the_forge"   # tagged untrusted


def test_forge_assumptions_fail_closed(monkeypatch):
    monkeypatch.setattr(F, "_query_forge", lambda ep, **k: {"ok": False, "error": "box down"})
    a = F.forge_assumptions("NVDA")
    assert a["ok"] is False and "box down" in a["error"]


def test_forge_duo_board_and_single(monkeypatch):
    board = {"agree_rate": 7.7, "scorecard": {}, "contest": [
        {"ticker": "NVDA", "im_stance": "HOLD", "duo_stance": "HOLD"},
        {"ticker": "DECK", "im_stance": "ADD", "duo_stance": "SPLIT"}],
        "convergence": [], "divergence": [],
        "states": {"NVDA": {"state": "PARTIAL"}, "DECK": {"state": "SPLIT"}}}
    monkeypatch.setattr(F, "_query_forge", lambda ep, **k: {"ok": True, "data": board})
    full = F.forge_duo()
    assert full["ok"] and full["agree_rate"] == 7.7 and len(full["contest"]) == 2
    one = F.forge_duo("DECK")
    assert one["found"] and one["row"]["duo_stance"] == "SPLIT"
    assert one["state"]["state"] == "SPLIT"


def test_valuation_check_autofetches_assumptions(monkeypatch):
    # No growth passed -> pulls it from forge_assumptions; realized stubbed low -> ARTIFACT.
    monkeypatch.setattr(F, "forge_assumptions",
                        lambda tk: {"ok": True, "implied_growth_pct": 25.0, "discount_pct": 80.0})
    import iron_mind_valuation as V
    monkeypatch.setattr(V, "reverse_dcf",
                        lambda tk: {"historical_fcf_cagr_5y_pct": 7.0})
    r = F.forge_valuation_check("DECK")   # growth auto-fetched
    assert r["verdict"] == "ARTIFACT"
    assert r["forge_implied_growth_pct"] == 25.0
    assert r["forge_discount_pct"] == 80.0   # discount auto-pulled too


def test_valuation_check_unknown_when_assumptions_null(monkeypatch):
    monkeypatch.setattr(F, "forge_assumptions",
                        lambda tk: {"ok": True, "implied_growth_pct": None})
    r = F.forge_valuation_check("NVDA")
    assert r["verdict"] == "UNKNOWN" and r["forge_implied_growth_pct"] is None


def test_overvalued_name_is_not_an_artifact(monkeypatch):
    # The LLY case (found 6/28): name is OVERVALUED (negative discount), so high implied
    # growth confirms a premium, not a fake bargain. Must NOT return ARTIFACT.
    monkeypatch.setattr(F, "forge_assumptions",
                        lambda tk: {"ok": True, "implied_growth_pct": 41.8, "discount_pct": -84.0})
    import iron_mind_valuation as V
    monkeypatch.setattr(V, "reverse_dcf", lambda tk: {"historical_fcf_cagr_5y_pct": 10.3})
    r = F.forge_valuation_check("LLY")
    assert r["verdict"] == "NOT_A_DISCOUNT"
    assert r["forge_discount_pct"] == -84.0
