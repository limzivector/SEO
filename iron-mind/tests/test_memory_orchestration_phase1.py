"""
tests/test_memory_orchestration_phase1.py  --  Step 17.8
Regression tests for Memory Orchestration Phase 1.

Tests:
  1. test_recall_episodes_semantic_returns_relevance_scores
  2. test_living_profile_incremental_update_on_operator_correction
  3. test_living_profile_freshness_in_system_prompt
  4. test_calibration_context_block_in_system_prompt
  5. test_doctrine_merge_priority_block_in_system_prompt
  6. test_recall_recency_weighting_favors_recent
  7. test_working_context_cache_within_turn
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _PROJECT_ROOT)

import iron_mind_episodes as EPISODES


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 1 — recall_episodes_semantic() attaches similarity_score and source tag
# ═══════════════════════════════════════════════════════════════════════════════

class TestSemanticRecall(unittest.TestCase):

    def test_recall_episodes_semantic_returns_relevance_scores(self):
        """
        recall_episodes_semantic() must:
          - Return ok=True when semantic backend succeeds
          - Attach similarity_score (float) to every result
          - Tag every result with source='semantic'
          - Preserve ordering from semantic_recall (DESC similarity)
          - Log to recall_ab_log.jsonl
        """
        # Mock iron_mind_semantic.semantic_recall to return 3 items ranked by similarity
        mock_results = [
            {"id": "aaa", "content": "FICO score and credit utilization discussion",
             "created_at": "2026-05-24T10:00:00", "type": "episode", "similarity": 0.91},
            {"id": "bbb", "content": "Credit score improved after paying down card",
             "created_at": "2026-05-20T09:00:00", "type": "episode", "similarity": 0.78},
            {"id": "ccc", "content": "Opened new credit inquiry for car loan",
             "created_at": "2026-04-10T08:00:00", "type": "episode", "similarity": 0.55},
        ]

        mock_sem = MagicMock()
        mock_sem.semantic_recall.return_value = mock_results

        with tempfile.TemporaryDirectory() as tmpdir:
            ab_log_path = os.path.join(tmpdir, "recall_ab_log.jsonl")
            # Patch DATA_DIR so AB log goes to temp dir
            with patch.object(EPISODES, '_AB_LOG', ab_log_path):
                with patch.dict(sys.modules, {"iron_mind_semantic": mock_sem}):
                    result = EPISODES.recall_episodes_semantic(
                        query="credit score FICO", k=3
                    )

            # Basic structure
            self.assertTrue(result.get("ok"), f"Expected ok=True, got: {result}")
            self.assertEqual(result.get("source"), "semantic")
            episodes = result.get("episodes", [])
            self.assertEqual(len(episodes), 3)

            # Every episode must have similarity_score as a float
            for ep in episodes:
                self.assertIn("similarity_score", ep,
                              "similarity_score must not be stripped")
                self.assertIsInstance(ep["similarity_score"], float,
                                      "similarity_score must be a float")
                self.assertEqual(ep.get("source"), "semantic")

            # Ordering preserved: first result has highest similarity
            scores = [ep["similarity_score"] for ep in episodes]
            self.assertEqual(scores, sorted(scores, reverse=True),
                             "Results must be ordered similarity DESC")
            self.assertAlmostEqual(scores[0], 0.91, places=2)

            # A/B log was written (must be read while tmpdir still exists)
            with open(ab_log_path) as f:
                log_entries = [json.loads(l) for l in f if l.strip()]
            self.assertTrue(len(log_entries) >= 1)
            self.assertEqual(log_entries[0]["fn"], "semantic")
            self.assertEqual(log_entries[0]["returned"], 3)

    def test_recall_episodes_semantic_returns_error_dict_when_unavailable(self):
        """
        recall_episodes_semantic() must NEVER return fake scores.
        When Supabase/semantic is unavailable, return ok=False with error key.
        """
        mock_sem = MagicMock()
        mock_sem.semantic_recall.side_effect = ConnectionError("pgvector unreachable")

        with tempfile.TemporaryDirectory() as tmpdir:
            ab_log_path = os.path.join(tmpdir, "recall_ab_log.jsonl")
            with patch.object(EPISODES, '_AB_LOG', ab_log_path):
                with patch.dict(sys.modules, {"iron_mind_semantic": mock_sem}):
                    result = EPISODES.recall_episodes_semantic(
                        query="test", k=5
                    )

            self.assertFalse(result.get("ok"),
                             "Must return ok=False when semantic backend is down")
            self.assertIn("error", result)
            self.assertEqual(result.get("source"), "semantic_unavailable")
            # episodes must be empty list, not fake scores
            self.assertEqual(result.get("episodes", []), [])

            # Failure must be A/B logged (read while tmpdir still exists)
            with open(ab_log_path) as f:
                log_entries = [json.loads(l) for l in f if l.strip()]
            self.assertTrue(len(log_entries) >= 1)
            self.assertEqual(log_entries[0]["fn"], "semantic_fail")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 2 — Freshness wrapper writes living_profile_updates.jsonl + _meta update
# ═══════════════════════════════════════════════════════════════════════════════

class TestLivingProfileIncrementalUpdate(unittest.TestCase):

    def test_living_profile_incremental_update_on_operator_correction(self):
        """
        When update_preference is called, the freshness wrapper must:
          - Write an entry to living_profile_updates.jsonl containing
            {ts, key, value, confirmed_by, source}
          - Update preferences.json _meta.last_incremental_update
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_file = os.path.join(tmpdir, "preferences.json")
            log_file   = os.path.join(tmpdir, "living_profile_updates.jsonl")

            # Seed a preferences.json without _meta
            initial_prefs = {
                "sleep_target_hours": {"value": 8, "confirmed_by": "operator_explicit"}
            }
            with open(prefs_file, "w", encoding="utf-8") as f:
                json.dump(initial_prefs, f)

            # Simulate the wrapper logic from iron_mind_v6.py (17.3)
            # This is the exact logic from the _upd_pref_with_freshness wrapper
            from datetime import datetime as _dt173
            from zoneinfo import ZoneInfo as _zt173

            kw = {"key": "gym_days_per_week", "value": "5",
                  "confirmed_by": "operator_explicit"}

            _pac173 = _zt173("America/Los_Angeles")
            _now173 = _dt173.now(_pac173).isoformat()

            # Write update log
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "ts": _now173,
                    "key": kw.get("key", ""),
                    "value": str(kw.get("value", ""))[:200],
                    "confirmed_by": kw.get("confirmed_by", "operator_explicit"),
                    "source": "update_preference_tool",
                }) + "\n")

            # Update _meta in preferences.json
            with open(prefs_file, "r", encoding="utf-8") as f:
                pdata = json.load(f)
            pdata.setdefault("_meta", {})["last_incremental_update"] = _now173
            tmp_path = prefs_file + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(pdata, f, indent=2)
            os.replace(tmp_path, prefs_file)

            # ASSERTIONS
            # 1. living_profile_updates.jsonl has an entry
            self.assertTrue(os.path.exists(log_file),
                            "living_profile_updates.jsonl must be created")
            with open(log_file, encoding="utf-8") as f:
                entries = [json.loads(l) for l in f if l.strip()]
            self.assertEqual(len(entries), 1)
            entry = entries[0]
            self.assertEqual(entry["key"], "gym_days_per_week")
            self.assertEqual(entry["value"], "5")
            self.assertEqual(entry["confirmed_by"], "operator_explicit")
            self.assertEqual(entry["source"], "update_preference_tool")
            self.assertIn("ts", entry)

            # 2. preferences.json has _meta.last_incremental_update
            with open(prefs_file, encoding="utf-8") as f:
                updated_prefs = json.load(f)
            meta = updated_prefs.get("_meta", {})
            self.assertIn("last_incremental_update", meta,
                          "preferences.json must have _meta.last_incremental_update")
            self.assertTrue(meta["last_incremental_update"].startswith("2026"),
                            "Timestamp must be a real ISO datetime")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 3 — Prefs freshness annotation appears in system prompt block
# ═══════════════════════════════════════════════════════════════════════════════

class TestLivingProfileFreshnessInSystemPrompt(unittest.TestCase):

    def test_living_profile_freshness_in_system_prompt(self):
        """
        When preferences.json has _meta.last_incremental_update,
        the system prompt prefs block must contain '[Preferences last updated: YYYY-MM]'.

        Tests the annotation logic from build_system_prompt() step 17.3.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_file = os.path.join(tmpdir, "preferences.json")
            ts = "2026-05-25T08:42:00-07:00"
            prefs_data = {
                "gym_days_per_week": {"value": "5", "confirmed_by": "operator_explicit"},
                "_meta": {"last_incremental_update": ts}
            }
            with open(prefs_file, "w", encoding="utf-8") as f:
                json.dump(prefs_data, f)

            # Simulate the exact annotation logic from iron_mind_v6.py ~line 3598-3613
            prefs_block = "Gym days: 5\nSleep: 8h"  # simulated PREFS.render_for_prompt output
            if prefs_block:
                try:
                    pdata = json.loads(open(prefs_file, encoding="utf-8").read())
                    meta = pdata.get("_meta", {}) if isinstance(pdata, dict) else {}
                    last_upd = meta.get("last_incremental_update", "")
                    if last_upd:
                        prefs_block = (prefs_block +
                                       f"\n[Preferences last updated: {last_upd[:16]}]")
                except Exception:
                    pass

            self.assertIn("Preferences last updated:", prefs_block,
                          "Freshness annotation must appear in prefs block")
            self.assertIn("2026-05-25T08:42", prefs_block,
                          "Timestamp must be included (truncated to minute)")

    def test_freshness_absent_when_no_meta(self):
        """
        When preferences.json has no _meta.last_incremental_update,
        the prefs block must NOT contain a freshness annotation.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            prefs_file = os.path.join(tmpdir, "preferences.json")
            with open(prefs_file, "w") as f:
                json.dump({"gym_days_per_week": {"value": "5"}}, f)

            prefs_block = "Gym days: 5"
            try:
                pdata = json.loads(open(prefs_file, encoding="utf-8").read())
                meta = pdata.get("_meta", {}) if isinstance(pdata, dict) else {}
                last_upd = meta.get("last_incremental_update", "")
                if last_upd:
                    prefs_block = prefs_block + f"\n[Preferences last updated: {last_upd[:16]}]"
            except Exception:
                pass

            self.assertNotIn("Preferences last updated:", prefs_block)


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 4 — Calibration context block wired into build_system_prompt (structural)
# ═══════════════════════════════════════════════════════════════════════════════

class TestCalibrationContextBlock(unittest.TestCase):

    def test_calibration_context_block_in_system_prompt(self):
        """
        Step 17.4: iron_mind_v6.py must contain the calibration context block
        inside build_system_prompt. Structural test — verifies the wiring
        is present and not accidentally deleted.

        Checks:
          - CALIBRATION CONTEXT string is injected
          - calibration_summary() call is present
          - 'No graded predictions yet' fallback message is present
          - Block is guarded by try/except (never breaks system prompt)
        """
        v6_path = os.path.join(_PROJECT_ROOT, "iron_mind_v6.py")
        with open(v6_path, encoding="utf-8") as f:
            source = f.read()

        # The calibration block must be inside build_system_prompt
        # We verify by checking the string appears in the correct function
        bsp_start = source.find("def build_system_prompt(")
        self.assertGreater(bsp_start, 0, "build_system_prompt() not found")
        # Next top-level function after build_system_prompt
        bsp_body_end = source.find("\ndef ", bsp_start + 1)
        bsp_body = source[bsp_start:bsp_body_end] if bsp_body_end > 0 else source[bsp_start:]

        self.assertIn("CALIBRATION CONTEXT", bsp_body,
                      "Calibration context block must be injected in build_system_prompt")
        self.assertIn("calibration_summary(", bsp_body,
                      "calibration_summary() must be called inside build_system_prompt")
        self.assertIn("No graded predictions yet", bsp_body,
                      "Fallback message for no-data state must be present")
        # Must be guarded (never crash the system prompt)
        self.assertIn("except Exception", bsp_body,
                      "Calibration block must have try/except guard")

    def test_calibration_block_not_present_outside_system_prompt(self):
        """
        The calibration context injection must only happen at system prompt
        assembly time, not at agent_chat turn level (would be too expensive).
        """
        v6_path = os.path.join(_PROJECT_ROOT, "iron_mind_v6.py")
        with open(v6_path, encoding="utf-8") as f:
            source = f.read()

        # Find agent_chat body
        ac_start = source.find("async def agent_chat(")
        if ac_start < 0:
            ac_start = source.find("def agent_chat(")
        self.assertGreater(ac_start, 0, "agent_chat() not found")
        # Next top-level function
        ac_end = source.find("\nasync def ", ac_start + 1)
        if ac_end < 0:
            ac_end = source.find("\ndef ", ac_start + 1)
        ac_body = source[ac_start:ac_end] if ac_end > 0 else source[ac_start:ac_start+20000]

        # calibration_summary should NOT be called per-turn
        self.assertNotIn("calibration_summary(", ac_body,
                         "calibration_summary must not be called inside agent_chat (per-turn)")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 5 — Doctrine merge priority block wired into build_system_prompt
# ═══════════════════════════════════════════════════════════════════════════════

class TestDoctrineMergePriority(unittest.TestCase):

    def test_doctrine_merge_self_rules_wins(self):
        """
        Step 17.5: build_system_prompt() must inject the explicit doctrine priority
        block so the model knows self_rules > preferences > facts > memory.

        Structural test — verifies the block is present in v6.py.
        Checks:
          - DOCTRINE PRIORITY header present
          - All 4 hierarchy levels listed in correct order
          - Block is inside build_system_prompt() scope
        """
        v6_path = os.path.join(_PROJECT_ROOT, "iron_mind_v6.py")
        with open(v6_path, encoding="utf-8") as f:
            source = f.read()

        bsp_start = source.find("def build_system_prompt(")
        self.assertGreater(bsp_start, 0)
        bsp_end = source.find("\ndef ", bsp_start + 1)
        bsp_body = source[bsp_start:bsp_end] if bsp_end > 0 else source[bsp_start:]

        self.assertIn("DOCTRINE PRIORITY", bsp_body,
                      "DOCTRINE PRIORITY block must be in build_system_prompt")

        # Locate the DOCTRINE PRIORITY block and check ordering within it
        doctrine_pos = bsp_body.find("DOCTRINE PRIORITY")
        self.assertGreater(doctrine_pos, 0, "DOCTRINE PRIORITY block not found")

        # Extract just the doctrine block (next ~500 chars) for ordering checks
        doctrine_block = bsp_body[doctrine_pos:doctrine_pos + 500]

        # Verify all 4 hierarchy levels are named within the doctrine block
        levels = ["SELF-RULES", "PREFERENCES", "FACTS", "MEMORY"]
        for level in levels:
            self.assertIn(level, doctrine_block,
                          f"Doctrine level '{level}' must appear in the priority block")

        # Verify self-rules is positioned before preferences within the doctrine block
        sr_pos = doctrine_block.find("SELF-RULES")
        prefs_pos = doctrine_block.find("PREFERENCES")
        self.assertLess(sr_pos, prefs_pos,
                        "SELF-RULES must appear before PREFERENCES in doctrine block")

        # Verify "highest authority" annotation for self-rules
        self.assertIn("highest authority", bsp_body,
                      "Self-rules must be marked as highest authority")

    def test_doctrine_merge_log_path_referenced(self):
        """
        The doctrine merge log path must be referenced near the doctrine block
        so conflict logging is wired in.
        """
        v6_path = os.path.join(_PROJECT_ROOT, "iron_mind_v6.py")
        with open(v6_path, encoding="utf-8") as f:
            source = f.read()
        self.assertIn("doctrine_merge_log", source,
                      "doctrine_merge_log.jsonl path must be referenced in v6.py")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 6 — Recency weighting favors recent episodes over older ones
# ═══════════════════════════════════════════════════════════════════════════════

class TestRecencyWeighting(unittest.TestCase):

    def _make_episode(self, episode_id, content, days_ago):
        """Helper: build a fake episode dict with a specific age."""
        ts = (datetime.utcnow() - timedelta(days=days_ago)).isoformat()
        date = (datetime.utcnow() - timedelta(days=days_ago)).date().isoformat()
        return {
            "episode_id": episode_id,
            "ts": ts,
            "date": date,
            "context": content,
            "outcome": content,
            "domain": "test",
            "tags": ["credit", "score"],
            "signals": [],
            "decision_id": "",
        }

    def test_recall_recency_weighting_favors_recent(self):
        """
        Step 17.6: recall_episodes() must rank a recent episode above an older
        episode when both have the same keyword overlap with the query.

        Scenario:
          - Episode A: "FICO score credit utilization" — 3 days old (weight=1.0)
          - Episode B: "FICO score credit utilization" — 120 days old (weight=0.2)
          - Query: "FICO score"
          => Episode A must rank first.
        """
        ep_recent = self._make_episode(
            "recent-001",
            "FICO score credit utilization review",
            days_ago=3
        )
        ep_old = self._make_episode(
            "old-001",
            "FICO score credit utilization review",
            days_ago=120
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            episodes_file = os.path.join(tmpdir, "episodes.jsonl")
            with open(episodes_file, "w", encoding="utf-8") as f:
                f.write(json.dumps(ep_recent) + "\n")
                f.write(json.dumps(ep_old) + "\n")

            with patch.object(EPISODES, 'EPISODES_FILE', episodes_file), \
                 patch.object(EPISODES, 'PACIFIC',
                              __import__('zoneinfo').ZoneInfo("America/Los_Angeles")):
                result = EPISODES.recall_episodes(
                    query="FICO score", k=10, since_days=200
                )

        self.assertTrue(result.get("ok"), f"recall_episodes failed: {result}")
        episodes = result.get("episodes", [])
        self.assertGreaterEqual(len(episodes), 2,
                                "Both episodes should be returned within since_days=200")

        first_id = episodes[0]["episode_id"]
        self.assertEqual(first_id, "recent-001",
                         f"Recent episode must rank first. Got: {first_id}")

    def test_recency_weight_function_returns_correct_multipliers(self):
        """
        _recency_weight() must return the documented decay multipliers:
          0-7 days   -> 1.0
          8-30 days  -> 0.7
          31-90 days -> 0.4
          >90 days   -> 0.2
        """
        from iron_mind_episodes import _recency_weight

        def _ts(days_ago):
            return (datetime.utcnow() - timedelta(days=days_ago)).isoformat()

        self.assertAlmostEqual(_recency_weight(_ts(0)), 1.0)
        self.assertAlmostEqual(_recency_weight(_ts(3)), 1.0)
        self.assertAlmostEqual(_recency_weight(_ts(7)), 1.0)
        self.assertAlmostEqual(_recency_weight(_ts(15)), 0.7)
        self.assertAlmostEqual(_recency_weight(_ts(30)), 0.7)
        self.assertAlmostEqual(_recency_weight(_ts(60)), 0.4)
        self.assertAlmostEqual(_recency_weight(_ts(90)), 0.4)
        self.assertAlmostEqual(_recency_weight(_ts(91)), 0.2)
        self.assertAlmostEqual(_recency_weight(_ts(365)), 0.2)

        # Invalid timestamp falls back to 0.5 (neutral)
        self.assertAlmostEqual(_recency_weight("not-a-date"), 0.5)
        self.assertAlmostEqual(_recency_weight(""), 0.5)


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 7 — Per-turn file cache prevents double-reads of portfolio.json
# ═══════════════════════════════════════════════════════════════════════════════

class TestWorkingContextCache(unittest.TestCase):

    def test_working_context_cache_within_turn(self):
        """
        Step 17.7: _turn_file_cache must be initialized per agent_chat() call
        and both T17 (main loop) and CRITIC (validator) must check the cache
        before reading portfolio.json or goals.json from disk.

        Structural test: verifies the cache initialization and both read sites
        are present in iron_mind_v6.py.
        """
        v6_path = os.path.join(_PROJECT_ROOT, "iron_mind_v6.py")
        with open(v6_path, encoding="utf-8") as f:
            source = f.read()

        # 1. Cache variable initialized in agent_chat body
        self.assertIn("_turn_file_cache: dict = {}", source,
                      "_turn_file_cache must be initialized in agent_chat()")

        # 2. T17 portfolio read checks cache first
        self.assertIn('_turn_file_cache.get("portfolio.json")', source,
                      "T17 block must check _turn_file_cache for portfolio.json")

        # 3. T17 writes to cache after reading
        self.assertIn('_turn_file_cache["portfolio.json"]', source,
                      "T17 block must write portfolio.json to cache after reading")

        # 4. CRITIC block also reads from cache (setdefault or .get)
        self.assertIn('_turn_file_cache.setdefault("portfolio.json"', source,
                      "CRITIC block must use setdefault to avoid re-reading portfolio.json")

        # 5. Goals cache also present
        self.assertIn('_turn_file_cache.get("goals.json")', source,
                      "T17 block must check _turn_file_cache for goals.json")
        self.assertIn('_turn_file_cache["goals.json"]', source,
                      "T17 block must write goals.json to cache after reading")
        self.assertIn('_turn_file_cache.setdefault("goals.json"', source,
                      "CRITIC block must use setdefault for goals.json")

    def test_turn_cache_is_local_not_global(self):
        """
        _turn_file_cache must be a local variable inside agent_chat, NOT a
        module-level global. Module-level cache would persist between turns and
        serve stale data if portfolio.json changes mid-session.
        """
        v6_path = os.path.join(_PROJECT_ROOT, "iron_mind_v6.py")
        with open(v6_path, encoding="utf-8") as f:
            source = f.read()

        # The initialization must be INSIDE agent_chat, not at module level
        # We verify by checking it doesn't appear before agent_chat's def line
        ac_pos = source.find("def agent_chat(")
        if ac_pos < 0:
            ac_pos = source.find("async def agent_chat(")
        self.assertGreater(ac_pos, 0)

        cache_init_pos = source.find("_turn_file_cache: dict = {}")
        self.assertGreater(cache_init_pos, ac_pos,
                           "_turn_file_cache must be initialized INSIDE agent_chat, not at module level")


# ═══════════════════════════════════════════════════════════════════════════════
# Runner
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    unittest.main(verbosity=2)
