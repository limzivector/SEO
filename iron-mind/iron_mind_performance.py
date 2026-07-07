"""
Iron Mind v8.0 — Performance Memory

Tracks every agent_chat turn so the nightly reflection subagent has data
to learn from. Each entry captures:

  - ts, latency_seconds
  - user_msg (first 400 chars)
  - tools_used (list of names + counts)
  - iterations (agent loop iterations consumed)
  - critic_rejections (list of issues caught by the critic)
  - plan_used (plan_id if make_plan was called for this task)
  - reply_chars
  - user_followup_class (set later when next user message arrives — see below)
  - undo_count (incremented if user explicitly undoes within 1 hour)
  - error (string if the turn failed)

Stored append-only at data/performance.jsonl.

The "user_followup_class" field is filled in retrospectively. When the user
sends a NEW message within 5 minutes of a bot reply, we classify it:
  - clarification:  user is asking the same thing differently → bot reply
                    didn't land
  - correction:     user is saying "no, do it differently" → reply was wrong
  - acknowledgment: "thanks", "perfect", "good" → reply landed
  - continuation:   different topic → reply landed neutrally

This signal compounds: by week 2 you can see which task patterns get
clarifications, which get corrections, which land clean.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PERF_FILE = os.path.join(DATA_DIR, "performance.jsonl")

_lock = threading.Lock()
_LOG = print

# In-memory buffer of the last entry so we can fill in user_followup_class
# when the next user message arrives.
_last_entry_ref = {"id": None, "ts": None}


def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# CAPTURE
# ════════════════════════════════════════════════════════════════

def note_turn(user_msg: str, tools_used: list, iterations: int,
              critic_rejections: list, plan_id: str = None,
              reply_chars: int = 0, latency_seconds: float = 0.0,
              error: str = "") -> dict:
    """Record one agent turn. Called from agent_chat right before returning."""
    os.makedirs(DATA_DIR, exist_ok=True)
    # Compress tools_used to {name: count}
    counts = {}
    for t in (tools_used or []):
        n = t if isinstance(t, str) else t.get("name", "?")
        counts[n] = counts.get(n, 0) + 1
    entry = {
        "id": f"perf-{datetime.now(PACIFIC).strftime('%Y%m%dT%H%M%S')}-{os.urandom(3).hex()}",
        "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        "user_msg": (user_msg or "")[:400],
        "tools_used": counts,
        "tools_total": sum(counts.values()),
        "iterations": iterations,
        "critic_rejections": [str(r)[:200] for r in (critic_rejections or [])],
        "critic_reject_count": len(critic_rejections or []),
        "plan_id": plan_id,
        "reply_chars": reply_chars,
        "latency_seconds": round(latency_seconds, 2),
        "user_followup_class": None,   # filled in by mark_followup later
        "undo_count": 0,
        "error": error[:300] if error else "",
    }
    try:
        with _lock:
            with open(PERF_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _last_entry_ref["id"] = entry["id"]
        _last_entry_ref["ts"] = entry["ts"]
    except Exception as e:
        _LOG(f"[PERF] write failed: {e}")
    return {"ok": True, "id": entry["id"]}


def mark_followup(new_user_msg: str) -> dict:
    """Called when a new user message arrives. If the previous bot reply was
    within 5 minutes, classify the followup and patch the prior performance entry."""
    if not _last_entry_ref["id"] or not _last_entry_ref["ts"]:
        return {"ok": True, "skipped": "no recent entry"}
    try:
        prev_dt = datetime.fromisoformat(_last_entry_ref["ts"])
        if (datetime.now(PACIFIC) - prev_dt) > timedelta(minutes=5):
            _last_entry_ref["id"] = None
            _last_entry_ref["ts"] = None
            return {"ok": True, "skipped": "too old"}
    except Exception:
        return {"ok": False, "error": "bad ts"}

    cls = _classify_followup(new_user_msg)
    _patch_entry(_last_entry_ref["id"], {"user_followup_class": cls})
    # Special case: undo signals
    if cls == "correction" and re.search(r"\b(undo|put it back|never mind|revert|roll ?back)\b", (new_user_msg or "").lower()):
        _patch_entry(_last_entry_ref["id"], {"undo_count": 1}, increment=True)
    return {"ok": True, "class": cls}


_CLARIFICATION_TOKENS = ("what do you mean", "i meant", "no i mean", "let me rephrase",
                         "to clarify", "i'm asking about")
_CORRECTION_TOKENS = ("no,", "no.", "wrong", "that's not", "that is not", "actually",
                     "do it differently", "not like that", "stop", "redo", "try again")
_ACK_TOKENS = ("thanks", "thank you", "perfect", "great", "good", "nice", "love it",
               "ok cool", "got it", "appreciate", "exactly")


def _classify_followup(msg: str) -> str:
    if not msg: return "continuation"
    m = msg.lower().strip()
    if any(t in m for t in _CORRECTION_TOKENS): return "correction"
    if any(t in m for t in _CLARIFICATION_TOKENS): return "clarification"
    if len(m) < 50 and any(t in m for t in _ACK_TOKENS): return "acknowledgment"
    return "continuation"


def _patch_entry(entry_id: str, updates: dict, increment: bool = False):
    """Rewrite performance.jsonl with updates merged into entry_id.
    O(N) but N is small (usually < a few hundred per day)."""
    if not os.path.exists(PERF_FILE): return
    try:
        with _lock:
            entries = []
            with open(PERF_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line: continue
                    try:
                        e = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if e.get("id") == entry_id:
                        for k, v in updates.items():
                            if increment and isinstance(e.get(k), int):
                                e[k] = e[k] + v
                            else:
                                e[k] = v
                    entries.append(e)
            with open(PERF_FILE, "w", encoding="utf-8") as f:
                for e in entries:
                    f.write(json.dumps(e, ensure_ascii=False) + "\n")
    except Exception as ex:
        _LOG(f"[PERF] patch failed: {ex}")

# ════════════════════════════════════════════════════════════════
# READ / SUMMARIZE
# ════════════════════════════════════════════════════════════════

def _load_entries(since_days: int = None) -> list:
    if not os.path.exists(PERF_FILE): return []
    out = []
    cutoff = None
    if since_days:
        cutoff = datetime.now(PACIFIC) - timedelta(days=since_days)
    try:
        with open(PERF_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line: continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if cutoff:
                    try:
                        et = datetime.fromisoformat(e.get("ts", ""))
                        if et < cutoff: continue
                    except Exception:
                        continue
                out.append(e)
    except Exception:
        pass
    return out


def get_recent_performance(since_days: int = 1, max_entries: int = 100) -> dict:
    """Return recent performance entries for the reflection subagent."""
    entries = _load_entries(since_days=since_days)
    entries = entries[-max_entries:]
    return {"ok": True, "count": len(entries), "entries": entries}


def performance_summary(since_days: int = 7) -> dict:
    """Aggregate stats across the recent window. Useful for /perf and the user."""
    entries = _load_entries(since_days=since_days)
    if not entries:
        return {"ok": True, "window_days": since_days, "count": 0}
    total = len(entries)
    by_cls = {"clarification": 0, "correction": 0, "acknowledgment": 0,
              "continuation": 0, "unrated": 0}
    tool_calls = {}
    rejections = 0
    undos = 0
    avg_iters = 0
    avg_latency = 0
    errors = 0
    for e in entries:
        cls = e.get("user_followup_class") or "unrated"
        by_cls[cls] = by_cls.get(cls, 0) + 1
        for t, c in (e.get("tools_used") or {}).items():
            tool_calls[t] = tool_calls.get(t, 0) + c
        rejections += e.get("critic_reject_count", 0)
        undos += e.get("undo_count", 0)
        avg_iters += e.get("iterations", 0)
        avg_latency += e.get("latency_seconds", 0)
        if e.get("error"): errors += 1
    avg_iters = round(avg_iters / total, 2) if total else 0
    avg_latency = round(avg_latency / total, 2) if total else 0
    top_tools = sorted(tool_calls.items(), key=lambda x: x[1], reverse=True)[:10]
    return {
        "ok": True,
        "window_days": since_days,
        "turns": total,
        "by_followup_class": by_cls,
        "critic_rejections_total": rejections,
        "undo_count": undos,
        "avg_iterations": avg_iters,
        "avg_latency_seconds": avg_latency,
        "errors": errors,
        "top_tools": top_tools,
    }

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

PERF_TOOL_IMPLS = {
    "get_recent_performance": get_recent_performance,
    "performance_summary": performance_summary,
}



if __name__ == "__main__":
    print(f"Tools: {len(PERF_TOOL_IMPLS)}")
    # Quick test
    note_turn("hello", ["fs_list", "fs_list", "shell_exec"], 2, [], None, 200, 1.5)
    print("note_turn OK")
    s = performance_summary(since_days=1)
    print(json.dumps(s, indent=2)[:400])
