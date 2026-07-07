"""
tests/test_gemini_extract_truncation_fix.py
============================================

Bugfix regression suite for the 2026-05-26 1:48 PT Gemini-extract
truncation incident.

Context:
  Path A (agent_chat conversational summary) shipped successfully.
  Path B (background _gemini_extract structured JSON metadata) hit
  json.JSONDecodeError because gemini-2.5-flash truncated the output
  mid-string at char 632 -- the maxOutputTokens=4000 budget did not
  give the model enough room (thinking tokens count against it on
  2.5-flash).
  The Path B failure notification then leaked to Telegram even though
  the operator had already received the actual summary from Path A.

Fix (per operator spec, A + B + D, skip C):
  A. _gemini_extract maxOutputTokens 4000 -> 8192.
  B. All three mode prompts (INVEST_EDU, SIGNAL, SUMMARY/BOTH) now
     include an explicit LENGTH BUDGET section bounding each open
     free-text field and array.
  D. ingest_video_background delegates notification to a new helper
     _notify_for_ingest_result that suppresses Telegram pings for
     errors in _SUPPRESSED_NOTIFY_PREFIXES (currently
     "llm_extraction_failed"). The failure still logs to disk.

No new step number -- this is a bugfix on top of the video ingest
path.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_video as VIDEO


# ─── Test helpers ───────────────────────────────────────────────────────────

class _NotifyCounter:
    """Captures every call to a fake notify_fn so a test can assert
    on the exact sequence of operator-facing messages."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, msg: str):
        self.calls.append(msg)


class _LogCapture:
    """Captures every _LOG call so we can assert disk-log path was used."""

    def __init__(self):
        self.lines: list[str] = []

    def __call__(self, line: str):
        self.lines.append(line)


def _src_text() -> str:
    return Path(VIDEO.__file__).read_text(encoding="utf-8")


# ═════════════════════════════════════════════════════════════════════════════
# 1. maxOutputTokens raised from 4000 to 8192
# ═════════════════════════════════════════════════════════════════════════════

def test_gemini_extract_uses_8k_output_limit():
    """Static-source check that the Gemini payload sets maxOutputTokens
    to 8192 (the new ceiling) and no longer carries the 4000 value
    that produced the 1:48 PT truncation."""
    src = _src_text()

    assert '"maxOutputTokens": 8192' in src, (
        "_gemini_extract must set maxOutputTokens to 8192 after the "
        "2026-05-26 truncation fix"
    )
    assert '"maxOutputTokens": 4000' not in src, (
        "the old 4000 ceiling must be gone -- it caused the live "
        "truncation that this bugfix is correcting"
    )
    print("PASS test_gemini_extract_uses_8k_output_limit")


# ═════════════════════════════════════════════════════════════════════════════
# 2. Each prompt mode caps its open-ended free-text fields
# ═════════════════════════════════════════════════════════════════════════════

def test_prompt_caps_free_text_fields():
    """Static-source check that all three mode prompts carry a LENGTH
    BUDGET section and that every open-ended field includes a max
    char hint. Without these caps the model writes long rationales
    that blow past the 8K ceiling even with the bigger budget."""
    src = _src_text()

    # The header must appear in all three prompts. count("LENGTH BUDGET")
    # is sufficient since each prompt block is a separate string literal.
    budget_count = src.count("LENGTH BUDGET")
    assert budget_count >= 3, (
        f"expected LENGTH BUDGET section in all 3 mode prompts; "
        f"found {budget_count}"
    )

    # The importance_rationale appears in all three modes and was the
    # field that truncated in the live incident. Verify it now carries
    # the max-chars hint.
    rationale_hits = src.count(
        '"importance_rationale": "<1 sentence, max 200 chars>"'
    )
    assert rationale_hits >= 3, (
        f"importance_rationale must carry an explicit max-chars hint "
        f"in all 3 modes; found {rationale_hits}"
    )

    # Verify a representative cap from each mode is present.
    mode_specific_caps = [
        # INVEST_EDU
        "alex_action_items: max 5 items",
        # SIGNAL
        "actionable_signals: max 5 items",
        # SUMMARY / BOTH
        "topic_segments: max 6 items",
    ]
    for needle in mode_specific_caps:
        assert needle in src, (
            f"prompt cap missing: {needle!r}"
        )
    print("PASS test_prompt_caps_free_text_fields")


# ═════════════════════════════════════════════════════════════════════════════
# 3. llm_extraction_failed must NOT double-emit when the primary path
#    has already shipped a summary.
# ═════════════════════════════════════════════════════════════════════════════

def test_json_decode_failure_does_not_double_emit_when_primary_succeeded():
    """When _gemini_extract returns ok=False with error starting
    'llm_extraction_failed', _notify_for_ingest_result must NOT call
    notify_fn (i.e. no Telegram ping). The conversational summary
    has already shipped via the agent loop in v6.py; a follow-on
    failure message is exactly the noise the operator complained
    about at 1:48 PT."""
    counter = _NotifyCounter()
    failing_result = {
        "ok": False,
        "video_id": "PABRAITEST1",
        "url": "https://www.youtube.com/watch?v=PABRAITEST1",
        "title": "Mohnish Pabrai test fixture",
        "mode": "summary",
        "error": (
            "llm_extraction_failed: gemini_extract failed: "
            "json_decode: Unterminated string starting at: "
            "line 12 column 17 (char 632) raw={...}"
        ),
        "transcript_method": "auto_subs",
        "transcript_chars": 18_500,
    }

    outcome = VIDEO._notify_for_ingest_result(failing_result, counter)

    assert outcome == "suppressed_failure", (
        f"expected suppressed_failure, got {outcome!r}"
    )
    assert counter.calls == [], (
        f"notify_fn must NOT be invoked for llm_extraction_failed; "
        f"got {counter.calls!r}"
    )
    print("PASS test_json_decode_failure_does_not_double_emit_"
          "when_primary_succeeded")


# ═════════════════════════════════════════════════════════════════════════════
# 4. The suppressed failure path must still log to disk.
# ═════════════════════════════════════════════════════════════════════════════

def test_json_decode_failure_logs_to_disk_silently():
    """Suppression must not mean silence -- the failure has to land
    in v6.log so future operators can grep for the truncation. Verify
    _LOG is invoked with a line that identifies both the video_id and
    the truncated error tail."""
    log_capture = _LogCapture()
    counter = _NotifyCounter()
    saved_log = VIDEO._LOG
    VIDEO._LOG = log_capture
    try:
        failing_result = {
            "ok": False,
            "video_id": "PABRAITEST2",
            "url": "https://www.youtube.com/watch?v=PABRAITEST2",
            "title": "Pabrai second fixture",
            "mode": "summary",
            "error": (
                "llm_extraction_failed: gemini_extract failed: "
                "json_decode: Unterminated string"
            ),
        }
        outcome = VIDEO._notify_for_ingest_result(failing_result, counter)
    finally:
        VIDEO._LOG = saved_log

    assert outcome == "suppressed_failure"
    assert counter.calls == [], "still must not ping Telegram"
    # Disk log captured at least one line identifying the suppression.
    suppress_lines = [
        L for L in log_capture.lines
        if "suppressed-class" in L or "suppressed_failure" in L
    ]
    assert suppress_lines, (
        f"expected a 'suppressed-class' line in _LOG output; got "
        f"{log_capture.lines!r}"
    )
    # And the line should mention the video_id so we can correlate.
    assert any("PABRAITEST2" in L for L in suppress_lines), (
        f"_LOG line should include the video_id for grep-ability; got "
        f"{suppress_lines!r}"
    )
    print("PASS test_json_decode_failure_logs_to_disk_silently")


# ═════════════════════════════════════════════════════════════════════════════
# 5. End-to-end replay of the 2026-05-26 1:48 PT Pabrai incident.
# ═════════════════════════════════════════════════════════════════════════════

def test_replay_2026_05_26_pabrai_video_no_dual_error():
    """Replay the exact failure-shape from the 1:48 PT incident. The
    operator received the conversational summary via Path A (not
    represented here -- that's the v6.py agent loop). The background
    ingest -- represented here by the failing result -- must NOT
    surface a second message to Telegram even though it failed.

    Also verifies that OTHER failure classes (e.g. transcript_fetch_
    failed) STILL notify, so we haven't accidentally hidden real
    actionable errors."""
    notifier = _NotifyCounter()

    # --- The 1:48 PT replay ---
    truncated_raw = (
        "{\n"
        '  "importance_score": 9,\n'
        '  "importance_rationale": "The transcript provides an in-depth '
        'look at Mohnish Pabrai\'s checklist-driven approach to '
        'compounder investing, drawing on Munger and Buffett'
        # ← TRUNCATION: string never closes, model ran out of budget here
    )
    pabrai_failing = {
        "ok": False,
        "video_id": "PABRAI1248",
        "url": "https://www.youtube.com/watch?v=PABRAI1248",
        "title": "Mohnish Pabrai on Compounders (2026-05-26)",
        "mode": "summary",
        "error": (
            f"llm_extraction_failed: gemini_extract failed: "
            f"json_decode: Unterminated string starting at: "
            f"line 12 column 17 (char 632) raw={truncated_raw[:200]}"
        ),
        "transcript_method": "auto_subs",
        "transcript_chars": 22_400,
    }
    outcome_a = VIDEO._notify_for_ingest_result(pabrai_failing, notifier)
    assert outcome_a == "suppressed_failure", (
        f"Pabrai replay must suppress, got {outcome_a!r}"
    )

    # --- Control: transcript_fetch_failed must STILL surface a ping ---
    transcript_failing = {
        "ok": False,
        "video_id": "BBBBBBBBBBB",
        "url": "https://www.youtube.com/watch?v=BBBBBBBBBBB",
        "title": "Hypothetical video without captions",
        "error": (
            "transcript_fetch_failed: no English subtitles available. "
            "Use ingest_video_from_text with a manually pasted transcript."
        ),
        "fallback_instructions": (
            "Use ingest_video_from_text(url, transcript_text) to provide "
            "the transcript manually."
        ),
    }
    outcome_b = VIDEO._notify_for_ingest_result(transcript_failing, notifier)
    assert outcome_b == "sent_failure", (
        f"transcript_fetch_failed must STILL notify; got {outcome_b!r}"
    )

    # --- Control: success path still notifies as before ---
    success_result = {
        "ok": True,
        "video_id": "PABRAI1248",
        "url": "https://www.youtube.com/watch?v=PABRAI1248",
        "title": "Mohnish Pabrai on Compounders (2026-05-26)",
        "mode": "summary",
        "importance_score": 9,
    }
    outcome_c = VIDEO._notify_for_ingest_result(success_result, notifier)
    assert outcome_c == "sent_success", (
        f"success path must still notify; got {outcome_c!r}"
    )

    # End state: exactly TWO pings (transcript_fetch_failed + success);
    # the Pabrai truncation was correctly suppressed.
    assert len(notifier.calls) == 2, (
        f"expected exactly 2 notify_fn calls (transcript_fetch_failed "
        f"+ success), got {len(notifier.calls)}: {notifier.calls!r}"
    )
    assert "Ingest failed: transcript_fetch_failed" in notifier.calls[0]
    # The video-show fix replaced the one-line "[VIDEO] Ingested: <title>"
    # receipt with the full structured summary which leads with the
    # "VIDEO SUMMARY" header. Stay permissive on format but strict on
    # content -- the real assertion is that the Pabrai title surfaces
    # in the success notification regardless of which render path the
    # ingest module uses.
    assert "Mohnish Pabrai" in notifier.calls[1], (
        f"success notification must contain the video title; got "
        f"{notifier.calls[1]!r}"
    )
    assert (
        "VIDEO SUMMARY" in notifier.calls[1]
        or "Ingested" in notifier.calls[1]
    ), (
        "success notification must be either the legacy receipt or "
        "the new full-summary format"
    )
    print("PASS test_replay_2026_05_26_pabrai_video_no_dual_error")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_gemini_extract_uses_8k_output_limit,
        test_prompt_caps_free_text_fields,
        test_json_decode_failure_does_not_double_emit_when_primary_succeeded,
        test_json_decode_failure_logs_to_disk_silently,
        test_replay_2026_05_26_pabrai_video_no_dual_error,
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
