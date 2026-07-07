"""2026-06-16 -- in-place grade correction (kills the recoverable-typo dead-end).

THE INCIDENT: Alex asked to re-grade his holdings. The engine returned TSM B+ 76.4
THIS turn, but the brain's draft mis-typed it as TSM F 20.0. verify_grade_claims
flagged the mismatch -- and the system threw the ENTIRE board away and looped
"say go again", even though the correct value was already in hand. A recoverable
typo was treated as fatal fabrication.

FIX: correct_grade_claims snaps a mis-stated grade to the engine's verified number
in place and ships the board. Only a grade with NO tool result behind it (genuine
fabrication) stays suppressed.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as FAB


def test_the_tsm_incident_is_corrected_in_place():
    # the exact failure: brain wrote F 20.0, engine returned B+ 76.4 this turn
    reply = ("Re-graded your holdings:\n"
             "NVDA A+ 94.6\n"
             "TSM F 20.0\n"
             "MSFT B 74.7")
    findings = FAB.verify_grade_claims(reply, [
        {"name": "compounder_rank", "result": (
            '{"board":[{"ticker":"NVDA","composite":94.6,"grade":"A+"},'
            '{"ticker":"TSM","composite":76.4,"grade":"B+"},'
            '{"ticker":"MSFT","composite":74.7,"grade":"B"}]}')},
    ])
    assert any(f["ticker"] == "TSM" for f in findings), "the TSM typo must be flagged"
    actual = FAB.extract_tool_grades([
        {"name": "compounder_rank", "result": (
            '{"board":[{"ticker":"NVDA","composite":94.6,"grade":"A+"},'
            '{"ticker":"TSM","composite":76.4,"grade":"B+"},'
            '{"ticker":"MSFT","composite":74.7,"grade":"B"}]}')},
    ])
    corrected, n_fixed, residual = FAB.correct_grade_claims(reply, findings, actual)
    assert n_fixed == 1, "exactly the TSM mismatch is snapped"
    assert residual == [], "nothing suppressed -- the value was in hand"
    assert "TSM B+ 76.4" in corrected, f"TSM must read B+ 76.4, got:\n{corrected}"
    assert "F 20.0" not in corrected, "the wrong number must be gone"
    assert "NVDA A+ 94.6" in corrected and "MSFT B 74.7" in corrected, \
        "the correct rows are untouched"
    # and the corrected board now verifies clean
    assert FAB.verify_grade_claims(corrected, [
        {"name": "compounder_rank", "result": (
            '{"board":[{"ticker":"NVDA","composite":94.6,"grade":"A+"},'
            '{"ticker":"TSM","composite":76.4,"grade":"B+"},'
            '{"ticker":"MSFT","composite":74.7,"grade":"B"}]}')},
    ]) == [], "the snapped board passes the verifier"


def test_genuinely_unbacked_grade_still_suppresses():
    # TSM mis-typed (correctable) AND PLTR invented with NO tool behind it
    reply = "TSM F 20.0 and PLTR A 88.0 are my picks."
    tool_calls = [
        {"name": "compounder_score",
         "result": '{"ticker":"TSM","composite":76.4,"grade":"B+"}'},
    ]
    findings = FAB.verify_grade_claims(reply, tool_calls)
    actual = FAB.extract_tool_grades(tool_calls)
    corrected, n_fixed, residual = FAB.correct_grade_claims(reply, findings, actual)
    assert n_fixed == 1, "TSM is corrected"
    assert "TSM B+ 76.4" in corrected
    assert any(f["ticker"] == "PLTR" for f in residual), \
        "PLTR has no tool behind it -> stays suppressed"


def test_number_first_layout_is_corrected():
    # "TSM 20.0 F" (composite-first) must also snap
    reply = "Holdings: TSM 20.0 F flagged for review."
    tool_calls = [
        {"name": "compounder_score",
         "result": '{"ticker":"TSM","composite":76.4,"grade":"B+"}'},
    ]
    findings = FAB.verify_grade_claims(reply, tool_calls)
    actual = FAB.extract_tool_grades(tool_calls)
    corrected, n_fixed, residual = FAB.correct_grade_claims(reply, findings, actual)
    assert n_fixed == 1 and residual == []
    assert "76.4" in corrected and "B+" in corrected and "20.0 F" not in corrected


def test_clean_board_is_passthrough():
    reply = "TSM B+ 76.4, NVDA A+ 94.6 -- both verified."
    tool_calls = [
        {"name": "compounder_rank", "result": (
            '{"board":[{"ticker":"TSM","composite":76.4,"grade":"B+"},'
            '{"ticker":"NVDA","composite":94.6,"grade":"A+"}]}')},
    ]
    findings = FAB.verify_grade_claims(reply, tool_calls)
    assert findings == [], "a correct board has no findings"
    actual = FAB.extract_tool_grades(tool_calls)
    corrected, n_fixed, residual = FAB.correct_grade_claims(reply, findings, actual)
    assert corrected == reply and n_fixed == 0 and residual == []


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
