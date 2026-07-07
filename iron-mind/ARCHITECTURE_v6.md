# Iron Mind v6.0 — Architecture

**Status:** under construction. v5.6 (`iron_mind.py`) remains in production until v6.0
passes its full test suite and the launcher is flipped.

## The fundamental shift

v5.6 is text-completion. The model writes plausible-sounding prose grounded only in
whatever the system prompt happened to surface. When the prompt drops a detail, the
model invents one — that's how we got "you ate 1kg of potatoes" on April 29th.

v6.0 is a tool-calling agent. The model never *generates* state. It *queries* state
through structured function calls. The system prompt is no longer the source of truth
for macros, memory, or recent activity — it points the model at tools that return
ground-truth data on demand.

Loop:
```
user_message → build_context → call_model_with_tools
              ↓
        function_calls returned?
              ↓ yes
        execute_in_parallel → append_results → call_model_again
              ↓ no (text response)
        critic_audit → user_message
```

Max iterations: 8. Tools execute in parallel where possible. Critic runs once on the
final text before send.

## File layout

```
Iron Mind/
  iron_mind.py              # v5.6 — DO NOT TOUCH during build
  iron_mind_v6.py           # v6.0 entry point — built fresh
  iron_mind_tools.py        # Tool schemas + implementations (the new layer)
  iron_mind_agents.py       # Sub-agents: critic, research, planner
  install_iron_mind.ps1     # Updated to support --version flag (v5 default until cutover)
  data/
    profile.json
    memory.json             # shared with v5.6
    narrative.json          # shared
    entity_state.json       # shared
    meals.json              # shared
    workouts.json           # shared
    body.json               # shared
    conversation.json       # shared
    theory.json             # shared
    todos.json              # NEW — persistent agent task queue
    prescriptions.json      # NEW — outcome tracking ledger
    tool_log.json           # NEW — every tool call recorded for debugging
```

v6.0 reads/writes the same data files as v5.6 so the cutover doesn't lose state.

## Tool inventory (Phase 1)

### Data tools (state cannot be hallucinated)
- `get_today_macros()` → `{calories, protein, carbs, fat}`
- `get_today_meals()` → list of meal dicts
- `get_today_workouts()` → list
- `get_week_summary()` → 7-day rollup
- `get_history(category, limit)` → recent meals/workouts/body entries
- `log_meal(description, calories, protein, carbs, fat, source)` → confirmation
- `log_workout(description, type, exercises)` → confirmation
- `log_weight(lbs)` → confirmation + trend
- `log_bodyfat(percent)` → confirmation
- `get_recent_messages(n)` → last n turns
- `get_profile()` → full profile dict (read-only)

### Memory tools
- `get_memory(category, n=5)` → top-n entries by importance
- `search_memory(query, top_k=5)` → semantic search
- `add_memory(category, text, importance, tags)`
- `update_memory(category, index, updates)` → for corrections
- `get_narrative()` → current narrative
- `get_theory()` → working theory of him
- `get_state()` → entity_state dict
- `update_state(field, value)` → explicit mutation
- `refresh_narrative(force=True)` → schedules refresh
- `refresh_theory(force=True)`

### Computation tools (LLMs are bad at math)
- `compute(expression)` → safe eval of arithmetic
- `bmr_calc(weight_lbs, height_in, age, sex)` → Mifflin-St Jeor
- `tdee_calc(bmr, activity_factor)` → daily energy expenditure
- `macro_split(calories, protein_g, fat_g)` → carb gap
- `body_recomp_projection(current_lbs, target_lbs, weekly_delta)` → ETA

### Planning tools (real agency)
- `schedule_followup(when, topic, context)` → bot pings user later
- `create_todo(task, deadline)` → persistent agent task
- `complete_todo(id)`
- `set_proactive_trigger(condition, action)` → fire when condition met

### Web tools (Phase 2)
- `web_search(query)` → Gemini grounding API
- `web_fetch(url)` → page content
- `pubmed_search(query)` → research papers
- `usda_food_lookup(food)` → definitive macros
- `exercisedb_lookup(exercise)` → form cues, muscles, equipment

### Wearable tools (Phase 4 — stubs first)
- `get_sleep(date)`, `get_hrv(date)`, `get_steps(date)`, `get_recovery(date)`

### Outcome tracking (Phase 5)
- `make_prescription(target_outcome, action, deadline)` → returns id
- `check_prescription(id)` → bot self-audits results

## Sub-agents (Phase 3)

Each sub-agent is a separate Gemini 3 call with focused tools and a narrow system
prompt. Main coach delegates and synthesizes.

- **Critic.** Tools: `get_recent_messages`, `get_memory`, `get_today_macros`. Job:
  audit any prescription before it ships. Returns either {approved} or
  {revise: "specific issue"}. Catches the hallucination class of bugs.
- **Researcher.** Tools: `web_search`, `pubmed_search`, `web_fetch`. Job: ground
  any factual claim. Returns sources.
- **Planner.** Tools: `bmr_calc`, `tdee_calc`, `macro_split`, `make_prescription`.
  Job: turn coaching intent into a structured multi-day plan with explicit targets.

## Agent loop pseudocode

```python
def agent_chat(user_msg):
    history = get_recent_messages(30)
    system = build_system_prompt()  # smaller now — most content moves to tools
    tools = TOOL_REGISTRY.schemas()
    messages = history + [{"role": "user", "content": user_msg}]

    for iteration in range(MAX_ITERATIONS):  # 8
        resp = gemini.generate(messages, tools=tools, system=system)
        if resp.function_calls:
            results = parallel_execute(resp.function_calls)
            messages.append(resp)
            messages.append({"role": "tool", "content": results})
            continue
        # Text response — run through critic before send
        critique = critic.audit(resp.text, messages)
        if critique.approved:
            return resp.text
        messages.append({"role": "system", "content": f"REVISE: {critique.reason}"})
    return resp.text  # fallback after max iterations
```

## Security boundaries

- All tool execution happens in-process (no shell, no eval of arbitrary code).
- `compute` uses a restricted AST evaluator, not `eval()`.
- Web fetches respect a domain allowlist for safety-critical claims.
- File writes only to `data/` directory.
- Wearable credentials stored in OS keychain, not data/.

## Migration plan

1. v6.0 built in parallel files. v5.6 keeps coaching Alex.
2. v6.0 development uses same `data/` directory — meals/memory/etc shared.
3. Test suite (`tests_v6.py`) replays scenarios from v5.6's failure log.
4. When all tests pass, launcher gets `--v6` flag.
5. Soft cutover: Alex runs `--v6` for one day. v5.6 stays on disk as fallback.
6. Hard cutover: rename iron_mind.py → iron_mind_v5_archive.py, iron_mind_v6.py → iron_mind.py.

## Test suite (must pass before cutover)

These are scenarios that broke v5.6:
1. Hallucination of macro state (claim user ate things he didn't).
2. Contradictory prescriptions in adjacent turns.
3. Loss of meal data when conversation context gets long.
4. Encoding crashes when user includes em-dashes.
5. Memory wipe due to atomic-write race.
6. JSON parse failures swallowing extracted memories.
7. macros.get returning None instead of 0.
8. Late-night prescription that ignores time-of-day.
9. Recommending dense carbs when memory says user prefers volume.
10. Forgetting prescriptions across session boundaries.
+ 10 new scenarios for tools that didn't exist in v5.6.

Each test is a scripted conversation with assertions on tool calls made and final
text content.

## Cost model

Per substantive turn:
- 1 routing call (model decides which tools)
- N parallel tool executions (free — local Python)
- 1 synthesis call (final text)
- 1 critic call

That's 2-3 LLM calls vs v5.6's 1. ~3x token cost per turn. Mitigated by:
- Tactical messages skip the agent loop entirely (route to direct chat)
- Tool results are cheap (pure data)
- Critic uses Lite, not Flash 3

Estimated daily LLM spend at full load: ~$0.50 (vs ~$0.15 in v5.6). Still trivial.
