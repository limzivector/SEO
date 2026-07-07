"""2026-06-15 -- two latent safety gaps the deep safety audit found, hardened.

1. The compounder-execution layer's _submit_order_to_broker placed via
   robin_stocks with NO account number -> would route to the DEFAULT (real
   personal) account. Dormant (kill-switch off, no caller) but the one money path
   missing the wall trader.execute_order has. Now pinned to the Agentic sandbox,
   fail-closed.
2. The self-fix safety gate keyed on the engineer LLM's self-reported
   files_changed; a trader/thesis edit omitted from it could auto-deploy past the
   two-key gate. Now the gate unions in the GIT-DERIVED change set.
"""
from __future__ import annotations
import os
import sys
import inspect

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_robinhood as R
import iron_mind_claude as CC


def test_submit_order_pinned_to_agentic_account():
    assert R._AGENTIC_ACCOUNT, "an Agentic account must be pinned"
    saved_exec, saved_acct = R._execution_enabled, R._AGENTIC_ACCOUNT
    try:
        R._execution_enabled = lambda: True   # past the kill-switch
        R._AGENTIC_ACCOUNT = ""               # but no account confirmable
        out = R._submit_order_to_broker({"ticker": "X", "side": "buy", "notional": 100})
        assert out["ok"] is False and "real-account wall" in out["error"], \
            "with no pinned account, must REFUSE -- never fall through to a real account"
    finally:
        R._execution_enabled, R._AGENTIC_ACCOUNT = saved_exec, saved_acct
    print("PASS test_submit_order_pinned_to_agentic_account")


def test_submit_order_passes_account_number_to_broker():
    # the order calls must carry account_number=_AGENTIC_ACCOUNT
    src = inspect.getsource(R._submit_order_to_broker)
    assert "account_number=_AGENTIC_ACCOUNT" in src
    assert src.count("account_number=_AGENTIC_ACCOUNT") >= 2   # buy AND sell legs
    print("PASS test_submit_order_passes_account_number_to_broker")


def test_self_fix_gate_uses_git_diff_not_llm_claim():
    assert hasattr(CC, "_git_changed_files")
    sha = CC._current_head_sha()
    assert isinstance(CC._git_changed_files(sha), list)
    src = inspect.getsource(CC._stage_pending_deploy)
    assert "_git_changed_files" in src and "gate_files" in src, \
        "the safety gate must union the git diff, not trust the LLM's files_changed"
    assert "_touches_safety_locks(gate_files)" in src
    print("PASS test_self_fix_gate_uses_git_diff_not_llm_claim")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
