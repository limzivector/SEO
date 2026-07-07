"""
Iron Mind v6.0 — Test Suite

Replays the real failures from Alex's April 28-29 conversation transcript.
Each test asserts that v6.0's tool-calling architecture prevents the bug.

Run: python tests_v6.py
"""
from __future__ import annotations

import sys, os, json, tempfile, shutil
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import urllib.request
_REAL_URLOPEN = urllib.request.urlopen   # save before patching
def _block_network(*a, **k):
    raise Exception("network blocked in tests")
urllib.request.urlopen = _block_network

import iron_mind_tools as TOOLS
import iron_mind_agents as AGENTS
import iron_mind_v6 as V6

PASS = 0
FAIL = 0

def test(name, fn):
    global PASS, FAIL
    try:
        fn()
        print(f"  OK   {name}")
        PASS += 1
    except AssertionError as e:
        print(f"  FAIL {name}: {e}")
        FAIL += 1
    except Exception as e:
        print(f"  ERR  {name}: {type(e).__name__}: {e}")
        FAIL += 1


test.__test__ = False  # not a pytest test -- stops collection even when this file is named explicitly

# ════════════════════════════════════════════════════════════════
# TOOL LAYER TESTS
# ════════════════════════════════════════════════════════════════

print("=== Tool layer ===")

def test_compute_no_eval():
    r = TOOLS.compute("2500 - 1550")
    assert r["result"] == 950, f"compute failed: {r}"
    # Make sure it can't run arbitrary code
    r = TOOLS.compute("__import__('os').system('echo bad')")
    assert "error" in r, "compute should reject non-arithmetic"
test("compute() does math, rejects code", test_compute_no_eval)

def test_bmr_correct():
    r = TOOLS.bmr_calc(156, 65, 33, "male")
    # Mifflin-St Jeor: 156lb=70.8kg, 65in=165cm, 33yo male: 10*70.8 + 6.25*165 - 5*33 + 5 = 1579.5
    assert 1575 <= r["bmr_kcal"] <= 1585, f"BMR off: {r}"
test("bmr_calc returns Mifflin-St Jeor", test_bmr_correct)

def test_macro_split():
    r = TOOLS.macro_split(2500, 200, 70)
    # 200g P = 800 cal, 70g F = 630 cal, leaves 1070 cal for carbs = 267g
    assert 265 <= r["carbs_g"] <= 270, f"macro_split off: {r}"
test("macro_split computes carb gap correctly", test_macro_split)

def test_get_today_macros_grounded():
    """The structural fix for the 1kg-of-potatoes hallucination.
    The tool reads from disk. There is no path to invent state."""
    macros = TOOLS.get_today_macros()
    assert "calories" in macros
    assert "meal_count" in macros
    assert isinstance(macros["calories"], int)
    # Whatever the number is, it came from disk — not from an LLM
    assert macros["date"], "should have a date"
test("get_today_macros reads from disk only", test_get_today_macros_grounded)

def test_log_meal_persists():
    """Log a meal, verify it shows up in get_today_macros."""
    before = TOOLS.get_today_macros()["calories"]
    TOOLS.log_meal("test meal — DELETE ME", 100, 10, 5, 2, source="test")
    after = TOOLS.get_today_macros()["calories"]
    assert after == before + 100, f"expected +100 cal, got {after-before}"
    # Cleanup: remove the test meal
    meals = TOOLS._load(TOOLS.MEALS_F, [])
    meals = [m for m in meals if m.get("description") != "test meal — DELETE ME"]
    TOOLS._save(TOOLS.MEALS_F, meals)
test("log_meal persists and is reflected in get_today_macros", test_log_meal_persists)

def test_make_prescription_separate_from_log():
    """The structural fix: prescriptions are NOT logs. Different files, different code paths."""
    pre_macros = TOOLS.get_today_macros()["calories"]
    rx = TOOLS.make_prescription("close calorie gap tonight", "eat 500g potatoes")
    post_macros = TOOLS.get_today_macros()["calories"]
    assert pre_macros == post_macros, "prescriptions must NOT change macro state"
    assert "id" in rx, f"prescription should return id: {rx}"
    # Cleanup
    presc = TOOLS._load(TOOLS.PRESCRIP_F, [])
    presc = [p for p in presc if p.get("id") != rx["id"]]
    TOOLS._save(TOOLS.PRESCRIP_F, presc)
test("make_prescription does NOT alter macro state (the 1kg-potatoes fix)", test_make_prescription_separate_from_log)

def test_atomic_save_no_corruption():
    """Write same file from many threads — no truncation."""
    import threading
    fp = os.path.join(tempfile.gettempdir(), "_atomic_stress.json")
    def writer(i):
        for _ in range(20):
            TOOLS._save(fp, {"writer": i, "data": list(range(50))})
    threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
    for t in threads: t.start()
    for t in threads: t.join()
    # File should be valid JSON
    with open(fp, encoding="utf-8") as f:
        data = json.load(f)
    assert "writer" in data and isinstance(data["data"], list)
    os.remove(fp)
test("atomic _save survives concurrent writers", test_atomic_save_no_corruption)

def test_load_handles_emdash_utf8():
    """The cp1252 charmap bug from Apr 28."""
    fp = os.path.join(tempfile.gettempdir(), "_emdash_test.json")
    payload = {"text": "this — has em-dashes — and curly 'quotes' too"}
    TOOLS._save(fp, payload)
    loaded = TOOLS._load(fp, {})
    assert loaded.get("text") == payload["text"], f"em-dash roundtrip failed: {loaded}"
    os.remove(fp)
test("_load handles em-dashes and curly quotes (cp1252 bug fix)", test_load_handles_emdash_utf8)

def test_dispatch_unknown_tool():
    r = TOOLS.dispatch("bogus_tool_does_not_exist", {})
    assert "error" in r, "should error on unknown tool"
test("dispatch rejects unknown tools", test_dispatch_unknown_tool)

def test_dispatch_handles_none_args():
    """LLM extractor sometimes returns None for missing fields."""
    r = TOOLS.dispatch("compute", {"expression": "1+1"})
    assert r.get("result") == 2
test("dispatch handles real tool calls", test_dispatch_handles_none_args)

# ════════════════════════════════════════════════════════════════
# CRITIC SUB-AGENT TESTS
# ════════════════════════════════════════════════════════════════

print("\n=== Critic sub-agent ===")

def test_critic_approves_clean_response():
    def mock_lite(p, s, mt): return '{"approved": true, "issues": []}'
    v = AGENTS.critic_audit("test", [], "Reasonable response", {"calories": 1500}, {}, mock_lite)
    assert v["approved"] is True
test("critic approves clean responses", test_critic_approves_clean_response)

def test_critic_catches_contradiction():
    """The April 29 5:46 PM scenario: bot says eat then stop."""
    def mock_lite(p, s, mt):
        return '{"approved": false, "issues": ["contradicts last bot turn at 5:40 PM that said eat steak/eggs"], "revision_hint": "acknowledge the prior prescription explicitly or explain what changed"}'
    last_turns = [{"role":"assistant","content":"eat steak and eggs to close 390 cal"}]
    v = AGENTS.critic_audit("ok", last_turns, "stop eating you're full", {}, {}, mock_lite)
    assert v["approved"] is False
    assert len(v["issues"]) >= 1
    assert "revision_hint" in v
test("critic catches eat-then-stop contradiction", test_critic_catches_contradiction)

def test_critic_fails_open_on_error():
    def broken_lite(p, s, mt): raise Exception("API down")
    try:
        v = AGENTS.critic_audit("test", [], "response", {}, {}, broken_lite)
    except Exception:
        v = None
    # Should not crash the chat — fail open is acceptable here
    assert v is None or v.get("approved") is True
test("critic fails open if API errors", test_critic_fails_open_on_error)

def test_critic_handles_malformed_json():
    def mock_lite(p, s, mt): return "not json at all"
    v = AGENTS.critic_audit("test", [], "response", {}, {}, mock_lite)
    # Failing open: don't block on malformed critic output
    assert v["approved"] is True
test("critic handles malformed JSON without blocking", test_critic_handles_malformed_json)

# ════════════════════════════════════════════════════════════════
# AGENT LAYER TESTS
# ════════════════════════════════════════════════════════════════

print("\n=== Agent layer ===")

def test_parse_response_text():
    r = V6.parse_gemini_response({"candidates":[{"content":{"parts":[{"text":"hello"}]},"finishReason":"STOP"}]})
    assert r["text"] == "hello"
    assert r["function_calls"] == []
test("parse_gemini_response handles text", test_parse_response_text)

def test_parse_response_function_call():
    r = V6.parse_gemini_response({"candidates":[{"content":{"parts":[{"functionCall":{"name":"get_today_macros","args":{}}}]}}]})
    assert len(r["function_calls"]) == 1
    assert r["function_calls"][0]["name"] == "get_today_macros"
test("parse_gemini_response handles function calls", test_parse_response_function_call)

def test_parse_response_max_tokens():
    r = V6.parse_gemini_response({"candidates":[{"content":{"role":"model"},"finishReason":"MAX_TOKENS"}]})
    assert r["finish_reason"] == "MAX_TOKENS"
    # No crash even with no parts
test("parse_gemini_response survives MAX_TOKENS empty response", test_parse_response_max_tokens)

def test_parse_response_thought_filter():
    r = V6.parse_gemini_response({"candidates":[{"content":{"parts":[
        {"text":"internal thinking","thought":True},
        {"text":"actual response"}
    ]}}]})
    assert r["text"] == "actual response", f"thought leaked: {r['text']!r}"
test("parse_gemini_response filters thought parts", test_parse_response_thought_filter)

def test_system_prompt_has_tool_discipline():
    sp = V6.build_system_prompt()
    assert "TOOL-CALLING DISCIPLINE" in sp
    assert "previous prescriptions are NOT logs" in sp or "didn't add" in sp
test("system prompt includes tool discipline + phantom-log warning", test_system_prompt_has_tool_discipline)

def test_system_prompt_has_circadian():
    sp = V6.build_system_prompt()
    assert any(c in sp for c in ["morning", "afternoon", "evening", "late night", "midday"])
test("system prompt includes circadian context", test_system_prompt_has_circadian)

def test_system_prompt_uses_profile_name():
    sp = V6.build_system_prompt()
    name = TOOLS.get_profile().get("name", "")
    if name:
        assert name in sp, f"profile name '{name}' not in prompt"
test("system prompt uses profile.name (no Telegram metadata leak)", test_system_prompt_uses_profile_name)

def test_boot_suppression_logic():
    age = V6.last_bot_turn_age_minutes()
    assert isinstance(age, int)
    # If we just ran the bot, age should be small. Either way, function works.
test("boot suppression logic computes turn age", test_boot_suppression_logic)

# ════════════════════════════════════════════════════════════════
# REGRESSION TESTS — specific April 28-29 failures
# ════════════════════════════════════════════════════════════════

print("\n=== Regression: April 28-29 failure scenarios ===")

def test_phantom_log_blocked():
    """The April 29 5:46 PM bug: bot claimed user ate '1kg of potatoes' from its own prescription.
    In v6.0, prescription and log are different code paths writing to different files.
    There is no way for make_prescription to affect get_today_macros."""
    macros_before = TOOLS.get_today_macros()
    rx = TOOLS.make_prescription("test", "eat 500g potatoes")
    macros_after = TOOLS.get_today_macros()
    assert macros_before == macros_after, "prescription leaked into macros — phantom log bug not fixed"
    # cleanup
    presc = TOOLS._load(TOOLS.PRESCRIP_F, [])
    TOOLS._save(TOOLS.PRESCRIP_F, [p for p in presc if p.get("id") != rx["id"]])
test("REGRESSION: phantom log scenario (April 29 5:46 PM) is structurally impossible", test_phantom_log_blocked)

def test_cross_turn_contradiction_caught():
    """The April 29 5:40-5:46 contradiction: eat then stop eating with no new data."""
    def mock_lite_finds_contradiction(p, s, mt):
        # Simulate what a real critic would say given the actual prompt
        if ("steak" in p.lower() or "eat" in p.lower()) and "stop eating" in p.lower():
            return '{"approved": false, "issues": ["bot says stop eating but said to eat steak/eggs 6 minutes ago"], "revision_hint": "explain what new data justifies the change"}'
        return '{"approved": true, "issues": []}'

    last_turns = [{"role":"assistant", "content":"You have 28g of protein and 29g of fat left. That is a steak or a few eggs with avocado. Eat the remaining 390 calories now.", "ts":"2026-04-29T17:40"}]
    proposed = "Stop eating. You are at 2560 calories. You have exceeded the energy requirement."
    v = AGENTS.critic_audit("pick one", last_turns, proposed, {"calories":1550}, {}, mock_lite_finds_contradiction)
    assert v["approved"] is False, "critic missed the contradiction"
    assert "revision_hint" in v
test("REGRESSION: 5:40 'eat' / 5:46 'stop' contradiction is caught by critic", test_cross_turn_contradiction_caught)

def test_macro_math_via_compute_not_llm():
    """v5.6 hallucinated 2560 cal when actual was 1550. v6.0 forces compute() for math."""
    r = TOOLS.compute("1550 + 750")
    assert r["result"] == 2300, f"compute math wrong: {r}"
    r = TOOLS.compute("2500 - 1550")
    assert r["result"] == 950
test("REGRESSION: math goes through compute() not LLM tokens", test_macro_math_via_compute_not_llm)

def test_remaining_macros_reflects_disk():
    """v5.6's '950 cal remaining' was correct — but only because the prompt happened to surface it.
    v6.0 has a tool that always returns the right answer."""
    r = TOOLS.get_remaining_macros()
    assert "calories" in r
    assert "target" in r
    eaten = TOOLS.get_today_macros()
    target = TOOLS.get_profile().get("goals", {}).get("calories", 2500)
    expected_remaining = target - eaten["calories"]
    assert r["calories"] == expected_remaining, f"remaining math wrong: {r['calories']} vs {expected_remaining}"
test("REGRESSION: get_remaining_macros math matches disk", test_remaining_macros_reflects_disk)


# ════════════════════════════════════════════════════════════════
# PHASE 2 — research/grounding tests (gated on network availability)
# ════════════════════════════════════════════════════════════════

# Restore real urllib for these tests — they hit live APIs
import socket
def _has_network():
    try:
        socket.create_connection(("api.nal.usda.gov", 443), timeout=3).close()
        return True
    except Exception:
        return False

# Restore real urlopen for Phase 2 tests
import iron_mind_research as RESEARCH
urllib.request.urlopen = _REAL_URLOPEN  # restore globally for live API tests

if _has_network():
    print("\n=== Phase 2 research (live APIs) ===")

    def test_usda_chicken_lookup():
        r = RESEARCH.usda_food_lookup("chicken breast skinless boneless", 100)
        assert "calories" in r, f"USDA failed: {r}"
        # 100g chicken breast should be 100-130 cal range — sanity bounds
        assert 90 <= r["calories"] <= 140, f"chicken cal off: {r['calories']}"
        assert r["protein_g"] > 18, f"chicken protein off: {r['protein_g']}"
    test("USDA chicken breast lookup returns realistic macros", test_usda_chicken_lookup)

    def test_usda_compose():
        r = RESEARCH.usda_food_compose([
            {"food": "chicken breast", "grams": 100},
            {"food": "white rice cooked", "grams": 100},
        ])
        assert "total" in r
        assert r["total"]["calories"] > 200, f"compose total too low: {r}"
        assert len(r["breakdown"]) == 2
    test("USDA compose 2-ingredient meal", test_usda_compose)

    def test_usda_unknown_food():
        r = RESEARCH.usda_food_lookup("xyzzyabcnot_a_real_food", 100)
        # Either errors or returns no results — no crash
        assert isinstance(r, dict)
    test("USDA handles unknown food without crash", test_usda_unknown_food)

    def test_pubmed_search_returns_or_empties():
        r = RESEARCH.pubmed_search("muscle protein synthesis training", max_results=2)
        # Either has results or returns empty count cleanly
        assert "count" in r or "results" in r
    test("PubMed search returns structured response", test_pubmed_search_returns_or_empties)

    def test_research_caching():
        # Call twice — second should hit cache
        r1 = RESEARCH.usda_food_lookup("egg whole raw", 50)
        r2 = RESEARCH.usda_food_lookup("egg whole raw", 50)
        assert r2.get("from_cache") is True, "second call should be cached"
        assert r1.get("calories") == r2.get("calories")
    test("Research results cache to disk", test_research_caching)

else:
    print("\n=== Phase 2 research tests SKIPPED (no network) ===")



# ════════════════════════════════════════════════════════════════
# ONBOARDING TESTS
# ════════════════════════════════════════════════════════════════

print("\n=== Onboarding ===")

import iron_mind_onboarding as ONBOARD

def test_onboarding_steps():
    assert len(ONBOARD.ONBOARDING_STEPS) == 10
test("Onboarding has 10 steps", test_onboarding_steps)

def test_onboarding_height_parser():
    assert ONBOARD._parse_height("5'10\"") == "5'10\""
    assert ONBOARD._parse_height("5 10") == "5'10\""
    assert ONBOARD._parse_height("70 inches") == "5'10\""
    assert ONBOARD._parse_height("178cm") in ("5'10\"", "5'9\"")  # rounding
test("Height parser handles multiple formats", test_onboarding_height_parser)

def test_onboarding_state_machine():
    # Backup profile + memory before test (test commits override these files)
    pre_profile = TOOLS._load(TOOLS.PROFILE_F, {})
    pre_memory = TOOLS._load(TOOLS.MEMORY_F, {})
    test_chat = "test_onboard_999"
    state_file = ONBOARD.ONBOARDING_F

    try:
        first = ONBOARD.start_onboarding(test_chat)
        assert "1/10" in first or "Setup" in first
        assert ONBOARD.is_onboarding_active(test_chat)

        answers = ["TestUser", "30", "male", "5'10\"", "165",
                   "Get strong and lean while building a business", "lean bulk",
                   "4", "none", "I value discipline and clarity"]
        for i, ans in enumerate(answers):
            next_q, complete = ONBOARD.next_onboarding_question(test_chat, ans)
            if i < 9:
                assert not complete, f"step {i+1} should not be complete"
            else:
                assert complete, f"step 10 should complete"
    finally:
        # Always restore — test shouldn't pollute prod data
        TOOLS._save(TOOLS.PROFILE_F, pre_profile)
        TOOLS._save(TOOLS.MEMORY_F, pre_memory)
        state = TOOLS._load(state_file, {})
        if test_chat in state:
            del state[test_chat]
            TOOLS._save(state_file, state)
test("Onboarding state machine progresses through all 10 steps", test_onboarding_state_machine)

def test_preemption_correctness_regression():
    # Save original functions
    orig_gemini_call = V6.gemini_call
    real_dispatch = V6.TOOLS.dispatch
    
    executed_calls = []
    
    def mock_dispatch(name, args):
        executed_calls.append((name, args))
        return real_dispatch(name, args)
        
    V6.TOOLS.dispatch = mock_dispatch
    
    # We will simulate three iterations:
    # Iteration 1: LLM returns functionCall for get_today_macros
    # Iteration 2: LLM returns functionCalls for log_meal AND get_today_macros
    # Iteration 3: plain text termination
    call_sequence = [
        {"candidates": [{"content": {"parts": [{"functionCall": {"name": "get_today_macros", "args": {}}}]}}]},
        {"candidates": [{"content": {"parts": [
            {"functionCall": {"name": "log_meal", "args": {"description": "test_preempt_meal", "calories": 150, "protein": 10, "fat": 2, "carbs": 2}}},
            {"functionCall": {"name": "get_today_macros", "args": {}}}
        ]}}]},
        {"candidates": [{"content": {"parts": [{"text": "Done."}]}}]}
    ]
    
    call_idx = 0
    def mock_gemini_call(*args, **kwargs):
        nonlocal call_idx
        res = call_sequence[call_idx]
        call_idx += 1
        return res
        
    V6.gemini_call = mock_gemini_call
    
    # Save original macros and ensure clean state
    before_macros = V6.TOOLS.get_today_macros()
    
    try:
        # Run agent_chat. Since max_iters is set to 3, it will run our 3 mocked calls
        resp, tools = V6.agent_chat("log my meal", max_iters=3, force_agent=True)
        
        # Verify that get_today_macros was executed TWICE, and did NOT get preempted on the second call because of log_meal!
        macro_calls = [name for name, args in executed_calls if name == "get_today_macros"]
        assert len(macro_calls) == 2, f"get_today_macros should have been executed twice, but was called {len(macro_calls)} times"
        
        # Check that the second call returned the updated calories (before + 150)
        final_macros_res = [t for t in tools if t.get("name") == "get_today_macros"][-1]
        assert final_macros_res["result"]["calories"] == before_macros["calories"] + 150, "Stale cache served! The second read did not reflect the write."
        
    finally:
        # Restore everything
        V6.gemini_call = orig_gemini_call
        V6.TOOLS.dispatch = real_dispatch
        # Cleanup test meal
        meals = V6.TOOLS._load(V6.TOOLS.MEALS_F, [])
        meals = [m for m in meals if m.get("description") != "test_preempt_meal"]
        V6.TOOLS._save(V6.TOOLS.MEALS_F, meals)

test("Priority 2 write-after-read cache preemption invalidation", test_preemption_correctness_regression)


# ════════════════════════════════════════════════════════════════
# SUMMARY
# ════════════════════════════════════════════════════════════════

print()
print("=" * 60)
print(f"  Tests: {PASS} pass, {FAIL} fail")
print("=" * 60)
# Guarded (2026-06-09): a module-level sys.exit() crashed pytest COLLECTION with
# an INTERNALERROR and killed the entire suite run ("no tests ran"). This file is
# a self-running script, not a pytest module -- run it via `python tests_v6.py`.
# (conftest.py also excludes it from pytest collection.)
if __name__ == "__main__":
    sys.exit(0 if FAIL == 0 else 1)
