"""
tests/test_step35a_thesis_write.py -- Step 35a regression suite.

Locks the thesis write infrastructure:
  - 4-field validation (conviction enum, theme format, thesis length,
    kill_condition specificity)
  - write_thesis creates entry, increments version, preserves history
  - parse_four_field_payload handles multi-line + numbered + labeled
    operator replies
  - get_thesis_coverage separates has-thesis from missing
  - Step 30 thesis-gate satisfied after a valid write
  - Oracle prompt updated to reference thesis_violation
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_thesis_writer_35a as TW
import iron_mind_fabrication_detector as GUARD


# ─── Per-test isolation: tempdir thesis.json + pending state ───────────────

class _IsolatedThesisStore:
    def __init__(self, seed_data=None):
        self.seed_data = seed_data or {}
        self._tmp = None
        self._orig_thesis = None
        self._orig_pending = None

    def __enter__(self):
        self._tmp = tempfile.mkdtemp(prefix="step35a_")
        self._orig_thesis = TW.THESIS_PATH
        self._orig_pending = TW.PENDING_WRITE_PATH
        TW.THESIS_PATH = os.path.join(self._tmp, "thesis.json")
        TW.PENDING_WRITE_PATH = os.path.join(
            self._tmp, "pending_thesis_write.json"
        )
        if self.seed_data:
            with open(TW.THESIS_PATH, "w", encoding="utf-8") as fh:
                json.dump(self.seed_data, fh)
        return self

    def __exit__(self, *_exc):
        TW.THESIS_PATH = self._orig_thesis
        TW.PENDING_WRITE_PATH = self._orig_pending
        try:
            for root, dirs, files in os.walk(self._tmp, topdown=False):
                for f in files:
                    os.unlink(os.path.join(root, f))
                for d in dirs:
                    os.rmdir(os.path.join(root, d))
            os.rmdir(self._tmp)
        except Exception:
            pass


_GOOD_PAYLOAD = {
    "conviction":     "high",
    "theme":          "ai_compute_infrastructure",
    "thesis":         (
        "CUDA moat plus accelerated compute supercycle creates a "
        "20-year reinvestment runway. Jensen is the operator capital "
        "allocator of his generation."
    ),
    "kill_condition": (
        "Composite drops below 75 OR ROIC declines below 50% for 2 "
        "consecutive years OR CUDA displaced by ROCm in >25% of "
        "training workloads."
    ),
}


# ═════════════════════════════════════════════════════════════════════════════
# 1-4. Validation
# ═════════════════════════════════════════════════════════════════════════════

def test_write_thesis_creates_entry():
    with _IsolatedThesisStore():
        entry = TW.write_thesis("NVDA", _GOOD_PAYLOAD)
        assert entry["ticker"] == "NVDA"
        assert entry["conviction"] == "high"
        assert entry["version"] == 1
        assert isinstance(entry["history"], list)
        assert entry["written_at"]
        # Persisted to disk
        loaded = TW.load_thesis("NVDA")
        assert loaded is not None
        assert loaded["thesis"] == _GOOD_PAYLOAD["thesis"]
    print("PASS test_write_thesis_creates_entry")


def test_write_thesis_validates_conviction_enum():
    bad = dict(_GOOD_PAYLOAD)
    bad["conviction"] = "extreme"  # not in enum
    ok, errors = TW.validate_thesis_payload(bad)
    assert not ok
    assert any("conviction" in e for e in errors)
    print("PASS test_write_thesis_validates_conviction_enum")


def test_write_thesis_validates_theme_format():
    bad = dict(_GOOD_PAYLOAD)
    bad["theme"] = "AI Compute Infrastructure"  # capitals + spaces
    ok, errors = TW.validate_thesis_payload(bad)
    assert not ok
    assert any("theme" in e for e in errors)
    print("PASS test_write_thesis_validates_theme_format")


def test_write_thesis_validates_thesis_length():
    too_short = dict(_GOOD_PAYLOAD)
    too_short["thesis"] = "It compounds."
    ok, errors = TW.validate_thesis_payload(too_short)
    assert not ok
    assert any("thesis" in e for e in errors)
    too_long = dict(_GOOD_PAYLOAD)
    too_long["thesis"] = "x" * 600
    ok, errors = TW.validate_thesis_payload(too_long)
    assert not ok
    assert any("thesis" in e for e in errors)
    print("PASS test_write_thesis_validates_thesis_length")


def test_write_thesis_validates_kill_condition_specificity():
    """Vague kill conditions defeat the purpose. Must contain a
    number, a specific event verb, or an if/then trigger."""
    vague = dict(_GOOD_PAYLOAD)
    vague["kill_condition"] = "Sell when the thesis breaks somehow"
    ok, errors = TW.validate_thesis_payload(vague)
    assert not ok
    assert any("kill_condition" in e for e in errors)
    # With a number, it passes
    specific_num = dict(_GOOD_PAYLOAD)
    specific_num["kill_condition"] = (
        "Sell if composite drops below 75 for 2 quarters."
    )
    ok, errors = TW.validate_thesis_payload(specific_num)
    assert ok, f"specific kill should pass: {errors}"
    # With an event verb
    specific_event = dict(_GOOD_PAYLOAD)
    specific_event["kill_condition"] = (
        "Sell if CUDA is displaced by ROCm at scale, evidenced by "
        "Meta or Google migrating training workloads."
    )
    ok, errors = TW.validate_thesis_payload(specific_event)
    assert ok, f"event-verb kill should pass: {errors}"
    print("PASS test_write_thesis_validates_kill_condition_specificity")


# ─── Step 35a v2 regression: vague kills rejected, specific kills pass ─────
#
# The 2026-05-26 failure was: "Sell when the thesis breaks somehow"
# passed validation because the substring "when " matched as an event
# phrase. Root cause: single-word conditionals ("if ", "when ") in the
# event-phrase list. Fix: removed those, added _KILL_IF_THEN_RE which
# requires BOTH a conditional AND a downstream action verb. These
# tests lock the new behavior.

def _kill(text):
    """Helper: build a payload with the given kill_condition + good
    everything else, then validate. Returns (ok, errors)."""
    payload = dict(_GOOD_PAYLOAD)
    payload["kill_condition"] = text
    return TW.validate_thesis_payload(payload)


def test_vague_thesis_breaks_rejected():
    """The exact 2026-05-26 failing input."""
    ok, errors = _kill("Sell when the thesis breaks somehow")
    assert not ok, "'thesis breaks somehow' is the textbook vague kill"
    assert any("kill_condition" in e for e in errors)
    print("PASS test_vague_thesis_breaks_rejected")


def test_vague_doesnt_work_rejected():
    ok, errors = _kill("Exit if it doesn't work out")
    assert not ok, "'doesn't work out' is too vague to be a kill"
    print("PASS test_vague_doesnt_work_rejected")


def test_vague_market_changes_rejected():
    ok, errors = _kill("Sell when the market changes")
    assert not ok, "'market changes' is too vague to be a kill"
    print("PASS test_vague_market_changes_rejected")


def test_specific_with_number_passes():
    ok, errors = _kill(
        "Sell if Q3 GAAP gross margins drop below 60%"
    )
    assert ok, f"specific number-bearing kill should pass: {errors}"
    print("PASS test_specific_with_number_passes")


def test_specific_event_passes():
    ok, errors = _kill(
        "Sell when CUDA is displaced by ROCm in major training workloads"
    )
    assert ok, f"specific event-verb kill should pass: {errors}"
    print("PASS test_specific_event_passes")


def test_explicit_if_then_passes():
    ok, errors = _kill(
        "If insider selling exceeds $200M in any quarter, "
        "then exit the position"
    )
    assert ok, f"explicit if/then kill should pass: {errors}"
    print("PASS test_explicit_if_then_passes")


# ═════════════════════════════════════════════════════════════════════════════
# 5-6. Versioning + history
# ═════════════════════════════════════════════════════════════════════════════

def test_write_thesis_increments_version_on_update():
    with _IsolatedThesisStore():
        v1 = TW.write_thesis("NVDA", _GOOD_PAYLOAD)
        assert v1["version"] == 1
        # Second write with different thesis
        updated = dict(_GOOD_PAYLOAD)
        updated["thesis"] = (
            "Updated thesis: same fundamental story, but capex "
            "supercycle now extends through 2030+. The runway is "
            "even longer than the original analysis suggested."
        )
        v2 = TW.write_thesis("NVDA", updated)
        assert v2["version"] == 2
    print("PASS test_write_thesis_increments_version_on_update")


def test_write_thesis_preserves_history():
    with _IsolatedThesisStore():
        TW.write_thesis("NVDA", _GOOD_PAYLOAD)
        updated = dict(_GOOD_PAYLOAD)
        updated["thesis"] = (
            "Updated thesis: same fundamental story, but capex "
            "supercycle now extends through 2030+. The runway is "
            "even longer than the original analysis suggested."
        )
        v2 = TW.write_thesis("NVDA", updated)
        assert len(v2["history"]) == 1, (
            f"history should have 1 prior version, got "
            f"{len(v2['history'])}"
        )
        assert v2["history"][0]["version"] == 1
        assert v2["history"][0]["thesis"] == _GOOD_PAYLOAD["thesis"]
    print("PASS test_write_thesis_preserves_history")


# ═════════════════════════════════════════════════════════════════════════════
# 7. Four-field parsing
# ═════════════════════════════════════════════════════════════════════════════

def test_parse_four_field_payload_handles_multiline_input():
    text = (
        "high\n"
        "ai_compute_infrastructure\n"
        "CUDA moat plus accelerated compute supercycle creates a "
        "20-year reinvestment runway. Jensen Huang is the operator "
        "capital allocator of his generation.\n"
        "Composite drops below 75 OR ROIC declines below 50% for 2 "
        "consecutive years."
    )
    parsed = TW.parse_four_field_payload(text)
    assert parsed is not None
    assert parsed["conviction"] == "high"
    assert parsed["theme"] == "ai_compute_infrastructure"
    assert "CUDA moat" in parsed["thesis"]
    assert "Composite drops below 75" in parsed["kill_condition"]
    print("PASS test_parse_four_field_payload_handles_multiline_input")


def test_parse_handles_numbered_prefixes_and_labels():
    """Operator may include '1. Conviction: high' style numbering
    + labels. Parser strips both."""
    text = (
        "1. Conviction: high\n"
        "2. Theme: ai_compute_infrastructure\n"
        "3. Thesis: CUDA moat plus accelerated compute supercycle "
        "creates a 20-year reinvestment runway. Jensen is the "
        "operator capital allocator of his generation.\n"
        "4. Kill condition: Composite drops below 75 OR ROIC "
        "declines below 50% for 2 consecutive years."
    )
    parsed = TW.parse_four_field_payload(text)
    assert parsed is not None
    assert parsed["conviction"] == "high"
    assert parsed["theme"] == "ai_compute_infrastructure"
    # Validates end-to-end
    ok, errors = TW.validate_thesis_payload(parsed)
    assert ok, f"parsed+validated should pass: {errors}"
    print("PASS test_parse_handles_numbered_prefixes_and_labels")


# ═════════════════════════════════════════════════════════════════════════════
# 8-9. Coverage
# ═════════════════════════════════════════════════════════════════════════════

def test_thesis_list_shows_coverage_separates_has_from_missing():
    with _IsolatedThesisStore():
        # Write a complete thesis for NVDA only
        TW.write_thesis("NVDA", _GOOD_PAYLOAD)
        # Coverage for 3 tickers
        cov = TW.get_thesis_coverage(["NVDA", "AMZN", "TSM"])
        assert cov["total"] == 3
        assert len(cov["has_thesis"]) == 1
        assert cov["has_thesis"][0]["ticker"] == "NVDA"
        assert "AMZN" in cov["missing"]
        assert "TSM" in cov["missing"]
        assert "NVDA" not in cov["missing"]
    print("PASS test_thesis_list_shows_coverage_separates_has_from_missing")


def test_legacy_entry_treated_as_missing():
    """Existing data/thesis.json entries from Step 30 era (2026-05-14)
    have rich legacy fields but no Step 35a required fields. They
    don't satisfy the Step 30 gate -- coverage marks them as missing
    (and as legacy_only for the operator to know they need upgrading)."""
    legacy_data = {
        "NVDA": {
            "ticker": "NVDA",
            "company": "NVIDIA Corporation",
            "theme": "AI infrastructure dominance",
            "thesis": "...",
            "buy_rule": "...",
            "sell_rule": "...",
            "conviction": "maximum",
            "updated": "2026-05-14",
            # NO kill_condition, NO version, NO history
        },
    }
    with _IsolatedThesisStore(seed_data=legacy_data):
        cov = TW.get_thesis_coverage(["NVDA", "AMZN"])
        assert "NVDA" in cov["missing"]
        assert "NVDA" in cov["legacy_only"]
        assert len(cov["has_thesis"]) == 0
    print("PASS test_legacy_entry_treated_as_missing")


# ═════════════════════════════════════════════════════════════════════════════
# 10. Step 30 gate satisfied
# ═════════════════════════════════════════════════════════════════════════════

def test_step30_gate_satisfied_after_write():
    """A thesis written via Step 35a write_thesis must satisfy
    thesis_is_complete (which is the underlying check used by Step
    30's >10% gate)."""
    with _IsolatedThesisStore():
        TW.write_thesis("NVDA", _GOOD_PAYLOAD)
        entry = TW.load_thesis("NVDA")
        assert TW.thesis_is_complete(entry), (
            "Step 35a write must produce a Step-30-gate-satisfying entry"
        )
    print("PASS test_step30_gate_satisfied_after_write")


# ═════════════════════════════════════════════════════════════════════════════
# 11. Oracle prompt updated
# ═════════════════════════════════════════════════════════════════════════════

def test_oracle_prompt_references_thesis_adherence():
    """Step 35a.6: oracle review prompt must mention thesis adherence
    + kill_condition + thesis_violation severity tag."""
    instruction = GUARD._ORACLE_REVIEW_INSTRUCTION.lower()
    assert "thesis" in instruction
    assert "kill_condition" in instruction or "kill condition" in instruction
    assert "thesis_violation" in instruction
    print("PASS test_oracle_prompt_references_thesis_adherence")


# ═════════════════════════════════════════════════════════════════════════════
# 12. Pending-write state machine
# ═════════════════════════════════════════════════════════════════════════════

def test_pending_write_round_trip_and_clear():
    with _IsolatedThesisStore():
        TW.set_pending_write("chat-42", "NVDA")
        pending = TW.get_pending_write("chat-42")
        assert pending is not None
        assert pending["ticker"] == "NVDA"
        TW.clear_pending_write("chat-42")
        assert TW.get_pending_write("chat-42") is None
    print("PASS test_pending_write_round_trip_and_clear")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_write_thesis_creates_entry,
        test_write_thesis_validates_conviction_enum,
        test_write_thesis_validates_theme_format,
        test_write_thesis_validates_thesis_length,
        test_write_thesis_validates_kill_condition_specificity,
        # Step 35a v2 regression tests for vague-kill rejection
        test_vague_thesis_breaks_rejected,
        test_vague_doesnt_work_rejected,
        test_vague_market_changes_rejected,
        test_specific_with_number_passes,
        test_specific_event_passes,
        test_explicit_if_then_passes,
        # Rest of the suite
        test_write_thesis_increments_version_on_update,
        test_write_thesis_preserves_history,
        test_parse_four_field_payload_handles_multiline_input,
        test_parse_handles_numbered_prefixes_and_labels,
        test_thesis_list_shows_coverage_separates_has_from_missing,
        test_legacy_entry_treated_as_missing,
        test_step30_gate_satisfied_after_write,
        test_oracle_prompt_references_thesis_adherence,
        test_pending_write_round_trip_and_clear,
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
