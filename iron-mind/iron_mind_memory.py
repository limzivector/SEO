"""
Iron Mind v7.0 — Episodic Memory + Fact Store

Two layers:

1) EPISODES (data/episodes.jsonl)
   Every meaningful turn — user messages and bot replies — gets embedded and
   appended. Retrieval at query time pulls the top-K most semantically similar
   past episodes and injects them into the agent's context. This is what
   transforms Iron Mind from "remembers last 50 turns" to "remembers everything
   that mattered, ever."

   Episode schema:
     {
       "id":         "ep-2026-05-07T19-30-12-abc",
       "ts":         "2026-05-07T19:30:12-07:00",
       "role":       "user" | "assistant",
       "content":    "raw text",
       "tags":       ["dispatch", "stucco", ...],   optional
       "embedding":  [0.012, -0.331, ...]           gemini-embedding-001, 768d
     }

   On each turn:
     - record(role, content, tags?) -> embeds text, appends to JSONL.
     - recall(query, k=8, since_days=None) -> embeds query, returns top-K episodes.

2) FACTS (data/facts.json)
   Time-stamped, provenance-tagged truths about the user. Every fact has:
     - key:           "weight" | "lean_bulk_calorie_floor" | "primary_timezone"
     - value:         scalar / dict / list
     - as_of:         ISO timestamp the fact was true at
     - confirmed_by:  "user_confirmed" | "bot_asserted"
     - source_quote:  optional verbatim quote from the user
     - superseded_by: optional pointer to the fact entry that replaced this one

   When new info conflicts, OLD facts get superseded_by set rather than deleted.
   Iron Mind can answer "when did X change" months later.

Both layers degrade gracefully if embeddings are unavailable (no API key, no
network). Episodes still get stored; recall returns recent episodes by time
when no embeddings are present.
"""
from __future__ import annotations

import json
import math
import os
import threading
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
EPISODES_FILE = os.path.join(DATA_DIR, "episodes.jsonl")
FACTS_FILE = os.path.join(DATA_DIR, "facts.json")

_lock = threading.Lock()
_LOG = print

# Injected at startup
_EMBED_FN = None  # callable(text) -> {"ok": bool, "vector": [float], ...}
_SUPABASE_SYNC_FN = None  # callable(episode_dict) -> None — async cloud sync

# In-memory cache — kept HOT. Full corpus in RAM; only reloads when new episodes
# are appended. At 20 years of use this may grow large but modern hardware has
# 16-64GB RAM — we use it. Disk is the write-ahead log; RAM is the query layer.
_episode_cache = None
_cache_loaded_at = 0
_CACHE_TTL_SECS = 600  # 10-minute TTL — stay hot between conversations

# 20-year content horizon: no hard cap on episode content length.
# Long entries (tool results, analysis) are richer memory signals.
EPISODE_CONTENT_MAX = 32_000  # was 6000 — raised 5x

def configure(embed_fn, log_fn=None, supabase_sync_fn=None):
    """Inject the embedding function, optional logger, and optional cloud sync."""
    global _EMBED_FN, _LOG, _SUPABASE_SYNC_FN
    _EMBED_FN = embed_fn
    if log_fn:
        _LOG = log_fn
    if supabase_sync_fn:
        _SUPABASE_SYNC_FN = supabase_sync_fn

# ════════════════════════════════════════════════════════════════
# EPISODE STORAGE
# ════════════════════════════════════════════════════════════════

def _now_iso():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")

def _load_episodes() -> list:
    """Load all episodes from disk. Cached briefly."""
    global _episode_cache, _cache_loaded_at
    import time
    now = time.time()
    if _episode_cache is not None and (now - _cache_loaded_at) < _CACHE_TTL_SECS:
        return _episode_cache
    eps = []
    try:
        if os.path.exists(EPISODES_FILE):
            with open(EPISODES_FILE, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try: eps.append(json.loads(line))
                        except json.JSONDecodeError: continue
    except Exception as e:
        _LOG(f"[MEMORY] failed to load episodes: {e}")
    _episode_cache = eps
    _cache_loaded_at = now
    return eps

def _append_episode(ep: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(EPISODES_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(ep, ensure_ascii=False) + "\n")
    # Invalidate cache
    global _episode_cache
    _episode_cache = None


def record(role: str, content: str, tags: list = None) -> dict:
    """Embed + append an episode. role is 'user' or 'assistant'.
    Skip empty / trivial content. Returns {ok, id} or {ok: False, reason}."""
    if not content or not content.strip(): return {"ok": False, "reason": "empty"}
    text = content.strip()
    if len(text) < 8: return {"ok": False, "reason": "too short"}

    # Try to embed; fall back to time-based storage without vector if it fails
    embedding = None
    if _EMBED_FN:
        try:
            r = _EMBED_FN(text)
            if r.get("ok"):
                embedding = r["vector"]
        except Exception as e:
            _LOG(f"[MEMORY] embed failed: {e}")

    ep = {
        "id": f"ep-{datetime.now(PACIFIC).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}",
        "ts": _now_iso(),
        "role": role,
        "content": text[:EPISODE_CONTENT_MAX],  # 32k — richer signal
        "tags": tags or [],
        "embedding": embedding,
    }
    _append_episode(ep)
    # Async cloud sync — fire-and-forget, never blocks the main loop
    if _SUPABASE_SYNC_FN:
        try:
            import threading as _t
            _t.Thread(target=_SUPABASE_SYNC_FN, args=(ep,), daemon=True).start()
        except Exception:
            pass
    return {"ok": True, "id": ep["id"], "embedded": embedding is not None}

# ════════════════════════════════════════════════════════════════
# RECALL — vector similarity + time fallback
# ════════════════════════════════════════════════════════════════

def _cosine(a: list, b: list) -> float:
    if not a or not b or len(a) != len(b): return 0.0
    dot = sum(x*y for x, y in zip(a, b))
    na = math.sqrt(sum(x*x for x in a))
    nb = math.sqrt(sum(y*y for y in b))
    if na == 0 or nb == 0: return 0.0
    return dot / (na * nb)


# Phase 2A.16 — Scoped semantic recall. Each scope maps to a filter the
# recall() function applies BEFORE embedding similarity, so a scheduled
# task's recall query is constrained to the domain it cares about. E.g.
# the reputation_daily_scan task wants reputation episodes ONLY — it does
# NOT want recent Phase 2A engineering chatter pulled into the context.
#
# Schema: scope_key → {"tags": [...], "content_substr": [...], "roles": [...]}
# An episode matches the scope if it matches ANY tag, ANY content substring
# (case-insensitive), OR has a role in roles (when roles set). Unknown
# scope keys fall through to no-op (recall behaves as if scope was None).
SCOPE_FILTERS: dict = {
    "reputation": {
        "tags": ["reputation", "reviews", "google_review", "yelp_review"],
        "content_substr": [
            "reputation_scan", "google review", "yelp review",
            "new reviews", "review came in", "1-star", "5-star",
            "vector", "bmg", "stucco champions",
        ],
    },
    "living_profile": {
        "tags": ["living_profile", "behavioral_pattern", "decision_style",
                 "stress_signal", "growth_observation"],
        "content_substr": [
            "decision_style", "behavioral_patterns", "stress_signals",
            "what_lands", "revealed_preferences", "living_profile",
        ],
    },
    "decisions": {
        "tags": ["decision", "decision_review", "prediction"],
        "content_substr": [
            "decided", "decision:", "list_decisions", "decision_review",
            "verdict:", "prediction", "log_decision",
        ],
    },
    "self_health": {
        "tags": ["self_health", "critic_storm", "iteration_loop",
                 "module_load_failure", "engineer_skip"],
        "content_substr": [
            "diagnose_self_health", "iron mind self-check",
            "critic storm", "module load fail", "engineer_skipped_commit",
        ],
    },
    "crm_chat": {
        # Tags are exact-match against an episode's own tag list (low false-positive),
        # so brand/domain tags are safe here. Content substrings must be CRM-specific
        # PHRASES -- bare words like "vector"/"storage"/"chat" leaked engineering/infra
        # episodes (e.g. "vector embedding", "disk storage") and were removed.
        "tags": ["crm_chat", "crm", "pwa", "crew", "vector", "bmg",
                 "installation", "estimate", "invoice", "payroll", "timecard"],
        "content_substr": [
            "vector install", "vector services", "business moving group", "bmg crew",
            "crew app", "command center", "timecard", "timesheet", "daily log",
            "work order", "punch list", "dispatch", "storage agreement", "demurrage",
            "estimate", "invoice", "payroll", "myinstantbook",
        ],
    },
}


def _episode_in_scope(ep: dict, spec: dict) -> bool:
    """True iff `ep` matches the scope spec. ANY-hit semantics so callers
    can broaden a scope just by extending its filter list."""
    if not spec:
        return True
    tags_wanted = spec.get("tags") or []
    if tags_wanted and any(t in (ep.get("tags") or []) for t in tags_wanted):
        return True
    substrs = spec.get("content_substr") or []
    if substrs:
        content_low = (ep.get("content") or "").lower()
        if any(s.lower() in content_low for s in substrs):
            return True
    roles_wanted = spec.get("roles") or []
    if roles_wanted and ep.get("role") in roles_wanted:
        return True
    # Spec had filters but none matched.
    return False


def recall(query: str, k: int = 8, since_days: int = None,
           role: str = None, exclude_recent_minutes: int = 5,
           scope: str = None) -> dict:
    """Retrieve top-K episodes most similar to `query`.
    since_days: optional cutoff (e.g. only look at last 30 days).
    role: optional filter ('user' or 'assistant').
    exclude_recent_minutes: skip very recent episodes (avoids retrieving the
        message you literally just stored).
    scope: Phase 2A.16 — optional scope key (see SCOPE_FILTERS). Filters
        episodes BEFORE similarity scoring so scheduled tasks don't get
        cross-contaminated with off-topic context. Unknown scopes are
        ignored (recall behaves as if scope was None)."""
    eps = _load_episodes()
    if not eps:
        return {"ok": True, "matches": [], "count": 0}

    now = datetime.now(PACIFIC)
    if since_days:
        cutoff = now - timedelta(days=since_days)
        eps = [e for e in eps if datetime.fromisoformat(e["ts"]) >= cutoff]
    if role:
        eps = [e for e in eps if e.get("role") == role]
    # Exclude very recent
    if exclude_recent_minutes > 0:
        recent_cut = now - timedelta(minutes=exclude_recent_minutes)
        eps = [e for e in eps if datetime.fromisoformat(e["ts"]) < recent_cut]
    # Phase 2A.16 — scope filter. Applied after time/role filters so the
    # SCOPE_FILTERS spec doesn't need to know about windows.
    if scope:
        spec = SCOPE_FILTERS.get(scope)
        if spec is not None:
            eps = [e for e in eps if _episode_in_scope(e, spec)]

    # Try embedded retrieval if we have an embed fn AND query produces a vector
    qvec = None
    if _EMBED_FN:
        try:
            r = _EMBED_FN(query)
            if r.get("ok"): qvec = r["vector"]
        except Exception:
            pass

    scored = []
    if qvec:
        for e in eps:
            v = e.get("embedding")
            if not v: continue
            scored.append((_cosine(qvec, v), e))
        scored.sort(key=lambda t: t[0], reverse=True)
        top = scored[:k]
        return {
            "ok": True,
            "method": "embedding",
            "count": len(top),
            "matches": [{
                "id": e["id"], "ts": e["ts"], "role": e["role"],
                "content": e["content"][:600],
                "score": round(score, 4),
            } for score, e in top],
        }

    # Fallback: most-recent-first
    eps.sort(key=lambda e: e["ts"], reverse=True)
    top = eps[:k]
    return {
        "ok": True,
        "method": "recency",
        "count": len(top),
        "matches": [{
            "id": e["id"], "ts": e["ts"], "role": e["role"],
            "content": e["content"][:600],
            "score": None,
        } for e in top],
    }


def episode_count() -> dict:
    """Quick stats on the episode store. Useful for debugging."""
    eps = _load_episodes()
    embedded = sum(1 for e in eps if e.get("embedding"))
    return {"ok": True, "total": len(eps), "embedded": embedded,
            "first_ts": eps[0]["ts"] if eps else None,
            "last_ts": eps[-1]["ts"] if eps else None}

# ════════════════════════════════════════════════════════════════
# FACT STORE — provenance-aware key/value with supersede chains
# ════════════════════════════════════════════════════════════════

def _load_facts() -> dict:
    if not os.path.exists(FACTS_FILE):
        return {"facts": []}
    try:
        with open(FACTS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict) or "facts" not in d:
            return {"facts": []}
        return d
    except Exception:
        return {"facts": []}

def _save_facts(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        tmp = FACTS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
            f.flush()
            try: os.fsync(f.fileno())
            except Exception: pass
        os.replace(tmp, FACTS_FILE)


DOCTRINE_LOAD_LOG = os.path.join(DATA_DIR, "doctrine_load_log.jsonl")
INFERRED_CANDIDATES_FILE = os.path.join(DATA_DIR, "inferred_candidates.jsonl")


def _emit_doctrine_log(event: str, detail: str):
    """Append a line to the doctrine load log (Step 11.5)."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry = json.dumps({"ts": _now_iso(), "event": event, "detail": detail})
        with open(DOCTRINE_LOAD_LOG, "a", encoding="utf-8") as f:
            f.write(entry + "\n")
    except Exception:
        pass


def store_fact(key: str, value, confirmed_by: str = "bot_asserted",
               source_quote: str = "", as_of: str = None) -> dict:
    """Store a fact about the user with provenance. If a non-superseded fact
    already exists for `key`, it is marked superseded_by the new entry.

    Step 11.6 integrity gate: confirmed_by="inferred" is REJECTED and routed
    to inferred_candidates.jsonl instead of facts.json. Valid values:
      user_confirmed, bot_asserted, operator_explicit, tool_grounded,
      graded_outcome, bot_observed
    """
    if not key: return {"ok": False, "error": "empty key"}
    # 11.6: reject "inferred" as top-level confirmed_by
    _valid_confirmed_by = (
        "user_confirmed", "bot_asserted", "operator_explicit",
        "tool_grounded", "graded_outcome", "bot_observed"
    )
    if confirmed_by == "inferred":
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            candidate = {
                "ts": _now_iso(), "key": key, "value": value,
                "source_quote": source_quote, "as_of": as_of or _now_iso(),
                "rejected_reason": "confirmed_by=inferred not allowed in facts store"
            }
            with open(INFERRED_CANDIDATES_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(candidate) + "\n")
        except Exception:
            pass
        _emit_doctrine_log("store_fact_rejected", f"key={key} confirmed_by=inferred routed to inferred_candidates.jsonl")
        return {"ok": False, "error": "confirmed_by='inferred' is not permitted. Use bot_asserted with a source_quote, or user_confirmed. Entry routed to inferred_candidates.jsonl."}
    if confirmed_by not in _valid_confirmed_by:
        return {"ok": False, "error": f"confirmed_by must be one of: {', '.join(_valid_confirmed_by)}"}
    if as_of is None:
        as_of = _now_iso()
    d = _load_facts()
    new_id = f"f-{datetime.now(PACIFIC).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    new_entry = {
        "id": new_id,
        "key": key,
        "value": value,
        "as_of": as_of,
        "confirmed_by": confirmed_by,
        "source_quote": source_quote,
        "superseded_by": None,
    }
    # Mark prior live facts for the same key as superseded
    for f in d["facts"]:
        if f.get("key") == key and f.get("superseded_by") is None and f.get("id") != new_id:
            f["superseded_by"] = new_id
    d["facts"].append(new_entry)
    _save_facts(d)
    return {"ok": True, "fact": new_entry, "summary": f"stored fact {key}={value!r} ({confirmed_by})"}


def get_fact(key: str, include_history: bool = False) -> dict:
    """Get the current live value for `key` (most recent non-superseded entry).
    If include_history=True, also returns prior superseded entries.
    Step 11.5: tombstoned (_quarantined=True) entries are skipped."""
    d = _load_facts()
    real_facts = [f for f in d["facts"] if not f.get("_quarantined")]
    matches = [f for f in real_facts if f.get("key") == key]
    if not matches: return {"ok": False, "error": f"no fact for {key!r}"}
    live = [f for f in matches if f.get("superseded_by") is None]
    out = {"ok": True, "key": key}
    if live:
        out["current"] = live[-1]
    else:
        out["current"] = None
    if include_history:
        out["history"] = sorted(matches, key=lambda f: f.get("as_of", ""))
    return out


def list_facts(prefix: str = None) -> dict:
    """List all live (non-superseded) facts, optionally filtered by key prefix.
    Step 11.5: tombstoned (_quarantined=True) entries are skipped and counted
    in the boot audit log."""
    d = _load_facts()
    all_facts = d["facts"]
    tombstones = [f for f in all_facts if f.get("_quarantined")]
    real_facts = [f for f in all_facts if not f.get("_quarantined")]
    live = [f for f in real_facts if f.get("superseded_by") is None]
    if prefix:
        live = [f for f in live if f.get("key", "").startswith(prefix)]
    if tombstones:
        _emit_doctrine_log(
            "list_facts_boot",
            f"loaded {len(live)} active facts, skipped {len(tombstones)} quarantine tombstones: "
            + ", ".join(t.get("original_key", t.get("quarantine_id", "?")) for t in tombstones)
        )
    return {"ok": True, "count": len(live), "facts": live}


def remove_fact(key: str = None, pattern: str = None,
                  contains: str = None) -> dict:
    """Phase 2A.29.10 — surgical fact removal.

    Marks matching facts as superseded with a 'removed' tombstone. Used
    to scrub fabricated/Mirror-flagged content from long-term memory.
    Match modes:
      • key=X      — exact key match
      • pattern=X  — key startswith X (prefix match)
      • contains=X — value or key contains X (substring)
    At least one of key/pattern/contains must be supplied.

    Returns {ok, removed_count, removed_keys}.
    """
    if not (key or pattern or contains):
        return {"ok": False,
                "error": "supply key, pattern, or contains"}
    d = _load_facts()
    removed_keys: list[str] = []
    for f in d["facts"]:
        if f.get("superseded_by") is not None:
            continue
        fkey = (f.get("key") or "")
        fval = str(f.get("value", ""))
        match = False
        if key and fkey == key:
            match = True
        if pattern and fkey.startswith(pattern):
            match = True
        if contains and (contains.lower() in fkey.lower()
                         or contains.lower() in fval.lower()):
            match = True
        if match:
            f["superseded_by"] = "removed_by_operator"
            f["removed_at"] = _now_iso()
            removed_keys.append(fkey)
    if removed_keys:
        _save_facts(d)
    return {"ok": True,
            "removed_count": len(removed_keys),
            "removed_keys": removed_keys}

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

MEMORY_TOOL_IMPLS = {
    "recall_episodes": recall,
    "episode_count": episode_count,
    "store_fact": store_fact,
    "get_fact": get_fact,
    "list_facts": list_facts,
    "remove_fact": remove_fact,
}

MEMORY_TOOL_SCHEMAS = [
    {"name": "recall_episodes", "description": "Search the long-term episodic memory for past turns most semantically related to a query. Use when the user asks 'remember when...', 'what did I say about...', or you need context from a past session not in the current conversation. Pass `scope` to constrain recall to a domain (reputation / living_profile / decisions / self_health / crm_chat) — required for scheduled tasks so off-topic context doesn't bleed in.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string"},
         "k": {"type": "integer", "description": "How many episodes to retrieve. Default 8."},
         "since_days": {"type": "integer", "description": "Optional: only look at last N days."},
         "role": {"type": "string", "enum": ["user", "assistant"], "description": "Optional: filter by role."},
         "scope": {"type": "string", "enum": ["reputation", "living_profile", "decisions", "self_health", "crm_chat"], "description": "Phase 2A.16 — restrict recall to a domain. Scheduled tasks should set this so engineering / trading chatter doesn't pollute the context."},
     }, "required": ["query"]}},

    {"name": "episode_count", "description": "Stats on the episodic memory store (how many episodes, how many embedded, oldest/newest timestamps).",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "store_fact", "description": "Record a time-stamped fact about the user with provenance. Pass confirmed_by='user_confirmed' ONLY if the user just stated this directly. Otherwise default 'bot_asserted'. Existing live facts for the same key get auto-superseded.",
     "parameters": {"type": "object", "properties": {
         "key": {"type": "string", "description": "Stable identifier, e.g. 'weight', 'primary_goal', 'avoid_dense_carbs'."},
         "value": {"description": "Any JSON-serializable value."},
         "confirmed_by": {"type": "string", "enum": ["user_confirmed", "bot_asserted"]},
         "source_quote": {"type": "string", "description": "Optional verbatim quote when user_confirmed."},
         "as_of": {"type": "string", "description": "Optional ISO timestamp the fact is true at. Defaults to now."},
     }, "required": ["key", "value"]}},

    {"name": "get_fact", "description": "Retrieve the current live value for a fact key, with optional history.",
     "parameters": {"type": "object", "properties": {
         "key": {"type": "string"},
         "include_history": {"type": "boolean"},
     }, "required": ["key"]}},

    {"name": "remove_fact", "description": "Surgical fact removal — marks matching facts as superseded. Use to scrub fabricated content from memory. Pass exactly one of: key (exact match), pattern (prefix), or contains (substring in key or value).",
     "parameters": {"type": "object", "properties": {
         "key": {"type": "string"},
         "pattern": {"type": "string"},
         "contains": {"type": "string"},
     }, "required": []}},

    {"name": "list_facts", "description": "List all live facts about the user.",
     "parameters": {"type": "object", "properties": {
         "prefix": {"type": "string", "description": "Optional key prefix filter."},
     }, "required": []}},
]


if __name__ == "__main__":
    # Self-test cosine
    a = [1, 0, 0]; b = [1, 0, 0]; c = [0, 1, 0]
    assert abs(_cosine(a, b) - 1.0) < 1e-9
    assert abs(_cosine(a, c) - 0.0) < 1e-9
    print("cosine math OK")
    # Self-test fact supersession
    import tempfile, shutil
    bak = FACTS_FILE + ".bak"
    if os.path.exists(FACTS_FILE): shutil.copy(FACTS_FILE, bak)
    try:
        # Use a temp file
        globals()['FACTS_FILE'] = tempfile.mktemp(suffix=".json")
        r1 = store_fact("test_weight", 156, "user_confirmed", "I'm 156 lbs", "2026-04-30T08:00:00-07:00")
        r2 = store_fact("test_weight", 158, "user_confirmed", "I'm 158 today", "2026-05-07T08:00:00-07:00")
        cur = get_fact("test_weight", include_history=True)
        print(f"current: {cur['current']['value']} as_of {cur['current']['as_of']}")
        print(f"history: {len(cur['history'])} entries")
        assert cur["current"]["value"] == 158
        assert len(cur["history"]) == 2
        print("fact supersession OK")
    finally:
        try: os.remove(globals()['FACTS_FILE'])
        except: pass
        if os.path.exists(bak): shutil.move(bak, FACTS_FILE.replace(".tmp", "") )
    print(f"Tools: {len(MEMORY_TOOL_IMPLS)}, schemas: {len(MEMORY_TOOL_SCHEMAS)}")
