"""2026-06-17 — full best-answer audit fixes (truth + correctness, never trade for speed).

- C1: contraction apostrophes no longer disable the Stage-1 fabrication guard.
- HIGH-2: an unconfirmed irreversible-action claim (sent/placed/created) is caught.
- MED-1: grade-verify failing OPEN -> now fails CLOSED when grades are present.
- H1-engine: per-share reinvestment needs 3+ rows (no single-endpoint band swing).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as F
import iron_mind_telegram as T
import iron_mind_compounder as C


# ---- C1: apostrophe bypass ----
def test_contraction_apostrophes_do_not_disable_state_guard():
    r = F.detect_state_claims("Here's the picture, your portfolio value is $512,300, that's up.", [])
    assert any(x.get("pattern") == "portfolio_total_value" for x in r), \
        "a $ claim between contraction apostrophes MUST still be flagged"


def test_real_double_quoted_echo_still_skipped():
    r = F.detect_state_claims('You asked "is my portfolio value $512,300 today" — checking.', [])
    assert not r, "a genuine double-quoted echo should not be flagged as a fresh claim"


# ---- HIGH-2: action-success gate ----
def test_action_claim_without_tool_is_caught():
    assert T._claimed_action_without_tool("I just sent the estimate to the dealer.", []) is True
    assert T._claimed_action_without_tool("The order was filled at $884.", []) is True
    assert T._claimed_action_without_tool("I created the invoice and the doc number is 1042.", []) is True


def test_action_claim_with_matching_tool_passes():
    calls = [{"name": "mcp__ironmind__ops_send_bmg_portal_estimate", "result": "{}"}]
    assert T._claimed_action_without_tool("I sent the estimate.", calls) is False


def test_future_tense_action_not_flagged():
    assert T._claimed_action_without_tool("I'll send the estimate once you confirm.", []) is False
    assert T._claimed_action_without_tool("I can place that order if you want.", []) is False


# ---- H1-engine: per-share reinvestment needs 3+ rows ----
def test_per_share_needs_three_rows():
    # 2 rows (n=1): a one-time share change must NOT annualize into the metric
    two = [{"revenue": 122e9, "diluted_shares": 11e9},   # shares jumped (split-ish/secondary)
           {"revenue": 100e9, "diluted_shares": 10e9}]
    r2 = C._score_reinvestment(two)
    assert "revenue CAGR" in r2["evidence"] and "buyback" not in r2["evidence"] \
        and "DILUTION" not in r2["evidence"], r2["evidence"]
    # 3 rows (n>=2): per-share adjustment applies
    three = [{"revenue": 121e9, "diluted_shares": 9.0e9},
             {"revenue": 110e9, "diluted_shares": 9.5e9},
             {"revenue": 100e9, "diluted_shares": 10e9}]
    r3 = C._score_reinvestment(three)
    assert "rev/share CAGR" in r3["evidence"], r3["evidence"]


# ---- C2: price-from-memory guard (conservative: only when NO price tool ran) ----
def test_price_from_memory_flagged_only_without_price_tool():
    mem = "NVDA is trading around $884 right now."
    assert F.has_price_assertion(mem) and not F.has_price_bearing_tool([])  # -> would suppress
    # a price quoted AFTER a price-bearing tool is NOT flagged (legit)
    gp = [{"name": "mcp__ironmind__get_portfolio", "result": "{}"}]
    assert F.has_price_bearing_tool(gp)
    # non-price prose never trips
    assert not F.has_price_assertion("Your book is concentrated in AI; consider trimming.")
    assert not F.has_price_assertion("NVDA composite is 94.6, an A+ business.")


def test_soft_grade_unbacked_neutralized_backed_kept():
    clean, done = F.neutralize_unbacked_soft_grades("AMD is a strong A here, I'd add it.", [])
    assert done == ["AMD"] and "strong A here" not in clean
    graded = [{"name": "compounder_score",
               "result": '{"ticker":"NVDA","composite":94.6,"grade":"A+"}'}]
    clean2, done2 = F.neutralize_unbacked_soft_grades("NVDA is a comfortable A+ given the moat.", graded)
    assert done2 == [] and "A+" in clean2     # backed -> untouched
    # ordinary prose with no grade is never touched
    clean3, done3 = F.neutralize_unbacked_soft_grades("NVDA is the best business on the board.", [])
    assert done3 == []


# ---- H3: portfolio-shaped questions route to the tool path (not no-tools memory) ----
def test_portfolio_intent_routes_to_tools():
    for q in ("should I be more concentrated or more diversified right now",
              "talk me out of my biggest bet", "is the AI complex overheating",
              "how diversified am I", "am I too concentrated in semis"):
        _, need = T.claude_first({"system": "x"}, q, [])
        assert need is True, q


def test_pure_chat_stays_no_tools():
    for q in ("how are you doing today", "tell me a joke", "good morning"):
        ans, need = T.claude_first({"system": "x"}, q, [])
        assert need is not True, q


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
