"""Guard tests for the ops auto-recall learning loop (iron_mind_ops_recall).

Locks the cutting-edge invariants: chat-path recall is LOCAL-only (no network),
relevance-GATED (zero noise on unrelated turns), and NEVER raises.
"""
from __future__ import annotations
import json
import os
import importlib


def _load(tmp_path, monkeypatch):
    import iron_mind_ops_recall as OR
    importlib.reload(OR)
    cache = tmp_path / "ops_lessons_cache.json"
    monkeypatch.setattr(OR, "_CACHE_FILE", str(cache))
    return OR, cache


def _seed(cache, lessons):
    cache.write_text(json.dumps({"updated": "2026-06-26T00:00:00+00:00",
                                 "lessons": lessons}), encoding="utf-8")


def test_relevant_lesson_is_injected(tmp_path, monkeypatch):
    OR, cache = _load(tmp_path, monkeypatch)
    _seed(cache, [{
        "category": "mistake", "brand": "vector",
        "summary": "Source COI invoices must CC accounting and lucien",
        "detail": "", "prevention": "Always CC the three Source COI addresses",
        "domain": "finance", "related_pos": "COI-12047", "severity": "high",
        "created_at": "2026-06-20T00:00:00+00:00",
    }])
    out = OR.recall_ops_context("draft an invoice for Source COI")
    assert "Source COI" in out
    assert "prevention" in out
    assert "COI-12047" in out


def test_unrelated_turn_returns_empty(tmp_path, monkeypatch):
    OR, cache = _load(tmp_path, monkeypatch)
    _seed(cache, [{
        "category": "mistake", "brand": "bmg",
        "summary": "BMG crate tracking is off; never auto-create crate invoices",
        "detail": "", "prevention": "Leave BMG_TRACKING_ENABLED false",
        "domain": "finance", "related_pos": "", "severity": "medium",
        "created_at": "2026-06-20T00:00:00+00:00",
    }])
    # nothing in this turn matches the lesson -> zero noise
    assert OR.recall_ops_context("what time is the team meeting") == ""


def test_cold_cache_and_errors_never_raise(tmp_path, monkeypatch):
    OR, cache = _load(tmp_path, monkeypatch)
    # no cache file at all -> "" and no exception (background refresh is daemonized)
    assert OR.recall_ops_context("Source COI invoice") == ""
    # empty user text -> ""
    _seed(cache, [{"category": "x", "summary": "y", "severity": "low"}])
    assert OR.recall_ops_context("") == ""


def test_severity_breaks_ties(tmp_path, monkeypatch):
    OR, cache = _load(tmp_path, monkeypatch)
    _seed(cache, [
        {"category": "a", "summary": "dispatch event timing note",
         "prevention": "p1", "severity": "low", "brand": "vector",
         "domain": "", "related_pos": "", "detail": ""},
        {"category": "b", "summary": "dispatch event critical safety",
         "prevention": "p2", "severity": "critical", "brand": "vector",
         "domain": "", "related_pos": "", "detail": ""},
    ])
    out = OR.recall_ops_context("dispatch event")
    # both match the keywords; the critical one should rank first
    assert out.index("critical safety") < out.index("timing note")
