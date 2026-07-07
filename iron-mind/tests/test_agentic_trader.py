"""Safety-critical tests for the autonomous Agentic trader (iron_mind_trader.py).

This engine trades REAL money with no human in the per-order loop, so its
deterministic guardrails are the thing standing between the brain and a blown
account. These tests pin that behavior: the risk gate (validate_sandbox, now
FAIL-CLOSED), the circuit breakers, the marketable-limit builder, the scorecard,
and the external-flow / settlement / stop guards. Pure functions, no network.
"""
from __future__ import annotations
import importlib
import iron_mind_trader as TR

importlib.reload(TR)


def _snap(positions=None, cash=20000.0, equity=20000.0):
    return {"total_equity": equity, "cash": cash, "positions": positions or {}}


def _buy(ticker, notional, sector="software", thesis="solid thesis",
         outperform_prob=0.6, horizon_days=180):
    """A fully-formed buy. The gate is fail-closed: a buy MUST carry a thesis, a
    resolvable sector, AND a falsifiable prediction (outperform_prob 0-1 +
    horizon_days), so valid buys in these tests must supply all of them."""
    return {"ticker": ticker, "side": "buy", "notional": notional,
            "sector": sector, "thesis": thesis,
            "outperform_prob": outperform_prob, "horizon_days": horizon_days}


def test_buy_without_prediction_is_rejected():
    """Calibration foundation: a buy missing outperform_prob/horizon_days is
    fail-closed (no falsifiable prediction -> no position)."""
    o = {"ticker": "NVDA", "side": "buy", "notional": 1000, "sector": "semis",
         "thesis": "great compounder"}  # no outperform_prob / horizon_days
    v = TR.validate_sandbox([o], _snap())
    assert not v["ok"] and not v["approved"], "buy without a prediction must be rejected"
    assert any("outperform_prob" in x or "horizon_days" in x for x in v["violations"])
    # invalid prob (out of 0-1) also rejected
    o2 = _buy("NVDA", 1000, sector="semis"); o2["outperform_prob"] = 1.7
    v2 = TR.validate_sandbox([o2], _snap())
    assert not v2["ok"], "outperform_prob outside 0-1 must be rejected"
    print("PASS test_buy_without_prediction_is_rejected")


# --------------------------------------------------------------------------
# RISK GATE: per-name cap
# --------------------------------------------------------------------------
def test_per_name_cap_single_buy_rejected_over_cap():
    v = TR.validate_sandbox([_buy("AAPL", 13000, sector="megacap_tech")], _snap())
    assert not v["ok"] and not v["approved"]          # 65% > 60% cap
    assert "per-name cap" in v["violations"][0]


def test_per_name_cap_accumulates_same_name_within_cycle():
    v = TR.validate_sandbox([_buy("AAPL", 7000, sector="megacap_tech"),
                             _buy("AAPL", 7000, sector="megacap_tech")], _snap())
    assert len(v["approved"]) == 1 and not v["ok"]     # 35% ok, second pushes 70% -> rejected


def test_per_name_cap_counts_existing_holding_via_equity_fallback():
    snap = _snap(positions={"NVDA": {"shares": 30, "price": 207}})   # ~$6210 = 31%
    v = TR.validate_sandbox([_buy("NVDA", 7000, sector="semis")], snap)
    assert not v["approved"]                            # 31% + 35% = 66% > 60% cap


def test_clean_two_name_batch_passes():
    v = TR.validate_sandbox([_buy("KO", 3000, sector="consumer"),
                             _buy("PEP", 3000, sector="consumer")], _snap())
    # KO+PEP = 30% consumer (<60% sector cap), each <34% name -> both clean
    assert v["ok"] and len(v["approved"]) == 2


# --------------------------------------------------------------------------
# FAIL-CLOSED: the LLM cannot bypass a guard by omitting a field
# --------------------------------------------------------------------------
def test_buy_without_thesis_rejected():
    v = TR.validate_sandbox([{"ticker": "MSFT", "side": "buy", "notional": 3000,
                              "sector": "megacap_tech"}], _snap())   # no thesis
    assert not v["approved"] and any("thesis" in x for x in v["violations"])


def test_buy_with_unresolvable_sector_rejected():
    # Unknown ticker + no sector tag -> cannot enforce the correlation cap -> reject.
    v = TR.validate_sandbox([{"ticker": "ZZZZ", "side": "buy", "notional": 3000,
                              "thesis": "x"}], _snap())
    assert not v["approved"] and any("sector" in x for x in v["violations"])


def test_buy_with_known_ticker_no_tag_still_resolves_sector():
    # NVDA is in the built-in hints, so an omitted tag still resolves -> may pass.
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "buy", "notional": 3000,
                              "thesis": "x", "outperform_prob": 0.6,
                              "horizon_days": 180}], _snap())
    assert v["ok"] and len(v["approved"]) == 1


def test_non_numeric_notional_rejected():
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "buy", "notional": "lots",
                              "sector": "semis", "thesis": "x"}], _snap())
    assert not v["approved"]


# --------------------------------------------------------------------------
# RISK GATE: cash floor, oversell, forbidden fields, order cap
# --------------------------------------------------------------------------
def test_no_cash_floor_full_deploy_allowed(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {})  # deterministic: ignore live wash freezes
    # PIG MODE (2026-06-18, Alex): the 2% cash floor is GONE. Mirror the real case --
    # low cash ($600) vs high equity ($20k): the old floor reserved 2%*20k=$400, so a
    # ~$590 deploy was blocked; now it's allowed (well under the 60% per-name cap). The
    # real ruin gates (per-name cap, DD kill, leverage ban, etc.) stay.
    v = TR.validate_sandbox([_buy("MSFT", 590, sector="megacap_tech")],
                            _snap(cash=600, equity=20000))
    assert v["approved"], v.get("violations")
    # ...but OVERSPENDING settled cash is still blocked (overspend/GFV guard intact)
    v2 = TR.validate_sandbox([_buy("MSFT", 650, sector="megacap_tech")],
                             _snap(cash=600, equity=20000))
    assert not v2["approved"] and any("SETTLED" in x.upper() for x in v2["violations"])


def test_no_overselling():
    snap = _snap(positions={"TSM": {"shares": 5, "price": 420, "equity": 2100}})
    v = TR.validate_sandbox([{"ticker": "TSM", "side": "sell", "shares": 10}], snap)
    assert not v["approved"] and any("shorting" in x for x in v["violations"])


def test_valid_sell_of_held_passes():
    snap = _snap(positions={"TSM": {"shares": 16, "price": 420, "equity": 6720}})
    v = TR.validate_sandbox([{"ticker": "TSM", "side": "sell", "shares": 10}], snap)
    assert v["ok"] and len(v["approved"]) == 1


def test_forbidden_fields_rejected():
    for bad in ("option", "leverage", "short", "strike"):
        o = _buy("NVDA", 100, sector="semis")
        o[bad] = 1
        v = TR.validate_sandbox([o], _snap())
        assert not v["approved"], f"{bad} should be rejected"


def test_over_cap_rejects_whole_batch_no_partial():
    n = TR.MAX_ORDERS_PER_CYCLE + 1
    orders = [_buy(f"T{i}", 100, sector="software") for i in range(n)]
    v = TR.validate_sandbox(orders, _snap())
    assert not v["ok"] and v["approved"] == []


def test_at_cap_batch_allowed():
    # Spread across sectors so the sector cap doesn't bind; tiny notionals.
    secs = ["software", "consumer", "healthcare", "payments", "energy", "financials",
            "semis", "megacap_tech"]
    n = TR.MAX_ORDERS_PER_CYCLE
    # letters-only synthetic symbols: the ticker shape gate (stress round 5)
    # correctly refuses digits, which real US common-stock symbols never carry
    orders = [_buy(f"T{'ABCDEFGHIJ'[i]}", 100, sector=secs[i % len(secs)]) for i in range(n)]
    v = TR.validate_sandbox(orders, _snap())
    assert v["ok"] and len(v["approved"]) == n


def test_zero_equity_fails_safe():
    v = TR.validate_sandbox([_buy("NVDA", 100, sector="semis")], _snap(equity=0, cash=0))
    assert not v["ok"] and not v["approved"]


# --------------------------------------------------------------------------
# SECTOR (correlation) cap
# --------------------------------------------------------------------------
def test_sector_concentration_now_allowed_three_semis():
    # 2026-06-08 policy: sector cap DISABLED. Three semis (25% each, all < per-name
    # cap) are ALL allowed -- own the best businesses even if they're one sector.
    orders = [_buy("NVDA", 5000, sector="semis"), _buy("TSM", 5000, sector="semis"),
              _buy("AVGO", 5000, sector="semis")]   # 75% one sector -> allowed now
    v = TR.validate_sandbox(orders, _snap())
    assert v["ok"] and len(v["approved"]) == 3


def test_untagged_semis_all_allowed_sector_cap_off():
    orders = [{"ticker": t, "side": "buy", "notional": 5000, "thesis": "x",
               "outperform_prob": 0.6, "horizon_days": 180}
              for t in ("NVDA", "TSM", "AVGO")]   # untagged -> hints say semis
    v = TR.validate_sandbox(orders, _snap())
    assert v["ok"] and len(v["approved"]) == 3   # sector cap off -> all clear


def test_sector_concentration_with_existing_holding_allowed():
    snap = _snap(positions={"NVDA": {"shares": 50, "price": 200, "equity": 10000}})  # 50% semis
    v = TR.validate_sandbox([_buy("TSM", 3000, sector="semis")], snap,
                            held_sectors={"NVDA": "semis"})
    assert v["approved"]   # 50% + 15% = 65% semis -> allowed (cap off), TSM 15% < per-name cap


def test_diverse_sectors_pass():
    orders = [_buy("MA", 4000, sector="payments"), _buy("LLY", 4000, sector="healthcare")]
    v = TR.validate_sandbox(orders, _snap())
    assert v["ok"] and len(v["approved"]) == 2


# --------------------------------------------------------------------------
# SETTLEMENT / GFV + same-cycle sell dedup + fractional guard
# --------------------------------------------------------------------------
def test_gfv_blocks_same_day_sell():
    snap = _snap(positions={"NVDA": {"shares": 10, "price": 200, "avg_cost": 180}})
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "sell", "shares": 5}], snap,
                            unsettled={"NVDA"})
    assert not v["approved"] and any("Good-Faith" in x for x in v["violations"])


def test_settled_position_can_sell():
    snap = _snap(positions={"NVDA": {"shares": 10, "price": 200, "avg_cost": 180}})
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "sell", "shares": 5}], snap, unsettled=set())
    assert v["ok"] and len(v["approved"]) == 1


def test_same_cycle_double_sell_blocked():
    # Hold 15; two sells of 10 each would oversell -> the 2nd must be rejected.
    snap = _snap(positions={"NVDA": {"shares": 15, "price": 200, "avg_cost": 180}})
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "sell", "shares": 10},
                             {"ticker": "NVDA", "side": "sell", "shares": 10}], snap)
    assert len(v["approved"]) == 1 and not v["ok"]


def test_fractional_partial_sell_rejected():
    # Holding 14; selling a fractional 10.5 (partial) would become a naked market order.
    snap = _snap(positions={"NVDA": {"shares": 14, "price": 200, "avg_cost": 180}})
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "sell", "shares": 10.5}], snap)
    assert not v["approved"] and any("fractional partial" in x for x in v["violations"])


def test_full_fractional_exit_allowed():
    # Selling the ENTIRE fractional position is allowed (true full exit -> market).
    snap = _snap(positions={"NVDA": {"shares": 14.2695, "price": 200, "avg_cost": 180}})
    v = TR.validate_sandbox([{"ticker": "NVDA", "side": "sell", "shares": 14.2695}], snap)
    assert v["ok"] and len(v["approved"]) == 1


def test_compute_unsettled_reads_independent_list():
    state = {"unsettled_today": ["NVDA", "tsm"], "theses": {}}
    assert TR.compute_unsettled(state, "2026-06-05") == {"NVDA", "TSM"}


# --------------------------------------------------------------------------
# OPPORTUNITY-COST GATE (the compounder-discovery loop fix)
# --------------------------------------------------------------------------
def _board():
    return [{"ticker": "MELI", "sector": "ecommerce_intl", "score": 86,
             "edge": "135%-grower priced like it's dying", "downside_pct": -25, "upside_pct": 150},
            {"ticker": "NVDA", "sector": "semis", "score": 80,
             "edge": "cheapest A-tier compute", "downside_pct": -30, "upside_pct": 120}]


def _buy_oc(ticker, notional, sector="semis", oc="beats the board #1 on PEG"):
    o = _buy(ticker, notional, sector=sector)
    o["opportunity_cost"] = oc
    return o


def test_buy_without_opportunity_cost_rejected():
    v = TR.opportunity_gate([_buy("NVDA", 3000, sector="semis")], _board())
    assert v and any("opportunity_cost" in x for x in v)


def test_buy_with_opportunity_cost_passes():
    assert TR.opportunity_gate([_buy_oc("NVDA", 3000)], _board()) == []


def test_off_board_buy_without_justification_flagged_explicitly():
    # A name the market-wide screen never surfaced needs the justification most.
    v = TR.opportunity_gate([_buy("ZZZ", 3000, sector="software")], _board())
    assert v and "NOT on the compounder board" in v[0]


def test_blank_opportunity_cost_is_rejected():
    assert TR.opportunity_gate([_buy_oc("NVDA", 3000, oc="   ")], _board())


def test_sells_are_never_opportunity_gated():
    assert TR.opportunity_gate([{"ticker": "TSM", "side": "sell", "shares": 5}], _board()) == []


def test_opportunity_gate_degrades_safely_without_board():
    # Discovery failed -> board empty -> still require the justification, never crash.
    assert TR.opportunity_gate([_buy("NVDA", 3000, sector="semis")], []) != []
    assert TR.opportunity_gate([_buy_oc("NVDA", 3000)], []) == []


def test_board_summary_renders_ranked_and_handles_empty():
    s = TR._board_summary(_board())
    assert "MELI" in s and "NVDA" in s
    assert "unavailable" in TR._board_summary([])


# --------------------------------------------------------------------------
# CODE-LOCKED ACCOUNT WALL (hole #1: pin the Agentic account in code)
# --------------------------------------------------------------------------
def test_execute_order_refuses_non_agentic_account(monkeypatch):
    # Even armed, an order targeting any account but the pinned Agentic one is REFUSED
    # before any network call -- the real Individual/Roth accounts are walled off in code.
    monkeypatch.setattr(TR, "is_armed", lambda: True)
    r = TR.execute_order({"ticker": "NVDA", "side": "buy", "notional": 1000}, "5QV64666")
    assert not r["ok"] and "code-locked account wall" in r["error"]


def test_execute_order_passes_account_guard_on_pinned(monkeypatch):
    # With the pinned account it clears the wall and proceeds (then stops at the missing
    # live quote) -- proving the guard lets the RIGHT account through, not blocks it.
    monkeypatch.setattr(TR, "is_armed", lambda: True)
    monkeypatch.setattr(TR, "_get_quote", lambda t: None)
    r = TR.execute_order({"ticker": "NVDA", "side": "buy", "notional": 1000}, TR.AGENTIC_ACCOUNT)
    assert not r["ok"] and "blind order" in r["error"]


def test_account_guard_ignores_whitespace(monkeypatch):
    monkeypatch.setattr(TR, "is_armed", lambda: True)
    monkeypatch.setattr(TR, "_get_quote", lambda t: None)
    r = TR.execute_order({"ticker": "NVDA", "side": "buy", "notional": 1000}, f"  {TR.AGENTIC_ACCOUNT}  ")
    assert "code-locked account wall" not in (r.get("error") or "")


# --------------------------------------------------------------------------
# CIRCUIT BREAKERS
# --------------------------------------------------------------------------
def test_drawdown_kill_trips_at_threshold():
    cb = TR.circuit_breakers({"high_water": 20000, "day_open_equity": 20000}, _snap(equity=15999))
    assert cb["kill"] is True


def test_drawdown_kill_quiet_above_threshold():
    cb = TR.circuit_breakers({"high_water": 20000, "day_open_equity": 20000}, _snap(equity=17000))
    assert cb["kill"] is False


def test_down_day_still_allows_buys():
    # PIG MODE (2026-06-18): the -8% daily buy-pause is DISABLED -- a down day no longer
    # blocks buys (the pig buys the dip). Only the -20% drawdown kill / halt latch pause.
    cb = TR.circuit_breakers({"high_water": 20000, "day_open_equity": 20000}, _snap(equity=18000))
    assert cb["buys_allowed"] is True and cb["kill"] is False
    # the -20% drawdown KILL still fires (halts the bot; it never sells)
    cb2 = TR.circuit_breakers({"high_water": 20000, "day_open_equity": 20000}, _snap(equity=15500))
    assert cb2["kill"] is True


def test_halt_flag_is_sticky():
    cb = TR.circuit_breakers({"high_water": 20000, "day_open_equity": 20000,
                              "halted": True, "halt_reason": "x"}, _snap(equity=20000))
    assert cb["kill"] is True and cb["buys_allowed"] is False


# --------------------------------------------------------------------------
# MARKETABLE-LIMIT ORDER BUILDER
# --------------------------------------------------------------------------
Q = {"bid": 100.0, "ask": 100.2, "last": 100.1}


def test_buy_is_marketable_limit_whole_shares():
    s = TR.build_order_spec({"ticker": "x", "side": "buy", "notional": 1000}, "ACC", "ref", Q)
    assert s["type"] == "limit" and float(s["limit_price"]) > Q["ask"]
    assert s["quantity"].isdigit() and int(s["quantity"]) == 9


def test_sell_whole_shares_is_marketable_limit():
    s = TR.build_order_spec({"ticker": "x", "side": "sell", "shares": 10}, "ACC", "ref", Q)
    assert s["type"] == "limit" and float(s["limit_price"]) < Q["bid"]


def test_fractional_full_exit_uses_market():
    s = TR.build_order_spec({"ticker": "x", "side": "sell", "shares": 14.2695}, "ACC", "ref", Q)
    assert s["type"] == "market" and s["quantity"] == "14.269500"


def test_subshare_buy_goes_fractional_not_none():
    # 2026-06-26: a sub-one-share BUY (e.g. $50 of a ~$100 name) used to return None
    # -> execute_order failed "size rounds to <1 share" AFTER consent, stranding the
    # cash. It now places a valid FRACTIONAL MARKET order (never a zero-qty limit).
    spec = TR.build_order_spec({"ticker": "x", "side": "buy", "notional": 50},
                               "ACC", "ref", Q)
    assert spec is not None and spec["type"] == "market", spec
    assert "limit_price" not in spec, "a fractional market buy carries no limit price"
    assert 0 < float(spec["quantity"]) < 1, spec
    # sub-$1 dust is still correctly refused (no malformed micro-order)
    assert TR.build_order_spec({"ticker": "x", "side": "buy", "notional": 0.50},
                               "ACC", "ref", Q) is None


def test_marketable_limit_price_direction():
    assert TR._marketable_limit_price("buy", 100.0, 100.2) > 100.2
    assert TR._marketable_limit_price("sell", 100.0, 100.2) < 100.0


# --------------------------------------------------------------------------
# PER-NAME STOP REVIEW
# --------------------------------------------------------------------------
def test_stop_review_flags_only_breaches():
    snap = {"positions": {"X": {"price": 70, "avg_cost": 100},
                          "Y": {"price": 95, "avg_cost": 100},
                          "Z": {"price": 130, "avg_cost": 100}}}
    assert {b["ticker"] for b in TR.compute_stop_reviews(snap)} == {"X"}


# --------------------------------------------------------------------------
# SCORECARD (alpha vs index)
# --------------------------------------------------------------------------
def test_scorecard_computes_alpha():
    st = {"benchmark_baseline": {"spy": 600.0, "qqq": 500.0, "equity": 21000.0, "date": "2026-06-01"}}
    sc = TR.compute_scorecard(st, 22050.0, benchmarks={"SPY": 612.0, "QQQ": 515.0})
    assert sc["trader_ret"] == 5.0 and sc["alpha_spy"] == 3.0 and sc["alpha_qqq"] == 2.0


def test_scorecard_none_without_baseline():
    assert TR.compute_scorecard({}, 21000.0, benchmarks={"SPY": 600, "QQQ": 500}) is None


def test_scorecard_failclosed_on_negative_baseline():
    # A withdrawal larger than the baseline could push equity<=0 -> must fail-closed.
    st = {"benchmark_baseline": {"spy": 600.0, "qqq": 500.0, "equity": -100.0, "date": "2026-06-01"}}
    assert TR.compute_scorecard(st, 21000.0, benchmarks={"SPY": 612.0, "QQQ": 515.0}) is None


# --------------------------------------------------------------------------
# EXTERNAL FLOW (deposit/withdrawal) reconciliation
# --------------------------------------------------------------------------
def test_deposit_shifts_baselines_and_day_open():
    state = {"last_close_cash": 1000.0, "funded_baseline": 21000.0, "high_water": 22000.0,
             "benchmark_baseline": {"equity": 21000.0}, "day_open_equity": 21000.0}
    flow = TR.reconcile_external_flow(state, opening_cash=6000.0, equity=26000.0)  # +5000
    assert flow == 5000.0
    assert state["funded_baseline"] == 26000.0 and state["high_water"] == 27000.0
    assert state["benchmark_baseline"]["equity"] == 26000.0
    assert state["day_open_equity"] == 26000.0   # else a deposit/withdrawal trips the daily breaker


def test_small_cash_change_is_not_flagged_as_flow():
    state = {"last_close_cash": 1000.0, "funded_baseline": 21000.0, "high_water": 22000.0}
    flow = TR.reconcile_external_flow(state, opening_cash=1080.0, equity=21000.0)  # +$80 dividend
    assert flow == 0.0 and state["funded_baseline"] == 21000.0


def test_no_flow_reconcile_on_first_cycle():
    state = {"funded_baseline": 21000.0, "high_water": 21000.0}   # no last_close_cash yet
    assert TR.reconcile_external_flow(state, opening_cash=21000.0, equity=21000.0) == 0.0


# --------------------------------------------------------------------------
# DAILY-BASELINE ROLL: must never be poisoned to 0 by a failed snapshot, which
# would silently disable the daily-loss breaker for the whole day.
# --------------------------------------------------------------------------
def test_day_roll_anchors_to_prior_close():
    state = {"day_open_date": "2026-06-04", "last_close_equity": 21000.0,
             "unsettled_today": ["NVDA"]}
    assert TR.roll_trading_day(state, equity=20800.0, today="2026-06-05") is True
    assert state["day_open_equity"] == 21000.0   # prior close, gap-aware (not today's equity)
    assert state["day_open_date"] == "2026-06-05" and state["unsettled_today"] == []


def test_day_roll_refuses_to_poison_baseline_on_zero_equity():
    # ok-but-empty snapshot: equity 0 AND no usable prior close -> do NOT roll.
    state = {"day_open_date": "2026-06-04", "day_open_equity": 21000.0,
             "last_close_equity": 0.0, "unsettled_today": ["NVDA"]}
    assert TR.roll_trading_day(state, equity=0.0, today="2026-06-05") is False
    assert state["day_open_equity"] == 21000.0          # kept live, not zeroed
    assert state["day_open_date"] == "2026-06-04"        # unrolled -> retries next good cycle
    assert state["unsettled_today"] == ["NVDA"]          # not cleared until a real roll


def test_day_roll_falls_back_to_equity_when_no_prior_close():
    state = {"day_open_date": "2026-06-04"}   # first day ever, no last_close_equity
    assert TR.roll_trading_day(state, equity=20500.0, today="2026-06-05") is True
    assert state["day_open_equity"] == 20500.0


def test_day_roll_is_idempotent_within_a_day():
    state = {"day_open_date": "2026-06-05", "day_open_equity": 21000.0}
    assert TR.roll_trading_day(state, equity=19000.0, today="2026-06-05") is False
    assert state["day_open_equity"] == 21000.0   # untouched on same-day re-entry


def test_extract_json_plain_nested_object():
    assert TR._extract_json('{"orders":[{"ticker":"NVDA"}]}') == {"orders": [{"ticker": "NVDA"}]}


def test_extract_json_fenced_nested_object():
    txt = 'Here you go:\n```json\n{"orders":[{"ticker":"NVDA","side":"buy"}]}\n```'
    assert TR._extract_json(txt) == {"orders": [{"ticker": "NVDA", "side": "buy"}]}


def test_extract_json_object_before_trailing_garbage_fence():
    # The real failure: a clean object up front, then a trailing unparseable fence.
    # Old code could latch the broken candidate and return None; now we exhaust
    # candidates and recover the proposal (sells included).
    txt = '{"orders":[{"ticker":"TSM"}]}\n```json\n{truncated...\n```'
    assert TR._extract_json(txt) == {"orders": [{"ticker": "TSM"}]}


def test_extract_json_object_with_leading_prose():
    txt = 'After review, here is my decision:\n{"orders":[],"commentary":"hold"}'
    assert TR._extract_json(txt) == {"orders": [], "commentary": "hold"}


def test_extract_json_returns_none_on_no_json():
    assert TR._extract_json("no json here, just prose") is None
    assert TR._extract_json("") is None


# (removed test_poisoned_baseline_would_have_disabled_daily_breaker 2026-06-18:
#  the -8% daily-loss buy-pause it documented is DISABLED in pig mode -- a down day no
#  longer pauses buys regardless of baseline, so the breaker-skip concern is moot.)


# --------------------------------------------------------------------------
# ELITE LAYER: adversarial red-team (fail-safe veto) + calibration capture
# --------------------------------------------------------------------------
def test_red_team_kills_buy_keeps_sell_and_survivor():
    orders = [{"ticker": "AAA", "side": "buy", "notional": 1000},
              {"ticker": "BBB", "side": "buy", "notional": 1000},
              {"ticker": "CCC", "side": "sell", "shares": 5}]
    verdicts = {"AAA": {"verdict": "kill", "bear_case": "accounting red flag"},
                "BBB": {"verdict": "survives", "bear_case": "mild risk"}}
    kept, killed = TR.apply_red_team(orders, verdicts)
    assert {o["ticker"] for o in kept} == {"BBB", "CCC"}   # killed buy dropped
    assert [k[0] for k in killed] == ["AAA"]
    assert any(o["ticker"] == "BBB" and o.get("_bear_case") == "mild risk" for o in kept)  # survivor carries bear


def test_red_team_never_kills_a_sell():
    orders = [{"ticker": "XYZ", "side": "sell", "shares": 3}]
    kept, killed = TR.apply_red_team(orders, {"XYZ": {"verdict": "kill", "bear_case": "x"}})
    assert kept and not killed   # a sell (de-risking) is never vetoed


def test_red_team_no_verdicts_passes_everything():
    orders = [{"ticker": "AAA", "side": "buy", "notional": 1000}]
    kept, killed = TR.apply_red_team(orders, {})
    assert len(kept) == 1 and not killed   # no veto data -> nothing dropped (red team is additive)


def test_red_team_review_no_buys_returns_empty():
    assert TR.red_team_review([{"ticker": "X", "side": "sell", "shares": 1}], []) == {}


def test_calibration_records_forecast_and_outcome():
    st = {}
    TR.record_calibration(st, "MELI",
                          {"entry_date": "2026-06-01", "outperform_prob": 0.7, "horizon_days": 90,
                           "lens": "special_situation", "conviction": "high"},
                          {"avg_cost": 100.0, "price": 130.0}, "2026-06-05")
    rec = st["calibration_log"][0]
    assert rec["predicted_outperform_prob"] == 0.7 and rec["raw_return"] == 0.3
    assert rec["lens"] == "special_situation" and rec["horizon_days"] == 90


def test_calibration_handles_missing_prices_safely():
    st = {}
    TR.record_calibration(st, "X", {"entry_date": "2026-06-01"}, {}, "2026-06-05")
    assert st["calibration_log"][0]["raw_return"] is None   # no crash, null outcome


def test_calibration_log_is_capped():
    st = {"calibration_log": [{"ticker": f"T{i}"} for i in range(305)]}
    TR.record_calibration(st, "NEW", {"entry_date": "x"}, {"avg_cost": 1, "price": 1}, "y")
    assert len(st["calibration_log"]) == 300   # bounded


# --------------------------------------------------------------------------
# HORIZON-RESOLUTION SCORER (2026-06-15): resolve a forecast the instant its
# horizon elapses -- mark-to-market vs the entry over the window the brain
# called -- WITHOUT selling. A conviction-held book barely sells, so exit-only
# scoring left n>=20 months-to-never. Pure/injected price_of, no network.
# --------------------------------------------------------------------------
def test_horizon_due_pure_math():
    assert TR._horizon_due("2026-01-01", 90, "2026-04-01") is True    # 90d elapsed -> due
    assert TR._horizon_due("2026-01-01", 90, "2026-03-31") is False   # 89d -> not yet
    assert TR._horizon_due("2026-01-01", 90, "2026-01-01") is False   # day 0
    # fail-closed on garbage / non-positive horizon -- never resolve what we can't date
    assert TR._horizon_due(None, 90, "2026-04-01") is False
    assert TR._horizon_due("2026-01-01", 0, "2027-01-01") is False
    assert TR._horizon_due("2026-01-01", "oops", "2026-04-01") is False


def test_horizon_resolves_held_forecast_without_selling():
    st = {"theses": {"NVDA": {"entry_date": "2026-01-01", "horizon_days": 90,
                              "outperform_prob": 0.7, "entry_price": 100.0,
                              "lens": "compounder", "conviction": "high"}}}
    out = TR.resolve_due_predictions(st, "2026-04-01", lambda t: 130.0)
    assert out == ["NVDA"]
    rec = st["calibration_log"][0]
    assert rec["predicted_outperform_prob"] == 0.7
    assert rec["raw_return"] == 0.3 and rec["resolved_by"] == "horizon"
    # the position is STILL HELD -- scoring churned nothing
    assert "NVDA" in st["theses"]
    assert st["theses"]["NVDA"]["horizon_resolved"] == "2026-04-01"


def test_horizon_not_due_is_not_resolved():
    st = {"theses": {"X": {"entry_date": "2026-01-01", "horizon_days": 180,
                           "outperform_prob": 0.6, "entry_price": 50.0}}}
    assert TR.resolve_due_predictions(st, "2026-03-01", lambda t: 99.0) == []
    assert not st.get("calibration_log")


def test_horizon_defers_when_price_missing():
    st = {"theses": {"X": {"entry_date": "2026-01-01", "horizon_days": 90,
                           "outperform_prob": 0.6, "entry_price": 50.0}}}
    assert TR.resolve_due_predictions(st, "2026-04-01", lambda t: None) == []   # no mark -> defer
    assert not st.get("calibration_log")
    assert "horizon_resolved" not in st["theses"]["X"]   # NOT stamped -> retried next cycle


def test_horizon_resolution_is_idempotent_and_blocks_exit_double_count():
    st = {"theses": {"X": {"entry_date": "2026-01-01", "horizon_days": 90,
                           "outperform_prob": 0.6, "entry_price": 50.0}}}
    assert TR.resolve_due_predictions(st, "2026-04-01", lambda t: 60.0) == ["X"]
    # second pass: already stamped -> no second record
    assert TR.resolve_due_predictions(st, "2026-04-02", lambda t: 70.0) == []
    assert len(st["calibration_log"]) == 1
    # a later FULL EXIT must NOT append a duplicate forecast record
    TR.record_calibration(st, "X", st["theses"]["X"], {"avg_cost": 50.0, "price": 80.0}, "2026-05-01")
    assert len(st["calibration_log"]) == 1   # forecast scored once, at its horizon


def test_horizon_skips_legacy_thesis_without_entry_price():
    st = {"theses": {"OLD": {"entry_date": "2026-01-01", "horizon_days": 90,
                             "outperform_prob": 0.6}}}   # pre-fix thesis, no entry_price
    assert TR.resolve_due_predictions(st, "2026-04-01", lambda t: 99.0) == []   # skip, no crash
    assert not st.get("calibration_log")


# --------------------------------------------------------------------------
# QUALITY GATE: the engine can never INITIATE a position in an F-grade name
# (this is the KBR class). A deterministic scorer is injected -- no network.
# --------------------------------------------------------------------------
def _scorer(table):
    """Build a fake compounder scorer from {ticker: composite_or_None}."""
    def _s(tk):
        comp = table.get(str(tk).upper())
        if comp is None and str(tk).upper() not in table:
            return None
        grade = "F" if (comp is not None and comp < 40) else (
            "D" if (comp is not None and comp < 55) else "B")
        return {"composite": comp, "grade": grade}
    return _s


def test_quality_gate_kills_f_grade_buy_kbr_class():
    kept, killed = TR.quality_gate([_buy("KBR", 3000, sector="industrials")],
                                   score_fn=_scorer({"KBR": 25.3}))
    assert kept == [] and len(killed) == 1
    assert killed[0][0] == "KBR" and "never INITIATES" in killed[0][1]


def test_quality_gate_kills_f_grade_even_when_tagged_special():
    # No lens, no exception: an F ('exit') name dies regardless of how it's tagged.
    o = {**_buy("KBR", 3000, sector="industrials"), "lens": "special_situation"}
    kept, killed = TR.quality_gate([o], score_fn=_scorer({"KBR": 25.3}))
    assert kept == [] and killed and killed[0][0] == "KBR"


def test_quality_gate_blocks_d_grade_plain_quality_buy():
    kept, killed = TR.quality_gate([_buy("XYZ", 2000, sector="software")],
                                   score_fn=_scorer({"XYZ": 48.0}))
    assert kept == [] and killed and "avoid" in killed[0][1]


def test_quality_gate_allows_d_grade_special_situation():
    o = {**_buy("SPNF", 2000, sector="industrials"), "lens": "spin-off catalyst"}
    kept, killed = TR.quality_gate([o], score_fn=_scorer({"SPNF": 48.0}))
    assert len(kept) == 1 and not killed   # event/asymmetry bet, not a quality bet


def _stale_scorer(tk):
    # A HIGH composite computed on STALE fundamentals — the exact hole: grade clears the
    # floor but the underlying data is dead-feed / stale.
    return {"composite": 88.0, "grade": "A", "stale": True}


def test_quality_gate_kills_stale_grade_plain_buy():
    # STALE-GRADE GUARD: an A-grade computed on stale data must NOT clear the quality floor
    # for a fresh BUY — fail-closed, held as cash (2026-07-02).
    kept, killed = TR.quality_gate([_buy("MU", 3000, sector="semis")], score_fn=_stale_scorer)
    assert kept == [] and len(killed) == 1
    assert killed[0][0] == "MU" and "STALE" in killed[0][1]


def test_quality_gate_stale_special_situation_still_keepable():
    # A tagged special situation on stale data stays keepable (thin-data zone; red team + probe cap).
    o = {**_buy("SPNF", 2000, sector="industrials"), "lens": "spin-off catalyst"}
    kept, killed = TR.quality_gate([o], score_fn=_stale_scorer)
    assert len(kept) == 1 and not killed


def test_quality_gate_fresh_high_grade_still_passes():
    # sanity: a FRESH high grade (no stale flag) passes unchanged — the guard only bites on stale.
    kept, killed = TR.quality_gate([_buy("NVDA", 3000, sector="semis")],
                                   score_fn=_scorer({"NVDA": 92.0}))
    assert len(kept) == 1 and not killed


def test_quality_gate_passes_high_grade_buy():
    kept, killed = TR.quality_gate([_buy("ANET", 4000, sector="networking")],
                                   score_fn=_scorer({"ANET": 92.9}))
    assert len(kept) == 1 and not killed


def test_quality_gate_unscoreable_plain_buy_fails_closed():
    # No score + not a special situation -> don't deploy blind (survive-first).
    kept, killed = TR.quality_gate([_buy("GHOST", 1000, sector="software")],
                                   score_fn=_scorer({}))
    assert kept == [] and killed and "could not verify" in killed[0][1]


def test_quality_gate_unscoreable_special_situation_is_kept():
    # A thin-data microcap special sit is the edge zone -- kept; red team guards it.
    o = {**_buy("TINY", 800, sector="industrials"), "lens": "deep microcap special situation"}
    kept, killed = TR.quality_gate([o], score_fn=_scorer({}))
    assert len(kept) == 1 and not killed


def test_quality_gate_never_touches_a_sell():
    sell = {"ticker": "KBR", "side": "sell", "shares": 10}
    kept, killed = TR.quality_gate([sell], score_fn=_scorer({"KBR": 25.3}))
    assert kept == [sell] and not killed   # cutting risk is always allowed


def test_quality_gate_drops_only_the_bad_buy_keeps_the_rest():
    orders = [_buy("KBR", 3000, sector="industrials"),
              _buy("ANET", 3000, sector="networking"),
              {"ticker": "OLD", "side": "sell", "shares": 5}]
    kept, killed = TR.quality_gate(orders, score_fn=_scorer({"KBR": 25.3, "ANET": 92.9}))
    tickers = {o["ticker"] for o in kept}
    assert tickers == {"ANET", "OLD"} and [k[0] for k in killed] == ["KBR"]


# ── get_household fail-open closed (Wave 4, 2026-07-02, TWO-KEY) ───────────────
from datetime import timedelta as _td


def _hh(total=100000.0):
    return {"ok": True, "total_value": total,
            "by_ticker": {"NVDA": {"value": 40000.0, "accounts": ["individual"]}}}


def _state_aged(hours):
    ts = (TR.datetime.now(TR.PACIFIC) - _td(hours=hours)).isoformat()
    return {"household": _hh(), "household_ts": ts}


def test_get_household_returns_fresh_when_cache_young(monkeypatch):
    monkeypatch.setattr(TR, "read_total_portfolio", lambda: {"ok": False})  # must NOT be called
    st = _state_aged(1)   # 1h < 6h max_age -> serve cache without refresh
    h = TR.get_household(st)
    assert h["ok"] is True and not h.get("stale")


def test_get_household_stale_fallback_stamped(monkeypatch):
    monkeypatch.setattr(TR, "read_total_portfolio", lambda: {"ok": False, "reason": "rh down"})
    st = _state_aged(10)  # >6h -> refresh -> fails -> last-good (10h < 48h ceiling)
    h = TR.get_household(st)
    assert h["ok"] is True and h.get("stale") is True
    assert h["stale_age_h"] >= 9 and "last-good" in h["stale_reason"]


def test_get_household_fails_closed_beyond_ceiling(monkeypatch):
    monkeypatch.setattr(TR, "read_total_portfolio", lambda: {"ok": False, "reason": "rh down"})
    st = _state_aged(50)  # older than 48h ceiling -> fail CLOSED
    h = TR.get_household(st)
    assert h.get("ok") is False


def test_get_household_no_cache_fails_closed(monkeypatch):
    monkeypatch.setattr(TR, "read_total_portfolio", lambda: {"ok": False, "reason": "rh down"})
    h = TR.get_household({})   # never read before, refresh fails
    assert h.get("ok") is False


def test_household_summary_flags_stale():
    port = {**_hh(), "stale": True, "stale_reason": "household refresh failed; serving last-good (12.0h old)"}
    txt = TR._household_summary(port)
    assert "STALE household" in txt and "size conservatively" in txt


def test_household_summary_clean_when_fresh():
    txt = TR._household_summary(_hh())
    assert "STALE household" not in txt


# ── Regime new-risk throttle (hard rail; two-key) ──────────────────────────────
# The macro/credit regime gate throttles NEW risk in code: bunker (CRISIS) vetoes
# every buy; selective (RISK_OFF) caps the cycle's new-buy deployment at half the
# settled cash. Sells/exits are NEVER touched, and a data outage never throttles.

_CRISIS = {"regime": "CRISIS", "deploy_posture": "bunker", "add_multiplier": 0.0}
_RISKOFF = {"regime": "RISK_OFF", "deploy_posture": "selective", "add_multiplier": 0.5}
_NEUTRAL = {"regime": "NEUTRAL", "deploy_posture": "normal", "add_multiplier": 1.0}


def test_regime_bunker_vetoes_every_buy():
    v = TR.validate_sandbox([_buy("MSFT", 3000, sector="megacap_tech")],
                            _snap(), regime=_CRISIS)
    assert v["ok"] is False
    assert any("bunker" in x for x in v["violations"])


def test_regime_bunker_still_allows_sells():
    snap = _snap(positions={"TSM": {"shares": 16, "price": 420, "equity": 6720}})
    v = TR.validate_sandbox([{"ticker": "TSM", "side": "sell", "shares": 10}],
                            snap, regime=_CRISIS)
    assert v["ok"] is True and len(v["approved"]) == 1


def test_regime_selective_caps_new_deployment_at_half_settled():
    # settled falls back to cash=20000; selective budget = 0.5 * 20000 = 10000.
    # A single $9k buy fits under the budget (and under the per-name cap).
    ok = TR.validate_sandbox([_buy("KO", 9000, sector="consumer")],
                             _snap(), regime=_RISKOFF)
    assert ok["ok"] is True
    # Two $7k buys = $14k > $10k regime budget -> the batch is rejected.
    over = TR.validate_sandbox([_buy("KO", 7000, sector="consumer"),
                                _buy("PEP", 7000, sector="consumer")],
                               _snap(), regime=_RISKOFF)
    assert over["ok"] is False
    assert any("selective" in x for x in over["violations"])


def test_regime_neutral_and_none_apply_no_throttle():
    # NEUTRAL (add_mult 1.0) and None both leave the full settled cash deployable.
    for reg in (_NEUTRAL, None):
        v = TR.validate_sandbox([_buy("KO", 12000, sector="consumer")],
                                _snap(), regime=reg)
        assert v["ok"] is True, reg


def test_regime_garbage_multiplier_fails_safe_to_no_throttle():
    # A malformed add_multiplier must never THROTTLE (fail-safe = deploy), and must
    # never AMPLIFY beyond 1.0 either.
    for bad in ("nope", float("nan"), -1.0, 5.0):
        v = TR.validate_sandbox([_buy("KO", 12000, sector="consumer")], _snap(),
                                regime={"regime": "X", "add_multiplier": bad})
        assert v["ok"] is True, bad


# ── Native-crypto household merge (2026-07-04) ─────────────────────────────────
# The broker household read prices EQUITIES only, so native BTC was silently dropped —
# understating net worth AND inflating the Law-14 chain % (which divides by the total).

def test_merge_missing_crypto_recovers_dropped_btc(tmp_path):
    pf = tmp_path / "portfolio.json"
    import json
    pf.write_text(json.dumps({"positions": [
        {"ticker": "BTC", "market_value": 14090.66},
        {"ticker": "IBIT", "market_value": 3800.0},     # equity ETF -> broker already has it
        {"ticker": "NVDA", "market_value": 58539.0},
    ]}), encoding="utf-8")
    bt = {"NVDA": {"value": 58539.0, "accounts": ["Individual"]},
          "IBIT": {"value": 3800.0, "accounts": ["Roth"]}}   # equity read: has IBIT, MISSING BTC
    bt2, tot2, merged = TR._merge_missing_crypto(dict(bt), 62339.0, pf_path=str(pf))
    assert merged == ["BTC"]                                  # only the dropped native crypto
    assert bt2["BTC"]["value"] == 14090.66 and abs(tot2 - (62339.0 + 14090.66)) < 1e-6
    assert bt2["IBIT"]["value"] == 3800.0                     # equity ETF untouched, not doubled


def test_merge_missing_crypto_no_double_count_and_fail_open(tmp_path):
    import json
    pf = tmp_path / "portfolio.json"
    pf.write_text(json.dumps({"positions": [{"ticker": "BTC", "market_value": 14090.66}]}), encoding="utf-8")
    # already present -> not merged again
    _, tot, m = TR._merge_missing_crypto({"BTC": {"value": 14090.66, "accounts": ["x"]}}, 14090.66, pf_path=str(pf))
    assert m == [] and abs(tot - 14090.66) < 1e-6
    # missing file -> fail-open no-op (never breaks a household read)
    bt, tot, m = TR._merge_missing_crypto({"NVDA": {"value": 100}}, 100.0, pf_path=str(tmp_path / "nope.json"))
    assert m == [] and tot == 100.0
