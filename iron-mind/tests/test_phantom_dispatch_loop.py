"""2026-06-17: the phantom-dispatch LOOP Alex got stuck in.

He asked for a full three-account live audit. The brain's draft tripped the
phantom-dispatch guard (it said a fix was "in flight" without calling self_fix),
so the OLD guard threw the ENTIRE reply away and returned a canned "say the word"
message. But "say the word" had NO code behind it -- "Fix it"/"Okay" just re-ran
the brain, which again failed to call self_fix -> the canned message looped
forever, and the audit was never delivered.

Two fixes, both verified here:
  A. NEUTRALIZE don't NUKE -- strip only the phantom-dispatch sentence(s) and
     ship the real answer through the remaining guards.
  B. DETERMINISTIC FIX CONSENT -- when the draft was essentially only a phantom
     dispatch, stage an offer; a one-word affirmative then dispatches self_fix
     from CODE (the missing second key). A bare "ok"/"yes" with no fresh offer
     never hijacks a turn.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG


# ---- A. neutralize-don't-nuke ----------------------------------------------
def test_strip_keeps_the_audit_drops_the_claim():
    reply = ("Consolidated book: NVDA 22% (A+), MSFT 14% (A), AVGO 9% (A-).\n"
             "I've dispatched an engineer to fix the feed in the background.\n"
             "Cut the F-graded cyclical in the Roth first.")
    cleaned, n = TG._strip_dispatch_sentences(reply)
    assert n >= 1, "the dispatch sentence must be detected and removed"
    assert "NVDA 22%" in cleaned and "Cut the F-graded" in cleaned, "the audit must survive"
    assert "dispatched an engineer" not in cleaned, "the phantom claim must be gone"
    print("PASS test_strip_keeps_the_audit_drops_the_claim")


def test_strip_noop_on_clean_reply():
    reply = "NVDA stays the anchor at 22%. No changes warranted today."
    cleaned, n = TG._strip_dispatch_sentences(reply)
    assert n == 0 and cleaned == reply
    print("PASS test_strip_noop_on_clean_reply")


# ---- B. deterministic fix consent ------------------------------------------
def test_fix_consent_phrases():
    for yes in ("fix it", "Fix it.", "okay", "Okay", "yes", "go ahead", "do it", "dispatch it"):
        assert TG._is_fix_consent(yes), f"{yes!r} should read as fix consent"
    for no in ("fix it?", "okay let's talk about my training", "what should I fix?", ""):
        assert not TG._is_fix_consent(no), f"{no!r} must NOT read as bare consent"
    print("PASS test_fix_consent_phrases")


def test_bare_consent_without_offer_falls_through(tmp_path, monkeypatch):
    # No staged offer -> _fix_consent_reply returns None -> caller falls through.
    monkeypatch.setattr(TG, "PENDING_FIX_PATH", str(tmp_path / "pending_fix.json"))
    TG._clear_fix_offer()
    assert TG._fix_consent_reply("okay") is None, "a bare 'okay' with no offer must not act"
    print("PASS test_bare_consent_without_offer_falls_through")


def test_offer_then_consent_dispatches_self_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(TG, "PENDING_FIX_PATH", str(tmp_path / "pending_fix.json"))
    import iron_mind_claude as C
    captured = {}

    def _fake_self_fix(task, extra_context=""):
        captured["task"] = task
        return {"ok": True, "dispatched": True}

    monkeypatch.setattr(C, "self_fix", _fake_self_fix)

    TG._stage_fix_offer("Audit all three Robinhood accounts as one portfolio.")
    out = TG._fix_consent_reply("Fix it")
    assert out and "Dispatched the self-fix engineer" in out
    assert "self_fix" not in captured["task"] or "phantom dispatch" in captured["task"]
    assert "Audit all three Robinhood accounts" in captured["task"], "symptom must reach the engineer"
    # consumed exactly once -> a second "fix it" no longer loops a dispatch
    assert TG._fix_consent_reply("fix it") is None, "the offer must be consumed, never loop"
    print("PASS test_offer_then_consent_dispatches_self_fix")


def test_stale_offer_expires(tmp_path, monkeypatch):
    monkeypatch.setattr(TG, "PENDING_FIX_PATH", str(tmp_path / "pending_fix.json"))
    import json as _j
    import time as _t
    with open(TG.PENDING_FIX_PATH, "w") as f:
        _j.dump({"symptom": "x", "ts": _t.time() - (TG._FIX_OFFER_TTL_SEC + 60),
                 "status": "offered"}, f)
    assert TG._fix_consent_reply("okay") is None, "an expired offer must not dispatch"
    print("PASS test_stale_offer_expires")


def test_dispatch_failure_clears_offer(tmp_path, monkeypatch):
    # Even if self_fix raises, the offer is consumed so we never loop a broken dispatch.
    monkeypatch.setattr(TG, "PENDING_FIX_PATH", str(tmp_path / "pending_fix.json"))
    import iron_mind_claude as C
    monkeypatch.setattr(C, "self_fix", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    TG._stage_fix_offer("something broke")
    out = TG._fix_consent_reply("fix it")
    assert out and "failed" in out.lower()
    assert TG._fix_consent_reply("fix it") is None, "failed dispatch must still consume the offer"
    print("PASS test_dispatch_failure_clears_offer")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
