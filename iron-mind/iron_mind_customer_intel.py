"""
Iron Mind 11.1 — Customer Intelligence Layer

For each major customer Alex works with (Vertex, Source COI, NBF, Lucien,
National Business Furniture, etc.), Iron Mind maintains a deep dossier
that compounds over every interaction. Built and refreshed by Claude
(Opus 4.7) reading email history + Supabase rows + episodic memory.

Iron Mind queries the dossier BEFORE drafting any customer-facing email,
estimate, invoice, or follow-up. The result: every touchpoint sounds like
it came from someone who's known the customer for 10 years -- because
Iron Mind functionally has.

THE DOSSIER SHAPE
=================
{
  "customer_name": "National Business Furniture",
  "aliases": ["NBF", "@nationalbusinessfurniture.com"],
  "primary_contacts": [
    {"name": "Raylene Beric", "role": "AP / scheduler",
     "email": "...", "communication_style": "...", "decision_authority": "..."}
  ],
  "decision_style": "Methodical, requires PO before scheduling. Pricing-sensitive.",
  "priorities": ["on-time delivery", "clean photos for client",
                  "consolidated invoicing"],
  "pain_points": ["last-minute change orders", "confusion when crew lead changes"],
  "communication_preferences": "Email, never phone. Response time <24h expected.",
  "leverage_points": "We installed their Madison HQ in 2024 -- positive reference.",
  "ar_history": {"avg_dpo": 18, "ever_late": False, "current_outstanding": 9975},
  "open_threads": [
    {"thread_id": "...", "subject": "QL359661", "status": "draft staged"}
  ],
  "promise_log": [
    {"date": "2026-04-30", "promise": "Same-day photos after install", "kept": True}
  ],
  "negotiation_patterns": "Counters once at -10% then accepts. Will not pay rush fees.",
  "what_NOT_to_do": ["Ask for deposit -- they pay net 30 reliably",
                       "Use long emails -- Raylene reads first 3 lines"],
  "talking_points_when_in_doubt": ["Madison HQ was clean", "Their referrals matter to us"],
  "last_updated": "2026-05-08T19:15:00",
  "data_sources_consulted": ["52 emails (Mar 2025 - May 2026)",
                              "8 estimates", "4 invoices", "12 memory entries"]
}

USAGE
=====
    from iron_mind_customer_intel import (
        build_dossier,        # full Claude rebuild (~5 min)
        update_dossier,       # incremental update from latest interactions
        get_dossier,          # fast lookup before drafting
        list_dossiers,        # browse all known customers
    )
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time

# Windows: hide the console window the claude shell-out would otherwise flash.
_CI_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _hidden_si():
    """SW_HIDE startupinfo — pairs with CREATE_NO_WINDOW to kill the claude.ps1/.cmd shim flash."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si

import uuid
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
DOSSIER_DIR = DATA_DIR / "customer_dossiers"
INDEX_FILE = DATA_DIR / "customer_dossiers_index.json"

# Allowed tools for Claude in dossier-building mode -- read everything,
# write only the dossier JSON via Bash.
DOSSIER_ALLOWED_TOOLS = ["Read", "Grep", "Glob", "Bash", "Write", "TodoWrite"]

_LOG = print
_TG_SEND = None


def configure(log_fn: Callable | None = None, tg_send_fn: Callable | None = None):
    global _LOG, _TG_SEND
    if log_fn:
        _LOG = log_fn
    if tg_send_fn:
        _TG_SEND = tg_send_fn


def _now_pt() -> datetime:
    return datetime.now(PACIFIC)


def _slug(name: str) -> str:
    """Filesystem-safe slug for the customer name."""
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.lower()).strip("_")
    return s[:80] or "unknown"


# ════════════════════════════════════════════════════════════════
# RESOLVE CLAUDE EXECUTABLE
# ════════════════════════════════════════════════════════════════

def _resolve_claude_executable() -> str:
    import shutil
    full = shutil.which("claude")
    if full:
        return full
    candidates = [
        os.path.expandvars(r"%APPDATA%\npm\claude.cmd"),
        os.path.expandvars(r"%APPDATA%\npm\claude.ps1"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return "claude"


def _bridge_token() -> str | None:
    cfg_file = DATA_DIR / "engineering_config.json"
    if cfg_file.exists():
        try:
            cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
            tok = cfg.get("iron_mind_cli_token", "")
            if tok and tok != "set-by-launcher-or-leave-empty":
                return tok
        except Exception:
            pass
    return os.environ.get("ENG_BRIDGE_TOKEN")


# ════════════════════════════════════════════════════════════════
# PROMPT BUILDER
# ════════════════════════════════════════════════════════════════

def _build_dossier_prompt(customer_name: str, aliases: list,
                            existing_dossier: dict | None,
                            mode: str,  # 'build' or 'update'
                            bridge_token: str | None) -> str:
    """The prompt for Claude to build/update a customer dossier."""

    cli_path = str(BASE_DIR / "iron_mind_cli.py")
    dossier_path = DOSSIER_DIR / f"{_slug(customer_name)}.json"

    aliases_block = ""
    if aliases:
        bullets = "\n".join(f"  - {a}" for a in aliases)
        aliases_block = f"\nKnown aliases / email domains:\n{bullets}\n"

    existing_block = ""
    if existing_dossier:
        existing_block = (
            f"\n═══ EXISTING DOSSIER (last updated {existing_dossier.get('last_updated','?')}) ═══\n"
            f"{json.dumps(existing_dossier, indent=2, ensure_ascii=False)[:6000]}\n"
            f"\nUPDATE this dossier with anything new. Don't lose hard-won facts; "
            f"if a fact has been disconfirmed, mark it superseded with the new fact "
            f"and a brief reason. Increment the version field.\n"
        )

    bridge_block = ""
    if bridge_token:
        bridge_block = (
            f"\n═══ IRON MIND BRIDGE -- LIVE DATA ACCESS ═══\n"
            f"Pull live data via:\n"
            f'  python "{cli_path}" <tool_name> --args \'<json>\' --token {bridge_token}\n\n'
            f"Tools you'll need:\n"
            f"  email_search  -- find threads. Try: search by company name, by domain, by contact name.\n"
            f"                   Args: {{\"account\":\"vector|bmg\",\"query\":\"...\"}}\n"
            f"  email_get  -- read a full thread body. Args: {{\"account\":\"...\",\"message_id\":\"...\"}}\n"
            f"  email_read_recent  -- recent emails on an account.\n"
            f"  supa_get  -- pull rows from estimates, invoices, jobs, contacts.\n"
            f"               Args: {{\"table\":\"...\",\"filters\":{{\"client_company\":\"ilike.*{customer_name}*\"}}}}\n"
            f"  ops_find_client  -- canonical contact lookup. Args: {{\"query\":\"{customer_name}\"}}\n"
            f"  recall_episodes  -- semantic search over Alex's past chats with Iron Mind.\n"
            f"                       Args: {{\"query\":\"{customer_name} negotiations or feedback\"}}\n"
            f"  list_facts  -- check fact store for any pre-existing entries about this customer.\n"
            f"  cockpit_summary  -- recent ops state.\n"
            f"\nFind 2 accounts where this customer might appear (vector, bmg). "
            f"Cross-reference. Aliases matter (e.g. 'NBF' = 'National Business Furniture').\n"
        )

    mode_guidance = {
        "build": (
            "This is a FROM-SCRATCH build. Pull broadly: 30+ emails if available, "
            "every estimate/invoice/job, every memory entry. Take 10-15 minutes. "
            "Synthesize patterns Alex hasn't articulated yet."
        ),
        "update": (
            "This is an INCREMENTAL update. Pull only the LAST 30 days of activity. "
            "Compare to the existing dossier and update fields that have changed. "
            "Don't rewrite from scratch -- merge with care. Take 3-5 minutes."
        ),
    }
    mode_inst = mode_guidance.get(mode, mode_guidance["build"])

    return f"""You are the customer intelligence specialist Iron Mind dispatched.
Your job: build/update a deep dossier on {customer_name} that Iron Mind will
consult before drafting ANY communication with them.

═══ CUSTOMER ═══
Name: {customer_name}
{aliases_block}{existing_block}{bridge_block}
═══ MODE ═══
{mode_inst}

═══ DOSSIER REQUIREMENTS ═══
Output a single JSON dossier with these keys (all required, populate from data):

  customer_name (string)
  aliases (list[string]): all known names, abbreviations, email domains.
  primary_contacts (list[dict]): each with name, role, email, communication_style,
                                  decision_authority. Sort by importance.
  decision_style (string): how do they actually decide? Slow/fast? Committee/single-decider?
                            Methodical/intuitive? Cite evidence.
  priorities (list[string]): what they actually optimize for.
  pain_points (list[string]): what frustrates them. From actual emails, not assumed.
  communication_preferences (string): channel, length, formality, response time expectations.
  leverage_points (list[string]): facts WE can use in conversation that strengthen our position.
                                   References, prior wins, mutual relationships, etc.
  ar_history (dict): avg_dpo (days payable outstanding), ever_late (bool),
                      current_outstanding (number), notes.
  open_threads (list[dict]): subject + status of any active conversations.
  promise_log (list[dict]): date, promise, kept (bool). What Alex/we have committed to.
  negotiation_patterns (string): how they negotiate. Counter once? Walk away? Cite examples.
  what_NOT_to_do (list[string]): bright lines. Things that have hurt the relationship.
  talking_points_when_in_doubt (list[string]): safe bets in any conversation.
  red_flags (list[string]): early warning signs of trouble (slow responses,
                              short emails, payment delays, etc.). Empty list ok.
  data_sources_consulted (list[string]): which threads / rows / memories you used.
  last_updated (ISO datetime string)
  version (integer): 1 for new, increment on update.

═══ SAVE THE DOSSIER ═══
After you've built the JSON, write it to disk via the Bash tool:

  echo '<the-json>' > "{dossier_path}"

Or use a heredoc / Python command. The path MUST be exactly:
  {dossier_path}

═══ FINAL OUTPUT (REQUIRED) ═══
End with a JSON line prefixed exactly:

IRON_MIND_RESULT: {{"ok": true, "customer_name": "...", "dossier_path": "...", "version": N, "summary": "..."}}

If you couldn't build a useful dossier (no data, ambiguous customer, etc.),
set ok=false and put the blocker in summary.

GO. Be precise. Cite sources. Don't invent facts."""


# ════════════════════════════════════════════════════════════════
# MAIN ENTRY POINTS
# ════════════════════════════════════════════════════════════════

def build_dossier(customer_name: str, *,
                    aliases: list = None,
                    timeout_sec: int = 1200,
                    telegram_progress: bool = False,
                    dry_run: bool = False) -> dict:
    """Full Claude rebuild of a customer dossier. Takes 5-15 minutes.
    For incremental updates use update_dossier()."""
    return _spawn_dossier_session(
        customer_name=customer_name,
        aliases=aliases or [],
        mode="build",
        timeout_sec=timeout_sec,
        telegram_progress=telegram_progress,
        dry_run=dry_run,
    )


def update_dossier(customer_name: str, *,
                     aliases: list = None,
                     timeout_sec: int = 600,
                     telegram_progress: bool = False,
                     dry_run: bool = False) -> dict:
    """Incremental refresh of an existing dossier. Takes 3-5 minutes."""
    existing = get_dossier(customer_name)
    if not existing.get("ok") or not existing.get("dossier"):
        # No existing dossier -- fall through to build
        return build_dossier(customer_name=customer_name, aliases=aliases,
                              timeout_sec=timeout_sec * 2,
                              telegram_progress=telegram_progress,
                              dry_run=dry_run)
    return _spawn_dossier_session(
        customer_name=customer_name,
        aliases=aliases or existing["dossier"].get("aliases", []),
        mode="update",
        existing_dossier=existing["dossier"],
        timeout_sec=timeout_sec,
        telegram_progress=telegram_progress,
        dry_run=dry_run,
    )


def _spawn_dossier_session(customer_name: str, aliases: list, mode: str,
                              existing_dossier: dict | None = None,
                              timeout_sec: int = 600,
                              telegram_progress: bool = False,
                              dry_run: bool = False) -> dict:
    """Internal: spawn a Claude session to build or update a dossier."""
    invocation_id = uuid.uuid4().hex[:12]
    started_at = _now_pt()
    DOSSIER_DIR.mkdir(parents=True, exist_ok=True)

    bridge_token = _bridge_token()
    prompt = _build_dossier_prompt(
        customer_name, aliases, existing_dossier, mode, bridge_token,
    )

    cmd = [
        _resolve_claude_executable(), "--print",
        "--output-format", "stream-json", "--verbose", "--input-format", "text",
        "--dangerously-skip-permissions",
        "--allowedTools", ",".join(DOSSIER_ALLOWED_TOOLS),
    ]

    if dry_run:
        return {"ok": True, "dry_run": True,
                "id": invocation_id, "mode": mode,
                "prompt_chars": len(prompt),
                "command_preview": cmd[:6] + ["...<prompt-via-stdin>"]}

    if _TG_SEND:
        try:
            _TG_SEND(f"[intel] {mode}ing dossier for {customer_name}")
        except Exception:
            pass

    env = os.environ.copy()
    if bridge_token:
        env["ENG_BRIDGE_TOKEN"] = bridge_token
    env["IRON_MIND_INVOCATION_ID"] = invocation_id

    spawn_started = time.time()
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(BASE_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            bufsize=1, env=env, creationflags=_CI_NO_WINDOW, startupinfo=_hidden_si(),
        )
    except Exception as e:
        return {"ok": False, "error": f"spawn failed: {e}", "phase": "spawn"}

    try:
        proc.stdin.write(prompt)
        proc.stdin.flush()
        proc.stdin.close()
    except Exception as e:
        try:
            proc.kill()
        except Exception:
            pass
        return {"ok": False, "error": f"stdin failed: {e}", "phase": "stdin"}

    final_text_parts: list = []
    tool_uses: list = []
    stderr_lines: list = []

    def reader_stdout(pipe):
        for line in iter(pipe.readline, ""):
            if not line:
                break
            line = line.strip()
            if line.startswith("{"):
                try:
                    ev = json.loads(line)
                    et = ev.get("type")
                    if et == "assistant":
                        msg = ev.get("message") or {}
                        for blk in msg.get("content", []) or []:
                            if blk.get("type") == "text":
                                final_text_parts.append(blk.get("text", ""))
                            elif blk.get("type") == "tool_use":
                                tool_uses.append(blk.get("name"))
                    elif et == "result":
                        if ev.get("result"):
                            final_text_parts.append(ev["result"])
                except Exception:
                    pass

    def reader_stderr(pipe):
        for line in iter(pipe.readline, ""):
            if not line:
                break
            stderr_lines.append(line[:600])

    t_out = threading.Thread(target=reader_stdout, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=reader_stderr, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()

    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        return {"ok": False, "error": f"timeout after {timeout_sec}s",
                "id": invocation_id}
    finally:
        t_out.join(timeout=5)
        t_err.join(timeout=5)

    duration_sec = time.time() - spawn_started
    final_text = "\n".join(final_text_parts)
    parsed = _parse_iron_mind_result(final_text)

    # Read the dossier from disk (Claude wrote it).
    dossier_path = DOSSIER_DIR / f"{_slug(customer_name)}.json"
    dossier = None
    if dossier_path.exists():
        try:
            dossier = json.loads(dossier_path.read_text(encoding="utf-8"))
        except Exception as e:
            _LOG(f"[INTEL] dossier on disk is invalid JSON: {e}")

    # Update the master index.
    _update_index(customer_name, dossier, dossier_path, mode)

    result = {
        "ok": dossier is not None and (parsed or {}).get("ok", True),
        "id": invocation_id,
        "customer_name": customer_name,
        "mode": mode,
        "duration_sec": round(duration_sec, 1),
        "tool_uses_count": len(tool_uses),
        "exit_code": proc.returncode,
        "dossier_path": str(dossier_path),
        "dossier": dossier,
        "version": (dossier or {}).get("version") if dossier else None,
        "summary": (parsed or {}).get("summary"),
    }
    if not result["ok"]:
        result["error"] = "no dossier produced"
        result["stderr_excerpt"] = "\n".join(stderr_lines[-15:])[:600]

    if _TG_SEND:
        try:
            _TG_SEND(_format_dossier_telegram(result))
        except Exception:
            pass

    return result


def _parse_iron_mind_result(text: str) -> dict | None:
    if not text:
        return None
    m = re.search(r"IRON_MIND_RESULT:\s*(\{.*\})", text, re.DOTALL)
    if not m:
        return None
    raw = m.group(1)
    depth = 0
    end = -1
    for i, ch in enumerate(raw):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        return json.loads(raw[:end])
    except Exception:
        return None


def _format_dossier_telegram(result: dict) -> str:
    if not result.get("ok"):
        return (f"[intel FAIL] {result.get('customer_name','?')} "
                f"-- {result.get('error','no detail')}")
    d = result.get("dossier") or {}
    head = f"[intel OK] {result['customer_name']} v{result.get('version','?')} "
    head += f"({result['duration_sec']}s, {result['tool_uses_count']} tool calls)"
    contacts = d.get("primary_contacts") or []
    contact_summary = (contacts[0].get("name") + " — " + (contacts[0].get("role") or "?")
                        if contacts else "(no contacts found)")
    return (f"{head}\nDecision style: {(d.get('decision_style') or '')[:200]}"
            f"\nTop contact: {contact_summary[:120]}"
            f"\nDossier: {result.get('dossier_path')}")


# ════════════════════════════════════════════════════════════════
# FAST LOOKUP / BROWSING
# ════════════════════════════════════════════════════════════════

def get_dossier(customer_name: str) -> dict:
    """Fast read of an existing dossier. Returns {ok, dossier, path}."""
    p = DOSSIER_DIR / f"{_slug(customer_name)}.json"
    if not p.exists():
        # Try fuzzy match against known customers via the index.
        idx = _read_index()
        for known_name, entry in (idx.get("customers") or {}).items():
            if customer_name.lower() in known_name.lower():
                p2 = Path(entry.get("path", ""))
                if p2.exists():
                    try:
                        return {"ok": True, "dossier": json.loads(p2.read_text(encoding="utf-8")),
                                "path": str(p2),
                                "matched_via": "fuzzy_index"}
                    except Exception:
                        pass
        return {"ok": False, "error": "dossier not found",
                "hint": f"Run build_dossier(customer_name='{customer_name}') to create it."}
    try:
        return {"ok": True, "dossier": json.loads(p.read_text(encoding="utf-8")),
                "path": str(p)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def list_dossiers() -> list[dict]:
    """List all known customer dossiers with summary metadata."""
    idx = _read_index()
    out = []
    for name, entry in sorted((idx.get("customers") or {}).items()):
        out.append({
            "customer_name": name,
            "version": entry.get("version"),
            "last_updated": entry.get("last_updated"),
            "path": entry.get("path"),
        })
    return out


def _read_index() -> dict:
    if not INDEX_FILE.exists():
        return {"customers": {}}
    try:
        return json.loads(INDEX_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"customers": {}}


def _update_index(customer_name: str, dossier: dict | None,
                    dossier_path: Path, mode: str):
    """Update the master index file with the new/updated dossier metadata."""
    idx = _read_index()
    customers = idx.setdefault("customers", {})
    customers[customer_name] = {
        "version": (dossier or {}).get("version", 1),
        "last_updated": (dossier or {}).get("last_updated", _now_pt().isoformat()),
        "path": str(dossier_path),
        "last_mode": mode,
    }
    try:
        INDEX_FILE.write_text(json.dumps(idx, indent=2, ensure_ascii=False),
                                encoding="utf-8")
    except Exception as e:
        _LOG(f"[INTEL] index write failed: {e}")


# ════════════════════════════════════════════════════════════════
# TOOL REGISTRATION
# ════════════════════════════════════════════════════════════════

CUSTOMER_INTEL_TOOL_IMPLS = {
    "build_customer_dossier": build_dossier,
    "update_customer_dossier": update_dossier,
    "get_customer_dossier": get_dossier,
    "list_customer_dossiers": list_dossiers,
}

CUSTOMER_INTEL_TOOL_SCHEMAS = [
    {"name": "build_customer_dossier",
     "description": (
        "Dispatch Claude to build a comprehensive dossier on a customer "
        "from scratch. Reads email history (3 accounts), Supabase rows "
        "(estimates/invoices/jobs/contacts), episodic memory. Synthesizes "
        "decision style, priorities, pain points, communication "
        "preferences, AR history, leverage points, what NOT to do, "
        "negotiation patterns. Takes 5-15 minutes. Run once per major "
        "customer, then refresh weekly via update_customer_dossier."),
     "parameters": {"type": "object", "properties": {
         "customer_name": {"type": "string"},
         "aliases": {"type": "array", "items": {"type": "string"}, "description": "Known abbreviations or email domains, e.g. ['NBF', '@nationalbusinessfurniture.com']"},
     }, "required": ["customer_name"]}},

    {"name": "update_customer_dossier",
     "description": "Incrementally refresh a customer dossier from the last 30 days of activity. Faster (3-5 min) than build_customer_dossier. Falls back to full build if no existing dossier.",
     "parameters": {"type": "object", "properties": {
         "customer_name": {"type": "string"},
         "aliases": {"type": "array", "items": {"type": "string"}},
     }, "required": ["customer_name"]}},

    {"name": "get_customer_dossier",
     "description": "FAST lookup of a customer dossier from disk. Use this BEFORE drafting any customer-facing email/estimate/invoice -- it surfaces decision style, priorities, what NOT to do, and current open threads. Returns {ok, dossier, path}.",
     "parameters": {"type": "object", "properties": {
         "customer_name": {"type": "string"},
     }, "required": ["customer_name"]}},

    {"name": "list_customer_dossiers",
     "description": "List all known customer dossiers with version and last-updated.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
]
