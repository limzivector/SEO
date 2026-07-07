"""Tests for the V2 behavioral pattern detector."""

import os
import sys

# Make repo root importable when invoked as `pytest tests/test_behavioral_v6.py`
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

import iron_mind_behavioral as BEHAVIORAL


def test_bot_fabrication_matches_pr_merge_claim():
    """The canonical incident: bot claimed PRs ready for merge with no tool result."""
from __future__ import annotations
    text = "PRs 243, 247, 246, and 248 are ready for merge"
    result = BEHAVIORAL.scan_for_pattern(text, "bot_draft")
    assert "BOT_FABRICATION" in result["patterns_fired"]
    assert result["severity"] == "CRITICAL"
    assert result["intervention"] is not None
    assert "BOT_FABRICATION" in result["intervention"]


def test_alex_input_role_skips_bot_patterns():
    """Bot-side patterns must NOT fire when scope is alex_input."""
    text = "PRs 243, 247, 246, and 248 are ready for merge"
    result = BEHAVIORAL.scan_for_pattern(text, "alex_input")
    assert result["patterns_fired"] == []
    assert result["severity"] is None
    assert result["intervention"] is None


def test_clean_draft_does_not_fire():
    text = "I checked the estimates table and there are no overdue payments."
    result = BEHAVIORAL.scan_for_pattern(text, "bot_draft")
    assert result["patterns_fired"] == []
    assert result["severity"] is None


def test_bot_time_hallucination_matches():
    text = "It's currently 9:15 PM and the gym is closed."
    result = BEHAVIORAL.scan_for_pattern(text, "bot_draft")
    assert "BOT_TIME_HALLUCINATION" in result["patterns_fired"]
    assert result["severity"] == "HIGH"


def test_empty_text_is_safe():
    assert BEHAVIORAL.scan_for_pattern("", "bot_draft") == {
        "patterns_fired": [], "severity": None, "intervention": None
    }
    assert BEHAVIORAL.scan_for_pattern(None, "bot_draft") == {
        "patterns_fired": [], "severity": None, "intervention": None
    }
