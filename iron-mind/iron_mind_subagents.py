"""
Iron Mind v6.0 — Multi-Agent Orchestration

The main coach delegates to specialized sub-agents when their narrow expertise
beats trying to handle everything in a single call:

- RESEARCHER: hunts down real evidence (PubMed, USDA, web). Returns sources.
- PLANNER: turns coaching intent into structured multi-day plans with explicit
           macro/training/recovery targets and tracked prescriptions.

Each sub-agent runs as its own Gemini call with a focused system prompt and a
narrow tool subset. The main coach receives their output and decides how to
synthesize it into the final user-facing response.

Critic is in iron_mind_agents.py — it audits BEFORE-send and is on a different
axis than these (researcher/planner produce content; critic guards content).
"""
from __future__ import annotations

import re
import threading as _threading
from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

# ════════════════════════════════════════════════════════════════
# RESEARCHER — grounded evidence retrieval
# ════════════════════════════════════════════════════════════════

RESEARCHER_SYSTEM = """You are the RESEARCHER sub-agent. The main coach has asked you to
ground a specific claim in real evidence.

You have access to: web_search, web_fetch, pubmed_search, pubmed_abstract, usda_food_lookup.

PROCESS:
1. Decide which source is right (USDA for food/macros; PubMed for physiology/training/sleep;
   web for general claims).
2. Run 1-2 searches.
3. Fetch the best 1-2 abstracts or pages if needed.
4. Synthesize a brief, source-grounded answer the main coach can integrate.

Return: a single text response with inline citations like [PubMed: 12345678] or [USDA: chicken
breast 100g = 106 cal]. Keep it under 250 words. The main coach will weave this into their
reply to the user — don't write user-facing prose, write a researcher's brief."""

RESEARCHER_TOOL_SUBSET = [
    "web_search", "web_fetch", "pubmed_search", "pubmed_abstract",
    "usda_food_lookup", "usda_food_compose",
]

def run_researcher(claim: str, context: str, gemini_call_fn, parse_response_fn,
                   tool_dispatch_fn, tool_schemas_all, max_iterations: int = 4) -> dict:
    """Run the researcher sub-agent. Returns {brief, sources_used, iterations}.
    Wires to the same agent loop pattern as the main coach but with focused tools."""
    schemas = [s for s in tool_schemas_all if s.get("name") in RESEARCHER_TOOL_SUBSET]

    user_msg = f"""CLAIM TO GROUND: {claim}

CONTEXT (from the main coach): {context[:600]}

Find evidence and return a brief with inline citations. Under 250 words."""

    messages = [{"role": "user", "parts": [{"text": user_msg}]}]
    sources = []

    for it in range(max_iterations):
        resp = gemini_call_fn(messages, system=RESEARCHER_SYSTEM, tools=schemas,
                              max_tokens=4000, thinking_level="medium")
        parsed = parse_response_fn(resp)
        if parsed["function_calls"]:
            results = []
            for fc in parsed["function_calls"]:
                r = tool_dispatch_fn(fc["name"], fc.get("args", {}))
                results.append({"name": fc["name"], "args": fc["args"], "result": r})
                # Track source URLs for the citation list
                if isinstance(r, dict):
                    if "source_url" in r: sources.append(r["source_url"])
                    if "url" in r: sources.append(r["url"])
                    for entry in r.get("results", []) or []:
                        if isinstance(entry, dict) and "url" in entry:
                            sources.append(entry["url"])
            messages.append({"role": "model", "parts": [{"functionCall": {"name": fc["name"], "args": fc["args"]}} for fc in parsed["function_calls"]]})
            messages.append({"role": "user", "parts": [{"functionResponse": {"name": r["name"], "response": {"result": r["result"]}}} for r in results]})
            continue
        return {
            "brief": parsed["text"] or "(researcher returned no text)",
            "sources_used": list(dict.fromkeys(sources))[:8],  # dedupe, cap
            "iterations": it + 1,
        }
    # Hit max iterations — force final text
    messages.append({"role": "user", "parts": [{"text": "Return the brief now in text only."}]})
    resp = gemini_call_fn(messages, system=RESEARCHER_SYSTEM, tools=None,
                          max_tokens=3000, thinking_level="low")
    parsed = parse_response_fn(resp)
    return {
        "brief": parsed["text"] or "(researcher hit max iterations)",
        "sources_used": list(dict.fromkeys(sources))[:8],
        "iterations": max_iterations,
    }

# ════════════════════════════════════════════════════════════════
# PLANNER — multi-day structured plans with tracked prescriptions
# ════════════════════════════════════════════════════════════════

PLANNER_SYSTEM = """You are the PLANNER sub-agent. The main coach needs you to design a
concrete multi-day plan (training, nutrition timing, recovery cadence) for the user.

You have access to: get_profile, get_memory, get_today_macros, get_week_summary,
bmr_calc, tdee_calc, macro_split, exercise_lookup, make_prescription, schedule_followup.

PROCESS:
1. Read the profile and recent memory to understand the user's specific reality (preferences,
   constraints, prior pushbacks). Don't generic-bro your way into a plan they will reject.
2. Compute targets via bmr_calc/tdee_calc — never guess macros.
3. Look up exercises in the database before prescribing them.
4. For each non-trivial recommendation, call make_prescription() so it's tracked and
   auto-checked later.
5. Schedule followups via schedule_followup() if any prescription needs a check-in.

Return: structured plan as text. Use plain text — no markdown, no bullets. Be specific:
exact times, exact reps, exact macros. The main coach will deliver this to the user."""

PLANNER_TOOL_SUBSET = [
    "get_profile", "get_memory", "get_today_macros", "get_remaining_macros",
    "get_week_summary", "bmr_calc", "tdee_calc", "macro_split",
    "exercise_lookup", "make_prescription", "schedule_followup", "create_todo",
    "compute",
]

def run_planner(intent: str, days: int, context: str, gemini_call_fn, parse_response_fn,
                tool_dispatch_fn, tool_schemas_all, max_iterations: int = 6) -> dict:
    """Run the planner sub-agent. Returns {plan, prescriptions_made, iterations}."""
    schemas = [s for s in tool_schemas_all if s.get("name") in PLANNER_TOOL_SUBSET]

    user_msg = f"""INTENT: {intent}
DAYS: {days}
CONTEXT FROM MAIN COACH: {context[:800]}

Read the user's profile and memory, compute their actual targets, look up exercises,
make tracked prescriptions, return the plan as plain text. Under 500 words."""

    messages = [{"role": "user", "parts": [{"text": user_msg}]}]
    prescriptions = []

    for it in range(max_iterations):
        resp = gemini_call_fn(messages, system=PLANNER_SYSTEM, tools=schemas,
                              max_tokens=6000, thinking_level="high")
        parsed = parse_response_fn(resp)
        if parsed["function_calls"]:
            results = []
            for fc in parsed["function_calls"]:
                r = tool_dispatch_fn(fc["name"], fc.get("args", {}))
                results.append({"name": fc["name"], "args": fc["args"], "result": r})
                if fc["name"] == "make_prescription" and isinstance(r, dict) and "id" in r:
                    prescriptions.append({"id": r["id"], "args": fc["args"]})
            messages.append({"role": "model", "parts": [{"functionCall": {"name": fc["name"], "args": fc["args"]}} for fc in parsed["function_calls"]]})
            messages.append({"role": "user", "parts": [{"functionResponse": {"name": r["name"], "response": {"result": r["result"]}}} for r in results]})
            continue
        return {
            "plan": parsed["text"] or "(planner returned no text)",
            "prescriptions_made": prescriptions,
            "iterations": it + 1,
        }
    messages.append({"role": "user", "parts": [{"text": "Finalize the plan as plain text now."}]})
    resp = gemini_call_fn(messages, system=PLANNER_SYSTEM, tools=None,
                          max_tokens=5000, thinking_level="medium")
    parsed = parse_response_fn(resp)
    return {
        "plan": parsed["text"] or "(planner hit max iterations)",
        "prescriptions_made": prescriptions,
        "iterations": max_iterations,
    }

# ════════════════════════════════════════════════════════════════
# DELEGATION HELPERS — exposed as tools the main coach can call
# ════════════════════════════════════════════════════════════════
#
# These are wired into the main agent loop's tool registry. When the main
# coach calls delegate_to_researcher(), the agent loop spawns a researcher
# sub-agent run and returns the brief.

def delegate_to_researcher(claim: str, context: str = "") -> dict:
    """Stub: the agent loop binds the actual gemini_call/dispatch references at runtime
    via _RESEARCHER_RUNNER. This indirection avoids circular imports."""
    if _RESEARCHER_RUNNER is None:
        return {"error": "researcher not wired (call configure_subagents() at startup)"}
    return _RESEARCHER_RUNNER(claim, context)

def delegate_to_planner(intent: str, days: int = 7, context: str = "") -> dict:
    if _PLANNER_RUNNER is None:
        return {"error": "planner not wired"}
    return _PLANNER_RUNNER(intent, days, context)

_RESEARCHER_RUNNER = None
_PLANNER_RUNNER = None

# ════════════════════════════════════════════════════════════════
# PARALLEL EXECUTION — fire researcher + planner simultaneously
# ════════════════════════════════════════════════════════════════

def run_parallel_subagents(
    research_claim: str = "",
    research_context: str = "",
    plan_intent: str = "",
    plan_days: int = 7,
    plan_context: str = "",
) -> dict:
    """Fire RESEARCHER and PLANNER simultaneously, join, return merged results.

    Either research_claim or plan_intent (or both) must be non-empty.
    Returns: {
        "research": {...} or None,
        "plan": {...} or None,
        "parallel": True,
        "wall_clock_sec": float,
    }
    """
    import time
    started = time.time()
    results = {}
    futures_map = {}

    with ThreadPoolExecutor(max_workers=3) as executor:
        if research_claim:
            futures_map[executor.submit(
                delegate_to_researcher, research_claim, research_context
            )] = "research"
        if plan_intent:
            futures_map[executor.submit(
                delegate_to_planner, plan_intent, plan_days, plan_context
            )] = "plan"

        for future in _as_completed(futures_map, timeout=180):
            key = futures_map[future]
            try:
                results[key] = future.result(timeout=5)
            except Exception as e:
                results[key] = {"error": str(e), "brief": f"[{key} failed: {e}]"}

    results["parallel"] = True
    results["wall_clock_sec"] = round(time.time() - started, 2)
    return results


def delegate_parallel(
    research_claim: str = "",
    research_context: str = "",
    plan_intent: str = "",
    plan_days: int = 7,
    plan_context: str = "",
) -> dict:
    """Run researcher AND planner simultaneously. Use when you need both
    grounded evidence AND a structured plan in the same response.
    Returns merged results dict with 'research' and 'plan' keys."""
    if _RESEARCHER_RUNNER is None or _PLANNER_RUNNER is None:
        return {"error": "subagents not wired — call configure_subagents() at startup"}
    return run_parallel_subagents(
        research_claim=research_claim,
        research_context=research_context,
        plan_intent=plan_intent,
        plan_days=plan_days,
        plan_context=plan_context,
    )


def configure_subagents(gemini_call_fn, parse_response_fn, tool_dispatch_fn, tool_schemas_all):
    """Called from main module at startup to bind the runners."""
    global _RESEARCHER_RUNNER, _PLANNER_RUNNER

    def _research(claim, context):
        return run_researcher(claim, context, gemini_call_fn, parse_response_fn,
                              tool_dispatch_fn, tool_schemas_all)
    def _plan(intent, days, context):
        return run_planner(intent, days, context, gemini_call_fn, parse_response_fn,
                            tool_dispatch_fn, tool_schemas_all)
    _RESEARCHER_RUNNER = _research
    _PLANNER_RUNNER = _plan

# ════════════════════════════════════════════════════════════════
# DELEGATION TOOL SCHEMAS — for the main coach's tool registry
# ════════════════════════════════════════════════════════════════

DELEGATION_SCHEMAS = [
    {"name": "delegate_to_researcher",
     "description": "Delegate to the researcher sub-agent to ground a claim in real evidence. Use for: scientific claims (HRV, satiety, training science), exact food macros (better than guessing), specific exercise form, current research. Returns a brief with citations the main coach can quote.",
     "parameters": {"type": "object", "properties": {
         "claim": {"type": "string", "description": "The specific claim to ground"},
         "context": {"type": "string", "description": "Why you need it grounded — helps the researcher choose the right source"}
     }, "required": ["claim"]}},
    {"name": "delegate_to_planner",
     "description": "Delegate to the planner sub-agent for multi-day structured plans (training programs, nutrition timing, recovery cadences). Returns a plan with tracked prescriptions auto-scheduled for follow-up.",
     "parameters": {"type": "object", "properties": {
         "intent": {"type": "string", "description": "What the plan is for, e.g. 'next 7 days of lean bulk training around herniated disc'"},
         "days": {"type": "integer", "description": "Plan horizon in days (default 7)"},
         "context": {"type": "string", "description": "Any specific constraints or requests"}
     }, "required": ["intent"]}},
    {"name": "delegate_parallel",
     "description": "Fire the researcher AND planner sub-agents simultaneously (3x faster than sequential). Use when you need both grounded evidence AND a structured plan. Returns merged results with 'research' key (brief with citations) and 'plan' key (structured plan with prescriptions).",
     "parameters": {"type": "object", "properties": {
         "research_claim": {"type": "string", "description": "Claim for researcher to ground (leave empty if no research needed)"},
         "research_context": {"type": "string", "description": "Context for researcher"},
         "plan_intent": {"type": "string", "description": "Intent for planner (leave empty if no planning needed)"},
         "plan_days": {"type": "integer", "description": "Plan horizon in days (default 7)"},
         "plan_context": {"type": "string", "description": "Context for planner"},
     }, "required": []}},
]

DELEGATION_IMPLS = {
    "delegate_to_researcher": delegate_to_researcher,
    "delegate_to_planner": delegate_to_planner,
    "delegate_parallel": delegate_parallel,
}

if __name__ == "__main__":
    print("Sub-agents module loaded.")
    print(f"Delegation tools: {list(DELEGATION_IMPLS.keys())}")
    print(f"Researcher tool subset: {RESEARCHER_TOOL_SUBSET}")
    print(f"Planner tool subset: {PLANNER_TOOL_SUBSET}")
