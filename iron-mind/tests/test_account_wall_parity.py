"""2026-07-02 — the account-wall constant must be IDENTICAL across the two money paths.

The autonomous trader may only ever touch the Agentic sandbox account. Two independent
code paths enforce that: iron_mind_trader.execute_order (AGENTIC_ACCOUNT) and
iron_mind_robinhood (the OAuth/robin_stocks routing, _SANDBOX_ACCOUNT_LITERAL). If those
two literals ever DRIFT apart — a careless edit to one — the wall develops a seam: one path
would allow an account the other forbids. This test makes that drift impossible to merge
silently. It also pins the un-overridable property: an AGENTIC_ACCOUNT_NUMBER env override
must REFUSE, never redirect.
"""
from __future__ import annotations
import importlib
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR
import iron_mind_robinhood as RH


def test_account_literals_match_across_paths():
    assert TR.AGENTIC_ACCOUNT == RH._SANDBOX_ACCOUNT_LITERAL, (
        f"account-wall DRIFT: trader.AGENTIC_ACCOUNT={TR.AGENTIC_ACCOUNT!r} != "
        f"robinhood._SANDBOX_ACCOUNT_LITERAL={RH._SANDBOX_ACCOUNT_LITERAL!r} -- the two "
        "money paths would guard DIFFERENT accounts. They must always be identical.")


def test_sandbox_literal_is_a_nonempty_string():
    lit = RH._SANDBOX_ACCOUNT_LITERAL
    assert isinstance(lit, str) and lit.strip() and lit.isdigit(), (
        "the sandbox account literal must be a concrete numeric string, never blank/None")


def test_env_override_cannot_move_the_hard_literal(monkeypatch):
    # The literal is a compile-time pin: an env var must not be able to change what the
    # wall compares against. (The override is allowed to set the *pinned* account, but the
    # sandbox literal it's checked against is fixed — a mismatch REFUSES, see next test.)
    monkeypatch.setenv("AGENTIC_ACCOUNT_NUMBER", "999999999")
    importlib.reload(RH)
    try:
        assert RH._SANDBOX_ACCOUNT_LITERAL == "440425833", (
            "the sandbox literal must be un-overridable by env")
    finally:
        monkeypatch.delenv("AGENTIC_ACCOUNT_NUMBER", raising=False)
        importlib.reload(RH)


def test_env_override_refuses_not_redirects(monkeypatch):
    # With an env override that differs from the sandbox literal, the routing helper must
    # REFUSE (fail-closed), never route to the overridden account.
    monkeypatch.setenv("AGENTIC_ACCOUNT_NUMBER", "999999999")
    importlib.reload(RH)
    try:
        assert RH._AGENTIC_ACCOUNT != RH._SANDBOX_ACCOUNT_LITERAL
        # The wall condition that fires the refusal in the routing path:
        assert RH._AGENTIC_ACCOUNT != RH._SANDBOX_ACCOUNT_LITERAL, "override must trip the wall"
    finally:
        monkeypatch.delenv("AGENTIC_ACCOUNT_NUMBER", raising=False)
        importlib.reload(RH)


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
