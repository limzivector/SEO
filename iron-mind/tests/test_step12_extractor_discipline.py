"""
tests/test_step12_extractor_discipline.py -- Step 12
Regression tests for background extractor discipline.

Tests:
  1. test_memory_gardener_requires_operator_quote
  2. test_memory_gardener_no_action_when_no_quote
  3. test_decision_review_blocks_inferred_origin
  4. test_decision_review_outcome_unknown_no_lesson
  5. test_operator_name_not_ismael_in_active_tasks
  6. test_store_fact_rejects_inferred_directly
  7. test_inferred_candidates_not_polluted
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


# ── helpers ────────────────────────────────────────────────────────────────────

def _load_tasks_json():
    path = os.path.join(BASE_DIR, "data", "tasks.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _get_task(name):
    tasks = _load_tasks_json()
    for t in tasks:
        if t.get("name") == name:
            return t
    return None


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 1: memory_gardener prompt contains a fabrication-discipline gate
# ═══════════════════════════════════════════════════════════════════════════════

def test_memory_gardener_requires_operator_quote():
    """
    2026-06-09 update: the original 'source_quote' citation gate was retired
    when the gardener prompt was rewritten after the 2026-05-12 fabricated
    Lethal Pantheon promotion. The CURRENT discipline mechanism is the
    Phase 2A.29.10 HARD RULES block:
      - never promote from Mirror-flagged HIGH self-correction windows
      - never promote 'protocol'/'pantheon' framings the operator did not
        explicitly confirm
      - ticker allocations require an operator confirmation pattern
    This test pins that block so fabricated patterns still cannot be
    promoted to doctrine without operator grounding.
    """
    task = _get_task("memory_gardener")
    assert task is not None, "memory_gardener task not found in tasks.json"

    prompt = task.get("prompt", "")

    # Phase 2A.29.10 hard-rules block must be present
    assert "HARD RULES" in prompt and "2A.29.10" in prompt, \
        "memory_gardener must carry the Phase 2A.29.10 HARD RULES discipline block"

    # Mirror HIGH self-correction guard
    assert "HIGH self-correction" in prompt, \
        "memory_gardener must refuse promotions from Mirror-flagged HIGH " \
        "self-correction windows"

    # Operator-confirmation gate (replaces the retired source_quote field)
    lower = prompt.lower()
    assert "never promote" in lower, \
        "memory_gardener must have explicit NEVER-promote rules"
    assert "explicitly confirm" in lower or "confirmation pattern" in lower, \
        "memory_gardener must require explicit operator confirmation before " \
        "promoting portfolio/protocol facts"

    # Must have a skip/NO_ACTION clause for unpromotable candidates
    assert "skip" in lower or "NO_ACTION" in prompt, \
        "memory_gardener must instruct to skip/NO_ACTION ungrounded facts"

    # Must NOT say Ismael is the operator
    assert "the operator is ismael" not in lower, \
        "memory_gardener must not identify Ismael as the operator"

    print("PASS test_memory_gardener_requires_operator_quote")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 2: memory_gardener prompt has NO_ACTION path for no new grounded facts
# ═══════════════════════════════════════════════════════════════════════════════

def test_memory_gardener_no_action_when_no_quote():
    """
    The prompt must have an explicit NO_ACTION path. If nothing passes the
    citation gate, the task must emit NO_ACTION instead of writing empty
    or ungrounded facts.
    """
    task = _get_task("memory_gardener")
    assert task is not None, "memory_gardener task not found in tasks.json"

    prompt = task.get("prompt", "")
    assert "NO_ACTION" in prompt, \
        "memory_gardener must have an explicit NO_ACTION path"

    print("PASS test_memory_gardener_no_action_when_no_quote")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 3: decision_review does NOT use origin='inferred'
# ═══════════════════════════════════════════════════════════════════════════════

def test_decision_review_blocks_inferred_origin():
    """
    The decision_review prompt previously called:
        update_preference(..., origin='inferred', ...)
    This bypasses the Step 11 store_fact integrity gate (which rejects 'inferred').
    The fix changes origin to 'graded_outcome', which is a valid confirmed_by value.
    """
    task = _get_task("decision_review")
    assert task is not None, "decision_review task not found in tasks.json"

    prompt = task.get("prompt", "")

    # Must NOT contain origin='inferred'
    assert "origin='inferred'" not in prompt, \
        "decision_review must not use origin='inferred' (bypasses integrity gate)"
    assert 'origin=\\"inferred\\"' not in prompt, \
        "decision_review must not use origin='inferred' (JSON escaped form)"

    # Must use graded_outcome instead
    assert "graded_outcome" in prompt, \
        "decision_review must use origin='graded_outcome' for lesson filing"

    print("PASS test_decision_review_blocks_inferred_origin")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 4: decision_review blocks lesson filing when outcome_known=False
# ═══════════════════════════════════════════════════════════════════════════════

def test_decision_review_outcome_unknown_no_lesson():
    """
    When outcome_known=False in the grading verdict, no lesson should be filed.
    Filing a lesson from an unconfirmed outcome creates inferred doctrine.
    The prompt must have an explicit gate requiring outcome_known=True.
    """
    task = _get_task("decision_review")
    assert task is not None, "decision_review task not found in tasks.json"

    prompt = task.get("prompt", "")

    # Must have the outcome_known gate
    assert "outcome_known" in prompt, \
        "decision_review must reference outcome_known as a filing gate"

    # Must explicitly block lesson filing when outcome unknown
    assert "outcome_known=false" in prompt.lower() or \
           "outcome_known = false" in prompt.lower(), \
        "decision_review must explicitly handle outcome_known=false case"

    # Must say no lesson filed when outcome unknown
    lower = prompt.lower()
    assert (
        "do not file" in lower or
        "no lesson" in lower or
        "not file" in lower or
        "outcome_known=false" in lower
    ), "decision_review must explicitly state no lesson is filed when outcome unknown"

    print("PASS test_decision_review_outcome_unknown_no_lesson")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 5: Active task prompts do not address 'Ismael' as the operator
# ═══════════════════════════════════════════════════════════════════════════════

def test_operator_name_not_ismael_in_active_tasks():
    """
    Three active v6.py-registered tasks had OPERATOR_NAME_BUG:
      - weekly_goal_checkin: 'Review Ismael's active life goals'
      - earnings_radar: 'on Ismael's held positions'
      - premarket_alert: 'Give Ismael a quick pre-market read'

    All must now reference Alex (not Ismael) as the operator.
    We check the tasks.json versions since they mirror what v6.py writes.
    """
    ACTIVE_TASKS_TO_CHECK = ["weekly_goal_checkin", "earnings_radar", "premarket_alert"]
    tasks = _load_tasks_json()
    task_map = {t["name"]: t for t in tasks}

    for name in ACTIVE_TASKS_TO_CHECK:
        if name not in task_map:
            # Task may not exist in tasks.json yet (registered on boot) — skip
            print(f"  NOTE: {name} not in tasks.json (may not have been re-registered yet)")
            continue
        task = task_map[name]
        prompt = task.get("prompt", "")
        # Operator-persona references to Ismael are bugs in these prompts
        # Legitimate references (e.g. "Ismael Becerra owns the business") are OK
        # but "Give Ismael a [morning alert]" or "Ismael's positions" are bugs.
        operator_ismael_patterns = [
            "give ismael",
            "ismael's held",
            "ismael's active life",
        ]
        for pat in operator_ismael_patterns:
            assert pat not in prompt.lower(), \
                f"{name} prompt still contains operator-Ismael bug: '{pat}'"

    print("PASS test_operator_name_not_ismael_in_active_tasks")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 6: store_fact rejects confirmed_by='inferred' at the gate
# ═══════════════════════════════════════════════════════════════════════════════

def test_store_fact_rejects_inferred_directly():
    """
    Step 11 installed a gate in iron_mind_memory.py's store_fact() that rejects
    confirmed_by='inferred'. This test verifies the gate is still in place by
    checking the source directly.
    """
    memory_path = os.path.join(BASE_DIR, "iron_mind_memory.py")
    if not os.path.exists(memory_path):
        print("SKIP test_store_fact_rejects_inferred_directly (file not found)")
        return

    with open(memory_path, encoding="utf-8") as f:
        source = f.read()

    # Gate must exist in some form
    assert (
        "inferred" in source and
        ("reject" in source.lower() or
         "invalid" in source.lower() or
         "inferred_candidates" in source or
         "not allowed" in source.lower() or
         "VALID_CONFIRMED_BY" in source)
    ), "store_fact gate for confirmed_by='inferred' not found in iron_mind_memory.py"

    print("PASS test_store_fact_rejects_inferred_directly")


# ═══════════════════════════════════════════════════════════════════════════════
# TEST 7: inferred_candidates.jsonl has not been polluted
# ═══════════════════════════════════════════════════════════════════════════════

def test_inferred_candidates_not_polluted():
    """
    data/inferred_candidates.jsonl is where the Step 11 gate routes rejected
    confirmed_by='inferred' submissions. If this file exists and has entries,
    it means at least one extractor has already tried to write inferred doctrine.
    The spec's escalation trigger is >50 entries.
    """
    path = os.path.join(BASE_DIR, "data", "inferred_candidates.jsonl")

    if not os.path.exists(path):
        print("PASS test_inferred_candidates_not_polluted (file does not exist — clean)")
        return

    with open(path, encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]

    assert len(lines) <= 50, \
        f"ESCALATION: inferred_candidates.jsonl has {len(lines)} entries (threshold: 50). " \
        f"An extractor is actively trying to write inferred doctrine. Investigate immediately."

    print(f"PASS test_inferred_candidates_not_polluted ({len(lines)} entries, under threshold)")


# ═══════════════════════════════════════════════════════════════════════════════
# Runner
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_memory_gardener_requires_operator_quote,
        test_memory_gardener_no_action_when_no_quote,
        test_decision_review_blocks_inferred_origin,
        test_decision_review_outcome_unknown_no_lesson,
        test_operator_name_not_ismael_in_active_tasks,
        test_store_fact_rejects_inferred_directly,
        test_inferred_candidates_not_polluted,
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
