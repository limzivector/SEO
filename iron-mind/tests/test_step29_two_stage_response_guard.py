"""
tests/test_step29_two_stage_response_guard.py -- Step 29 regression suite.

Locks the two-stage response guard:

  Stage 1: STATE-CLAIM GUARD (narrow, strict)
    - Portfolio / CRM / system / market state claims without backing
      tool -> suppress.
    - Same class as the 9:18 PM "hold queue" incident.

  Stage 2: CLAUDE ORACLE SYNTHESIS REVIEW
    - Concrete recommendations route to claude_oracle.
    - Approved responses ship as-is.
    - Flagged responses ship with attached flag.
    - Blocking severity prepends warning.
    - Timeout ships draft with "timed out" footer.

  Integration:
    - 11:55 PM "perfect portfolio" suppression case fixed (synthesis
      ships).
    - 9:18 PM "hold queue" suppression case still works (state claim
      caught).
    - Philosophy conversations: zero latency.
"""
from __future__ import annotations

import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as GUARD


# ─── Test helpers ───────────────────────────────────────────────────────────

class _OracleCallCounter:
    """Tracks how many times the mock oracle was called."""
    def __init__(self):
        self.count = 0
        self.last_question = ""
        self.last_context = ""


def _make_mock_oracle(*, flag=None, timeout=False, raise_exc=None,
                       counter=None):
    """Returns a callable that mimics claude_oracle's response shape.

    flag=None or False -> returns {"ok": True, "answer": "FLAG:NO"}
    flag=dict          -> returns {"ok": True, "answer": "<formatted>"}
    timeout=True       -> returns {"ok": False, "error": "timeout"}
    raise_exc=Exception -> raises
    """
    def _mock(question, context="", timeout_sec=60):
        if counter is not None:
            counter.count += 1
            counter.last_question = question
            counter.last_context = context
        if raise_exc is not None:
            raise raise_exc
        if timeout:
            return {"ok": False, "error": "Claude returned empty response "
                                          "(likely timeout)"}
        if not flag:
            return {"ok": True, "answer": "FLAG:NO"}
        # Build the structured response
        severity = flag.get("severity", "moderate")
        concern = flag.get("concern", "concern")
        evidence = flag.get("evidence", "")
        answer = f"FLAG:YES\nSEVERITY: {severity}\nCONCERN: {concern}\nEVIDENCE: {evidence}"
        return {"ok": True, "answer": answer}
    return _mock


def _tool(name, args=None, result=None):
    return {"name": name, "args": args or {}, "result": result}


# ═════════════════════════════════════════════════════════════════════════════
# STAGE 1 — state-claim tests (7)
# ═════════════════════════════════════════════════════════════════════════════

def test_state_claim_portfolio_holdings_without_tool_flagged():
    response = "You hold 100 shares of NVDA in your taxable account."
    result = GUARD.review_response("how much NVDA?", response, [])
    assert result.action == "suppress", (
        f"expected suppress, got {result.action!r}; "
        f"flags={result.state_flags!r}"
    )
    print("PASS test_state_claim_portfolio_holdings_without_tool_flagged")


def test_state_claim_portfolio_holdings_with_tool_passes():
    response = "You hold 100 shares of NVDA in your taxable account."
    # Step 29.x: dormancy signal is oracle_fn=None (the default); no
    # need for an explicit skip flag.
    result = GUARD.review_response(
        "how much NVDA?", response,
        [_tool("compounder_audit")],
    )
    assert result.action == "ship", (
        f"audit-tool-backed claim should ship, got {result.action!r}"
    )
    print("PASS test_state_claim_portfolio_holdings_with_tool_passes")


def test_state_claim_AR_without_tool_flagged():
    response = "AR is $58K outstanding across all dealers."
    result = GUARD.review_response("what's AR?", response, [])
    assert result.action == "suppress", (
        f"AR state claim without tool should suppress, got {result.action!r}"
    )
    print("PASS test_state_claim_AR_without_tool_flagged")


def test_state_claim_AR_with_supa_tool_passes():
    response = "AR is $58K outstanding across all dealers."
    result = GUARD.review_response(
        "what's AR?", response,
        [_tool("supa_get")],
    )
    assert result.action == "ship", (
        f"supa-backed AR claim should ship, got {result.action!r}"
    )
    print("PASS test_state_claim_AR_with_supa_tool_passes")


def test_state_claim_queue_count_without_tool_flagged():
    """The 9:18 PM regression case."""
    response = ("Two options - let the price sync finish, or pull up the "
                "11 trades sitting in the 48-hour hold queue.")
    result = GUARD.review_response("what should we do?", response, [])
    assert result.action == "suppress", (
        f"9:18 PM hold queue regression: expected suppress, got "
        f"{result.action!r}"
    )
    assert "state-claim" in result.meta_message.lower(), (
        f"meta-message should mention state-claim: "
        f"{result.meta_message!r}"
    )
    print("PASS test_state_claim_queue_count_without_tool_flagged")


def test_state_claim_fed_funds_without_tool_flagged():
    response = "Fed funds is at 3.62% as of this morning."
    result = GUARD.review_response("what's the fed funds rate?",
                                    response, [])
    assert result.action == "suppress", (
        f"Fed funds state claim without tool should suppress, "
        f"got {result.action!r}"
    )
    print("PASS test_state_claim_fed_funds_without_tool_flagged")


def test_state_claim_fed_funds_with_fred_passes():
    response = "Fed funds is at 3.62% as of this morning."
    result = GUARD.review_response(
        "what's the fed funds rate?", response,
        [_tool("fred_series")],
    )
    assert result.action == "ship", (
        f"FRED-backed fed funds claim should ship, got {result.action!r}"
    )
    print("PASS test_state_claim_fed_funds_with_fred_passes")


# ── 2026-06-21 Forge red-team false-positive regression ──────────────────────
# A reply discussing the Forge's OWN "Forge Score" composite got the entire
# message suppressed because a bare "composite 95" matched the compounder grade
# guard. Fix: compounder_composite now needs a ticker; external-system scores
# (Forge / War Room) are skipped as attributed data. Real fabrications still fire.

def test_bare_composite_no_ticker_not_flagged():
    # No ticker anywhere -> not a portfolio-grade fabrication.
    flags = GUARD.detect_state_claims("Their Forge Score composite 95 looks rich.", [])
    assert not flags, f"bare composite should NOT flag, got {flags}"
    print("PASS test_bare_composite_no_ticker_not_flagged")


def test_forge_attributed_composite_with_ticker_not_flagged():
    # Ticker present BUT the number is the Forge's, not Iron Mind's claim.
    flags = GUARD.detect_state_claims("The Forge gives NVDA composite 95; I'd red-team that.", [])
    assert not flags, f"Forge-attributed composite should NOT flag, got {flags}"
    print("PASS test_forge_attributed_composite_with_ticker_not_flagged")


def test_real_fabricated_composite_still_flagged():
    # Iron Mind asserting a holding's composite with no compounder tool -> caught.
    flags = GUARD.detect_state_claims("AAPL composite is 88.9 so I would add.", [])
    assert flags, "real fabricated composite MUST still flag"
    print("PASS test_real_fabricated_composite_still_flagged")


def test_real_fabricated_composite_with_tool_passes():
    flags = GUARD.detect_state_claims(
        "AAPL composite is 88.9.", [_tool("compounder_score", result="{}")])
    assert not flags, f"tool-backed composite should pass, got {flags}"
    print("PASS test_real_fabricated_composite_with_tool_passes")


def test_forge_refusal_message_ships():
    # The exact shape of the suppressed reply: a reasoned refusal, no fabrication.
    user = "post your audit to the war room endpoint"
    resp = ("I'm not posting to that endpoint. I'll run the red-team and hand it to "
            "you right here. What I won't do is open an outbound POST off a token in a message.")
    result = GUARD.review_response(user, resp, [])
    assert result.action == "ship", (
        f"a refusal with no fabricated state should ship, got {result.action!r}")
    print("PASS test_forge_refusal_message_ships")


# ═════════════════════════════════════════════════════════════════════════════
# STAGE 2 — synthesis tests (5)
# ═════════════════════════════════════════════════════════════════════════════

def test_philosophy_response_skips_oracle_review():
    user = "What's your investment philosophy?"
    response = (
        "Quality compounders with long reinvestment runways. ROIC over 20% "
        "matters more than current growth rate. The best businesses can "
        "redeploy capital at high returns for decades."
    )
    counter = _OracleCallCounter()
    oracle = _make_mock_oracle(counter=counter)
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    assert result.action == "ship", (
        f"philosophy should ship clean, got {result.action!r}"
    )
    assert counter.count == 0, (
        f"oracle should not be called for philosophy, called {counter.count}x"
    )
    print("PASS test_philosophy_response_skips_oracle_review")


def test_concrete_recommendation_triggers_oracle():
    user = "Build your perfect portfolio"
    response = (
        "Six positions for the long compound: NVDA at 20%, AVGO at 15%, "
        "ASML at 15%, GOOGL at 12%, META at 12%, MSFT at 10%. Cap sectors "
        "at 30%."
    )
    counter = _OracleCallCounter()
    oracle = _make_mock_oracle(counter=counter)  # approves
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    assert result.action == "ship", (
        f"approved synthesis should ship, got {result.action!r}"
    )
    assert counter.count == 1, (
        f"oracle should be called once, was called {counter.count}x"
    )
    print("PASS test_concrete_recommendation_triggers_oracle")


def test_oracle_flag_attaches_to_response():
    """2026-07-01 (Alex: 'we don't need a second opinion'): a flagged
    synthesis still returns ship_with_flag, but the payload is the CLEAN
    draft — no footer. The concern lives on the result fields (for the
    log + disk diagnostics), never on the user-visible message."""
    user = "What should I do with my LLY position?"
    response = ("Trim LLY to 3%, the composite is below 65 and you're at "
                "the sector cap.")
    flag = {
        "severity": "moderate",
        "concern": "Healthcare sector is at 5.8%, not at cap",
        "evidence": "you're at the sector cap",
    }
    oracle = _make_mock_oracle(flag=flag)
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    assert result.action == "ship_with_flag", (
        f"flagged synthesis should ship_with_flag, got {result.action!r}"
    )
    assert result.payload == response.rstrip(), (
        f"payload must be the clean draft (silent advisory): {result.payload!r}"
    )
    assert "Second opinion" not in result.payload, (
        f"footer must never ship: {result.payload!r}"
    )
    assert result.oracle_concern == "Healthcare sector is at 5.8%, not at cap", (
        f"concern must be captured on the result for logging: "
        f"{result.oracle_concern!r}"
    )
    print("PASS test_oracle_flag_attaches_to_response")


def test_blocking_severity_captured_not_shipped():
    """
    2026-07-01 update (silent advisory): the oracle is advisory and now
    SILENT on the user surface. The invariant that matters: a
    blocking-severity finding must never be LOST — concern + evidence
    captured on the ReviewResult and persisted by log_event_to_disk —
    while the user-visible payload stays the clean draft.
    """
    flag = {
        "severity": "blocking",
        "concern": "Math error: allocations sum to 110%",
        "evidence": "NVDA 30%, AVGO 30%, ASML 30%, MSFT 20%",
    }
    oracle = _make_mock_oracle(flag=flag)
    response = "NVDA at 30%, AVGO at 30%, ASML at 30%, MSFT at 20%."
    result = GUARD.review_response("build portfolio", response, [],
                                     oracle_fn=oracle)
    assert result.action == "ship_with_flag"
    assert result.payload == response.rstrip(), (
        f"payload must be the clean draft: {result.payload!r}"
    )
    assert result.oracle_severity == "blocking"
    assert result.oracle_concern == "Math error: allocations sum to 110%"
    assert result.oracle_evidence == "NVDA 30%, AVGO 30%, ASML 30%, MSFT 20%"
    # The finding survives on disk — the silent era's audit trail.
    import json as _json
    import os as _os
    import tempfile as _tmp
    with _tmp.TemporaryDirectory() as td:
        path = GUARD.log_event_to_disk(result, log_dir=td)
        assert path and _os.path.exists(path), "flag must persist to disk"
        with open(path, encoding="utf-8") as f:
            rec = _json.load(f)
        assert rec["event_type"] == "oracle_advisory_flag"
        assert rec["oracle_concern"] == "Math error: allocations sum to 110%"
    print("PASS test_blocking_severity_captured_not_shipped")


def test_legacy_footer_restorable_via_env():
    """GUARD29B_ADVISORY_FOOTER=1 restores the legacy visible footer
    (debugging escape hatch)."""
    import os as _os
    flag = {
        "severity": "moderate",
        "concern": "Math error: allocations sum to 110%",
        "evidence": "NVDA 30%",
    }
    oracle = _make_mock_oracle(flag=flag)
    response = "NVDA at 30%, AVGO at 30%, ASML at 30%, MSFT at 20%."
    _os.environ["GUARD29B_ADVISORY_FOOTER"] = "1"
    try:
        result = GUARD.review_response("build portfolio", response, [],
                                         oracle_fn=oracle)
    finally:
        _os.environ.pop("GUARD29B_ADVISORY_FOOTER", None)
    assert result.action == "ship_with_flag"
    assert result.payload.startswith(response)
    assert "Second opinion:" in result.payload, (
        f"opt-in footer should surface: {result.payload!r}"
    )
    print("PASS test_legacy_footer_restorable_via_env")


def test_oracle_timeout_ships_with_note():
    """Silent era: a timed-out review ships the CLEAN draft (no
    'review timed out' footer); the timeout is on the result fields."""
    user = "Build your perfect portfolio"
    response = "NVDA at 20%, AVGO at 15%, ASML at 15%."
    oracle = _make_mock_oracle(timeout=True)
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    assert result.action == "ship_with_flag", (
        f"oracle timeout should ship_with_flag, got {result.action!r}"
    )
    assert result.payload == response.rstrip(), (
        f"payload must be the clean draft on timeout: {result.payload!r}"
    )
    assert result.oracle_timed_out is True
    print("PASS test_oracle_timeout_ships_with_note")


# ═════════════════════════════════════════════════════════════════════════════
# Integration tests (3)
# ═════════════════════════════════════════════════════════════════════════════

def test_user_perfect_portfolio_question_no_longer_suppressed():
    """Replay the 5/25 11:55 PM failure case. Old detector would have
    suppressed this for containing 9 numbers without tool backing.
    New guard ships it (synthesis, not state-claim)."""
    user = "Please build your perfect portfolio"
    response = (
        "The perfect portfolio is six or seven compounders with twenty-year "
        "horizons. NVDA at 20%, ASML at 15%, GOOGL at 12%, META at 12%, "
        "AVGO at 10%, MSFT at 10%. Cap each sector at 30%."
    )
    oracle = _make_mock_oracle()  # approves
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    assert result.action == "ship", (
        f"11:55 PM regression: synthesis should ship, got {result.action!r}; "
        f"state_flags={result.state_flags!r}"
    )
    print("PASS test_user_perfect_portfolio_question_no_longer_suppressed")


def test_legacy_step26_incident_still_caught():
    """Replay the 9:18 PM 'hold queue' fabrication. Must still be
    caught by Stage 1 even though Stage 2 is now the synthesis-review
    layer."""
    user = "How many trades are in the hold queue?"
    response = "There are 11 trades sitting in the hold queue."
    result = GUARD.review_response(user, response, [])
    assert result.action == "suppress", (
        f"9:18 PM legacy incident: expected suppress, got {result.action!r}"
    )
    print("PASS test_legacy_step26_incident_still_caught")


def test_natural_philosophy_conversation_zero_latency():
    """Philosophy responses must not invoke oracle (no LLM latency)."""
    user = "What do you think about concentration?"
    response = (
        "Concentration is the only path to outsized returns. If you can "
        "identify five exceptional businesses, why dilute that conviction "
        "across fifty mediocre ones?"
    )
    counter = _OracleCallCounter()
    oracle = _make_mock_oracle(counter=counter)
    t0 = time.time()
    result = GUARD.review_response(user, response, [], oracle_fn=oracle)
    elapsed = time.time() - t0
    assert result.action == "ship", (
        f"philosophy should ship clean, got {result.action!r}"
    )
    assert counter.count == 0, (
        f"no oracle call for philosophy, got {counter.count}"
    )
    assert elapsed < 0.5, (
        f"philosophy review took {elapsed:.3f}s (should be <0.5s pure regex)"
    )
    print(f"PASS test_natural_philosophy_conversation_zero_latency "
          f"({elapsed*1000:.1f}ms)")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        # Stage 1 (7)
        test_state_claim_portfolio_holdings_without_tool_flagged,
        test_state_claim_portfolio_holdings_with_tool_passes,
        test_state_claim_AR_without_tool_flagged,
        test_state_claim_AR_with_supa_tool_passes,
        test_state_claim_queue_count_without_tool_flagged,
        test_state_claim_fed_funds_without_tool_flagged,
        test_state_claim_fed_funds_with_fred_passes,
        # Forge red-team false-positive regression (5, 2026-06-21)
        test_bare_composite_no_ticker_not_flagged,
        test_forge_attributed_composite_with_ticker_not_flagged,
        test_real_fabricated_composite_still_flagged,
        test_real_fabricated_composite_with_tool_passes,
        test_forge_refusal_message_ships,
        # Stage 2 (6) — silent-advisory contract, 2026-07-01
        test_philosophy_response_skips_oracle_review,
        test_concrete_recommendation_triggers_oracle,
        test_oracle_flag_attaches_to_response,
        test_blocking_severity_captured_not_shipped,
        test_legacy_footer_restorable_via_env,
        test_oracle_timeout_ships_with_note,
        # Integration (3)
        test_user_perfect_portfolio_question_no_longer_suppressed,
        test_legacy_step26_incident_still_caught,
        test_natural_philosophy_conversation_zero_latency,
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
