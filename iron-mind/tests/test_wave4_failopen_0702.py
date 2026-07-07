"""Wave 4 (2026-07-02) — fail-open data/memory reads closed.

Four holes from the full audit, each a silent fail-OPEN that let stale/partial/unfiltered
data pass as truth:
  1. apply_oauth_book overwrote the book with a PARTIAL OAuth pull (only fully-empty was guarded).
  2. get_position read raw static portfolio.json blind (no live sync, no fail-closed).
  3. prune_episodes kept 14-30 days while recall queries up to 365 — recall silently empty.
  4. memory-graph type_filter was applied ONLY to the semantic pass — a no-op when it's dark.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


# ── 1. apply_oauth_book shrink guard ──────────────────────────────────────────
def _pull(*tickers):
    return {"positions": [{"ticker": t, "shares": 10, "account": "individual",
                           "average_buy_price": 100.0} for t in tickers],
            "accounts": [{"type": "individual", "buying_power": 500.0}]}


def test_partial_pull_refused_keeps_book(monkeypatch):
    import iron_mind_wealth as W
    prior = {"ok": True, "holdings": {t: {} for t in
             ("A", "B", "C", "D", "E", "F", "G", "H", "I", "J")}}  # 10-name healthy book
    saved = {}
    monkeypatch.setattr(W, "_load", lambda *a, **k: prior)
    monkeypatch.setattr(W, "_save", lambda f, d: saved.setdefault("d", d))
    r = W.apply_oauth_book(_pull("A", "B"))   # 2 names << 10 -> partial pull
    assert r["ok"] is False and "shrank" in r["error"]
    assert "d" not in saved, "must NOT overwrite the cache on a partial pull"


def test_healthy_pull_writes(monkeypatch):
    import iron_mind_wealth as W
    prior = {"ok": True, "holdings": {t: {} for t in ("A", "B", "C", "D", "E")}}
    saved = {}
    monkeypatch.setattr(W, "_load", lambda *a, **k: prior)
    monkeypatch.setattr(W, "_save", lambda f, d: saved.setdefault("d", d))
    r = W.apply_oauth_book(_pull("A", "B", "C", "D", "E", "F"))   # grew -> fine
    assert r["ok"] is True and "d" in saved


def test_first_ever_pull_not_blocked(monkeypatch):
    import iron_mind_wealth as W
    saved = {}
    monkeypatch.setattr(W, "_load", lambda *a, **k: None)   # no prior cache
    monkeypatch.setattr(W, "_save", lambda f, d: saved.setdefault("d", d))
    r = W.apply_oauth_book(_pull("A", "B"))
    assert r["ok"] is True and "d" in saved, "no prior cache -> nothing to shrink from"


# ── 2. get_position fail-closed on failed live sync ───────────────────────────
def test_get_position_failclosed_on_sync_failure(monkeypatch):
    import iron_mind_wealth as W
    monkeypatch.setattr(W, "_sync_portfolio_from_rh",
                        lambda: {"ok": False, "reason": "rh down", "source": "static"})
    monkeypatch.setattr(W, "_load", lambda f, default=None:
                        {"positions": [{"ticker": "NVDA", "shares": 10}]}
                        if "portfolio" in str(f).lower() or f is W.PORTFOLIO_F else {})
    r = W.get_position("NVDA")
    assert r["ok"] is False and r.get("stale") is True
    assert "NOT live" in r["error"] and r["live_sync_ok"] is False


def test_get_position_live_ok(monkeypatch):
    import iron_mind_wealth as W
    monkeypatch.setattr(W, "_sync_portfolio_from_rh",
                        lambda: {"ok": True, "source": "robinhood_live", "as_of": "2026-07-02"})
    monkeypatch.setattr(W, "_load", lambda f, default=None:
                        {"positions": [{"ticker": "NVDA", "shares": 10}]}
                        if f is W.PORTFOLIO_F else {})
    r = W.get_position("NVDA")
    assert r["ok"] is True and r["live_sync_ok"] is True and r["source"] == "robinhood_live"


# ── 3. prune_episodes window covers the recall window ─────────────────────────
def test_prune_default_keeps_the_recall_window(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta
    import iron_mind_episodes as E
    f = tmp_path / "episodes.jsonl"
    now = datetime.now(E.PACIFIC)
    rows = []
    for age in (5, 60, 200, 300):     # all within the 365d recall window
        rows.append(json.dumps({"ts": (now - timedelta(days=age)).isoformat(),
                                "context": f"ep {age}d"}))
    f.write_text("\n".join(rows), encoding="utf-8")
    monkeypatch.setattr(E, "EPISODES_FILE", str(f))
    r = E.prune_episodes()             # defaults now 365d / 4000
    assert r["kept"] == 4, "default prune must retain the full 365d recall window"


def test_prune_tight_window_still_available(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timedelta
    import iron_mind_episodes as E
    f = tmp_path / "episodes.jsonl"
    now = datetime.now(E.PACIFIC)
    rows = [json.dumps({"ts": (now - timedelta(days=age)).isoformat(), "context": f"{age}d"})
            for age in (5, 60)]
    f.write_text("\n".join(rows), encoding="utf-8")
    monkeypatch.setattr(E, "EPISODES_FILE", str(f))
    r = E.prune_episodes(max_days=14)  # explicit tight window still works
    assert r["kept"] == 1


# ── 4. memory-graph type_filter enforced across ALL passes ────────────────────
def test_type_filter_enforced_when_semantic_dark(monkeypatch):
    import iron_mind_memory_graph as MG
    # Semantic pass DARK (no embeddings) — the exact condition that made the filter a no-op.
    monkeypatch.setattr(MG, "_maybe_embed", lambda *a, **k: None)
    monkeypatch.setattr(MG, "extract_entities", lambda *a, **k: [])

    def _fake_rpc(fn, payload, timeout=20):
        if fn == "mem_kw_nodes":
            return [{"id": "1", "node_type": "wealth", "content": "nvda thesis",
                     "importance": 0.6, "created_at": "2026-07-01T00:00:00+00:00"},
                    {"id": "2", "node_type": "crm", "content": "vector lead",
                     "importance": 0.6, "created_at": "2026-07-01T00:00:00+00:00"}]
        return []
    monkeypatch.setattr(MG, "_rpc", _fake_rpc)

    out = MG.recall("nvda", k=5, type_filter="wealth")
    assert out["ok"] is True
    types = {n["node_type"] for n in out["nodes"]}
    ids = {n["id"] for n in out["nodes"]}
    assert types == {"wealth"}, f"type_filter must exclude other types, got {types}"
    assert "2" not in ids, "the crm node must be filtered out even with semantic dark"


def test_no_filter_returns_all_types(monkeypatch):
    import iron_mind_memory_graph as MG
    monkeypatch.setattr(MG, "_maybe_embed", lambda *a, **k: None)
    monkeypatch.setattr(MG, "extract_entities", lambda *a, **k: [])
    monkeypatch.setattr(MG, "_rpc", lambda fn, p, timeout=20:
                        [{"id": "1", "node_type": "wealth", "content": "a", "importance": 0.6,
                          "created_at": "2026-07-01T00:00:00+00:00"},
                         {"id": "2", "node_type": "crm", "content": "b", "importance": 0.6,
                          "created_at": "2026-07-01T00:00:00+00:00"}]
                        if fn == "mem_kw_nodes" else [])
    out = MG.recall("x", k=5)   # no type_filter -> both types
    assert {n["id"] for n in out["nodes"]} == {"1", "2"}


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
