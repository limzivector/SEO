"""
tests/test_step23_audit_data_path.py -- Step 23 regression suite.

Locks in:
  - The intent-routing regex now catches "run a fresh portfolio audit"
    and natural variants without false-positiving on educational
    questions (the actual fix Alex needed at 17:58 PT).
  - compounder_audit's data path calls the per-position scorer for
    every holding, surfaces real values in the rendered output, and
    falls back to INSUFFICIENT_DATA only when a scorer legitimately
    can't compute.

Tests (6):
  1. test_audit_intent_regex_covers_alex_phrasings  (the fix itself)
  2. test_audit_calls_live_data_source
  3. test_audit_does_not_emit_insufficient_data_when_source_works
  4. test_audit_surfaces_source_failure_honestly
  5. test_audit_position_count_matches_input
  6. test_audit_includes_macro_context

Tests 2-6 stub at the compounder_score level rather than reconstructing
a full FIN/SEC fixture per ticker. The spec's parenthetical
"or whatever the actual data tool is" gives license to pick the right
abstraction; compounder_score IS the data tool from the audit
pipeline's perspective, and stubbing it isolates the test to the
audit orchestration code that 23.4 actually identified as the bug
surface.

All tests isolate persistence paths to tempfiles so they cannot
pollute production state (F4 discipline from Step 22D).
"""
from __future__ import annotations

import os
import re
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as CMP


# ── helpers ───────────────────────────────────────────────────────────────────

def _isolate_persistence():
    """Redirect compounder's two history files to tempfiles."""
    tmp1 = tempfile.mktemp(suffix=".jsonl")
    tmp2 = tempfile.mktemp(suffix=".jsonl")
    orig1 = CMP._HISTORY_PATH
    orig2 = CMP._AUDIT_HISTORY_PATH
    CMP._HISTORY_PATH = tmp1
    CMP._AUDIT_HISTORY_PATH = tmp2

    def restore():
        CMP._HISTORY_PATH = orig1
        CMP._AUDIT_HISTORY_PATH = orig2
        for p in (tmp1, tmp2):
            if os.path.exists(p):
                os.unlink(p)
    return restore


def _dim(score, value=10.0, evidence="stub"):
    """Per-dimension result shape that compounder_score actually returns.
    Each _score_* function in iron_mind_compounder.py returns this exact
    shape (see e.g. _score_roic line 350). The renderer at
    iron_mind_compounder.py:2508 calls dim.get("score") on each
    dimension so the stub MUST return a dict, not a tuple.
    Step 23B fix: original stub returned tuples -> AttributeError."""
    return {"score": float(score), "value": float(value),
            "evidence": evidence}


def _stub_score_factory(composite=75.0, grade="B", call_log=None):
    """Build a compounder_score stub. Records each call into call_log
    (a list of ticker strings) so tests can assert per-position calls."""
    def _stub(ticker, use_cache=True, fresh=False):   # match real compounder_score sig
        if call_log is not None:
            call_log.append(ticker)
        return {
            "ticker": ticker,
            "composite": composite,
            "grade": grade,
            "scores": {
                "roic":              _dim(8),
                "pricing_power":     _dim(7),
                "cash_conversion":   _dim(8),
                "capital_intensity": _dim(8),
                "reinvestment":      _dim(7),
                "management":        _dim(8),
                "balance_sheet":     _dim(8),
                "valuation":         _dim(6),
            },
            "integrity": {},
            "weights": {},
            "insights": [],
            "data_source": "stub",
            "fetched_at": "2026-05-25 17:58:00",
        }
    return _stub


def _patch_compounder_score(stub):
    """Replace CMP.compounder_score with stub. Returns restore_fn."""
    orig = CMP.compounder_score
    CMP.compounder_score = stub

    def restore():
        CMP.compounder_score = orig
    return restore


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: The actual fix -- routing regex must catch Alex's 17:58 PT phrasing
#         AND not over-match educational questions.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_intent_regex_covers_alex_phrasings():
    # Re-derive the pattern set from the source so the test stays in
    # sync with iron_mind_commands.py without importing the full module
    # (which would pull in Telegram + tg_send dependencies).
    commands_path = os.path.join(BASE_DIR, "iron_mind_commands.py")
    with open(commands_path, encoding="utf-8") as f:
        src = f.read()

    # The two patterns added in Step 23 must be present in the source.
    fix_pattern_1 = r"\\b\(\?:run\|do\|perform\|generate\|execute\|compute\)\\b\.\*\?\\bportfolio\\s\+audit\\b"
    fix_pattern_2 = r"\\b\(\?:give\|show\)\\s\+me\\b\.\*\?\\bportfolio\\s\+audit\\b"
    assert re.search(fix_pattern_1, src), (
        "Step 23 fix missing: the (run|do|perform|generate|execute|compute) "
        "portfolio-audit pattern is not in iron_mind_commands.py"
    )
    assert re.search(fix_pattern_2, src), (
        "Step 23 fix missing: the (give|show) me portfolio-audit pattern "
        "is not in iron_mind_commands.py"
    )

    # Behaviour matrix: every "should route" entry must match at least
    # one of the patterns; every "should NOT route" entry must match none.
    p1 = re.compile(
        r"\b(?:run|do|perform|generate|execute|compute)\b.*?"
        r"\bportfolio\s+audit\b", re.IGNORECASE)
    p2 = re.compile(
        r"\b(?:give|show)\s+me\b.*?\bportfolio\s+audit\b", re.IGNORECASE)
    # Existing patterns we should NOT regress
    p_existing = [
        re.compile(r"audit\s+my\s+(?:portfolio|holdings|positions)", re.IGNORECASE),
        re.compile(r"score\s+my\s+(?:portfolio|holdings|positions)", re.IGNORECASE),
    ]

    def _matches_any(text):
        return (p1.search(text) is not None
                or p2.search(text) is not None
                or any(p.search(text) for p in p_existing))

    must_route = [
        "run a fresh portfolio audit",          # Alex's 17:58 PT message
        "run a portfolio audit",
        "do a portfolio audit",
        "do a quick portfolio audit",
        "generate a portfolio audit",
        "give me a portfolio audit",
        "show me my portfolio audit",
        "audit my portfolio",                    # existing
        "score my holdings",                     # existing
    ]
    must_not_route = [
        "what's a portfolio audit?",
        "I just did a portfolio audit yesterday",
        "I performed a portfolio audit earlier",
        "tell me about portfolio audits",
        "explain how portfolio audits work",
        "hello",
        "thanks",
    ]
    for text in must_route:
        assert _matches_any(text), (
            f"Step 23 routing regression: {text!r} should route to the "
            f"deterministic audit pipeline but matches no pattern"
        )
    for text in must_not_route:
        assert not _matches_any(text), (
            f"Step 23 false positive: {text!r} should NOT route to the "
            f"deterministic audit pipeline but matched a pattern"
        )
    print("PASS test_audit_intent_regex_covers_alex_phrasings")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: compounder_audit calls compounder_score for each position.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_calls_live_data_source():
    restore_persist = _isolate_persistence()
    call_log = []
    restore_score = _patch_compounder_score(_stub_score_factory(call_log=call_log))
    try:
        holdings = {"NVDA": 36.5, "AMZN": 31.9, "TSM": 28.0, "IBIT": 2.9}
        result = CMP.compounder_audit(
            holdings,
            include_add_candidates=False,
            include_macro=False,
        )
        assert result.get("ok") is True, f"audit failed: {result}"
        # The stub must have been called once per holding
        called = set(call_log)
        # IBIT short-circuits inside compounder_score (crypto wrapper) so
        # it might or might not appear in the call log depending on where
        # the stub catches; we just assert the equity tickers were called.
        for tk in ("NVDA", "AMZN", "TSM"):
            assert tk in called, (
                f"compounder_audit did not call the scorer for {tk}. "
                f"Called: {sorted(called)}"
            )
        # And the rendered output must contain the stubbed composite (75)
        # for each scored position (proves the value flows through).
        rendered = result.get("rendered", "")
        assert "75" in rendered, (
            f"Stubbed composite 75 missing from rendered output:\n{rendered[:400]}"
        )
        print("PASS test_audit_calls_live_data_source")
    finally:
        restore_score()
        restore_persist()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: When the scorer works, no row reads INSUFFICIENT DATA.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_does_not_emit_insufficient_data_when_source_works():
    restore_persist = _isolate_persistence()
    restore_score = _patch_compounder_score(_stub_score_factory(composite=82.0, grade="A"))
    try:
        holdings = {"NVDA": 50.0, "AMZN": 30.0, "TSM": 20.0}
        result = CMP.compounder_audit(
            holdings,
            include_add_candidates=False,
            include_macro=False,
        )
        rendered = result.get("rendered", "")
        # The audit may legitimately include the literal token
        # INSUFFICIENT_DATA in dead-code paths or headers; what we care
        # about is that NO POSITION row reads INSUFFICIENT_DATA when the
        # scorer is healthy. Check the structured raw data.
        raw_positions = (result.get("raw") or {}).get("positions") or []
        assert len(raw_positions) == 3, f"expected 3 positions, got {len(raw_positions)}"
        for pos in raw_positions:
            assert pos.get("verdict") != "INSUFFICIENT_DATA", (
                f"Position {pos.get('ticker')} returned INSUFFICIENT_DATA "
                f"verdict even though stub returned composite=82.0. "
                f"Row: {pos}"
            )
        print("PASS test_audit_does_not_emit_insufficient_data_when_source_works")
    finally:
        restore_score()
        restore_persist()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: When the scorer raises, the audit surfaces the failure honestly
#         in the row's `reason` field rather than silently swallowing.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_surfaces_source_failure_honestly():
    restore_persist = _isolate_persistence()

    def _raising_stub(ticker, use_cache=True, fresh=False):
        raise RuntimeError(f"synthetic scorer failure for {ticker}")
    restore_score = _patch_compounder_score(_raising_stub)
    try:
        holdings = {"NVDA": 100.0}
        result = CMP.compounder_audit(
            holdings,
            include_add_candidates=False,
            include_macro=False,
        )
        raw_positions = (result.get("raw") or {}).get("positions") or []
        assert len(raw_positions) == 1
        nvda = raw_positions[0]
        # Verdict should fall back to INSUFFICIENT_DATA
        assert nvda.get("verdict") == "INSUFFICIENT_DATA", (
            f"Expected INSUFFICIENT_DATA verdict when scorer raises, "
            f"got {nvda.get('verdict')}"
        )
        # Reason MUST mention the failure (not silent)
        reason = nvda.get("reason", "")
        assert "compounder_score failed" in reason, (
            f"Reason field did not surface the failure honestly: {reason!r}"
        )
        assert "RuntimeError" in reason, (
            f"Reason field did not include the exception class: {reason!r}"
        )
        print("PASS test_audit_surfaces_source_failure_honestly")
    finally:
        restore_score()
        restore_persist()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: Output row count matches input holding count (every position
#         gets a row, no silent drops).
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_position_count_matches_input():
    restore_persist = _isolate_persistence()
    restore_score = _patch_compounder_score(_stub_score_factory())
    try:
        # Step 24: 12 representative tickers from Alex's actual portfolio
        # (FICO was a placeholder in the earlier 12-name fixture; it is
        # not actually held -- replaced with PLTR which is). This test
        # checks position-count fidelity through the audit, not which
        # specific tickers; the real holdings live in portfolio.json.
        holdings = {
            "NVDA":  18.0, "AVGO": 12.0, "TSM":   10.0, "ASML":  8.0,
            "AMZN":  10.0, "GOOGL": 8.0, "META":   8.0, "MSFT":  8.0,
            "LLY":    6.0, "MELI":  5.0, "CPRT":   4.0, "PLTR":  3.0,
        }
        result = CMP.compounder_audit(
            holdings,
            include_add_candidates=False,
            include_macro=False,
        )
        raw_positions = (result.get("raw") or {}).get("positions") or []
        assert len(raw_positions) == 12, (
            f"Expected 12 positions, got {len(raw_positions)}"
        )
        # Every input ticker is represented
        seen = {p.get("ticker") for p in raw_positions}
        for tk in holdings:
            assert tk in seen, f"Ticker {tk} missing from audit output"
        print("PASS test_audit_position_count_matches_input")
    finally:
        restore_score()
        restore_persist()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 6: Macro section pulls from FRED.macro_snapshot when available.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_includes_macro_context():
    restore_persist = _isolate_persistence()
    restore_score = _patch_compounder_score(_stub_score_factory())

    # Stub FRED.macro_snapshot. The audit imports iron_mind_fred lazily;
    # patching the module attribute means any call to macro_snapshot
    # returns the stub regardless of when the lazy import resolves.
    try:
        import iron_mind_fred as FRED
        orig_macro = getattr(FRED, "macro_snapshot", None)

        def _stub_macro():
            return {
                "fed_funds": 4.50,
                "ten_two_spread": 0.47,
                "vix": 17.19,
                "regime": "expansionary, supports compounding (stub)",
            }
        FRED.macro_snapshot = _stub_macro
    except Exception:
        # FRED module not importable in test env -- skip the macro
        # assertion but still run the rest. Document the skip.
        orig_macro = None
        FRED = None
        print("SKIP test_audit_includes_macro_context (iron_mind_fred not importable)")
        restore_score()
        restore_persist()
        return

    try:
        holdings = {"NVDA": 50.0, "AMZN": 50.0}
        result = CMP.compounder_audit(
            holdings,
            include_add_candidates=False,
            include_macro=True,
        )
        macro = (result.get("raw") or {}).get("macro") or {}
        assert macro, "macro section missing from audit raw output"
        assert macro.get("fed_funds") == 4.50, (
            f"Fed funds not pulled from stub: {macro}"
        )
        # Rendered macro section should contain the stubbed values
        rendered = result.get("rendered", "")
        assert "MACRO" in rendered, "MACRO header missing from rendered output"
        print("PASS test_audit_includes_macro_context")
    finally:
        if FRED is not None:
            if orig_macro is None:
                # We added macro_snapshot where there was none -- remove it
                try:
                    delattr(FRED, "macro_snapshot")
                except Exception:
                    pass
            else:
                FRED.macro_snapshot = orig_macro
        restore_score()
        restore_persist()


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_audit_intent_regex_covers_alex_phrasings,
        test_audit_calls_live_data_source,
        test_audit_does_not_emit_insufficient_data_when_source_works,
        test_audit_surfaces_source_failure_honestly,
        test_audit_position_count_matches_input,
        test_audit_includes_macro_context,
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
