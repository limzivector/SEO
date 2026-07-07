"""Law 19 steward gate — deterministic capital-allocation (share-count) signal.

Locks: buyback->STRONG, flat->SOUND, creep->DILUTIVE, heavy->WEAK; split artifact
and thin history fail-open to UNKNOWN; the buy gate flags WEAK only, never blocks,
and never touches sells.
"""
from __future__ import annotations
import iron_mind_steward as S


class _Fin:
    def __init__(self, series):
        self.series = series   # latest-first diluted-share counts

    def fmp_capital_allocation(self, tk, years=5):
        return {"years": [{"diluted_shares": s} for s in self.series]}


def _verdict(series):
    return S.steward_check("X", fin_module=_Fin(series))["verdict"]


def test_classification_bands():
    assert _verdict([900, 950, 1000, 1050, 1100]) == "STRONG STEWARD"   # buyback
    assert _verdict([1000, 1000, 1005, 1010, 1010]) == "SOUND STEWARD"  # flat
    assert _verdict([1120, 1080, 1040, 1010, 1000]) == "DILUTIVE"       # ~3%/yr
    assert _verdict([1500, 1300, 1150, 1050, 1000]) == "WEAK STEWARD"   # heavy


def test_failopen_split_and_thin():
    assert _verdict([10000, 1000, 1000, 1000, 1000]) == "UNKNOWN"  # split artifact
    assert _verdict([1000, 1000]) == "UNKNOWN"                     # thin history


def test_gate_flags_weak_only_never_blocks_never_touches_sells():
    def chk(t):
        return S.steward_check(t, fin_module=_Fin(
            [1500, 1300, 1150, 1050, 1000] if t == "WEAK" else [900, 1000, 1050, 1100, 1150]))
    orders = [{"side": "buy", "ticker": "WEAK"},
              {"side": "buy", "ticker": "GOOD"},
              {"side": "sell", "ticker": "SELLME"}]
    kept, flagged = S.steward_gate(orders, check_fn=chk)
    assert len(kept) == 3                       # nothing blocked
    assert [t for t, _ in flagged] == ["WEAK"]  # only the diluter flagged
    # buys annotated, sells untouched
    byt = {o["ticker"]: o for o in kept}
    assert byt["WEAK"]["_steward"] == "WEAK STEWARD"
    assert byt["GOOD"]["_steward"] == "STRONG STEWARD"
    assert "_steward" not in byt["SELLME"]


def test_check_failopen_on_error():
    class _Boom:
        def fmp_capital_allocation(self, tk, years=5):
            raise RuntimeError("data down")
    r = S.steward_check("X", fin_module=_Boom())
    assert r.get("_error")        # surfaced as error -> gate treats as unavailable (fail-open)
