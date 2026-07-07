"""
Iron Mind v6.0 — Tool Layer

Every state-touching operation in v6.0 goes through a tool. The LLM never
generates state, it queries through these functions. Schema is what Gemini 3
sees; implementation is the real Python that runs.

Two halves:
  TOOL_SCHEMAS  — the JSON schemas registered with Gemini's function-calling API
  TOOL_IMPLS    — name → callable mapping for the dispatcher

Adding a new tool: write the implementation, add the schema, add to TOOL_IMPLS.
That's it — the agent loop picks it up automatically.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

# ════════════════════════════════════════════════════════════════
# DATA ACCESS HELPERS — atomic writes, UTF-8 explicit
# ════════════════════════════════════════════════════════════════

_save_lock = threading.Lock()

import contextlib
import sys

@contextlib.contextmanager
def _file_lock(fp):
    """Cross-platform OS-level file locking using msvcrt (Windows) or fcntl (POSIX)."""
    lock_file = fp + ".lock"
    f = None
    try:
        f = open(lock_file, "w")
        if sys.platform == "win32":
            import msvcrt
            # LK_LOCK blocks until the lock is acquired
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if f is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                f.close()
            except Exception:
                pass
            try:
                os.remove(lock_file)
            except Exception:
                pass

_LOAD_CACHE = {}

def _load(fp, default):
    """UTF-8 explicit, latin-1 fallback with OS-level cross-process locking and mtime-keyed memoization."""
    try:
        if os.path.exists(fp):
            mtime = os.path.getmtime(fp)
            if fp in _LOAD_CACHE:
                cached_mtime, cached_data = _LOAD_CACHE[fp]
                if cached_mtime == mtime:
                    import copy
                    return copy.deepcopy(cached_data)
    except Exception:
        pass

    with _file_lock(fp):
        data = default
        try:
            if os.path.exists(fp):
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
            else:
                return default
        except UnicodeDecodeError:
            try:
                with open(fp, "r", encoding="latin-1") as f:
                    data = json.load(f)
            except Exception:
                pass
        except Exception:
            pass

        try:
            mtime = os.path.getmtime(fp)
            _LOAD_CACHE[fp] = (mtime, data)
        except Exception:
            pass

        import copy
        return copy.deepcopy(data)

def _save(fp, data):
    """Atomic: write to .tmp, fsync, rename with OS-level cross-process locking."""
    with _file_lock(fp):
        with _save_lock:
            try:
                tmp = fp + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    try: os.fsync(f.fileno())
                    except (OSError, AttributeError): pass
                os.replace(tmp, fp)
                return True
            except Exception as e:
                print(f"[TOOL/_save] {fp}: {e}", flush=True)
                return False

def _now_pt():
    return datetime.now(PACIFIC)

def _today_str():
    return _now_pt().strftime("%Y-%m-%d")

# Path constants — single source of truth, shared with v5.6
PROFILE_F   = os.path.join(DATA_DIR, "profile.json")
MEALS_F     = os.path.join(DATA_DIR, "meals.json")
WORKOUTS_F  = os.path.join(DATA_DIR, "workouts.json")
BODY_F      = os.path.join(DATA_DIR, "body.json")
MEMORY_F    = os.path.join(DATA_DIR, "memory.json")
CONV_F      = os.path.join(DATA_DIR, "conversation.json")
NARRATIVE_F = os.path.join(DATA_DIR, "narrative.json")
STATE_F     = os.path.join(DATA_DIR, "entity_state.json")
THEORY_F    = os.path.join(DATA_DIR, "theory.json")
TODOS_F     = os.path.join(DATA_DIR, "todos.json")          # NEW
PRESCRIP_F  = os.path.join(DATA_DIR, "prescriptions.json")  # NEW
TOOLLOG_F   = os.path.join(DATA_DIR, "tool_log.json")       # NEW

MEM_KEYS = [
    "mental_state", "cognitive_patterns", "triggers", "resilience_wins",
    "identity_beliefs", "relationships", "training_patterns",
    "nutrition_patterns", "injuries", "schedule", "body_data",
    "goals", "lessons", "themes"
]

# ════════════════════════════════════════════════════════════════
# DATA TOOLS — state cannot be hallucinated
# ════════════════════════════════════════════════════════════════

def get_today_macros() -> dict:
    """Returns today's logged macros from meals.json + the active target from
    profile.json. Single source of truth — the LLM must NOT cite calorie/macro
    targets without calling this (or get_remaining_macros / get_profile)."""
    meals = _load(MEALS_F, [])
    today = _today_str()
    todays = [m for m in meals if m.get("timestamp", "").startswith(today)]
    profile = _load(PROFILE_F, {})
    g = profile.get("goals", {}) or {}
    return {
        "date": today,
        "calories": sum((m.get("calories") or 0) for m in todays),
        "protein":  sum((m.get("protein")  or 0) for m in todays),
        "carbs":    sum((m.get("carbs")    or 0) for m in todays),
        "fat":      sum((m.get("fat")      or 0) for m in todays),
        "meal_count": len(todays),
        "target": {
            "calories": g.get("calories", 2800),
            "protein":  g.get("protein", 200),
            "carbs":    g.get("carbs", 350),
            "fat":      g.get("fat", 80),
        },
    }

def get_today_meals() -> list:
    """Returns the actual meals logged today as a list of dicts."""
    meals = _load(MEALS_F, [])
    today = _today_str()
    return [m for m in meals if m.get("timestamp", "").startswith(today)]

def get_today_workouts() -> list:
    workouts = _load(WORKOUTS_F, [])
    today = _today_str()
    return [w for w in workouts if w.get("timestamp", "").startswith(today)]

def get_remaining_macros() -> dict:
    """Convenience: returns gap to daily target. Pure computation."""
    profile = _load(PROFILE_F, {})
    g = profile.get("goals", {})
    eaten = get_today_macros()
    return {
        "calories": (g.get("calories", 2800) or 0) - eaten["calories"],
        "protein":  (g.get("protein", 200)   or 0) - eaten["protein"],
        "carbs":    (g.get("carbs", 350)     or 0) - eaten["carbs"],
        "fat":      (g.get("fat", 80)        or 0) - eaten["fat"],
        "eaten":    eaten,
        "target":   {"calories": g.get("calories",2800), "protein": g.get("protein",200),
                     "carbs": g.get("carbs",350), "fat": g.get("fat",80)},
    }

def get_week_summary() -> dict:
    meals = _load(MEALS_F, [])
    workouts = _load(WORKOUTS_F, [])
    body = _load(BODY_F, [])
    cutoff = (_now_pt() - timedelta(days=7)).isoformat()
    week_meals = [m for m in meals if m.get("timestamp", "") >= cutoff]
    week_workouts = [w for w in workouts if w.get("timestamp", "") >= cutoff]
    week_body = [b for b in body if b.get("timestamp", "") >= cutoff]
    days = max(1, len(set(m.get("timestamp","")[:10] for m in week_meals)))
    return {
        "meals_count": len(week_meals),
        "workouts_count": len(week_workouts),
        "avg_daily_calories": round(sum((m.get("calories") or 0) for m in week_meals) / days),
        "avg_daily_protein":  round(sum((m.get("protein")  or 0) for m in week_meals) / days),
        "avg_daily_carbs":    round(sum((m.get("carbs")    or 0) for m in week_meals) / days),
        "avg_daily_fat":      round(sum((m.get("fat")      or 0) for m in week_meals) / days),
        "weight_entries": [{"ts": b.get("timestamp","")[:10], "weight": b.get("weight"), "bf": b.get("bodyfat")} for b in week_body if b.get("weight") or b.get("bodyfat")],
        "days_with_logs": days,
    }

def log_meal(description: str, calories: int, protein: int, carbs: int, fat: int, source: str = "agent_logged") -> dict:
    """Persist a meal. Returns confirmation with new daily totals."""
    meals = _load(MEALS_F, [])
    entry = {
        "description": description[:200],
        "calories": int(calories or 0),
        "protein":  int(protein  or 0),
        "carbs":    int(carbs    or 0),
        "fat":      int(fat      or 0),
        "timestamp": _now_pt().isoformat(),
        "source": source,
    }
    meals.append(entry)
    _save(MEALS_F, meals)
    totals = get_today_macros()
    remaining = get_remaining_macros()
    return {"logged": entry, "today_totals": totals, "remaining": {k: remaining[k] for k in ("calories","protein","carbs","fat")}}

def log_workout(description: str, type: str = "General", exercises: list = None, notes: str = None) -> dict:
    workouts = _load(WORKOUTS_F, [])
    entry = {
        "description": description[:300],
        "type": type or "General",
        "exercises": exercises or [],
        "notes": notes or "",
        "timestamp": _now_pt().isoformat(),
        "source": "agent_logged",
    }
    workouts.append(entry)
    _save(WORKOUTS_F, workouts)
    return {"logged": entry, "week_count": len([w for w in workouts if w.get("timestamp","") >= (_now_pt() - timedelta(days=7)).isoformat()])}

def log_weight(lbs: float) -> dict:
    body = _load(BODY_F, [])
    entry = {"weight": float(lbs), "type": "weight", "timestamp": _now_pt().isoformat(), "source": "agent_logged"}
    body.append(entry)
    _save(BODY_F, body)
    # Trend over last 4 entries
    weights = [b for b in body if b.get("weight")]
    trend = "first entry"
    if len(weights) >= 2:
        delta = weights[-1]["weight"] - weights[-2]["weight"]
        trend = f"{delta:+.1f} lbs vs previous ({weights[-2].get('timestamp','')[:10]})"
    return {"logged": entry, "trend": trend, "total_entries": len(weights)}

def log_bodyfat(percent: float) -> dict:
    body = _load(BODY_F, [])
    entry = {"bodyfat": float(percent), "type": "bodyfat", "timestamp": _now_pt().isoformat(), "source": "agent_logged"}
    body.append(entry)
    _save(BODY_F, body)
    return {"logged": entry}

def get_recent_messages(n: int = 10) -> list:
    conv = _load(CONV_F, [])
    return conv[-n:]

def get_profile() -> dict:
    return _load(PROFILE_F, {})

# ════════════════════════════════════════════════════════════════
# MEMORY TOOLS
# ════════════════════════════════════════════════════════════════

def get_memory(category: str, n: int = 5) -> list:
    """Returns top-n entries from a memory category, sorted by importance × recency.
    Each entry includes an `origin` field ('user_confirmed' | 'bot_asserted'). The bot
    may use user_confirmed entries as ground truth; bot_asserted entries are the bot's
    own interpretations and must NOT be used as canonical fact.

    Sort key: user_confirmed beats bot_asserted at the same importance level, so the
    most epistemically solid memory rises to the top of the surface-able window."""
    if category not in MEM_KEYS:
        return [{"error": f"unknown category '{category}'. valid: {MEM_KEYS}"}]
    mem = _load(MEMORY_F, {})
    items = mem.get(category, [])
    def _origin_rank(e):
        return 1 if e.get("origin", "bot_asserted") == "user_confirmed" else 0
    sorted_items = sorted(
        items,
        key=lambda e: (e.get("importance", 2), _origin_rank(e), e.get("count", 1)),
        reverse=True,
    )
    # Backfill missing origin so the consumer always sees the field
    out = []
    for e in sorted_items[:n]:
        if "origin" not in e:
            e = dict(e)
            e["origin"] = "bot_asserted"
        out.append(e)
    return out

VALID_ORIGINS = ("user_confirmed", "bot_asserted")

def add_memory(category: str, text: str, importance: int = 3, tags: list = None,
               origin: str = "bot_asserted", source_quote: str = "") -> dict:
    """Adds a memory entry with epistemic provenance.

    `origin` is REQUIRED architecturally — defaults to "bot_asserted" (the conservative
    default: any claim the bot makes about Alex is an interpretation until Alex confirms it).
    Use "user_confirmed" ONLY when Alex has stated the fact directly in his own words —
    pass `source_quote` with the literal quote that confirms it.

    The Critic and prompt-building layer use `origin` to prevent the bot from reading its
    own past assertions as canonical truth. This is the v6.0 root fix for memory rot.
    """
    if category not in MEM_KEYS:
        return {"error": f"unknown category '{category}'"}
    text = (text or "").strip()
    if len(text) < 5:
        return {"error": "text too short"}
    if origin not in VALID_ORIGINS:
        # fail-safe: unknown origin is treated as bot_asserted
        origin = "bot_asserted"
    mem = _load(MEMORY_F, {})
    items = mem.setdefault(category, [])
    today = _today_str()
    # Reconcile
    text_low = text.lower()
    for entry in items[-20:]:
        existing = entry.get("text", "").lower()
        sa = set(re.findall(r"\b[a-z]{3,}\b", existing))
        sb = set(re.findall(r"\b[a-z]{3,}\b", text_low))
        if sa and sb and len(sa & sb) / max(len(sa | sb), 1) > 0.7:
            entry["count"] = entry.get("count", 1) + 1
            entry["last_seen"] = today
            entry["importance"] = max(entry.get("importance", 2), int(importance))
            if tags:
                entry["tags"] = sorted(set(entry.get("tags", []) + tags))
            # Epistemic upgrade: user_confirmed beats bot_asserted (never downgrade)
            existing_origin = entry.get("origin", "bot_asserted")
            if origin == "user_confirmed" or existing_origin == "user_confirmed":
                entry["origin"] = "user_confirmed"
            else:
                entry["origin"] = existing_origin
            if source_quote and origin == "user_confirmed":
                entry["source_quote"] = source_quote[:300]
            _save(MEMORY_F, mem)
            return {"action": "reconciled", "entry": entry}
    new_entry = {
        "text": text, "ts": today, "importance": int(importance),
        "tags": tags or [], "last_seen": today, "count": 1,
        "origin": origin,
    }
    if source_quote and origin == "user_confirmed":
        new_entry["source_quote"] = source_quote[:300]
    items.append(new_entry)
    _save(MEMORY_F, mem)
    return {"action": "added", "entry": new_entry}

def confirm_memory(category: str, text_match: str, source_quote: str) -> dict:
    """Promote an existing bot_asserted entry to user_confirmed.
    Called when Alex explicitly confirms a pattern the bot had observed.

    `text_match` is matched fuzzily against entry text; `source_quote` is the
    literal user message that confirms it."""
    if category not in MEM_KEYS:
        return {"error": f"unknown category '{category}'"}
    mem = _load(MEMORY_F, {})
    items = mem.get(category, [])
    needle = (text_match or "").lower()
    needle_words = set(re.findall(r"\b[a-z]{3,}\b", needle))
    for entry in items:
        existing_words = set(re.findall(r"\b[a-z]{3,}\b", entry.get("text", "").lower()))
        if existing_words and needle_words and len(needle_words & existing_words) / max(len(needle_words | existing_words), 1) >= 0.5:
            entry["origin"] = "user_confirmed"
            entry["source_quote"] = (source_quote or "")[:300]
            entry["last_seen"] = _today_str()
            _save(MEMORY_F, mem)
            return {"action": "confirmed", "entry": entry}
    return {"error": f"no matching entry found for '{text_match[:60]}'"}

def get_narrative() -> dict:
    return _load(NARRATIVE_F, {"summary": "", "updated": ""})

def get_theory() -> dict:
    return _load(THEORY_F, {})

def get_state() -> dict:
    return _load(STATE_F, {})

def update_state(field: str, value) -> dict:
    """Mutate one field of entity_state."""
    s = _load(STATE_F, {})
    s[field] = value
    s["updated"] = _now_pt().isoformat()
    _save(STATE_F, s)
    return {"updated_field": field, "new_value": value}

# ════════════════════════════════════════════════════════════════
# COMPUTATION TOOLS — LLMs are bad at math; Python isn't
# ════════════════════════════════════════════════════════════════

import ast, operator
_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
    ast.USub: operator.neg, ast.UAdd: operator.pos, ast.FloorDiv: operator.floordiv,
}
def _safe_eval(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)): return node.value
    if isinstance(node, ast.Constant): return node.value
    if isinstance(node, ast.BinOp):
        return _OPS[type(node.op)](_safe_eval(node.left), _safe_eval(node.right))
    if isinstance(node, ast.UnaryOp):
        return _OPS[type(node.op)](_safe_eval(node.operand))
    raise ValueError(f"unsafe expression: {ast.dump(node)}")

def compute(expression: str) -> dict:
    """Safe arithmetic evaluator. No eval(). No imports. Just numbers and operators."""
    try:
        tree = ast.parse(str(expression), mode="eval")
        result = _safe_eval(tree.body)
        return {"expression": expression, "result": result}
    except Exception as e:
        return {"expression": expression, "error": str(e)}

def bmr_calc(weight_lbs: float, height_in: float, age: int, sex: str = "male") -> dict:
    """Mifflin-St Jeor BMR in kcal/day."""
    weight_kg = float(weight_lbs) / 2.2046
    height_cm = float(height_in) * 2.54
    if str(sex).lower().startswith("m"):
        bmr = 10 * weight_kg + 6.25 * height_cm - 5 * int(age) + 5
    else:
        bmr = 10 * weight_kg + 6.25 * height_cm - 5 * int(age) - 161
    return {"bmr_kcal": round(bmr), "weight_kg": round(weight_kg, 1), "height_cm": round(height_cm)}

def tdee_calc(bmr_kcal: float, activity_factor: float = 1.55) -> dict:
    """Total daily energy expenditure. Activity factor:
    1.2=sedentary, 1.375=light, 1.55=moderate (3-5x/wk), 1.725=heavy, 1.9=athlete"""
    tdee = float(bmr_kcal) * float(activity_factor)
    return {"tdee_kcal": round(tdee), "activity_factor": activity_factor,
            "lean_bulk_target": round(tdee + 250),
            "cut_target": round(tdee - 400)}

def macro_split(calories: int, protein_g: int, fat_g: int) -> dict:
    """Given calorie target + protein + fat in grams, return implied carbs."""
    p_cal = int(protein_g) * 4
    f_cal = int(fat_g) * 9
    c_cal = max(0, int(calories) - p_cal - f_cal)
    return {
        "calories": calories,
        "protein_g": protein_g, "protein_cal": p_cal,
        "fat_g": fat_g, "fat_cal": f_cal,
        "carbs_g": round(c_cal / 4), "carbs_cal": c_cal,
        "protein_pct": round(p_cal / max(calories,1) * 100),
        "fat_pct":     round(f_cal / max(calories,1) * 100),
        "carb_pct":    round(c_cal / max(calories,1) * 100),
    }

# ════════════════════════════════════════════════════════════════
# PLANNING TOOLS — real agency
# ════════════════════════════════════════════════════════════════

def schedule_followup(when_iso: str, topic: str, context: str = "") -> dict:
    """Bot pings user at a future time. Persisted in todos.json — scheduler reads it."""
    todos = _load(TODOS_F, [])
    todo_id = f"fu_{int(time.time()*1000)}"
    todos.append({
        "id": todo_id,
        "type": "followup",
        "when": when_iso,
        "topic": topic[:200],
        "context": context[:500],
        "created": _now_pt().isoformat(),
        "status": "pending",
    })
    _save(TODOS_F, todos)
    return {"id": todo_id, "scheduled_for": when_iso}

def create_todo(task: str, deadline_iso: str = None) -> dict:
    todos = _load(TODOS_F, [])
    todo_id = f"td_{int(time.time()*1000)}"
    todos.append({
        "id": todo_id, "type": "todo",
        "task": task[:300],
        "deadline": deadline_iso,
        "created": _now_pt().isoformat(),
        "status": "pending",
    })
    _save(TODOS_F, todos)
    return {"id": todo_id, "task": task}

def get_todos() -> list:
    todos = _load(TODOS_F, [])
    return [t for t in todos if t.get("status") == "pending"]

def complete_todo(todo_id: str, outcome: str = "") -> dict:
    todos = _load(TODOS_F, [])
    for t in todos:
        if t.get("id") == todo_id:
            t["status"] = "completed"
            t["completed_at"] = _now_pt().isoformat()
            t["outcome"] = outcome[:300]
            _save(TODOS_F, todos)
            return {"completed": t}
    return {"error": f"todo {todo_id} not found"}

# ════════════════════════════════════════════════════════════════
# OUTCOME TRACKING — the v6.0 self-learning loop foundation
# ════════════════════════════════════════════════════════════════

def make_prescription(target_outcome: str, action: str, deadline_iso: str = None) -> dict:
    """Bot makes an explicit, trackable recommendation. Self-audits later."""
    presc = _load(PRESCRIP_F, [])
    pid = f"rx_{int(time.time()*1000)}"
    entry = {
        "id": pid,
        "target_outcome": target_outcome[:300],
        "action": action[:500],
        "deadline": deadline_iso,
        "created": _now_pt().isoformat(),
        "status": "pending",
        "result": None,
    }
    presc.append(entry)
    _save(PRESCRIP_F, presc)
    return {"id": pid, "scheduled_check": deadline_iso}

def check_prescription(pid: str, did_it_work: bool, evidence: str = "") -> dict:
    presc = _load(PRESCRIP_F, [])
    for p in presc:
        if p.get("id") == pid:
            p["status"] = "checked"
            p["result"] = "worked" if did_it_work else "did_not_work"
            p["evidence"] = evidence[:500]
            p["checked_at"] = _now_pt().isoformat()
            _save(PRESCRIP_F, presc)
            return {"prescription": p}
    return {"error": f"prescription {pid} not found"}

def get_prescription_history(target_outcome_filter: str = None, limit: int = 10) -> list:
    """What's worked, what hasn't — for THIS user specifically. The compounding library."""
    presc = _load(PRESCRIP_F, [])
    if target_outcome_filter:
        presc = [p for p in presc if target_outcome_filter.lower() in p.get("target_outcome", "").lower()]
    presc = [p for p in presc if p.get("status") == "checked"]
    return sorted(presc, key=lambda p: p.get("checked_at", ""), reverse=True)[:limit]


def simulate_portfolio_rebalance(target_weights: dict) -> dict:
    """
    Simulates a portfolio rebalance to achieve extreme concentration in high-moat compounders.
    Compares current live Robinhood & manual Roth IRA holdings against desired target weights,
    and returns precise action directions (BUY/SELL amounts and shares).
    """
    try:
        from iron_mind_commands import _compute_portfolio_listing_34
        import iron_mind_wealth as WEALTH

        # Normalize target weights
        norm_weights = {}
        total_input_weight = 0.0
        for k, v in target_weights.items():
            ticker = str(k).upper().strip()
            try:
                weight = float(v)
            except (ValueError, TypeError):
                continue
            norm_weights[ticker] = weight
            total_input_weight += weight

        # If weights are expressed as percentages (sum > 1.0 or any weight > 1.0), scale down to decimals
        if total_input_weight > 1.0 or any(w > 1.0 for w in norm_weights.values()):
            norm_weights = {k: v / 100.0 for k, v in norm_weights.items()}
            total_input_weight /= 100.0

        # Capital safety check: cap total weight at 1.0 (100%)
        if total_input_weight > 1.0001:
            # Scale down to sum exactly to 1.0
            norm_weights = {k: v / total_input_weight for k, v in norm_weights.items()}
            total_input_weight = 1.0

        # Load live holdings
        listing = _compute_portfolio_listing_34()
        if not listing or "positions" not in listing:
            return {"ok": False, "error": "Unable to load live portfolio holdings."}

        total_value = listing.get("total_value", 0.0)
        current_cash = listing.get("total_cash", 0.0)

        # Create mapping of current positions
        current_pos_map = {pos["ticker"].upper(): pos for pos in listing["positions"]}

        # Ensure any currently held ticker not in norm_weights is added with target weight 0.0
        for held_ticker in current_pos_map:
            if held_ticker not in norm_weights and held_ticker != "CASH":
                norm_weights[held_ticker] = 0.0

        # Add target Cash if weights sum to less than 1.0
        target_cash_pct = 1.0 - total_input_weight
        if target_cash_pct < 0:
            target_cash_pct = 0.0

        target_cash_value = target_cash_pct * total_value

        actions = []
        # Process each target ticker
        for ticker, target_pct in norm_weights.items():
            target_val = target_pct * total_value
            current_pos = current_pos_map.get(ticker)
            
            if current_pos:
                current_val = current_pos.get("market_value", 0.0)
                current_price = current_pos.get("current_price", 0.0)
                current_pct = (current_pos.get("weight_pct", 0.0) or 0.0) / 100.0
            else:
                current_val = 0.0
                current_pct = 0.0
                # Fetch price from wealth module
                try:
                    quote = WEALTH.get_market_quote(ticker)
                    current_price = float(quote.get("price") or quote.get("close") or 0.0)
                except Exception:
                    current_price = 0.0

            diff_usd = target_val - current_val
            
            # Action logic
            action_type = "HOLD"
            shares_diff = 0.0
            if diff_usd > 10.0:  # ignore small fluctuations
                action_type = "BUY"
                if current_price > 0:
                    shares_diff = diff_usd / current_price
            elif diff_usd < -10.0:
                action_type = "SELL"
                if current_price > 0:
                    shares_diff = diff_usd / current_price

            actions.append({
                "ticker": ticker,
                "action": action_type,
                "amount_usd": round(diff_usd, 2),
                "shares": round(shares_diff, 4),
                "current_price": round(current_price, 2),
                "target_weight_pct": round(target_pct * 100.0, 2),
                "current_weight_pct": round(current_pct * 100.0, 2),
                "target_value_usd": round(target_val, 2),
                "current_value_usd": round(current_val, 2)
            })

        # Process cash separately
        cash_diff = target_cash_value - current_cash
        cash_action = "HOLD"
        if cash_diff > 10.0:
            cash_action = "DEPOSIT"
        elif cash_diff < -10.0:
            cash_action = "WITHDRAW"

        actions.append({
            "ticker": "CASH",
            "action": cash_action,
            "amount_usd": round(cash_diff, 2),
            "shares": 0.0,
            "current_price": 1.0,
            "target_weight_pct": round(target_cash_pct * 100.0, 2),
            "current_weight_pct": round((current_cash / total_value) * 100.0 if total_value > 0 else 0.0, 2),
            "target_value_usd": round(target_cash_value, 2),
            "current_value_usd": round(current_cash, 2)
        })

        return {
            "ok": True,
            "total_value": round(total_value, 2),
            "current_cash": round(current_cash, 2),
            "target_cash": round(target_cash_value, 2),
            "rebalance_actions": actions,
            "as_of": listing.get("as_of", "?")
        }
    except Exception as e:
        return {"ok": False, "error": f"Rebalancer execution failed: {str(e)}"}


def run_compounder_screener() -> dict:
    """
    Runs the programmatic compounder screener out-of-process, filtering mid-cap tech
    and semiconductor giants showing historic financial inflections.
    """
    import subprocess
    import sys
    import json
    import os
    _no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    base_dir = os.path.dirname(os.path.abspath(__file__))
    script_path = os.path.join(base_dir, "scripts", "compounder_screener.py")
    try:
        res = subprocess.run([sys.executable, script_path], capture_output=True, text=True,
                             check=True, creationflags=_no_win)
        return json.loads(res.stdout)
    except Exception as e:
        return {"status": "FAILED", "error": str(e)}


def analyze_growth_catalysts(ticker: str) -> dict:
    """
    Performs a deep-dive moat and capital compounding audit on a single stock,
    evaluating sequential gross margins, operating leverage, CapEx trends, and ROCE.
    Automatically scores the company on a 100-point 5-Dimension Sovereign Moat Scorecard
    modeled on Buffett, Sleep, Thiel, and Ackman frameworks.
    """
    try:
        import sys
        import os
        base_dir = os.path.dirname(os.path.abspath(__file__))
        sys.path.append(base_dir)
        from scripts.compounder_screener import analyze_ticker_inflection, load_env
        env = load_env()
        fmp_key = env.get("FMP_API_KEY") or "dummy"
        res = analyze_ticker_inflection(ticker, fmp_key)
        if not res:
            return {"ok": False, "error": f"Failed to analyze ticker: {ticker}"}
            
        # 1. Buffett Moat & Pricing Power (Max 25 pts)
        gm = res.get("gross_margin_pct", 0.0)
        gm_exp = res.get("gross_margin_expansion_pp", 0.0)
        
        pts_gm_level = 15 if gm >= 60.0 else (12 if gm >= 45.0 else (8 if gm >= 30.0 else 5))
        pts_gm_exp = 10 if gm_exp > 2.0 else (7 if gm_exp > 0.0 else 3)
        buffett_score = pts_gm_level + pts_gm_exp
        
        # 2. Nick Sleep Scale Economies Shared (Max 25 pts)
        capex = res.get("capex_to_revenue_pct", 0.0)
        rev_growth = res.get("revenue_growth_pct", 0.0)
        
        pts_capex = 15 if capex >= 10.0 else (12 if capex >= 5.0 else (8 if capex >= 2.0 else 4))
        pts_growth = 10 if rev_growth >= 15.0 else (7 if rev_growth >= 5.0 else 3)
        sleep_score = pts_capex + pts_growth
        
        # 3. Peter Thiel Monopoly Dominance (Max 25 pts)
        op_lev = res.get("operating_leverage", 0.0)
        
        pts_op_lev = 15 if op_lev >= 2.5 else (12 if op_lev >= 1.5 else (8 if op_lev >= 0.0 else 4))
        pts_thiel_gm = 10 if gm >= 65.0 else (8 if gm >= 50.0 else 4)
        thiel_score = pts_op_lev + pts_thiel_gm
        
        # 4. Bill Ackman Capital Efficiency (Max 25 pts)
        roce = res.get("roce_pct", 0.0)
        
        pts_roce = 15 if roce >= 30.0 else (12 if roce >= 20.0 else (8 if roce >= 10.0 else 4))
        pts_efficiency = 10 if (roce > 15.0 and capex <= 15.0) else 5
        ackman_score = pts_roce + pts_efficiency
        
        # Calculate Total Score
        total_score = buffett_score + sleep_score + thiel_score + ackman_score
        
        # Classify Sovereign Tier
        if total_score >= 85:
            tier = "👑 Sovereign Tier-1 Compounder"
            verdict = "Elite monopoly power, extreme pricing power, and high return on capital. High-conviction hold."
        elif total_score >= 70:
            tier = "📈 Tier-2 Scale Flywheel"
            verdict = "Robust scaling dynamics with strong moats. Expanding competitive advantage."
        elif total_score >= 50:
            tier = "⚪ Tier-3 Defensive Holding"
            verdict = "Steady compounder with defensive qualities. Average competitive friction."
        else:
            tier = "⚠️ Sub-Threshold / Data-Deficient"
            verdict = "Weak pricing power or return structure. Monitor closely for structural headwinds."
            
        scorecard = {
            "moat_score": total_score,
            "tier": tier,
            "verdict": verdict,
            "dimensions": {
                "buffett_pricing_power": f"{buffett_score}/25",
                "sleep_scale_economies": f"{sleep_score}/25",
                "thiel_monopoly_dominance": f"{thiel_score}/25",
                "ackman_capital_efficiency": f"{ackman_score}/25"
            }
        }
        res["scorecard"] = scorecard
        
        return {"ok": True, "analysis": res}
    except Exception as e:
        return {"ok": False, "error": str(e)}



def _log_tool_call(name, args, result):
    """Append every tool call to tool_log.json for replay/debugging."""
    log = _load(TOOLLOG_F, [])
    log.append({
        "ts": _now_pt().isoformat(),
        "tool": name,
        "args": str(args)[:500],
        "result_preview": str(result)[:300],
    })
    log = log[-500:]  # keep last 500 calls
    _save(TOOLLOG_F, log)

# ════════════════════════════════════════════════════════════════
# REGISTRY — name → callable, name → schema
# ════════════════════════════════════════════════════════════════

TOOL_IMPLS = {
    # Data
    "get_today_macros": get_today_macros,
    "get_today_meals": get_today_meals,
    "get_today_workouts": get_today_workouts,
    "get_remaining_macros": get_remaining_macros,
    "get_week_summary": get_week_summary,
    "log_meal": log_meal,
    "log_workout": log_workout,
    "log_weight": log_weight,
    "log_bodyfat": log_bodyfat,
    "get_recent_messages": get_recent_messages,
    "get_profile": get_profile,
    # Memory
    "get_memory": get_memory,
    "add_memory": add_memory,
    "confirm_memory": confirm_memory,
    "get_narrative": get_narrative,
    "get_theory": get_theory,
    "get_state": get_state,
    "update_state": update_state,
    # Computation
    "compute": compute,
    "bmr_calc": bmr_calc,
    "tdee_calc": tdee_calc,
    "macro_split": macro_split,
    # Planning
    "schedule_followup": schedule_followup,
    "create_todo": create_todo,
    "get_todos": get_todos,
    "complete_todo": complete_todo,
    # Outcome tracking
    "make_prescription": make_prescription,
    "check_prescription": check_prescription,
    "get_prescription_history": get_prescription_history,
    # Portfolio Compounding
    "simulate_portfolio_rebalance": simulate_portfolio_rebalance,
    "run_compounder_screener": run_compounder_screener,
    "analyze_growth_catalysts": analyze_growth_catalysts,
    # calculate_optimal_allocation RETIRED 2026-07-02 — it returned a hardcoded rotation
    # dressed as a live audit (fabricated money advice); removed from the tool surface. The
    # honest replacement is a live per-name grade audit (commands._sovereign_live_audit) +
    # operator-specified simulate_portfolio_rebalance.
}

# Gemini 3 function declarations — what the model sees.
TOOL_SCHEMAS = [
    {"name": "get_today_macros", "description": "Get today's logged macros (calories, protein, carbs, fat). USE THIS when you need to know what the user has eaten today. Never guess macro state — always call this.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_today_meals", "description": "Get the actual meals logged today as a list. Use when you need meal-by-meal detail, not just totals.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_today_workouts", "description": "Get today's logged workouts.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_remaining_macros", "description": "Macro gap to daily target. Returns eaten, target, and remaining for each macro.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_week_summary", "description": "Last 7 days: meal counts, workout counts, daily averages, body data.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "log_meal", "description": "Log a meal the user actually ate. Persists to disk. Returns updated daily totals.",
     "parameters": {"type": "object", "properties": {
         "description": {"type": "string"}, "calories": {"type": "integer"},
         "protein": {"type": "integer"}, "carbs": {"type": "integer"}, "fat": {"type": "integer"},
         "source": {"type": "string", "description": "chat|photo|natural — how it was reported"}
     }, "required": ["description", "calories", "protein", "carbs", "fat"]}},
    {"name": "log_workout", "description": "Log a workout.",
     "parameters": {"type": "object", "properties": {
         "description": {"type": "string"},
         "type": {"type": "string", "description": "Push|Pull|Legs|Cardio|General"},
         "exercises": {"type": "array", "items": {"type": "string"}},
         "notes": {"type": "string"}
     }, "required": ["description"]}},
    {"name": "log_weight", "description": "Log a weight entry in pounds.",
     "parameters": {"type": "object", "properties": {"lbs": {"type": "number"}}, "required": ["lbs"]}},
    {"name": "log_bodyfat", "description": "Log a body fat percentage entry.",
     "parameters": {"type": "object", "properties": {"percent": {"type": "number"}}, "required": ["percent"]}},
    {"name": "get_recent_messages", "description": "Last N conversation turns (default 10). For when you need to recall what was just said.",
     "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": []}},
    {"name": "get_profile", "description": "Full user profile: name, age, height, weight, goals, marital status, etc.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_memory", "description": "Get top-N memory entries from a category, sorted by importance.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string", "description": "One of: " + ", ".join(MEM_KEYS)},
         "n": {"type": "integer", "description": "How many entries (default 5)"}
     }, "required": ["category"]}},
    {"name": "add_memory", "description": "Add a memory entry. Will reconcile against near-duplicates automatically. CRITICAL: set `origin` correctly. Use 'user_confirmed' ONLY when Alex has stated the fact directly in his own words (pass source_quote with the literal quote). Use 'bot_asserted' for any interpretation, observation, or pattern the bot is inferring. Default is 'bot_asserted'. The bot may NOT later read its own bot_asserted entries as canonical truth — that's how memory rot starts.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "text": {"type": "string"},
         "importance": {"type": "integer", "description": "1=passing, 5=identity-level"},
         "tags": {"type": "array", "items": {"type": "string"}},
         "origin": {"type": "string", "description": "'user_confirmed' | 'bot_asserted' (default). user_confirmed = Alex stated this directly. bot_asserted = bot's interpretation."},
         "source_quote": {"type": "string", "description": "If origin=user_confirmed, the literal Alex quote that confirms it."}
     }, "required": ["category", "text", "importance"]}},
    {"name": "confirm_memory", "description": "Promote an existing bot_asserted memory entry to user_confirmed when Alex has explicitly confirmed the pattern. Use the literal Alex quote as source_quote.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "text_match": {"type": "string", "description": "fuzzy text match against existing entry"},
         "source_quote": {"type": "string", "description": "the literal Alex quote that confirms it"}
     }, "required": ["category", "text_match", "source_quote"]}},
    {"name": "get_narrative", "description": "The current 'where he is right now' narrative summary.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_theory", "description": "Working theory of the user (telos, leverage, shadow, compounding move).",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "get_state", "description": "Current entity state (focus, stress, trajectory, threads).",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "update_state", "description": "Update one field of entity_state.",
     "parameters": {"type": "object", "properties": {
         "field": {"type": "string"}, "value": {}
     }, "required": ["field", "value"]}},
    {"name": "compute", "description": "Safe arithmetic. Use for ALL math instead of guessing. Example: compute('2500 - 1550') returns 950.",
     "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}, "required": ["expression"]}},
    {"name": "bmr_calc", "description": "Mifflin-St Jeor BMR in kcal/day.",
     "parameters": {"type": "object", "properties": {
         "weight_lbs": {"type": "number"}, "height_in": {"type": "number"},
         "age": {"type": "integer"}, "sex": {"type": "string"}
     }, "required": ["weight_lbs", "height_in", "age"]}},
    {"name": "tdee_calc", "description": "Total daily energy expenditure given BMR and activity factor.",
     "parameters": {"type": "object", "properties": {
         "bmr_kcal": {"type": "number"}, "activity_factor": {"type": "number"}
     }, "required": ["bmr_kcal"]}},
    {"name": "macro_split", "description": "Given calorie target + protein + fat in grams, returns implied carbs and percentages.",
     "parameters": {"type": "object", "properties": {
         "calories": {"type": "integer"}, "protein_g": {"type": "integer"}, "fat_g": {"type": "integer"}
     }, "required": ["calories", "protein_g", "fat_g"]}},
    {"name": "schedule_followup", "description": "Schedule the bot to follow up with the user at a specific time.",
     "parameters": {"type": "object", "properties": {
         "when_iso": {"type": "string", "description": "ISO 8601 datetime"},
         "topic": {"type": "string"}, "context": {"type": "string"}
     }, "required": ["when_iso", "topic"]}},
    {"name": "create_todo", "description": "Add a todo to the bot's persistent task queue.",
     "parameters": {"type": "object", "properties": {
         "task": {"type": "string"}, "deadline_iso": {"type": "string"}
     }, "required": ["task"]}},
    {"name": "get_todos", "description": "Get bot's pending todos.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "complete_todo", "description": "Mark a todo as done with optional outcome note.",
     "parameters": {"type": "object", "properties": {
         "todo_id": {"type": "string"}, "outcome": {"type": "string"}
     }, "required": ["todo_id"]}},
    {"name": "make_prescription", "description": "Make an explicit, trackable prescription. Use when giving a recommendation you want to verify worked. Outcome will be checked later.",
     "parameters": {"type": "object", "properties": {
         "target_outcome": {"type": "string", "description": "what you're trying to achieve"},
         "action": {"type": "string", "description": "what the user should do"},
         "deadline_iso": {"type": "string", "description": "when to check in"}
     }, "required": ["target_outcome", "action"]}},
    {"name": "check_prescription", "description": "Mark a prescription as checked with the result.",
     "parameters": {"type": "object", "properties": {
         "pid": {"type": "string"}, "did_it_work": {"type": "boolean"}, "evidence": {"type": "string"}
     }, "required": ["pid", "did_it_work"]}},
    {"name": "get_prescription_history", "description": "What worked, what didn't — for THIS user. Personal evidence library.",
     "parameters": {"type": "object", "properties": {
         "target_outcome_filter": {"type": "string"}, "limit": {"type": "integer"}
     }, "required": []}},
    {"name": "simulate_portfolio_rebalance", "description": "Simulates a portfolio rebalance to achieve concentrated wealth across high-moat compounder assets (NVDA, AMZN, TSM, AVGO, GOOGL) and cash. Calculates BUY/SELL amounts and share differences to hit target percentages. Target weights can be fractions (0.0 to 1.0) or percentages (0.0 to 100.0).",
     "parameters": {"type": "object", "properties": {
         "target_weights": {"type": "object", "description": "Dict mapping tickers to desired weight allocations, e.g. {'NVDA': 0.25, 'AMZN': 0.20}"}
     }, "required": ["target_weights"]}},
    {"name": "run_compounder_screener", "description": "Programmatically screens technology, hardware, and semiconductor companies to identify mid-cap companies inflecting on gross margins and high operating leverage.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "analyze_growth_catalysts", "description": "Performs a granular financial moat and capital compounding audit on a single stock ticker, assessing operating leverage, sequential gross margin expansion, CapEx ratios, and Return on Capital Employed (ROCE).",
     "parameters": {"type": "object", "properties": {
         "ticker": {"type": "string", "description": "The stock ticker to audit, e.g. 'SKYT' or 'ACMR'"}
     }, "required": ["ticker"]}},
]

# ════════════════════════════════════════════════════════════════
# DISPATCHER — execute a tool by name with logging
# ════════════════════════════════════════════════════════════════

import time as _time

# Retry / fallback configuration — tools registered here get automatic
# resilience around transient failures. Add to either dict to wire it.
_TRANSIENT_PATTERNS = ("timeout", "timed out", "503", "502", "504", "temporarily",
                       "rate limit", "too many", "connection", "ECONNRESET",
                       "EAI_AGAIN", "connection reset", "network unreachable")

# When a tool returns a persistent failure, swap to its fallback.
_FALLBACKS = {
    # Browser/page tools fall back to URL-context read for read-only intent
    "browser_navigate":   {"fallback": "url_read", "remap_args": lambda a: {"url": a.get("url")}},
    "browser_extract":    None,  # no clean fallback
    # Web search falls back to direct URL read of google
    "web_search_grounded":{"fallback": "url_read",
                            "remap_args": lambda a: {"url": "https://www.google.com/search?q=" + (a.get("query","") or ""),
                                                     "question": a.get("query")}},
    # Vision tools — if find_on_screen fails, fall back to analyze_screenshot
    "find_on_screen":     {"fallback": "analyze_screenshot",
                            "remap_args": lambda a: {"prompt": f"Where is {a.get('query','')} on screen? Describe location."}},
}

_FAILURES_LOG = os.path.join(DATA_DIR, "tool_failures.jsonl")

def _log_failure(name: str, args: dict, error_str: str, recovered_via: str = None):
    """Persist failure for the reflection loop."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry = {
            "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
            "tool": name,
            "args": {k: (str(v)[:200] if not isinstance(v,(int,float,bool)) else v) for k, v in (args or {}).items()},
            "error": error_str[:300],
            "recovered_via": recovered_via,
        }
        with open(_FAILURES_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _looks_transient(err_str: str) -> bool:
    if not err_str: return False
    s = err_str.lower()
    return any(p in s for p in _TRANSIENT_PATTERNS)


# ════════════════════════════════════════════════════════════════
# TOOL SANITY CHECK REGISTRY (Step 6 — 2026-05-24)
# Catches "ok but structurally wrong" results before they reach
# the agent — prevents synthesizing responses over bad data.
# ════════════════════════════════════════════════════════════════

_ANOMALIES_LOG = os.path.join(DATA_DIR, "tool_anomalies.jsonl")

def _log_anomaly(tool_name: str, args: dict, result, severity: str, reason: str):
    """Append anomaly event to tool_anomalies.jsonl."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry = {
            "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
            "tool": tool_name,
            "severity": severity,
            "reason": reason,
            "result_preview": str(result)[:300],
        }
        with open(_ANOMALIES_LOG, "a", encoding="utf-8") as _af:
            _af.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


# Each entry: list of (condition_fn, reason_str, severity_str).
# severity: "halt" | "warn" | "ignore"
# halt  = return _sanity_halt sentinel; agent_chat must NOT synthesize a response.
# warn  = attach _sanity_warning to result; agent continues but flags suspicion.
# ignore / empty list = no check (e.g. supa_get where empty IS valid).
TOOL_SANITY_RULES = {
    # ── Portfolio tools ──────────────────────────────────────────
    "get_portfolio": [
        # 2026-05-24 exact incident, general form: the portfolio claims
        # positions exist (position_count > 0) yet known_market_value is 0.
        # That invariant violation is corrupt data regardless of per-position
        # shape — it also catches the case where every position got zeroed to
        # shares=0 (which the shares>0 rule below deliberately ignores as
        # "legitimately empty"). A truly empty portfolio has position_count==0
        # and is left alone (see test_get_portfolio_legitimate_empty).
        (
            lambda r: (
                isinstance(r, dict)
                and (r.get("position_count")
                     or len(r.get("positions") or [])) > 0
                and r.get("known_market_value") == 0
            ),
            "position_count > 0 but known_market_value == 0 -- API returned a "
            "zeroed portfolio (the 2026-05-24 all-zeros incident)",
            "halt",
        ),
        # 2026-05-24 exact incident: positions present, shares > 0, but
        # market_value is EXPLICITLY 0 (not null) — API returned zeroed data.
        # null means "not yet fetched" (stale file); 0 means "fetched but wrong".
        (
            lambda r: (
                isinstance(r, dict)
                and len(r.get("positions") or []) > 0
                and any(
                    (p.get("shares") or 0) > 0
                    for p in (r.get("positions") or [])
                )
                and all(
                    p.get("market_value") == 0  # explicit zero, not None
                    for p in (r.get("positions") or [])
                    if (p.get("shares") or 0) > 0
                )
            ),
            "position_count > 0 but market_value is 0 (not null) -- API returned zeroed data",
            "halt",
        ),
        # All market_value fields are None — file is stale, prices never fetched.
        # Warn only (data is usable for ticker/shares lookups; dollar values stale).
        (
            lambda r: (
                isinstance(r, dict)
                and len(r.get("positions") or []) > 0
                and r.get("market_values_stale") is True
            ),
            "all position market_values are None -- portfolio.json prices not yet updated",
            "warn",
        ),
    ],
    "get_portfolio_health": [
        (
            lambda r: isinstance(r, dict) and r.get("ok") is False,
            "get_portfolio_health returned ok=False -- underlying portfolio incomplete",
            "halt",
        ),
    ],
    "get_portfolio_live_prices": [
        (
            lambda r: (
                isinstance(r, dict)
                and r.get("ok") is True
                and isinstance(r.get("prices"), dict)
                and len(r.get("prices", {})) == 0
            ),
            "live prices returned empty dict -- no positions loaded from portfolio file",
            "warn",
        ),
    ],
    # ── Finance tools (_error key bypasses dispatcher success check) ──
    "finviz_quote": [
        (
            lambda r: isinstance(r, dict) and "_error" in r,
            "finviz_quote returned _error key -- Finviz fetch failed silently",
            "warn",
        ),
        (
            lambda r: (
                isinstance(r, dict)
                and str(r.get("Price", "ok")).strip() in ("-", "", "0")
            ),
            "finviz_quote Price is '-' or empty -- no live quote from Finviz",
            "warn",
        ),
        (
            # Quote cache (iron_mind_quote_cache_31) returns the disk-cached quote
            # with stale=True on a Finviz 429/error. price_monitor honors this; the
            # chat path did not -- a stale (possibly days-old) Price could be quoted
            # as live. Flag it so the model caveats / re-pulls instead.
            lambda r: isinstance(r, dict) and r.get("stale") is True,
            "finviz_quote is STALE (disk-cached fallback, Finviz rate-limited) -- "
            "Price/metrics may be days old; do NOT present as live, say so or re-pull",
            "warn",
        ),
    ],
    "reconcile_price": [
        (
            lambda r: isinstance(r, dict) and r.get("verdict") == "NO_DATA",
            "reconcile_price: no source (Finviz, broker, or FMP) returned data -- cannot verify price",
            "halt",
        ),
    ],
    "fmp_capital_allocation": [
        (
            lambda r: isinstance(r, dict) and "_error" in r,
            "fmp_capital_allocation returned _error -- FMP API fetch failed",
            "warn",
        ),
    ],
    "fmp_key_metrics_ttm": [
        (
            lambda r: isinstance(r, dict) and "_error" in r,
            "fmp_key_metrics_ttm returned _error -- key metrics fetch failed",
            "warn",
        ),
    ],
    "fmp_historical_prices": [
        (
            lambda r: isinstance(r, dict) and "_error" in r,
            "fmp_historical_prices returned _error -- historical data fetch failed",
            "warn",
        ),
        (
            lambda r: (
                isinstance(r, dict)
                and isinstance(r.get("bars"), list)
                and len(r.get("bars", [])) == 0
            ),
            "fmp_historical_prices returned empty bars list -- no price history",
            "warn",
        ),
    ],
    # ── supa_get: empty IS valid (clean AR, no overdue invoices, etc.) ──
    # Registered as ignore so the audit trail shows it was considered.
    "supa_get": [],
    # ── Memory tools ─────────────────────────────────────────────
    "get_memory": [
        (
            lambda r: (
                isinstance(r, list)
                and len(r) > 0
                and isinstance(r[0], dict)
                and "error" in r[0]
            ),
            "get_memory returned error entry -- invalid category or memory file corrupt",
            "warn",
        ),
    ],
}


def _sanity_check_result(tool_name: str, result) -> tuple:
    """Evaluate registered sanity rules against a tool result.

    Returns (ok: bool, severity: str, reason: str).
    ok=True means result passed all checks (or no rules registered).
    severity is the severity of the FIRST failing check ("halt", "warn", "ignore").
    """
    checks = TOOL_SANITY_RULES.get(tool_name)
    if not checks:
        return (True, "ignore", "no rules registered")
    for (condition_fn, reason, severity) in checks:
        try:
            if condition_fn(result):
                return (False, severity, reason)
        except Exception:
            pass  # malformed result -- don't crash the dispatcher
    return (True, "ignore", "all checks passed")



def _execute_one(impl, args: dict) -> dict:
    """Single attempt. Returns the result dict (may indicate failure)."""
    try:
        result = impl(**(args or {}))
        if not isinstance(result, (dict, list, str, int, float, bool, type(None))):
            result = {"value": str(result)}
        return result
    except TypeError as e:
        return {"error": f"bad arguments: {e}", "_unrecoverable": True}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def dispatch(name: str, args: dict) -> dict:
    """Execute a tool with retry on transient errors and fallback on persistent ones.
    Logs every call. Returns {result} or {error}."""
    impl = TOOL_IMPLS.get(name)
    if not impl:
        result = {"error": f"unknown tool: {name}"}
        _log_tool_call(name, args, result)
        return result

    # Attempt with up to 3 tries, exponential backoff, only on transient errors
    last_err = ""
    for attempt in range(3):
        if attempt > 0:
            _time.sleep(min(2 ** attempt, 8))
        result = _execute_one(impl, args)
        # Bad arguments: don't retry, don't fall back
        if isinstance(result, dict) and result.pop("_unrecoverable", False):
            _log_tool_call(name, args, result)
            return result
        # Success?
        if not (isinstance(result, dict) and (result.get("error") or result.get("ok") is False)):
            _ok_s, _sev_s, _rsn_s = _sanity_check_result(name, result)
            if not _ok_s:
                _log_anomaly(name, args, result, _sev_s, _rsn_s)
                if _sev_s == "halt":
                    _hr = {
                        "_sanity_halt": True,
                        "_sanity_tool": name,
                        "_sanity_reason": _rsn_s,
                        "_original_result": str(result)[:500],
                    }
                    _log_tool_call(name, args, _hr)
                    return _hr
                elif _sev_s == "warn" and isinstance(result, dict):
                    result["_sanity_warning"] = _rsn_s
            _log_tool_call(name, args, result)
            return result
        # Detect transient
        err_str = result.get("error") if isinstance(result, dict) else str(result)
        last_err = err_str or ""
        if not _looks_transient(last_err):
            break  # persistent; try fallback below

    # If we got here, primary tool failed. Try fallback.
    fb = _FALLBACKS.get(name)
    if fb:
        fb_name = fb["fallback"]
        fb_args = fb["remap_args"](args or {}) if fb.get("remap_args") else dict(args or {})
        fb_impl = TOOL_IMPLS.get(fb_name)
        if fb_impl:
            fb_result = _execute_one(fb_impl, fb_args)
            if not (isinstance(fb_result, dict) and fb_result.get("error")):
                _log_failure(name, args, last_err, recovered_via=fb_name)
                if isinstance(fb_result, dict):
                    fb_result["_recovered_via"] = fb_name
                _ok_fb, _sev_fb, _rsn_fb = _sanity_check_result(fb_name, fb_result)
                if not _ok_fb:
                    _log_anomaly(fb_name, fb_args, fb_result, _sev_fb, _rsn_fb)
                    if _sev_fb == "halt" and isinstance(fb_result, dict):
                        fb_result["_sanity_halt"] = True
                        fb_result["_sanity_tool"] = fb_name
                        fb_result["_sanity_reason"] = _rsn_fb
                    elif _sev_fb == "warn" and isinstance(fb_result, dict):
                        fb_result["_sanity_warning"] = _rsn_fb
                _log_tool_call(name, args, fb_result)
                return fb_result

    # Final result was a failure — log it
    _log_failure(name, args, last_err, recovered_via=None)
    if not isinstance(result, dict):
        result = {"error": str(result)}
    _log_tool_call(name, args, result)
    return result

def dispatch_parallel(calls: list) -> list:
    """Execute multiple tool calls. Currently sequential — true parallelism via threads
    is overkill for these I/O-light operations. Returns list of {name, args, result}."""
    out = []
    for c in calls:
        name = c.get("name") or c.get("function", {}).get("name")
        args = c.get("args") or c.get("function", {}).get("args") or {}
        if isinstance(args, str):
            try: args = json.loads(args)
            except: args = {}
        out.append({"name": name, "args": args, "result": dispatch(name, args)})
    return out


# ════════════════════════════════════════════════════════════════
# PHASE 2 — Research / grounding tool integration
# ════════════════════════════════════════════════════════════════

try:
    from iron_mind_research import RESEARCH_IMPLS, RESEARCH_SCHEMAS
    TOOL_IMPLS.update(RESEARCH_IMPLS)
    TOOL_SCHEMAS.extend(RESEARCH_SCHEMAS)
except Exception as _e:
    # Research module is optional — graceful fallback if missing
    print(f"[TOOLS] research module not loaded: {_e}", flush=True)

# ════════════════════════════════════════════════════════════════
# PHASE 1 PC TOOLS — file system, shell, screenshot, click/type/key
# ════════════════════════════════════════════════════════════════

try:
    from iron_mind_pc import PC_TOOL_IMPLS, PC_TOOL_SCHEMAS
    TOOL_IMPLS.update(PC_TOOL_IMPLS)
    TOOL_SCHEMAS.extend(PC_TOOL_SCHEMAS)
    print(f"[TOOLS] PC tools loaded: {len(PC_TOOL_IMPLS)} tools", flush=True)
except Exception as _e:
    print(f"[TOOLS] PC tools NOT loaded: {_e}", flush=True)

if __name__ == "__main__":
    # Quick smoke test
    print("Tools registered:", len(TOOL_IMPLS))
    print("Schemas:", len(TOOL_SCHEMAS))
    print("Today's macros:", get_today_macros())
    print("BMR:", bmr_calc(156, 65, 33, "male"))
    print("TDEE @ 1.55:", tdee_calc(1580, 1.55))
    print("Compute 2500-1550:", compute("2500 - 1550"))
