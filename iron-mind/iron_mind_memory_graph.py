"""
Iron Mind — Iron Memory Graph (P1)
==================================
A unified, bi-temporal node/edge memory over Supabase pgvector. Collapses the
old flat stores (episodes / semantic / facts / decisions / theses / blindspots /
grades) into ONE graph with a single canonical embedding (gemini-embedding-2 @
1536), and retrieves with a 3-pass fused recall (semantic + keyword + entity)
re-ranked by a multi-factor scorer.

Schema lives in sql/iron_memory_graph.sql (already applied). This module is the
write/read layer. It is ADDITIVE and SHADOW-SAFE — importing or calling it never
touches the existing live recall path; wiring happens in later phases.

Design notes
------------
- Bi-temporal: created_at = when we learned it; valid_from/valid_to = when it is
  true in the world. supersede() sets valid_to (never DELETE) → time-travel.
- Dedup: UNIQUE(node_type, content_hash); writes upsert (merge-duplicates).
- Graceful degradation: any Supabase/embedding failure returns empty/ok=False —
  this module NEVER raises into the live brain.

Pure, unit-tested helpers (no I/O): extract_entities, rrf_fuse, recency_decay,
multi_factor_rerank. The I/O surface (write_node/link/supersede/recall) wraps them.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

# 2026-06-25: Gemini ripped out (Alex's call). No embedder is wired — the graph
# runs on its TWO live passes: keyword (Postgres full-text) + entity (graph
# traversal). The semantic vector pass is RELIT (2026-07-04) on a $0 LOCAL embedder
# (iron_mind_embed: fastembed bge-small, padded to 1536-d) — no metered API. Any
# custom embedder can still be plugged by reassigning _EMBED_FN; reembed_pending()
# fills existing NULL-vector nodes with NO rebuild.
def _local_embed_fn(text: str, task: str = "RETRIEVAL_DOCUMENT"):
    """Default embedder: the $0 local model. Returns None if it's unavailable, so the
    graph degrades to keyword+entity exactly as in the Gemini-dark state (fail-safe)."""
    try:
        import iron_mind_embed as _E
        return _E.embed(text)
    except Exception:
        return None

_EMBED_FN = _local_embed_fn   # default to the $0 local embedder (was None = dark)


def _content_hash(text: str) -> str:
    """sha256[:16] of the trimmed text — dedup key (self-contained, no deps)."""
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()[:16]

PACIFIC   = ZoneInfo("America/Los_Angeles")
_SUPA_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
_SUPA_BASE = f"https://{_SUPA_HOST}/rest/v1"
_NODES = "im_mem_nodes"
_EDGES = "im_mem_edges"

_log = print
_embed_warned = False        # log the "no embedder" condition once, not per write
_embed_fail_streak = 0       # consecutive embed failures this process
_EMBED_DEAD_AFTER = 3        # stop hammering a dead endpoint after N straight fails


def configure(log_fn=None):
    global _log
    if log_fn:
        _log = log_fn


def _maybe_embed(text: str, task: str = "RETRIEVAL_DOCUMENT"):
    """Embed via the pluggable _EMBED_FN, with a circuit-breaker so a dead provider
    can't fire hundreds of doomed calls. Returns None when no embedder is wired
    (the current Gemini-free state) — callers degrade to keyword+entity recall."""
    global _embed_fail_streak
    if _EMBED_FN is None or _embed_fail_streak >= _EMBED_DEAD_AFTER:
        return None
    try:
        v = _EMBED_FN(text, task)
    except Exception:
        v = None
    if v is None:
        _embed_fail_streak += 1
    else:
        _embed_fail_streak = 0
    return v


# ── REST plumbing (urllib, mirrors iron_mind_semantic style) ──────────────────

def _key() -> str:
    return os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()


def _headers(prefer: str = "return=representation") -> dict:
    k = _key()
    return {
        "apikey": k,
        "Authorization": f"Bearer {k}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Prefer": prefer,
    }


def _http(method: str, url: str, body: dict | list | None, headers: dict, timeout=20):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        txt = r.read().decode()
        return json.loads(txt) if txt.strip() else None


def _rpc(fn: str, payload: dict, timeout=20) -> list:
    """Call a Postgres RPC. Returns a list of rows ([] on any failure)."""
    if not _key():
        return []
    try:
        out = _http("POST", f"{_SUPA_BASE}/rpc/{fn}", payload,
                    {**_headers("return=representation")}, timeout=timeout)
        return out or []
    except Exception as e:
        _log(f"[MEMGRAPH] rpc {fn} failed: {e}")
        return []


# ── Bi-temporal write surface ─────────────────────────────────────────────────

def write_node(node_type: str, content: str, *, entity_key: str | None = None,
               importance: float = 0.5, tags: list | None = None,
               metadata: dict | None = None, source: str = "",
               valid_from: str | None = None, created_at: str | None = None,
               embed: bool = True, precomputed_vec: list | None = None) -> dict:
    """Embed + upsert a node (dedup on node_type+content_hash). Returns {ok, id}.

    valid_from / created_at accept ISO strings (used by the backfill to preserve
    the original event time); default to NOW() server-side when omitted.
    precomputed_vec: supply an existing 1536-d vector (e.g. copying the semantic
    store) to skip embedding entirely."""
    global _embed_warned
    content = (content or "").strip()
    if not content or not node_type:
        return {"ok": False, "reason": "empty content/type"}
    # Embedder-agnostic: attempt to embed, but NEVER fail the write if the
    # embedder is down. The node is still fully useful via the keyword (full-text)
    # and entity (graph) passes; the vector backfills later via reembed_pending().
    if precomputed_vec is not None:
        vec = precomputed_vec
    else:
        vec = _maybe_embed(content, task="RETRIEVAL_DOCUMENT") if embed else None
    md = dict(metadata or {})
    if embed and vec is None:
        md["embed_pending"] = True
        if not _embed_warned:
            _log("[MEMGRAPH] embedder unavailable — storing nodes WITHOUT vectors "
                 "(keyword+entity recall stays live; run reembed_pending() once a key is restored)")
            _embed_warned = True
    row = {
        "node_type": node_type,
        "entity_key": (entity_key or None),
        "content": content[:8000],
        "content_hash": _content_hash(f"{node_type}|{content}"),
        "importance": float(max(0.0, min(1.0, importance))),
        "tags": tags or [],
        "metadata": md,
        "source": source[:200],
    }
    if vec is not None:
        row["embedding"] = vec
    if valid_from:
        row["valid_from"] = valid_from
    if created_at:
        row["created_at"] = created_at
    url = f"{_SUPA_BASE}/{_NODES}?on_conflict=node_type,content_hash"
    try:
        out = _http("POST", url, row,
                    {**_headers("resolution=merge-duplicates,return=representation")})
        nid = out[0]["id"] if out else None
        return {"ok": True, "id": nid, "embed_pending": (embed and vec is None)}
    except Exception as e:
        _log(f"[MEMGRAPH] write_node failed: {e}")
        return {"ok": False, "reason": str(e)}


def link(src_id: str, dst_id: str, rel_type: str, *, weight: float = 1.0,
         metadata: dict | None = None, valid_from: str | None = None) -> dict:
    """Upsert a typed edge (dedup on src,dst,rel_type,valid_from)."""
    if not (src_id and dst_id and rel_type):
        return {"ok": False, "reason": "missing src/dst/rel"}
    row = {"src_id": src_id, "dst_id": dst_id, "rel_type": rel_type,
           "weight": float(weight), "metadata": metadata or {}}
    if valid_from:
        row["valid_from"] = valid_from
    url = f"{_SUPA_BASE}/{_EDGES}?on_conflict=src_id,dst_id,rel_type,valid_from"
    try:
        out = _http("POST", url, row,
                    {**_headers("resolution=merge-duplicates,return=representation")})
        return {"ok": True, "id": (out[0]["id"] if out else None)}
    except Exception as e:
        _log(f"[MEMGRAPH] link failed: {e}")
        return {"ok": False, "reason": str(e)}


def supersede(node_id: str, valid_to: str | None = None) -> dict:
    """Bi-temporal invalidation: set valid_to (NEVER delete). Defaults to now()."""
    if not node_id:
        return {"ok": False, "reason": "no node_id"}
    vt = valid_to or datetime.now(timezone.utc).isoformat()
    url = f"{_SUPA_BASE}/{_NODES}?id=eq.{node_id}"
    try:
        _http("PATCH", url, {"valid_to": vt}, {**_headers("return=minimal")})
        return {"ok": True, "node_id": node_id, "valid_to": vt}
    except Exception as e:
        _log(f"[MEMGRAPH] supersede failed: {e}")
        return {"ok": False, "reason": str(e)}


# ════════════════════════════════════════════════════════════════════════════
# PURE HELPERS (no I/O — unit-tested offline)
# ════════════════════════════════════════════════════════════════════════════

# Common uppercase tokens that are NOT tickers (keeps the entity pass from
# anchoring on noise). The entity RPC simply finds nothing for a bad key, so this
# is an efficiency filter, not a correctness gate.
_NON_TICKERS = {
    "I", "A", "AN", "THE", "AND", "OR", "BUT", "IF", "SO", "TO", "OF", "IN", "ON",
    "AT", "BY", "IS", "IT", "BE", "AS", "DO", "GO", "NO", "OK", "UP", "WE", "US",
    "MY", "ME", "HE", "AM", "PM", "ET", "PT", "USD", "CEO", "CFO", "CTO", "COO",
    "IPS", "ROIC", "OCF", "FCF", "PE", "EPS", "YOY", "QOQ", "ATH", "ETF", "AI",
    "API", "SQL", "RPC", "URL", "ID", "OK", "USA", "Q1", "Q2", "Q3", "Q4",
    "BUY", "SELL", "HOLD", "ADD", "TRIM", "RH", "BMG", "VTX", "SC", "TODO",
}

# Company-name → ticker for the household's most-referenced names. Permissive by
# design: a miss just means we lean on the semantic pass instead.
_NAME_TO_TICKER = {
    "nvidia": "NVDA", "amazon": "AMZN", "microsoft": "MSFT", "apple": "AAPL",
    "alphabet": "GOOGL", "google": "GOOGL", "meta": "META", "tesla": "TSLA",
    "broadcom": "AVGO", "micron": "MU", "taiwan semi": "TSM", "tsmc": "TSM",
    "booking": "BKNG", "netflix": "NFLX", "amd": "AMD", "palantir": "PLTR",
    "berkshire": "BRK.B", "costco": "COST", "eli lilly": "LLY", "lilly": "LLY",
}


def extract_entities(text: str, extra_keys: list | None = None) -> list:
    """Pull canonical entity keys (tickers) from free text. Permissive; uppercased.

    Catches: $TICKER, bare 1-5 uppercase tokens (minus a stopword set), and known
    company names mapped to tickers. extra_keys are appended verbatim (uppercased)."""
    if not text:
        return list({k.upper() for k in (extra_keys or [])})
    keys = set()
    for m in re.findall(r"\$([A-Za-z]{1,5})", text):              # $NVDA
        keys.add(m.upper())
    for m in re.findall(r"\b[A-Z]{1,5}(?:\.[A-Z])?\b", text):     # bare NVDA / BRK.B
        if m not in _NON_TICKERS and not m.isdigit():
            keys.add(m.upper())
    low = text.lower()
    for name, tic in _NAME_TO_TICKER.items():
        if name in low:
            keys.add(tic)
    for k in (extra_keys or []):
        keys.add(str(k).upper())
    return sorted(keys)


def rrf_fuse(rankings: list, k: int = 60) -> dict:
    """Reciprocal Rank Fusion over N ranked id-lists → {id: fused_score}.

    score(id) = Σ_lists 1/(k + rank), rank 1-based. k=60 is the standard constant.
    Robust to heterogeneous, non-comparable per-pass scores."""
    scores: dict = {}
    for ranking in rankings:
        for rank, _id in enumerate(ranking, start=1):
            if _id is None:
                continue
            scores[_id] = scores.get(_id, 0.0) + 1.0 / (k + rank)
    return scores


def recency_decay(created_at: str | None, now: datetime, half_life_days: float = 45.0) -> float:
    """Exponential recency weight in [0,1]: 1.0 fresh → 0.5 at one half-life."""
    if not created_at:
        return 0.3
    try:
        ts = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
        return float(2 ** (-age_days / half_life_days))
    except Exception:
        return 0.3


# Multi-factor weights. RRF dominates (cross-pass agreement), tempered by
# recency, declared importance, and access frequency.
_W_RRF, _W_REC, _W_IMP, _W_ACC = 0.55, 0.20, 0.15, 0.10
_ACCESS_CAP = 10.0


def multi_factor_rerank(node_map: dict, rrf: dict, now: datetime,
                        half_life_days: float = 45.0) -> list:
    """Blend RRF + recency + importance + access into a final ordered list.

    node_map: {id: node_dict(content, importance, created_at, access_count, …)}
    rrf:      {id: fused_score} from rrf_fuse. Returns nodes sorted desc, each
    annotated with `_score` and `_factors`."""
    if not rrf:
        return []
    max_rrf = max(rrf.values()) or 1.0
    ranked = []
    for nid, raw in rrf.items():
        n = node_map.get(nid, {})
        rrf_n = raw / max_rrf
        rec = recency_decay(n.get("created_at"), now, half_life_days)
        imp = float(n.get("importance") or 0.5)
        acc = min(float(n.get("access_count") or 0.0) / _ACCESS_CAP, 1.0)
        score = _W_RRF * rrf_n + _W_REC * rec + _W_IMP * imp + _W_ACC * acc
        item = dict(n)
        item["id"] = nid
        item["_score"] = round(score, 5)
        item["_factors"] = {"rrf": round(rrf_n, 4), "recency": round(rec, 4),
                            "importance": round(imp, 4), "access": round(acc, 4)}
        ranked.append(item)
    ranked.sort(key=lambda x: x["_score"], reverse=True)
    return ranked


# ════════════════════════════════════════════════════════════════════════════
# 3-PASS FUSED RECALL (I/O — wraps the pure helpers)
# ════════════════════════════════════════════════════════════════════════════

def recall(query: str, k: int = 12, *, as_of: str | None = None,
           type_filter: str | None = None, threshold: float = 0.30,
           extra_keys: list | None = None) -> dict:
    """3-pass fused recall: semantic + keyword + entity → RRF → multi-factor rank.

    as_of: ISO timestamp for time-travel ("what did we believe on date X");
    defaults to now (current valid set). Returns {ok, count, nodes:[…]}.
    Never raises — degrades to empty on any failure."""
    query = (query or "").strip()
    if not query:
        return {"ok": False, "count": 0, "nodes": []}
    k = min(max(1, k), 40)
    # CLOCK-SKEW SAFETY: for "current" recall, OMIT as_of so each RPC uses the
    # server's NOW() default. Sending a client-clock timestamp can hide a just-
    # written node (server valid_from > slightly-behind client clock). Only send
    # as_of for explicit time-travel queries.
    _aw = {"as_of": as_of} if as_of else {}

    # Pass A — semantic
    pass_a = []
    qvec = _maybe_embed(query, task="RETRIEVAL_QUERY")
    if qvec is not None:
        pass_a = _rpc("mem_match_nodes", {
            "query_embedding": qvec, "match_count": max(k, 12),
            "match_threshold": threshold, "type_filter": type_filter, **_aw})

    # Pass B — keyword (full-text + trigram)
    pass_b = _rpc("mem_kw_nodes", {"q": query, "match_count": max(k, 12), **_aw})

    # Pass C — entity anchor + 1-hop expand
    keys = extract_entities(query, extra_keys)
    pass_c = _rpc("mem_entity_expand", {"keys": keys, "match_count": max(2 * k, 24),
                                        **_aw}) if keys else []

    # Build node map + per-pass id rankings
    node_map: dict = {}
    for rows in (pass_a, pass_b, pass_c):
        for row in rows:
            nid = row.get("id")
            if not nid:
                continue
            # First sighting wins for base fields; merge similarity in if present
            if nid not in node_map:
                node_map[nid] = dict(row)
            else:
                node_map[nid].update({kk: vv for kk, vv in row.items() if vv is not None})

    rankings = [[r.get("id") for r in pass_a],
                [r.get("id") for r in pass_b],
                [r.get("id") for r in pass_c]]
    # TYPE FILTER (2026-07-02): type_filter was only sent to the semantic RPC (pass A);
    # keyword (B) and entity (C) ignored it — so the filter was partial, and a COMPLETE
    # no-op whenever the semantic pass was dark (no embeddings). Enforce it uniformly on the
    # fused set so memory_type actually filters regardless of which passes fired.
    if type_filter:
        _tf = str(type_filter).strip().lower()
        node_map = {nid: n for nid, n in node_map.items()
                    if str(n.get("node_type", "")).strip().lower() == _tf}
        rankings = [[i for i in r if i in node_map] for r in rankings]
    fused = rrf_fuse(rankings)
    now_dt = datetime.now(timezone.utc)
    ranked = multi_factor_rerank(node_map, fused, now_dt)[:k]

    # Async access bump (feeds the recency/access term over time)
    ids = [n["id"] for n in ranked]
    if ids:
        threading.Thread(target=_bump_access, args=(ids,), daemon=True).start()

    nodes = [{
        "id": n["id"], "node_type": n.get("node_type", ""),
        "entity_key": n.get("entity_key"), "content": n.get("content", ""),
        "importance": round(float(n.get("importance") or 0.5), 2),
        "created_at": n.get("created_at", ""), "score": n.get("_score"),
        "factors": n.get("_factors"),
    } for n in ranked]
    return {"ok": True, "count": len(nodes), "nodes": nodes,
            "passes": {"semantic": len(pass_a), "keyword": len(pass_b),
                       "entity": len(pass_c), "keys": keys}}


def _bump_access(ids: list):
    """Best-effort: increment access_count + stamp last_accessed for recalled nodes."""
    now = datetime.now(timezone.utc).isoformat()
    for nid in ids:
        try:
            # Read-modify-write the counter (no atomic RPC; recall volume is low).
            cur = _http("GET", f"{_SUPA_BASE}/{_NODES}?id=eq.{nid}&select=access_count",
                        None, _headers("return=representation"))
            n = (cur[0].get("access_count") if cur else 0) or 0
            _http("PATCH", f"{_SUPA_BASE}/{_NODES}?id=eq.{nid}",
                  {"access_count": n + 1, "last_accessed": now}, _headers("return=minimal"))
        except Exception:
            pass


# ════════════════════════════════════════════════════════════════════════════
# PHASE 3 · DUAL-WRITE MIRRORS
# Called from the existing flat-store write seams. Each backgrounds a write and
# NEVER raises into the live turn (a graph hiccup can't break the brain).
# ════════════════════════════════════════════════════════════════════════════

def _bg_write(*args, **kwargs):
    def _w():
        try:
            write_node(*args, **kwargs)
        except Exception as e:
            _log(f"[MEMGRAPH] mirror write failed (non-fatal): {e}")
    threading.Thread(target=_w, daemon=True).start()


def mirror_episode(entry: dict):
    """Mirror an episodes.jsonl row (handles both content/role and context shapes)."""
    try:
        content = (entry.get("context") or entry.get("content") or "").strip()
        if not content:
            return
        keys = extract_entities(content)
        _bg_write("episode", content, entity_key=(keys[0] if keys else None),
                  importance=0.45, source="live:episode", valid_from=entry.get("ts"),
                  metadata={"role": entry.get("role") or entry.get("source"),
                            "ep_id": entry.get("episode_id") or entry.get("id"),
                            "domain": entry.get("domain")})
    except Exception:
        pass


def mirror_thesis(ticker: str, summary: str, ts: str | None = None):
    if not (ticker and summary):
        return
    _bg_write("thesis", summary, entity_key=ticker.upper(), importance=0.75,
              source="live:thesis", valid_from=ts, tags=["thesis", ticker.lower()])


def mirror_grade(ticker: str, content: str, importance: float = 0.5,
                 ts: str | None = None, metadata: dict | None = None):
    if not (ticker and content):
        return
    _bg_write("grade", content, entity_key=ticker.upper(), importance=importance,
              source="live:grade", valid_from=ts, tags=["grade", ticker.lower()],
              metadata=metadata or {})


def mirror_decision(decision_id: str, content: str, ts: str | None = None):
    if not content:
        return
    _bg_write("decision", content, entity_key=f"decision:{decision_id}",
              importance=0.6, source="live:decision", valid_from=ts)


def mirror_blindspot(failure_class: str, content: str, ts: str | None = None):
    if not content:
        return
    _bg_write("blindspot", content, entity_key=f"blindspot:{failure_class}",
              importance=0.85, source="live:blindspot", valid_from=ts,
              tags=["blindspot", failure_class or "unknown"])


def mirror_fact(key: str, value: str, ts: str | None = None):
    content = f"{key}: {value}".strip(": ")
    if not content:
        return
    _bg_write("fact", content, entity_key=key, importance=0.6,
              source="live:fact", valid_from=ts)


def reembed_pending(limit: int = 200) -> dict:
    """Fill vectors for nodes stored without one (embedder was down at write time).
    Idempotent — safe to run repeatedly. Returns {ok, embedded, remaining, ...}.

    Call this once a valid embedding key is restored to light up the semantic pass
    for the existing graph WITHOUT any rebuild. Selects embedding IS NULL nodes."""
    if not _key():
        return {"ok": False, "reason": "no_supabase_key"}
    try:
        url = (f"{_SUPA_BASE}/{_NODES}?embedding=is.null&limit={int(limit)}"
               f"&select=id,node_type,content,metadata")
        rows = _http("GET", url, None, _headers("return=representation")) or []
    except Exception as e:
        return {"ok": False, "reason": f"select_failed: {e}"}
    if not rows:
        return {"ok": True, "embedded": 0, "remaining": 0, "note": "nothing pending"}
    embedded, failed = 0, 0
    for r in rows:
        vec = _maybe_embed(r.get("content", ""), task="RETRIEVAL_DOCUMENT")
        if vec is None:
            failed += 1
            continue
        md = dict(r.get("metadata") or {})
        md.pop("embed_pending", None)
        try:
            _http("PATCH", f"{_SUPA_BASE}/{_NODES}?id=eq.{r['id']}",
                  {"embedding": vec, "metadata": md}, _headers("return=minimal"))
            embedded += 1
        except Exception:
            failed += 1
    # rough remaining estimate (one more page may exist)
    return {"ok": True, "embedded": embedded, "failed": failed,
            "page": len(rows), "more_likely": len(rows) >= limit}


def health() -> dict:
    """Lightweight liveness: node/edge counts. ok=False if unreachable."""
    try:
        n = _http("GET", f"{_SUPA_BASE}/{_NODES}?select=id&limit=1",
                  None, _headers("return=representation"))
        return {"ok": True, "reachable": n is not None}
    except Exception as e:
        return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    print(json.dumps(health(), indent=2))
