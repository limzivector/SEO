"""Tests for the LAW 18 price gate on the autonomous trader (iron_mind_trader.valuation_gate).

Law 18 (price is co-equal with quality) demands a deterministic margin-of-safety rail on
the BUY side: the autonomous engine must never INITIATE a buy at a price the reverse-DCF
says prices in unsustainable growth -- but it must NEVER block a name it can't price
(foreign non-USD filers, negative-FCF inflections, stale data) and NEVER touch a sell
(price gates ENTRY, never the exit of an intact winner). These tests pin exactly that:
hard-block the absurd, soft-flag the merely-expensive, fail OPEN on no-data, sells free.
Pure functions, no network -- val_fn is injected, same pattern as quality_gate's score_fn.
"""
from __future__ import annotations
import importlib
import iron_mind_trader as TR

importlib.reload(TR)


def _buy(ticker, notional=3000, sector="software", lens=None):
    o = {"ticker": ticker, "side": "buy", "notional": notional, "sector": sector,
         "thesis": "solid", "outperform_prob": 0.6, "horizon_days": 180}
    if lens is not None:
        o["lens"] = lens
    return o


# A reverse_dcf-shaped verdict dict, keyed by ticker. None => val_fn returns None
# (transient miss). Use the real verdict strings the valuation module emits.
def _val(table):
    def _v(tk):
        return table.get(str(tk).upper())
    return _v


_EXTREME = {"verdict": "EXTREME — implied growth > 40%/yr unsustainable",
            "implied_fcf_cagr_pct": ">40.0", "evidence": "price implies >40%/yr for 10y"}
_PERFECTION = {"verdict": "PRICED FOR PERFECTION — implied growth materially exceeds historical",
               "implied_fcf_cagr_pct": 28.0, "evidence": "implied 28% vs historical 12%"}
_FAIR = {"verdict": "FAIRLY PRICED — implied growth near historical",
         "implied_fcf_cagr_pct": 11.0, "evidence": "implied 11% vs historical 12%"}
_DISCOUNT = {"verdict": "DEEP DISCOUNT — implied growth < -10%/yr",
             "implied_fcf_cagr_pct": "<-10.0", "evidence": "tape implies a declining business"}
_DOUBTS = {"verdict": "MARKET DOUBTS — implied growth materially below historical",
           "implied_fcf_cagr_pct": 3.0, "evidence": "implied 3% vs historical 12%"}


# ---- HARD BLOCK: the absurd price (no margin of safety at any story) ------------------
def test_extreme_overvaluation_hard_blocks_plain_buy():
    kept, killed, flagged = TR.valuation_gate([_buy("ZZZ")], val_fn=_val({"ZZZ": _EXTREME}))
    assert kept == [] and len(killed) == 1 and not flagged
    assert killed[0][0] == "ZZZ" and "margin-of-safety" in killed[0][1].lower()
    print("PASS test_extreme_overvaluation_hard_blocks_plain_buy")


def test_extreme_via_implied_string_alone_blocks():
    # Even if the verdict string were absent, an implied ">40.0" is the unsustainable read.
    v = {"verdict": "", "implied_fcf_cagr_pct": ">40.0", "evidence": "x"}
    kept, killed, _ = TR.valuation_gate([_buy("ZZZ")], val_fn=_val({"ZZZ": v}))
    assert kept == [] and killed and killed[0][0] == "ZZZ"
    print("PASS test_extreme_via_implied_string_alone_blocks")


# ---- CYCLICAL / SPECIAL-SIT: trough FCF distorts -> flag, never hard-block ------------
def test_extreme_on_cyclical_lens_is_flagged_not_blocked():
    kept, killed, flagged = TR.valuation_gate([_buy("MU", lens="deep cyclical memory")],
                                              val_fn=_val({"MU": _EXTREME}))
    assert len(kept) == 1 and not killed and len(flagged) == 1
    assert flagged[0][0] == "MU" and "Cyclical Trap" in flagged[0][1]
    assert kept[0].get("_valuation_warning")
    print("PASS test_extreme_on_cyclical_lens_is_flagged_not_blocked")


def test_extreme_on_special_situation_lens_is_flagged_not_blocked():
    o = _buy("SPNF", lens="spin-off catalyst")
    kept, killed, flagged = TR.valuation_gate([o], val_fn=_val({"SPNF": _EXTREME}))
    assert len(kept) == 1 and not killed and len(flagged) == 1
    print("PASS test_extreme_on_special_situation_lens_is_flagged_not_blocked")


# ---- SOFT FLAG: priced-for-perfection is kept (Law 18 steers, never vetoes a winner) --
def test_priced_for_perfection_is_kept_and_flagged():
    kept, killed, flagged = TR.valuation_gate([_buy("NVDA")], val_fn=_val({"NVDA": _PERFECTION}))
    assert len(kept) == 1 and not killed and len(flagged) == 1
    assert flagged[0][0] == "NVDA" and kept[0].get("_valuation_warning")
    print("PASS test_priced_for_perfection_is_kept_and_flagged")


# ---- CLEAN: a margin of safety exists -> kept, no flag --------------------------------
def test_fairly_priced_passes_clean():
    kept, killed, flagged = TR.valuation_gate([_buy("KO")], val_fn=_val({"KO": _FAIR}))
    assert len(kept) == 1 and not killed and not flagged and kept[0].get("_valuation") == "ok"
    print("PASS test_fairly_priced_passes_clean")


def test_deep_discount_and_market_doubts_pass_clean():
    kept, killed, flagged = TR.valuation_gate(
        [_buy("CHEAP"), _buy("DOUBT")], val_fn=_val({"CHEAP": _DISCOUNT, "DOUBT": _DOUBTS}))
    assert len(kept) == 2 and not killed and not flagged
    print("PASS test_deep_discount_and_market_doubts_pass_clean")


# ---- FAIL-OPEN: a name the reverse-DCF can't price is NEVER blocked -------------------
def test_failopen_on_error_verdict_keeps_buy():
    # Non-USD foreign filer / negative-FCF case: reverse_dcf returns an _error sentinel.
    err = {"_error": "insufficient FCF history for TSM", "ticker": "TSM"}
    kept, killed, flagged = TR.valuation_gate([_buy("TSM")], val_fn=_val({"TSM": err}))
    assert len(kept) == 1 and not killed and kept[0].get("_valuation") == "unavailable"
    print("PASS test_failopen_on_error_verdict_keeps_buy")


def test_failopen_on_stale_verdict_keeps_buy():
    stale = {"verdict": "FAIRLY PRICED — ...", "stale": True, "data_as_of": "2023-01-01"}
    kept, killed, _ = TR.valuation_gate([_buy("OLD")], val_fn=_val({"OLD": stale}))
    # 2026-07-04 (Alex-approved): stale is SURFACED ("stale" + loud warning), never blurred
    # into "unavailable" -- the buy is still KEPT (price doesn't gate what it can't price).
    assert len(kept) == 1 and not killed and kept[0].get("_valuation") == "stale"
    assert "STALE" in kept[0].get("_valuation_warning", "")
    print("PASS test_failopen_on_stale_verdict_keeps_buy")


def test_failopen_on_none_keeps_buy():
    # A transient data/network miss -> val_fn returns None -> fail OPEN (no block).
    kept, killed, _ = TR.valuation_gate([_buy("MISS")], val_fn=_val({"MISS": None}))
    assert len(kept) == 1 and not killed
    print("PASS test_failopen_on_none_keeps_buy")


def test_failopen_when_val_fn_raises():
    def _boom(_tk):
        raise RuntimeError("valuation subsystem down")
    kept, killed, _ = TR.valuation_gate([_buy("BOOM")], val_fn=_boom)
    assert len(kept) == 1 and not killed   # a raising reader must never halt buying
    print("PASS test_failopen_when_val_fn_raises")


# ---- BOUNDARY: price never touches a sell, never nukes the batch ----------------------
def test_sell_is_never_price_gated():
    sell = {"ticker": "NVDA", "side": "sell", "shares": 10}
    kept, killed, flagged = TR.valuation_gate([sell], val_fn=_val({"NVDA": _EXTREME}))
    assert kept == [sell] and not killed and not flagged   # Law 18: price gates ENTRY only
    print("PASS test_sell_is_never_price_gated")


def test_drops_only_the_overpriced_buy_keeps_the_rest():
    orders = [_buy("ZZZ"),                                   # EXTREME -> dropped
              _buy("KO"),                                    # fairly priced -> kept
              {"ticker": "OLD", "side": "sell", "shares": 5}]  # sell -> kept
    kept, killed, _ = TR.valuation_gate(
        orders, val_fn=_val({"ZZZ": _EXTREME, "KO": _FAIR}))
    assert {o["ticker"] for o in kept} == {"KO", "OLD"}
    assert [k[0] for k in killed] == ["ZZZ"]
    print("PASS test_drops_only_the_overpriced_buy_keeps_the_rest")


# ---- KILL-SWITCH: one line disables the rail entirely (two-key to change) -------------
def test_disabled_flag_bypasses_gate(monkeypatch):
    monkeypatch.setattr(TR, "VALUATION_GATE_ENABLED", False)
    kept, killed, flagged = TR.valuation_gate([_buy("ZZZ")], val_fn=_val({"ZZZ": _EXTREME}))
    assert len(kept) == 1 and not killed and not flagged   # rail off -> nothing blocked
    print("PASS test_disabled_flag_bypasses_gate")


if __name__ == "__main__":
    # Standalone runner (no pytest needed): exercises every case, monkeypatch shimmed.
    import sys

    class _MP:
        def __init__(self):
            self._undo = []
        def setattr(self, obj, name, val):
            self._undo.append((obj, name, getattr(obj, name)))
            setattr(obj, name, val)
        def undo(self):
            for obj, name, val in reversed(self._undo):
                setattr(obj, name, val)
            self._undo = []

    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        mp = _MP()
        try:
            if "monkeypatch" in fn.__code__.co_varnames[: fn.__code__.co_argcount]:
                fn(mp)
            else:
                fn()
        except AssertionError as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
        finally:
            mp.undo()
    print(f"\n{len(fns) - failed}/{len(fns)} passed")
    sys.exit(1 if failed else 0)
