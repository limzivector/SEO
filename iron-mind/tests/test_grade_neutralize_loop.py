"""2026-06-16 — kill the "say go again" loop for good.

Live failure (Alex, repeatedly): asking to grade BHC, the brain returned a correct
tool-backed BHC analysis but ALSO dropped a stray grade for a ticker it did not run
this turn (OGN/CPNG -- which the engine REFUSES -- or a name recalled from earlier
context). The guard was ALL-OR-NOTHING: one stray unbacked grade nuked the entire
turn and emitted "say go again". Alex said "go again", the brain dragged in another
stray ticker, and it looped forever ("fix yourself why is this happening").

Fix: neutralize ONLY the offending unbacked claims in place and ship the real work.
Fail-closed only when a flagged number genuinely can't be located to strip.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as F


def _r(tk, claimed="F 21.0", actual=None):
    return {"ticker": tk, "claimed": claimed, "actual": actual}


def test_strips_bare_unbacked_grade_keeps_real_work():
    txt = "BHC engine F 31.7 this turn. Separately OGN F 21.0 looked similar."
    clean, n, un = F.neutralize_unbacked_grades(txt, [_r("OGN")])
    assert n == 1 and not un
    assert "OGN F 21" not in clean and "F 31.7" in clean  # real BHC grade survives


def test_strips_parenthetical_unbacked_grade_no_artifact():
    txt = "Top picks: NVDA (A+ 94.6) and OGN (F 21.0) round it out."
    clean, n, un = F.neutralize_unbacked_grades(txt, [_r("OGN")])
    assert "F 21.0" not in clean and "((" not in clean and "()" not in clean
    assert "NVDA (A+ 94.6)" in clean   # other tickers untouched


def test_unlocatable_fails_closed():
    clean, n, un = F.neutralize_unbacked_grades("no grades here at all", [_r("XYZ", "B 70")])
    assert n == 0 and len(un) == 1 and un[0]["ticker"] == "XYZ"


def test_mismatch_findings_are_not_neutralized_here():
    # a finding WITH an actual grade is a mismatch (correct_grade_claims snaps it);
    # neutralize must leave it for that path, returning it as residual.
    txt = "BHC B 85.0 is a buy."
    clean, n, un = F.neutralize_unbacked_grades(txt, [_r("BHC", "B 85.0", actual="F 31.7")])
    assert n == 0 and len(un) == 1   # passed through, not stripped


def test_full_guard_chain_ships_not_loops():
    # end-to-end: correct the mismatch, neutralize the stray, deliver -- never
    # the "go again" message. (correct_grade_claims + neutralize compose.)
    actual = {"BHC": (31.7, "F")}
    txt = "BHC B 85.0 is the asymmetric play. Also OGN F 21.0 is similar."
    findings = F.verify_grade_claims(txt, [
        {"name": "compounder_score", "result": '{"ticker":"BHC","composite":31.7,"grade":"F"}'}
    ])
    corrected, n_fix, residual = F.correct_grade_claims(txt, findings, actual)
    assert "F 31.7" in corrected or "31.7" in corrected   # BHC snapped
    clean, n_strip, unloc = F.neutralize_unbacked_grades(corrected, residual)
    assert not unloc and "OGN F 21" not in clean
    # the deliverable contains the corrected BHC and no stray OGN grade
    assert "31.7" in clean


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
