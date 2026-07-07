"""
tests_authority.py — Central Authority Boundary Regression Tests (v11.8)

Validates decide cells, risk floors, safe filters, perms gate delegations,
and fail-closed error boundaries inside iron_mind_authority and its callers.

Run: python -m unittest tests_authority.py
"""
from __future__ import annotations

import unittest
from unittest.mock import patch, MagicMock

import iron_mind_authority as AUTH
import iron_mind_perms as PERMS
import iron_mind_supabase as SUPABASE


class TestCentralAuthorityBoundary(unittest.TestCase):

    def test_decide_logic(self):
        """decide() must strictly mirror risk x mode constraints and fail closed on invalid inputs."""
        # LOW risk always allows
        self.assertEqual(AUTH.decide("x", AUTH.RISK_LOW, AUTH.MODE_STRICT), "allow")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_LOW, AUTH.MODE_BALANCED), "allow")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_LOW, AUTH.MODE_FREE), "allow")

        # MEDIUM risk auto-runs only in balanced/free
        self.assertEqual(AUTH.decide("x", AUTH.RISK_MEDIUM, AUTH.MODE_STRICT), "confirm")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_MEDIUM, AUTH.MODE_BALANCED), "allow")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_MEDIUM, AUTH.MODE_FREE), "allow")

        # HIGH risk auto-runs only in free
        self.assertEqual(AUTH.decide("x", AUTH.RISK_HIGH, AUTH.MODE_STRICT), "confirm")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_HIGH, AUTH.MODE_BALANCED), "confirm")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_HIGH, AUTH.MODE_FREE), "allow")

        # CRITICAL risk never auto-runs (always confirm)
        self.assertEqual(AUTH.decide("x", AUTH.RISK_CRITICAL, AUTH.MODE_FREE), "confirm")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_CRITICAL, AUTH.MODE_BALANCED), "confirm")

        # Unknown risk or mode must FAIL CLOSED to confirm
        self.assertEqual(AUTH.decide("x", "garbage_risk", AUTH.MODE_FREE), "confirm")
        self.assertEqual(AUTH.decide("x", AUTH.RISK_HIGH, "garbage_mode"), "confirm")

    def test_risk_floor_escalates(self):
        """risk_floor() must escalate a tool's risk to the minimum floor and never lower it."""
        # supa_delete minimum floor is HIGH
        self.assertEqual(AUTH.risk_floor("supa_delete", AUTH.RISK_LOW), AUTH.RISK_HIGH)
        self.assertEqual(AUTH.risk_floor("supa_delete", AUTH.RISK_MEDIUM), AUTH.RISK_HIGH)
        self.assertEqual(AUTH.risk_floor("supa_delete", AUTH.RISK_HIGH), AUTH.RISK_HIGH)
        self.assertEqual(AUTH.risk_floor("supa_delete", AUTH.RISK_CRITICAL), AUTH.RISK_CRITICAL)  # does not lower

        # place_order minimum floor is CRITICAL
        self.assertEqual(AUTH.risk_floor("place_order", AUTH.RISK_LOW), AUTH.RISK_CRITICAL)
        self.assertEqual(AUTH.risk_floor("place_order", AUTH.RISK_HIGH), AUTH.RISK_CRITICAL)

        # Non-gated tool remains unchanged
        self.assertEqual(AUTH.risk_floor("some_harmless_getter", AUTH.RISK_LOW), AUTH.RISK_LOW)

    def test_perms_gate_delegation(self):
        """perms.gate() must correctly route logic to authority and handle overrides/errors."""
        # Clean authed gate proceeds
        res = PERMS.gate("some_getter", {"authorize": True}, AUTH.RISK_LOW, "preview text")
        self.assertIsNone(res)

        # Balanced + medium risk should auto-run (returns None)
        with patch("iron_mind_perms.get_mode", return_value=AUTH.MODE_BALANCED):
            res = PERMS.gate("fs_write", {}, AUTH.RISK_MEDIUM, "preview text")
            self.assertIsNone(res)

        # Balanced + high risk should return confirmation structure
        with patch("iron_mind_perms.get_mode", return_value=AUTH.MODE_BALANCED):
            res = PERMS.gate("supa_delete", {}, AUTH.RISK_HIGH, "preview delete")
            self.assertIsInstance(res, dict)
            self.assertTrue(res.get("needs_confirmation"))

        # Internal exceptions inside authority MUST FAIL CLOSED
        with patch("iron_mind_authority.risk_floor", side_effect=Exception("Ledger full")):
            res = PERMS.gate("supa_delete", {}, AUTH.RISK_HIGH, "preview")
            self.assertIsInstance(res, dict)
            self.assertTrue(res.get("needs_confirmation"))
            self.assertIn("fail-closed", res.get("error", "").lower())

    def test_propose_trade_provenance_gating(self):
        """Live trades require authenticated operator provenance to be authorized."""
        # propose_trade and place_order must require operator origin
        self.assertTrue(AUTH.authorize_override_ok("propose_trade", "operator"))
        self.assertFalse(AUTH.authorize_override_ok("propose_trade", "llm"))
        self.assertFalse(AUTH.authorize_override_ok("propose_trade", None))
        
        self.assertTrue(AUTH.authorize_override_ok("place_order", "operator"))
        self.assertFalse(AUTH.authorize_override_ok("place_order", "llm"))

        # perms.gate delegation check for propose_trade
        # Case A: authorize=True and origin=operator -> allowed
        res = PERMS.gate("propose_trade", {"authorize": True, "origin": "operator"}, AUTH.RISK_HIGH, "preview trade")
        self.assertIsNone(res)

        # Case B: authorize=True but origin=llm -> blocked (needs confirmation)
        res = PERMS.gate("propose_trade", {"authorize": True, "origin": "llm"}, AUTH.RISK_HIGH, "preview trade")
        self.assertIsInstance(res, dict)
        self.assertTrue(res.get("needs_confirmation"))

    def test_supa_patch_filter_safety(self):
        """_patch_filter_is_safe must strictly allow single-PK or unique business keys."""
        # Valid cases
        self.assertTrue(SUPABASE._patch_filter_is_safe("id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b"))
        self.assertTrue(SUPABASE._patch_filter_is_safe("uuid=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b"))
        self.assertTrue(SUPABASE._patch_filter_is_safe("doc_number=eq.3329"))
        self.assertTrue(SUPABASE._patch_filter_is_safe("reference_number=eq.VEC-2026-00063"))
        self.assertTrue(SUPABASE._patch_filter_is_safe("reference_number=eq.VEC_2026_00063-ABC"))

        # Invalid cases (multi-predicate, bad operator, unsafe column)
        self.assertFalse(SUPABASE._patch_filter_is_safe("id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b&status=eq.active"))
        self.assertFalse(SUPABASE._patch_filter_is_safe("id=gte.7c116ded-e52d-4401-86f9-a8b3057bbd1b"))
        self.assertFalse(SUPABASE._patch_filter_is_safe("status=eq.unpaid"))
        self.assertFalse(SUPABASE._patch_filter_is_safe("doc_number=eq.abc"))
        self.assertFalse(SUPABASE._patch_filter_is_safe(""))

    def test_supa_delete_filter_safety(self):
        """_delete_filter_is_safe must strictly allow only a single primary key UUID equality predicate."""
        # Valid cases
        self.assertTrue(SUPABASE._delete_filter_is_safe("id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b"))
        self.assertTrue(SUPABASE._delete_filter_is_safe("uuid=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b"))

        # Invalid cases
        self.assertFalse(SUPABASE._delete_filter_is_safe("reference_number=eq.VEC-2026-00001"))
        self.assertFalse(SUPABASE._delete_filter_is_safe("id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b&status=eq.unworked"))
        self.assertFalse(SUPABASE._delete_filter_is_safe("id=gte.7c116ded-e52d-4401-86f9-a8b3057bbd1b"))
        self.assertFalse(SUPABASE._delete_filter_is_safe(""))

class TestLWWConflictResolution(unittest.TestCase):

    def setUp(self):
        import json
        import os
        self.conflict_file = SUPABASE.LWW_CONFLICT_LOG
        if os.path.exists(self.conflict_file):
            try:
                os.remove(self.conflict_file)
            except Exception:
                pass

    def tearDown(self):
        import os
        if os.path.exists(self.conflict_file):
            try:
                os.remove(self.conflict_file)
            except Exception:
                pass

    @patch("iron_mind_supabase._request")
    @patch("iron_mind_supabase.supa_get")
    def test_lww_stale_write_rejected(self, mock_get, mock_request):
        """A stale write must be rejected, logged to lww_conflicts.jsonl, and return lww_conflict=True."""
        import json
        import os
        # 1. Proposed write is stale compared to live row
        # Mock the PATCH request returning empty representation (0 rows affected)
        mock_request.return_value = {"ok": True, "status": 200, "data": []}
        
        # Mock the lazy GET returning a newer live row
        mock_get.return_value = {
            "ok": True,
            "rows": [{"updated_at": "2026-05-29T12:00:00Z"}]
        }

        updates = {"updated_at": "2026-05-29T11:00:00Z", "status": "stale_update"}
        
        res = SUPABASE.supa_patch("estimates", "id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b", updates, authorize=True)
        
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("lww_conflict"))
        self.assertIn("LWW Conflict", res["error"])

        # Check that the conflict is written to the JSONL log
        self.assertTrue(os.path.exists(self.conflict_file))
        with open(self.conflict_file, "r", encoding="utf-8") as f:
            log_line = json.loads(f.readline())
            self.assertEqual(log_line["table"], "estimates")
            self.assertEqual(log_line["live_updated_at"], "2026-05-29T12:00:00Z")
            self.assertEqual(log_line["proposed_updated_at"], "2026-05-29T11:00:00Z")
            self.assertEqual(log_line["dropped_payload"], updates)

    @patch("iron_mind_supabase._request")
    def test_lww_fresh_write_succeeds(self, mock_request):
        """A fresh write must succeed and return the representation."""
        # Mock PATCH returning updated row representation
        mock_request.return_value = {
            "ok": True,
            "status": 200,
            "data": [{"id": "7c116ded-e52d-4401-86f9-a8b3057bbd1b", "updated_at": "2026-05-29T13:00:00Z"}]
        }

        updates = {"updated_at": "2026-05-29T13:00:00Z", "status": "fresh_update"}
        res = SUPABASE.supa_patch("estimates", "id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b", updates, authorize=True)
        
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["rows"]), 1)

    @patch("iron_mind_supabase._request")
    @patch("iron_mind_supabase.supa_get")
    def test_lww_not_found(self, mock_get, mock_request):
        """A query targeting a non-existent row must return not found error (not a false conflict)."""
        # Mock PATCH returning empty representation (0 rows affected)
        mock_request.return_value = {"ok": True, "status": 200, "data": []}
        
        # Mock lazy GET returning empty rows (not found)
        mock_get.return_value = {"ok": True, "rows": []}

        updates = {"updated_at": "2026-05-29T11:00:00Z", "status": "not_found_update"}
        res = SUPABASE.supa_patch("estimates", "id=eq.7c116ded-e52d-4401-86f9-a8b3057bbd1b", updates, authorize=True)
        
        self.assertFalse(res["ok"])
        self.assertIsNone(res.get("lww_conflict"))
        self.assertIn("Record not found", res["error"])


if __name__ == "__main__":
    unittest.main()
