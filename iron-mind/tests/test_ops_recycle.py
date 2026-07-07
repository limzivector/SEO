"""Ops reversible delete / recycle bin (2026-07-03). Locks: money/relational tables steer to
void (no hard-delete without force), the snapshot is written ONLY on a landed delete (a blocked
delete leaves no orphan undo), restore re-inserts the exact row, and 'already gone' is a no-op.
The real supa layer is mocked — this tests the recycle logic, not PostgREST."""
from __future__ import annotations
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import iron_mind_ops_recycle as RC


def _wire(monkeypatch, tmp_path, *, row=None, delete_ok=True, delete_resp=None):
    monkeypatch.setattr(RC, "RECYCLE_FILE", str(tmp_path / "bin.jsonl"))
    monkeypatch.setattr(RC, "DATA_DIR", str(tmp_path))
    calls = {"deleted": [], "posted": []}
    monkeypatch.setattr(RC.SB, "supa_get",
                        lambda table, filter="", limit=1: {"data": ([row] if row else [])})
    def _del(table, filter, confirm_id, authorize=False):
        if delete_ok:
            calls["deleted"].append((table, confirm_id)); return {"ok": True, "rows_deleted": 1}
        return delete_resp or {"ok": False, "needs_confirmation": True}
    monkeypatch.setattr(RC.SB, "supa_delete", _del)
    monkeypatch.setattr(RC.SB, "supa_post",
                        lambda table, row: (calls["posted"].append((table, row)) or {"ok": True}))
    return calls


def test_protected_table_steers_to_void_no_delete(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, row={"id": "e1", "total": 5000})
    r = RC.ops_recycle_delete("invoices", "e1")
    assert r["ok"] is False and "status" in r["steer"].lower()
    assert not calls["deleted"]                       # nothing deleted
    assert RC.ops_list_recycle_bin()["count"] == 0    # nothing archived


def test_protected_force_deletes_but_snapshots(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, row={"id": "e1", "total": 5000})
    r = RC.ops_recycle_delete("invoices", "e1", force=True)
    assert r["ok"] is True and r["deleted"] is True and r["reversible"] is True
    assert calls["deleted"] == [("invoices", "e1")]
    assert RC.ops_list_recycle_bin()["count"] == 1    # snapshotted -> reversible


def test_junk_table_deletes_and_archives(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, row={"id": "q1", "business": "vector"})
    r = RC.ops_recycle_delete("quote_requests", "q1", reason="dead test row")
    assert r["ok"] is True and "ops_restore_deleted" in r["undo"]
    b = RC.ops_list_recycle_bin()
    assert b["count"] == 1 and b["recent_first"][0]["reason"] == "dead test row"


def test_blocked_delete_leaves_no_orphan_snapshot(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, row={"id": "q1"}, delete_ok=False,
          delete_resp={"ok": False, "needs_confirmation": True, "preview": "confirm?"})
    r = RC.ops_recycle_delete("quote_requests", "q1")
    assert r["ok"] is False and r.get("needs_confirmation") is True   # gate surfaced
    assert RC.ops_list_recycle_bin()["count"] == 0                    # NOTHING archived


def test_restore_reinserts_exact_row_same_id(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, row={"id": "q1", "business": "bmg", "client_name": "Acme"})
    RC.ops_recycle_delete("quote_requests", "q1")
    r = RC.ops_restore_deleted("q1")
    assert r["ok"] is True and r["restored"] is True and r["table"] == "quote_requests"
    # re-inserted the EXACT row (same id + data)
    assert calls["posted"] and calls["posted"][0][1]["id"] == "q1" and calls["posted"][0][1]["client_name"] == "Acme"
    # a second restore finds nothing (already restored)
    assert RC.ops_restore_deleted("q1")["ok"] is False


def test_delete_missing_row_is_noop(monkeypatch, tmp_path):
    calls = _wire(monkeypatch, tmp_path, row=None)
    r = RC.ops_recycle_delete("quote_requests", "ghost")
    assert r["ok"] is True and r["deleted"] is False and "already gone" in r["note"]
    assert not calls["deleted"]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
