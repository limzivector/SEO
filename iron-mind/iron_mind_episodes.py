"""
Iron Mind — Episodes System (Surgery Gap #1)

Behavioral snapshot layer. Every significant decision, conversation turn, or
observation gets compressed into an episode — a short, searchable record of
what happened, what signals were present, and what the outcome was.

Episodes feed two systems:
  1. living_profile (rebuild_at 23:00 PT) — behavioral model of Alex
  2. calibration  — outcome tracking per domain

Storage: data/episodes.jsonl (append-only, one JSON object per line).
Retrieval: cosine similarity on keyword overlap (no embedding dependency).
           Fast enough for k=50 over 90 days at Iron Mind's episode velocity.

Public API:
    log_episode(context, decision_id, signals, outcome, domain, tags)
    recall_episodes(query, k, since_days, scope)
    episode_count()
    get_episode(episode_id)

Registration:
    EPISODES_TOOL_IMPLS  — wire into TOOLS.TOOL_IMPLS
    EPISODES_TOOL_SCHEMAS — append to TOOLS.TOOL_SCHEMAS
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
EPISODES_FILE = os.path.join(DATA_DIR, "episodes.jsonl")

_lock = threading.Lock()
_LOG = print


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


# ════════════════════════════════════════════════════════════════
# WRITE — log_episode
# ════════════════════════════════════════════════════════════════

def log_episode(
    context: str,
    decision_id: str = "",
    signals: list = None,
    outcome: str = "",
    domain: str = "",
    tags: list = None,
    source: str = "agent",
) -> dict:
    """
    Persist a behavioral episode to data/episodes.jsonl.

    Args:
        context:     What happened — a 1-4 sentence description of the
                     situation, the key exchange, or the decision made.
                     Be specific. Vague episodes are useless for recall.
        decision_id: If this episode corresponds to a logged decision, its ID.
        signals:     List of behavioral signals observed (e.g.
                     ["stress: urgent tone", "pattern: late-night sprint",
                      "anchor: metabolic deficit"]).
        outcome:     What happened afterward, if known at log time. Can be
                     updated later with log_episode on same decision_id.
        domain:      Calibration domain this episode informs (e.g.
                     'estimate_close_rate', 'trading_thesis_30d', 'business').
        tags:        Free-form labels for recall (e.g. ['ops', 'health', 'decision']).
        source:      Who created this episode: 'agent' | 'task' | 'user'.

    Returns:
        {ok, episode_id, path}
    """
    if not context or not context.strip():
        return {"ok": False, "error": "context is required and cannot be empty"}

    now = datetime.now(PACIFIC)
    episode_id = f"ep-{now.strftime('%Y-%m-%dT%H:%M:%S')}"

    entry = {
        "episode_id": episode_id,
        "ts": now.isoformat(timespec="seconds"),
        "date": now.date().isoformat(),
        "context": context.strip(),
        "decision_id": decision_id or "",
        "signals": signals or [],
        "outcome": outcome or "",
        "domain": domain or "",
        "tags": tags or [],
        "source": source,
    }

    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(EPISODES_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass

    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("EPISODE_LOGGED",
                         episode_id=episode_id,
                         domain=domain or "—",
                         context_len=len(context))
    except Exception:
        pass

    # Phase 16: auto-embed into semantic memory (background, no slowdown)
    try:
        import iron_mind_semantic as SEMANTIC
        SEMANTIC.hook_episode(entry)
    except Exception:
        pass

    # P1 Iron Memory Graph dual-write (background, never blocks the turn)
    try:
        import iron_mind_memory_graph as GRAPH
        GRAPH.mirror_episode(entry)
    except Exception:
        pass

    return {"ok": True, "episode_id": episode_id, "path": EPISODES_FILE}


# ════════════════════════════════════════════════════════════════
# READ — recall_episodes
# ════════════════════════════════════════════════════════════════

def _tokenize(text: str) -> set:
    """Lowercase alphanumeric tokens, length >= 3. Fast keyword overlap."""
    return set(re.findall(r"[a-z0-9]{3,}", text.lower()))


def _score(episode: dict, query_tokens: set) -> float:
    """Keyword overlap score: hits / (query_len + 1)."""
    haystack = " ".join([
        episode.get("context", ""),
        episode.get("outcome", ""),
        episode.get("domain", ""),
        " ".join(episode.get("signals", [])),
        " ".join(episode.get("tags", [])),
    ])
    ep_tokens = _tokenize(haystack)
    overlap = len(query_tokens & ep_tokens)
    return overlap / (len(query_tokens) + 1)


def _recency_weight(ts_str: str) -> float:
    """Step 17.6: Decay multiplier based on episode age.
    Recent episodes rank higher than old ones with identical keyword scores.
      0-7 days:   1.0  (full weight)
      8-30 days:  0.7
      31-90 days: 0.4
      >90 days:   0.2
    """
    try:
        ep_dt = datetime.fromisoformat(ts_str)
        if ep_dt.tzinfo is not None:
            from datetime import timezone as _tz
            ep_dt = ep_dt.astimezone(_tz.utc).replace(tzinfo=None)
        age_days = max(0, (datetime.utcnow() - ep_dt).days)
        if age_days <= 7:  return 1.0
        if age_days <= 30: return 0.7
        if age_days <= 90: return 0.4
        return 0.2
    except Exception:
        return 0.5


def _normalize_episode(ep: dict) -> dict:
    """Tolerate BOTH episode schemas present in episodes.jsonl.

    Legacy (log_episode):      {episode_id, ts, date, context, signals, outcome, domain, tags}
    Current (memory.record):   {id, ts, role, content, tags, embedding}

    The live writer is iron_mind_memory.record() (the Telegram/semantic turn
    logger) which emits id/role/content and crucially NO `date` field. Every
    reader below keys off `date`, `context`, and `episode_id`; without this shim
    a current-schema row defaults `date` to "0", which sorts before any cutoff,
    so 100% of rows are silently dropped (recall returns 0 on a full, fresh
    store). Derive the reader-facing fields from the writer's fields when absent.
    Mutates and returns ep. Idempotent and backward-compatible with legacy rows.
    """
    if not ep.get("episode_id"):
        ep["episode_id"] = ep.get("id", "")
    if not ep.get("date"):
        ep["date"] = (ep.get("ts", "") or "")[:10]
    if not ep.get("context"):
        ep["context"] = ep.get("content", "") or ""
    return ep


def recall_episodes(
    query: str = "*",
    k: int = 20,
    since_days: int = 90,
    scope: str = "",
) -> dict:
    """
    Retrieve the k most relevant episodes matching query within since_days.

    Args:
        query:      Natural-language query or '*' for all recent episodes.
                    Keywords are extracted and matched against episode text.
        k:          Max episodes to return (default 20, max 100).
        since_days: Only consider episodes from the last N days (default 90).
        scope:      Optional filter: 'decisions' | 'trading' | 'health' |
                    'ops' | 'engineering' — filters by tag or domain prefix.
                    Empty string = no filter.

    Returns:
        {ok, count, episodes: [{episode_id, ts, date, context, signals,
                                outcome, domain, tags, decision_id}]}
    """
    if not os.path.exists(EPISODES_FILE):
        return {"ok": True, "count": 0, "episodes": [],
                "note": "No episodes logged yet — episodes.jsonl does not exist."}

    k = min(max(1, k), 100)
    cutoff = (datetime.now(PACIFIC) - timedelta(days=since_days)).date().isoformat()

    # Load and date-filter
    raw = []
    try:
        with open(EPISODES_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ep = _normalize_episode(json.loads(line))
                    if ep.get("date", "0") >= cutoff:
                        raw.append(ep)
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        return {"ok": False, "error": str(e)}

    # Scope filter
    if scope:
        scope_lower = scope.lower()
        def _scope_match(ep):
            domain = ep.get("domain", "").lower()
            tags = [t.lower() for t in ep.get("tags", [])]
            return (scope_lower in domain or
                    any(scope_lower in t for t in tags) or
                    scope_lower in ep.get("context", "").lower())
        raw = [ep for ep in raw if _scope_match(ep)]

    # Rank
    if query.strip() == "*":
        # No query: return most recent k
        ranked = sorted(raw, key=lambda ep: ep.get("ts", ""), reverse=True)[:k]
    else:
        query_tokens = _tokenize(query)
        if not query_tokens:
            ranked = sorted(raw, key=lambda ep: ep.get("ts", ""), reverse=True)[:k]
        else:
            scored = [
                (ep, _score(ep, query_tokens) * _recency_weight(ep.get("ts", "")))
                for ep in raw
            ]
            scored.sort(key=lambda x: (x[1], x[0].get("ts", "")), reverse=True)
            ranked = [ep for ep, score in scored[:k] if score > 0]
            # Fallback: if no keyword hits, return most recent
            if not ranked:
                ranked = sorted(raw, key=lambda ep: ep.get("ts", ""), reverse=True)[:k]

    # Return clean fields only (no internal scoring)
    out = []
    for ep in ranked:
        out.append({
            "episode_id": ep.get("episode_id", ""),
            "ts": ep.get("ts", ""),
            "date": ep.get("date", ""),
            "context": ep.get("context", ""),
            "signals": ep.get("signals", []),
            "outcome": ep.get("outcome", ""),
            "domain": ep.get("domain", ""),
            "tags": ep.get("tags", []),
            "decision_id": ep.get("decision_id", ""),
            "role": ep.get("role", ""),
        })

    # P1 Phase 4 — SHADOW RECALL: run the Iron Memory Graph recall in parallel and
    # log a side-by-side comparison. Does NOT change what the brain receives (out);
    # this is observe-only until a cutover decision. Real queries only, backgrounded.
    if query.strip() != "*":
        _shadow_compare(query, out)

    return {"ok": True, "count": len(out), "episodes": out}


_SHADOW_LOG = os.path.join(DATA_DIR, "shadow_recall.jsonl")


def _shadow_compare(query: str, legacy_out: list) -> None:
    """Background: compare legacy keyword recall vs the 3-pass graph recall.
    Append one comparison row to data/shadow_recall.jsonl. Never raises/blocks."""
    def _run():
        try:
            import iron_mind_memory_graph as GRAPH
            g = GRAPH.recall(query, k=min(max(len(legacy_out), 8), 12))
            rec = {
                "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
                "query": query[:160],
                "legacy_count": len(legacy_out),
                "graph_count": g.get("count", 0),
                "graph_passes": g.get("passes"),
                "legacy_top": [e.get("context", "")[:90] for e in legacy_out[:3]],
                "graph_top": [{"type": n.get("node_type"), "score": n.get("score"),
                               "txt": (n.get("content", "") or "")[:90]}
                              for n in g.get("nodes", [])[:3]],
            }
            with open(_SHADOW_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


# ════════════════════════════════════════════════════════════════
# SEMANTIC RECALL — Step 17.2
# ════════════════════════════════════════════════════════════════

_AB_LOG = os.path.join(DATA_DIR, "recall_ab_log.jsonl")


def _ab_log_write(entry: dict) -> None:
    """Append A/B usage event to recall_ab_log.jsonl (best-effort)."""
    try:
        with open(_AB_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


def recall_episodes_semantic(
    query: str,
    k: int = 12,
    since_days: int = 30,
) -> dict:
    """
    Step 17.2: Semantic recall via Supabase pgvector cosine similarity.

    Uses iron_mind_semantic.semantic_recall() which embeds the query with
    gemini-embedding-2 and runs cosine similarity against the im_memories
    table (populated by hook_episode() at episode write time).

    Unlike recall_episodes() (keyword-only), results here:
      - Include similarity_score (not stripped)
      - Are ranked by cosine similarity DESC, not chronology
      - Can surface semantically related episodes that share no keywords

    IMPORTANT: Returns an error dict (ok=False) — never fake scores — if
    the semantic module or Supabase is unavailable.

    A/B logging: every call appended to data/recall_ab_log.jsonl.
    """
    _ts = datetime.now(PACIFIC).isoformat()
    try:
        import iron_mind_semantic as _SEM
        raw = _SEM.semantic_recall(query=query, k=k)
        if not isinstance(raw, list):
            raise ValueError(f"semantic_recall returned non-list: {type(raw).__name__}")

        # Reformat to match recall_episodes() output structure + add similarity_score
        episodes = []
        for r in raw:
            content = (
                r.get("content") or r.get("context") or r.get("text") or ""
            )[:500]
            ts_val = r.get("created_at") or r.get("ts") or ""
            episodes.append({
                "episode_id": str(r.get("id", "")),
                "ts": ts_val,
                "date": (ts_val or "")[:10],
                "context": content,
                "signals": [],
                "outcome": "",
                "domain": r.get("type", r.get("domain", "")),
                "tags": r.get("tags", []) if isinstance(r.get("tags"), list) else [],
                "decision_id": "",
                "similarity_score": round(float(r.get("similarity", 0.0)), 3),
                "source": "semantic",
            })

        _ab_log_write({"ts": _ts, "fn": "semantic", "query": query[:80],
                       "k": k, "returned": len(episodes)})
        return {"ok": True, "count": len(episodes), "episodes": episodes,
                "source": "semantic"}

    except Exception as e:
        _ab_log_write({"ts": _ts, "fn": "semantic_fail", "query": query[:80],
                       "k": k, "error": str(e)[:120]})
        return {"ok": False, "error": str(e), "source": "semantic_unavailable",
                "episodes": []}


# ════════════════════════════════════════════════════════════════
# STATS — episode_count
# ════════════════════════════════════════════════════════════════

def episode_count() -> dict:
    """
    Return statistics about the episodes log.
    Returns {ok, total, last_30_days, last_7_days, domains, oldest, newest}
    """
    if not os.path.exists(EPISODES_FILE):
        return {"ok": True, "total": 0, "last_30_days": 0, "last_7_days": 0,
                "domains": {}, "oldest": None, "newest": None}

    now_str = datetime.now(PACIFIC).date().isoformat()
    cutoff_30 = (datetime.now(PACIFIC) - timedelta(days=30)).date().isoformat()
    cutoff_7  = (datetime.now(PACIFIC) - timedelta(days=7)).date().isoformat()

    total = 0
    last_30 = 0
    last_7 = 0
    domains: dict = {}
    oldest = None
    newest = None

    try:
        with open(EPISODES_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ep = _normalize_episode(json.loads(line))
                    d = ep.get("date", "")
                    total += 1
                    if not oldest or d < oldest:
                        oldest = d
                    if not newest or d > newest:
                        newest = d
                    if d >= cutoff_30:
                        last_30 += 1
                    if d >= cutoff_7:
                        last_7 += 1
                    dom = ep.get("domain", "") or "untagged"
                    domains[dom] = domains.get(dom, 0) + 1
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        return {"ok": False, "error": str(e)}

    return {
        "ok": True,
        "total": total,
        "last_30_days": last_30,
        "last_7_days": last_7,
        "domains": domains,
        "oldest": oldest,
        "newest": newest,
    }


def get_episode(episode_id: str) -> dict:
    """Fetch a single episode by its ID."""
    if not os.path.exists(EPISODES_FILE):
        return {"ok": False, "error": "No episodes log found."}
    try:
        with open(EPISODES_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ep = _normalize_episode(json.loads(line))
                    if ep.get("episode_id") == episode_id:
                        return {"ok": True, "episode": ep}
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": f"Episode {episode_id!r} not found."}


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

EPISODES_TOOL_IMPLS = {
    "log_episode":              log_episode,
    "recall_episodes":          recall_episodes,
    "recall_episodes_semantic": recall_episodes_semantic,
    "episode_count":            episode_count,
    "get_episode":              get_episode,
}

EPISODES_TOOL_SCHEMAS = [
    {
        "name": "log_episode",
        "description": (
            "Persist a behavioral episode to the episodes log. Call this whenever "
            "a significant decision, pattern, or outcome is observed that should "
            "inform Alex's living profile or calibration. Each episode is a "
            "1-4 sentence snapshot of what happened + observed signals. "
            "Episodes feed the daily living profile rebuild (23:00 PT)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "context": {
                    "type": "string",
                    "description": "What happened — 1-4 sentences. Be specific. Vague episodes are useless."
                },
                "decision_id": {
                    "type": "string",
                    "description": "ID of a logged decision this episode corresponds to, if any."
                },
                "signals": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Observed behavioral signals, e.g. ['stress: urgent tone', 'pattern: late-night sprint']."
                },
                "outcome": {
                    "type": "string",
                    "description": "What happened afterward, if known at log time."
                },
                "domain": {
                    "type": "string",
                    "description": "Calibration domain this informs: estimate_close_rate | trading_thesis_30d | business | health | ops | engineering | etc."
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Free-form labels for filtering, e.g. ['decision', 'trading', 'health']."
                },
            },
            "required": ["context"],
        },
    },
    {
        "name": "recall_episodes",
        "description": (
            "Retrieve the most relevant behavioral episodes for a query. "
            "Used by living_profile rebuild, calibration grading, and decision review. "
            "Returns episodes ranked by keyword relevance within the time window."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language query or '*' for all recent. Examples: 'Alex stress urgency pattern', 'trading thesis decision', 'metabolic sprint'."
                },
                "k": {
                    "type": "integer",
                    "description": "Max episodes to return (default 20, max 100)."
                },
                "since_days": {
                    "type": "integer",
                    "description": "Only episodes from the last N days (default 90)."
                },
                "scope": {
                    "type": "string",
                    "description": "Optional filter: 'decisions' | 'trading' | 'health' | 'ops' | 'engineering'. Empty = no filter."
                },
            },
            "required": [],
        },
    },
    {
        "name": "episode_count",
        "description": "Return statistics about the episodes log: total, last 30 days, last 7 days, domain breakdown, date range. Fast — no ranking.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_episode",
        "description": "Fetch a single episode by its ID (episode_id from log_episode or recall_episodes).",
        "parameters": {
            "type": "object",
            "properties": {
                "episode_id": {"type": "string", "description": "The episode_id to retrieve."}
            },
            "required": ["episode_id"],
        },
    },
]


# ════════════════════════════════════════════════════════════════
# T25: Boot-time episode pruning — keeps BM25 fast
# ════════════════════════════════════════════════════════════════

def _episode_date(line: str) -> str:
    """Extract date string from an episode JSON line. Returns '' on error."""
    try:
        ep = json.loads(line)
        d = ep.get("date", "") or ""
        if not d:
            # Fall back to ts prefix if date field missing
            ts = ep.get("ts", "") or ""
            d = ts[:10]
        return d
    except Exception:
        return ""


def prune_episodes(max_days: int = 365, max_count: int = 4000) -> dict:
    """[T25] Boot-time episode pruning.
    Keep entries from the last max_days days, capped at max_count total.
    Episodes.jsonl grows unbounded (21MB at time of writing) and BM25
    recall reads the ENTIRE file every agent turn — this is a hot path.
    Pruning at boot keeps the file small and recall fast.
    Atomic: writes to .prune_tmp then os.replace. Safe on crash.

    WINDOW ALIGNMENT (2026-07-02): max_days MUST be >= the widest recall window or
    recall silently returns nothing for the pruned-away range. recall_episodes accepts
    since_days up to 365 (default 90); pruning at 14/30 days was quietly gutting every
    recall that reached past two weeks — the memory looked empty when it was just deleted.
    The size/hot-path bound is max_count (the age window only sets an outer TTL now).
    """
    if not os.path.exists(EPISODES_FILE):
        return {"ok": True, "pruned": 0, "kept": 0, "note": "no file"}
    try:
        cutoff = (datetime.now(PACIFIC) - timedelta(days=max_days)).date().isoformat()
        all_lines = []
        with open(EPISODES_FILE, "r", encoding="utf-8", errors="replace") as _f25:
            for _l25 in _f25:
                _l25 = _l25.strip()
                if _l25:
                    all_lines.append(_l25)
        before = len(all_lines)
        # Keep only entries within the rolling window
        kept = [_l for _l in all_lines if _episode_date(_l) >= cutoff]
        # Hard cap: take the most recent max_count (file is append-only => last N = newest)
        if len(kept) > max_count:
            kept = kept[-max_count:]
        pruned_count = before - len(kept)
        if pruned_count > 0:
            _tmp25 = EPISODES_FILE + ".prune_tmp"
            with open(_tmp25, "w", encoding="utf-8") as _wf25:
                _wf25.write("\n".join(kept))
                if kept:
                    _wf25.write("\n")
            import os as _os25
            _os25.replace(_tmp25, EPISODES_FILE)
        _LOG(f"[EPISODES/T25] prune: {before} -> {len(kept)} entries "
             f"(removed {pruned_count}, cutoff={cutoff}, cap={max_count})")
        return {"ok": True, "pruned": pruned_count, "kept": len(kept), "before": before,
                "cutoff": cutoff}
    except Exception as _pe25:
        _LOG(f"[EPISODES/T25] prune error (non-fatal): {_pe25}")
        return {"ok": False, "error": str(_pe25)}


if __name__ == "__main__":
    # Quick smoke test
    r = log_episode(
        context="Alex reviewed the ops_build_invoice failure and asked for a surgical fix without hand-holding. Tone was clipped and direct.",
        signals=["pattern: direct-answer-protocol", "stress: tool failure"],
        domain="engineering",
        tags=["ops", "decision"],
    )
    print("log:", r)
    r2 = recall_episodes(query="invoice tool failure", k=5, since_days=30)
    print("recall:", r2["count"], "episodes")
    r3 = episode_count()
    print("count:", r3)
