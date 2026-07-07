"""2026-07-04 — 'stress test yourself' must EXECUTE, not narrate a promise.

Live failure: "Stress test yourself" spent 11 min shipping "I'm going to run the stress
program…" as the answer (the brain can't shell out to run its own suites from a chat turn).
Fix: _is_self_stress_test detects the self-directed intent and the wealth path routes it
straight to the deterministic reliability harness. This pins the detector — it must catch the
self-referent intent and NEVER steal a portfolio/stock audit (which has its own path).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG


def test_detects_self_directed_stress_intent():
    for t in ["Stress test yourself so we can see where you need improvement",
              "stress test yourself", "audit yourself", "check yourself bro", "grade yourself",
              "run a stress test", "run the reliability harness", "where are you lacking",
              "where do you fall short", "how reliable are you", "run a stress program on yourself"]:
        assert TG._is_self_stress_test(t), t


def test_does_not_steal_portfolio_or_stock_audits():
    for t in ["audit my portfolio", "stress test my holdings under a crash",
              "check MU's balance sheet", "grade NVDA", "how's my book",
              "test the new position sizer on my portfolio", "where is the market weak", ""]:
        assert not TG._is_self_stress_test(t), t


def test_the_harness_the_route_calls_returns_a_real_scorecard():
    # The branch calls iron_mind_reliability — confirm that path yields a usable scorecard
    # (the actual work the agent promised but never did).
    import iron_mind_reliability as R
    rep = R.run_reliability(tier="INVARIANT")          # fast, pure, no network
    card = R.format_scorecard(rep)
    assert rep["total"] >= 1 and "RELIABILITY HARNESS" in card.upper()
    assert "**" not in card and "`" not in card         # plain-text (Telegram) aesthetic
