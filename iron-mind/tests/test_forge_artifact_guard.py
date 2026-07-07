"""Forge DCF artifact guard (Law 18 fusion). A Forge deep discount is REAL only if
its assumed growth is one the business has shown; otherwise it's an ARTIFACT (the
ZTS/QCOM 22-25%-vs-7-8% trap). Validates against our realized 5y FCF CAGR; fail-open.
"""
from __future__ import annotations
import iron_mind_forge as F
import iron_mind_valuation as VAL


def _set_realized(monkeypatch, realized):
    if realized is None:
        monkeypatch.setattr(VAL, "reverse_dcf", lambda tk, **k: {"_error": "foreign/neg-FCF"})
    else:
        monkeypatch.setattr(VAL, "reverse_dcf",
                            lambda tk, **k: {"historical_fcf_cagr_5y_pct": realized})


def test_artifact_when_implied_far_above_realized(monkeypatch):
    _set_realized(monkeypatch, 8.0)
    r = F.forge_valuation_check("ZTS", 24.0, forge_discount_pct=90)
    assert r["verdict"] == "ARTIFACT"
    assert r["realized_fcf_cagr_pct"] == 8.0 and r["forge_implied_growth_pct"] == 24.0
    assert r["forge_discount_pct"] == 90.0


def test_real_when_implied_near_realized(monkeypatch):
    _set_realized(monkeypatch, 10.0)
    assert F.forge_valuation_check("AAA", 12.0)["verdict"] == "REAL"


def test_stretched_band(monkeypatch):
    _set_realized(monkeypatch, 9.0)
    assert F.forge_valuation_check("BBB", 16.0)["verdict"] == "STRETCHED"


def test_negative_fcf_growth_is_artifact(monkeypatch):
    _set_realized(monkeypatch, -3.0)
    assert F.forge_valuation_check("CCC", 10.0)["verdict"] == "ARTIFACT"


def test_failopen_unknown_when_unmeasurable(monkeypatch):
    _set_realized(monkeypatch, None)
    r = F.forge_valuation_check("TSM", 20.0)
    assert r["verdict"] == "UNKNOWN" and r["realized_fcf_cagr_pct"] is None


def test_bad_input_errors_cleanly(monkeypatch):
    assert F.forge_valuation_check("X", "not-a-number").get("_error")


def test_tool_registered():
    assert "forge_valuation_check" in F.FORGE_TOOL_IMPLS
    assert set(F.FORGE_TOOL_IMPLS) == {s["name"] for s in F.FORGE_TOOL_SCHEMAS}
