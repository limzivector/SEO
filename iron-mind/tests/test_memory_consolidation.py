"""Sleep-time memory consolidation (2026-07-01, deep-research gap #1). Locks:
append-only writes, flood cap, node-type whitelist, quiet-day NO-op, distill-JSON
robustness, supersedes edge wiring, freshness stamp. Router + graph stubbed."""
from __future__ import annotations
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import iron_mind_consolidation as CN

PT = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 7, 1, 1, 30, tzinfo=PT)


def _episodes_file(tmp_path, rows):
    p = tmp_path / "episodes.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return p


def _wire(monkeypatch, tmp_path, rows):
    monkeypatch.setattr(CN, "EPISODES_FILE", str(_episodes_file(tmp_path, rows)))
    monkeypatch.setattr(CN, "STAMP_FILE", str(tmp_path / "stamp.txt"))
    monkeypatch.setattr(CN, "LEDGER_FILE", str(tmp_path / "ledger.jsonl"))
    monkeypatch.setattr(CN, "DATA_DIR", str(tmp_path))


def _ep(hours_ago, text):
    ts = (NOW - timedelta(hours=hours_ago)).isoformat()
    return {"ts": ts, "context": text}


class _FakeGraph:
    def __init__(self):
        self.nodes, self.links, self.superseded = [], [], []
    def write_node(self, node_type, content, **kw):
        self.nodes.append((node_type, content, kw))
        return {"ok": True, "id": f"n{len(self.nodes)}"}
    def link(self, a, b, rel, **kw):
        self.links.append((a, b, rel))
        return {"ok": True}
    def supersede(self, node_id, valid_to=None):
        self.superseded.append(node_id)
        return {"ok": True}
    def recall(self, q, k=3, **kw):
        return {"results": [{"id": "old1", "entity_key": None}]}


def test_quiet_day_is_noop_but_stamps(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, [_ep(2, "hi")])   # 1 episode < MIN_EPISODES
    r = CN.run_memory_consolidation(now=NOW)
    assert r["ok"] and r["facts_written"] == 0 and "quiet day" in r["note"]
    assert (tmp_path / "stamp.txt").exists(), "must stamp even on a quiet day (freshness watch)"


def test_distill_writes_facts_and_supersedes(monkeypatch, tmp_path):
    rows = [_ep(i, f"episode {i}: alex said he now prefers weekly summaries") for i in range(6)]
    _wire(monkeypatch, tmp_path, rows)
    fake = _FakeGraph()
    import sys
    monkeypatch.setitem(sys.modules, "iron_mind_memory_graph", fake)
    import model_router as MR
    monkeypatch.setattr(MR, "claude_code_consult", lambda p, **k: json.dumps([
        {"content": "Alex prefers weekly summaries over daily pings",
         "node_type": "preference", "entity_key": "alex", "importance": 0.7,
         "supersedes_hint": "daily pings preference"},
        {"content": "junk", "node_type": "NOT_A_TYPE"},                      # rejected
        {"content": "", "node_type": "fact"},                               # rejected
    ]))
    r = CN.run_memory_consolidation(now=NOW)
    assert r["ok"] and r["facts_written"] == 1
    assert fake.nodes[0][0] == "preference"
    assert r["supersedes_edges"] == 1 and fake.links[0][2] == "supersedes"
    # the old fact must also be INVALIDATED (supersede), not just linked (2026-07-02 fix)
    assert fake.superseded == ["old1"], "consolidation must invalidate the superseded node"
    assert (tmp_path / "ledger.jsonl").exists()


def test_flood_cap(monkeypatch, tmp_path):
    rows = [_ep(i, f"e{i}") for i in range(8)]
    _wire(monkeypatch, tmp_path, rows)
    fake = _FakeGraph()
    import sys
    monkeypatch.setitem(sys.modules, "iron_mind_memory_graph", fake)
    import model_router as MR
    flood = [{"content": f"fact {i}", "node_type": "fact", "importance": 0.5}
             for i in range(50)]
    monkeypatch.setattr(MR, "claude_code_consult", lambda p, **k: json.dumps(flood))
    r = CN.run_memory_consolidation(now=NOW)
    assert r["facts_written"] <= CN.MAX_FACTS_PER_RUN, "a bad distill can never flood the graph"


def test_garbage_distill_is_safe(monkeypatch, tmp_path):
    rows = [_ep(i, f"e{i}") for i in range(6)]
    _wire(monkeypatch, tmp_path, rows)
    import model_router as MR
    monkeypatch.setattr(MR, "claude_code_consult", lambda p, **k: "no json here at all")
    r = CN.run_memory_consolidation(now=NOW)
    assert r["ok"] and r["facts_written"] == 0


def test_append_only_no_delete_api_used():
    # Append-only invariant: the module must never CALL a delete/remove API —
    # history is preserved and truth updates ride supersedes edges.
    import inspect
    import re
    src = inspect.getsource(CN)
    for pattern in (r"\.delete_node\(", r"\.remove_node\(", r"delete_edge\(",
                    r"DELETE FROM", r"_http\(\s*['\"]DELETE", r"\.truncate\("):
        assert not re.search(pattern, src), f"append-only violated: {pattern}"
    assert '"supersedes"' in src, "updates must ride supersedes edges, not overwrites"
