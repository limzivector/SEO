"""2026-06-15 -- the 'format is terrible' fix (Alex loves aesthetics).

The weekly board arrived full of literal '&nbsp;' because the doctrine told the
brain to 'space-align columns' -- impossible in Telegram's proportional plain-text
font, so the model reached for HTML entities that render as garbage. Two-layer fix:
  1. Doctrine: no HTML entities/tags, no column alignment, one-per-line boards.
  2. _scrub_for_telegram: a deterministic outbound net that converts any entity to
     its plain char, so garbage can never reach the screen even on a model slip.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG


def test_scrubber_kills_the_nbsp_board_garbage():
    # the exact shape from the 6/15 complaint
    bad = "NOG&nbsp;&nbsp;&nbsp;&nbsp;98.4&nbsp;&nbsp;A+"
    out = TG._scrub_for_telegram(bad)
    assert "&nbsp;" not in out and "&" not in out
    assert "NOG" in out and "98.4" in out and "A+" in out
    print("PASS test_scrubber_kills_the_nbsp_board_garbage")


def test_scrubber_strips_failed_markdown_but_keeps_content():
    # 2026-07-04: send() is plain text, so *bold* / **bold** / `code` show literal punctuation.
    # The scrub strips PAIRED emphasis, keeps lone * (math/bullets), underscores (filenames), $.
    assert TG._scrub_for_telegram("*[APPROVED & SENT]*") == "[APPROVED & SENT]"
    assert TG._scrub_for_telegram("grade `EST-1234` sent") == "grade EST-1234 sent"
    assert TG._scrub_for_telegram("**MAX CONVICTION**") == "MAX CONVICTION"
    assert TG._scrub_for_telegram("*BUY* NVDA at *$120*") == "BUY NVDA at $120"
    # preserved — not markdown:
    assert TG._scrub_for_telegram("size is 2 * 3 shares") == "size is 2 * 3 shares"
    assert TG._scrub_for_telegram("file some_var_name.py") == "file some_var_name.py"


def test_scrubber_decodes_common_entities():
    assert TG._scrub_for_telegram("Tom &amp; Jerry") == "Tom & Jerry"
    assert TG._scrub_for_telegram("a &lt;b&gt; c") == "a <b> c"
    assert TG._scrub_for_telegram("it&#39;s") == "it's"
    print("PASS test_scrubber_decodes_common_entities")


def test_scrubber_leaves_clean_text_untouched():
    clean = "Verdict: NOG 98.4 A+\nGCT 94.9 A+\n\nThe rejecting is the product."
    assert TG._scrub_for_telegram(clean) == clean
    # a literal ampersand that isn't an entity must survive
    assert TG._scrub_for_telegram("AT&T is fine") == "AT&T is fine"
    print("PASS test_scrubber_leaves_clean_text_untouched")


def test_scrubber_handles_empty():
    assert TG._scrub_for_telegram("") == ""
    assert TG._scrub_for_telegram(None) is None
    print("PASS test_scrubber_handles_empty")


def test_doctrine_bans_html_and_column_alignment():
    s = TG.IM_SYSTEM
    assert "&nbsp;" in s and "HTML" in s, "doctrine must explicitly ban HTML entities"
    assert "PROPORTIONAL" in s, "doctrine must explain why columns can't align"
    assert "one name PER LINE" in s or "one-per-line" in s
    print("PASS test_doctrine_bans_html_and_column_alignment")


def test_doctrine_does_not_violate_its_own_verdict_language_rule():
    # 2026-06-15: the doctrine bans phrasing that inverts its own meaning
    # ("the lethal move is no move" reads as both best-move and fatal-move) and
    # then violated it one paragraph later. A recommendation must never wrap the
    # word 'lethal' around inaction.
    s = TG.IM_SYSTEM
    # Note: the rule itself QUOTES "the lethal move is no move" as its negative
    # example, so that string legitimately appears once. The violation was a
    # SEPARATE recommendation, "the lethal move is hold" -- that must be gone.
    assert "the lethal move is hold" not in s, \
        "doctrine must not recommend inaction with meaning-inverting 'lethal' phrasing"
    assert "the right move is hold" in s, "inaction is recommended as 'the right move', not 'lethal'"
    print("PASS test_doctrine_does_not_violate_its_own_verdict_language_rule")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
