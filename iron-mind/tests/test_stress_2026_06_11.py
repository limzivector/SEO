"""2026-06-11 adversarial stress suite.

Every case here is modeled on a failure class that REACHED PRODUCTION this
week, plus the nearby variants that haven't yet:
  1. Trade-consent gate: exact-match only -- negation, questions, and longer
     sentences containing a consent word must NEVER fire the second key.
  2. Fabrication extractor precision: real grades attributed to the right
     ticker (em-dash, number-first, multi-name lines) AND zero false owners
     (section headers, far-away tickers, percent noise).
  3. Live-work claim detector: past-tense this-turn tool claims caught;
     instructions/futures not flagged.
  4. Wash-sale BUY gate: a frozen name cannot be bought in the sandbox, an
     expired freeze cannot block one.
  5. send() chunking: never splits mid-word, never drops or duplicates text.
  6. chain_exposure: fail-closed on every malformed portfolio.
  7. Verdict continuity + spine + no-command doctrine present in the chat brain.
Pure functions, no network.
"""
from __future__ import annotations
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG
import iron_mind_trader as TR
import iron_mind_fabrication_detector as FD


# ──────────────────────────────────────────────────────────────────────────────
# 1. Trade-consent gate (the second key) -- exact match or nothing
# ──────────────────────────────────────────────────────────────────────────────
def test_consent_positives():
    for msg in ("execute", "Execute.", "EXECUTE!!", " execute it ", "Send it",
                "fire", "Fire it!", "yes execute", "Pull the trigger.",
                "execute the trade"):
        assert TG._is_trade_consent(msg), f"{msg!r} is consent and must fire"


def test_consent_negation_and_questions_never_fire():
    for msg in ("don't execute", "do not execute", "don't execute it",
                "should I execute?", "execute?", "when should we execute",
                "never execute this", "cancel the execute", "hold fire",
                "ceasefire", "fire sale on MSFT?", "misfire",
                "execute it later", "execute tomorrow", "execute order 66",
                "we could send it next week", "yes", "ok", "go", "do it",
                "", None):
        assert not TG._is_trade_consent(msg), \
            f"{msg!r} is NOT consent and must never place a trade"
    # "execute?" normalizes to "execute" via rstrip -- document the intent:
    # a bare question mark on the exact phrase is treated as consent ONLY if
    # the phrase alone survives normalization. Verify the dangerous ones:
    assert not TG._is_trade_consent("should we execute?")
    assert not TG._is_trade_consent("are you sure we should send it")


def test_consent_voice_style_whitespace():
    assert TG._is_trade_consent("  Execute it.  ")
    assert not TG._is_trade_consent("execute it but only half")


# ──────────────────────────────────────────────────────────────────────────────
# 2. Fabrication extractor precision (the 09:45/13:35 suppression class)
# ──────────────────────────────────────────────────────────────────────────────
def _claims(text):
    return {(t, c) for t, _g, c in FD.extract_claimed_grades(text)}


def test_extract_emdash_and_number_first():
    assert ("NVDA", 96.2) in _claims("NVDA — A+ (96.2), the top grade")
    assert ("TSM", 88.0) in _claims("TSM scores 88.0 — A on hybrid_live basis")


def test_extract_multi_name_line_attributes_each_to_nearest():
    got = _claims("NVDA — A+ (96.2), TSM — A (88.0), MU — F (32.4)")
    assert ("NVDA", 96.2) in got and ("TSM", 88.0) in got and ("MU", 32.4) in got
    # and nothing cross-attributed
    assert ("NVDA", 32.4) not in got and ("MU", 96.2) not in got


def test_section_header_is_never_an_owner():
    # the exact production false positive: header words paired with a real
    # grade further down the line killed two legitimate audits
    got = _claims("WHERE THE 13.3K GOES: DECK — B+ (78.1) is the landing spot")
    assert got == {("DECK", 78.1)}, got


def test_far_away_grade_has_no_owner():
    # ticker 60+ chars before the pair, no nearer ticker -> nobody's claim
    txt = ("NVDA is the largest position in the household book and after "
           "much deliberation the final composite came to A (90.0)")
    assert _claims(txt) == set(), "a grade >48 chars from any ticker is unowned"


def test_percent_and_price_noise_not_grades():
    for txt in ("MU capex ran 97.8% of OCF across the cycle",
                "AMZN fell 2.4% today on volume",
                "DECK at 113.5 looks cheap vs history",
                "a B (50x) multiple would be absurd"):
        assert _claims(txt) == set(), f"noise extracted as a grade: {txt!r}"


def test_lowercase_prose_never_extracts():
    assert _claims("the plan gets an A from me, maybe 95.0 percent odds") == set()


# ──────────────────────────────────────────────────────────────────────────────
# 3. Live-work claim detector (the 23:22/23:30 double-fabrication class)
# ──────────────────────────────────────────────────────────────────────────────
def test_live_work_claims_caught():
    for txt in ("All 16 names scored live this turn.",
                "I just ran the engine on the full board.",
                "Cache-bypassed and re-scored fresh: MU F (32.4).",
                "graded live a minute ago, timestamped 23:25"):
        assert FD.claims_live_tool_work(txt), f"missed live-work claim: {txt!r}"


def test_future_and_instruction_not_flagged():
    for txt in ("Say 'go again' and I'll grade the board for you.",
                "I can run it fresh whenever you want.",
                "Next audit will pull live SEC data."):
        assert not FD.claims_live_tool_work(txt), f"false flag: {txt!r}"


# ──────────────────────────────────────────────────────────────────────────────
# 4. Wash-sale BUY gate in validate_sandbox
# ──────────────────────────────────────────────────────────────────────────────
def _snap(cash=20000.0):
    return {"total_equity": 20000.0, "cash": cash, "positions": {}}


def test_frozen_name_buy_blocked(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {"MSFT": "2099-01-01"})
    v = TR.validate_sandbox(
        [{"ticker": "MSFT", "side": "buy", "notional": 1000, "reason": "dip"}],
        _snap())
    assert not v["approved"], "buying a wash-frozen name must be blocked"
    assert any("FROZEN" in x for x in v["violations"]), v["violations"]


def test_unfrozen_name_buy_passes_gate(monkeypatch):
    monkeypatch.setattr(TR, "_load_wash_freezes", lambda: {"MSFT": "2099-01-01"})
    v = TR.validate_sandbox(
        [{"ticker": "DECK", "side": "buy", "notional": 1000,
          "reason": "quality compounder entry"}], _snap())
    assert not any("FROZEN" in x for x in v.get("violations", [])), \
        "freeze on MSFT must not leak onto DECK"


def test_expired_freeze_self_cleans():
    p = TR.WASH_FREEZES_PATH
    orig = p.read_text(encoding="utf-8") if p.exists() else None
    try:
        p.write_text(json.dumps({"ZZZT": "2020-01-01"}), encoding="utf-8")
        assert "ZZZT" not in TR._load_wash_freezes(), \
            "an expired freeze must drop out, never block forever"
    finally:
        if orig is not None:
            p.write_text(orig, encoding="utf-8")


# ──────────────────────────────────────────────────────────────────────────────
# 5. send() chunking: lossless, never mid-word
# ──────────────────────────────────────────────────────────────────────────────
def _chunks_of(text, monkeypatch):
    sent = []
    monkeypatch.setattr(TG, "_tg", lambda tok, m, **kw: sent.append(kw["text"]))
    TG.send("tok", 1, text)
    return sent


def test_long_message_never_splits_midword(monkeypatch):
    words = ("compounding " * 900).strip()      # ~10.8k chars of real words
    chunks = _chunks_of(words, monkeypatch)
    assert len(chunks) >= 3
    for ch in chunks:
        assert ch == ch.strip() or ch.endswith("\n"), "chunk edges must be clean"
        for piece in (ch[:12], ch[-12:]):
            assert "compoundin" not in piece or "compounding" in ch[-12:] + " " \
                or piece.endswith("compounding"), f"mid-word cut: ...{piece!r}"
    # lossless: every word survives, none duplicated
    assert " ".join(" ".join(chunks).split()) == words


def test_unbroken_blob_still_sends(monkeypatch):
    blob = "A" * 9001                            # no spaces anywhere
    chunks = _chunks_of(blob, monkeypatch)
    assert "".join(chunks) == blob, "no-boundary text must hard-split, not loop/drop"
    assert all(len(c) <= 4000 for c in chunks)


def test_empty_reply_sends_placeholder(monkeypatch):
    assert _chunks_of("", monkeypatch) == ["(no reply)"]


# ──────────────────────────────────────────────────────────────────────────────
# 6. chain_exposure fail-closed on malformed portfolios
# ──────────────────────────────────────────────────────────────────────────────
def test_chain_exposure_malformed_inputs():
    assert TR.chain_exposure({"ok": True, "total_value": 0, "by_ticker": {}}) is None
    assert TR.chain_exposure({"ok": True, "total_value": None}) is None
    assert TR.chain_exposure({"ok": True, "total_value": "garbage"}) is None
    assert TR.chain_exposure({}) is None
    bad_val = {"ok": True, "total_value": 1000.0,
               "by_ticker": {"NVDA": {"value": None}, "TSM": {}}}
    ce = TR.chain_exposure(bad_val)
    assert ce is not None and ce["dollars"] == 0.0, "None values coerce to 0, not crash"


# ──────────────────────────────────────────────────────────────────────────────
# 7. Doctrine pins: verdict continuity, spine, no-command rule in the chat brain
# ──────────────────────────────────────────────────────────────────────────────
def test_verdict_continuity_in_chat_brain():
    s = TG.IM_SYSTEM
    assert "VERDICT CONTINUITY" in s
    assert "stays OPEN until Alex executes it or you explicitly withdraw" in s
    assert "wash-sale freeze on a name = there IS an open harvest plan" in s


def test_spine_and_no_commands_in_chat_brain():
    s = TG.IM_SYSTEM
    assert "THE SPINE" in s
    assert "NO SLASH COMMANDS" in s
    assert "Pressure is not information" in s


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
