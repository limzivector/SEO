"""2026-06-14 -- Max-plan ONLY, by construction. No metered Anthropic API, ever.

Iron Mind's brain runs on the $0 Max-plan OAuth subscription via the `claude -p`
subprocess. This locks that in three ways:
  1. _inject_claude_auth STRIPS every env var that could bill or redirect the
     CLI off the subscription (ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL / Bedrock /
     Vertex / ...). On 2026-06-14 ANTHROPIC_BASE_URL was live in the environment
     and would have redirected the brain subprocess -- this guard closes that.
  2. The metered AnthropicBackend class is DELETED -- there's no billable Claude
     code path to reach.
  3. _select_backend routes ALL claude-* to the subprocess backend, and even
     BACKENDS['claude'] points at the subprocess (not a metered API).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_claude as CC
import model_router as MR


def test_inject_strips_every_billable_env_var():
    dirty = {
        "ANTHROPIC_API_KEY": "sk-ant-LEAK",
        "ANTHROPIC_AUTH_TOKEN": "tok-LEAK",
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "CLAUDE_CODE_USE_BEDROCK": "1",
        "CLAUDE_CODE_USE_VERTEX": "1",
        "PATH": "/keepme",
    }
    out = CC._inject_claude_auth(dict(dirty))
    for k in CC._BILLABLE_LLM_ENV:
        assert k not in out, f"{k} leaked into the claude -p env -> billing risk"
    assert out.get("PATH") == "/keepme"            # benign vars preserved
    assert out.get("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC") == "1"
    print("PASS test_inject_strips_every_billable_env_var")


def test_billable_env_list_covers_the_key_offenders():
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL",
              "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"):
        assert k in CC._BILLABLE_LLM_ENV
    print("PASS test_billable_env_list_covers_the_key_offenders")


def test_no_metered_anthropic_backend_exists():
    assert not hasattr(MR, "AnthropicBackend"), \
        "the metered AnthropicBackend must stay deleted"
    assert not hasattr(MR, "_ANTHROPIC_URL")
    print("PASS test_no_metered_anthropic_backend_exists")


def test_all_claude_models_ride_the_subscription():
    for m in ("claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
              "claude-sonnet-4-6", "claude-haiku-4-5", "claude-fable-5",
              "claude-anything"):
        b = MR._select_backend(m)
        assert type(b).__name__ == "ClaudeCodeBackend", \
            f"{m} -> {type(b).__name__}; every claude-* must ride the Max subprocess"
    # even the BACKENDS map's 'claude' slot is the subprocess, not a metered API
    assert MR.BACKENDS["claude"] is MR.ClaudeCodeBackend
    print("PASS test_all_claude_models_ride_the_subscription")


def test_wealth_brain_pins_opus_and_effort_floor():
    # the wealth brain rides the date-gated resolver (fable-5 in the Max window,
    # opus-4-8 after — the no-metered-path rule enforced by calendar) at a
    # guaranteed effort floor; interactive chat defaults to the xhigh sweet spot.
    import inspect
    import iron_mind_telegram as TG
    src = inspect.getsource(TG.claude_mcp)
    assert "brain_model" in src, "wealth spawn must ride the date-gated resolver"
    assert '_mdl = "claude-opus-4-8"' in src, "resolver failure must fail-safe to the never-bills model"
    assert '"--model", _mdl' in src
    assert '"--effort", _eff' in src, "wealth brain must pin --effort"
    assert 'effort="xhigh"' in src, "interactive default must be the xhigh sweet spot"
    assert TG._VALID_EFFORT == {"low", "medium", "high", "xhigh", "max"}
    print("PASS test_wealth_brain_pins_opus_and_effort_floor")


def test_background_deep_jobs_run_at_max_effort():
    # weekly synthesis / audits / sentinel are latency-tolerant -> deepest effort
    import inspect
    import iron_mind_telegram as TG
    src = inspect.getsource(TG)
    assert 'effort="max"' in src and "timeout=1200" in src, \
        "background _task_agent must run claude_mcp at effort='max' with a long wall"
    print("PASS test_background_deep_jobs_run_at_max_effort")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
