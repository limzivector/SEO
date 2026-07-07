"""Fable-5 Max-economics window (2026-07-01, Alex's call). Locks:
brain_model() is fable-5 through FABLE_WINDOW_END and opus-4-8 after (the revert
happens by calendar — the no-metered-path rule can't be broken by forgetting);
the consult chain drops every fable rung post-window (a fallback that bills is
not a fallback); a fable cap error counts as model-unavailable (chain degrades)
while non-fable rate limits still never burn the chain; every spawn site rides
the resolver with an opus fail-safe.
"""
from __future__ import annotations
from datetime import datetime
from zoneinfo import ZoneInfo
import model_router as MR

PT = ZoneInfo("America/Los_Angeles")


def test_window_default_is_retired_opus_now():
    # 2026-07-01: the Fable weekly 50% bucket ran out EARLY, so the window was
    # retired — the default resolver returns opus-4-8 for today/future and never
    # touches Fable unprompted (no-metered-path).
    assert MR.brain_model() == "claude-opus-4-8"
    future = datetime(2027, 1, 1, tzinfo=PT)
    assert MR.brain_model(future) == "claude-opus-4-8"


def test_brain_model_gate_logic(monkeypatch):
    # The gate itself still works if FABLE_WINDOW_END is ever pushed to a future
    # date (e.g. spending a fresh weekly bucket on deep work): before end -> fable,
    # after -> opus. Deterministic via an explicit window, not the retired default.
    monkeypatch.setattr(MR, "FABLE_WINDOW_END", "2026-07-07")
    assert MR.brain_model(datetime(2026, 7, 7, 23, 0, tzinfo=PT)) == "claude-fable-5"
    assert MR.brain_model(datetime(2026, 7, 8, 0, 5, tzinfo=PT)) == "claude-opus-4-8"


def test_chain_drops_fable_after_window(monkeypatch):
    monkeypatch.setattr(MR, "brain_model", lambda now=None: "claude-opus-4-8")
    chain = MR._strategic_chain()
    assert chain[0] == "claude-opus-4-8"
    assert all(not m.startswith("claude-fable") for m in chain), \
        "post-window the chain must contain ZERO fable rungs (they bill)"


def test_chain_in_window_starts_fable_falls_to_opus(monkeypatch):
    monkeypatch.setattr(MR, "brain_model", lambda now=None: "claude-fable-5")
    chain = MR._strategic_chain()
    assert chain[0] == "claude-fable-5" and chain[1] == "claude-opus-4-8"


def test_fable_cap_error_is_model_unavailable_fable_only():
    cap = "You have reached your weekly limit. Upgrade to continue."
    assert MR._is_model_unavailable(cap, model="claude-fable-5")
    assert not MR._is_model_unavailable(cap, model="claude-opus-4-8"), \
        "non-fable rate/limit errors must NEVER burn the chain (by design)"
    assert not MR._is_model_unavailable("rate limit exceeded", model="claude-opus-4-8")


def test_trader_rides_resolver_with_never_bill_failsafe():
    import iron_mind_trader as T
    assert T.TRADER_MODEL == "claude-opus-4-8", \
        "the fail-safe constant must be the model that can never bill"
    assert callable(T._trader_brain_model)
    import inspect
    src = inspect.getsource(T._run_claude)
    assert "_trader_brain_model()" in src
    assert 'claude-opus-4-8' in src and "is_error" in src, \
        "fable turn failure must one-shot degrade to opus"


def test_telegram_spawns_ride_resolver():
    src = open("iron_mind_telegram.py", encoding="utf-8").read()
    assert '"--model", "claude-fable-5"' not in src, "no hardcoded fable pin may remain"
    assert src.count("brain_model") >= 2, "both wealth spawn sites must use the resolver"


def test_advisor_rides_resolver():
    src = open("iron_mind_advisor.py", encoding="utf-8").read()
    assert '_advisor_brain_model()' in src
    assert '"--model", "claude-fable-5"' not in src
