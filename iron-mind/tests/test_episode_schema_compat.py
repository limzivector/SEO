"""
Regression test — episodes.jsonl dual-schema read tolerance.

Bug (found 2026-06-28 by the memory gardener): the live writer
iron_mind_memory.record() emits the current episode schema
    {id, ts, role, content, tags, embedding}
with NO `date` field, while the live reader iron_mind_episodes.recall_episodes()
date-filtered on `ep.get("date", "0") >= cutoff`. A missing `date` defaults to
"0", which sorts before any cutoff, so 100% of a full, fresh store was silently
dropped — recall_episodes / episode_count returned 0 on 514 real rows and the
brain's recall-first directive went dark.

Fix: _normalize_episode() derives date<-ts, context<-content, episode_id<-id
when the legacy field is absent, applied at every read site. This test pins both
schemas so the reader can never regress to single-schema again.
"""
from __future__ import annotations
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import iron_mind_episodes as EPISODES

PACIFIC = ZoneInfo("America/Los_Angeles")


def _write(tmp_path, rows):
    p = tmp_path / "episodes.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return str(p)


def _today_ts():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def test_current_schema_rows_are_recalled(tmp_path, monkeypatch):
    """A current-schema row (id/role/content, NO date/context/episode_id) must be
    recalled, with reader-facing fields derived."""
    ts = _today_ts()
    new_row = {
        "id": "ep-NEWSCHEMA-001",
        "ts": ts,
        "role": "assistant",
        "content": "Closed the dispatch-registry starvation hole and pinned a test.",
        "tags": ["iron_mind", "telegram"],
        "embedding": [0.0] * 8,
    }
    monkeypatch.setattr(EPISODES, "EPISODES_FILE", _write(tmp_path, [new_row]))

    # '*' recall returns it with date/context/episode_id populated from id/ts/content
    r = EPISODES.recall_episodes(query="*", k=10, since_days=2)
    assert r["ok"] and r["count"] == 1, r
    ep = r["episodes"][0]
    assert ep["episode_id"] == "ep-NEWSCHEMA-001"
    assert ep["date"] == ts[:10]
    assert "starvation" in ep["context"]
    assert ep["role"] == "assistant"

    # keyword recall matches on content (proves _score reads the normalized context)
    r2 = EPISODES.recall_episodes(query="dispatch starvation", k=5, since_days=2)
    assert r2["count"] == 1 and r2["episodes"][0]["episode_id"] == "ep-NEWSCHEMA-001"


def test_episode_count_and_get_episode_on_current_schema(tmp_path, monkeypatch):
    ts = _today_ts()
    new_row = {"id": "ep-NEWSCHEMA-002", "ts": ts, "role": "user",
               "content": "what did I say about the trader", "tags": ["iron_mind"]}
    monkeypatch.setattr(EPISODES, "EPISODES_FILE", _write(tmp_path, [new_row]))

    c = EPISODES.episode_count()
    assert c["ok"] and c["total"] == 1
    assert c["last_7_days"] == 1            # was 0 before the fix (date defaulted to "0")
    assert c["newest"] == ts[:10] and c["oldest"] == ts[:10]

    g = EPISODES.get_episode("ep-NEWSCHEMA-002")
    assert g["ok"] and g["episode"]["episode_id"] == "ep-NEWSCHEMA-002"


def test_legacy_schema_still_works(tmp_path, monkeypatch):
    """Backward-compatibility: a legacy row (episode_id/date/context) is untouched."""
    ts = _today_ts()
    legacy = {
        "episode_id": "ep-LEGACY-001",
        "ts": ts,
        "date": ts[:10],
        "context": "Alex ratified Law 18 — price is the other half.",
        "signals": ["pattern: ratify"],
        "outcome": "",
        "domain": "decisions",
        "tags": ["decision"],
        "source": "agent",
    }
    monkeypatch.setattr(EPISODES, "EPISODES_FILE", _write(tmp_path, [legacy]))

    r = EPISODES.recall_episodes(query="Law 18 price", k=5, since_days=2)
    assert r["count"] == 1
    ep = r["episodes"][0]
    assert ep["episode_id"] == "ep-LEGACY-001"
    assert ep["context"].startswith("Alex ratified Law 18")
    assert ep["domain"] == "decisions"


def test_mixed_schemas_in_one_store(tmp_path, monkeypatch):
    ts = _today_ts()
    rows = [
        {"id": "ep-NEW-9", "ts": ts, "role": "user",
         "content": "audit the silicon chain exposure", "tags": ["iron_mind"]},
        {"episode_id": "ep-OLD-9", "ts": ts, "date": ts[:10],
         "context": "audit the silicon chain exposure", "domain": "trading", "tags": []},
    ]
    monkeypatch.setattr(EPISODES, "EPISODES_FILE", _write(tmp_path, rows))
    r = EPISODES.recall_episodes(query="silicon chain audit", k=10, since_days=2)
    assert r["count"] == 2, r
    ids = {e["episode_id"] for e in r["episodes"]}
    assert ids == {"ep-NEW-9", "ep-OLD-9"}
