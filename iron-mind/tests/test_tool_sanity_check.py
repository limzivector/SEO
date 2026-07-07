"""
Regression tests for the tool sanity check halt/warn system (Step 6, 2026-05-24).

Tests cover:
  - get_portfolio all-zeros -> halt  (exact 2026-05-24 incident replay)
  - get_portfolio legitimate empty -> no halt
  - get_portfolio all market_values zero with positions -> halt
  - finviz_quote null price -> warn, not halt
  - supa_get empty -> no halt (legitimate clean-AR result)
"""
from __future__ import annotations
import sys
import os
import json
import tempfile
import unittest

# Resolve the project root and make sure it is importable
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

from iron_mind_tools import _sanity_check_result, dispatch, TOOL_IMPLS


class TestSanityCheckDirect(unittest.TestCase):
    """Unit tests for _sanity_check_result() — no I/O, no LLM, no Telegram."""

    # ── 1. Portfolio all-zeros: halt ─────────────────────────────────────────
    def test_get_portfolio_all_zeros_halts(self):
        """Exact 2026-05-24 incident: position_count > 0 but known_market_value == 0."""
        result = {
            "ok": True,
            "summary": {"total_value": 0, "brokerage_value": 0, "cash": 0},
            "positions": [
                {"ticker": "NVDA", "shares": 0, "market_value": 0},
                {"ticker": "MSFT", "shares": 0, "market_value": 0},
                {"ticker": "SPGI", "shares": 0, "market_value": 0},
            ],
            "known_market_value": 0,
            "position_count": 3,
            "last_updated": "unknown",
        }
        ok, severity, reason = _sanity_check_result("get_portfolio", result)
        self.assertFalse(ok, "Should have flagged the all-zeros anomaly")
        self.assertEqual(severity, "halt", "Zero portfolio must be halt severity")
        self.assertIn("known_market_value", reason)

    # ── 2. Portfolio legitimate empty: no halt ───────────────────────────────
    def test_get_portfolio_legitimate_empty_does_not_halt(self):
        """User with zero positions: known_market_value == 0 is fine if position_count == 0."""
        result = {
            "ok": True,
            "summary": {"total_value": 0},
            "positions": [],
            "known_market_value": 0,
            "position_count": 0,
            "last_updated": "2026-05-24T08:00:00-07:00",
        }
        ok, severity, reason = _sanity_check_result("get_portfolio", result)
        self.assertTrue(ok, f"Legitimate empty portfolio should NOT halt. Got: {reason}")

    # ── 3. Portfolio positions present, all market_values zero: halt ─────────
    def test_get_portfolio_all_positions_zero_market_value_halts(self):
        """Positions exist with shares, but all market_value fields are 0 (stale prices)."""
        result = {
            "ok": True,
            "summary": {"total_value": 0},
            "positions": [
                {"ticker": "NVDA", "shares": 50, "avg_cost": 115.0, "market_value": 0},
                {"ticker": "MSFT", "shares": 100, "avg_cost": 280.0, "market_value": 0},
            ],
            "known_market_value": 0,
            "position_count": 2,
        }
        ok, severity, reason = _sanity_check_result("get_portfolio", result)
        self.assertFalse(ok, "All-zero market_values should halt")
        self.assertEqual(severity, "halt")
        self.assertIn("market_value", reason)

    # ── 4. finviz_quote null price: warn, NOT halt ───────────────────────────
    def test_finviz_null_price_warns_not_halts(self):
        """finviz_quote returning Price='-' for NVDA: warn but continue."""
        result = {
            "Price": "-",
            "Market Cap": "-",
            "P/E": "-",
            "_ticker": "NVDA",
            "_fetched_at": "2026-05-24T13:34:00",
        }
        ok, severity, reason = _sanity_check_result("finviz_quote", result)
        self.assertFalse(ok, "Price='-' should flag an anomaly")
        self.assertEqual(severity, "warn", "Price='-' must be WARN, never HALT")

    # ── 5. supa_get empty result: no halt ────────────────────────────────────
    def test_supa_get_overdue_invoices_empty_does_not_halt(self):
        """Empty supa_get is a legitimate result (no overdue invoices = clean AR)."""
        result = {
            "ok": True,
            "table": "invoices",
            "count": 0,
            "rows": [],
        }
        ok, severity, reason = _sanity_check_result("supa_get", result)
        self.assertTrue(ok, f"Empty supa_get should NOT halt. Got: {reason}")


class TestDispatchSanityIntegration(unittest.TestCase):
    """Integration tests that exercise dispatch() with a mocked tool implementation.

    These verify that dispatch() correctly wraps results with _sanity_halt or
    _sanity_warning based on _sanity_check_result().
    """

    def _register_mock(self, tool_name, mock_fn):
        """Register a mock in TOOL_IMPLS; returns original for teardown."""
        original = TOOL_IMPLS.get(tool_name)
        TOOL_IMPLS[tool_name] = mock_fn
        return original

    def _restore(self, tool_name, original):
        if original is not None:
            TOOL_IMPLS[tool_name] = original
        elif tool_name in TOOL_IMPLS:
            del TOOL_IMPLS[tool_name]

    def test_dispatch_get_portfolio_all_zeros_returns_sanity_halt(self):
        """dispatch('get_portfolio') with all-zeros result must return _sanity_halt."""
        def _mock():
            return {
                "ok": True,
                "summary": {},
                "positions": [{"ticker": "X", "market_value": 0}],
                "known_market_value": 0,
                "position_count": 1,
            }
        orig = self._register_mock("get_portfolio", _mock)
        try:
            result = dispatch("get_portfolio", {})
            self.assertTrue(
                result.get("_sanity_halt"),
                f"Expected _sanity_halt=True in dispatch result, got: {result}",
            )
            self.assertEqual(result.get("_sanity_tool"), "get_portfolio")
        finally:
            self._restore("get_portfolio", orig)

    def test_dispatch_finviz_quote_bad_price_attaches_warning(self):
        """dispatch('finviz_quote') with Price='-' must attach _sanity_warning, not halt."""
        def _mock(ticker="NVDA"):
            return {"Price": "-", "_ticker": ticker, "_fetched_at": "2026-05-24"}
        orig = self._register_mock("finviz_quote", _mock)
        try:
            result = dispatch("finviz_quote", {"ticker": "NVDA"})
            self.assertNotIn(
                "_sanity_halt", result,
                "finviz_quote warn must NOT produce a halt",
            )
            self.assertIn(
                "_sanity_warning", result,
                "finviz_quote warn must attach _sanity_warning",
            )
        finally:
            self._restore("finviz_quote", orig)


class TestSmokeIncidentReplay(unittest.TestCase):
    """Smoke test: replay the exact 2026-05-24 13:34 PT portfolio anomaly."""

    def test_2026_05_24_incident_replay(self):
        """The exact zeros result from the incident must produce halt."""
        # Reconstructed from Telegram logs: get_portfolio returned all zeros
        incident_result = {
            "ok": True,
            "summary": {
                "total_value": 0,
                "brokerage_value": 0,
                "roth_ira_value": 0,
                "buying_power": 0,
                "btc_amount": 0,
                "last_price_update": None,
            },
            "positions": [
                {"ticker": "NVDA", "shares": 0, "avg_cost": 0, "market_value": 0,
                 "account": "brokerage", "theme": "ai_infrastructure"},
                {"ticker": "MSFT", "shares": 0, "avg_cost": 0, "market_value": 0,
                 "account": "roth_ira", "theme": "hyperscaler"},
            ],
            "known_market_value": 0,
            "theme_breakdown": {},
            "position_count": 2,
            "last_updated": "unknown",
        }
        ok, severity, reason = _sanity_check_result("get_portfolio", incident_result)
        self.assertFalse(ok, "Incident result must be flagged")
        self.assertEqual(severity, "halt", "Incident must halt — never synthesize on this")
        self.assertNotEqual(reason, "", "Must explain why it halted")


if __name__ == "__main__":
    unittest.main(verbosity=2)
