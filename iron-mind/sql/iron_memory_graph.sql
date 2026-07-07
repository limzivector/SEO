-- ════════════════════════════════════════════════════════════════════════════
-- IRON MEMORY GRAPH — P1 schema migration (2026-06-24)
-- Unified bi-temporal node/edge graph over the existing Supabase (pgvector).
-- ADDITIVE: creates new tables/functions only; im_semantic_memory is untouched
-- (it becomes one BACKFILL SOURCE, not a casualty). Idempotent — safe to re-run.
-- Run once: Supabase dashboard → SQL Editor → Run.
--
-- Canonical embedding: gemini-embedding-2 @ 1536 (Matryoshka) — the ONE dimension.
-- Bi-temporal: created_at = TRANSACTION time (when we learned it);
--              valid_from / valid_to = VALID time (when it's true in the world).
--              "current" = valid_to IS NULL. Supersede by setting valid_to = now(),
--              never DELETE → full time-travel ("what did we believe on date X").
-- ════════════════════════════════════════════════════════════════════════════

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;   -- trigram keyword fallback

-- ── NODES ────────────────────────────────────────────────────────────────────
-- One row per memory atom: ticker, thesis, decision, episode, fact, blindspot,
-- grade, preference, dealer, job, etc. entity_key is the canonical handle for the
-- entity pass (e.g. 'NVDA', 'decision:abc', 'blindspot:shared_failure_switch').
CREATE TABLE IF NOT EXISTS im_mem_nodes (
    id            UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    node_type     TEXT NOT NULL,                       -- ticker|thesis|decision|episode|fact|blindspot|grade|preference|dealer|job|...
    entity_key    TEXT,                                -- canonical key for the entity pass (UPPER ticker, 'decision:<id>', ...)
    content       TEXT NOT NULL,
    content_hash  TEXT,                                -- dedup within (node_type, content)
    embedding     vector(1536),                        -- gemini-embedding-2 @ 1536 (canonical)
    importance    REAL DEFAULT 0.5,                    -- 0..1, drives multi-factor re-rank
    tags          TEXT[] DEFAULT '{}',
    metadata      JSONB DEFAULT '{}',
    source        TEXT DEFAULT '',                     -- origin store: episodes|semantic|facts|decisions|thesis|blindspots|grades
    -- bi-temporal
    created_at    TIMESTAMPTZ DEFAULT NOW(),           -- transaction time (ingested)
    valid_from    TIMESTAMPTZ DEFAULT NOW(),           -- valid time start
    valid_to      TIMESTAMPTZ,                         -- valid time end (NULL = currently valid)
    -- access stats (for decay / multi-factor rank)
    last_accessed TIMESTAMPTZ,
    access_count  INT DEFAULT 0,
    UNIQUE (node_type, content_hash)
);

CREATE INDEX IF NOT EXISTS im_mem_nodes_vec_idx
    ON im_mem_nodes USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64);
CREATE INDEX IF NOT EXISTS im_mem_nodes_entity_idx ON im_mem_nodes (node_type, entity_key);
CREATE INDEX IF NOT EXISTS im_mem_nodes_valid_idx  ON im_mem_nodes (valid_to, valid_from);
CREATE INDEX IF NOT EXISTS im_mem_nodes_tags_idx   ON im_mem_nodes USING gin (tags);
CREATE INDEX IF NOT EXISTS im_mem_nodes_meta_idx   ON im_mem_nodes USING gin (metadata);
-- keyword pass: full-text on content + trigram on entity_key
CREATE INDEX IF NOT EXISTS im_mem_nodes_fts_idx    ON im_mem_nodes USING gin (to_tsvector('english', content));
CREATE INDEX IF NOT EXISTS im_mem_nodes_key_trgm   ON im_mem_nodes USING gin (entity_key gin_trgm_ops);

-- ── EDGES ────────────────────────────────────────────────────────────────────
-- Typed, weighted, bi-temporal relationships: grades, reconciles, supersedes,
-- caused_by, mentions, owns, traded, panic_on, dealer_job, etc.
CREATE TABLE IF NOT EXISTS im_mem_edges (
    id          UUID DEFAULT gen_random_uuid() PRIMARY KEY,
    src_id      UUID NOT NULL REFERENCES im_mem_nodes(id) ON DELETE CASCADE,
    dst_id      UUID NOT NULL REFERENCES im_mem_nodes(id) ON DELETE CASCADE,
    rel_type    TEXT NOT NULL,
    weight      REAL DEFAULT 1.0,
    metadata    JSONB DEFAULT '{}',
    created_at  TIMESTAMPTZ DEFAULT NOW(),
    valid_from  TIMESTAMPTZ DEFAULT NOW(),
    valid_to    TIMESTAMPTZ,
    UNIQUE (src_id, dst_id, rel_type, valid_from)
);
CREATE INDEX IF NOT EXISTS im_mem_edges_src_idx ON im_mem_edges (src_id, rel_type, valid_to);
CREATE INDEX IF NOT EXISTS im_mem_edges_dst_idx ON im_mem_edges (dst_id, rel_type, valid_to);

-- ── PASS 1 · SEMANTIC (bi-temporal, time-travel via as_of) ───────────────────
CREATE OR REPLACE FUNCTION mem_match_nodes(
    query_embedding vector(1536),
    match_count     int  DEFAULT 12,
    match_threshold float DEFAULT 0.30,
    type_filter     text DEFAULT NULL,
    as_of           timestamptz DEFAULT NOW()
)
RETURNS TABLE (id UUID, node_type TEXT, entity_key TEXT, content TEXT,
               importance REAL, created_at TIMESTAMPTZ, valid_from TIMESTAMPTZ,
               metadata JSONB, similarity FLOAT)
LANGUAGE sql STABLE AS $$
    SELECT n.id, n.node_type, n.entity_key, n.content, n.importance,
           n.created_at, n.valid_from, n.metadata,
           1 - (n.embedding <=> query_embedding) AS similarity
    FROM im_mem_nodes n
    WHERE n.embedding IS NOT NULL
      AND (type_filter IS NULL OR n.node_type = type_filter)
      AND n.valid_from <= as_of AND (n.valid_to IS NULL OR n.valid_to > as_of)
      AND 1 - (n.embedding <=> query_embedding) > match_threshold
    ORDER BY n.embedding <=> query_embedding
    LIMIT match_count;
$$;

-- ── PASS 2 · KEYWORD (full-text + trigram, bi-temporal) ──────────────────────
CREATE OR REPLACE FUNCTION mem_kw_nodes(
    q           text,
    match_count int DEFAULT 12,
    as_of       timestamptz DEFAULT NOW()
)
RETURNS TABLE (id UUID, node_type TEXT, entity_key TEXT, content TEXT,
               importance REAL, created_at TIMESTAMPTZ, rank FLOAT)
LANGUAGE sql STABLE AS $$
    SELECT n.id, n.node_type, n.entity_key, n.content, n.importance, n.created_at,
           ts_rank(to_tsvector('english', n.content), plainto_tsquery('english', q)) AS rank
    FROM im_mem_nodes n
    WHERE n.valid_from <= as_of AND (n.valid_to IS NULL OR n.valid_to > as_of)
      AND to_tsvector('english', n.content) @@ plainto_tsquery('english', q)
    ORDER BY rank DESC
    LIMIT match_count;
$$;

-- ── PASS 3 · ENTITY anchor + 1-hop expand (the "connect the dots" pass) ──────
-- Given canonical entity keys (e.g. ARRAY['NVDA','TSM']), return the anchor nodes
-- AND their 1-hop neighbours (theses/decisions/grades/blindspots that touch them),
-- all bi-temporally valid as_of.
CREATE OR REPLACE FUNCTION mem_entity_expand(
    keys        text[],
    match_count int DEFAULT 24,
    as_of       timestamptz DEFAULT NOW()
)
RETURNS TABLE (id UUID, node_type TEXT, entity_key TEXT, content TEXT,
               importance REAL, created_at TIMESTAMPTZ, hop INT, rel_type TEXT)
LANGUAGE sql STABLE AS $$
    WITH anchors AS (
        SELECT n.* FROM im_mem_nodes n
        WHERE upper(n.entity_key) = ANY (SELECT upper(k) FROM unnest(keys) k)
          AND n.valid_from <= as_of AND (n.valid_to IS NULL OR n.valid_to > as_of)
    )
    SELECT a.id, a.node_type, a.entity_key, a.content, a.importance, a.created_at,
           0 AS hop, NULL::text AS rel_type
    FROM anchors a
    UNION
    SELECT nb.id, nb.node_type, nb.entity_key, nb.content, nb.importance, nb.created_at,
           1 AS hop, e.rel_type
    FROM anchors a
    JOIN im_mem_edges e ON (e.src_id = a.id OR e.dst_id = a.id)
                       AND e.valid_from <= as_of AND (e.valid_to IS NULL OR e.valid_to > as_of)
    JOIN im_mem_nodes nb ON nb.id = CASE WHEN e.src_id = a.id THEN e.dst_id ELSE e.src_id END
                        AND nb.valid_from <= as_of AND (nb.valid_to IS NULL OR nb.valid_to > as_of)
    LIMIT match_count;
$$;
