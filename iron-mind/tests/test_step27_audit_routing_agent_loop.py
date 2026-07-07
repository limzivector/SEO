"""
tests/test_step27_audit_routing_agent_loop.py -- Step 27 regression suite.

Replays tonight's 21:17 PT and 21:40 PT incidents where Iron Mind
fell through the Step 23 audit-intent regex on phrasings like
"give me the audit", reached the LLM agent loop, picked
force_scan / price_monitor (wrong tools), exhausted iteration
budget, and reported the audit as "unwired" -- when in fact the
deterministic compounder_audit pipeline was healthy and reachable
via the regex handler.

Step 27 broadens the regex to catch these phrasings. The handler
that fires after a match is unchanged from Step 24 -- reads
portfolio.json, aggregates by ticker, calls compounder_audit.

These tests are PURE REGEX tests against the source code's
_audit_intent_patterns set. They don't invoke compounder_audit
itself (that's covered by test_step24_holdings_reconciliation.py).
They lock in the routing decision: which phrasings hit the
deterministic handler vs which fall through to the LLM.

Tests (5):
  1. test_audit_phrasings_route_to_compounder_audit
  2. test_audit_phrasing_does_not_route_to_price_monitor
  3. test_compounder_audit_callable_from_agent_loop  (registration check)
  4. test_audit_with_account_filter  (boundary)
  5. test_audit_phrasing_with_appended_context
"""
from __future__ import annotations

import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


# ── helpers ───────────────────────────────────────────────────────────────────

def _extract_audit_patterns_from_source():
    """Pull the _audit_intent_patterns tuple from
    iron_mind_commands.py as a list of compiled regex objects.
    Source-text scrape so this test stays in sync with the
    production tuple without importing the full module (which
    would require Telegram + tg_send dependencies)."""
    cmd_path = os.path.join(BASE_DIR, "iron_mind_commands.py")
    with open(cmd_path, encoding="utf-8") as f:
        src = f.read()
    # Locate the tuple definition. The set lives between
    # "_audit_intent_patterns = (" and the matching ")"
    start_marker = "_audit_intent_patterns = ("
    start = src.find(start_marker)
    assert start != -1, "Could not find _audit_intent_patterns in commands.py"
    # Find the matching close paren by counting depth.
    i = start + len(start_marker)
    depth = 1
    while i < len(src) and depth > 0:
        if src[i] == "(":
            depth += 1
        elif src[i] == ")":
            depth -= 1
        i += 1
    block = src[start + len(start_marker):i - 1]
    # Each pattern is a raw string r"...". Extract via regex.
    pattern_strs = re.findall(r'r"([^"\\]*(?:\\.[^"\\]*)*)"', block)
    assert pattern_strs, "Found _audit_intent_patterns block but no r-string patterns inside"
    return [re.compile(p, re.IGNORECASE) for p in pattern_strs]


def _matches_any(text, patterns):
    return any(p.search(text) for p in patterns)


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: tonight's phrasings + additional natural variants must route to
#         the deterministic compounder_audit handler.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_phrasings_route_to_compounder_audit():
    patterns = _extract_audit_patterns_from_source()
    # 21:17 PT and 21:40 PT phrasings + Step 27 spec list
    must_route = [
        # Tonight's 21:17 and 21:40 incidents
        "give me the audit",
        "give me the audit from real tool output",
        "run the price sync and pull live portfolio holdings, then give me the audit",
        "execute force_scan and give me the audit",
        # Step 27 spec test list
        "run a fresh portfolio audit",         # existing Step 23 pattern
        "audit the portfolio",                  # new "the" pattern
        "audit my book",                        # new "book" noun
        "size up my positions",                 # new size-up pattern
        # Extra natural variants worth locking in
        "audit my holdings",                    # existing Step 23
        "show me the audit",                    # new verb+article pattern
        "do a quick audit",                     # new verb+article pattern
    ]
    for text in must_route:
        assert _matches_any(text, patterns), (
            f"Phrasing {text!r} should route to compounder_audit but "
            f"matches no pattern. The LLM agent loop would handle it "
            f"and likely pick the wrong tool (force_scan, "
            f"price_monitor). Step 27 regex broadening missed this case."
        )
    print(f"PASS test_audit_phrasings_route_to_compounder_audit "
          f"({len(must_route)} phrasings)")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: "audit my code" / "audit this commit" / non-portfolio audit
#         phrasings must NOT route to compounder_audit -- they're not
#         portfolio audits and the deterministic pipeline would surprise
#         the user with a 30-90s computation they didn't ask for.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_phrasing_does_not_route_to_price_monitor():
    # Confusing test name in the spec -- the actual concern is that
    # audit phrasings DO NOT fall through to the LLM/price_monitor
    # path, AND non-audit phrasings DO NOT route to compounder_audit.
    # Test #1 covers the first half. This test covers the second half:
    # non-portfolio "audit" phrasings stay OUT of the deterministic
    # handler.
    patterns = _extract_audit_patterns_from_source()
    must_not_route = [
        "audit my code",
        "audit the codebase",
        "audit my health log",
        "what's the audit log say",
        # Past-tense forms talking ABOUT a past audit, not requesting
        # a new one. Should not route.
        "I just ran the audit",
        "I performed a portfolio audit yesterday",
        "what's a portfolio audit",
        # Generic non-portfolio queries
        "force_scan results",
        "run price_monitor",
        "show me the holdings",          # holdings dump, not audit
        "what's my portfolio look like", # ambiguous; per Step 27 decision,
                                         # left to LLM not auto-routed
    ]
    for text in must_not_route:
        assert not _matches_any(text, patterns), (
            f"Phrasing {text!r} unexpectedly matched a routing "
            f"pattern. False positive -- the deterministic handler "
            f"would fire on something that isn't a portfolio-audit "
            f"request."
        )
    print(f"PASS test_audit_phrasing_does_not_route_to_price_monitor "
          f"({len(must_not_route)} phrasings)")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: compounder_audit IS registered as an agent-callable tool.
#         Schema present in COMPOUNDER_TOOL_SCHEMAS, impl present in
#         COMPOUNDER_TOOL_IMPLS. Source-text check so this test holds
#         even if the module's import chain has side effects in the
#         test environment.
# ═════════════════════════════════════════════════════════════════════════════

def test_compounder_audit_callable_from_agent_loop():
    cmp_path = os.path.join(BASE_DIR, "iron_mind_compounder.py")
    with open(cmp_path, encoding="utf-8") as f:
        src = f.read()
    # Impl registration
    assert '"compounder_audit": compounder_audit' in src, (
        "compounder_audit not in COMPOUNDER_TOOL_IMPLS. The agent "
        "loop cannot call it by name."
    )
    # Schema registration
    assert '"name": "compounder_audit"' in src, (
        "compounder_audit schema entry missing from "
        "COMPOUNDER_TOOL_SCHEMAS. Gemini won't see it in the tool list."
    )
    # Required parameter signal -- confirms holdings is the gating
    # arg, which explains why the LLM can't easily call it from a
    # raw "give me the audit" without first fetching holdings.
    assert '"required": ["holdings"]' in src, (
        "compounder_audit schema should mark 'holdings' as required."
    )
    print("PASS test_compounder_audit_callable_from_agent_loop")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: requests with account_filter intent still route -- the
#         handler currently aggregates across accounts but the regex
#         must not stop matching when the user adds "in my Roth" /
#         "taxable only" qualifiers.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_with_account_filter():
    patterns = _extract_audit_patterns_from_source()
    must_route = [
        "audit my portfolio in the Roth account",
        "give me the audit for taxable only",
        "run the audit on my holdings",
    ]
    for text in must_route:
        assert _matches_any(text, patterns), (
            f"Audit phrasing with account-filter qualifier {text!r} "
            f"must still route. Got no pattern match."
        )
    print(f"PASS test_audit_with_account_filter ({len(must_route)} phrasings)")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: audit phrasings with appended context (post-audit follow-up
#         in the same message) must still route, not fall through to
#         the LLM just because there's extra text.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_phrasing_with_appended_context():
    patterns = _extract_audit_patterns_from_source()
    must_route = [
        "give me the audit, focus on positions in my Roth",
        "do a fresh audit and tell me which SELLs I should action first",
        "audit my portfolio please -- I want to see if MU is still a SELL",
        "size up my book before market open tomorrow",
    ]
    for text in must_route:
        assert _matches_any(text, patterns), (
            f"Audit phrasing with appended context {text!r} must "
            f"still route -- extra context after the trigger should "
            f"not block the regex match."
        )
    print(f"PASS test_audit_phrasing_with_appended_context "
          f"({len(must_route)} phrasings)")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_audit_phrasings_route_to_compounder_audit,
        test_audit_phrasing_does_not_route_to_price_monitor,
        test_compounder_audit_callable_from_agent_loop,
        test_audit_with_account_filter,
        test_audit_phrasing_with_appended_context,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            import traceback as _tb
            print(f"FAIL {t.__name__}: {e}")
            _tb.print_exc()
            failed += 1
    print(f"\nResults: {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
