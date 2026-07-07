"""
Iron Mind — Semantic Memory Layer
==================================
Phase 16: Vector-powered memory that finds meaning, not just keywords.

Architecture:
  - Embeddings: Google gemini-embedding-2 (1536 dims, Matryoshka truncation)
  - Storage:    Supabase pgvector (im_semantic_memory table)
  - Retrieval:  Cosine similarity via HNSW index

Why this beats keyword recall:
  "I'm anxious about the NVDA position" ←→ "worried about portfolio exposure"
  "Vertex deal fell through"            ←→ "lost a CFS account"
  "struggled to sleep, deadline stress" ←→ "fatigue pattern before big jobs"

Keyword match misses all of these. Semantic search catches them.

Public tools (Gemini-callable):
    semantic_recall(query, k, memory_type)    — retrieve top-k relevant memories
    semantic_remember(content, memory_type,   — store a new memory with embedding
                      importance, tags, source)

Auto-wiring:
    - log_episode() auto-stores to semantic layer in background (no slowdown)
    - add_memory() auto-stores to semantic layer in background
    - Conversation preload switched to semantic_recall at boot

Graceful degradation:
    - If Supabase unreachable: returns empty results, never crashes Iron Mind
    - If table not yet created: same — empty results, logs once
    - Embedding API failure: falls back to empty (keyword recall still works)

Setup (one-time, ~30 seconds):
    Run SETUP_SQL (below) in Supabase dashboard → SQL editor → Run
    Iron Mind activates semantic memory automatically on next boot.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import urllib.request
import urllib.error
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

PACIFIC   = ZoneInfo("America/Los_Angeles")
BASE_DIR  = os.path.dirname(os.path.abspath(__file__))
DATA_DIR  = os.path.join(BASE_DIR, "data")

# ── Supabase ──────────────────────────────────────────────────────────────────
_SUPA_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
_SUPA_BASE = f"https://{_SUPA_HOST}/rest/v1"
_TABLE     = "im_semantic_memory"

# ── Gemini embedding ──────────────────────────────────────────────────────────
_EMBED_MODEL      = "gemini-embedding-2"
_EMBED_DIMS       = 1536   # Matryoshka truncation of 3072 native dims
_EMBED_RATE_LIMIT = 0.12   # seconds between calls (~8/sec, well under quota)

# ── Module state ──────────────────────────────────────────────────────────────
_log          = print
_lock         = threading.Lock()
_table_exists: Optional[bool] = None   # None = unchecked, True/False = known
_last_embed   = 0.0                    # rate-limiter timestamp
_backfill_done = False

# ── SQL to run ONCE in Supabase dashboard ─────────────────────────────────────
SETUP_SQL = """
-- Run this once in Supabase → SQL Editor → Run
-- Iron Mind semantic memory activates automatically afterward.

-- 1. Enable pgvector extension
CREATE EXTENSION IF NOT EXISTS vector;

-- 2. Create semantic memory table
CREATE TABLE IF NOT EXISTS im_semantic_memory (
    id            UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    content       TEXT NOT NULL,
    content_hash  TEXT UNIQUE,          -- prevents duplicate storage
    embedding     vector(1536),
    memory_type   TEXT DEFAULT 'general',
    source        TEXT DEFAULT '',
    importance    FLOAT DEFAULT 0.5,
    created_at    TIMESTAMPTZ DEFAULT NOW(),
    last_accessed TIMESTAMPTZ,
    access_count  INT DEFAULT 0,
    tags          TEXT[] DEFAULT '{}',
    metadata      JSONB DEFAULT '{}'
);

-- 3. HNSW index — best accuracy/speed for similarity search
--    m=16, ef_construction=64 is the standard production config
CREATE INDEX IF NOT EXISTS im_semantic_memory_embedding_idx
ON im_semantic_memory USING hnsw (embedding vector_cosine_ops)
WITH (m = 16, ef_construction = 64);

-- 4. Type + recency index for filtered queries
CREATE INDEX IF NOT EXISTS im_semantic_memory_type_idx
ON im_semantic_memory (memory_type, created_at DESC);

-- 5. Hash index for duplicate prevention
CREATE INDEX IF NOT EXISTS im_semantic_memory_hash_idx
ON im_semantic_memory (content_hash);

-- 6. Similarity search function — called by Iron Mind
CREATE OR REPLACE FUNCTION match_memories(
    query_embedding   vector(1536),
    match_count       int DEFAULT 10,
    match_threshold   float DEFAULT 0.3,
    type_filter       text DEFAULT NULL
)
RETURNS TABLE (
    id            UUID,
    content       TEXT,
    memory_type   TEXT,
    importance    FLOAT,
    created_at    TIMESTAMPTZ,
    tags          TEXT[],
    metadata      JSONB,
    similarity    FLOAT
)
LANGUAGE plpgsql
AS $$
BEGIN
    RETURN QUERY
    SELECT
        m.id,
        m.content,
        m.memory_type,
        m.importance,
        m.created_at,
        m.tags,
        m.metadata,
        1 - (m.embedding <=> query_embedding) AS similarity
    FROM im_semantic_memory m
    WHERE
        (type_filter IS NULL OR m.memory_type = type_filter)
        AND 1 - (m.embedding <=> query_embedding) > match_threshold
    ORDER BY m.embedding <=> query_embedding
    LIMIT match_count;
END;
$$;
"""


def configure(log_fn=None):
    global _log
    if log_fn:
        _log = log_fn


# ── Credentials ───────────────────────────────────────────────────────────────

def _get_supa_key() -> str:
    return os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()

def _get_gemini_key() -> str:
    """Cycle through GEMINI_KEY_1..5, fall back to GEMINI_KEY."""
    for k in ["GEMINI_KEY", "GEMINI_KEY_2", "GEMINI_KEY_3"]:
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return ""

def _supa_headers() -> dict:
    key = _get_supa_key()
    return {
        "apikey":        key,
        "Authorization": f"Bearer {key}",
        "Content-Type":  "application/json",
        "Accept":        "application/json",
        "Prefer":        "return=minimal",
    }


# ── Table existence check (cached) ────────────────────────────────────────────

def _table_ready() -> bool:
    """Check once if the table exists. Cache result to avoid repeated probes."""
    global _table_exists
    if _table_exists is True:
        return True
    if _table_exists is False:
        return False   # already confirmed missing

    key = _get_supa_key()
    if not key:
        _table_exists = False
        return False

    url = f"{_SUPA_BASE}/{_TABLE}?limit=1&select=id"
    req = urllib.request.Request(url, headers=_supa_headers())
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            r.read()
            _table_exists = True
            _log("[SEMANTIC] Table im_semantic_memory: READY")
            return True
    except urllib.error.HTTPError as e:
        if e.code == 404 or e.code == 400:
            _table_exists = False
            _log("[SEMANTIC] Table im_semantic_memory not found — run SETUP_SQL in Supabase dashboard to activate semantic memory")
        else:
            _log(f"[SEMANTIC] Table probe HTTP {e.code} — will retry next call")
            # Don't cache — retry next time
    except Exception as e:
        _log(f"[SEMANTIC] Table probe error: {e}")
    return False


# ── Embedding ─────────────────────────────────────────────────────────────────

def _embed(text: str, task: str = "RETRIEVAL_DOCUMENT") -> Optional[list]:
    """LOCAL embedder (relit 2026-07-04): $0 offline fastembed (bge-small), L2-normalized
    and zero-padded to 1536-d to drop into the existing pgvector schema unchanged. Replaces
    the dead Gemini embedder (ripped 6/25). Fail-safe: None keeps the prior graceful
    degradation (keyword+entity recall still run). `task` is accepted for call-site
    compatibility but unused — the model is symmetric for our recall use."""
    try:
        import iron_mind_embed as _E
        return _E.embed(text)
    except Exception:
        return None


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()[:16]


# ── Core write ────────────────────────────────────────────────────────────────

def _store(
    content:     str,
    memory_type: str   = "general",
    source:      str   = "",
    importance:  float = 0.5,
    tags:        list  = None,
    metadata:    dict  = None,
) -> dict:
    """
    Internal: embed content and upsert into Supabase.
    Uses content_hash for deduplication — same text → update importance, not duplicate.
    """
    if not _table_ready():
        return {"ok": False, "reason": "table_not_ready"}

    embedding = _embed(content, task="RETRIEVAL_DOCUMENT")
    if embedding is None:
        return {"ok": False, "reason": "embed_failed"}

    row = {
        "content":       content[:4000],
        "content_hash":  _content_hash(content),
        "embedding":     embedding,
        "memory_type":   memory_type,
        "source":        source[:200],
        "importance":    float(max(0.0, min(1.0, importance))),
        "tags":          tags or [],
        "metadata":      metadata or {},
    }

    # Upsert on content_hash — prevents duplicates, updates importance if stored again.
    # on_conflict MUST be a URL query param, NOT a header — Supabase REST ignores it as a header
    # and silently falls back to INSERT, causing 409 conflict on the unique constraint.
    url = f"{_SUPA_BASE}/{_TABLE}?on_conflict=content_hash"
    headers = dict(_supa_headers())
    headers["Prefer"] = "resolution=merge-duplicates,return=representation"

    body = json.dumps(row, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            result = json.loads(r.read())
            rec_id = result[0].get("id") if result else None
            return {"ok": True, "id": rec_id}
    except Exception as e:
        _log(f"[SEMANTIC] Store failed: {e}")
        return {"ok": False, "reason": str(e)}


def _store_bg(content, memory_type, source, importance, tags, metadata):
    """Fire-and-forget: store in background thread, no slowdown to caller."""
    try:
        _store(content, memory_type, source, importance, tags, metadata)
    except Exception as e:
        _log(f"[SEMANTIC] Background store error: {e}")


# ── Public API ────────────────────────────────────────────────────────────────

def semantic_remember(
    content:     str,
    memory_type: str   = "general",
    importance:  float = 0.5,
    tags:        list  = None,
    source:      str   = "",
) -> dict:
    """
    Store a memory with semantic embedding for future recall.

    memory_type options:
        episode    — things that happened (decisions, events, outcomes)
        fact       — verified facts about Alex's life, preferences, state
        insight    — learned patterns and lessons
        crm        — deal patterns, client behaviors, win/loss lessons
        wealth     — trading lessons, portfolio observations, thesis validation
        health     — body patterns, sleep, energy, training observations

    importance: 0.0–1.0 (default 0.5). Use 0.8+ for critical lessons.

    Examples:
        semantic_remember("Alex is anxious when NVDA drops >3% intraday",
                          memory_type="wealth", importance=0.7)
        semantic_remember("Vertex deals close faster when we follow up within 24h",
                          memory_type="crm", importance=0.8)
    """
    if not content or not content.strip():
        return {"ok": False, "error": "empty content"}

    # 2026-06-25: Gemini-free — write straight into the Iron Memory Graph.
    try:
        import iron_mind_memory_graph as GRAPH
        keys = GRAPH.extract_entities(content)
        GRAPH._bg_write(memory_type or "insight", content,
                        entity_key=(keys[0] if keys else None),
                        importance=importance, tags=(tags or []),
                        source="semantic_remember")
    except Exception as e:
        _log(f"[SEMANTIC] graph write failed: {e}")
        return {"ok": False, "error": str(e)}
    return {"ok": True, "queued": True, "note": "Stored to the Iron Memory Graph."}


def semantic_recall(
    query:       str,
    k:           int  = 8,
    memory_type: str  = "",
    threshold:   float = 0.3,
) -> dict:
    """
    Retrieve the k most semantically relevant memories for a query.

    This is NOT keyword search — it finds conceptually similar memories
    even when no exact words match. Use for:
      - Cross-domain pattern recall  ("what have I learned about dealing with stress?")
      - Historical context           ("what happened last time with Vertex?")
      - Pre-call briefing enrichment ("what do I know about this client?")
      - Thesis validation            ("past observations on NVDA volatility")

    Args:
        query:       Natural-language description of what you're looking for
        k:           Number of memories to return (default 8, max 30)
        memory_type: Optional filter: episode|fact|insight|crm|wealth|health
        threshold:   Minimum similarity 0–1 (default 0.3, raise for stricter)

    Returns:
        {ok, count, memories: [{content, memory_type, importance, created_at,
                                tags, similarity}]}
    """
    # 2026-06-25: Gemini-free. Delegates to the Iron Memory Graph's fused recall
    # (keyword + entity passes; semantic vector pass is dark with no embedder).
    # Output shape preserved so every existing caller keeps working unchanged.
    k = min(max(1, k), 30)
    try:
        import iron_mind_memory_graph as GRAPH
        g = GRAPH.recall(query, k=k, type_filter=(memory_type or None))
    except Exception as e:
        _log(f"[SEMANTIC] graph recall failed: {e}")
        return {"ok": False, "count": 0, "memories": [], "note": f"Recall error: {e}"}
    memories = [{
        "content":     n.get("content", ""),
        "memory_type": n.get("node_type", ""),
        "importance":  round(float(n.get("importance") or 0.5), 2),
        "created_at":  n.get("created_at", ""),
        "tags":        [],
        "similarity":  round(float(n.get("score") or 0.0), 3),
    } for n in g.get("nodes", [])]
    out = {"ok": True, "count": len(memories), "memories": memories}
    # SURFACE recall degradation (2026-07-02): the graph returns per-dimension `passes`; when
    # the semantic vector pass contributes 0 (embedder dark), recall is keyword+entity only —
    # tell the caller instead of silently returning a result that looks complete.
    if (g.get("passes") or {}).get("semantic", 0) == 0:
        out["degraded"] = True
        out["note"] = ("recall is 2-pass (keyword + entity) — the semantic vector pass is dark "
                       "(no embedder); paraphrased matches may be under-recalled.")
    return out


def _update_access(ids: list):
    """Background: bump access_count + last_accessed for retrieved memories."""
    if not ids or not _table_ready():
        return
    key = _get_supa_key()
    now = datetime.now(PACIFIC).isoformat()
    for rec_id in ids:
        try:
            url = f"{_SUPA_BASE}/{_TABLE}?id=eq.{rec_id}"
            # Increment via RPC would be ideal; for now update last_accessed only
            body = json.dumps({"last_accessed": now}).encode()
            headers = dict(_supa_headers())
            headers["Prefer"] = "return=minimal"
            req = urllib.request.Request(url, data=body, headers=headers, method="PATCH")
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read()
        except Exception:
            pass


# ── Auto-hooks (called by iron_mind_episodes and iron_mind_tools) ─────────────

def hook_episode(episode: dict):
    """No-op (2026-06-25): episode→graph dual-write now happens in
    iron_mind_episodes.log_episode via GRAPH.mirror_episode. Kept as a stable
    symbol so existing callers don't break. (Was the Gemini auto-embed hook.)"""
    return




# ── Backfill existing episodes on first boot ──────────────────────────────────

def backfill_episodes(episodes_file: str, max_episodes: int = 500):
    """No-op (2026-06-25): the Iron Memory Graph backfill (iron_mind_mem_migrate.py)
    already imported episodes; ongoing episodes dual-write via mirror_episode. Kept
    as a stable symbol. (Was the Gemini one-time embed backfill.)"""
    return


# ── Tool surface (Gemini-callable) ────────────────────────────────────────────

def _tool_semantic_recall(**kw) -> dict:
    return semantic_recall(
        query       = str(kw.get("query", "")),
        k           = int(kw.get("k", 8)),
        memory_type = str(kw.get("memory_type", "")),
        threshold   = float(kw.get("threshold", 0.3)),
    )

def _tool_semantic_remember(**kw) -> dict:
    return semantic_remember(
        content     = str(kw.get("content", "")),
        memory_type = str(kw.get("memory_type", "general")),
        importance  = float(kw.get("importance", 0.5)),
        tags        = kw.get("tags", []),
        source      = str(kw.get("source", "")),
    )


SEMANTIC_TOOL_IMPLS = {
    "semantic_recall":   _tool_semantic_recall,
    "semantic_remember": _tool_semantic_remember,
}

SEMANTIC_TOOL_SCHEMAS = [
    {
        "name": "semantic_recall",
        "description": (
            "Search Iron Mind's semantic memory using meaning, not keywords. "
            "Finds conceptually similar memories even when exact words don't match. "
            "Superior to recall_episodes for: cross-domain patterns, historical context, "
            "pre-call enrichment, thesis validation, and 'what have I learned about X?' queries. "
            "Use recall_episodes when you need exact date/time filtering. "
            "Use semantic_recall when you need meaning-based retrieval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language description of what you're looking for. Be specific and descriptive.",
                },
                "k": {
                    "type": "integer",
                    "description": "Number of memories to return (default 8, max 30).",
                },
                "memory_type": {
                    "type": "string",
                    "description": (
                        "Optional filter by memory category. Valid values: episode, fact, insight, "
                        "crm, wealth, health, general. Omit entirely to search all types."
                    ),
                },
                "threshold": {
                    "type": "number",
                    "description": "Minimum similarity 0.0–1.0 (default 0.3). Raise to 0.5+ for stricter matching.",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "semantic_remember",
        "description": (
            "Store a memory with semantic embedding for future recall. "
            "Use when Alex shares a lesson, pattern, preference, or insight worth remembering. "
            "Examples: deal patterns learned, portfolio observations, behavioral insights. "
            "Stored memories surface automatically in future semantic_recall() calls. "
            "Iron Mind episodes and facts are auto-stored — this is for explicit, "
            "high-value insights that deserve their own memory entry."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The memory to store. Write it as a complete, self-contained sentence. Be specific.",
                },
                "memory_type": {
                    "type": "string",
                    "enum": ["episode", "fact", "insight", "crm", "wealth", "health", "general"],
                    "description": "Category: episode=what happened, fact=verified truth, insight=learned pattern, crm/wealth/health=domain-specific.",
                },
                "importance": {
                    "type": "number",
                    "description": "0.0–1.0. Default 0.5. Use 0.8+ for critical lessons that must surface reliably.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional labels (e.g. ['nvda', 'volatility', 'lesson'])",
                },
            },
            "required": ["content", "memory_type"],
        },
    },
]
