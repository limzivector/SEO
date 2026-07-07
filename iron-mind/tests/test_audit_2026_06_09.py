"""2026-06-09 full-audit regression suite.

Pins the fixes and the previously zero-coverage safety invariants found in the
system-wide audit:
  1. ARM switch fails safe on every garbage env value (the master live/safe flag).
  2. execute_order refuses any account but the pinned Agentic one.
  3. IPS panic-gate: a sell whose stated reason is an explicitly prohibited
     class (drawdown/panic/...) is blocked in code; thesis-break sells pass.
  4. Compounder score cache: degraded/partial/error results are NEVER cacheable.
  5. Cap coherence: the IPS, the deploy sizer, and the trader enforce ONE number.
  6. Playbook injection: both brains carry the FULL doctrine (Laws 0-13), and
     the retired 34% cap text is gone everywhere the brain reads.
Pure functions, no network.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR
import iron_mind_thesis as TH


def _snap(positions=None, cash=20000.0, equity=20000.0):
    return {"total_equity": equity, "cash": cash, "positions": positions or {}}


# ──────────────────────────────────────────────────────────────────────────────
# 1. ARM switch fail-safe (master live/safe flag -- zero coverage before)
# ──────────────────────────────────────────────────────────────────────────────
def test_is_armed_fails_safe_on_garbage(monkeypatch):
    for bad in ("", "0", "false", "no", "off", "True ", "armed", "1.0", "yes!",
                "TRUE​", "on_", " 1"):
        monkeypatch.setenv(TR.ARM_ENV, bad)
        # Only canonical true-ish values may arm; whitespace-padded canonical
        # values are stripped, so exclude those from the garbage set.
        if bad.strip().lower() in ("1", "true", "yes", "on"):
            continue
        assert not TR.is_armed(), f"garbage ARM value {bad!r} must NOT arm"
    monkeypatch.delenv(TR.ARM_ENV, raising=False)
    assert not TR.is_armed(), "unset ARM env must mean DRY-RUN"
    for good in ("1", "true", "YES", "on"):
        monkeypatch.setenv(TR.ARM_ENV, good)
        assert TR.is_armed(), f"canonical value {good!r} should arm"


# ──────────────────────────────────────────────────────────────────────────────
# 2. Account wall in execute_order (refuses non-pinned account before any I/O)
# ──────────────────────────────────────────────────────────────────────────────
def test_execute_order_refuses_wrong_account():
    o = {"ticker": "NVDA", "side": "buy", "notional": 1000}
    r = TR.execute_order(o, "000000000")
    assert not r.get("ok"), "order on a non-Agentic account must be refused"
    assert "REFUSED" in str(r.get("error", "")), r


# ──────────────────────────────────────────────────────────────────────────────
# 3. IPS panic-gate in validate_sandbox (sell-reason class check)
# ──────────────────────────────────────────────────────────────────────────────
def _sell(ticker, shares, reason):
    return {"ticker": ticker, "side": "sell", "shares": shares, "reason": reason}


def test_panic_class_sell_reason_blocked():
    snap = _snap(positions={"NVDA": {"shares": 10, "price": 200}})
    v = TR.validate_sandbox([_sell("NVDA", 10, "drawdown")], snap)
    assert not v["approved"], "literal panic-class reason must be blocked"
    assert any("IPS-prohibited" in x for x in v["violations"]), v["violations"]


def test_thesis_break_sell_reason_passes():
    snap = _snap(positions={"NVDA": {"shares": 10, "price": 200}})
    v = TR.validate_sandbox([_sell("NVDA", 10, "thesis_break")], snap)
    assert v["ok"] and len(v["approved"]) == 1, v["violations"]


def test_free_prose_thesis_reason_never_blocked():
    """Law 5 protection: a real sell reason citing the broken thesis is NOT
    panic-class even if it mentions price -- only the literal prohibited
    classes are blocked."""
    snap = _snap(positions={"MU": {"shares": 5, "price": 100}})
    v = TR.validate_sandbox(
        [_sell("MU", 5, "kill trigger fired: HBM pricing power lost to Samsung")], snap)
    assert v["ok"] and len(v["approved"]) == 1, v["violations"]


# ──────────────────────────────────────────────────────────────────────────────
# 4. Compounder score cache: degraded results are never cacheable
# ──────────────────────────────────────────────────────────────────────────────
def test_score_cache_completeness_contract():
    """2026-06-12: contract relaxed from all-8 to >=MIN_CACHEABLE_DIMS (the
    'partial board forever' fix). Honest near-complete grades (6-7/8 dims, ROIC
    present) ARE cacheable now; thin / errored / null / unscoreable / ROIC-
    missing are still refused -- those are the genuinely degraded results the
    original contract existed to keep out."""
    import iron_mind_compounder as CP
    n = len(CP.WEIGHTS)
    complete = {"composite": 80.0, "grade": "A", "scoreable": True,
                "integrity": {"n_available": n}}
    assert CP._score_cache_complete(complete), "a clean full grade must be cacheable"
    assert not CP._score_cache_complete({"_error": "429", **complete}), \
        "an errored result must NEVER be cached"
    # NEW: an honest near-complete grade (6/8, ROIC present) IS cacheable
    near = {"composite": 78.0, "scoreable": True,
            "integrity": {"n_available": CP.MIN_CACHEABLE_DIMS,
                          "insufficient_dimensions": ["valuation", "capital_intensity"]}}
    assert CP._score_cache_complete(near), \
        "a >=6/8-dim honest grade (ROIC present) must cache -- the whole point of the fix"
    # still refused: too thin (below the floor)
    thin = {"composite": 61.5, "scoreable": True,
            "integrity": {"n_available": CP.MIN_CACHEABLE_DIMS - 1}}
    assert not CP._score_cache_complete(thin), \
        "a grade below the dim floor is too thin to cache"
    # still refused: ROIC missing even if dim-count clears the floor
    no_roic = {"composite": 70.0, "scoreable": True,
               "integrity": {"n_available": n, "insufficient_dimensions": ["roic"]}}
    assert not CP._score_cache_complete(no_roic), \
        "ROIC is the mandatory core metric -- never cache a grade missing it"
    assert not CP._score_cache_complete({"composite": None, "scoreable": True,
                                          "integrity": {"n_available": n}}), \
        "a null composite must NEVER be cached"
    assert not CP._score_cache_complete({"composite": 70.0, "scoreable": False,
                                          "integrity": {"n_available": n}}), \
        "an unscoreable name must NEVER be cached"
    assert CP.MIN_CACHEABLE_DIMS < n, "the cache bar must be below all-8 or the bug returns"


# ──────────────────────────────────────────────────────────────────────────────
# 5. ONE cap everywhere: IPS == trader PER_NAME_CAP (the 20/34/60 contradiction)
# ──────────────────────────────────────────────────────────────────────────────
def test_single_position_cap_is_coherent():
    ips = TH.get_ips()
    assert abs(float(ips["max_single_position_pct"]) / 100.0 - TR.PER_NAME_CAP) < 1e-9, (
        f"IPS max_single_position_pct ({ips['max_single_position_pct']}%) must equal "
        f"trader PER_NAME_CAP ({TR.PER_NAME_CAP:.0%}) -- a contradicting cap makes "
        "the brain hedge sizing down")
    assert "rebalance" not in (ips.get("permitted_sell_reasons") or []), \
        "scheduled rebalancing of a taxable never-sell book is tax drag (Law 12)"
    assert ips.get("rebalance_frequency") == "never"


# ──────────────────────────────────────────────────────────────────────────────
# 6. Playbook injection + stale-cap text gone
# ──────────────────────────────────────────────────────────────────────────────
def test_trader_mandate_carries_full_playbook():
    m = TR.TRADER_MANDATE
    assert "THE FULL PLAYBOOK" in m, "playbook must be injected verbatim at boot"
    for law_marker in ("LAW 0", "Law 12", "Law 13", "DESTROYED"):
        assert law_marker in m, f"mandate is missing doctrine section {law_marker!r}"
    assert "34%" not in m, "retired 34% cap text must not reach the brain"
    assert f"{TR.PER_NAME_CAP:.0%}".rstrip("%") in m.replace("<=", ""), \
        "mandate must state the real per-name cap"


def test_no_stale_34_cap_anywhere_in_brain_text():
    """The 2026-06-08 cap raise (a0b434e) left 34% ghosts in prompt text; the
    audit found them in the trader mandate and the telegram system prompt.
    Pin: no brain-facing module ships a 34% cap string again."""
    import io
    for fname in ("iron_mind_trader.py", "iron_mind_telegram.py"):
        src = io.open(os.path.join(BASE_DIR, fname), encoding="utf-8").read()
        assert "34%" not in src, f"{fname} still mentions the retired 34% cap"


# ──────────────────────────────────────────────────────────────────────────────
# 7. Law 14: deterministic chain-exposure feed + doctrine present in both brains
# ──────────────────────────────────────────────────────────────────────────────
def test_chain_exposure_math():
    port = {"ok": True, "total_value": 100000.0, "by_ticker": {
        "NVDA": {"value": 30000.0}, "TSM": {"value": 23000.0},
        "LLY": {"value": 25000.0}, "MELI": {"value": 22000.0}}}
    ce = TR.chain_exposure(port)
    assert ce and abs(ce["pct"] - 0.53) < 1e-9 and ce["names"] == ["NVDA", "TSM"]
    assert TR.chain_exposure({"ok": False}) is None, "bad port must fail closed (None)"
    assert 0.30 <= TR.SILICON_CHAIN_LINE <= 0.60, "the line is a ratio of household equity"


def test_household_summary_carries_chain_line():
    port = {"ok": True, "total_value": 100000.0, "by_ticker": {
        "NVDA": {"value": 60000.0, "accounts": ["individual"]},
        "MA": {"value": 40000.0, "accounts": ["roth"]}}}
    s = TR._household_summary(port)
    assert "SILICON-CHAIN EXPOSURE" in s and "Law 14 ACTIVE" in s, \
        "above-the-line household must surface the active Law 14 state"


def test_law14_in_doctrine():
    assert "Law 14" in TR.TRADER_MANDATE or "LAW 14" in TR.TRADER_MANDATE
    assert "DIVERSIFY THE FAILURE MODE" in TR.TRADER_MANDATE, \
        "playbook Law 14 must reach the brain verbatim"
    assert "never forces a trim" in TR.TRADER_MANDATE.lower() or \
           "never force" in TR.TRADER_MANDATE.lower()


def test_spine_in_doctrine():
    """Operator-ratified 2026-06-11: the epistemic spine must reach both brains
    verbatim -- pressure is not information, unverified claims move nothing."""
    m = TR.TRADER_MANDATE
    assert "THE SPINE" in m, "spine law must be injected into the trader mandate"
    assert "Pressure is not information" in m
    assert "The number stands" in m
    assert "My verdict is unchanged" in m, \
        "override protocol: execute his call, state the verdict unchanged"


# ──────────────────────────────────────────────────────────────────────────────
# 8. Chat-staged trades (one mind, two keys)
# ──────────────────────────────────────────────────────────────────────────────
def test_stage_rejects_bad_input_and_oversize():
    assert not TR.stage_chat_trade(None).get("ok")
    assert not TR.stage_chat_trade([]).get("ok")
    too_many = [{"side": "buy", "ticker": "NVDA", "notional": 100}] * (TR.MAX_ORDERS_PER_CYCLE + 1)
    r = TR.stage_chat_trade(too_many)
    assert not r.get("ok") and "max" in r.get("error", "")


def test_execute_refuses_without_stage_and_wrong_id(monkeypatch):
    monkeypatch.setattr(TR, "load_state", lambda: {"staged_chat_trade": None})
    monkeypatch.setattr(TR, "_cycle_inflight", lambda: False)
    assert not TR.execute_staged_trade("123456").get("ok"), "nothing staged must refuse"
    staged = {"staged_chat_trade": {"id": "111111", "ts": "2026-06-09T10:00:00-07:00",
                                      "orders": [{"side": "buy", "ticker": "NVDA", "notional": 100}]}}
    monkeypatch.setattr(TR, "load_state", lambda: dict(staged))
    r = TR.execute_staged_trade("999999")
    assert not r.get("ok") and "mismatch" in r.get("error", ""), "wrong id must refuse"


def test_execute_refuses_mid_cycle(monkeypatch):
    monkeypatch.setattr(TR, "_cycle_inflight", lambda: True)
    r = TR.execute_staged_trade("123456")
    assert not r.get("ok") and "mid-flight" in r.get("error", ""), \
        "two writers on the state file is the bug this guard exists for"


def test_staged_batch_expires(monkeypatch):
    staged = {"staged_chat_trade": {"id": "111111", "ts": "2026-06-09T00:00:00-07:00",
                                      "orders": [{"side": "buy", "ticker": "NVDA", "notional": 100}]}}
    monkeypatch.setattr(TR, "_cycle_inflight", lambda: False)
    monkeypatch.setattr(TR, "load_state", lambda: dict(staged))
    monkeypatch.setattr(TR, "save_state", lambda s: None)
    r = TR.execute_staged_trade("111111")
    assert not r.get("ok") and "expired" in r.get("error", ""), \
        "a stale staged batch must die, never execute at moved prices"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
