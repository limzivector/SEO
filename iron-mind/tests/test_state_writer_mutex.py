"""2026-06-16 state-integrity red-team: cross-process lost-update + torn write.

save_state was atomic (single-writer safe) but there was NO cross-process lock --
the cycle, the sentinel SUBPROCESS, and the telegram process each did
load -> 300s LLM -> save on the same state file, so one could clobber another and
a FILLED position would lose its thesis (zombie holding, no exit guard). And
wash_sale_freezes.json was a plain truncate-write: a torn write silently dropped
every active freeze -> a wash-sale-violation rebuy.

Fixes: _atomic_write_json for every safety state file; _acquire_state_writer turns
the inflight flag into a true cross-process mutex that cycle/sentinel/advisor/
weekly all honor.
"""
from __future__ import annotations
import json
import os
import sys
from datetime import timedelta

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR


def test_atomic_write_json_is_complete_and_leaves_no_tmp(tmp_path):
    p = tmp_path / "s.json"
    assert TR._atomic_write_json(p, {"a": 1, "b": [2, 3]}) is True
    assert json.loads(p.read_text(encoding="utf-8")) == {"a": 1, "b": [2, 3]}
    assert not (tmp_path / "s.json.tmp").exists(), "no orphan .tmp on success"
    print("PASS test_atomic_write_json_is_complete_and_leaves_no_tmp")


def test_mutex_is_mutually_exclusive(tmp_path, monkeypatch):
    monkeypatch.setattr(TR, "_CYCLE_INFLIGHT", tmp_path / "cycle.flag")
    assert TR._acquire_state_writer("cycle") is True
    assert TR._acquire_state_writer("sentinel") is False, "a second writer must NOT acquire while held"
    assert TR._cycle_inflight() is True
    TR._release_state_writer()
    assert TR._cycle_inflight() is False
    assert TR._acquire_state_writer("sentinel") is True, "slot frees after release"
    TR._release_state_writer()
    print("PASS test_mutex_is_mutually_exclusive")


def test_mutex_reclaims_a_stale_flag(tmp_path, monkeypatch):
    flag = tmp_path / "cycle.flag"
    monkeypatch.setattr(TR, "_CYCLE_INFLIGHT", flag)
    stale = (TR.datetime.now(TR.PACIFIC) - timedelta(minutes=25)).isoformat()
    flag.write_text(stale + "|cycle", encoding="utf-8")
    assert TR._cycle_inflight() is False, "a >20min flag is stale (crashed holder), never deadlocks"
    assert TR._acquire_state_writer("cycle") is True, "a stale flag is reclaimed"
    TR._release_state_writer()
    print("PASS test_mutex_reclaims_a_stale_flag")


def test_cycle_inflight_parses_holder_suffix(tmp_path, monkeypatch):
    flag = tmp_path / "cycle.flag"
    monkeypatch.setattr(TR, "_CYCLE_INFLIGHT", flag)
    flag.write_text(TR.datetime.now(TR.PACIFIC).isoformat() + "|sentinel", encoding="utf-8")
    assert TR._cycle_inflight() is True, "must parse the new 'ts|holder' flag format"
    print("PASS test_cycle_inflight_parses_holder_suffix")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
