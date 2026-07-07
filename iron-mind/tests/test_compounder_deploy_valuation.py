"""Law 18 advisory annotation on compounder_deploy.

Locks: every holding carries a `valuation`, the summary counts, the priced-for-
perfection note renders, and a raising/stale reverse-DCF FAILS OPEN (annotated
"unavailable") -- the annotation never changes sizing/selection or breaks the plan.
"""
from __future__ import annotations
import iron_mind_compounder as C
import iron_mind_valuation as VAL


def _setup(monkeypatch, val_fn):
    monkeypatch.setattr(C, "compounder_rank", lambda **k: {"top": [
        {"ticker": "AAA", "composite": 92.0, "grade": "A+"},
        {"ticker": "BBB", "composite": 80.0, "grade": "A"},
        {"ticker": "CCC", "composite": 70.0, "grade": "B+"},
    ]})

    class _FakeFin:
        @staticmethod
        def reconcile_price(t, max_delta_pct=1.5):
            return {"agreed_price": 100.0, "verdict": "AGREE"}
    monkeypatch.setattr(C, "FIN", _FakeFin)
    monkeypatch.setattr(VAL, "reverse_dcf", val_fn)


def test_holdings_annotated_and_note_renders(monkeypatch):
    def val_fn(tk):
        return {
            "AAA": {"verdict": "PRICED FOR PERFECTION", "implied_fcf_cagr_pct": 38.0,
                    "historical_fcf_cagr_5y_pct": 20.0},
            "BBB": {"verdict": "FAIRLY PRICED", "implied_fcf_cagr_pct": 12.0,
                    "historical_fcf_cagr_5y_pct": 11.0},
            "CCC": {"_error": "insufficient FCF history for CCC"},
        }[tk.upper()]
    _setup(monkeypatch, val_fn)

    r = C.compounder_deploy(10000.0, n_positions=3, crypto_alloc_pct=0.0)
    assert r["ok"], r
    vals = {h["ticker"]: h.get("valuation") for h in r["holdings"]}
    assert isinstance(vals["AAA"], dict) and "PERFECTION" in vals["AAA"]["verdict"]
    assert isinstance(vals["BBB"], dict) and "FAIR" in vals["BBB"]["verdict"].upper()
    assert vals["CCC"] == "unavailable"                       # fail-open on _error
    assert r["valuation_summary"]["perfection"] == 1
    assert r["valuation_summary"]["fair"] == 1
    assert r["valuation_summary"]["unavailable"] == 1
    assert "LAW 18 PRICE CHECK" in r["rendered"] and "AAA" in r["rendered"]


def test_reverse_dcf_raising_fails_open(monkeypatch):
    def boom(tk):
        raise RuntimeError("valuation backend down")
    _setup(monkeypatch, boom)
    r = C.compounder_deploy(10000.0, n_positions=3, crypto_alloc_pct=0.0)
    assert r["ok"], r
    # every holding annotated unavailable; plan still built, no perfection note
    assert all(h.get("valuation") == "unavailable" for h in r["holdings"])
    assert r["valuation_summary"]["unavailable"] == 3
    assert "LAW 18 PRICE CHECK" not in r["rendered"]
