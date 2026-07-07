"""
Iron Mind v6.0 — Onboarding Flow

A multi-turn /setup conversation that walks a new user through:
1. Name, age, sex, height, current weight
2. Primary goal (one or two sentences in their voice)
3. Active phase (lean bulk / cut / maintenance / recomp / build strength)
4. Daily macro targets (computed from BMR/TDEE if they don't know)
5. Training days per week
6. Any injuries to program around
7. Anything they want the coach to know about them — values, beliefs, things they care about

Output: profile.json + 3-5 seeded identity_beliefs in memory.json.

State machine kept in data/onboarding_state.json so the flow survives restarts.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import iron_mind_tools as TOOLS

PACIFIC = ZoneInfo("America/Los_Angeles")
ONBOARDING_F = os.path.join(TOOLS.DATA_DIR, "onboarding_state.json")

ONBOARDING_STEPS = [
    ("name", "What's your name? (just first name is fine)"),
    ("age", "Age in years?"),
    ("sex", "Sex — male, female, or other? (used for BMR/TDEE math)"),
    ("height", "Height? You can say it like '5'10\"' or '178cm' or just '70 inches'."),
    ("current_weight", "Current weight in pounds?"),
    ("primary_goal", "In one or two sentences, what are you actually trying to do here? Don't give me 'lose weight' — give me what you're really after."),
    ("active_phase", "What's the current active phase? Common ones: lean bulk, cut, maintenance, recomp, strength build, peak. Or describe yours."),
    ("training_days", "How many days per week do you actually train? (be honest, not aspirational)"),
    ("injuries", "Any injuries or limitations the coach needs to program around? (say 'none' if not — we won't assume)"),
    ("philosophy", "Last one. Anything you want this coach to know about WHO you are? Values, beliefs, books that have shaped you, what you care about beyond the body. This is what makes the coaching personal — skip if you don't want to share."),
]

def load_onboarding_state(chat_id: str) -> dict:
    state = TOOLS._load(ONBOARDING_F, {})
    return state.get(chat_id, {"step": 0, "answers": {}, "started": None, "complete": False})

def save_onboarding_state(chat_id: str, user_state: dict):
    state = TOOLS._load(ONBOARDING_F, {})
    state[chat_id] = user_state
    TOOLS._save(ONBOARDING_F, state)

def is_onboarding_active(chat_id: str) -> bool:
    s = load_onboarding_state(chat_id)
    return bool(s.get("step", 0) > 0 and not s.get("complete"))

def start_onboarding(chat_id: str) -> str:
    """Begin the /setup flow. Returns the first question."""
    state = {
        "step": 1,
        "answers": {},
        "started": datetime.now(PACIFIC).isoformat(),
        "complete": False,
    }
    save_onboarding_state(chat_id, state)
    welcome = (
        "Setup. I'll ask you 10 quick things, then I'll be calibrated to you specifically.\n"
        "Type /cancel anytime to bail. Your answers are stored locally on your machine.\n\n"
    )
    return welcome + "1/10: " + ONBOARDING_STEPS[0][1]

def next_onboarding_question(chat_id: str, user_reply: str) -> tuple:
    """Process the user's answer and return (next_question, is_complete).
    If complete, also commits the profile + seed memory."""
    state = load_onboarding_state(chat_id)
    step = state.get("step", 0)
    if step < 1 or step > len(ONBOARDING_STEPS):
        return ("Onboarding state invalid. /setup to restart.", False)

    if user_reply.strip().lower() == "/cancel":
        state["complete"] = False
        state["step"] = 0
        save_onboarding_state(chat_id, state)
        return ("Onboarding canceled. /setup to start over.", False)

    # Record this step's answer
    field, _ = ONBOARDING_STEPS[step - 1]
    state["answers"][field] = user_reply.strip()
    state["step"] = step + 1

    # If we've collected all steps, commit
    if state["step"] > len(ONBOARDING_STEPS):
        state["complete"] = True
        state["completed_at"] = datetime.now(PACIFIC).isoformat()
        save_onboarding_state(chat_id, state)
        commit_profile_from_onboarding(state["answers"])
        return (_build_completion_message(state["answers"]), True)

    save_onboarding_state(chat_id, state)
    next_field, next_q = ONBOARDING_STEPS[state["step"] - 1]
    return (f"{state['step']}/{len(ONBOARDING_STEPS)}: {next_q}", False)

def _parse_height(s: str) -> str:
    """Normalize height input to feet'inches\" format."""
    s = s.strip().lower()
    # 5'10" or 5'10 or 5 10 → 5'10"
    m = re.match(r"(\d+)\s*[\'\s]+(\d+)", s)
    if m:
        return f"{m.group(1)}'{m.group(2)}\""
    # 70 inches
    m = re.match(r"(\d+)\s*(in|inches)", s)
    if m:
        inches = int(m.group(1))
        return f"{inches // 12}'{inches % 12}\""
    # 178cm or 178 cm
    m = re.match(r"(\d+)\s*cm", s)
    if m:
        cm = int(m.group(1))
        inches = round(cm / 2.54)
        return f"{inches // 12}'{inches % 12}\""
    return s  # accept whatever they wrote if we can't parse

def _parse_int(s: str, default=0):
    m = re.search(r"\d+", s)
    return int(m.group()) if m else default

def commit_profile_from_onboarding(answers: dict):
    """Convert raw onboarding answers into profile.json + seed memories."""
    name = answers.get("name", "User").strip().title().split()[0]
    age = _parse_int(answers.get("age", "33"), 33)
    sex_raw = answers.get("sex", "male").lower()
    sex = "male" if "m" in sex_raw[:3] else ("female" if "f" in sex_raw[:3] else "other")
    height = _parse_height(answers.get("height", "5'10\""))
    weight = _parse_int(answers.get("current_weight", "165"), 165)
    primary_goal = answers.get("primary_goal", "Improve overall health and fitness.")
    active_phase = answers.get("active_phase", "general fitness")
    train_days = max(1, min(7, _parse_int(answers.get("training_days", "4"), 4)))
    injuries = answers.get("injuries", "").strip()
    philosophy = answers.get("philosophy", "").strip()

    # Compute reasonable macro starting points via BMR/TDEE
    bmr_result = TOOLS.bmr_calc(weight, _height_to_inches(height), age, sex)
    bmr = bmr_result.get("bmr_kcal", 1700)
    tdee_result = TOOLS.tdee_calc(bmr, 1.55)  # moderate activity default
    tdee = tdee_result.get("tdee_kcal", 2500)

    # Macro targets from phase
    phase_lower = active_phase.lower()
    if "bulk" in phase_lower or "build" in phase_lower or "growth" in phase_lower or "muscle" in phase_lower:
        cal_target = tdee + 250
    elif "cut" in phase_lower or "lose" in phase_lower or "shred" in phase_lower:
        cal_target = max(1500, tdee - 400)
    else:
        cal_target = tdee
    protein_target = round(weight * 1.0)  # 1g/lb baseline
    fat_target = round(cal_target * 0.25 / 9)
    carb_target = round((cal_target - protein_target * 4 - fat_target * 9) / 4)

    profile = {
        "name": name,
        "age": age,
        "sex": sex,
        "height": height,
        "current_weight": weight,
        "primary_goal": primary_goal,
        "active_phase": active_phase,
        "started": datetime.now(PACIFIC).strftime("%Y-%m-%d"),
        "license_to_prescribe": True,
        "goals": {
            "primary": f"{primary_goal} Active phase: {active_phase}.",
            "calories": cal_target,
            "protein": protein_target,
            "carbs": carb_target,
            "fat": fat_target,
            "training_days": train_days,
            "weigh_in_day": "Monday",
        },
    }
    TOOLS._save(TOOLS.PROFILE_F, profile)

    # Seed memory with the philosophy and injuries
    mem = TOOLS._load(TOOLS.MEMORY_F, {})
    for k in TOOLS.MEM_KEYS: mem.setdefault(k, [])
    today = datetime.now(PACIFIC).strftime("%Y-%m-%d")

    if philosophy and len(philosophy) > 10 and "skip" not in philosophy.lower()[:20]:
        mem["identity_beliefs"].append({
            "text": philosophy[:500],
            "ts": today, "importance": 5,
            "tags": ["onboarding", "self_described", "philosophy"],
            "last_seen": today, "count": 1,
        })

    mem["goals"].append({
        "text": f"Primary goal (self-described): {primary_goal}. Active phase: {active_phase}.",
        "ts": today, "importance": 5,
        "tags": ["onboarding", "goal", "confirmed"],
        "last_seen": today, "count": 1,
    })

    mem["body_data"].append({
        "text": f"Onboarded at {weight} lbs, {height}, {age}yo {sex}.",
        "ts": today, "importance": 4,
        "tags": ["onboarding", "baseline"],
        "last_seen": today, "count": 1,
    })

    if injuries and injuries.lower() not in ("none", "no", "n/a", "nothing", ""):
        mem["injuries"].append({
            "text": injuries[:400],
            "ts": today, "importance": 5,
            "tags": ["onboarding", "physical_limit", "confirmed"],
            "last_seen": today, "count": 1,
        })

    TOOLS._save(TOOLS.MEMORY_F, mem)

def _height_to_inches(h: str) -> int:
    """Convert '5'10"' to inches."""
    m = re.match(r"(\d+)['\s]+(\d+)", h)
    if m:
        return int(m.group(1)) * 12 + int(m.group(2))
    return 65  # default 5'5"

def _build_completion_message(answers: dict) -> str:
    name = answers.get("name", "User").strip().title().split()[0]
    profile = TOOLS._load(TOOLS.PROFILE_F, {})
    g = profile.get("goals", {})
    return (
        f"Setup complete, {name}.\n\n"
        f"Your starting targets, computed from your numbers:\n"
        f"  {g.get('calories')} cal / {g.get('protein')}g P / {g.get('carbs')}g C / {g.get('fat')}g F\n"
        f"  {g.get('training_days')}x/week training\n\n"
        f"Adjust any of these by just telling me. Now talk to me — log a meal, ask a hard question, "
        f"or just say what's on your mind. I'm calibrated to you."
    )

if __name__ == "__main__":
    print("Onboarding module loaded.")
    print(f"Steps: {len(ONBOARDING_STEPS)}")
    for i, (field, q) in enumerate(ONBOARDING_STEPS, 1):
        print(f"  {i}. [{field}] {q[:60]}{'...' if len(q) > 60 else ''}")
