"""2026-07-06 — log_lesson silent-data-loss fix (found by Iron Mind persisting the Mexico
lessons): it posted to a nonexistent `lessons` table with a `content` column claude_lessons
lacks, so EVERY lesson was dropped. Pins the repoint to claude_lessons + the enum/column map."""
from __future__ import annotations
import os, sys
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
import iron_mind_supabase as S


def test_log_lesson_targets_claude_lessons_with_valid_enums(monkeypatch):
    captured = {}
    monkeypatch.setattr(S, "supa_post", lambda table, row: captured.update(table=table, row=row) or {"ok": True})
    S.log_lesson("some_free_form_topic", "a lesson body", severity="info")
    assert captured["table"] == "claude_lessons"            # NOT the nonexistent `lessons`
    r = captured["row"]
    assert r["category"] in ("mistake", "bug", "gotcha", "pattern", "config", "deprecation")  # strict enum
    assert r["domain"] == "some_free_form_topic"            # free-form topic preserved
    assert r["severity"] == "low"                           # 'info' -> valid enum 'low'
    assert r["status"] == "active" and r["scope"] == "agent"
    assert "content" not in r                               # the phantom column is gone
    assert r["summary"] and r["detail"]                     # body mapped to real columns


def test_log_lesson_keeps_a_real_enum_category(monkeypatch):
    captured = {}
    monkeypatch.setattr(S, "supa_post", lambda table, row: captured.update(row=row) or {"ok": True})
    S.log_lesson("bug", "x", severity="critical")
    assert captured["row"]["category"] == "bug"             # matches enum -> kept as-is
    assert captured["row"]["severity"] == "critical"


def test_get_lessons_reads_claude_lessons(monkeypatch):
    seen = {}
    monkeypatch.setattr(S, "supa_get", lambda table, **kw: seen.update(table=table) or {"ok": True, "data": []})
    S.get_lessons()
    assert seen["table"] == "claude_lessons"
