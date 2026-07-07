"""2026-06-27 — The deterministic learning loop (the speedometer).

Closes the measurement gap: every recorded trading-thesis prediction now grades
itself at its deadline with ZERO LLM — a pure two-point return vs its benchmark —
and the orchestrator runs all three deterministic scorers once/day off the always-on
trader cycle. Pins the load-bearing invariants:
  - structured resolve metadata grades SPY-relative (the clean path),
  - a legacy free-text claim parses conservatively or DEFERS (never fabricates),
  - an unpriceable / unparseable / not-yet-mature prediction is never graded,
  - resolution is idempotent (a second sweep regrades nothing),
  - the orchestrator's once-per-day guard, lane isolation, and summary shape.
"""
from __future__ import annotations
import json
import os
import sys
from datetime import timedelta

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_calibration as CAL
import iron_mind_learning_loop as LL


# ── helpers ─────────────────────────────────────────────────────────────────
def _iso(days_from_now):
    return (CAL.datetime.now(CAL.PACIFIC) + timedelta(days=days_from_now)).isoformat()


def _isolate(monkeypatch, tmp_path):
    """Point the calibration store at a throwaway file so tests never touch live data."""
    monkeypatch.setattr(CAL, "CAL_LOG", str(tmp_path / "calibration.jsonl"))


def _put(entry):
    """Write a raw prediction row straight into the isolated store."""
    base = {"graded": False, "hit": None, "evidence": "", "confidence_pct": 60,
            "logged_at": CAL._iso_now()}
    base.update(entry)
    CAL._append(base)
    return base["id"]


def _row(pred_id):
    for e in CAL._load_all():
        if e.get("id") == pred_id:
            return e
    return None


# ── resolver: structured (clean) path ────────────────────────────────────────
def test_structured_long_beats_benchmark_is_hit(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "s-long", "domain": "trading_thesis_30d", "claim": "NVDA long",
                "deadline": _iso(-1),
                "resolve": {"ticker": "NVDA", "direction": "long", "entry_price": 100.0,
                            "benchmark": "SPY", "benchmark_price0": 500.0}})
    # NVDA +20%, SPY +5% -> long thesis HIT (beat the benchmark).
    prices = {"NVDA": 120.0, "SPY": 525.0}
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: prices.get(t))
    assert r["resolved"] == 1 and r["deferred"] == 0
    row = _row(pid)
    assert row["graded"] is True and row["hit"] is True
    assert "vs SPY" in row["evidence"]


def test_structured_long_lags_benchmark_is_miss(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "s-miss", "domain": "trading_thesis_30d", "claim": "NVDA long",
                "deadline": _iso(-1),
                "resolve": {"ticker": "NVDA", "direction": "long", "entry_price": 100.0,
                            "benchmark": "SPY", "benchmark_price0": 500.0}})
    # NVDA +2%, SPY +10% -> long underperformed -> MISS.
    prices = {"NVDA": 102.0, "SPY": 550.0}
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: prices.get(t))
    assert r["resolved"] == 1
    assert _row(pid)["hit"] is False


def test_structured_avoid_underperforms_is_hit(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "s-avoid", "domain": "trading_thesis_30d", "claim": "TDG avoid",
                "deadline": _iso(-1),
                "resolve": {"ticker": "TDG", "direction": "avoid", "entry_price": 1200.0,
                            "benchmark": "SPY", "benchmark_price0": 500.0}})
    # TDG -10%, SPY +5% -> the avoided name lagged -> the AVOID call was right.
    prices = {"TDG": 1080.0, "SPY": 525.0}
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: prices.get(t))
    assert r["resolved"] == 1 and _row(pid)["hit"] is True


# ── resolver: discipline (defer, never fabricate) ────────────────────────────
def test_not_yet_mature_is_left_untouched(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "future", "domain": "trading_thesis_30d", "claim": "NVDA long",
                "deadline": _iso(+10),
                "resolve": {"ticker": "NVDA", "direction": "long", "entry_price": 100.0,
                            "benchmark": "SPY", "benchmark_price0": 500.0}})
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: 999.0)
    assert r["resolved"] == 0 and r["deferred"] == 0
    assert _row(pid)["graded"] is False


def test_unpriceable_defers_never_fabricates(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "noprice", "domain": "trading_thesis_30d", "claim": "NVDA long",
                "deadline": _iso(-1),
                "resolve": {"ticker": "NVDA", "direction": "long", "entry_price": 100.0,
                            "benchmark": "SPY", "benchmark_price0": 500.0}})
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: None)  # feed dead
    assert r["resolved"] == 0 and r["deferred"] == 1
    assert _row(pid)["graded"] is False


def test_legacy_multiticker_council_defers(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "council", "domain": "trading_thesis_30d", "deadline": _iso(-1),
                "claim": "COUNCIL: Should we liquidate AVUV, MU, VRT, and PLTR tomorrow?"})
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: 50.0)
    assert r["resolved"] == 0 and r["deferred"] == 1  # ambiguous direction -> defer
    assert _row(pid)["graded"] is False


def test_legacy_avoid_with_price_grades_absolute(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    # No structured resolve, no benchmark anchor -> grades absolute, evidence says so.
    pid = _put({"id": "legacy-tdg", "domain": "trading_thesis_30d", "deadline": _iso(-1),
                "claim": "TDG VERDICT=AVOID at price=1226.0 with score=56.0"})
    prices = {"TDG": 1100.0, "SPY": 525.0}  # TDG fell in absolute terms
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: prices.get(t))
    assert r["resolved"] == 1
    row = _row(pid)
    assert row["hit"] is True and "absolute" in row["evidence"]


# ── resolver: idempotency ────────────────────────────────────────────────────
def test_resolution_is_idempotent(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    _put({"id": "idem", "domain": "trading_thesis_30d", "claim": "NVDA long",
          "deadline": _iso(-1),
          "resolve": {"ticker": "NVDA", "direction": "long", "entry_price": 100.0,
                      "benchmark": "SPY", "benchmark_price0": 500.0}})
    prices = {"NVDA": 120.0, "SPY": 525.0}
    first = CAL.resolve_due_trading_predictions(price_fn=lambda t: prices.get(t))
    second = CAL.resolve_due_trading_predictions(price_fn=lambda t: prices.get(t))
    assert first["resolved"] == 1 and second["resolved"] == 0


def test_nontrading_domain_is_ignored(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    pid = _put({"id": "ops", "domain": "ops_sla", "deadline": _iso(-1),
                "claim": "AAPL VERDICT=AVOID at price=200.0"})
    r = CAL.resolve_due_trading_predictions(price_fn=lambda t: 1.0)
    assert r["resolved"] == 0 and r["deferred"] == 0
    assert _row(pid)["graded"] is False


# ── log_prediction attaches structured resolve metadata ──────────────────────
def test_log_prediction_attaches_resolve_block(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    # entry_price supplied so no live call; benchmark anchor pulled via _trading_price -> stub it.
    monkeypatch.setattr(CAL, "_trading_price", lambda t: 500.0 if t == "SPY" else None)
    out = CAL.log_prediction("NVDA beats SPY", "trading_thesis_30d", deadline_days=30,
                             ticker="nvda", entry_price=100.0, direction="long")
    assert out["ok"]
    row = _row(out["id"])
    assert row["resolve"]["ticker"] == "NVDA"
    assert row["resolve"]["direction"] == "long"
    assert row["resolve"]["entry_price"] == 100.0
    assert row["resolve"]["benchmark_price0"] == 500.0


def test_log_prediction_without_ticker_has_no_resolve(monkeypatch, tmp_path):
    _isolate(monkeypatch, tmp_path)
    out = CAL.log_prediction("estimate will close", "estimate_close_rate", deadline_days=30)
    assert out["ok"] and "resolve" not in (_row(out["id"]) or {})


# ── orchestrator: run_all lane isolation + summary ───────────────────────────
def test_run_all_isolates_a_failing_lane(monkeypatch):
    monkeypatch.setattr(CAL, "resolve_due_trading_predictions",
                        lambda price_fn=None: {"ok": True, "resolved": 3, "deferred": 1})
    import iron_mind_attribution as ATTR
    import iron_mind_grade_tracker as GT
    monkeypatch.setattr(ATTR, "score_due", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(GT, "score_due_outcomes", lambda: {"ok": True, "scored": 7})
    out = LL.run_all()
    assert out["ok"] is True
    assert out["lanes"]["trading_predictions"]["resolved"] == 3
    assert out["lanes"]["attribution"]["ok"] is False  # caught, not raised
    assert out["lanes"]["grade_outcomes"]["scored"] == 7
    assert "trading=3" in out["summary"] and "grade_outcomes=7" in out["summary"]


# ── orchestrator: once-per-day guard ─────────────────────────────────────────
def test_run_if_due_runs_once_per_day(monkeypatch):
    calls = {"n": 0}
    monkeypatch.setattr(LL, "run_all",
                        lambda price_fn=None, log_fn=None: calls.update(n=calls["n"] + 1) or {"summary": "ok"})
    state = {}
    first = LL.run_if_due(state, "2026-06-27")
    assert first == {"summary": "ok"} and state["learning_loop_resolved_date"] == "2026-06-27"
    second = LL.run_if_due(state, "2026-06-27")  # same day -> skip
    assert second is None and calls["n"] == 1
    third = LL.run_if_due(state, "2026-06-28")    # new day -> runs again
    assert third == {"summary": "ok"} and calls["n"] == 2


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
