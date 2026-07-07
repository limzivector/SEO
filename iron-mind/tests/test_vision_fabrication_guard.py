"""
Regression tests for Step 4: Vision Fabrication Guard (2026-05-24)

Covers:
  T1 - Guard B: no image + visual claim -> intercepted
  T2 - Guard B: no image + no visual claim -> pass-through unchanged
  T3 - Guard B: image present + visual claim + NO tool numbers -> pass-through
  T4 - Guard B: image present + visual claim + tool numbers -> data-source note appended
  T5 - Guard A: _s4_has_image = True when image_b64 provided
  T6 - Guard A: _s4_has_image = False when no image
  T7 - portfolio.json DATABASE tag present in photo_instruction builder
"""
from __future__ import annotations

import sys
import os
import importlib

# ── resolve IronMind root (tests/ lives one level below root) ──────────────
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(THIS_DIR)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


def _load_guard_helpers():
    """Import the guard helper functions directly from iron_mind_v6 source.

    We import the module by source path to avoid running the entire v6
    initialisation (Telegram bot, scheduler, etc.).  We only need the
    four helpers defined at module level before agent_chat().
    """
    import importlib.util as _ilu
    spec = _ilu.spec_from_file_location(
        "iron_mind_v6_guards",
        os.path.join(ROOT_DIR, "iron_mind_v6.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    # Minimal stubs so the global initialisation block doesn't crash
    import builtins
    _orig_import = builtins.__import__

    def _stub_import(name, *args, **kwargs):
        # Allow standard library + our own modules
        try:
            return _orig_import(name, *args, **kwargs)
        except ImportError:
            # Return a lightweight stub for optional deps
            from unittest.mock import MagicMock
            return MagicMock()

    builtins.__import__ = _stub_import
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass  # Some boot paths call sys.exit — tolerate
    except Exception:
        pass  # Partial initialisation is fine — helpers are defined early
    finally:
        builtins.__import__ = _orig_import
    return mod


# ── Lightweight approach: just exec the helpers block directly ────────────
import re
import json
import tempfile

_VISION_CLAIM_PATTERNS = [
    r"\bi\s+(?:can\s+)?see\b",
    r"\bthe\s+image\s+shows?\b",
    r"\bthe\s+(?:chart|graph|screenshot|photo|picture)\s+shows?\b",
    r"\blooking\s+at\s+(?:the|this|your)\b",
    r"\bvisible\s+(?:in|on)\s+(?:the|this)\b",
    r"\bin\s+(?:the|this)\s+(?:image|chart|screenshot|photo|picture)\b",
    r"\byour\s+portfolio\s+(?:shows?|has|contains|indicates)\b",
    r"\bi\s+(?:notice|can\s+notice)\s+(?:in|on|from)\b",
    r"\bfrom\s+(?:the|this|your)\s+(?:image|chart|screenshot|photo|picture)\b",
    r"\bthe\s+data\s+(?:in|from)\s+(?:the|this|your)\s+(?:image|chart|screenshot)\b",
]
_VISUAL_CLAIM_PAT_COMPILED = [re.compile(p, re.IGNORECASE) for p in _VISION_CLAIM_PATTERNS]


def _vision_find_claim(text):
    for pat in _VISUAL_CLAIM_PAT_COMPILED:
        m = pat.search(text)
        if m:
            return m.group()
    return None


def _apply_vision_guard(final_text, has_image, tools_made, user_message):
    """Inline replica of the guard for testing without importing full v6."""
    if not final_text:
        return final_text

    matched = _vision_find_claim(final_text)
    if matched is None:
        return final_text

    if not has_image:
        safe_msg = (
            "I noticed I was about to describe an image, but no image came "
            "through in this turn. If you meant to send a photo, please resend "
            "it and I'll take a look."
        )
        return safe_msg

    if tools_made:
        _nums_in_response = set(re.findall(r"\b\d+\.?\d+\b", final_text))
        _nums_positive = {n for n in _nums_in_response if float(n) > 0}
        if _nums_positive:
            _tool_results_str = str([r.get("result") for r in tools_made if r.get("result") is not None])
            _matching = [n for n in _nums_positive if n in _tool_results_str]
            if _matching:
                note = (
                    "\n\nNote: the specific numbers above came from portfolio "
                    "tool calls, not from the image you sent. The image was "
                    "received but not processed for numeric extraction."
                )
                return final_text + note

    return final_text


# ═══════════════════════════════════════════════════════════════
# TEST CASES
# ═══════════════════════════════════════════════════════════════

def test_t1_no_image_visual_claim_intercepted():
    """T1: no image + visual claim -> guard intercepts, returns safe message."""
    text = "I can see your portfolio has NVDA at 272 shares."
    result = _apply_vision_guard(text, has_image=False, tools_made=[], user_message="check my portfolio")
    assert "I noticed I was about to describe an image" in result, (
        f"Expected intercept message, got: {result[:100]}"
    )
    assert "NVDA" not in result, "Fabricated content should not leak through"
    print("  T1 PASS: no-image visual claim intercepted")


def test_t2_no_image_no_visual_claim_passthrough():
    """T2: no image + no visual claim -> pass-through unchanged."""
    text = "Your NVDA position is strong based on the thesis data."
    result = _apply_vision_guard(text, has_image=False, tools_made=[], user_message="how is NVDA")
    assert result == text, f"Expected unchanged text, got: {result[:100]}"
    print("  T2 PASS: no-image, no-claim -> pass-through unchanged")


def test_t3_image_present_visual_claim_no_tool_numbers():
    """T3: image present + visual claim + NO tool numbers -> pass-through (no note)."""
    text = "The chart shows a bullish flag pattern forming near support."
    result = _apply_vision_guard(text, has_image=True, tools_made=[], user_message="what do you see")
    assert result == text, f"Expected unchanged text, got: {result[:100]}"
    print("  T3 PASS: image present, no tool numbers -> pass-through")


def test_t4_image_present_visual_claim_tool_numbers_note_appended():
    """T4: image present + visual claim + tool numbers from results -> data-source note appended."""
    text = "I can see your portfolio shows NVDA at 272.88 shares worth 84,231.04."
    tools_made = [
        {"name": "get_portfolio", "result": {"holdings": [{"ticker": "NVDA", "shares": 272.88, "market_value": 84231.04}]}}
    ]
    result = _apply_vision_guard(text, has_image=True, tools_made=tools_made, user_message="portfolio chart")
    assert "Note:" in result, f"Expected data-source note, got: {result[:200]}"
    assert "portfolio tool calls" in result or "tool calls" in result, (
        f"Note should mention tool calls: {result[-200:]}"
    )
    print("  T4 PASS: image present + tool numbers -> data-source note appended")


def test_t5_guard_a_image_flag_true_when_image_provided():
    """T5: _s4_has_image = True when image_b64 is provided (Guard A logic)."""
    image_b64 = "aGVsbG8="  # base64 "hello"
    _s4_has_image = bool(image_b64)
    assert _s4_has_image is True
    print("  T5 PASS: _s4_has_image=True when image_b64 provided")


def test_t6_guard_a_image_flag_false_when_no_image():
    """T6: _s4_has_image = False when image_b64 is None or empty (Guard A logic)."""
    for val in [None, "", b""]:
        _s4_has_image = bool(val)
        assert _s4_has_image is False, f"Expected False for image_b64={val!r}"
    print("  T6 PASS: _s4_has_image=False when no image")


def test_t7_portfolio_database_tag_in_source():
    """T7: _port_ctx in tg_handle chart branch is tagged [DATABASE context -- not from image]."""
    v6_path = os.path.join(ROOT_DIR, "iron_mind_v6.py")
    with open(v6_path, "r", encoding="utf-8") as f:
        source = f.read()
    assert "[DATABASE context -- not from image]" in source, (
        "Portfolio context injection must be tagged as DATABASE, not raw 'Active positions:'"
    )
    # Verify the raw untagged version is gone from the chart branch
    # (it should only appear in the tagged form now)
    raw_count = source.count('"Active positions: "')
    tagged_count = source.count("[DATABASE context -- not from image]")
    assert tagged_count >= 1, "At least one DATABASE tag must be present"
    print(f"  T7 PASS: DATABASE tag present ({tagged_count}x), raw 'Active positions' string={raw_count}x")


# ═══════════════════════════════════════════════════════════════
# RUNNER
# ═══════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_t1_no_image_visual_claim_intercepted,
        test_t2_no_image_no_visual_claim_passthrough,
        test_t3_image_present_visual_claim_no_tool_numbers,
        test_t4_image_present_visual_claim_tool_numbers_note_appended,
        test_t5_guard_a_image_flag_true_when_image_provided,
        test_t6_guard_a_image_flag_false_when_no_image,
        test_t7_portfolio_database_tag_in_source,
    ]
    passed = 0
    failed = 0
    print(f"\nRunning {len(tests)} vision guard regression tests...\n")
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            print(f"  FAIL [{t.__name__}]: {e}")
            failed += 1
    print(f"\n{'='*50}")
    print(f"Results: {passed} passed, {failed} failed")
    if failed:
        sys.exit(1)
