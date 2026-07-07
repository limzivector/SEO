"""
tests/test_blackboard_concurrency.py

Multi-threaded safety and cooperative concurrency verification suite for the
State-Driven Blackboard Triad.
"""
from __future__ import annotations

import os
import sys
import json
import time
import shutil
import unittest
import threading
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# Ensure parent directory is on PATH so we can import the local module
_BASE_DIR = Path(__file__).parent.parent.resolve()
sys.path.insert(0, str(_BASE_DIR))

import workspace_state_hub as HUB

PACIFIC = ZoneInfo("America/Los_Angeles")

class TestBlackboardConcurrency(unittest.TestCase):
    def setUp(self):
        # Redirect the ledger files to separate test files to prevent corrupting active states
        self.ledger_file_original = HUB.LEDGER_FILE
        self.archive_file_original = HUB.ARCHIVE_FILE

        self.test_dir = _BASE_DIR / "data" / "test_sandbox"
        self.test_dir.mkdir(parents=True, exist_ok=True)

        HUB.LEDGER_FILE = self.test_dir / "workspace_state_hub.test.jsonl"
        HUB.ARCHIVE_FILE = self.test_dir / "workspace_state_hub.archive.test.jsonl"

        # Explicitly truncate test files so each test starts from a clean slate
        # (tearDown rmtree may fail on certain OS/filesystem mounts)
        for _f in [HUB.LEDGER_FILE, HUB.ARCHIVE_FILE]:
            with open(_f, "w", encoding="utf-8") as _fh:
                pass

        # Initialize ledger
        self.hub = HUB.BlackboardLedger()

    def tearDown(self):
        # Restore original paths
        HUB.LEDGER_FILE = self.ledger_file_original
        HUB.ARCHIVE_FILE = self.archive_file_original

        # Clean up test sandbox
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_single_append_and_parsing(self):
        """Verify that appending a single event correctly structures the fields and writes to disk."""
        payload = {"order_id": "alpaca_10928a", "symbol": "SGOV", "qty": 100}
        evt = self.hub.append_event(
            task_context_id="tx_order_882",
            origin_agent="IRON_MIND",
            state="RISK_GATE_EVALUATING",
            payload=payload,
            state_lock=True
        )

        self.assertTrue(Path(HUB.LEDGER_FILE).exists())
        self.assertEqual(evt["task_context_id"], "tx_order_882")
        self.assertEqual(evt["origin_agent"], "IRON_MIND")
        self.assertEqual(evt["state"], "RISK_GATE_EVALUATING")
        self.assertTrue(evt["state_lock"])
        self.assertEqual(evt["payload"]["symbol"], "SGOV")

        # Verify filesystem storage
        with open(HUB.LEDGER_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(len(lines), 1)
        stored_evt = json.loads(lines[0].strip())
        self.assertEqual(stored_evt["event_id"], evt["event_id"])

    def test_concurrent_appends(self):
        """Spawn 15 concurrent threads writing 20 entries each. Verify zero file locks or data loss."""
        num_threads = 15
        events_per_thread = 20
        total_expected_events = num_threads * events_per_thread

        threads = []
        errors = []

        def worker(agent_name: str, thread_index: int):
            try:
                for i in range(events_per_thread):
                    self.hub.append_event(
                        task_context_id=f"tx_thread_{thread_index}",
                        origin_agent=agent_name,
                        state="STRATEGY_SIGNAL_TRIGGERED",
                        payload={"write_index": i},
                        state_lock=False
                    )
            except Exception as e:
                errors.append(e)

        agents = ["IRON_MIND", "CLAUDE_CODE", "ANTIGRAVITY"]
        for idx in range(num_threads):
            agent = agents[idx % len(agents)]
            t = threading.Thread(target=worker, args=(agent, idx))
            threads.append(t)
            t.start()

        for t in threads:
            t.join()

        self.assertEqual(len(errors), 0, f"Encountered thread write errors: {errors}")

        # Count total stored lines
        with open(HUB.LEDGER_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(len(lines), total_expected_events, f"Lost events during concurrent writes! Expected {total_expected_events}, got {len(lines)}")

    def test_generator_streaming_tail(self):
        """Verify that tail_events yields written events dynamically in a separate thread."""
        streamed_events = []
        stop_streaming = threading.Event()

        def streamer():
            for ev in self.hub.tail_events():
                streamed_events.append(ev)
                if len(streamed_events) >= 5:
                    break

        t = threading.Thread(target=streamer, daemon=True)
        t.start()

        # Wait a brief moment to let seek complete
        time.sleep(0.1)

        # Start appending events
        for i in range(5):
            self.hub.append_event(
                task_context_id=f"tx_tail_{i}",
                origin_agent="ANTIGRAVITY",
                state="PYTEST_VERIFYING",
                payload={"index": i}
            )
            time.sleep(0.05)

        t.join(timeout=3)
        self.assertEqual(len(streamed_events), 5)
        self.assertEqual(streamed_events[0]["payload"]["index"], 0)
        self.assertEqual(streamed_events[4]["payload"]["index"], 4)

    def test_30_day_archiving_pruning(self):
        """Manually seed legacy (35 days old) and active (today) events. Verify accurate pruning."""
        now = datetime.now(PACIFIC)
        active_ts = now.isoformat()
        legacy_ts = (now - timedelta(days=35)).isoformat()

        # Seed events directly to file (bypassing append_event auto-timestamp)
        legacy_event = {
            "event_id": "legacy_evt_99",
            "task_context_id": "tx_legacy_prune",
            "timestamp": legacy_ts,
            "origin_agent": "IRON_MIND",
            "state_lock": False,
            "state": "IDLE",
            "payload": {"old": True}
        }
        active_event = {
            "event_id": "active_evt_100",
            "task_context_id": "tx_active_keep",
            "timestamp": active_ts,
            "origin_agent": "CLAUDE_CODE",
            "state_lock": False,
            "state": "STRATEGY_SIGNAL_TRIGGERED",
            "payload": {"new": True}
        }

        with open(HUB.LEDGER_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(legacy_event, ensure_ascii=False) + "\n")
            f.write(json.dumps(active_event, ensure_ascii=False) + "\n")

        # Run rotation pruning daemon
        res = self.hub.rotate_archive()
        self.assertTrue(res.get("ok"))
        self.assertEqual(res["archived"], 1)
        self.assertEqual(res["active"], 1)

        # Verify active ledger contains active_event only
        with open(HUB.LEDGER_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(len(lines), 1)
        parsed_active = json.loads(lines[0].strip())
        self.assertEqual(parsed_active["event_id"], "active_evt_100")

        # Verify archive contains legacy_event
        self.assertTrue(Path(HUB.ARCHIVE_FILE).exists())
        with open(HUB.ARCHIVE_FILE, "r", encoding="utf-8") as f:
            alines = f.readlines()
        self.assertEqual(len(alines), 1)
        parsed_archive = json.loads(alines[0].strip())
        self.assertEqual(parsed_archive["event_id"], "legacy_evt_99")

if __name__ == "__main__":
    unittest.main()
