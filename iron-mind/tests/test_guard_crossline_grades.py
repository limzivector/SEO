"""2026-06-17 -- the live audit's grade-integrity holes.

In the 3-account audit, the synthesis recommended BUY META / BUY MELI and cited
composites ("A+ (91.7)", "A+ (90.0)") on a line BELOW the "BUY META --" heading.
extract_claimed_grades only paired grades with a ticker on the SAME line, so those
unbacked composites rode out unverified (false negative). Meanwhile the grade-
integrity note reported "dropped IPS, MORE, STALE" -- audit-table label words mis-
read as tickers (false positive).

Fix: bounded cross-line attribution (a grade on its own line attaches to the ticker
in the heading one line above) + expanded stopword vocabulary. These pin both.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_fabrication_detector as F


CROSSLINE = (
    "BUY META -- ~$12,000 (~20 sh at $578), Individual\n"
    "  Why: A+ (91.7), ROIC 100. Demand-side AI.\n"
    "BUY MELI -- ~$8,400 (~5 sh at $1,677), Individual\n"
    "  Why: A+ (90.0), Reinv 100. LatAm e-commerce.\n"
)


def test_crossline_grade_is_attributed():
    grades = {tk: comp for tk, _gr, comp in F.extract_claimed_grades(CROSSLINE)}
    assert grades.get("META") == 91.7, grades
    assert grades.get("MELI") == 90.0, grades


def test_label_words_not_treated_as_tickers():
    # the exact false positives from the live note
    table = (
        "ASML - 11.3% - BUY MORE flag - Composite ungraded this turn\n"
        "TSM - 11.4% - STALE - Composite ungraded this turn\n"
        "VRT - 1.1% - TRIM (IPS-blocked) - Composite ungraded this turn\n"
    )
    claimed = {tk for tk, _g, _c in F.extract_claimed_grades(table)}
    assert not ({"IPS", "MORE", "STALE", "TRIM", "FLAG"} & claimed), claimed


def test_crossline_unbacked_grade_is_locatable_and_stripped():
    # META/MELI NOT graded this turn -> residual -> must strip IN PLACE (locatable),
    # never go "unlocatable" (which nukes the whole audit turn).
    residual = [{"ticker": "META", "actual": None}, {"ticker": "MELI", "actual": None}]
    clean, n, unlocatable = F.neutralize_unbacked_grades(CROSSLINE, residual)
    assert not unlocatable, unlocatable
    assert n == 2
    assert "91.7" not in clean and "90.0" not in clean
    assert "ungraded this turn" in clean
    # the real analysis survives
    assert "Demand-side AI" in clean and "LatAm e-commerce" in clean


def test_backed_crossline_grade_is_kept():
    # if META WAS graded this turn (no residual for it), its grade stays untouched
    clean, n, unlocatable = F.neutralize_unbacked_grades(CROSSLINE, [])
    assert n == 0 and not unlocatable
    assert "91.7" in clean


def test_same_line_header_nonregression():
    # the 2026-06-11 WHERE/NVDA bug: a section header must NOT be paired with a real
    # grade on the same line, and a real same-line grade must still attribute right.
    txt = "WHERE THE CASH GOES: NVDA A+ 94.6 is the anchor.\n"
    grades = {tk: comp for tk, _g, comp in F.extract_claimed_grades(txt)}
    assert grades.get("NVDA") == 94.6
    assert "WHERE" not in grades and "THE" not in grades and "CASH" not in grades


# ── 2026-06-24: the two live false positives -- "dropped unverified grade for
# BUYS" and "for OMA" on otherwise-clean books (CMA-Edge insurance thread). ──

def _compounder_call(ticker, composite, grade):
    return {"name": "compounder_score",
            "result": {"ticker": ticker, "composite": composite, "grade": grade}}


def test_order_block_header_words_not_treated_as_tickers():
    # "BUYS --" / "SELLS --" / "TRIMS --" order-sheet headers were misparsed as
    # tickers; the singular verbs were stopwords, the plurals were not.
    for hdr in ("BUYS", "SELLS", "TRIMS", "ADDS", "HOLDS", "CUTS",
                "COVER", "SWEEP", "WAVE", "DEPLOY", "HARVEST"):
        assert hdr in F._TICKER_STOPWORDS, hdr
    block = (
        "BUYS -- today, Wave 1 to ~91%:\n"
        "- ABNB to 770 (funded from CPRT trim, B+ 75).\n"
    )
    claimed = {tk for tk, _g, _c in F.extract_claimed_grades(block)}
    assert "BUYS" not in claimed, claimed
    # CPRT graded this turn -> the only real grade pair (B+ 75) is backed, so the
    # whole block verifies clean: no bogus "dropped for BUYS" footer.
    findings = F.verify_grade_claims(block, [_compounder_call("CPRT", 75.0, "B+")])
    assert not any(f["ticker"] == "BUYS" for f in findings), findings


def test_shorthand_of_graded_ticker_is_backed():
    # The brain graded OMAB live, then wrote "OMA" in prose; a cross-line grade pair
    # attached to OMA. OMAB WAS graded, so OMA is backed -- not a fabrication.
    text = (
        "Live read on OMA\n"
        "the engine returned composite 91.0 A+ but flagged stale_annual.\n"
    )
    claimed = {tk for tk, _g, _c in F.extract_claimed_grades(text)}
    assert "OMA" in claimed, claimed   # it IS extracted as a claim...
    findings = F.verify_grade_claims(text, [_compounder_call("OMAB", 91.0, "A+")])
    assert not findings, findings      # ...but verifies clean against OMAB
    # GOOG->GOOGL is the same class
    assert F._is_shorthand_of_graded("GOOG", {"GOOGL"})
    assert F._is_shorthand_of_graded("BRK", {"BRKB"})


def test_shorthand_guard_does_not_swallow_a_real_short_ticker():
    # SAFETY: the alias is length-floored (>=3 chars) and must add EXACTLY one
    # trailing char, so a fabricated grade for a genuinely different ticker survives.
    assert not F._is_shorthand_of_graded("MA", {"MATX"})       # too short (2 chars)
    assert not F._is_shorthand_of_graded("ABN", {"ABNBXYZ"})   # >1-char extension
    assert not F._is_shorthand_of_graded("OMA", {"NVDA"})      # unrelated symbol
    # End-to-end: a fabricated "MA A 88.0" while MATX (not MA) was graded STILL flags.
    text = "MA A 88.0 is a strong compounder.\n"
    findings = F.verify_grade_claims(text, [_compounder_call("MATX", 90.0, "A")])
    assert any(f["ticker"] == "MA" and f["actual"] is None for f in findings), findings


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
