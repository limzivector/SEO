"""
Iron Mind v9.0 — Specialist Framework

A "specialist" is a named, focused sub-agent for a recurring workflow. Examples:
  - dispatch_specialist:   runs the 8-step Becerra dispatch sequence
  - estimate_specialist:   composes + sends an estimate per the gold-standard rules
  - invoice_draft_specialist: drafts an invoice (Alex must approve before sending)
  - ar_audit_specialist:   pulls AR aging across all businesses

Each specialist is:
  - A short self-contained system prompt focused on ONE workflow
  - A subset of tools it's allowed to call (reduces drift)
  - An optional list of pre-flight facts to retrieve (e.g. "always fetch dealer billing map first")
  - Per-specialist success criteria (what "done" means)
  - An optional on_complete hook (chain into another specialist)
  - Per-specialist performance log → daily reflection sharpens the prompt over time

What makes Iron Mind specialists better than ServiceNow's:
  1. They're tuned to YOUR exact workflow (from your skill file), not 10,000 others.
  2. They learn — daily reflection injects specific lessons into next week's runs.
  3. They chain — dispatch → walkthrough → estimate → invoice as fluid pipeline.
  4. They run on Telegram OR cron OR event trigger — same code path, three surfaces.

Specialists are stored at data/specialists/registry.json. Their performance logs
live at data/specialists/<name>.jsonl. The reflection subagent reads these and
proposes prompt updates, which the user approves via the same approval flow as
preference updates.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
SPECIALISTS_DIR = os.path.join(DATA_DIR, "specialists")
REGISTRY_FILE = os.path.join(SPECIALISTS_DIR, "registry.json")

_lock = threading.Lock()
_LOG = print

# Injected at startup
_AGENT_FN = None        # callable(prompt) -> (text, tool_calls)
_DISPATCH_FN = None     # callable(tool_name, args) -> result
_TG_SEND = None
_GET_RECENT_PERF = None # callable(since_days) -> {ok, entries}

def configure(agent_fn=None, dispatch_fn=None, tg_send_fn=None, log_fn=None,
              get_recent_perf_fn=None):
    global _AGENT_FN, _DISPATCH_FN, _TG_SEND, _LOG, _GET_RECENT_PERF
    if agent_fn: _AGENT_FN = agent_fn
    if dispatch_fn: _DISPATCH_FN = dispatch_fn
    if tg_send_fn: _TG_SEND = tg_send_fn
    if log_fn: _LOG = log_fn
    if get_recent_perf_fn: _GET_RECENT_PERF = get_recent_perf_fn

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

def _now_iso():
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def _load_registry() -> dict:
    if not os.path.exists(REGISTRY_FILE): return {"specialists": {}}
    try:
        with open(REGISTRY_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if "specialists" not in d: d["specialists"] = {}
        return d
    except Exception as e:
        _LOG(f"[SPEC] registry load failed: {e}")
        return {"specialists": {}}


def _save_registry(d: dict):
    os.makedirs(SPECIALISTS_DIR, exist_ok=True)
    with _lock:
        tmp = REGISTRY_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
        os.replace(tmp, REGISTRY_FILE)


def register_specialist(name: str, scope: str, system_prompt: str,
                        allowed_tools: list = None, success_criteria: str = "",
                        on_complete: str = None, business: str = None,
                        prompt_addendum: str = "") -> dict:
    """Define a specialist. Idempotent — re-registering updates the existing entry
    but PRESERVES its accumulated performance history.

    business: optional ('vector' | 'bmg' | None for cross-business).
    on_complete: optional name of another specialist to invoke when this one finishes.
    prompt_addendum: text appended to system_prompt — this is what the daily
                     reflection updates with new lessons (the "learning")."""
    if not name or not system_prompt:
        return {"ok": False, "error": "name and system_prompt required"}
    d = _load_registry()
    existing = d["specialists"].get(name, {})
    entry = {
        "name": name,
        "scope": scope,
        "system_prompt": system_prompt,
        "allowed_tools": allowed_tools or [],
        "success_criteria": success_criteria,
        "on_complete": on_complete,
        "business": business,
        "prompt_addendum": prompt_addendum or existing.get("prompt_addendum", ""),
        "created": existing.get("created", _now_iso()),
        "updated": _now_iso(),
        "version": existing.get("version", 0) + 1,
        "invocations": existing.get("invocations", 0),
        "last_invocation": existing.get("last_invocation"),
    }
    d["specialists"][name] = entry
    _save_registry(d)
    return {"ok": True, "specialist": entry,
            "summary": f"registered specialist '{name}' (v{entry['version']})"}


def list_specialists(business: str = None) -> dict:
    d = _load_registry()
    items = list(d["specialists"].values())
    if business:
        items = [s for s in items if s.get("business") in (business, None)]
    items.sort(key=lambda s: s.get("invocations", 0), reverse=True)
    return {"ok": True, "count": len(items), "specialists": items}


def get_specialist(name: str) -> dict:
    d = _load_registry()
    if name not in d["specialists"]:
        return {"ok": False, "error": f"unknown specialist '{name}'"}
    return {"ok": True, "specialist": d["specialists"][name]}


def update_specialist_prompt(name: str, prompt_addendum: str,
                              version_note: str = "") -> dict:
    """Used by the reflection subagent to inject lessons learned. Each update
    bumps version + appends a note to the audit trail."""
    d = _load_registry()
    if name not in d["specialists"]:
        return {"ok": False, "error": f"unknown specialist '{name}'"}
    s = d["specialists"][name]
    s["prompt_addendum"] = prompt_addendum
    s["updated"] = _now_iso()
    s["version"] = s.get("version", 0) + 1
    s.setdefault("update_history", []).append({
        "ts": _now_iso(), "version": s["version"], "note": version_note,
        "addendum_preview": prompt_addendum[:200],
    })
    s["update_history"] = s["update_history"][-20:]  # keep last 20
    _save_registry(d)
    return {"ok": True, "version": s["version"],
            "summary": f"updated {name} prompt to v{s['version']}"}


def remove_specialist(name: str) -> dict:
    d = _load_registry()
    if name not in d["specialists"]:
        return {"ok": False, "error": f"unknown specialist '{name}'"}
    del d["specialists"][name]
    _save_registry(d)
    return {"ok": True, "summary": f"removed specialist '{name}'"}

# ════════════════════════════════════════════════════════════════
# PERFORMANCE LOG (per specialist)
# ════════════════════════════════════════════════════════════════

def _perf_path(name: str) -> str:
    return os.path.join(SPECIALISTS_DIR, f"{name}.jsonl")


def _append_perf(name: str, entry: dict):
    os.makedirs(SPECIALISTS_DIR, exist_ok=True)
    with _lock:
        with open(_perf_path(name), "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def specialist_stats(name: str = None, since_days: int = 30) -> dict:
    """Aggregate per-specialist performance over the last N days."""
    from datetime import timedelta
    cutoff = datetime.now(PACIFIC) - timedelta(days=since_days)
    d = _load_registry()
    target_names = [name] if name else list(d["specialists"].keys())
    out = []
    for n in target_names:
        path = _perf_path(n)
        if not os.path.exists(path):
            out.append({"name": n, "invocations": 0})
            continue
        invocations = 0; success = 0; total_lat = 0.0; chained = 0; errors = 0
        recent = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line: continue
                    try: e = json.loads(line)
                    except json.JSONDecodeError: continue
                    try:
                        et = datetime.fromisoformat(e.get("ts", ""))
                        if et < cutoff: continue
                    except Exception: continue
                    invocations += 1
                    if e.get("success"): success += 1
                    if e.get("chained_into"): chained += 1
                    if e.get("error"): errors += 1
                    total_lat += e.get("latency_seconds", 0) or 0
                    if len(recent) < 5: recent.append({
                        "ts": e.get("ts"), "success": e.get("success"),
                        "summary": (e.get("summary") or "")[:140],
                    })
        except Exception: pass
        avg_lat = round(total_lat / invocations, 2) if invocations else 0
        win_rate = round(100 * success / invocations, 1) if invocations else 0
        out.append({"name": n, "invocations": invocations,
                    "success": success, "win_rate_pct": win_rate,
                    "avg_latency_s": avg_lat, "chained_into": chained,
                    "errors": errors, "recent": recent})
    out.sort(key=lambda s: s["invocations"], reverse=True)
    return {"ok": True, "window_days": since_days, "specialists": out}

# ════════════════════════════════════════════════════════════════
# INVOCATION
# ════════════════════════════════════════════════════════════════

def invoke_specialist(name: str, task_input: str = "", chain_origin: str = None,
                      depth: int = 0) -> dict:
    """Run a specialist as a focused agent loop. The specialist receives ONLY
    its system prompt (+ addendum) and the task input. It does NOT see the main
    conversation. Output goes through the main critic before any user-facing
    delivery — same as a normal turn.

    Returns {ok, name, reply, latency_seconds, ...}.

    Chain protection: depth limit of 3 to prevent runaway specialist chains."""
    if depth > 3:
        return {"ok": False, "error": f"specialist chain depth limit (3) reached at '{name}'"}
    if not isinstance(task_input, str):
        task_input = json.dumps(task_input, default=str, ensure_ascii=False) if task_input else ""
    if _AGENT_FN is None:
        return {"ok": False, "error": "agent_fn not configured (boot incomplete)"}
    d = _load_registry()
    s = d["specialists"].get(name)
    if not s:
        return {"ok": False, "error": f"unknown specialist '{name}'"}

    started = time.time()
    full_prompt = (
        f"[SPECIALIST INVOCATION: {name}]\n"
        f"Scope: {s.get('scope','')}\n"
        f"Success criteria: {s.get('success_criteria','complete the workflow')}\n"
        f"Allowed tools (use these primarily): {', '.join(s.get('allowed_tools', [])) or '(any)'}\n"
        f"\n"
        f"BASE PROMPT:\n{s['system_prompt']}\n"
    )
    if s.get("prompt_addendum"):
        full_prompt += f"\nLESSONS LEARNED (from past runs):\n{s['prompt_addendum']}\n"
    full_prompt += f"\nTASK INPUT:\n{task_input}\n\nExecute. End with a short summary of what you did."

    error = ""
    try:
        # 2026-07-02: dispatch/invoice specialists now run through the SAME normal path as
        # every other specialist. They used to be special-cased into scripts/dispatch_agent
        # + scripts/invoice_agent, which imported a phantom `ops_client` from a becerra-ops
        # path that doesn't exist (get_brand_config lives nowhere in-repo) — so this branch
        # returned "Specialist failed" on EVERY call. Those dead script wrappers are deleted;
        # the specialists execute via _AGENT_FN with their registered prompt + tool allowlist,
        # like estimate/walkthrough/ar_audit. (Also removes the origin-laundering + out-of-scope
        # Stucco routing that lived only in those scripts.)
        reply, _tools = _AGENT_FN(full_prompt)
    except Exception as e:
        reply = f"Specialist failed: {e}"
        error = str(e)

    latency = round(time.time() - started, 2)
    success = bool(reply) and not error and "ERROR" not in str(reply or "").upper()[:40]

    # Per-specialist perf log
    perf_entry = {
        "ts": _now_iso(),
        "name": name,
        "task_input_preview": str(task_input or "")[:300],
        "reply_chars": len(reply or ""),
        "latency_seconds": latency,
        "success": success,
        "error": error,
        "chain_origin": chain_origin,
        "summary": str(reply or "")[:200],
    }
    _append_perf(name, perf_entry)

    # Bump invocation counter on registry
    d = _load_registry()
    if name in d["specialists"]:
        d["specialists"][name]["invocations"] = d["specialists"][name].get("invocations", 0) + 1
        d["specialists"][name]["last_invocation"] = _now_iso()
        _save_registry(d)

    result = {"ok": success, "name": name, "reply": reply,
              "latency_seconds": latency, "error": error,
              "summary": f"{name} ran in {latency}s ({'success' if success else 'fail'})"}

    # Chain into the next specialist if defined and this one succeeded
    if success and s.get("on_complete"):
        next_name = s["on_complete"]
        _LOG(f"[SPEC] chaining {name} -> {next_name}")
        chain_input = f"Previous specialist '{name}' completed. Output:\n{str(reply)[:1500]}\n\nContinue."
        chained = invoke_specialist(next_name, chain_input,
                                    chain_origin=name, depth=depth + 1)
        result["chained"] = {"name": next_name, "ok": chained.get("ok"),
                             "summary": chained.get("summary")}
        # Mark the parent log entry as chained
        perf_entry["chained_into"] = next_name

    return result

# ════════════════════════════════════════════════════════════════
# REGISTRY TOOL EXPORTS
# ════════════════════════════════════════════════════════════════

SPECIALIST_TOOL_IMPLS = {
    "register_specialist": register_specialist,
    "list_specialists": list_specialists,
    "get_specialist": get_specialist,
    "update_specialist_prompt": update_specialist_prompt,
    "remove_specialist": remove_specialist,
    "invoke_specialist": invoke_specialist,
    "specialist_stats": specialist_stats,
}

SPECIALIST_TOOL_SCHEMAS = [
    {"name": "register_specialist", "description": "Register a named specialist (focused sub-agent for a recurring workflow). Idempotent. Common specialists: dispatch_specialist, estimate_specialist, invoice_draft_specialist, walkthrough_specialist, ar_audit_specialist. Each has a focused prompt, an allowed-tools subset, and optional on_complete to chain into another specialist.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string"},
         "scope": {"type": "string", "description": "1-line description"},
         "system_prompt": {"type": "string", "description": "Focused prompt for this specialist."},
         "allowed_tools": {"type": "array", "items": {"type": "string"}, "description": "Tool names this specialist should primarily use."},
         "success_criteria": {"type": "string", "description": "What 'done' looks like."},
         "on_complete": {"type": "string", "description": "Optional name of next specialist to chain into."},
         "business": {"type": "string", "enum": ["vector", "bmg"], "description": "Optional business tag."},
         "prompt_addendum": {"type": "string", "description": "Optional learned-lessons text appended at runtime."},
     }, "required": ["name", "system_prompt"]}},

    {"name": "list_specialists", "description": "List registered specialists, sorted by invocation count.",
     "parameters": {"type": "object", "properties": {
         "business": {"type": "string", "description": "Optional filter."},
     }, "required": []}},

    {"name": "get_specialist", "description": "Get the full registry entry for a specialist by name.",
     "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},

    {"name": "update_specialist_prompt", "description": "Append a new prompt_addendum (the learning layer). Used primarily by the daily reflection to inject lessons. Bumps version + audit trail.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string"}, "prompt_addendum": {"type": "string"},
         "version_note": {"type": "string"},
     }, "required": ["name", "prompt_addendum"]}},

    {"name": "remove_specialist", "description": "Delete a specialist from the registry.",
     "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},

    {"name": "invoke_specialist", "description": "Run a registered specialist on a task. Specialist sees only its own system prompt (+ accumulated lessons) and the task_input. It does NOT see the main conversation. Use this when you recognize a workflow that has a dedicated specialist (e.g. seeing 'VTX-1234 dispatch' triggers dispatch_specialist).",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string"},
         "task_input": {"type": "string", "description": "The task description, all relevant data, anything the specialist needs."},
     }, "required": ["name"]}},

    {"name": "specialist_stats", "description": "Per-specialist performance over the last N days: invocations, win rate, avg latency, errors, recent runs.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Optional: stats for one specialist. Omit for all."},
         "since_days": {"type": "integer", "description": "Default 30."},
     }, "required": []}},
]


if __name__ == "__main__":
    print(f"Tools: {len(SPECIALIST_TOOL_IMPLS)}")
    # Quick self-test
    r = register_specialist("test_spec", "test scope",
                             "You are a test specialist.",
                             allowed_tools=["fs_list"],
                             success_criteria="finish")
    print(r["summary"])
    s = list_specialists()
    print(f"specialists registered: {s['count']}")
    remove_specialist("test_spec")
    print("removed.")
