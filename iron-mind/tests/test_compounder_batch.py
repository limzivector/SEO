"""2026-06-16 speed pass: compounder_score_batch — grade N tickers in ONE parallel
call so the brain stops looping compounder_score (N slow LLM round-trips = the
minutes-long latency Alex hit). The engine grade itself is ~0.1s; the cost was the
orchestration. One batch call grades the whole list concurrently.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as C


def test_registered_as_tool():
    assert "compounder_score_batch" in C.COMPOUNDER_TOOL_IMPLS
    assert any(s["name"] == "compounder_score_batch" for s in C.COMPOUNDER_TOOL_SCHEMAS)


def test_batch_grades_sorted_best_to_worst(monkeypatch):
    grades = {"NVDA": (94.6, "A+"), "AZO": (71.5, "B"), "BAD": (None, None)}

    def _fake(tk, *a, **k):
        comp, gr = grades.get(tk, (None, None))
        d = {"ticker": tk, "composite": comp, "grade": gr, "integrity": {"n_available": 8}}
        if comp is None:
            d["integrity"] = {"composite_refused_reason": "ROIC unscoreable"}
        return d

    monkeypatch.setattr(C, "compounder_score", _fake)
    r = C.compounder_score_batch(["azo", "nvda", "bad"])
    assert r["ok"] and r["count"] == 3
    # sorted desc by composite; ungradeable sinks to the bottom
    order = [g["ticker"] for g in r["grades"]]
    assert order[:2] == ["NVDA", "AZO"] and order[-1] == "BAD"
    bad = r["grades"][-1]
    assert bad["grade"] is None and "ROIC" in bad["error"]
    assert [e["ticker"] for e in r["errors"]] == ["BAD"]


def test_accepts_string_and_dedups(monkeypatch):
    seen = []

    def _fake(tk, *a, **k):
        seen.append(tk)
        return {"ticker": tk, "composite": 80.0, "grade": "B+", "integrity": {}}

    monkeypatch.setattr(C, "compounder_score", _fake)
    r = C.compounder_score_batch("NVDA, nvda  AZO")
    assert r["count"] == 2 and sorted(seen) == ["AZO", "NVDA"]   # deduped, upper-cased


def test_empty_is_handled():
    r = C.compounder_score_batch([])
    assert r["ok"] is False and r["grades"] == []


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
