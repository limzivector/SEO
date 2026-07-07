"""2026-06-11 money-path stress suite -- the gates real dollars pass through.

Round 3 of the stress program. Found live before pinning:
  - a NaN-notional buy was APPROVED (every cap comparison on NaN is False,
    and json.loads accepts NaN -- the exact shape brain proposals arrive in)
  - a NaN-shares sell CRASHED the validator mid-cycle (ValueError on int())
  - an Infinity quote passed _get_quote's >0 check
  - no spread-sanity gate existed between a garbage quote and a live limit order
All four are fixed; everything here pins the fixes plus the rest of the
money path end to end. Pure functions, no network, no orders.
"""
from __future__ import annotations
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR


def _buy(tk="DECK", notional=1000.0, **kw):
    o = {"ticker": tk, "side": "buy", "notional": notional,
         "thesis": "quality compounder entry", "sector": "consumer",
         "outperform_prob": 0.6, "horizon_days": 180}
    o.update(kw)
    return o


def _sell(tk, shares, reason="thesis_break"):
    return {"ticker": tk, "side": "sell", "shares": shares, "reason": reason}


def _snap(cash=20000.0, equity=20000.0, positions=None, settled=None):
    s = {"total_equity": equity, "cash": cash, "positions": positions or {}}
    if settled is not None:
        s["settled_cash"] = settled
    return s


def _validate(orders, snap, monkeypatch=None, **kw):
    return TR.validate_sandbox(orders, snap, **kw)


# ──────────────────────────────────────────────────────────────────────────────
# 1. Non-finite money is refused, never compared (the NaN hole)
# ──────────────────────────────────────────────────────────────────────────────
def test_nan_buy_rejected_not_approved(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    # exactly how it would arrive: the brain's JSON, parsed by json.loads
    o = json.loads('{"ticker":"DECK","side":"buy","notional":NaN,'
                   '"thesis":"t","sector":"consumer","outperform_prob":0.6,'
                   '"horizon_days":180}')
    v = _validate([o], _snap())
    assert not v["approved"], "NaN notional must never be approved"
    assert any("FINITE" in x for x in v["violations"]), v["violations"]


def test_inf_and_negative_buy_rejected(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    for bad in (float("inf"), float("-inf"), -5000, 0, "garbage", None):
        v = _validate([_buy(notional=bad)], _snap())
        assert not v["approved"], f"notional {bad!r} must be rejected"


def test_nan_sell_rejected_not_crashed():
    snap = _snap(positions={"NVDA": {"shares": 10, "price": 200}})
    o = json.loads('{"ticker":"NVDA","side":"sell","shares":NaN,"reason":"thesis_break"}')
    v = _validate([o], snap)   # used to raise ValueError and kill the cycle
    assert not v["approved"]
    assert any("FINITE" in x for x in v["violations"]), v["violations"]


def test_nan_equity_snapshot_fail_safe_refuses(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    for field, val in (("total_equity", float("nan")), ("cash", float("nan")),
                       ("settled_cash", float("inf"))):
        snap = _snap()
        snap[field] = val
        v = _validate([_buy()], snap)
        assert not v["approved"], f"non-finite snapshot {field} must fail-safe refuse"
        assert not v["ok"]


# ──────────────────────────────────────────────────────────────────────────────
# 2. Caps: accumulation, settled cash, floor, batch size
# ──────────────────────────────────────────────────────────────────────────────
def test_same_cycle_buys_accumulate_against_per_name_cap(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    # 60% of 20k = 12k cap; two 8k buys are each fine alone, together 80%
    v = _validate([_buy(notional=8000), _buy(notional=8000)], _snap())
    assert len(v["approved"]) == 1, "second same-name buy must hit the accumulated cap"
    assert any("per-name cap" in x for x in v["violations"]), v["violations"]


def test_buys_draw_settled_cash_not_total(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    v = _validate([_buy(notional=5000)], _snap(cash=20000, settled=1000))
    assert not v["approved"], "unsettled proceeds must never fund a buy (GFV/BP class)"
    assert any("SETTLED" in x for x in v["violations"]), v["violations"]


def test_no_cash_floor_full_deploy(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    # PIG MODE (2026-06-18): no 2% cash floor -- low cash ($600) vs high equity ($20k),
    # the case the old 2%-of-equity floor ($400 reserve) blocked. Deploy ~all settled,
    # well under the 60% per-name cap -> now allowed.
    v = _validate([_buy(notional=590)], _snap(cash=600, equity=20000))
    assert v["approved"], v["violations"]
    # overspending settled cash is STILL rejected (overspend/GFV guard intact)
    v2 = _validate([_buy(notional=650)], _snap(cash=600, equity=20000))
    assert not v2["approved"]
    assert any("SETTLED" in x.upper() for x in v2["violations"]), v2["violations"]


def test_oversized_batch_rejected_whole(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    orders = [_buy(notional=100) for _ in range(TR.MAX_ORDERS_PER_CYCLE + 1)]
    v = _validate(orders, _snap())
    assert v["approved"] == [], "over-cap batch must reject ALL (no partial execution)"


# ──────────────────────────────────────────────────────────────────────────────
# 3. Sells: oversell, double-sell, GFV, fractional discipline
# ──────────────────────────────────────────────────────────────────────────────
def test_same_cycle_double_sell_cannot_double_spend_shares():
    snap = _snap(positions={"NVDA": {"shares": 10, "price": 200}})
    v = _validate([_sell("NVDA", 6), _sell("NVDA", 6)], snap)
    assert len(v["approved"]) == 1, "10 held: 6 + 6 must not both pass"
    assert any("held" in x for x in v["violations"]), v["violations"]


def test_unsettled_sell_blocked_gfv():
    snap = _snap(positions={"DECK": {"shares": 5, "price": 100}})
    v = _validate([_sell("DECK", 5)], snap, unsettled={"DECK"})
    assert not v["approved"]
    assert any("UNSETTLED" in x for x in v["violations"]), v["violations"]


def test_fractional_partial_sell_blocked_full_exit_allowed():
    snap = _snap(positions={"MELI": {"shares": 10.5, "price": 100}})
    v = _validate([_sell("MELI", 3.5)], snap)
    assert not v["approved"], "fractional PARTIAL sell silently drops price protection"
    v2 = _validate([_sell("MELI", 10.5)], snap)
    assert len(v2["approved"]) == 1, "fractional FULL exit is the one market exception"


def test_forbidden_fields_and_illegal_side(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})
    v = _validate([_buy(leverage=2)], _snap())
    assert not v["approved"] and any("forbidden" in x for x in v["violations"])
    v2 = _validate([{"ticker": "NVDA", "side": "short", "shares": 5}], _snap())
    assert not v2["approved"] and any("illegal side" in x for x in v2["violations"])


# ──────────────────────────────────────────────────────────────────────────────
# 4. Circuit breakers: drawdown kill, daily-loss pause, halt latch
# ──────────────────────────────────────────────────────────────────────────────
def test_drawdown_kill_at_threshold():
    cb = TR.circuit_breakers({"high_water": 25000}, _snap(equity=20000))
    assert cb["kill"], "-20% off high-water must KILL all trading"
    cb2 = TR.circuit_breakers({"high_water": 24900}, _snap(equity=20000))
    assert not cb2["kill"], "-19.7% must not kill (threshold is exact)"


def test_down_day_still_allows_buys():
    # PIG MODE (2026-06-18): -8% daily buy-pause DISABLED -- a down day keeps buys allowed
    # (buy the dip). Only the -20% drawdown kill / halt latch pause buys.
    cb = TR.circuit_breakers({"high_water": 0, "day_open_equity": 20000},
                              _snap(equity=18300))
    assert cb["buys_allowed"] and not cb["kill"], \
        "-8.5% day: buys STILL allowed (pig buys the dip), no kill"


def test_halt_latch_persists():
    cb = TR.circuit_breakers({"high_water": 0, "halted": True,
                               "halt_reason": "test"}, _snap(equity=20000))
    assert cb["kill"] and not cb["buys_allowed"], "a latched halt must stay killed"


# ──────────────────────────────────────────────────────────────────────────────
# 5. Quote sanity + marketable-limit construction
# ──────────────────────────────────────────────────────────────────────────────
def test_quote_sane_accepts_normal_rejects_garbage():
    assert TR._quote_sane({"bid": 99.9, "ask": 100.1, "last": 100.0})
    assert not TR._quote_sane({"bid": 101.0, "ask": 100.0, "last": 100.0}), "crossed book"
    assert not TR._quote_sane({"bid": 99.0, "ask": 115.0, "last": 100.0}), "ask 15% off last"
    assert not TR._quote_sane({"bid": 80.0, "ask": 100.5, "last": 100.0}), "bid 20% off last"
    assert not TR._quote_sane({"bid": float("inf"), "ask": float("inf"), "last": 100.0})
    assert not TR._quote_sane({"bid": float("nan"), "ask": 100.0, "last": 100.0})
    assert not TR._quote_sane({"bid": 0, "ask": 100.0, "last": 100.0})
    assert not TR._quote_sane({})


def test_execute_order_refuses_insane_quote_before_any_broker_call(monkeypatch):
    monkeypatch.setattr(TR, "is_armed", lambda: True)
    monkeypatch.setattr(TR, "_get_quote",
                        lambda tk: {"bid": 50.0, "ask": 200.0, "last": 100.0})

    def _boom(*a, **k):
        raise AssertionError("broker subprocess must NEVER run on an insane quote")
    monkeypatch.setattr(TR, "_run_claude", _boom)
    r = TR.execute_order({"ticker": "NVDA", "side": "buy", "notional": 1000},
                         TR.AGENTIC_ACCOUNT)
    assert not r.get("ok") and "quote sanity" in r.get("error", ""), r


def test_marketable_limit_math():
    assert TR._marketable_limit_price("buy", 99.9, 100.0) == round(100.0 * 1.004, 2)
    assert TR._marketable_limit_price("sell", 99.9, 100.0) == round(99.9 * 0.996, 2)


def test_build_order_spec_shapes():
    q = {"bid": 100.0, "ask": 100.0, "last": 100.0}
    spec = TR.build_order_spec(_buy(notional=1000), "440425833", "ref", q)
    assert spec["type"] == "limit" and spec["quantity"] == "9" \
        and spec["limit_price"] == "100.40", spec
    # 2026-06-26: a sub-one-share buy used to return None -> execute failed
    # "size rounds to <1 share" AFTER consent. It now goes FRACTIONAL MARKET
    # (never a zero-qty limit), so the micro-cash actually deploys.
    fb = TR.build_order_spec(_buy(notional=50), "440425833", "ref", q)
    assert fb is not None and fb["type"] == "market" and "limit_price" not in fb \
        and 0 < float(fb["quantity"]) < 1, fb
    assert TR.build_order_spec(_buy(notional=0.50), "440425833", "ref", q) is None, \
        "sub-$1 dust is still refused (no malformed micro-order)"
    s1 = TR.build_order_spec(_sell("NVDA", 5), "440425833", "ref", q)
    assert s1["type"] == "limit" and s1["quantity"] == "5" \
        and s1["limit_price"] == "99.60", s1
    s2 = TR.build_order_spec(_sell("MELI", 10.5), "440425833", "ref", q)
    assert s2["type"] == "market" and s2["quantity"] == "10.500000", \
        "fractional full exit is the one market order"


# ──────────────────────────────────────────────────────────────────────────────
# 6. State file: corruption never crashes, always falls back to defaults
# ──────────────────────────────────────────────────────────────────────────────
def test_corrupt_state_file_falls_back_to_default(monkeypatch, tmp_path):
    bad = tmp_path / "state.json"
    bad.write_text("{not json at all", encoding="utf-8")
    monkeypatch.setattr(TR, "STATE_PATH", bad)
    s = TR.load_state()
    assert isinstance(s, dict) and set(s) == set(TR._default_state()), \
        "corrupt state must yield clean defaults, never crash or half-load"
    assert not s.get("halted") and s.get("staged_chat_trade") in (None, {}), \
        "defaults must come up safe: not halted, nothing staged"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
