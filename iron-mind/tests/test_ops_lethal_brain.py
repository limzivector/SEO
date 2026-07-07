"""Per-bot brain split (2026-07-01, Alex's call): OPS=@Becerra_Bot on Sonnet 5
(Max-included, ~40% faster) for dispatch/estimates/walk-and-talk; WEALTH=Iron Mind
on the date-gated frontier resolver (fable-5 in-window -> opus-4-8) because the
money brain + armed trader must not trade intelligence for speed. Safety gates
untouched (lethal = precise, not ungated)."""
from __future__ import annotations
import inspect
import iron_mind_telegram as TG


def test_ops_rides_sonnet5_wealth_rides_resolver():
    src = inspect.getsource(TG.claude_mcp)
    # ops (not is_wealth) -> OPS_MODEL; wealth -> brain_model() resolver
    assert "if is_wealth:" in src and "brain_model" in src, "wealth must ride the resolver"
    assert "_mdl = OPS_MODEL" in src, "ops must ride the OPS_MODEL pin (Sonnet 5), not the resolver"
    assert '"--model", _mdl' in src


def test_ops_model_is_sonnet5_and_free_on_max():
    # default OPS_MODEL is Sonnet 5 (verified Max-included); env-overridable one-liner
    assert TG.OPS_MODEL == "claude-sonnet-5"


def test_wealth_failsafe_is_never_bill_model():
    src = inspect.getsource(TG.claude_mcp)
    assert '_mdl = "claude-opus-4-8"' in src, \
        "a resolver import failure on the wealth path must fail-safe to the always-included model"


def test_effort_floor_applies_to_both():
    src = inspect.getsource(TG.claude_mcp)
    assert '"--effort", _eff' in src
    assert '_eff = effort if effort in _VALID_EFFORT else "xhigh"' in src
    assert TG._VALID_EFFORT == {"low", "medium", "high", "xhigh", "max"}


def test_ops_invoice_still_routes_through_outbound_gate():
    # lethal != ungated: the money-outbound path must still hit the gate.
    import iron_mind_ops_client as OC
    assert "require_explicit_instruction" in inspect.getsource(OC.ops_draft_invoice)


def test_ops_is_wealth_still_only_iron_mind():
    # the broker feed stays wealth-only — ops must NOT get the RH household.
    src = inspect.getsource(TG.claude_mcp)
    assert 'is_wealth = cfg.get("label") == "Iron Mind"' in src


def test_wealth_never_runs_sonnet():
    # the money brain must never be pinned to the lighter model.
    src = inspect.getsource(TG.claude_mcp)
    # OPS_MODEL is only assigned in the else (non-wealth) branch
    i_else = src.rfind("_mdl = OPS_MODEL")
    i_wealth = src.rfind("brain_model", 0, i_else)
    assert i_wealth != -1 and i_wealth < i_else, "wealth resolver must precede the ops pin (separate branches)"
