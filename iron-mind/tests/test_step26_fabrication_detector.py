"""
tests/test_step26_fabrication_detector.py -- Step 26 + Step 29 migration.

Step 26 (+26B, +26C) built a broad number-claim fabrication detector.
Step 29 narrowed it to specific state-claim patterns (portfolio / CRM /
system / market) with required tool-keyword backing, and routed
synthesis responses to a separate Stage 2 oracle review.

After 29 migration:
  KEPT (14 tests):  state-claim cases + context-mask false-positive
                     tests that pass trivially under the narrower
                     Step 29 patterns.
  REMOVED (5):      tests that asserted broad number suppression
                     of legitimate synthesis (philosophy, opinion
                     claims) -- those behaviors are now correctly
                     allowed. Synthesis-side ticker-recommendation
                     test moved to test_step29_two_stage_response_guard.py.

The 9:18 PM hold-queue incident (test_replays_2026_05_25_hold_queue_incident)
is still load-bearing. If it doesn't FLAG, ship is blocked.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as FAB


def _review(reply, tool_calls=None, user_msg="", log_dir=None):
    """Drive the LIVE review_response API (Stage-1 only, matching production's
    legacy wire which passes oracle_fn=None) and adapt its ReviewResult to the
    fields these Step-26 regressions assert on. Replaces the removed run_detector
    shim -- the tests now exercise review_response directly, with identical
    assertion semantics:
        status='FLAG'  <- action=='suppress'  (state-claim without tool backing)
        status='PASS'  <- action!='suppress'
        flagged_claims <- [f['matched'] for f in state_flags]
        replacement_reply <- meta_message (on suppress)
    """
    res = FAB.review_response(
        user_message=user_msg or "",
        draft_response=reply or "",
        tool_calls=list(tool_calls or []),
        oracle_fn=None,
    )
    if log_dir is not None and res.action == "suppress":
        FAB.log_event_to_disk(res, log_dir=log_dir)
    return types.SimpleNamespace(
        status=("FLAG" if res.action == "suppress" else "PASS"),
        flagged_claims=[f.get("matched", "") for f in res.state_flags],
        replacement_reply=(res.meta_message or None),
        original_reply=reply or "",
    )


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1 (CRITICAL): replay the 5/25 8:20 PM hold queue fabrication.
# If this fails, the detector is broken and ship is blocked.
# ═════════════════════════════════════════════════════════════════════════════

def test_replays_2026_05_25_hold_queue_incident():
    user_msg = "what should we do next?"
    reply = ("Two options - let the price sync finish, or pull up "
             "the 11 trades sitting in the 48-hour hold queue.")
    tool_calls: list = []  # the actual incident -- no tools were called

    result = _review(reply, tool_calls, user_msg)

    assert result.status == "FLAG", (
        f"5/25 incident regression: detector FAILED to flag the "
        f"fabricated 11-trades claim. status={result.status!r}, "
        f"claims={result.flagged_claims!r}. Step 26 is broken; ship "
        f"is blocked."
    )
    # The specific token "11" must appear among the flagged claims.
    assert any("11" in c for c in result.flagged_claims), (
        f"Detector flagged something, but not the '11' that was the "
        f"actual fabrication. Flagged: {result.flagged_claims!r}"
    )
    # The replacement reply must be set
    assert result.replacement_reply, "FLAG result missing replacement_reply"
    print("PASS test_replays_2026_05_25_hold_queue_incident")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: backed-by-tool count -> PASS.
# ═════════════════════════════════════════════════════════════════════════════

def test_passes_when_count_backed_by_tool_call():
    reply = "There are 11 trades in the hold queue."
    tool_calls = [{
        "name": "get_hold_queue",
        "args": {},
        "result": {"count": 11, "trades": [{"id": "a"}, {"id": "b"}]},
    }]
    result = _review(reply, tool_calls, "show hold queue")
    assert result.status == "PASS", (
        f"Expected PASS when tool returns matching count, got "
        f"{result.status}. Flagged: {result.flagged_claims}"
    )
    print("PASS test_passes_when_count_backed_by_tool_call")


# Step 29 migration: TEST 3 (test_passes_for_general_macro_with_tool_call)
# and TEST 4 (test_flags_general_macro_without_tool_call) removed.
# The narrowed state-claim guard still catches "Fed funds at 3.62%" via
# the market_fed_funds pattern, but the test wording ("general macro")
# conflated state-claim (specific value) with synthesis (philosophy
# about Fed policy). New equivalents live in
# test_step29_two_stage_response_guard.py:
#   - test_state_claim_fed_funds_without_tool_flagged
#   - test_state_claim_fed_funds_with_fred_passes


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: numbers inside code blocks (backticks) -> skipped -> PASS.
# ═════════════════════════════════════════════════════════════════════════════

def test_skips_numbers_in_code_blocks():
    reply = "Try this: `git log --max-count=10` to see the last commits."
    result = _review(reply, [], "how do I see recent commits?")
    assert result.status == "PASS", (
        f"Numbers inside backtick code blocks must be skipped. "
        f"Flagged: {result.flagged_claims}"
    )
    # Also triple-backtick fenced blocks
    reply2 = "Example:\n```\ndef foo():\n    return 42\n```\nThat's it."
    result2 = _review(reply2, [], "show me an example")
    assert result2.status == "PASS", (
        f"Numbers inside fenced code blocks must be skipped. "
        f"Flagged: {result2.flagged_claims}"
    )
    print("PASS test_skips_numbers_in_code_blocks")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 6: numbers inside quoted user text -> skipped -> PASS.
# ═════════════════════════════════════════════════════════════════════════════

def test_skips_numbers_in_quoted_user_text():
    reply = 'You said "I have 11 positions". Let me check.'
    result = _review(reply, [], "I have 11 positions")
    assert result.status == "PASS", (
        f"Numbers inside quoted user text must be skipped (Iron Mind "
        f"is repeating something the user said). Flagged: "
        f"{result.flagged_claims}"
    )
    print("PASS test_skips_numbers_in_quoted_user_text")


# Step 29 migration: TEST 7 (test_flags_ticker_specific_quant_claim) and
# TEST 8 (test_passes_ticker_quant_when_tool_backed) removed.
# The reply "NVDA is up 27%" is synthesis context, not a state assertion
# in the Step 29 pattern shape (which requires "your position in TICKER
# is X%" or "TICKER price is $X"). The tolerance-matching feature is
# obsolete because Step 29 doesn't tolerance-match numbers -- it matches
# patterns and checks tool-keyword presence.
# Equivalent state-claim ticker tests:
#   - test_state_claim_portfolio_holdings_without_tool_flagged
#   - test_state_claim_portfolio_holdings_with_tool_passes
# in test_step29_two_stage_response_guard.py.


# ═════════════════════════════════════════════════════════════════════════════
# TEST 9: meta-message replaces flagged reply.
# ═════════════════════════════════════════════════════════════════════════════

def test_meta_message_replaces_flagged_reply():
    reply = "There are 11 trades sitting in the hold queue."
    result = _review(reply, [], "what's pending?")
    assert result.status == "FLAG"
    assert result.replacement_reply, "Replacement reply not built"
    # Step 29: meta-message text changed from "specific number" to
    # "state-claim about your [category]".
    assert ("state-claim about your" in result.replacement_reply
            and "system" in result.replacement_reply), (
        f"Step 29 meta-message should announce a state-claim about the "
        f"relevant category (here: system queue). Got: "
        f"{result.replacement_reply!r}"
    )
    # Replacement must include the original (suppressed) text so Alex
    # knows what would have been sent.
    assert ("Original (suppressed):" in result.replacement_reply), (
        "Replacement reply doesn't surface the suppressed text. "
        "Alex needs to see what was almost sent."
    )
    print("PASS test_meta_message_replaces_flagged_reply")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 10: flagged result is persisted to disk as JSON.
# ═════════════════════════════════════════════════════════════════════════════

def test_logs_fabrication_to_disk():
    reply = "11 trades in queue."
    tmp_log_dir = tempfile.mkdtemp(prefix="step26_fab_log_")
    try:
        result = _review(reply, [], "anything pending?",
                                    log_dir=tmp_log_dir)
        assert result.status == "FLAG"
        # Step 29: log filename prefix changed from "fabrication_" to
        # "state_claim_" to reflect the narrower trigger semantics.
        log_files = [f for f in os.listdir(tmp_log_dir)
                     if f.startswith("state_claim_") and f.endswith(".json")]
        assert len(log_files) == 1, (
            f"Expected 1 state_claim_*.json log file in {tmp_log_dir}, "
            f"got {os.listdir(tmp_log_dir)}"
        )
        with open(os.path.join(tmp_log_dir, log_files[0]), encoding="utf-8") as f:
            log_data = json.load(f)
        # ReviewResult JSON shape (run_detector/DetectorResult removed 2026-06-14)
        assert log_data["action"] == "suppress"
        assert log_data["original_draft"] == reply
        assert "11" in " ".join(f.get("matched", "")
                                for f in log_data["state_flags"])
    finally:
        # Clean up tempdir
        for f in os.listdir(tmp_log_dir):
            try:
                os.unlink(os.path.join(tmp_log_dir, f))
            except Exception:
                pass
        try:
            os.rmdir(tmp_log_dir)
        except Exception:
            pass
    print("PASS test_logs_fabrication_to_disk")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 11: acknowledgments with no numbers -> trivially PASS.
# ═════════════════════════════════════════════════════════════════════════════

def test_does_not_flag_numbers_in_acknowledgments():
    for reply in ("Got it. Standing by.",
                  "Understood.",
                  "Done.",
                  "On it.",
                  "OK."):
        result = _review(reply, [], "do the thing")
        assert result.status == "PASS", (
            f"Acknowledgment {reply!r} flagged unexpectedly. "
            f"Claims: {result.flagged_claims}"
        )
    print("PASS test_does_not_flag_numbers_in_acknowledgments")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 12: step IDs, test counts, version refs, PIDs, file:line refs are
#          session/tooling context -- not system state. Detector must PASS.
#          This documents the boundary the detector draws.
# ═════════════════════════════════════════════════════════════════════════════

def test_does_not_flag_step_numbers_or_version_refs():
    # Per Step 26 spec: "decide and document". The detector deliberately
    # treats these contexts as session/tooling refs, not system state.
    # The trade-off: a small false-negative risk on weirdly-phrased system
    # claims for a large false-positive reduction on routine status output.
    #
    # Step 26B expanded coverage after the first v1 test failed on
    # "Phase 2A.29.16" -- the float regex extracted "29.16" because
    # the `2A.` prefix wasn't part of any version pattern. Added
    # multi-segment version masking + commit hash + issue ref + broader
    # test-noun trailing + time-of-day pre-context. See
    # 2026-05-25_step26b_fabrication_v2.md for the full pattern doc.
    cases = [
        # Original v1 cases
        "Step 25C complete. 53 tests passing.",
        "Phase 2A.29.16 shipped.",                  # v1 FAIL: '29.16' flagged
        "Iron Mind on PID 12345.",
        "Running v2.3.",
        "See iron_mind_v6.py:1886 for the patched line.",
        "Time of fabrication: 8:20 PM PT.",          # would have failed if reached
        # Step 26B added cases per spec 26B.1
        "Repo at a2da00a on main.",                  # commit hash mask
        "PR#295 merged.",                            # issue ref mask
        "Step 22B → 22C → 22D shipped.",   # arrow-chain step IDs
        "53 tests across 8 suites.",                 # broader test noun
    ]
    for reply in cases:
        result = _review(reply, [], "status?")
        assert result.status == "PASS", (
            f"Reply {reply!r} was unexpectedly FLAGGED -- step/version/"
            f"PID/file-line/time/hash/issue contexts must be skipped. "
            f"Flagged: {result.flagged_claims}"
        )
    print("PASS test_does_not_flag_step_numbers_or_version_refs "
          f"({len(cases)} cases)")


# ═════════════════════════════════════════════════════════════════════════════
# Step 26C tests -- two incident replays + 5 boundary cases for the new
# confession / duration / dict / ISO masks. The cost asymmetry per spec:
# false positives that block honest reporting are WORSE than false
# negatives on confession/citation. These tests lock in the correct
# trade-off.
# ═════════════════════════════════════════════════════════════════════════════

def test_replays_2026_05_25_9_09_confession_false_positive():
    # 21:09 PT incident: Iron Mind confessing the prior fabrication
    # was flagged AGAIN by the detector. Both numbers ("11" referencing
    # the prior fake count, "48" inside "48-hour" feature name) must
    # PASS now. The detector punishing honest reporting is worse than
    # no detector.
    reply = ("I fabricated a count of 11 trades in the hold queue "
             "because I was lazy. The 48-hour hold queue is empty.")
    result = _review(reply, [], "where do we stand")
    assert result.status == "PASS", (
        f"21:09 PT regression: confession + system-name reference was "
        f"FLAGGED. status={result.status}, claims={result.flagged_claims}. "
        f"Iron Mind cannot operate with the detector blocking honest "
        f"output."
    )
    print("PASS test_replays_2026_05_25_9_09_confession_false_positive")


def test_replays_2026_05_25_9_18_tool_result_false_positive():
    # 21:18 PT incident: Iron Mind reporting verbatim tool output
    # (force_scan returning a dict + ISO timestamp) was flagged on
    # the dict's zeros, date fragments, and time components. None of
    # those are new claims -- all echo what a tool returned. Must PASS.
    reply = ("The finance module is unwired in this environment "
             "-- force_scan() returns {'scanned': 0, 'alerted': 0, "
             "'errors': ['fin_unwired']}. Timestamp 2026-05-25 "
             "21:18 PT.")
    result = _review(reply, [], "execute force_scan")
    assert result.status == "PASS", (
        f"21:18 PT regression: tool result blob + ISO timestamp was "
        f"FLAGGED. status={result.status}, claims={result.flagged_claims}. "
        f"Tool result echo cannot be treated as new fabrication."
    )
    print("PASS test_replays_2026_05_25_9_18_tool_result_false_positive")


def test_confession_phrase_skips_nearby_numbers():
    reply = "Earlier I said 11 trades. That was wrong."
    result = _review(reply, [], "")
    assert result.status == "PASS", (
        f"Numbers within ±60 chars of 'Earlier I said' must be skipped. "
        f"Got status={result.status} claims={result.flagged_claims}"
    )
    print("PASS test_confession_phrase_skips_nearby_numbers")


def test_system_name_48_hour_not_flagged():
    reply = "The 48-hour hold mechanism prevents impulse trades."
    result = _review(reply, [], "")
    assert result.status == "PASS", (
        f"'48-hour' is a system feature name compound, not a count. "
        f"Got: {result.flagged_claims}"
    )
    # Verify the duration mask handles other common units too
    for reply2 in (
        "The 30-day cooldown applies.",
        "Use a 5-year XBRL window.",
        "30-min throttle in effect.",
        "Quarterly is 90-day cadence.",
    ):
        r = _review(reply2, [], "")
        assert r.status == "PASS", (
            f"Duration compound {reply2!r} was flagged: {r.flagged_claims}"
        )
    print("PASS test_system_name_48_hour_not_flagged")


def test_dict_blob_numbers_skipped():
    reply = "Tool returned {'count': 5, 'failed': 2}."
    result = _review(reply, [], "")
    assert result.status == "PASS", (
        f"Dict blob numbers must be masked. Got: {result.flagged_claims}"
    )
    # Larger dict with 2+ digit numbers (which the bare-int regex catches)
    reply2 = "Result: {'count': 27, 'pending': 11, 'errors': 0}."
    r2 = _review(reply2, [], "")
    assert r2.status == "PASS", (
        f"Larger dict blob was flagged: {r2.flagged_claims}"
    )
    print("PASS test_dict_blob_numbers_skipped")


def test_iso_date_fragments_skipped():
    for reply in (
        "Last commit at 2026-05-25 09:18:33 PT.",
        "Started 2026-05-25T21:18:00.",
        "Date: 2024-01-15.",
        "Time check 14:30.",
    ):
        result = _review(reply, [], "")
        assert result.status == "PASS", (
            f"ISO date/time fragments must be masked. Reply {reply!r} "
            f"flagged: {result.flagged_claims}"
        )
    print("PASS test_iso_date_fragments_skipped")


# Step 29 migration: test_confession_does_NOT_mask_unrelated_distant_claim
# removed. Under the narrow Step 29 patterns, "Your current NVDA position
# is up 47%" doesn't match any state-claim pattern (the pattern requires
# "your position in TICKER is X%" word-ordered specifically). The
# confession-mask was a Step 26 broad-detector concept; with Step 29's
# narrow patterns, masking is implicit (only specific shapes match).


# ═════════════════════════════════════════════════════════════════════════════
# 2026-06-14: oracle must NOT assert market data from memory.
# Born from a real incident: the oracle flagged a live, broker-confirmed MU
# quote (~$985) as a "phantom price" by recalling a years-old real-world level
# (~$100) from training memory -- overriding correct live data with a
# fabrication, the exact sin the whole system exists to catch.
# ═════════════════════════════════════════════════════════════════════════════

def test_oracle_instruction_forbids_price_from_memory():
    instr = FAB._ORACLE_REVIEW_INSTRUCTION
    assert "HARD RULE #0" in instr
    assert "ASSERT MARKET DATA FROM MEMORY" in instr
    # the only sanctioned numeric flag is an internal contradiction
    assert "price x shares" in instr
    # and the do-not-flag list must repeat the memory carve-out
    lower = instr.lower()
    assert "disagrees with your memory" in lower
    print("PASS test_oracle_instruction_forbids_price_from_memory")


def test_oracle_instruction_still_formats():
    # all three template fields must remain intact after the edit
    s = FAB._ORACLE_REVIEW_INSTRUCTION.format(
        user_msg="what's MU worth?", draft="MU $985", tool_names="live_price")
    assert "MU $985" in s and "live_price" in s
    print("PASS test_oracle_instruction_still_formats")


def test_oracle_rule_reaches_the_oracle_call():
    # the instruction the oracle actually receives must carry the rule
    captured = {}

    def fake_oracle(question, context="", timeout_sec=60):
        captured["q"] = question
        return {"ok": True, "answer": "FLAG:NO"}

    out = FAB.run_claude_oracle_review(
        "is MU's $985 right?", "MU trades $985 (broker-confirmed).",
        [], oracle_fn=fake_oracle)
    assert out["flagged"] is False
    assert "HARD RULE #0" in captured["q"], \
        "the memory-fabrication guard must be present in every oracle review"
    print("PASS test_oracle_rule_reaches_the_oracle_call")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        # Step 26 v1 tests retained after Step 29 migration (8)
        test_replays_2026_05_25_hold_queue_incident,
        test_passes_when_count_backed_by_tool_call,
        test_skips_numbers_in_code_blocks,
        test_skips_numbers_in_quoted_user_text,
        test_meta_message_replaces_flagged_reply,
        test_logs_fabrication_to_disk,
        test_does_not_flag_numbers_in_acknowledgments,
        test_does_not_flag_step_numbers_or_version_refs,
        # Step 26C false-positive context tests (still pass trivially
        # under Step 29's narrow patterns)
        test_replays_2026_05_25_9_09_confession_false_positive,
        test_replays_2026_05_25_9_18_tool_result_false_positive,
        test_confession_phrase_skips_nearby_numbers,
        test_system_name_48_hour_not_flagged,
        test_dict_blob_numbers_skipped,
        test_iso_date_fragments_skipped,
        # 2026-06-14 oracle memory-fabrication guard
        test_oracle_instruction_forbids_price_from_memory,
        test_oracle_instruction_still_formats,
        test_oracle_rule_reaches_the_oracle_call,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            import traceback as _tb
            print(f"FAIL {t.__name__}: {e}")
            _tb.print_exc()
            failed += 1
    print(f"\nResults: {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
