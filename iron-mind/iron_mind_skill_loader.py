"""
Iron Mind v9.5 — Skill Loader + Specialist Bootstrap

Loads iron_mind_ops_skill.md at boot, slices it into sections, registers the
six gold-standard specialists from the section text. Standing rules and the
pre-flight checklist get injected into the system prompt as ground truth.

Section indexing is shell-pattern based — looks for "## §N — TITLE" headers
and bins everything between them. If the skill file structure changes, update
the SECTIONS map.

The bootstrap is idempotent — it re-registers specialists each boot (versions
bump, prompts get freshened with the latest skill text), but specialist
performance history persists through the registry's `invocations` field.
"""
from __future__ import annotations

import os
import re
import json
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
SKILL_FILE = os.path.join(BASE_DIR, "iron_mind_ops_skill.md")
OVERRIDES_FILE = os.path.join(DATA_DIR, "procedure_overrides.md")

_LOG = print
_SECTIONS_CACHE = None

def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# SECTION SLICING
# ════════════════════════════════════════════════════════════════

# Section index is AUTO-GENERATED from the skill file — never hand-maintained.
# Every "## §N — TITLE" (top-level -> key "N") and "### N.N[.N] TITLE"
# (subsection -> key "N.N"/"N.N.N") header is discovered and keyed. This makes it
# IMPOSSIBLE for a new section to be invisible to specialists or get_skill_section()
# — the recurring failure mode of the old hand-kept SECTIONS map.

# Critical ground-truth sections stitched verbatim into the system prompt by
# render_skill_for_prompt(). 0.2 = the past-mistakes table (densest safety artifact).
PROMPT_INJECT_KEYS = ["0.2", "0.4", "1.2", "1.4", "12", "13"]

_TOP_HDR = re.compile(r"^##\s+§(\d+)\b", re.MULTILINE)
_SUB_HDR = re.compile(r"^###\s+(\d+(?:\.\d+){1,2})\b", re.MULTILINE)


def _discover_headers(text: str):
    """Ordered [(key, level, start_pos)] for every top-level + subsection header."""
    hdrs = [(m.group(1), "top", m.start()) for m in _TOP_HDR.finditer(text)]
    hdrs += [(m.group(1), "sub", m.start()) for m in _SUB_HDR.finditer(text)]
    hdrs.sort(key=lambda h: h[2])
    return hdrs


def _load_skill_text() -> str:
    try:
        with open(SKILL_FILE, "r", encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        _LOG(f"[SKILL] failed to load {SKILL_FILE}: {e}")
        return ""


def _slice_sections(text: str) -> dict:
    """Return {section_key: text_block}, AUTO-INDEXED from the file's headers.
    Top-level §N blocks span to the next top-level header (so they include their
    own subsections). Subsection N.N[.N] blocks span to the next header of ANY
    level. Every header in the file is keyed — nothing can be dropped."""
    if not text: return {}
    hdrs = _discover_headers(text)
    if not hdrs: return {}
    top_starts = [s for (_k, lvl, s) in hdrs if lvl == "top"]
    sections = {}
    for i, (key, level, start) in enumerate(hdrs):
        if level == "top":
            end = next((ts for ts in top_starts if ts > start), len(text))
        else:
            end = hdrs[i + 1][2] if i + 1 < len(hdrs) else len(text)
        sections[key] = text[start:end].strip()
    return sections


def get_sections(force_refresh: bool = False) -> dict:
    global _SECTIONS_CACHE
    if _SECTIONS_CACHE and not force_refresh:
        return _SECTIONS_CACHE
    txt = _load_skill_text()
    _SECTIONS_CACHE = _slice_sections(txt)
    return _SECTIONS_CACHE


def get_skill_section(name: str) -> dict:
    """Tool-callable: fetch a specific section by key (e.g. '5.1', '12', '6.2')."""
    sections = get_sections()
    if name not in sections:
        return {"ok": False, "error": f"no section {name!r}",
                "available": sorted(sections.keys())}
    return {"ok": True, "section": name, "text": sections[name],
            "chars": len(sections[name])}


def reload_skill() -> dict:
    sections = get_sections(force_refresh=True)
    return {"ok": True, "sections_loaded": len(sections),
            "summary": f"reloaded {SKILL_FILE} — {len(sections)} sections indexed"}

# ════════════════════════════════════════════════════════════════
# PROCEDURE OVERRIDES — living delta on top of the base skill
# Ismael or Alex can say "from now on, X" → Iron Mind calls
# update_procedure() → change is live on the next turn.
# Cowork can edit data/procedure_overrides.md directly.
# ════════════════════════════════════════════════════════════════

def _load_overrides_text() -> str:
    """Read the raw overrides file. Returns empty string if missing."""
    try:
        if os.path.exists(OVERRIDES_FILE):
            with open(OVERRIDES_FILE, "r", encoding="utf-8") as f:
                return f.read()
    except Exception as e:
        _LOG(f"[SKILL] failed to load overrides: {e}")
    return ""


def update_procedure(topic: str, new_rule: str,
                     reason: str = "", updated_by: str = "Alex") -> dict:
    """
    Record a change to an operational procedure.
    Called by Iron Mind when Alex explains a new rule in conversation.
    Also callable by Cowork when sequences change.

    topic      — short slug, e.g. 'calendar_event_subject_bmg'
    new_rule   — the exact new rule Iron Mind must follow
    reason     — why it changed (optional but helpful)
    updated_by — 'Alex' | 'Cowork'
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    date_str = datetime.now(PACIFIC).strftime("%Y-%m-%d")
    ts_str = datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M PT")

    block = (
        f"\n## [{date_str}] {topic}\n"
        f"**Topic:** {topic}\n"
        f"**New rule:** {new_rule}\n"
    )
    if reason:
        block += f"**Reason:** {reason}\n"
    block += f"**Updated by:** {updated_by} ({ts_str})\n"
    block += "\n---\n"

    try:
        # Read current content and insert before the closing comment
        current = _load_overrides_text()
        marker = "<!-- ADD NEW OVERRIDES ABOVE THIS LINE -->"
        if marker in current:
            updated = current.replace(marker, block + "\n" + marker)
        else:
            # Fallback: just append
            updated = current + "\n" + block
        with open(OVERRIDES_FILE, "w", encoding="utf-8") as f:
            f.write(updated)
        _LOG(f"[SKILL] procedure updated: {topic} (by {updated_by})")
        return {
            "ok": True,
            "topic": topic,
            "message": f"Procedure '{topic}' updated and active immediately. "
                       f"Iron Mind will apply this rule from now on.",
        }
    except Exception as e:
        _LOG(f"[SKILL] update_procedure failed: {e}")
        return {"ok": False, "error": str(e)}


def list_procedure_overrides() -> dict:
    """
    Return all active procedure overrides with their dates and rules.
    Use this to review what's changed from the base ops skill.
    """
    text = _load_overrides_text()
    if not text:
        return {"ok": True, "overrides": [], "message": "No procedure overrides on file."}

    # Parse blocks: ## [DATE] TOPIC
    blocks = re.findall(
        r"##\s+\[(\d{4}-\d{2}-\d{2})\]\s+(\S+)\n(.*?)(?=\n##|\n<!--|$)",
        text, re.DOTALL
    )
    overrides = []
    for date, topic, body in blocks:
        rule_match = re.search(r"\*\*New rule:\*\*\s*(.+?)(?=\n\*\*|\Z)", body, re.DOTALL)
        rule = rule_match.group(1).strip() if rule_match else body.strip()[:200]
        overrides.append({"date": date, "topic": topic, "rule": rule[:300]})

    overrides.sort(key=lambda x: x["date"], reverse=True)
    return {
        "ok": True,
        "count": len(overrides),
        "overrides": overrides,
        "file": OVERRIDES_FILE,
    }


def remove_procedure_override(topic: str) -> dict:
    """
    Remove a procedure override by topic key.
    Use this when an override has been permanently baked into the base ops skill
    and is no longer needed as a delta. Keeps the file clean.
    """
    text = _load_overrides_text()
    if not text:
        return {"ok": False, "error": "No overrides file found."}

    # Match the full block for this topic and remove it
    pattern = rf"\n## \[\d{{4}}-\d{{2}}-\d{{2}}\]\s+{re.escape(topic)}\n.*?\n---\n"
    new_text, count = re.subn(pattern, "\n", text, flags=re.DOTALL)
    if count == 0:
        return {"ok": False, "error": f"Topic '{topic}' not found in overrides."}

    try:
        with open(OVERRIDES_FILE, "w", encoding="utf-8") as f:
            f.write(new_text)
        _LOG(f"[SKILL] procedure override removed: {topic}")
        return {"ok": True, "topic": topic,
                "message": f"Override '{topic}' removed. Base ops skill now applies."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ════════════════════════════════════════════════════════════════
# SYSTEM-PROMPT INJECTION
# ════════════════════════════════════════════════════════════════

def render_skill_for_prompt(max_chars: int = 13000) -> str:
    """Compact ground-truth block for the system prompt. Injects active
    procedure overrides FIRST (they take precedence), then the base skill sections."""
    sections = get_sections()
    parts = []
    parts.append("═══ BECERRA INC OPS SKILL — GROUND TRUTH (loaded from iron_mind_ops_skill.md) ═══")
    parts.append("This is the canonical operating manual. If memory contradicts this, this wins.")

    # ── PROCEDURE OVERRIDES: always injected first, always take precedence ──
    overrides_text = _load_overrides_text()
    if overrides_text:
        # Extract just the override blocks (strip comments + header boilerplate)
        blocks = re.findall(
            r"(##\s+\[\d{4}-\d{2}-\d{2}\]\s+\S+\n.*?\n---)",
            overrides_text, re.DOTALL
        )
        if blocks:
            parts.append(
                "\n⚠️  PROCEDURE UPDATES — these override the base skill below:\n"
                + "\n".join(blocks[:8])  # cap at 8 most recent
            )

    # The critical ground-truth sections (incl. §0.2 past-mistakes table)
    keys_in_order = PROMPT_INJECT_KEYS
    for k in keys_in_order:
        if k in sections:
            parts.append(f"\n--- §{k} ---\n{sections[k]}")

    body = "\n".join(parts)
    if len(body) > max_chars:
        body = body[:max_chars] + "\n\n[... truncated; call get_skill_section() for full text ...]"
    return body

# ════════════════════════════════════════════════════════════════
# SPECIALIST BOOTSTRAP — register the 6 gold-standard specialists
# ════════════════════════════════════════════════════════════════

# Each entry: (specialist_name, business, scope, [section keys to include verbatim],
#              success_criteria, allowed_tools, on_complete)
_SPECIALISTS = [
    {
        "name": "dispatch_specialist",
        "business": None,  # cross-business — uses brand inference
        "scope": "Run the §5.1 8-step dispatch sequence end-to-end.",
        "sections": ["0.1", "0.4", "5.1", "5.4", "5.6", "12", "13"],
        "success_criteria": "All 8 steps complete, /wo/{PO}=200, dispatch_id linked, "
                           "internal event has correct subject + 2-button block, client event has no forbidden tokens.",
        "allowed_tools": [
            # Iron Mind core
            "supa_get", "supa_post", "supa_patch", "find_installation_by_po",
            "get_business_id_for_brand",
            # ops_client wrappers
            "ops_dispatch_via_agent", "ops_status",
            # MS Graph
            "calendar_list_events", "calendar_create_event", "calendar_get_event",
            "email_read_recent", "email_get",
            # Verification
            "shell_exec", "url_read",
        ],
        "on_complete": None,
    },
    {
        "name": "walkthrough_specialist",
        "business": None,
        "scope": "Run the §5.2 6-step walkthrough sequence (CRM contact + dual-track calendar + reply draft).",
        "sections": ["0.1", "0.4", "5.2", "5.4", "9", "12", "13"],
        "success_criteria": "Contact upserted in correct workspace, internal event has walkthrough brief and quote tool link, "
                           "client event has minimal confirmation, reply-to-thread drafted (NEVER sent).",
        "allowed_tools": [
            "supa_get", "supa_post", "supa_patch", "find_contact_by_email",
            "find_contact_by_company", "get_business_id_for_brand",
            "ops_create_walkthrough", "ops_status",
            "calendar_list_events", "calendar_create_event",
            "email_read_recent", "email_get", "email_draft", "email_update_draft",
        ],
        "on_complete": None,
    },
    {
        "name": "estimate_specialist",
        "business": None,  # Vector; BMG uses bmg_portal_estimate_specialist
        "scope": "Run §5.3 7-step estimate sequence for Vector. For BMG, hand off to bmg_portal_estimate_specialist.",
        "sections": ["0.1", "0.4", "5.3", "6.2", "7.2", "7.4", "12", "13"],
        "success_criteria": "estimates row created, /f/estimate/{token}=200 with Approve button, "
                           "Chromium PDF visually verified ≥100KB, draft saved to thread (createReply or createReplyAll for Source COI), "
                           "STOPPED at draft (Iron Mind cannot send).",
        "allowed_tools": [
            "supa_get", "supa_post", "supa_patch",
            "find_estimate_by_ref", "find_contact_by_email", "find_contact_by_company",
            "get_business_id_for_brand",
            "ops_build_estimate", "ops_draft_estimate", "ops_sanitize_estimate_for_pdf",
            "ops_find_client", "ops_status",
            "email_read_recent", "email_search", "email_get", "email_list_drafts",
            "email_get_draft", "email_update_draft",
            "browser_navigate", "url_read", "shell_exec",
        ],
        "on_complete": None,
    },
    {
        "name": "bmg_portal_estimate_specialist",
        "business": "bmg",
        "scope": "Run §5.3.1 BMG portal estimate sequence — bmg_estimates table + dual-quote PDF + portal token.",
        "sections": ["0.1", "0.4", "5.3.1", "6.2", "7.4", "12", "13"],
        "success_criteria": "bmg_estimates row created with BMG-2026-NNNNN minted, /p/bmg/{token}=200 with schedule + crate + insurance visible, "
                           "draft saved on thread (or fresh), STOPPED at draft.",
        "allowed_tools": [
            "supa_get", "supa_post", "supa_patch",
            "find_contact_by_email", "find_contact_by_company",
            "ops_build_bmg_portal_estimate", "ops_send_bmg_portal_estimate", "ops_status",
            "email_read_recent", "email_get", "email_list_drafts",
            "browser_navigate", "url_read", "shell_exec",
        ],
        "on_complete": None,
    },
    {
        "name": "invoice_specialist",
        "business": None,
        "scope": "Run §5.5 8-step invoice sequence. Trigger: Alex says 'create invoice for {PO}' (auto-invoice on sign-off is DEAD per §6.1). STOP at draft.",
        "sections": ["0.1", "0.4", "5.5", "6.1", "6.2", "6.4", "6.5", "8.1", "12", "13"],
        "success_criteria": "Duplicate check done, doc_number minted BRANDED {BRAND}-INV-{YYYY}-{SEQ5} (plain-int is retired), aggregates verified non-zero, Chromium PDF ≥100KB, "
                           "Sign-Off PDF attached (when from sign-off), draft on thread with createReply (createReplyAll for Source COI), "
                           "Alex notified, STOPPED at draft. Iron Mind NEVER flips status to 'sent' — that happens AFTER Alex says 'I sent it'.",
        "allowed_tools": [
            "supa_get", "supa_post", "supa_patch",
            "find_invoice_by_doc_number", "find_estimate_by_ref",
            "find_contact_by_email", "get_business_id_for_brand",
            "ops_build_invoice", "ops_draft_invoice", "ops_update_doc_total", "ops_status",
            "email_read_recent", "email_search", "email_get", "email_list_drafts",
            "email_get_draft", "email_update_draft",
            "browser_navigate", "url_read", "shell_exec",
        ],
        "on_complete": None,
    },
    {
        "name": "ar_statement_specialist",
        "business": None,
        "scope": "§6.6 — generate an AR statement for a contact (e.g. Source COI). Group invoices by (contact_id, business_id), aging buckets, draft email with permanent portal token.",
        "sections": ["0.1", "0.4", "6.6", "12", "13"],
        "success_criteria": "Statement PDF rendered (template at /api/cron/ar-statement), aging buckets correct, "
                           "permanent portal token issued for (contact, business), draft email composed with bulletproof CTA "
                           "(table-button pattern, NOT full-width slab), attached and STOPPED at draft.",
        "allowed_tools": [
            "supa_get", "supa_post", "supa_patch",
            "find_contact_by_email", "find_contact_by_company",
            "find_invoice_by_doc_number", "ops_status",
            "email_read_recent", "email_get", "email_draft", "email_update_draft",
            "browser_navigate", "url_read", "shell_exec",
        ],
        "on_complete": None,
    },
]


def _build_prompt(spec_def: dict, sections: dict) -> str:
    """Assemble the focused system prompt for a specialist by stitching together
    referenced skill sections."""
    lines = [
        f"You are Apollo's {spec_def['name']}. Scope: {spec_def['scope']}",
        "",
        "READ THE FOLLOWING CANONICAL SECTIONS FROM iron_mind_ops_skill.md.",
        "These are the rules. If you can complete the task without violating any rule, act.",
        "If a step requires Alex's input or you cannot complete a check, STOP and ask Alex.",
        "",
    ]
    for skey in spec_def["sections"]:
        if skey in sections:
            lines.append(sections[skey])
            lines.append("")
    lines.append("═══ EXECUTION RULES ═══")
    lines.append("- Use the allowed_tools subset listed in the registry first.")
    lines.append("- Iron Mind has full PC autonomy — drive the machine. Don't narrate, act.")
    lines.append("- Email is DRAFT-ONLY. Microsoft enforces this at the API layer.")
    lines.append("- §0.3: NEVER bulk-delete via $search/$filter results. supa_delete refuses anyway.")
    lines.append("- End with a SHORT, structured summary: what you did, what's pending, what needs Alex.")
    return "\n".join(lines)


def bootstrap_specialists() -> dict:
    """Register all 6 specialists with prompts derived from the loaded skill.
    Idempotent — safe to call on every boot."""
    try:
        import iron_mind_specialists as SPECS
    except Exception as e:
        return {"ok": False, "error": f"specialists module not loaded: {e}"}

    sections = get_sections()
    if not sections:
        return {"ok": False, "error": "skill file empty or not found"}

    registered = []
    for spec_def in _SPECIALISTS:
        prompt = _build_prompt(spec_def, sections)
        r = SPECS.register_specialist(
            name=spec_def["name"],
            scope=spec_def["scope"],
            system_prompt=prompt,
            allowed_tools=spec_def.get("allowed_tools", []),
            success_criteria=spec_def.get("success_criteria", ""),
            on_complete=spec_def.get("on_complete"),
            business=spec_def.get("business"),
        )
        if r.get("ok"):
            registered.append({"name": spec_def["name"],
                               "version": r["specialist"]["version"],
                               "prompt_chars": len(prompt)})
        else:
            registered.append({"name": spec_def["name"],
                               "error": r.get("error")})
    return {"ok": True, "count": len(registered), "specialists": registered,
            "summary": f"bootstrapped {len(registered)} specialists from iron_mind_ops_skill.md"}

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════
# PREFERENCE PERSISTENCE — health & personal targets
# Alex states a target (calories, protein, sleep, etc.) →
# Iron Mind calls update_preference() → written to profile.json.
# Survives every restart. No more lost calorie targets.
# ════════════════════════════════════════════════════════════════

PROFILE_FILE = os.path.join(DATA_DIR, "profile.json")


def _load_profile() -> dict:
    try:
        if os.path.exists(PROFILE_FILE):
            with open(PROFILE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        _LOG(f"[SKILL] failed to load profile: {e}")
    return {}


def _save_profile(data: dict) -> None:
    tmp = PROFILE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, PROFILE_FILE)


def update_preference(key: str, value, category: str = "goals",
                      source: str = "Alex stated") -> dict:
    """
    Persist a personal preference or health target to profile.json.

    category="goals"        -> updates goals block (calories, protein, carbs, fat, training_days)
    category="active_phase" -> updates the active_phase string
    category="root"         -> sets a top-level profile key (e.g. current_weight)

    All writes are atomic (tmp + os.replace) and survive every restart.
    ALWAYS call this immediately when Alex states any personal target.
    Never hold a preference in conversation context only.
    """
    try:
        profile = _load_profile()
        ts = datetime.now(PACIFIC).strftime("%Y-%m-%d")

        if category == "root":
            old = profile.get(key)
            profile[key] = value
        elif category == "active_phase":
            old = profile.get("active_phase")
            profile["active_phase"] = f"{value} (set by {source}, {ts})"
        else:
            # Default: goals block
            goals = profile.setdefault("goals", {})
            old = goals.get(key)
            # Coerce numeric strings to int/float
            if isinstance(value, str) and value.replace(".", "", 1).isdigit():
                value = float(value) if "." in value else int(value)
            goals[key] = value
            # Keep goals.primary in sync when calories change
            if key == "calories":
                goals["primary"] = (
                    f"Maximum growth in life. "
                    f"Active phase: {profile.get('active_phase', 'see active_phase field')}."
                )

        _save_profile(profile)
        _LOG(f"[PREF] {category}.{key}: {old} -> {value} (source: {source})")
        return {
            "ok": True,
            "key": key,
            "old_value": old,
            "new_value": value,
            "category": category,
            "message": (
                f"Written to disk. {category}.{key} = {value}. "
                f"Survives all restarts — Iron Mind will use {value} from now on."
            ),
        }
    except Exception as e:
        _LOG(f"[PREF] update_preference failed: {e}")
        return {"ok": False, "error": str(e)}


def read_preferences() -> dict:
    """
    Return the current profile snapshot: goals (calories, protein, carbs, fat),
    active_phase, weight. Use to verify a preference was saved, or to answer
    questions about Alex's current targets without guessing.
    """
    profile = _load_profile()
    goals = profile.get("goals", {})
    return {
        "ok": True,
        "active_phase": profile.get("active_phase", "unknown"),
        "current_weight": profile.get("current_weight"),
        "goals": {
            "calories":      goals.get("calories"),
            "protein":       goals.get("protein"),
            "carbs":         goals.get("carbs"),
            "fat":           goals.get("fat"),
            "training_days": goals.get("training_days"),
        },
    }


# ════════════════════════════════════════════════════════════════

SKILL_TOOL_IMPLS = {
    "get_skill_section":          get_skill_section,
    "reload_skill":               reload_skill,
    "bootstrap_specialists":      bootstrap_specialists,
    # Phase 2A.56 — living procedure overrides
    "update_procedure":           update_procedure,
    "list_procedure_overrides":   list_procedure_overrides,
    "remove_procedure_override":  remove_procedure_override,
    # Phase 2A.57 — preference persistence
    "update_preference":          update_preference,
    "read_preferences":           read_preferences,
}

SKILL_TOOL_SCHEMAS = [
    {"name": "get_skill_section", "description": "Fetch a specific section of iron_mind_ops_skill.md by key (e.g. '5.1' for dispatch, '12' for standing rules, '6.2' for dealer billing map). Use when a specialist needs the full text of a section the system prompt doesn't include.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Section key like '5.1', '12', '6.2'."},
     }, "required": ["name"]}},

    {"name": "reload_skill", "description": "Re-read iron_mind_ops_skill.md from disk and re-index sections. Call after editing the skill file.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "bootstrap_specialists", "description": "Re-register the 6 gold-standard specialists from the latest skill text. Idempotent. Run after reload_skill if specialist prompts need refreshing.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    # Phase 2A.56 — living procedure overrides
    {"name": "update_procedure",
     "description": (
         "Record a change to an operational procedure so Iron Mind follows the new rule from now on. "
         "WHEN TO CALL: any time Alex says 'from now on', 'the new rule is', 'change the procedure', "
         "'going forward', or explains a correction to how a job/estimate/invoice/calendar/dispatch step works. "
         "Writes the change to data/procedure_overrides.md — active on the next turn immediately. "
         "After calling, confirm: 'Got it — [topic] updated. I will [new_rule] from now on.'"
     ),
     "parameters": {"type": "object", "properties": {
         "topic":      {"type": "string", "description": "Short slug for this procedure, e.g. 'calendar_event_subject_bmg' or 'invoice_send_approval'"},
         "new_rule":   {"type": "string", "description": "The exact new rule Iron Mind must follow. Be specific — include formats, thresholds, examples."},
         "reason":     {"type": "string", "description": "Why the change was made (optional but helpful for audit trail)"},
         "updated_by": {"type": "string", "description": "Who made this change: 'Alex' or 'Cowork'", "default": "Alex"},
     }, "required": ["topic", "new_rule"]}},

    {"name": "list_procedure_overrides",
     "description": "Show all active procedure overrides — changes to the gold-standard sequences that Alex or Cowork have recorded. Use to review what's different from the base ops skill.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "remove_procedure_override",
     "description": "Remove a procedure override by topic key once it has been permanently baked into the base ops skill (iron_mind_ops_skill.md). Keeps the overrides file clean.",
     "parameters": {"type": "object", "properties": {
         "topic": {"type": "string", "description": "The topic slug to remove, e.g. 'calendar_event_subject_bmg'"},
     }, "required": ["topic"]}},

    # Phase 2A.57 — preference persistence
    {"name": "update_preference",
     "description": (
         "Write a personal preference or health target to disk (profile.json) so it survives restarts. "
         "MANDATORY: call this immediately any time Alex states a personal target — calorie goal, macro target, "
         "training days, weight goal, active phase change, or any 'from now on I want X' about his own body/health. "
         "NEVER hold a health target in conversation context only — it will be lost on the next restart. "
         "After calling, confirm: 'Written to disk — [key] is now [value]. This survives restarts.' "
         "category options: 'goals' (calories, protein, carbs, fat, training_days), "
         "'active_phase' (cut, lean bulk, maintenance), 'root' (current_weight, age)."
     ),
     "parameters": {"type": "object", "properties": {
         "key":      {"type": "string", "description": "The field to set, e.g. 'calories', 'protein', 'training_days', 'current_weight'"},
         "value":    {"description": "The new value (number or string)"},
         "category": {"type": "string", "description": "Where to write: 'goals' (default), 'active_phase', or 'root'", "default": "goals"},
         "source":   {"type": "string", "description": "How this was communicated, e.g. 'Alex stated in conversation'", "default": "Alex stated"},
     }, "required": ["key", "value"]}},

    {"name": "read_preferences",
     "description": (
         "Read the current profile snapshot: calorie target, macros, active phase, weight. "
         "Use to verify a preference was saved, answer 'what are my current targets', or audit before "
         "generating a nutrition brief. Single source of truth — never guess these numbers."
     ),
     "parameters": {"type": "object", "properties": {}, "required": []}},
]


if __name__ == "__main__":
    s = get_sections()
    print(f"Sections indexed: {len(s)}")
    for k in sorted(s.keys()):
        print(f"  §{k}: {len(s[k])} chars")
    print()
    body = render_skill_for_prompt()
    print(f"Prompt-injection size: {len(body)} chars")
    print()
    # Bootstrap test (will fail if specialists module not loaded, that's fine)
    try:
        b = bootstrap_specialists()
        print(json.dumps(b, indent=2)[:1000])
    except Exception as e:
        print(f"bootstrap (expected to need specialists module): {e}")
