"""Law 20 — time arbitrage (DEFENSE rail). Bare volatility sell reasons normalize onto the
prohibited panic/drawdown/market_timing tokens (the forced-seller block), while genuine
thesis-break prose still passes. This is where Law 20 is actually ENFORCED (iron_mind_thesis).

(The old iron_mind_time_arbitrage 'offense' annotation module was a ghost — built, tested,
but never wired into any decision surface; deleted 2026-07-02. Law 20 lives here.)
"""
from __future__ import annotations
import iron_mind_thesis as TH


def test_volatility_reasons_now_prohibited():
    prohibited = set(TH.get_ips().get("prohibited_sell_reasons", []))
    for raw in ("volatility", "correction", "pullback", "selloff", "crash",
                "fear", "scared", "red day", "its down", "price dropped",
                "bear market", "down a lot"):
        norm = TH._normalize_sell_reason(raw)
        assert norm in prohibited, f"{raw!r} -> {norm!r} not prohibited"


def test_real_thesis_break_prose_still_passes():
    # prose that merely MENTIONS a correction must NOT be blocked (exact-token only)
    norm = TH._normalize_sell_reason("thesis broke: moat collapsed during the correction")
    assert norm not in set(TH.get_ips().get("prohibited_sell_reasons", []))
