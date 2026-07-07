"""2026-06-15 -- conversation-flow polish (Wave D of the perfection pass).

Two dead-end non-sequiturs the operator could hit:

  M3. Media we received but couldn't decode produced "Send text, a photo, or a
      voice note." -- telling the user to send the exact thing they just sent.
      Fixed to media-aware messages (image vs voice vs truly-empty).

  M5. A bare consent word ("send it" / "fire" / "execute") with NOTHING staged
      hijacked ordinary conversation and dead-ended on "Nothing is staged".
      Fixed so consent only fires execution when a trade is actually staged;
      otherwise it falls through to the brain like any other message.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG


# ── M5: consent helper is exact-match and refuses a trailing '?' ─────────────
def test_consent_words_recognized():
    for w in ("execute", "send it", "fire", "EXECUTE", " send it ", "fire."):
        assert TG._is_trade_consent(w), f"{w!r} should be consent"
    print("PASS test_consent_words_recognized")


def test_question_form_is_never_consent():
    # "execute?" is a question about executing, not the second key.
    for w in ("execute?", "send it?", "should I fire?"):
        assert not TG._is_trade_consent(w), f"{w!r} must NOT be consent"
    print("PASS test_question_form_is_never_consent")


def test_ordinary_chat_is_not_consent():
    for w in ("send me the brief", "fire away with the analysis", "what should I do"):
        assert not TG._is_trade_consent(w)
    print("PASS test_ordinary_chat_is_not_consent")


# ── M5: the dead-end is gone; execution is guarded by an actual staged trade ─
def test_consent_block_no_longer_dead_ends():
    import inspect
    src = inspect.getsource(TG.handle_message) if hasattr(TG, "handle_message") else ""
    if not src:
        # handler name differs across refactors -- scan the module source.
        src = open(TG.__file__, encoding="utf-8").read()
    # the removed dead-end was specifically the TRADE one (the deploy path's
    # "Nothing is staged to deploy" is a legitimate, different message).
    assert "talk a trade through with me first" not in src, \
        "the trade dead-end reply must be gone -- consent with nothing staged falls through to chat"
    # execution must be gated behind a truthy staged trade, never unconditional
    assert "if _staged:" in src, "consent execution must be guarded by an actual staged trade"
    print("PASS test_consent_block_no_longer_dead_ends")


# ── L3: a voice-transcribed consent word must NOT fire a live order ─────────
def test_voice_consent_requires_typed_confirmation():
    src = open(TG.__file__, encoding="utf-8").read()
    # the live-order execution must be gated so a voice/audio-originated consent
    # word asks for a typed confirmation instead of firing.
    assert "if _staged and (is_voice_in or msg.get(\"audio\")):" in src, \
        "voice/audio consent must be intercepted before the staged trade executes"
    assert "I need it" in src and "typed" in src, \
        "the voice-consent intercept must tell the operator to type the word"
    print("PASS test_voice_consent_requires_typed_confirmation")


# ── M3: media-failure messages are distinct, not the generic line ───────────
def test_media_failure_messages_are_specific():
    src = open(TG.__file__, encoding="utf-8").read()
    assert "couldn't pull it from Telegram" in src, "image-decode failure needs its own message"
    assert "couldn't make out any words" in src, "voice-decode failure needs its own message"
    print("PASS test_media_failure_messages_are_specific")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
