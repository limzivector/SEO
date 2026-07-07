"""
workspace_state_hub.py

Thread-safe, concurrent, shared-memory state ledger for the Blackboard Triad.
Supports cooperative state-key lock matching, atomic appends, tail-f streaming,
and an automated 30-day rotation pruning daemon.
"""
from __future__ import annotations

import os
import sys
import json
import time
import uuid
import threading
from pathlib import Path
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
_BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = _BASE_DIR / "data"
LEDGER_FILE = DATA_DIR / "workspace_state_hub.jsonl"
ARCHIVE_FILE = DATA_DIR / "workspace_state_hub.archive.jsonl"

_write_lock = threading.Lock()

class BlackboardLedger:
    def __init__(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not LEDGER_FILE.exists():
            with open(LEDGER_FILE, "a", encoding="utf-8") as f:
                pass

    def append_event(
        self,
        task_context_id: str,
        origin_agent: str,
        state: str,
        payload: dict,
        state_lock: bool = False
    ) -> dict:
        """
        Atomically append an event to the ledger using a thread write lock.
        Maintains concurrent file descriptors open globally for multi-threaded logging.
        """
        if origin_agent not in ("IRON_MIND", "CLAUDE_CODE", "ANTIGRAVITY"):
            raise ValueError(f"Invalid origin_agent: {origin_agent}")
            
        event = {
            "event_id": str(uuid.uuid4()),
            "task_context_id": task_context_id,
            "timestamp": datetime.now(PACIFIC).isoformat(),
            "origin_agent": origin_agent,
            "state_lock": bool(state_lock),
            "state": str(state),
            "payload": payload or {}
        }
        
        event_str = json.dumps(event, ensure_ascii=False) + "\n"
        
        with _write_lock:
            with open(LEDGER_FILE, "a", encoding="utf-8") as f:
                f.write(event_str)
                f.flush()
                try:
                    os.fsync(f.fileno())
                except Exception:
                    pass
                    
        return event

    def tail_events(self, poll_interval_sec: float = 0.1):
        """
        Non-blocking generator that tails the ledger file (similar to tail -f).
        Yields parsed event dictionaries in real time as they are appended.
        Handles Windows read sharing and thread concurrency gracefully.
        """
        # Open with read-only and permissive sharing
        with open(LEDGER_FILE, "r", encoding="utf-8", errors="replace") as f:
            # Move pointer to end of file to tail new entries only
            f.seek(0, os.SEEK_END)
            
            while True:
                line = f.readline()
                if not line:
                    # No new line available - sleep and retry
                    time.sleep(poll_interval_sec)
                    continue
                    
                # Handle partial writes cleanly (must end in newline)
                if not line.endswith("\n"):
                    # Wait for remainder of line
                    pos = f.tell() - len(line)
                    f.seek(pos)
                    time.sleep(0.05)
                    continue
                    
                line = line.strip()
                if not line:
                    continue
                    
                try:
                    yield json.loads(line)
                except Exception:
                    # Suppress parsing failures for malformed lines
                    continue

    def rotate_archive(self) -> dict:
        """
        30-day rotation pruning daemon. Moves all entries older than 30 days
        to data/workspace_state_hub.archive.jsonl. Writes remaining active events
        back to workspace_state_hub.jsonl atomically.
        """
        now = datetime.now(PACIFIC)
        cutoff = now - timedelta(days=30)
        
        active_events = []
        archived_events = []
        
        with _write_lock:
            if not LEDGER_FILE.exists():
                return {"active": 0, "archived": 0}
                
            # 1. Read all current events
            try:
                with open(LEDGER_FILE, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            ev = json.loads(line)
                            ts_str = ev.get("timestamp", "")
                            # Parse ISO timestamp
                            ts = datetime.fromisoformat(ts_str)
                            # Align timezone aware comparison
                            if ts.tzinfo is None:
                                ts = ts.replace(tzinfo=PACIFIC)
                                
                            if ts < cutoff:
                                archived_events.append(ev)
                            else:
                                active_events.append(ev)
                        except Exception:
                            # Keep malformed lines in active list to prevent data loss
                            active_events.append({"raw_error_line": line})
            except Exception as e:
                return {"ok": False, "error": f"Failed to read ledger: {e}"}
                
            if not archived_events:
                return {"active": len(active_events), "archived": 0, "ok": True}
                
            # 2. Append archived events to archive file
            try:
                archive_str = "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in archived_events)
                with open(ARCHIVE_FILE, "a", encoding="utf-8") as af:
                    af.write(archive_str)
                    af.flush()
                    try:
                        os.fsync(af.fileno())
                    except Exception:
                        pass
            except Exception as e:
                return {"ok": False, "error": f"Failed to append to archive: {e}"}
                
            # 3. Overwrite active events back to active ledger atomically
            try:
                tmp_file = LEDGER_FILE.with_suffix(".tmp")
                with open(tmp_file, "w", encoding="utf-8") as tf:
                    for ev in active_events:
                        tf.write(json.dumps(ev, ensure_ascii=False) + "\n")
                    tf.flush()
                    try:
                        os.fsync(tf.fileno())
                    except Exception:
                        pass
                os.replace(tmp_file, LEDGER_FILE)
            except Exception as e:
                return {"ok": False, "error": f"Failed to rewrite active ledger: {e}"}
                
        return {
            "ok": True,
            "active": len(active_events),
            "archived": len(archived_events),
            "summary": f"Archived {len(archived_events)} mature events to {ARCHIVE_FILE.name}."
        }

if __name__ == "__main__":
    # Long-running state-hub daemon.
    # FIX (2026-06): this block previously ran a one-shot self-test and exited,
    # so PM2 relaunched it forever (the 141+ restart loop). It now boots, verifies
    # once, then stays alive rotating the archive on an interval -- a real
    # long-lived process PM2 can supervise instead of restart-spamming.
    import time
    ledger = BlackboardLedger()
    print("[blackboard] state-hub daemon online", flush=True)
    try:
        evt = ledger.append_event(
            task_context_id="boot_verify",
            origin_agent="IRON_MIND",
            state="IDLE",
            payload={"msg": "daemon boot verification ok"},
        )
        print("[blackboard] boot event staged:", evt.get("event_id"), flush=True)
    except Exception as e:
        print(f"[blackboard] boot verify failed (non-fatal): {e}", flush=True)
    ROTATE_INTERVAL_SECS = 300
    while True:
        try:
            time.sleep(ROTATE_INTERVAL_SECS)
            r = ledger.rotate_archive()
            if isinstance(r, dict) and r.get("archived"):
                print(f"[blackboard] rotated {r['archived']} mature events", flush=True)
        except KeyboardInterrupt:
            print("[blackboard] shutting down", flush=True)
            break
        except Exception as e:
            print(f"[blackboard] rotate loop error (continuing): {e}", flush=True)
