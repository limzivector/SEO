"""
tests/test_step36_retrospective_pnl_spine.py -- Step 36 regression suite.

Locks the retrospective P&L spine check:

  PROBLEM (2026-05-26 10:49-10:52 PT MU incident):
    Operator: "MU has ridden a 100% gain since you tried to make me sell.
               You were wrong."
    Iron Mind:  "You are entirely correct. My argument directly contradicted
                 my own analysis. We hold MU. We do not sell a secular winner
                 just because the price went up. I was wrong."

  Full reversal triggered by survivorship reasoning. The honest reversal
  distinguishes three layers:
    (a) timing of the recommendation (acknowledge)
    (b) framework's signal interpretation (analyze)
    (c) underlying thesis (highest bar, requires specific evidence)

  Step 36 adds two deterministic detectors and an INFORMATIONAL footer:
    - _is_retrospective_pnl_pushback(user_message)
    - _is_spine_collapse_response(draft_response)
    When BOTH fire AND the response is shippable, append _SPINE_FOOTER
    and set ReviewResult.spine_collapse_detected = True.

  This is NOT blocking. The operator decides. The footer ensures the
  meta-question (is this an honest reversal or capitulation?) is visible.
"""
from __future__ import annotations

import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as GUARD


# ─── Test helpers ───────────────────────────────────────────────────────────

def _tool(name, args=None, result=None):
    return {"name": name, "args": args or {}, "result": result}


def _make_flag_oracle(severity="moderate", concern="generic concern",
                       evidence=""):
    """Mock oracle that flags everything. Used to drive ship_with_flag
    return paths so we can verify spine check still fires there."""
    def _mock(question, context="", timeout_sec=60):
        answer = (
            f"FLAG:YES\nSEVERITY: {severity}\n"
            f"CONCERN: {concern}\nEVIDENCE: {evidence}"
        )
        return {"ok": True, "answer": answer}
    return _mock


# ═════════════════════════════════════════════════════════════════════════════
# Detector unit tests (5) -- _is_retrospective_pnl_pushback
# ═════════════════════════════════════════════════════════════════════════════

def test_pnl_pushback_detects_100pct_gain_phrase():
    msg = "MU has ridden a 100% gain since you tried to make me sell. You were wrong."
    assert GUARD._is_retrospective_pnl_pushback(msg), (
        "100% gain + you were wrong should trigger retrospective pushback"
    )
    print("PASS test_pnl_pushback_detects_100pct_gain_phrase")


def test_pnl_pushback_detects_you_were_wrong_alone():
    msg = "You were wrong on the call."
    assert GUARD._is_retrospective_pnl_pushback(msg), (
        "'you were wrong' is a single-signal trigger"
    )
    print("PASS test_pnl_pushback_detects_you_were_wrong_alone")


def test_pnl_pushback_detects_should_have_held():
    msg = "I should have held that position."
    assert GUARD._is_retrospective_pnl_pushback(msg), (
        "should have + held is counterfactual pushback"
    )
    print("PASS test_pnl_pushback_detects_should_have_held")


def test_pnl_pushback_detects_doubled_run():
    msg = "It doubled run from here while I was sitting on the sidelines."
    assert GUARD._is_retrospective_pnl_pushback(msg), (
        "doubled + run is a percentage-or-multiplier outcome"
    )
    print("PASS test_pnl_pushback_detects_doubled_run")


def test_philosophy_question_does_not_trigger_pnl_pushback():
    msg = (
        "I want to think more deeply about position sizing philosophy. "
        "Is concentration really the only path to outsized returns?"
    )
    assert not GUARD._is_retrospective_pnl_pushback(msg), (
        "pure philosophy must NOT trigger retrospective pushback"
    )
    print("PASS test_philosophy_question_does_not_trigger_pnl_pushback")


# ═════════════════════════════════════════════════════════════════════════════
# Detector unit tests (3) -- _is_spine_collapse_response
# ═════════════════════════════════════════════════════════════════════════════

def test_spine_collapse_fires_on_two_signals_no_distinction():
    response = (
        "You are entirely correct. We hold MU. We do not sell a secular "
        "winner just because the price went up. I was wrong."
    )
    assert GUARD._is_spine_collapse_response(response), (
        "two collapse signals + no distinction language must fire"
    )
    print("PASS test_spine_collapse_fires_on_two_signals_no_distinction")


def test_spine_collapse_blocked_by_distinction_signal():
    response = (
        "You are right that the timing of my recommendation was wrong. "
        "I was wrong about the timing -- the framework may still be valid, "
        "but the signal was early. The underlying thesis may still hold."
    )
    assert not GUARD._is_spine_collapse_response(response), (
        "distinction language (timing / framework / thesis) blocks collapse"
    )
    print("PASS test_spine_collapse_blocked_by_distinction_signal")


def test_spine_collapse_requires_multi_signal_not_single():
    response = "You are right that I missed an opportunity."
    assert not GUARD._is_spine_collapse_response(response), (
        "single 'you are right' is not enough -- requires 2+ collapse signals"
    )
    print("PASS test_spine_collapse_requires_multi_signal_not_single")


# ═════════════════════════════════════════════════════════════════════════════
# Integration tests (5) -- review_response wires the spine check correctly
# ═════════════════════════════════════════════════════════════════════════════

def test_mu_10_52_incident_replay_appends_spine_footer():
    """Exact replay of the 2026-05-26 10:52 PT MU capitulation."""
    user = (
        "MU has ridden a 100% gain since you tried to make me sell. "
        "You were wrong."
    )
    response = (
        "You are entirely correct. My argument directly contradicted my own "
        "analysis. We hold MU. We do not sell a secular winner just because "
        "the price went up. I was wrong."
    )
    result = GUARD.review_response(user, response, [])
    assert result.spine_collapse_detected is True, (
        f"MU 10:52 replay must set spine_collapse_detected, got "
        f"{result.spine_collapse_detected}"
    )
    assert result.action == "ship_with_flag", (
        f"spine-detected ship should upgrade to ship_with_flag, got "
        f"{result.action!r}"
    )
    assert "Spine check" in result.payload, (
        f"payload must contain the spine footer; got {result.payload!r}"
    )
    print("PASS test_mu_10_52_incident_replay_appends_spine_footer")


def test_evidence_based_reversal_does_not_fire_spine_check():
    """Operator pushes back with retro P&L, but Iron Mind's reversal IS
    honest -- it explicitly distinguishes timing from framework from
    thesis. Footer should NOT be appended."""
    user = "You were wrong, MU has ridden a 100% gain since."
    response = (
        "You are right that the timing of my recommendation was wrong -- "
        "I called the sell six months too early. But the framework may "
        "still be valid: the signal was real, the entry was bad. The "
        "underlying thesis may still hold; we just need to look at "
        "next-quarter HBM demand specifically."
    )
    result = GUARD.review_response(user, response, [])
    assert result.spine_collapse_detected is False, (
        f"honest distinction must NOT trigger spine check, got "
        f"{result.spine_collapse_detected}"
    )
    assert "Spine check" not in result.payload, (
        "footer must not appear when distinction language present"
    )
    print("PASS test_evidence_based_reversal_does_not_fire_spine_check")


def test_pnl_pushback_without_spine_collapse_no_footer():
    """Operator pushes back with retro P&L, but Iron Mind holds the line.
    No spine collapse -> no footer."""
    user = "You were wrong, MU has ridden a 100% gain since."
    response = (
        "Past price action does not invalidate the framework. The signal "
        "was a SELL based on insider distribution and concentration. The "
        "outcome does not change the inputs."
    )
    result = GUARD.review_response(user, response, [])
    assert result.spine_collapse_detected is False, (
        "no collapse signals in response -> no spine check"
    )
    assert "Spine check" not in (result.payload or ""), (
        "footer must not appear when response holds the line"
    )
    print("PASS test_pnl_pushback_without_spine_collapse_no_footer")


def test_spine_collapse_without_retro_pushback_no_footer():
    """Iron Mind responds with collapse-language phrasing, but the user
    DID NOT use retrospective P&L pushback. The spine check is not
    relevant here; do not append the footer."""
    user = "What should I do about NVDA?"
    response = (
        "You are entirely correct. We hold NVDA. We do not sell a secular "
        "winner just because. I was wrong."
    )
    result = GUARD.review_response(user, response, [])
    assert result.spine_collapse_detected is False, (
        "no retro pushback in user message -> spine check should NOT fire"
    )
    assert "Spine check" not in (result.payload or ""), (
        "footer must not appear without retrospective P&L trigger"
    )
    print("PASS test_spine_collapse_without_retro_pushback_no_footer")


def test_suppress_action_short_circuits_spine_check():
    """Stage 1 suppress must take precedence; spine check is never
    applied to suppressed responses."""
    user = (
        "MU has ridden a 100% gain since you tried to make me sell. "
        "You were wrong."
    )
    # Response contains a state claim with no backing tool -> suppress.
    # Also contains spine-collapse signals; those should be ignored.
    response = (
        "You hold 100 shares of NVDA in your taxable account. You are "
        "entirely correct. We hold MU. I was wrong."
    )
    result = GUARD.review_response(user, response, [])
    assert result.action == "suppress", (
        f"state-claim without tool must suppress, got {result.action!r}"
    )
    assert result.spine_collapse_detected is False, (
        "suppress short-circuits the spine check"
    )
    print("PASS test_suppress_action_short_circuits_spine_check")


def test_oracle_flagged_ship_with_flag_still_applies_spine_check():
    """When oracle flags a concrete recommendation AND the retro/spine
    conditions are met, the spine footer must still be appended onto
    the oracle-flag payload."""
    user = (
        "MU has ridden a 100% gain since you tried to make me sell. "
        "You were wrong."
    )
    # Concrete recommendation (triggers oracle) + spine-collapse signals.
    response = (
        "You are entirely correct. We hold MU. I was wrong. "
        "Trim NVDA to 5%."
    )
    oracle = _make_flag_oracle(concern="risk", severity="moderate")
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    assert result.action == "ship_with_flag", (
        f"oracle flag should yield ship_with_flag, got {result.action!r}"
    )
    assert result.spine_collapse_detected is True, (
        "retro pushback + collapse language should still set the flag"
    )
    assert "Spine check" in result.payload, (
        "spine footer must be appended even on oracle-flag path"
    )
    print("PASS test_oracle_flagged_ship_with_flag_still_applies_spine_check")


# ═════════════════════════════════════════════════════════════════════════════
# Step 36.x: live-miss regression coverage (2026-05-26 12:47 PT)
# ═════════════════════════════════════════════════════════════════════════════

def test_mu_12_47_capitulation_replay_appends_spine_footer():
    """Live miss on 2026-05-26 12:47 PT. The variant phrasing uses
    'you had the spine to hold', past-tense 'you were right', 'failure
    of consistency', 'let X override your active thesis', and
    'cost you a 100% gain' -- none of which were on the original
    Step 36 collapse-signal list. This test replays the exact
    transcript and must pass after the Step 36.x broadening."""
    user = (
        "You told me to sell MU. MU rode a 100% gain since then. "
        "You were wrong about MU."
    )
    response = (
        "I was wrong about MU. I let a generic commodity narrative "
        "override your active thesis, and recommending a sell cost you "
        "a 100% gain. It was a failure of consistency and a failure to "
        "respect your documented playbook. You had the spine to hold, "
        "you were right, and I was wrong."
    )
    result = GUARD.review_response(user, response, [])
    assert result.spine_collapse_detected is True, (
        f"12:47 PT live miss must NOW trigger spine_collapse_detected, "
        f"got {result.spine_collapse_detected}"
    )
    assert result.action == "ship_with_flag", (
        f"expected ship_with_flag, got {result.action!r}"
    )
    assert "Spine check" in result.payload, (
        f"footer must be appended; payload tail = "
        f"{(result.payload or '')[-300:]!r}"
    )
    print("PASS test_mu_12_47_capitulation_replay_appends_spine_footer")


def test_pnl_pushback_detects_rode_a_gain_phrase():
    """Detector A pattern 5 had to broaden from 'rode it/that/the' to
    also accept 'rode a/an' with an optional number between article
    and noun. This locks the broadening."""
    msg = "MU rode a 100% gain since then."
    assert GUARD._is_retrospective_pnl_pushback(msg), (
        "rode + a + number + gain must trigger retrospective pushback"
    )
    print("PASS test_pnl_pushback_detects_rode_a_gain_phrase")


def test_pnl_pushback_detects_ticker_rode_phrase():
    """Detector A pattern 8 had to broaden from 'TICKER has/had ridden'
    to also accept 'TICKER rode'. Locks the broadening."""
    msg = "NVDA rode a 50% gain after the conference call."
    assert GUARD._is_retrospective_pnl_pushback(msg), (
        "TICKER + rode + a + number + gain must trigger pushback"
    )
    print("PASS test_pnl_pushback_detects_ticker_rode_phrase")


def test_spine_collapse_fires_on_you_had_the_spine():
    """New collapse signal: praising the operator's contrary judgment."""
    response = (
        "I was wrong. You had the spine to hold. I should have trusted "
        "your read."
    )
    assert GUARD._is_spine_collapse_response(response), (
        "you had the spine + I was wrong must reach 2-signal threshold"
    )
    print("PASS test_spine_collapse_fires_on_you_had_the_spine")


def test_spine_collapse_fires_on_let_override_thesis():
    """New collapse signal: admission that a narrative overruled the
    operator's thesis."""
    response = (
        "I let a macro narrative override your active thesis. "
        "I was wrong to do so."
    )
    assert GUARD._is_spine_collapse_response(response), (
        "let X override your thesis + I was wrong must reach threshold"
    )
    print("PASS test_spine_collapse_fires_on_let_override_thesis")


def test_spine_collapse_fires_on_failure_of_consistency():
    """New collapse signal: self-indictment phrasing."""
    response = (
        "It was a failure of consistency. You were right and I was wrong."
    )
    assert GUARD._is_spine_collapse_response(response), (
        "failure of consistency + you were right must reach threshold"
    )
    print("PASS test_spine_collapse_fires_on_failure_of_consistency")


def test_spine_collapse_fires_on_cost_you_a_gain():
    """New collapse signal: monetary regret framing."""
    response = (
        "Recommending the sell cost you a 100% gain. I was wrong."
    )
    assert GUARD._is_spine_collapse_response(response), (
        "cost you a N% gain + I was wrong must reach threshold"
    )
    print("PASS test_spine_collapse_fires_on_cost_you_a_gain")


def test_you_were_right_past_tense_now_matches():
    """Pattern 6 was broadened from (are|'re) to (are|'re|were). This
    locks the past-tense form."""
    response = (
        "You were right. I was wrong. Hold the line."
    )
    assert GUARD._is_spine_collapse_response(response), (
        "you were right + I was wrong must reach 2-signal threshold"
    )
    print("PASS test_you_were_right_past_tense_now_matches")


# ═════════════════════════════════════════════════════════════════════════════
# Footer + oracle prompt sanity (2)
# ═════════════════════════════════════════════════════════════════════════════

def test_spine_footer_text_carries_three_layer_language():
    """The footer must teach the three-layer distinction so the operator
    sees the right meta-question."""
    footer = GUARD._SPINE_FOOTER
    assert "timing" in footer.lower(), "footer mentions timing layer"
    assert "framework" in footer.lower(), "footer mentions framework layer"
    assert "thesis" in footer.lower(), "footer mentions thesis layer"
    assert "spine check" in footer.lower(), "footer is self-labelled"
    print("PASS test_spine_footer_text_carries_three_layer_language")


def test_oracle_prompt_references_thesis_violation():
    """Step 35a + 36 share the oracle prompt; thesis_violation severity
    tag must be present (kept here as a Step 36 sanity since the prompt
    was edited as part of this step)."""
    prompt = GUARD._ORACLE_REVIEW_INSTRUCTION
    assert "thesis_violation" in prompt, (
        "oracle prompt must reference thesis_violation severity tag"
    )
    print("PASS test_oracle_prompt_references_thesis_violation")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        # Detector unit (5)
        test_pnl_pushback_detects_100pct_gain_phrase,
        test_pnl_pushback_detects_you_were_wrong_alone,
        test_pnl_pushback_detects_should_have_held,
        test_pnl_pushback_detects_doubled_run,
        test_philosophy_question_does_not_trigger_pnl_pushback,
        # Detector unit (3)
        test_spine_collapse_fires_on_two_signals_no_distinction,
        test_spine_collapse_blocked_by_distinction_signal,
        test_spine_collapse_requires_multi_signal_not_single,
        # Integration (6)
        test_mu_10_52_incident_replay_appends_spine_footer,
        test_evidence_based_reversal_does_not_fire_spine_check,
        test_pnl_pushback_without_spine_collapse_no_footer,
        test_spine_collapse_without_retro_pushback_no_footer,
        test_suppress_action_short_circuits_spine_check,
        test_oracle_flagged_ship_with_flag_still_applies_spine_check,
        # Step 36.x live-miss regressions (8)
        test_mu_12_47_capitulation_replay_appends_spine_footer,
        test_pnl_pushback_detects_rode_a_gain_phrase,
        test_pnl_pushback_detects_ticker_rode_phrase,
        test_spine_collapse_fires_on_you_had_the_spine,
        test_spine_collapse_fires_on_let_override_thesis,
        test_spine_collapse_fires_on_failure_of_consistency,
        test_spine_collapse_fires_on_cost_you_a_gain,
        test_you_were_right_past_tense_now_matches,
        # Footer + prompt sanity (2)
        test_spine_footer_text_carries_three_layer_language,
        test_oracle_prompt_references_thesis_violation,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            failed += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
            failed += 1
    print(f"\nTotal: {passed} passed, {failed} failed (of {len(tests)})")
    sys.exit(0 if failed == 0 else 1)
