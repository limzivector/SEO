"""
iron_mind_mem_migrate.py — one-time backfill: flat stores → Iron Memory Graph.

Maps every historical flat store into im_mem_nodes / im_mem_edges:
  thesis_ledger.jsonl   → thesis nodes  (+ ticker hubs, about edges, bi-temporal
                          supersession per ticker)
  grade_outcomes.jsonl  → grade nodes   (+ ticker hubs, graded edges)
  im_semantic_memory    → semantic nodes WITH their existing 1536 vectors copied
                          (the only source with live embeddings)
  facts.json            → fact nodes    (+ supersession chains via superseded_by)
  decisions.jsonl       → decision nodes (+ about edges to KNOWN ticker hubs)
  episodes.jsonl        → episode nodes  (+ mentions edges to KNOWN ticker hubs)
  blindspots.jsonl      → blindspot nodes

IDEMPOTENT: every write upserts on (node_type, content_hash); re-running is safe
and additive. READ-ONLY on the flat stores — it never modifies or deletes them.
The live brain's recall path is untouched (graph is still shadow-only at this phase).

Embeddings: if the embedder is down, content nodes are written vectorless +
flagged embed_pending; only the semantic-store copies carry vectors. Run
iron_mind_memory_graph.reembed_pending() later (once a key is restored) to fill them.

Usage:
    python iron_mind_mem_migrate.py            # full backfill
    python iron_mind_mem_migrate.py --sample 5 # cap each store to 5 rows (smoke)
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE_DIR, "data")


def _load_env():
    fp = os.path.join(BASE_DIR, ".env")
    if not os.path.exists(fp):
        return
    for line in open(fp, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()
import iron_mind_memory_graph as G   # noqa: E402  (env must load first)

SAMPLE = None
if "--sample" in sys.argv:
    SAMPLE = int(sys.argv[sys.argv.index("--sample") + 1])


# ── small IO helpers ──────────────────────────────────────────────────────────

def _read_jsonl(name, limit=None):
    fp = os.path.join(DATA, name)
    out = []
    if not os.path.exists(fp):
        return out
    with open(fp, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
            if limit and len(out) >= limit:
                break
    return out


# ── ticker hubs ───────────────────────────────────────────────────────────────
_ticker_ids: dict = {}   # SYMBOL -> node_id


def get_or_create_ticker(sym: str):
    sym = (sym or "").strip().upper()
    if not sym:
        return None
    if sym in _ticker_ids:
        return _ticker_ids[sym]
    r = G.write_node("ticker", sym, entity_key=sym, importance=0.55,
                     source="migrate", embed=False)   # hubs need no vector
    nid = r.get("id")
    if nid:
        _ticker_ids[sym] = nid
    return nid


def link_known_tickers(node_id, text, rel):
    """Link node → existing ticker hubs found in text (no NEW hubs from noisy text)."""
    if not node_id:
        return
    for sym in G.extract_entities(text or ""):
        if sym in _ticker_ids:
            G.link(node_id, _ticker_ids[sym], rel)


# ── per-store backfill ────────────────────────────────────────────────────────

def bf_thesis():
    rows = _read_jsonl("thesis_ledger.jsonl", SAMPLE)
    # group by ticker for bi-temporal supersession
    by_tic: dict = {}
    for r in rows:
        by_tic.setdefault((r.get("ticker") or "").upper(), []).append(r)
    n_nodes = n_edges = n_super = 0
    for tic, items in by_tic.items():
        if not tic:
            continue
        hub = get_or_create_ticker(tic)
        items.sort(key=lambda x: x.get("ts") or x.get("date") or "")
        node_ids = []
        for it in items:
            summary = it.get("summary") or ""
            if not summary:
                node_ids.append(None); continue
            ts = it.get("ts") or it.get("date")
            res = G.write_node("thesis", summary, entity_key=tic, importance=0.75,
                               source="migrate:thesis", valid_from=ts, created_at=ts,
                               tags=["thesis", tic.lower()],
                               metadata={"date": it.get("date")})
            nid = res.get("id"); node_ids.append(nid)
            if nid:
                n_nodes += 1
                if hub and G.link(nid, hub, "about").get("ok"):
                    n_edges += 1
        # supersede each older thesis at the next one's timestamp
        for i in range(len(items) - 1):
            old_id, new_id = node_ids[i], node_ids[i + 1]
            nxt_ts = items[i + 1].get("ts") or items[i + 1].get("date")
            if old_id and new_id:
                if G.supersede(old_id, valid_to=nxt_ts).get("ok"):
                    n_super += 1
                G.link(old_id, new_id, "superseded_by")
    return {"thesis_nodes": n_nodes, "about_edges": n_edges, "superseded": n_super}


def bf_grades():
    rows = _read_jsonl("grade_outcomes.jsonl", SAMPLE)
    n_nodes = n_edges = 0
    for r in rows:
        tic = (r.get("ticker") or "").upper()
        if not tic:
            continue
        hub = get_or_create_ticker(tic)
        comp = r.get("composite"); grade = r.get("grade")
        content = (f"{tic} graded {grade} (composite {comp}) "
                   f"basis={r.get('grade_basis')} horizon={r.get('horizon_days')}d")
        imp = 0.5
        try:
            imp = max(0.3, min(0.9, float(comp) / 100.0)) if comp is not None else 0.5
        except Exception:
            pass
        res = G.write_node("grade", content, entity_key=tic, importance=imp,
                           source="migrate:grade", valid_from=r.get("ts"),
                           created_at=r.get("ts"), tags=["grade", tic.lower()],
                           metadata={k: r.get(k) for k in
                                     ("composite", "grade", "grade_family", "grade_basis",
                                      "price0", "horizon_days", "scored")})
        nid = res.get("id")
        if nid:
            n_nodes += 1
            if hub and G.link(nid, hub, "graded").get("ok"):
                n_edges += 1
    return {"grade_nodes": n_nodes, "graded_edges": n_edges}


def bf_semantic():
    """Copy the 41 already-embedded semantic memories WITH their vectors."""
    key = os.environ.get("SUPABASE_SERVICE_ROLE", "")
    if not key:
        return {"semantic_nodes": 0, "note": "no key"}
    host = "ilbrtyoeqrbkbbotoopu.supabase.co"
    sel = "id,content,memory_type,importance,created_at,tags,metadata,embedding"
    url = f"https://{host}/rest/v1/im_semantic_memory?select={sel}"
    if SAMPLE:
        url += f"&limit={SAMPLE}"
    req = urllib.request.Request(url, headers={
        "apikey": key, "Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            rows = json.loads(r.read())
    except Exception as e:
        return {"semantic_nodes": 0, "error": str(e)}
    n = 0
    for r in rows:
        content = r.get("content") or ""
        if not content:
            continue
        emb = r.get("embedding")
        if isinstance(emb, str):
            try:
                emb = json.loads(emb)
            except Exception:
                emb = None
        keys = G.extract_entities(content)
        ekey = keys[0] if keys else None
        res = G.write_node(r.get("memory_type") or "insight", content,
                           entity_key=ekey, importance=float(r.get("importance") or 0.5),
                           source="migrate:semantic", created_at=r.get("created_at"),
                           tags=(r.get("tags") or []) + ["semantic"],
                           metadata=r.get("metadata") or {},
                           precomputed_vec=emb)
        nid = res.get("id")
        if nid:
            n += 1
            link_known_tickers(nid, content, "mentions")
    return {"semantic_nodes": n}


def bf_facts():
    fp = os.path.join(DATA, "facts.json")
    if not os.path.exists(fp):
        return {"fact_nodes": 0}
    try:
        facts = json.load(open(fp, encoding="utf-8")).get("facts", [])
    except Exception:
        return {"fact_nodes": 0, "error": "parse"}
    if SAMPLE:
        facts = facts[:SAMPLE]
    id_to_node: dict = {}
    id_to_asof: dict = {}
    n = 0
    for f in facts:
        key = f.get("key") or ""
        val = f.get("value")
        content = f"{key}: {val}".strip(": ")
        if not content:
            continue
        asof = f.get("as_of")
        res = G.write_node("fact", content, entity_key=key, importance=0.6,
                           source="migrate:fact", valid_from=asof, created_at=asof,
                           metadata={k: f.get(k) for k in
                                     ("confirmed_by", "source_quote")})
        nid = res.get("id")
        if nid:
            n += 1
            id_to_node[f.get("id")] = nid
            id_to_asof[f.get("id")] = asof
    # supersession: a fact with superseded_by is no longer current
    n_super = 0
    for f in facts:
        sb = f.get("superseded_by")
        old = id_to_node.get(f.get("id"))
        new = id_to_node.get(sb) if sb else None
        if old and sb:
            vt = id_to_asof.get(sb)   # invalidate at the successor's as_of (may be None -> now)
            if G.supersede(old, valid_to=vt).get("ok"):
                n_super += 1
            if new:
                G.link(old, new, "superseded_by")
    return {"fact_nodes": n, "fact_superseded": n_super}


def bf_decisions():
    rows = _read_jsonl("decisions.jsonl", SAMPLE)
    n = 0
    for r in rows:
        q = r.get("question") or ""
        content = q if len(q) <= 6000 else q[:6000]
        if not content:
            continue
        res = G.write_node("decision", content, entity_key=f"decision:{r.get('id')}",
                           importance=0.6, source="migrate:decision",
                           valid_from=r.get("logged_at"), created_at=r.get("logged_at"))
        nid = res.get("id")
        if nid:
            n += 1
            link_known_tickers(nid, content, "about")
    return {"decision_nodes": n}


def bf_episodes():
    rows = _read_jsonl("episodes.jsonl", SAMPLE)
    n = 0
    for r in rows:
        content = (r.get("content") or r.get("context") or "").strip()
        if not content:
            continue
        res = G.write_node("episode", content, importance=0.45,
                           source="migrate:episode", valid_from=r.get("ts"),
                           created_at=r.get("ts"),
                           metadata={"role": r.get("role") or r.get("source"),
                                     "ep_id": r.get("id") or r.get("episode_id"),
                                     "domain": r.get("domain")})
        nid = res.get("id")
        if nid:
            n += 1
            link_known_tickers(nid, content, "mentions")
    return {"episode_nodes": n}


def bf_blindspots():
    rows = _read_jsonl("blindspots.jsonl", SAMPLE)
    n = 0
    for r in rows:
        fc = r.get("failure_class") or "unknown"
        content = f"BLINDSPOT [{fc}] trap: {r.get('trap')} | rule: {r.get('rule')}"
        res = G.write_node("blindspot", content, entity_key=f"blindspot:{fc}",
                           importance=0.85, source="migrate:blindspot",
                           valid_from=r.get("ts"), created_at=r.get("ts"),
                           tags=["blindspot", fc])
        if res.get("id"):
            n += 1
    return {"blindspot_nodes": n}


def main():
    print(f"[MIGRATE] backfill starting (sample={SAMPLE})")
    report = {}
    # Order matters: hubs first (thesis/grades), then content that links to them.
    for label, fn in [("thesis", bf_thesis), ("grades", bf_grades),
                      ("semantic", bf_semantic), ("facts", bf_facts),
                      ("decisions", bf_decisions), ("episodes", bf_episodes),
                      ("blindspots", bf_blindspots)]:
        try:
            r = fn()
        except Exception as e:
            r = {"error": f"{type(e).__name__}: {e}"}
        report[label] = r
        print(f"  [{label}] {json.dumps(r)}")
    report["ticker_hubs"] = len(_ticker_ids)
    print(f"  [ticker_hubs] {len(_ticker_ids)}")
    print("[MIGRATE] done")
    print(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    main()
