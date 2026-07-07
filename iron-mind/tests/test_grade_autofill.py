"""2026-06-13 -- deterministic grade code-fill (kills the repeated 'go again').

The brain often states a grade it remembered CORRECTLY but didn't tool-log
this turn (DECK A 89.5 -- right number, no compounder_score call behind it).
The fabrication guard then suppressed a CORRECT answer and punted 'go again'
to Alex -- three times in one session. Fix: _retry_fabricated_grades now
grades the flagged tickers IN CODE and re-verifies; a remembered-right grade
ships clean with no brain re-run, only genuine mismatches fall through.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG
import iron_mind_compounder as CP


_CFG = {"label": "iron_mind"}


def test_remembered_right_grade_ships_clean_no_retry(monkeypatch):
    # brain stated DECK A 89.5 with NO tool call behind it
    reply = "DECK is the rotation target -- DECK A 89.5, independent footwear."
    tool_calls = []
    # code-fill will grade DECK and get the SAME number -> clean
    monkeypatch.setattr(CP, "compounder_score",
                        lambda tk, *a, **k: {"ticker": "DECK", "composite": 89.5, "grade": "A"})
    # the brain retry must NOT be invoked -- that's the whole win
    def _boom(*a, **k):
        raise AssertionError("brain retry must NOT run when the code-fill verifies the grade")
    monkeypatch.setattr(TG, "claude_mcp", _boom)
    out_reply, out_calls = TG._retry_fabricated_grades(_CFG, "grade DECK", [], reply, tool_calls)
    assert out_reply == reply, "a correctly-remembered grade ships unchanged"
    assert any("DECK" in str(c.get("result", "")) for c in out_calls), \
        "the code-grade fill must be attached as backing"


def test_genuine_mismatch_attaches_code_grade_no_brain_rerun(monkeypatch):
    # 2026-06-16 speed pass: a genuine mismatch NO LONGER triggers a slow in-turn
    # brain re-grade. The code-fill attaches the engine's grade as backing and the
    # downstream guard snaps the mis-typed number in place -- fast, deterministic.
    reply = "DECK A+ 95.0 is unbeatable."
    monkeypatch.setattr(CP, "compounder_score",
                        lambda tk, *a, **k: {"ticker": "DECK", "composite": 89.5, "grade": "A"})
    def _boom(*a, **k):
        raise AssertionError("brain re-grade must NOT run -- guard snaps the mismatch")
    monkeypatch.setattr(TG, "claude_mcp", _boom)
    out_reply, out_calls = TG._retry_fabricated_grades(_CFG, "grade DECK", [], reply, [])
    # the engine grade is attached so the guard's correct_grade_claims can snap 95.0->89.5
    assert any("DECK" in str(c.get("result", "")) and "89.5" in str(c.get("result", ""))
               for c in out_calls), "code-graded DECK must be attached as backing for the guard"


def test_no_findings_is_passthrough(monkeypatch):
    # a reply with no grade claims is returned untouched, no work done
    def _boom(*a, **k):
        raise AssertionError("must not grade or retry when there are no grade claims")
    monkeypatch.setattr(CP, "compounder_score", _boom)
    monkeypatch.setattr(TG, "claude_mcp", _boom)
    r, c = TG._retry_fabricated_grades(_CFG, "hi", [], "just chatting, no grades here", [])
    assert r == "just chatting, no grades here"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
