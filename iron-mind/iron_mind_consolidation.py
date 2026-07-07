"""
iron_mind_consolidation.py — SLEEP-TIME MEMORY CONSOLIDATION (2026-07-01)

The one evidence-backed frontier gap from the 7/1 deep-research sweep: production
agents are moving from pure retrieval to OFFLINE (System-2) consolidation — a
nightly pass that distills the day's raw episodes into durable, structured facts
(Tencent DCPM dual-process; Letta sleep-time; AgeMem RL-memory — ACL 2026). The
long-horizon benchmarks (DynamicMem, 15-month trajectories) show EVERY retrieval-
only memory system degrades with horizon, and none resolves the retain-vs-overwrite
tension. Iron Mind's bi-temporal graph is architecturally built for exactly that
tension (supersedes edges preserve history while updating truth) — but nothing was
FEEDING it nightly. This module closes that loop.

Design honors the old memory-gardener deferral fail-safes:
  • APPEND-ONLY: writes nodes + supersedes edges; NEVER deletes or overwrites.
  • Uses only LIVE paths: episodes.jsonl (read) -> claude_code_consult (distill,
    router chain w/ degrade) -> memory_graph.write_node/link (embedder-agnostic,
    dedup'd on content_hash — re-running the same night is idempotent).
  • Deterministic DIRECT task (code, never a brain-scheduled turn); silent
    NO_ACTION on a quiet day; hard caps (MAX_FACTS_PER_RUN) so a bad distill can
    never flood the graph.
  • Freshness-stamped (data/consolidation_last_run.txt) and watched by the
    verifier-health recurring-output check — this loop can never go silently dark
    (the 4-dark-Mondays lesson, applied on day one).

Public API: run_memory_consolidation(), CONSOLIDATION_TOOL_IMPLS/_SCHEMAS, SCHEDULER_TASK
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
EPISODES_FILE = os.path.join(DATA_DIR, "episodes.jsonl")
STAMP_FILE = os.path.join(DATA_DIR, "consolidation_last_run.txt")
LEDGER_FILE = os.path.join(DATA_DIR, "consolidation_ledger.jsonl")

_LOG = print

MAX_FACTS_PER_RUN = 10      # hard flood-cap: a bad distill can't spam the graph
MIN_EPISODES = 4            # quieter day than this -> NO_ACTION (nothing to learn)
LOOKBACK_HOURS = 30         # last ~day (+slack for a late run)
_ALLOWED_NODE_TYPES = {"fact", "preference", "lesson", "entity_fact"}


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


def _load_recent_episodes(now=None) -> list[dict]:
    """Read raw episodes.jsonl rows from the last LOOKBACK_HOURS (schema-tolerant)."""
    now = now or datetime.now(PACIFIC)
    cutoff = now - timedelta(hours=LOOKBACK_HOURS)
    rows = []
    if not os.path.exists(EPISODES_FILE):
        return rows
    try:
        with open(EPISODES_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = r.get("ts") or r.get("date") or ""
                try:
                    dt = datetime.fromisoformat(str(ts))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=PACIFIC)
                except Exception:
                    continue
                if dt >= cutoff:
                    rows.append(r)
    except Exception as e:
        _LOG(f"[CONSOLIDATE] episodes read failed: {e}")
    return rows


def _episode_text(r: dict) -> str:
    """Flatten an episode row (either schema) into one distillable line."""
    parts = []
    for k in ("context", "content", "signals", "outcome", "lesson", "text"):
        v = r.get(k)
        if isinstance(v, (list, tuple)):
            v = "; ".join(str(x) for x in v)
        if v:
            parts.append(str(v))
    return " | ".join(parts)[:600]


_DISTILL_PROMPT = """You are the nightly memory-consolidation pass for a personal AI agent.
Below are today's raw interaction episodes. Distill ONLY durable, forward-useful facts —
things worth remembering in 6 months: the user's stated preferences and corrections,
decisions made (with their reason), and stable facts about entities (people, businesses,
holdings). SKIP: transient chatter, one-off statuses, anything already obvious.

Rules:
- At most {max_facts} facts. Fewer is better. Zero is a valid answer.
- Each fact must be SELF-CONTAINED (readable with no other context) and ≤ 200 chars.
- node_type: one of fact | preference | lesson | entity_fact.
- entity_key: short slug for the subject (e.g. "alex", "ismael", "vector", "NVDA") or null.
- supersedes_hint: if this fact UPDATES something previously true (a changed preference,
  a reversed decision), give 3-6 keywords identifying the OLD fact; else null.
- importance: 0.3 (minor) to 0.9 (doctrine-level).

Reply with ONLY a JSON array (no prose):
[{{"content": "...", "node_type": "...", "entity_key": null, "importance": 0.5,
   "supersedes_hint": null}}]

EPISODES:
{episodes}"""


def _distill(episodes: list[dict]) -> list[dict]:
    """One off-chat brain call through the router (degrade chain applies)."""
    lines = [f"- [{(r.get('ts') or r.get('date') or '')[:16]}] {_episode_text(r)}"
             for r in episodes if _episode_text(r)]
    if not lines:
        return []
    prompt = _DISTILL_PROMPT.format(max_facts=MAX_FACTS_PER_RUN,
                                    episodes="\n".join(lines[:120]))
    try:
        import model_router as MR
        raw = MR.claude_code_consult(prompt, timeout_sec=300)
    except Exception as e:
        _LOG(f"[CONSOLIDATE] consult failed: {e}")
        return []
    if not raw:
        return []
    m = re.search(r"\[.*\]", raw, re.DOTALL)
    if not m:
        return []
    try:
        arr = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for f in arr if isinstance(arr, list) else []:
        if not isinstance(f, dict):
            continue
        content = str(f.get("content") or "").strip()
        ntype = str(f.get("node_type") or "").strip()
        if not content or len(content) > 300 or ntype not in _ALLOWED_NODE_TYPES:
            continue
        out.append({
            "content": content,
            "node_type": ntype,
            "entity_key": (str(f["entity_key"]).strip()[:60].lower()
                           if f.get("entity_key") else None),
            "importance": max(0.1, min(0.9, float(f.get("importance") or 0.5))),
            "supersedes_hint": (str(f["supersedes_hint"]).strip()[:120]
                                if f.get("supersedes_hint") else None),
        })
        if len(out) >= MAX_FACTS_PER_RUN:
            break
    return out


def _find_superseded_node(MG, hint: str, entity_key: str | None):
    """Best-effort keyword lookup of the OLD node a new fact supersedes. Read-only;
    a miss just means no supersedes edge (the new node still lands)."""
    try:
        res = MG.recall(hint, k=3) if hasattr(MG, "recall") else None
        for cand in ((res or {}).get("results") or (res or {}).get("nodes") or []):
            nid = cand.get("id") or cand.get("node_id")
            if nid and (not entity_key or cand.get("entity_key") in (None, entity_key)):
                return nid
    except Exception:
        pass
    return None


def run_memory_consolidation(now=None) -> dict:
    """Nightly System-2 pass: episodes -> durable facts -> bi-temporal graph.
    Append-only, capped, idempotent (content-hash dedup). Returns {ok, ...};
    a quiet day is ok+NO-op, never an error."""
    now = now or datetime.now(PACIFIC)
    episodes = _load_recent_episodes(now)
    result = {"ok": True, "episodes_seen": len(episodes), "facts_written": 0,
              "supersedes_edges": 0, "skipped": 0}
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(STAMP_FILE, "w", encoding="utf-8") as f:
            f.write(now.isoformat())
    except Exception:
        pass
    if len(episodes) < MIN_EPISODES:
        result["note"] = f"quiet day ({len(episodes)} episodes < {MIN_EPISODES}) — nothing to consolidate"
        _LOG(f"[CONSOLIDATE] {result['note']}")
        return result

    facts = _distill(episodes)
    if not facts:
        result["note"] = "distill produced no durable facts (valid outcome)"
        _LOG(f"[CONSOLIDATE] {result['note']}")
        return result

    try:
        import iron_mind_memory_graph as MG
    except Exception as e:
        return {"ok": False, "error": f"memory graph unavailable: {e}"}

    written = []
    for f in facts:
        try:
            w = MG.write_node(f["node_type"], f["content"],
                              entity_key=f["entity_key"],
                              importance=f["importance"],
                              tags=["consolidated"],
                              metadata={"consolidated_at": now.isoformat()[:19]},
                              source="nightly_consolidation")
        except Exception as e:
            _LOG(f"[CONSOLIDATE] write failed: {e}")
            result["skipped"] += 1
            continue
        if not (isinstance(w, dict) and w.get("ok")):
            result["skipped"] += 1
            continue
        result["facts_written"] += 1
        written.append((w.get("id"), f))
        # Bi-temporal update: link new -> old with a supersedes edge (history kept).
        if f["supersedes_hint"] and w.get("id"):
            old_id = _find_superseded_node(MG, f["supersedes_hint"], f["entity_key"])
            if old_id and old_id != w["id"]:
                try:
                    MG.link(w["id"], old_id, "supersedes", weight=1.0)
                    # INVALIDATE the old node too (2026-07-02 fix): linking alone left the
                    # superseded fact with valid_to=NULL, so all three recall passes kept
                    # returning it ALONGSIDE its replacement. The migrate path does both.
                    MG.supersede(old_id, valid_to=now.isoformat())
                    result["supersedes_edges"] += 1
                except Exception:
                    pass

    try:
        with open(LEDGER_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now.isoformat()[:19], **{k: result[k] for k in
                     ("episodes_seen", "facts_written", "supersedes_edges", "skipped")},
                    "facts": [fa["content"][:120] for _id, fa in written]}) + "\n")
    except Exception:
        pass
    _LOG(f"[CONSOLIDATE] {result['facts_written']} fact(s) consolidated "
         f"({result['supersedes_edges']} supersedes) from {len(episodes)} episodes")
    return result


SCHEDULER_TASK = {
    "name": "memory_consolidation_nightly",
    "prompt": ("[MEMORY CONSOLIDATION — nightly 01:30 PT]\n\n"
               "Call iron_mind_consolidation.run_memory_consolidation(). Distills the "
               "day's episodes into durable facts in the bi-temporal memory graph "
               "(append-only, supersedes-linked). Output exactly NO_ACTION."),
    "trigger": {"type": "daily", "at": "01:30"},
    "window_note": "Sleep-time memory consolidation — nightly 01:30 PT (before the 02:00 GC)",
}

CONSOLIDATION_TOOL_IMPLS = {
    "memory_consolidation": lambda **_kw: run_memory_consolidation(),
}
CONSOLIDATION_TOOL_SCHEMAS = [{
    "name": "memory_consolidation",
    "description": ("Run the sleep-time memory consolidation NOW: distill recent episodes "
                    "into durable facts in the bi-temporal memory graph (append-only, "
                    "supersedes-linked, capped). Normally runs nightly at 01:30; call "
                    "on-demand after an important day. Returns counts."),
    "parameters": {"type": "object", "properties": {}, "required": []},
}]
