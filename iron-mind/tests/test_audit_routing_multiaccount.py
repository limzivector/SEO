"""2026-06-17 -- the multi-account audit that WEDGED live.

Alex's natural 3-account audit ("Full fresh audit across all three Robinhood
accounts ... treat as ONE portfolio ... deploy the cash") never reached the
deterministic fast audit path: (1) the intent regex had no `account` noun, and
(2) a `len(t) > 800` cap kicked long PROSE onto the brain free-style path, which
hung (idle-kill -> fallback tool hang -> 1080s wall -> 'something wedged').

Fix: add `account(s)` (and `three/3/robinhood` qualifiers) to the noun set, and
gate the pasted-dump exclusion on TABULAR STRUCTURE (many newlines AND many $),
never on prose length. These assert the heaviest live turn routes to the fast,
can't-time-out path.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


EXACT_LIVE_PROMPT = (
    "Full fresh audit across all three Robinhood accounts — Individual, Roth, "
    "Agentic — graded this turn, no stale numbers. Treat the three as ONE "
    "portfolio: give me consolidated household weights (every position as a % of "
    "the whole ~$438k, not per-account), so I can see my real concentration and "
    "failure modes across all of it.\n\n"
    "Then make the absolute best max-growth decision with every dollar of idle "
    "cash in all three accounts combined. I'm a pig: concentrate hard into the "
    "highest-conviction A+ names, cut the D/F dead weight, no diworsification. "
    "Tell me exactly what to BUY/ADD/CONCENTRATE and what to SELL — sized for "
    "real impact, verdict first.\n\n"
    "Be tax-smart on the routing: do all the cutting and rotating in the Roth "
    "first (0% tax), and flag any taxable-account sell where the tax hit changes "
    "the call. For each move give me the downside and the kill-trigger. Don't "
    "hedge — give me the conviction call."
)


def test_exact_live_prompt_routes_to_fast_audit():
    # This is the verbatim message that wedged the bot. It MUST route to the
    # deterministic path now (the whole point of the fix).
    assert T._is_portfolio_audit(EXACT_LIVE_PROMPT) is True


def test_multiaccount_phrasings_route():
    for q in (
        "audit all my accounts",
        "audit across all three Robinhood accounts",
        "review all three accounts and tell me what to sell",
        "grade my whole portfolio fresh",
        "full audit on all my holdings and which to sell",
        "re-grade everything and treat it as one book",
        "rate every position I hold",
    ):
        assert T._is_portfolio_audit(q) is True, q


def test_long_prose_no_longer_excluded():
    # >800 chars of prose used to be wrongly excluded; structure (not length) gates now.
    long_prose = EXACT_LIVE_PROMPT + (" " + "I want maximum compounding growth. " * 20)
    assert len(long_prose) > 800
    assert long_prose.count("\n") < 12 and long_prose.count("$") < 10
    assert T._is_portfolio_audit(long_prose) is True


def test_pasted_brokerage_dump_excluded():
    dump = "audit these:\n" + "\n".join(
        "TCKR%d  %d sh  $10%d.50  $1,2%d0.00" % (i, i * 10, i, i) for i in range(15)
    )
    assert dump.count("\n") >= 12 and dump.count("$") >= 10
    assert T._is_portfolio_audit(dump) is False


def test_pure_chat_not_audit():
    for q in ("good morning how are you", "tell me a joke", "what's your favorite compounder"):
        assert T._is_portfolio_audit(q) is False, q


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
