"""
tests/test_step32_ticker_parsing_validation.py -- Step 32 regression suite.

Locks the ticker-parsing validation + debate-mode protection:
  - English words shaped like tickers (USING, AUDIT, PROOF, ...)
    are rejected by is_likely_ticker_not_english
  - Portfolio + watchlist + SEC + index ETF tickers are accepted
  - Debate-mode detection fires on 2+ signals
  - Anti-routing signal detection fires on explicit blockers
  - The exact 2026-05-26 7:48 AM failure case routes to synthesis
    instead of dossier-on-USING
  - Happy-path real-ticker queries are not broken
"""
from __future__ import annotations

import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_ticker_validator_32 as TV


# ═════════════════════════════════════════════════════════════════════════════
# English-word rejection
# ═════════════════════════════════════════════════════════════════════════════

def test_using_word_not_treated_as_ticker():
    """The 2026-05-26 7:48 AM root cause."""
    assert not TV.is_likely_ticker_not_english("USING")
    assert not TV.is_likely_ticker_not_english("using")
    assert not TV.is_likely_ticker_not_english("Using")
    print("PASS test_using_word_not_treated_as_ticker")


def test_audit_word_not_treated_as_ticker():
    assert not TV.is_likely_ticker_not_english("AUDIT")
    assert not TV.is_likely_ticker_not_english("audit")
    print("PASS test_audit_word_not_treated_as_ticker")


def test_proof_word_not_treated_as_ticker():
    assert not TV.is_likely_ticker_not_english("PROOF")
    print("PASS test_proof_word_not_treated_as_ticker")


def test_other_english_words_rejected():
    for word in ("TRUST", "MOATS", "TRADE", "ALPHA", "STAKE",
                 "DEFEND", "REVISE", "ABOUT", "INDEX"):
        assert not TV.is_likely_ticker_not_english(word), (
            f"English word {word!r} should be rejected as a ticker"
        )
    print("PASS test_other_english_words_rejected")


# ═════════════════════════════════════════════════════════════════════════════
# Universe acceptance
# ═════════════════════════════════════════════════════════════════════════════

def test_nvda_is_recognized_as_ticker():
    """Portfolio ticker, also in thesis.json."""
    assert TV.is_likely_ticker_not_english("NVDA")
    assert TV.is_likely_ticker_not_english("nvda")
    print("PASS test_nvda_is_recognized_as_ticker")


def test_avuv_recognized_as_portfolio_ticker():
    """AVUV is in portfolio.json (small-cap value ETF holding)."""
    assert TV.is_likely_ticker_not_english("AVUV")
    print("PASS test_avuv_recognized_as_portfolio_ticker")


def test_index_etfs_recognized():
    """Hardcoded INDEX_ETFS list should pass even if not in portfolio."""
    for sym in ("SPY", "QQQ", "VTI", "IBIT"):
        assert TV.is_likely_ticker_not_english(sym), (
            f"index ETF {sym} should pass"
        )
    print("PASS test_index_etfs_recognized")


# ═════════════════════════════════════════════════════════════════════════════
# Rejection edge cases
# ═════════════════════════════════════════════════════════════════════════════

def test_unknown_random_letters_not_ticker():
    """Random uppercase strings that aren't real tickers should fail."""
    # ZZZZZ is not in any universe (portfolio/thesis/watchlist/index/SEC)
    assert not TV.is_likely_ticker_not_english("ZZZZZ")
    print("PASS test_unknown_random_letters_not_ticker")


def test_empty_and_invalid_inputs_rejected():
    assert not TV.is_likely_ticker_not_english("")
    assert not TV.is_likely_ticker_not_english(None)
    assert not TV.is_likely_ticker_not_english("TOOLONG")  # 7 chars
    print("PASS test_empty_and_invalid_inputs_rejected")


# ═════════════════════════════════════════════════════════════════════════════
# Debate-mode detection
# ═════════════════════════════════════════════════════════════════════════════

def test_debate_mode_detected_in_typical_message():
    msg = ("defend or revise your position on AVUV. "
           "Your reasoning, no quantitative scan.")
    assert TV.is_debate_mode(msg), (
        f"debate signals should be detected in {msg!r}"
    )
    print("PASS test_debate_mode_detected_in_typical_message")


def test_simple_ticker_query_not_debate_mode():
    """Routine ticker queries should NOT trigger debate mode."""
    for msg in ("show me NVDA dossier",
                 "what's the price of AVGO",
                 "deep dive on MSFT"):
        assert not TV.is_debate_mode(msg), (
            f"plain ticker query incorrectly flagged as debate: {msg!r}"
        )
    print("PASS test_simple_ticker_query_not_debate_mode")


def test_anti_routing_signal_detected():
    for msg in ("No /proof. No scan. Just your reasoning.",
                 "don't run any tools, philosophical question",
                 "just your take, no quantitative"):
        assert TV.message_explicitly_blocks_routing(msg), (
            f"anti-routing signal should be detected: {msg!r}"
        )
    print("PASS test_anti_routing_signal_detected")


# ═════════════════════════════════════════════════════════════════════════════
# The exact failure case
# ═════════════════════════════════════════════════════════════════════════════

def test_2026_05_26_failure_case_routes_to_synthesis():
    """Replay of the 7:48 AM 'evaluate using a different lens' bug.
    The dossier regex would capture USING/AVUV; we need EITHER the
    English-word rejection on USING OR the debate-mode gate to fire."""
    msg = ("evaluate using a different lens. Defend AVUV "
           "philosophical question. No quantitative scan.")

    # Component 1: ticker extraction with validation
    # Simulate the regex from iron_mind_commands.py line 1313
    candidates = re.findall(r"\b[A-Z]{2,5}\b", msg.upper())
    valid = [c for c in candidates
             if TV.is_likely_ticker_not_english(c)]
    # USING must NOT survive validation
    assert "USING" not in valid, (
        f"USING leaked through validation: candidates={candidates!r}, "
        f"valid={valid!r}"
    )
    # AVUV is a real ticker, so it would survive Stage 1 in isolation
    assert "AVUV" in valid, (
        "AVUV should pass validation (it's a real portfolio holding)"
    )

    # Component 2: debate mode OR anti-routing must catch the message
    debate = TV.is_debate_mode(msg)
    anti = TV.message_explicitly_blocks_routing(msg)
    assert debate or anti, (
        f"debate or anti-routing should fire for {msg!r}: "
        f"debate={debate}, anti={anti}"
    )
    # Specifically: this message has 'defend', 'philosophical',
    # 'different lens', 'no quantitative' → multiple signals
    print(f"PASS test_2026_05_26_failure_case_routes_to_synthesis "
          f"(debate={debate}, anti={anti})")


# ═════════════════════════════════════════════════════════════════════════════
# Happy path: real ticker queries still route
# ═════════════════════════════════════════════════════════════════════════════

def test_regression_real_ticker_messages_still_route():
    """Don't break the happy path. Real-ticker messages should still
    yield a valid candidate after Step 32 validation."""
    cases = [
        "/dossier NVDA",
        "show me MU stats",
        "what's AVGO doing today",
        "/quote TSLA",
        "deep dive into GOOGL",
    ]
    for msg in cases:
        candidates = re.findall(r"\b[A-Z]{2,5}\b", msg.upper())
        valid = [c for c in candidates
                 if TV.is_likely_ticker_not_english(c)]
        assert len(valid) >= 1, (
            f"happy-path message lost its ticker: {msg!r} → "
            f"candidates={candidates!r}, valid={valid!r}"
        )
        # The first valid should NOT be in debate mode (it's a query)
        assert not TV.is_debate_mode(msg), (
            f"query message incorrectly flagged as debate: {msg!r}"
        )
    print(f"PASS test_regression_real_ticker_messages_still_route "
          f"({len(cases)} cases)")


def test_mixed_message_keeps_real_ticker_drops_english():
    """'Trust me, what's NVDA looking like?' — TRUST rejected, NVDA kept."""
    msg = "Trust me, what's NVDA looking like?"
    candidates = re.findall(r"\b[A-Z]{2,5}\b", msg.upper())
    valid = [c for c in candidates
             if TV.is_likely_ticker_not_english(c)]
    assert "NVDA" in valid, f"NVDA should pass: {valid!r}"
    assert "TRUST" not in valid, f"TRUST should be rejected: {valid!r}"
    print("PASS test_mixed_message_keeps_real_ticker_drops_english")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_using_word_not_treated_as_ticker,
        test_audit_word_not_treated_as_ticker,
        test_proof_word_not_treated_as_ticker,
        test_other_english_words_rejected,
        test_nvda_is_recognized_as_ticker,
        test_avuv_recognized_as_portfolio_ticker,
        test_index_etfs_recognized,
        test_unknown_random_letters_not_ticker,
        test_empty_and_invalid_inputs_rejected,
        test_debate_mode_detected_in_typical_message,
        test_simple_ticker_query_not_debate_mode,
        test_anti_routing_signal_detected,
        test_2026_05_26_failure_case_routes_to_synthesis,
        test_regression_real_ticker_messages_still_route,
        test_mixed_message_keeps_real_ticker_drops_english,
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
