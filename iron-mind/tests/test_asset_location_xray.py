"""Asset-location X-ray (2026-07-01) — the max-growth-at-33 tax lever. Locks:
velocity-weighted per-account CAGR, the ZERO-TAX Roth-internal upgrade, the
next-Roth-dollar target, and the doctrine guards (never a taxable relocation
sale; degraded grades never weight a verdict). Sources stubbed."""
from __future__ import annotations
import iron_mind_tax_rotation as TR


class _W:
    def __init__(self, positions): self._p = positions
    def get_portfolio(self): return {"ok": True, "positions": self._p}


class _C:
    def __init__(self, g): self._g = g
    def compounder_score_batch(self, tickers, fresh=False):
        return {"grades": [self._g[t] for t in tickers if t in self._g]}


def _g(tk, comp, cagr, vel="A", degraded=False):
    d = {"ticker": tk, "composite": comp, "grade": "A" if comp >= 85 else "B",
         "velocity_grade": vel, "est_intrinsic_cagr_pct": cagr}
    if degraded:
        d["finviz_degraded"] = True
    return d


def _pos(tk, price, splits):
    return {"ticker": tk, "current_price": price,
            "accounts": [{"type": t, "shares": sh} for t, sh in splits]}


def _setup(positions, grades):
    TR.configure(wealth_module=_W(positions), compounder_module=_C(grades))
    return TR.asset_location_xray()


def test_slow_roth_fast_taxable_surfaces_zero_tax_upgrade():
    positions = [
        _pos("KO", 60.0, [("roth_ira", 100)]),        # slow name parked in the Roth
        _pos("NVDA", 150.0, [("taxable", 100)]),       # fastest name sits taxable
    ]
    grades = {"KO": _g("KO", 70, 6, vel="F"), "NVDA": _g("NVDA", 95, 68, vel="A+")}
    r = _setup(positions, grades)
    assert r["ok"]
    rot = r["roth_internal_rotation"]
    assert rot and rot["sell_in_roth"] == "KO" and rot["buy_in_roth"] == "NVDA"
    assert "ZERO tax" in rot["note"]
    # doctrine: output must never propose selling the TAXABLE lot to relocate
    import json
    blob = json.dumps(r)
    assert "sell_in_taxable" not in blob


def test_next_roth_dollar_is_fastest_quality_name():
    positions = [_pos("NVDA", 150.0, [("taxable", 10)]),
                 _pos("MU", 100.0, [("taxable", 10)])]
    grades = {"NVDA": _g("NVDA", 95, 68), "MU": _g("MU", 40, 90)}   # MU fast but F-quality
    r = _setup(positions, grades)
    assert r["next_roth_dollar"]["ticker"] == "NVDA", "quality floor must gate the target"


def test_degraded_grade_never_weights_location():
    positions = [_pos("NVDA", 150.0, [("roth_ira", 10)])]
    grades = {"NVDA": _g("NVDA", 95, 68, degraded=True)}
    r = _setup(positions, grades)
    assert r["ok"]
    assert r["accounts"]["roth"]["weighted_est_cagr_pct"] is None
    assert r["next_roth_dollar"] is None


def test_agentic_sleeve_excluded():
    positions = [_pos("BKNG", 5000.0, [("agentic", 2)]),
                 _pos("NVDA", 150.0, [("taxable", 10)])]
    grades = {"NVDA": _g("NVDA", 95, 68), "BKNG": _g("BKNG", 95, 33)}
    r = _setup(positions, grades)
    tickers = [h["ticker"] for h in r["accounts"]["taxable"]["holdings"]] + \
              [h["ticker"] for h in r["accounts"]["roth"]["holdings"]]
    assert "BKNG" not in tickers, "the trader-owned sleeve is never location-advised"


def test_contribution_nudge_never_states_a_limit():
    positions = [_pos("NVDA", 150.0, [("taxable", 10)])]
    r = _setup(positions, {"NVDA": _g("NVDA", 95, 68)})
    joined = " ".join(r["notes"])
    assert "custodian" in joined
    import re
    assert not re.search(r"\$\s?\d{1,2},?\d{3}", joined), \
        "never fabricate a contribution limit — that's the custodian/CPA's number"
