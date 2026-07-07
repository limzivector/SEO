"""
Iron Mind v8.0 — Inferred User Preferences

Persistent record of how {name} actually likes things, learned over time
by the reflection subagent and (occasionally) updated directly when the
user says something like "stop using bullet points."

Categories:
  tone:        warmth, terseness, formality
  format:      list_vs_prose, length_default, emoji_use, markdown_use
  vocabulary:  preferred_terms, avoided_terms (paired terms with reasons)
  topics:      warm (engages deeply) vs cold (changes subject)
  time:        common_active_hours, do_not_disturb_hours
  callsigns:   nicknames the user uses for things (e.g. "the crew" = "Vector dispatch team")

Each preference entry has:
  value:        the preference itself
  confidence:   0.0–1.0 (how sure we are)
  origin:       "user_stated" | "inferred"
  last_updated: ISO timestamp
  evidence:     short list of supporting moments (quotes / dates)

The reflection subagent can auto-update LOW-RISK entries (tone, format,
vocabulary additions, callsign updates). Anything that contradicts a
user_stated entry, OR changes hard rules, must be surfaced for approval.

The system_prompt builder injects a compact "PREFERENCES" section so the
agent reads them on every turn.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PREFS_FILE = os.path.join(DATA_DIR, "preferences.json")

_lock = threading.Lock()
_LOG = print

# Categories considered LOW-RISK and auto-applicable by reflection.
_LOW_RISK_CATEGORIES = {"tone", "format", "vocabulary", "callsigns"}


def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# LOAD / SAVE
# ════════════════════════════════════════════════════════════════

def _default() -> dict:
    return {
        "tone": {
            "warmth": {"value": "warm but direct", "confidence": 0.5,
                       "origin": "inferred", "last_updated": _iso_now(), "evidence": []},
            "terseness": {"value": "concise; no hedging", "confidence": 0.5,
                          "origin": "inferred", "last_updated": _iso_now(), "evidence": []},
        },
        "format": {
            "emoji_use": {"value": "never unless user does", "confidence": 0.9,
                          "origin": "user_stated", "last_updated": _iso_now(),
                          "evidence": ["original system prompt rule"]},
            "list_vs_prose": {"value": "prose by default; lists when explicitly multi-item",
                              "confidence": 0.7, "origin": "inferred",
                              "last_updated": _iso_now(), "evidence": []},
        },
        "vocabulary": {
            "preferred_terms": {"value": [], "confidence": 0.5,
                                "origin": "inferred", "last_updated": _iso_now(), "evidence": []},
            "avoided_terms": {"value": ["genuinely", "honestly", "straightforward"],
                              "confidence": 0.9, "origin": "user_stated",
                              "last_updated": _iso_now(),
                              "evidence": ["original system prompt rule"]},
        },
        "topics": {},
        "time": {},
        "callsigns": {},
    }


def _load() -> dict:
    if not os.path.exists(PREFS_FILE):
        d = _default()
        _save(d)
        return d
    try:
        with open(PREFS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict): return _default()
        return d
    except Exception as e:
        _LOG(f"[PREFS] load failed, using default: {e}")
        return _default()


def _save(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        tmp = PREFS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
            f.flush()
            try: os.fsync(f.fileno())
            except Exception: pass
        os.replace(tmp, PREFS_FILE)


def _iso_now():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")

# ════════════════════════════════════════════════════════════════
# QUERY
# ════════════════════════════════════════════════════════════════

def get_preferences(category: str = None) -> dict:
    """Return all preferences, or just one category."""
    d = _load()
    if category:
        return {"ok": True, "category": category, "values": d.get(category, {})}
    return {"ok": True, "preferences": d}


def get_preference(category: str, key: str) -> dict:
    """Return a single preference entry."""
    d = _load()
    cat = d.get(category, {})
    if key not in cat:
        return {"ok": False, "error": f"no preference at {category}.{key}"}
    return {"ok": True, "category": category, "key": key, "entry": cat[key]}

# ════════════════════════════════════════════════════════════════
# UPDATE — with auto/surface routing
# ════════════════════════════════════════════════════════════════

def update_preference(category: str, key: str, value, origin: str = "user_stated",
                      confidence: float = 0.6, evidence: list = None,
                      force: bool = False, source_quote: str = "") -> dict:
    """Update a preference entry. Returns:
      {ok: True, applied: True}                               — auto-applied (low-risk)
      {ok: True, applied: False, needs_approval: True, ...}   — must be surfaced
      {ok: False, error: ...}

    AUTO-APPLY rules:
      - If force=True, always apply (used when user explicitly stated it).
      - If category is in LOW_RISK_CATEGORIES AND no existing user_stated entry
        is being contradicted, auto-apply.
      - Otherwise return needs_approval=True with a diff for the caller to surface.

    VALID ORIGINS (Step 12.5):
      "user_stated"    — Alex said it directly in conversation
      "inferred"       — bot inferred from indirect signals (LOW trust)
      "graded_outcome" — derived from actual graded decision/calibration outcome
    LESSONS GATE: category="lessons" + origin="inferred" is REJECTED.
      Lessons must be grounded in real outcomes (graded_outcome) or operator
      statements (user_stated). Inferred patterns cannot become doctrine rules.
    """
    _VALID_ORIGINS = ("user_stated", "inferred", "graded_outcome")
    if origin not in _VALID_ORIGINS:
        return {"ok": False, "error": f"origin must be one of {_VALID_ORIGINS}"}
    # Step 12.5 lessons gate: inferred origin is not allowed for lessons category
    if category == "lessons" and origin == "inferred":
        return {"ok": False,
                "error": "lessons category requires graded_outcome or user_stated origin — "
                         "inferred patterns cannot be promoted to doctrine rules"}
    d = _load()
    d.setdefault(category, {})
    existing = d[category].get(key)
    new_entry = {
        "value": value,
        "confidence": float(confidence),
        "origin": origin,
        "last_updated": _iso_now(),
        "evidence": evidence or [],
    }
    # Determine whether to auto-apply
    auto = False
    if force:
        auto = True
    elif origin == "user_stated":
        auto = True  # the user just said it
    elif category in _LOW_RISK_CATEGORIES:
        # Don't overwrite user_stated entries with inferred ones
        if existing and existing.get("origin") == "user_stated":
            auto = False
        else:
            auto = True

    if not auto:
        return {
            "ok": True,
            "applied": False,
            "needs_approval": True,
            "category": category, "key": key,
            "proposed": new_entry,
            "existing": existing,
            "summary": f"prefers {category}.{key} = {value!r} (confidence {confidence:.2f})",
        }
    d[category][key] = new_entry
    _save(d)
    return {"ok": True, "applied": True,
            "summary": f"updated {category}.{key} = {value!r}"}


def remove_preference(category: str, key: str) -> dict:
    d = _load()
    if category in d and key in d[category]:
        del d[category][key]
        _save(d)
        return {"ok": True, "summary": f"removed {category}.{key}"}
    return {"ok": False, "error": f"no preference at {category}.{key}"}

# ════════════════════════════════════════════════════════════════
# SYSTEM-PROMPT INJECTION
# ════════════════════════════════════════════════════════════════

def render_for_prompt(max_chars: int = 1500) -> str:
    """Compact rendering for the system prompt build. Skips low-confidence entries."""
    d = _load()
    lines = []
    for cat, entries in d.items():
        if not entries: continue
        cat_lines = []
        for key, entry in entries.items():
            if not isinstance(entry, dict): continue
            conf = entry.get("confidence", 0)
            if conf < 0.4: continue  # too uncertain to surface
            v = entry.get("value")
            if isinstance(v, list):
                v_str = ", ".join(str(x) for x in v[:6])
            elif isinstance(v, dict):
                v_str = json.dumps(v, ensure_ascii=False)[:120]
            else:
                v_str = str(v)[:120]
            origin_mark = "★" if entry.get("origin") == "user_stated" else "·"
            cat_lines.append(f"  {origin_mark} {key}: {v_str}")
        if cat_lines:
            lines.append(f"{cat.upper()}:")
            lines.extend(cat_lines)
    if not lines:
        return ""
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[:max_chars] + " …"
    return body

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

PREF_TOOL_IMPLS = {
    "get_preferences": get_preferences,
    "get_preference": get_preference,
    "update_pref": update_preference,  # [T51]
    "remove_preference": remove_preference,
}

PREF_TOOL_SCHEMAS = [
    {"name": "get_preferences", "description": "Read inferred user preferences (tone, format, vocabulary, topics, time, callsigns). Use to remember how the user likes things.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string", "description": "Optional: tone/format/vocabulary/topics/time/callsigns."},
     }, "required": []}},

    {"name": "get_preference", "description": "Read a single preference by category+key.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "key": {"type": "string"},
     }, "required": ["category", "key"]}},

    {"name": "update_pref", "description": "Set or update a preference. Pass origin='user_stated' ONLY when the user just stated it directly. Otherwise origin='inferred' with a confidence score. Low-risk categories (tone/format/vocabulary/callsigns) auto-apply; high-risk return needs_approval=true to surface for the user's confirmation.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "key": {"type": "string"},
         "value": {"description": "Any JSON-serializable value."},
         "origin": {"type": "string", "enum": ["user_stated", "inferred"]},
         "confidence": {"type": "number", "description": "0.0–1.0, default 0.6"},
         "evidence": {"type": "array", "items": {"type": "string"}, "description": "Short supporting quotes/dates."},
         "force": {"type": "boolean", "description": "Override risk gating (use only after explicit user confirmation)."},
     }, "required": ["category", "key", "value"]}},

    {"name": "remove_preference", "description": "Delete a preference entry.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "key": {"type": "string"},
     }, "required": ["category", "key"]}},
]


if __name__ == "__main__":
    p = get_preferences()
    print("default loaded:", "preferences" in p)
    r = update_preference("vocabulary", "test_avoid", ["quux"], origin="user_stated",
                          confidence=0.9, evidence=["I said don't use 'quux'"])
    print("update:", r["applied"])
    r2 = update_preference("topics", "ironworking", "warm", origin="inferred", confidence=0.7)
    print("topics inferred:", r2.get("needs_approval"))
    print(render_for_prompt()[:400])
