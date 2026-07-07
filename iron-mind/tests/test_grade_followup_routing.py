"""2026-06-15 -- the fabricate-then-suppress "ask again" dead-end.

Live transcript: Alex asks for a compounder, gets a grade, then sends short
follow-ups ("you pick", "I want max compounding growth", "again"). Those carry
no ticker/number/keyword, so _DATA_SIG routed them to the NO-TOOLS path, the
brain restated grades from the prior turn, and the fab guard suppressed every
draft with "made ZERO tool calls -- ask again". Five dead turns on one ask.

Two fixes, pinned here:
  1. _is_data_continuation -> a short follow-up after a grade/data turn routes to
     the TOOL path so the numbers are re-verified live.
  2. _retry_unbacked_live_claim -> if a draft still claims live work with zero
     tool calls (the vague case the ticker-retry can't catch), re-run with tools
     FORCED instead of dead-ending on "ask again".
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG
import iron_mind_fabrication_detector as FAB


def _hist(last_assistant):
    return [{"role": "user", "parts": [{"text": "grade me a compounder"}]},
            {"role": "model", "parts": [{"text": last_assistant}]}]


GRADE_TURN = ("Verdict: INTU B+ 82.8, PCTY A 88.2. ROIC 17.2%, forward P/E 10.3, "
              "upside +70% to target. No veto.")


# ---- Fix 1: continuation routing -------------------------------------------
def test_short_followups_after_grade_turn_route_to_tools():
    for msg in ("you pick", "I want max compounding growth", "again", "yes do it",
                "which one", "more aggressive"):
        assert TG._is_data_continuation(msg, _hist(GRADE_TURN)), f"{msg!r} should continue the data thread"
    print("PASS test_short_followups_after_grade_turn_route_to_tools")


def test_pure_acknowledgments_do_not_route_to_tools():
    for msg in ("thanks", "ok", "perfect", "got it", "nice", "love it"):
        assert not TG._is_data_continuation(msg, _hist(GRADE_TURN)), f"{msg!r} is an ack, not a data ask"
    print("PASS test_pure_acknowledgments_do_not_route_to_tools")


def test_long_message_states_its_own_topic():
    msg = "actually let's switch gears and talk about my training split for next week instead"
    assert not TG._is_data_continuation(msg, _hist(GRADE_TURN))
    print("PASS test_long_message_states_its_own_topic")


def test_followup_after_nondata_turn_is_not_continuation():
    philosophy = "Discipline is the bridge between goals and accomplishment. Hold the line."
    assert not TG._is_data_continuation("you pick", _hist(philosophy))
    print("PASS test_followup_after_nondata_turn_is_not_continuation")


def test_no_history_is_not_continuation():
    assert not TG._is_data_continuation("you pick", [])
    print("PASS test_no_history_is_not_continuation")


# ---- Fix 2: self-heal the zero-tool dead-end -------------------------------
def test_unbacked_live_claim_reruns_with_tools(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    monkeypatch.setattr(FAB, "verify_grade_claims", lambda r, c: [])  # retry comes back clean
    def fake_mcp(cfg, directive, hist, tool_calls_out=None, timeout=240):
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "compounder_score", "result": "{}"})
        return "INTU graded A 86 live this turn"
    monkeypatch.setattr(TG, "claude_mcp", fake_mcp)
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "you pick", [],
                                                 "INTU is the pick", [])
    assert calls and reply == "INTU graded A 86 live this turn", "must ship the tool-backed retry"
    print("PASS test_unbacked_live_claim_reruns_with_tools")


def test_retry_kept_only_if_it_actually_called_tools(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    monkeypatch.setattr(TG, "claude_mcp",
                        lambda cfg, d, h, tool_calls_out=None, timeout=240: "still from memory")
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "you pick", [],
                                                 "ORIGINAL DRAFT", [])
    assert reply == "ORIGINAL DRAFT" and calls == [], "a tool-less retry must NOT replace the original"
    print("PASS test_retry_kept_only_if_it_actually_called_tools")


def test_already_tool_backed_skips_retry(monkeypatch):
    called = {"mcp": False}
    monkeypatch.setattr(TG, "claude_mcp",
                        lambda *a, **k: called.__setitem__("mcp", True) or "x")
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "x", [],
                                                 "draft", [{"name": "compounder_score"}])
    assert reply == "draft" and not called["mcp"], "tool-backed draft needs no retry"
    print("PASS test_already_tool_backed_skips_retry")


def test_non_live_claim_skips_retry(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: False)
    called = {"mcp": False}
    monkeypatch.setattr(TG, "claude_mcp",
                        lambda *a, **k: called.__setitem__("mcp", True) or "x")
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "how are you", [],
                                                 "doing great, just chatting", [])
    assert reply == "doing great, just chatting" and not called["mcp"]
    print("PASS test_non_live_claim_skips_retry")


# ---- Wave 2 (red-team): broadened live-work + grade-ask routing + retry rigor --
def test_broadened_live_work_claims_caught():
    for p in ("I just checked the live numbers", "Pulled it up live",
              "Verified against current filings", "Fresh off the compounder engine",
              "I scored everything just now", "I ran the engine"):
        assert FAB.claims_live_tool_work(p), f"{p!r} is a live-work claim"
    # a normal answer with none of these must NOT trip it
    assert not FAB.claims_live_tool_work("I think quality compounders do well over time")
    print("PASS test_broadened_live_work_claims_caught")


def test_explicit_grade_ask_routes_to_tools_any_length():
    for msg in ("how would you grade it today", "is it still A tier",
                "rank these three for me by compounder score please now",
                "which is the strongest", "what's the best compounder"):
        assert TG._is_data_continuation(msg, []), f"{msg!r} is a grade ask -> tools"
    print("PASS test_explicit_grade_ask_routes_to_tools_any_length")


def test_soft_grade_triggers_retry_path(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: False)  # no live phrase
    monkeypatch.setattr(FAB, "verify_grade_claims", lambda r, c: [])    # retry comes back clean
    def fake_mcp(cfg, directive, hist, tool_calls_out=None, timeout=240):
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "compounder_score", "result": "{}"})
        return "DECK graded A 88 live"
    monkeypatch.setattr(TG, "claude_mcp", fake_mcp)
    # 'DECK is a strong A' has no live phrase but IS an unbacked soft grade
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "you pick", [],
                                                 "DECK is a strong A, your best one", [])
    assert calls and "live" in reply, "an unbacked soft grade must trigger the tool-forced retry"
    print("PASS test_soft_grade_triggers_retry_path")


def test_retry_rejected_when_tool_irrelevant(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    def fake_mcp(cfg, directive, hist, tool_calls_out=None, timeout=240):
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "send_telegram_note"})  # NOT a grade/price tool
        return "still A from memory"
    monkeypatch.setattr(TG, "claude_mcp", fake_mcp)
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "you pick", [],
                                                 "ORIGINAL", [])
    assert reply == "ORIGINAL", "a retry backed by an irrelevant tool must NOT ship"
    print("PASS test_retry_rejected_when_tool_irrelevant")


def test_retry_rejected_when_residual_grade_unbacked(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    monkeypatch.setattr(FAB, "verify_grade_claims", lambda r, c: [{"ticker": "DECK"}])  # still unbacked
    def fake_mcp(cfg, directive, hist, tool_calls_out=None, timeout=240):
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "compounder_score", "result": "{}"})
        return "DECK A 99 (still made up)"
    monkeypatch.setattr(TG, "claude_mcp", fake_mcp)
    reply, calls = TG._retry_unbacked_live_claim({"label": "Iron Mind"}, "you pick", [],
                                                 "ORIGINAL", [])
    assert reply == "ORIGINAL", "a retry whose grades are STILL unbacked must not ship"
    print("PASS test_retry_rejected_when_residual_grade_unbacked")


def test_has_relevant_tool():
    assert TG._has_relevant_tool([{"name": "mcp__ironmind__compounder_score"}])
    assert TG._has_relevant_tool([{"name": "get_equity_quotes"}])
    assert not TG._has_relevant_tool([{"name": "send_note"}, {"name": "search_web"}])
    print("PASS test_has_relevant_tool")


# ---- 2026-06-28: the introspection / self-audit dead-end -------------------
# Alex: "study your whole layout and architecture are you happy where stand now
# or do you need anything from me?" The draft claimed live work, called no tool,
# and the grade/price heal (which names a ticker) couldn't help -> the guard
# punted "made ZERO tool calls -- ask again". A self-audit question's live work
# is diagnose_self_health / fs_read / recall, not a grade pull; it now heals via
# a general retry that accepts ANY real tool call.
def test_introspection_question_detected():
    for q in ("study your whole layout and architecture are you happy where stand "
              "now or do you need anything from me?",
              "are you happy with your setup",
              "how are you wired",
              "do you need anything from me",
              "what does your architecture look like",
              "is your system healthy",
              "go run a self-audit"):
        assert TG._is_introspection_question(q), f"{q!r} is an introspection question"
    print("PASS test_introspection_question_detected")


def test_stock_questions_are_not_introspection():
    for q in ("you pick", "I want max compounding growth", "grade DECK for me",
              "how would you grade it today", "what's the best compounder",
              "look at the board", "audit my book", "again"):
        assert not TG._is_introspection_question(q), f"{q!r} is NOT introspection"
    print("PASS test_stock_questions_are_not_introspection")


def test_introspection_live_claim_heals_with_any_tool(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    def fake_mcp(cfg, directive, hist, tool_calls_out=None, timeout=240):
        assert "LIVE-WORK RETRY" in directive, "introspection heal must use the general directive"
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "diagnose_self_health", "result": '{"ok":true}'})
        return "Ran diagnose_self_health: healthy. Architecture is sound."
    monkeypatch.setattr(TG, "claude_mcp", fake_mcp)
    reply, calls = TG._retry_unbacked_live_claim(
        {"label": "Iron Mind"},
        "study your architecture, are you happy or do you need anything from me?",
        [], "I audited my architecture live and it's all green", [])
    assert calls and "diagnose_self_health" in calls[0]["name"]
    assert "healthy" in reply, "must ship the tool-backed introspection answer, not the punt"
    print("PASS test_introspection_live_claim_heals_with_any_tool")


def test_introspection_heal_keeps_original_if_no_tool(monkeypatch):
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    monkeypatch.setattr(TG, "claude_mcp",
                        lambda cfg, d, h, tool_calls_out=None, timeout=240: "still from memory, no tool")
    reply, calls = TG._retry_unbacked_live_claim(
        {"label": "Iron Mind"}, "are you happy with your architecture?",
        [], "ORIGINAL INTROSPECTION DRAFT", [])
    assert reply == "ORIGINAL INTROSPECTION DRAFT" and calls == [], \
        "a tool-less introspection retry must fall through to the guard"
    print("PASS test_introspection_heal_keeps_original_if_no_tool")


def test_stock_live_claim_still_uses_grade_path(monkeypatch):
    # A live-work claim on a STOCK question must NOT take the general path -- it
    # must still force the compounder/price tools and reject an irrelevant retry.
    monkeypatch.setattr(FAB, "claims_live_tool_work", lambda r: True)
    def fake_mcp(cfg, directive, hist, tool_calls_out=None, timeout=240):
        assert "LIVE-DATA RETRY" in directive, "stock heal must use the grade/price directive"
        if tool_calls_out is not None:
            tool_calls_out.append({"name": "send_note"})  # irrelevant tool
        return "still A from memory"
    monkeypatch.setattr(TG, "claude_mcp", fake_mcp)
    reply, calls = TG._retry_unbacked_live_claim(
        {"label": "Iron Mind"}, "grade DECK for me", [], "ORIGINAL", [])
    assert reply == "ORIGINAL", "stock path must reject an irrelevant-tool retry"
    print("PASS test_stock_live_claim_still_uses_grade_path")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
