"""Guard tests for cross-agent lesson propagation (iron_mind_ops_recall).

Locks the invariant behind the unified learning loop: NO brand is excluded
from recall by default — a lesson logged by any agent (Stucco CRM bots,
Athena, cloud Claude) reaches this agent too. Narrowing the scope is an
explicit config act (OPS_RECALL_EXCLUDE_BRANDS), never a hardcoded filter.
"""
from __future__ import annotations
import importlib


def _mod():
    import iron_mind_ops_recall as OR
    importlib.reload(OR)
    return OR


def test_all_brands_kept_by_default(monkeypatch):
    monkeypatch.delenv("OPS_RECALL_EXCLUDE_BRANDS", raising=False)
    OR = _mod()
    assert OR._keep_lesson({"brand": "vector"})
    assert OR._keep_lesson({"brand": "bmg"})
    assert OR._keep_lesson({"brand": "stucco"})   # the old hardcoded exclusion
    assert OR._keep_lesson({"brand": None})       # global / cross-brand
    assert OR._keep_lesson({"brand": ""})


def test_superseded_always_dropped(monkeypatch):
    monkeypatch.delenv("OPS_RECALL_EXCLUDE_BRANDS", raising=False)
    OR = _mod()
    assert not OR._keep_lesson({"brand": "vector", "status": "superseded"})
    assert not OR._keep_lesson({"brand": "stucco", "superseded_by": "some-id"})


def test_exclusion_is_explicit_config(monkeypatch):
    OR = _mod()
    monkeypatch.setenv("OPS_RECALL_EXCLUDE_BRANDS", "stucco")
    assert not OR._keep_lesson({"brand": "stucco"})
    assert not OR._keep_lesson({"brand": "Stucco"})   # case-insensitive
    assert OR._keep_lesson({"brand": "vector"})
    assert OR._keep_lesson({"brand": None})

    monkeypatch.setenv("OPS_RECALL_EXCLUDE_BRANDS", "stucco, bmg")
    assert not OR._keep_lesson({"brand": "bmg"})
    assert OR._keep_lesson({"brand": "vector"})


def test_env_read_per_call_no_reload_needed(monkeypatch):
    OR = _mod()
    monkeypatch.setenv("OPS_RECALL_EXCLUDE_BRANDS", "stucco")
    assert not OR._keep_lesson({"brand": "stucco"})
    monkeypatch.delenv("OPS_RECALL_EXCLUDE_BRANDS", raising=False)
    assert OR._keep_lesson({"brand": "stucco"})
