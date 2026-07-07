"""2026-06-17 -- the phantom-dispatch guard nuked a live AUDIT.

The 12:19 three-account audit was replaced wholesale by the self_fix message:
_DISPATCH_CLAIM_RE matched a stray phrase in the audit reply, _strip_dispatch_
sentences couldn't locate it, and the guard suppressed the ENTIRE audit. That guard
is for engineering/self-repair turns only -- an investment audit must never enter
it. Fix: gate the phantom-dispatch check on engineering INTENT in the user's message.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


# a reply that DOES match the dispatch-claim regex (a phantom 'fix in flight' line)
_DISPATCH_REPLY = "Sloud, I dispatched an engineer to fix it and it's running in the background."


def test_audit_intent_is_not_engineering():
    for q in (
        "Audit all three Robinhood accounts as one portfolio, deploy every dollar of idle cash",
        "grade my whole book and tell me what to sell",
        "should I concentrate harder into NVDA",
        "thinking of tax loss harvesting MELI and MSFT into Google",
    ):
        assert T._is_engineering_intent(q) is False, q


def test_fix_intent_is_engineering():
    for q in ("fix yourself", "fix it", "why is this happening", "you're broken",
              "the audit is wedged", "debug this", "Iron mind needs surgery"):
        assert T._is_engineering_intent(q) is True, q


def test_gate_blocks_phantom_guard_on_audit_but_not_on_fix():
    # the dispatch regex DOES match the reply...
    assert T._claimed_dispatch_without_calling(_DISPATCH_REPLY, []) is True
    # ...but the GATE (intent AND claim) means an AUDIT turn never enters the guard
    audit = "audit my book and deploy the idle cash"
    assert (T._is_engineering_intent(audit)
            and T._claimed_dispatch_without_calling(_DISPATCH_REPLY, [])) is False
    # ...while a genuine fix turn still trips it
    fixq = "fix yourself"
    assert (T._is_engineering_intent(fixq)
            and T._claimed_dispatch_without_calling(_DISPATCH_REPLY, [])) is True


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
