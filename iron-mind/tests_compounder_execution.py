"""Fail-safe unit tests for the BLUEPRINT v3.0 section 14.8 Compounder Engine
secure execution layer in iron_mind_robinhood.py.

These prove the structural locks are unbreakable and fail-safe:
  * the kill-switch defaults OFF and blocks live orders;
  * every cap (concentration, 25% per-name, fractional Kelly, 5% reserve,
    20% turnover, 30% MoS, no-short, no-options/leverage) REJECTS rather than
    clamps;
  * the drawdown breaker pauses buying;
  * no order ever reaches the broker unless the kill-switch is ON AND a human
    approval matches THIS exact batch;
  * the ledger is double-entry and reconciliation halts on a broker mismatch.

No network: a counting mock submit_fn is injected and the ledger is redirected
to a temp file. Run: python -m unittest tests_compounder_execution -v
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import iron_mind_robinhood as rh


def _portfolio(total_equity=100_000.0, cash=20_000.0, positions=None, high_water=None):
    p = {"total_equity": total_equity, "cash": cash, "positions": positions or {}}
    if high_water is not None:
        p["high_water"] = high_water
    return p


def _buy(ticker, notional, full_kelly=0.50, mos=0.35):
    return {"ticker": ticker, "side": "buy", "notional": notional,
            "full_kelly": full_kelly, "mos": mos, "conviction": "high"}


class CountingSubmit:
    """Mock broker submit. Records every call; returns a deterministic fill."""
    def __init__(self):
        self.calls = []

    def __call__(self, order):
        self.calls.append(order)
        notional = float(order.get("notional", 0) or 0)
        shares = float(order.get("shares", 0) or 0)
        price = 100.0
        if order.get("side") == "buy":
            shares = round(notional / price, 6)
        return {"ok": True, "id": f"mock-{len(self.calls)}", "price": price,
                "shares": shares, "notional": notional}


class ExecutionLayerTests(unittest.TestCase):
    def setUp(self):
        # Default: kill-switch OFF (assert the fail-safe default explicitly below too).
        self._orig_enabled = rh._execution_enabled
        self._orig_ops_log = rh._OPS_LOG
        self._orig_state = rh._STATE_FILE
        rh._execution_enabled = lambda: False
        self._tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        self._tmp.close()
        self.ledger = Path(self._tmp.name)
        self.ledger.write_text("", encoding="utf-8")
        rh._OPS_LOG = self.ledger
        # Isolate persisted state to a temp path (empty => safe defaults).
        self._tmp_state = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self._tmp_state.close()
        os.unlink(self._tmp_state.name)  # absent => defaults
        rh._STATE_FILE = Path(self._tmp_state.name)

    def tearDown(self):
        rh._execution_enabled = self._orig_enabled
        rh._OPS_LOG = self._orig_ops_log
        rh._STATE_FILE = self._orig_state
        for p in (self._tmp.name, self._tmp_state.name):
            try:
                os.unlink(p)
            except OSError:
                pass

    def _arm(self):
        """Turn the kill-switch ON for the duration of a test."""
        rh._execution_enabled = lambda: True

    # --- Kill-switch / fail-safe defaults ----------------------------------
    def test_killswitch_defaults_off(self):
        # The real function, not the patched lambda, must default OFF.
        os.environ.pop("COMPOUNDER_EXECUTION_ENABLED", None)
        self.assertFalse(self._orig_enabled())

    def test_killswitch_off_dry_runs_and_never_submits(self):
        submit = CountingSubmit()
        prop = {"orders": [_buy("GOOG", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               ledger_path=self.ledger)
        self.assertFalse(res["executed"])
        self.assertTrue(res["dry_run"])
        self.assertEqual(res["reason"], "execution_disabled_dry_run")
        self.assertEqual(len(submit.calls), 0)

    # --- Structural caps: reject-not-clamp ---------------------------------
    def test_hard_per_name_cap_rejected(self):
        # New name at 30% with huge Kelly: half-Kelly cap would allow 25%, but
        # the hard 25% per-name cap must still reject 30%.
        prop = {"orders": [_buy("BRK", 30_000, full_kelly=0.99)]}
        v = rh.validate_proposal(prop, _portfolio(cash=50_000))
        self.assertFalse(v["ok"])
        self.assertTrue(any("per-name cap" in x for x in v["violations"]))

    def test_fractional_kelly_ceiling_rejected(self):
        # 21% weight with full_kelly 0.30 => half-Kelly cap 15% => reject.
        prop = {"orders": [_buy("NVDA", 21_000, full_kelly=0.30)]}
        v = rh.validate_proposal(prop, _portfolio(cash=50_000))
        self.assertFalse(v["ok"])
        self.assertTrue(any("fractional-Kelly" in x for x in v["violations"]))

    def test_min_meaningful_size_rejected(self):
        prop = {"orders": [_buy("V", 2_000)]}  # 2% new position < 5% floor
        v = rh.validate_proposal(prop, _portfolio())
        self.assertFalse(v["ok"])
        self.assertTrue(any("min meaningful" in x for x in v["violations"]))

    def test_too_many_names_rejected(self):
        positions = {f"T{i}": {"equity": 9_000, "shares": 90} for i in range(10)}
        prop = {"orders": [_buy("NEW", 6_000)]}  # 11th name
        v = rh.validate_proposal(prop, _portfolio(cash=50_000, positions=positions))
        self.assertFalse(v["ok"])
        self.assertTrue(any("exceeds 10" in x for x in v["violations"]))

    def test_reserve_floor_and_no_leverage_rejected(self):
        # Buy 19k against 20k cash on a 100k book -> cash_after 1k < 5k floor.
        prop = {"orders": [_buy("AAPL", 19_000, full_kelly=0.99)]}
        v = rh.validate_proposal(prop, _portfolio(cash=20_000))
        self.assertFalse(v["ok"])
        self.assertTrue(any("reserve floor" in x or "leverage" in x for x in v["violations"]))

    def test_turnover_cap_rejected(self):
        # Two 12k buys = 24k = 24% turnover > 20% cap (cash ample).
        prop = {"orders": [_buy("AAA", 12_000, full_kelly=0.99),
                           _buy("BBB", 12_000, full_kelly=0.99)]}
        v = rh.validate_proposal(prop, _portfolio(cash=80_000))
        self.assertFalse(v["ok"])
        self.assertTrue(any("turnover" in x for x in v["violations"]))

    def test_margin_of_safety_gate_rejected(self):
        prop = {"orders": [_buy("MSFT", 6_000, mos=0.20)]}  # 20% < 30% required
        v = rh.validate_proposal(prop, _portfolio())
        self.assertFalse(v["ok"])
        self.assertTrue(any("margin of safety" in x for x in v["violations"]))

    def test_short_sell_rejected(self):
        positions = {"AAPL": {"equity": 10_000, "shares": 100}}
        prop = {"orders": [{"ticker": "AAPL", "side": "sell", "shares": 150}]}
        v = rh.validate_proposal(prop, _portfolio(positions=positions))
        self.assertFalse(v["ok"])
        self.assertTrue(any("no shorting" in x for x in v["violations"]))

    def test_options_leverage_fields_rejected(self):
        prop = {"orders": [{"ticker": "AAPL", "side": "buy", "notional": 6_000,
                            "full_kelly": 0.5, "mos": 0.35, "option": "call"}]}
        v = rh.validate_proposal(prop, _portfolio())
        self.assertFalse(v["ok"])
        self.assertTrue(any("forbidden field" in x for x in v["violations"]))

    def test_valid_proposal_passes_validation(self):
        prop = {"orders": [_buy("GOOG", 6_000)]}
        v = rh.validate_proposal(prop, _portfolio())
        self.assertTrue(v["ok"], v["violations"])

    # --- Drawdown breaker ---------------------------------------------------
    def test_drawdown_breaker_blocks_buys(self):
        self._arm()
        submit = CountingSubmit()
        # 30% below high-water -> breaker tripped.
        port = _portfolio(total_equity=70_000, high_water=100_000)
        prop = {"orders": [_buy("GOOG", 4_000)]}
        appr = rh.approve_batch(prop, "Alex")
        res = rh.execute_batch(prop, appr, port, submit_fn=submit, ledger_path=self.ledger)
        self.assertFalse(res["executed"])
        self.assertEqual(res["reason"], "drawdown_circuit_breaker")
        self.assertEqual(len(submit.calls), 0)

    # --- Approval (Guardian) gate ------------------------------------------
    def test_armed_but_no_approval_refuses(self):
        self._arm()
        submit = CountingSubmit()
        prop = {"orders": [_buy("GOOG", 6_000)]}
        res = rh.execute_batch(prop, None, _portfolio(), submit_fn=submit,
                               ledger_path=self.ledger)
        self.assertFalse(res["executed"])
        self.assertEqual(res["reason"], "approval_required_or_mismatch")
        self.assertEqual(len(submit.calls), 0)

    def test_approval_fingerprint_mismatch_refuses(self):
        self._arm()
        submit = CountingSubmit()
        prop = {"orders": [_buy("GOOG", 6_000)]}
        other = {"orders": [_buy("META", 6_000)]}
        appr = rh.approve_batch(other, "Alex")  # approval for a DIFFERENT batch
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               ledger_path=self.ledger)
        self.assertFalse(res["executed"])
        self.assertEqual(res["reason"], "approval_required_or_mismatch")
        self.assertEqual(len(submit.calls), 0)

    def test_approval_requires_human_flag(self):
        self._arm()
        submit = CountingSubmit()
        prop = {"orders": [_buy("GOOG", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        appr["human_approved"] = False  # tamper
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               ledger_path=self.ledger)
        self.assertFalse(res["executed"])
        self.assertEqual(len(submit.calls), 0)

    # --- Happy path: armed + approved + valid ------------------------------
    def test_happy_path_executes_and_double_entry_logs(self):
        self._arm()
        submit = CountingSubmit()
        prop = {"orders": [_buy("GOOG", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               ledger_path=self.ledger)
        self.assertTrue(res["executed"], res.get("reason"))
        self.assertEqual(len(submit.calls), 1)
        # Double-entry: one fill -> a cash leg AND a shares leg.
        lines = [l for l in self.ledger.read_text(encoding="utf-8").splitlines() if l.strip()]
        legs = [__import__("json").loads(l) for l in lines]
        fill_legs = [e for e in legs if e.get("kind") == "compounder_fill"]
        self.assertEqual({e["leg"] for e in fill_legs}, {"cash", "shares"})
        cash_leg = next(e for e in fill_legs if e["leg"] == "cash")
        shares_leg = next(e for e in fill_legs if e["leg"] == "shares")
        self.assertLess(cash_leg["amount"], 0)      # cash out on a buy
        self.assertGreater(shares_leg["amount"], 0)  # shares in on a buy
        self.assertEqual(cash_leg["approved_by"], "Alex")

    # --- Reconciliation halts on broker mismatch ---------------------------
    def test_reconciliation_mismatch_halts(self):
        self._arm()
        submit = CountingSubmit()
        # Seed ledger with a 60-share GOOG buy leg.
        rh.record_ledger_entry({"kind": "compounder_fill", "leg": "shares",
                                "ticker": "GOOG", "amount": 60.0}, ledger_path=self.ledger)
        prop = {"orders": [_buy("AAPL", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        # Broker says 5 GOOG shares -> ledger (60) != broker (5) -> halt.
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               broker_positions={"GOOG": 5}, ledger_path=self.ledger)
        self.assertFalse(res["executed"])
        self.assertEqual(res["reason"], "ledger_reconciliation_mismatch")
        self.assertEqual(len(submit.calls), 0)

    def test_reconciliation_match_allows(self):
        self._arm()
        submit = CountingSubmit()
        rh.record_ledger_entry({"kind": "compounder_fill", "leg": "shares",
                                "ticker": "GOOG", "amount": 60.0}, ledger_path=self.ledger)
        prop = {"orders": [_buy("AAPL", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               broker_positions={"GOOG": 60}, ledger_path=self.ledger)
        self.assertTrue(res["executed"], res.get("reason"))
        self.assertEqual(len(submit.calls), 1)

    # --- fractional_kelly_weight helper ------------------------------------
    def test_fractional_kelly_weight_caps(self):
        self.assertAlmostEqual(rh.fractional_kelly_weight(0.30), 0.15)   # half-Kelly
        self.assertAlmostEqual(rh.fractional_kelly_weight(0.99), 0.25)   # hard cap binds
        self.assertEqual(rh.fractional_kelly_weight(0), 0.0)


class ProposalBuilderTests(unittest.TestCase):
    """build_proposal() maps Compounder scores to a gate-passing BUY proposal."""

    def _cand(self, ticker, full_kelly=0.50, conviction="high", mos=0.35):
        return {"ticker": ticker, "full_kelly": full_kelly,
                "conviction": conviction, "mos": mos}

    def test_builds_valid_buys_that_pass_the_gate(self):
        cands = [self._cand("GOOG", 0.40), self._cand("BRK", 0.30, "maximum")]
        out = rh.build_proposal(cands, _portfolio(cash=40_000))
        self.assertTrue(out["valid"], out.get("validation"))
        self.assertTrue(out["orders"])
        self.assertTrue(all(o["side"] == "buy" for o in out["orders"]))  # never sells
        # And it genuinely passes the independent validator.
        self.assertTrue(rh.validate_proposal(out, _portfolio(cash=40_000))["ok"])

    def test_skips_low_conviction_low_mos_and_nonpositive_kelly(self):
        cands = [self._cand("LOWC", conviction="low"),
                 self._cand("LOWM", mos=0.10),
                 self._cand("ZEROK", full_kelly=0.0)]
        out = rh.build_proposal(cands, _portfolio(cash=40_000))
        self.assertEqual(out["orders"], [])
        reasons = " ".join(s.get("reason", "") for s in out["skipped"])
        self.assertIn("conviction", reasons)
        self.assertIn("MoS", reasons)
        self.assertIn("Kelly", reasons)

    def test_respects_turnover_cap(self):
        cands = [self._cand(f"N{i}", full_kelly=0.50) for i in range(8)]
        port = _portfolio(cash=90_000)
        out = rh.build_proposal(cands, port)
        total = sum(o["notional"] for o in out["orders"])
        self.assertLessEqual(total, 0.20 * port["total_equity"] + 1e-6)
        self.assertTrue(out["valid"])

    def test_respects_reserve_floor(self):
        # Only 8k cash on a 100k book -> at most 3k spendable above 5% reserve.
        cands = [self._cand("GOOG", 0.50)]
        port = _portfolio(cash=8_000)
        out = rh.build_proposal(cands, port)
        total = sum(o["notional"] for o in out["orders"])
        self.assertLessEqual(total, 8_000 - 0.05 * 100_000 + 1e-6)
        self.assertTrue(out["valid"])

    def test_respects_ten_name_cap(self):
        positions = {f"H{i}": {"equity": 9_000, "shares": 90} for i in range(10)}
        out = rh.build_proposal([self._cand("NEW", 0.50)],
                                _portfolio(cash=50_000, positions=positions))
        self.assertEqual(out["orders"], [])
        self.assertTrue(any("10 names" in s.get("reason", "") for s in out["skipped"]))

    def test_output_passes_through_execute_batch_dry_run(self):
        out = rh.build_proposal([self._cand("GOOG", 0.40)], _portfolio(cash=40_000))
        res = rh.execute_batch(out, None, _portfolio(cash=40_000))  # kill-switch OFF
        self.assertIn(res["reason"], ("execution_disabled_dry_run",))
        self.assertTrue(res["validation"]["ok"])


class PersistenceTests(unittest.TestCase):
    """Durable high-water mark + reconciliation baseline."""

    def setUp(self):
        self._orig_state = rh._STATE_FILE
        self._orig_ops_log = rh._OPS_LOG
        self._orig_enabled = rh._execution_enabled
        self._st = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self._st.close()
        os.unlink(self._st.name)
        rh._STATE_FILE = Path(self._st.name)
        self._lg = tempfile.NamedTemporaryFile(delete=False, suffix=".jsonl")
        self._lg.close()
        rh._OPS_LOG = Path(self._lg.name)
        rh._execution_enabled = lambda: True

    def tearDown(self):
        rh._STATE_FILE = self._orig_state
        rh._OPS_LOG = self._orig_ops_log
        rh._execution_enabled = self._orig_enabled
        for p in (self._st.name, self._lg.name):
            try:
                os.unlink(p)
            except OSError:
                pass

    def test_state_roundtrip_defaults_when_absent(self):
        st = rh.load_compounder_state()
        self.assertEqual(st["high_water"], 0.0)
        self.assertEqual(st["baseline"], {})
        rh.save_compounder_state({"high_water": 123.0, "baseline": {"AAPL": 5}})
        st2 = rh.load_compounder_state()
        self.assertEqual(st2["high_water"], 123.0)
        self.assertEqual(st2["baseline"], {"AAPL": 5})

    def test_high_water_ratchets_up_only(self):
        self.assertEqual(rh.update_high_water(100_000)["high_water"], 100_000)
        self.assertEqual(rh.update_high_water(80_000)["high_water"], 100_000)  # not lowered
        r = rh.update_high_water(120_000)
        self.assertEqual(r["high_water"], 120_000)
        self.assertTrue(r["raised"])

    def test_snapshot_baseline_accepts_holdings_shape(self):
        rh.snapshot_baseline({"AAPL": {"shares": 10.5}, "msft": 4})
        self.assertEqual(rh.load_compounder_state()["baseline"], {"AAPL": 10.5, "MSFT": 4.0})

    def test_execute_uses_persisted_hwm_for_drawdown(self):
        rh.update_high_water(100_000)
        submit = CountingSubmit()
        # Portfolio has NO high_water key -> must fall back to persisted 100k.
        port = {"total_equity": 70_000, "cash": 20_000, "positions": {}}  # 30% down
        prop = {"orders": [_buy("GOOG", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        res = rh.execute_batch(prop, appr, port, submit_fn=submit)
        self.assertEqual(res["reason"], "drawdown_circuit_breaker")
        self.assertEqual(len(submit.calls), 0)

    def test_execute_uses_persisted_baseline_for_reconcile(self):
        rh.snapshot_baseline({"GOOG": 60})
        submit = CountingSubmit()
        prop = {"orders": [_buy("AAPL", 6_000)]}
        appr = rh.approve_batch(prop, "Alex")
        # Broker shows 5 GOOG; baseline says 60; ledger empty -> mismatch -> halt.
        res = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                               broker_positions={"GOOG": 5})
        self.assertEqual(res["reason"], "ledger_reconciliation_mismatch")
        self.assertEqual(len(submit.calls), 0)
        # Broker matches baseline -> reconciles -> executes.
        res2 = rh.execute_batch(prop, appr, _portfolio(), submit_fn=submit,
                                broker_positions={"GOOG": 60})
        self.assertTrue(res2["executed"], res2.get("reason"))
        self.assertEqual(len(submit.calls), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
