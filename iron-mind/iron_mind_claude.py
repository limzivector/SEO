"""
Iron Mind 11.0 — Claude Code Engineering Bridge

The masterpiece engineering layer. Iron Mind (all-Opus brain) routes hard
engineering work to Claude Code (Opus) running headless via the user's Anthropic
Max subscription — no API key, no per-token billing beyond what Alex already
pays for. Claude Code spawns its own subagents (Plan, Explore, Code Review),
opens PRs via gh CLI, runs tests, and reports back through a structured audit
log + Telegram updates.

ARCHITECTURE
============
   Alex ──Telegram──> Iron Mind (all-Opus brain, this process)
                          │
                          ├── handles ops/chat inline
                          │
                          └── delegates engineering →  claude_engineer()
                                                         │
                                                  spawn `claude --print ...`
                                                         │
                            (Claude Code runs subagents, edits, tests, PRs)
                                                         │
                            (Claude Code can callback into Iron Mind tools
                             via iron_mind_cli.py for live CRM/email/log info)
                                                         │
                                                   structured result
                                                         │
                                              audit log + Telegram update

THE 7 FEATURES THAT MAKE THIS A MASTERPIECE:

  1. Spec enrichment. Every task is wrapped with full context (recent logs,
     failing function, schema info, git state) before Claude Code sees it.
  2. Stream-JSON parsing. We watch tool calls in real-time, can pipe progress
     pings to Telegram, and produce a clean structured result at the end.
  3. PR-only delivery. Claude never pushes to main. Always feature branches +
     gh pr create. Test gate is enforced — no green tests, no PR.
  4. Bidirectional bridge. Claude Code can call back into Iron Mind tools
     mid-task via iron_mind_cli.py. CRM lookups, log access, Telegram pings.
  5. Self-correction. Iron Mind monitors its own log, detects repeated
     failures, auto-spawns Claude on diagnosed bugs. PR-only for self-edits.
  6. Audit + retro. Every invocation logged with task, files changed, time,
     outcome. Weekly retro reflects on routing accuracy.
  7. Cost discipline. Daily invocation cap. Iron Mind tries inline first,
     escalates to Claude only on classified hard tasks.

USAGE
=====
   from iron_mind_claude import claude_engineer
   r = claude_engineer(
       task="Fix the email threading bug in ops_draft_estimate",
       repo="vector-crm",          # 'vector-crm' | 'iron-mind' | absolute path
       allowed_tools=None,         # None = sensible default; or ['Read','Edit','Bash']
       open_pr=True,               # default True
       telegram_progress=False,    # stream progress pings to Telegram
       timeout_sec=900,            # 15 min cap
   )
   r == {
     "ok": True,
     "pr_url": "https://github.com/limzivector/vector-crm/pull/142",
     "branch": "fix/estimate-threading",
     "files_changed": ["tools/ops_client.py", "tests/test_estimates.py"],
     "tests_passed": True,
     "summary": "Patched draft_estimate to require originating_thread_msg_id...",
     "claude_session_id": "abc123",
     "duration_sec": 247,
     "log_path": "data/engineering_log/<id>.json",
   }
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

# Windows: hide the console window each claude.cmd shell-out would pop.
# CRITICAL: `claude` resolves to claude.ps1/claude.cmd (an npm SHIM) — CREATE_NO_WINDOW
# alone does NOT suppress a .ps1/.cmd shim's console; it needs SW_HIDE too. Every claude
# spawn below pairs NO_WINDOW with _hidden_si().
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _hidden_si():
    """STARTUPINFO with SW_HIDE (None off-Windows). Pairs with NO_WINDOW to kill the
    claude.ps1/.cmd shim flash that CREATE_NO_WINDOW alone leaves."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
# Engineering-log writes (the dispatch index, per-run detail, and pre-dispatch
# review audit) live under this dir, overridable via env. The override exists so
# the TEST SUITE can redirect them to a throwaway dir: exercising claude_engineer()
# in a test must NEVER append phantom "running" rows to the production engineering
# log. The dispatch-starvation suite stubs Popen + _finalize, so every run it did
# leaked an unterminated "running" entry into data/engineering_log.jsonl — 300+
# zombies accumulated, making the live log untrustworthy (2026-06-16).
_ENG_LOG_DIR = Path(os.environ.get("IRONMIND_ENG_LOG_DIR") or str(DATA_DIR))
LOG_DIR = _ENG_LOG_DIR / "engineering_log"
INDEX_FILE = _ENG_LOG_DIR / "engineering_log.jsonl"
CONFIG_FILE = DATA_DIR / "engineering_config.json"
# Phase 2A.19 FIX 4 — pre-dispatch review audit trail. One row per
# claude_engineer dispatch with a verdict. If this file is empty 24h
# after deploy, the wiring is broken.
PRE_DISPATCH_REVIEWS_F = _ENG_LOG_DIR / "pre_dispatch_reviews.jsonl"

# Phase 2A.20 revert — Iron Mind uses the Anthropic Max plan OAuth session
# at ~/.claude/ as the SOLE auth path for the headless `claude` CLI. There
# is no API-key fallback (the prior API-key path was reverted on
# 2026-05-11 to keep marginal cost at zero). When the OAuth session
# expires the CLI would otherwise stall on the browser-login flow; the
# OAuth health probe (probe_cc_oauth_health) detects that condition by
# matching stderr against AUTH_PROMPT_PATTERNS, kills the subprocess,
# logs to CC_AUTH_EVENTS_F, alerts Alex via Telegram, and signals the
# health monitor to mark claude_auth DEGRADED so the strategic tier
# falls through to Gemini Pro until Alex refreshes the session.
AUTH_PROMPT_PATTERNS = (
    "browser",
    "oauth",
    "sign in",
    "login at",
    "open this url",
    "please log in",
    "authentication required",
    "session expired",
)
CC_AUTH_EVENTS_F = DATA_DIR / "cc_auth_events.jsonl"

# ════════════════════════════════════════════════════════════════
# REPO REGISTRY — where each codebase lives + autonomy posture
# ════════════════════════════════════════════════════════════════

REPO_REGISTRY = {
    "vector-crm": {
        # CANONICAL clone is becerra-ops (2026-06-15): the chat doctrine shells
        # git in becerra-ops, so the engineer must work the SAME tree or we get
        # "fixed the wrong clone" drift (two trees, same GitHub repo, divergent
        # local HEADs). Both resolve to limzivector/vector-crm on the remote.
        "path": str(BASE_DIR.parent / "becerra-ops"),
        "default_branch": "main",
        "auto_pr": True,
        "auto_merge_if_green": False,   # day 1: always require Alex's merge click
        "test_cmd": "pytest -x --tb=short",
        "description": "The Becerra Inc unified CRM (Vector + BMG workflows)",
        "github_slug": "limzivector/vector-crm",
    },
    "iron-mind": {
        "path": str(BASE_DIR),
        "default_branch": "main",
        "auto_pr": False,                # iron-mind self-edits do NOT auto-PR
        "auto_merge_if_green": False,    # ALWAYS require Alex approval
        # 2026-06-12 (self-fix, operator-approved): the FULL pin suite is the
        # deploy gate -- 480 tests incl. every stress pin. A syntax check is
        # not a safety check.
        "test_cmd": "python -m pytest tests/ -q",
        "description": "Iron Mind itself — your AI agent. Edits to iron_mind_*.py are diff-only by default.",
        "github_slug": None,             # local-only edits, no remote PR
        "self_edit_warning": True,
    },
}

# Default allowed tools for Claude Code by task class. We start conservative
# and graduate based on the audit log over time.
ALLOWED_TOOLS_BY_CLASS = {
    "bug_fix":    ["Read", "Grep", "Glob", "Edit", "Bash", "TodoWrite"],
    "schema":     ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "TodoWrite"],
    "feature":    ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "TodoWrite", "WebFetch"],
    "refactor":   ["Read", "Grep", "Glob", "Edit", "Bash", "TodoWrite"],
    "test_only":  ["Read", "Grep", "Glob", "Bash"],
    "investigate": ["Read", "Grep", "Glob", "Bash", "WebFetch"],
}

# ════════════════════════════════════════════════════════════════
# LOGGING + CONFIG
# ════════════════════════════════════════════════════════════════

_LOG = print
# Phase 2A.22 — Commander telegram leak hardening. Every _TG_SEND(...) call in
# this module (engineer dispatch banner line 1670, progress pings, deferral
# notice, final [engineering OK]/[engineering FAIL] summary line 1936) reaches
# Telegram via the parent iron_mind_v6.tg_send wrapper. tg_send writes ONLY to
# TELEGRAM_CHAT_ID (Iron Mind's pinned chat) and is now guarded by
# COMMANDER_CHAT_DENY_LIST. Engineer summaries therefore route ONLY to
# IRON_MIND_CHAT_ID — there is no chat_id parameter threaded from
# claude_engineer to _TG_SEND, so no caller can redirect a summary elsewhere.
_TG_SEND = None  # callable(text) -> None — wired by configure()


def configure(log_fn: Callable | None = None, tg_send_fn: Callable | None = None):
    """Wire in the parent's log + telegram functions. Avoid circular imports.

    Phase 2A.22 invariant: tg_send_fn MUST be a callable that internally
    targets IRON_MIND_TELEGRAM_CHAT_ID. iron_mind_v6.py wires this as a
    `lambda t: tg_send(t, tag="[eng]")` closure — chat_id is never threaded
    through, so engineer summaries cannot be redirected to a deny-listed
    Commander chat from this module.
    """
    global _LOG, _TG_SEND
    if log_fn:
        _LOG = log_fn
    if tg_send_fn:
        _TG_SEND = tg_send_fn


def _now_pt() -> datetime:
    return datetime.now(PACIFIC)


def _load_config() -> dict:
    """Read engineering_config.json. Auto-creates with sane defaults if missing."""
    if not CONFIG_FILE.exists():
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        defaults = {
            "version": 1,
            "daily_cap": 30,                        # max invocations per day
            "hourly_cap": 8,                        # max per hour (burst protection)
            "default_timeout_sec": 900,             # 15 min
            "auto_route_on_keywords": True,         # detect "fix X" / "the bug is"
            "self_correction_enabled": True,
            "telegram_progress_default": False,     # too noisy by default
            "claude_model": None,                   # None = let claude pick (uses Max default)
            "extra_claude_args": [],                # e.g. ["--mcp-config", "..."]
            "iron_mind_cli_token": "set-by-launcher-or-leave-empty",
            "telegram_engineering_channel": None,   # DEPRECATED
        }
        CONFIG_FILE.write_text(json.dumps(defaults, indent=2), encoding="utf-8")
        return defaults
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        _LOG(f"[CLAUDE] config read failed, using defaults: {e}")
        return {"version": 1, "daily_cap": 30, "hourly_cap": 8,
                "default_timeout_sec": 900, "auto_route_on_keywords": True,
                "self_correction_enabled": True, "telegram_progress_default": False,
                "claude_model": None, "extra_claude_args": []}


def _check_caps() -> dict:
    """Return {ok: bool, reason: str} — verifies invocation caps not exceeded."""
    cfg = _load_config()
    daily = cfg.get("daily_cap", 30)
    hourly = cfg.get("hourly_cap", 8)
    if not INDEX_FILE.exists():
        return {"ok": True}
    now = _now_pt()
    cutoff_24h = now - timedelta(hours=24)
    cutoff_1h = now - timedelta(hours=1)
    n_24h = n_1h = 0
    try:
        with INDEX_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    ts = datetime.fromisoformat(rec.get("started_at", ""))
                    if ts >= cutoff_24h:
                        n_24h += 1
                    if ts >= cutoff_1h:
                        n_1h += 1
                except Exception:
                    continue
    except Exception:
        return {"ok": True}
    if n_1h >= hourly:
        return {"ok": False, "reason": f"hourly cap reached ({n_1h}/{hourly}); cool down"}
    if n_24h >= daily:
        return {"ok": False, "reason": f"daily cap reached ({n_24h}/{daily}); resets midnight"}
    return {"ok": True, "n_1h": n_1h, "n_24h": n_24h, "hourly_cap": hourly, "daily_cap": daily}


# ════════════════════════════════════════════════════════════════
# CLI DETECTION — verify claude + gh are on PATH and authed
# ════════════════════════════════════════════════════════════════

def claude_status() -> dict:
    """Health check: are gh + claude CLI installed and authenticated?"""
    out = {"ok": True, "claude": {}, "gh": {}, "config": {}, "caps": {}}
    # claude
    claude_path = shutil.which("claude")
    # Phase 2A.28: Windows npm PATH fallback — claude may not be on process PATH
    if not claude_path:
        for _fb in [
            r"C:\Users\alexb\AppData\Roaming\npm\claude.cmd",
            r"C:\Users\alexb\AppData\Roaming\npm\claude",
            os.path.join(os.path.expanduser("~"), "AppData", "Roaming", "npm", "claude.cmd"),
            os.path.join(os.path.expanduser("~"), "AppData", "Roaming", "npm", "claude"),
        ]:
            if os.path.exists(_fb):
                claude_path = _fb
                log(f"[claude] PATH fallback: {_fb}")
                break
    out["claude"]["path"] = claude_path
    out["claude"]["installed"] = bool(claude_path)
    if claude_path:
        try:
            # Phase 2A.27 fix: explicit utf-8 to prevent cp1252 reader-thread crashes
            r = subprocess.run([claude_path, "--version"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=5, creationflags=NO_WINDOW, startupinfo=_hidden_si())
            out["claude"]["version"] = (r.stdout or r.stderr).strip()[:200]
        except Exception as e:
            out["claude"]["version_error"] = str(e)
    else:
        out["ok"] = False
    # gh
    gh_path = shutil.which("gh")
    out["gh"]["path"] = gh_path
    out["gh"]["installed"] = bool(gh_path)
    if gh_path:
        try:
            # Phase 2A.27 fix: gh auth status returns ✓ checkmarks which crash
            # cp1252 reader thread. Explicit utf-8 + errors=replace eliminates
            # the recurring UnicodeDecodeError observed in production today.
            r = subprocess.run([gh_path, "auth", "status"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=5, creationflags=NO_WINDOW, startupinfo=_hidden_si())
            output = (r.stdout or "") + (r.stderr or "")
            out["gh"]["authed"] = "Logged in" in output or "✓" in output
            out["gh"]["status_excerpt"] = output[:300]
        except Exception as e:
            out["gh"]["status_error"] = str(e)
    # config + caps
    out["config"] = _load_config()
    out["caps"] = _check_caps()
    # repos
    out["repos"] = {}
    for name, info in REPO_REGISTRY.items():
        p = Path(info["path"])
        out["repos"][name] = {"path": str(p), "exists": p.exists()}
    return out


# ════════════════════════════════════════════════════════════════
# SPEC ENRICHMENT — make Claude Code start hot, not cold
# ════════════════════════════════════════════════════════════════

def _gather_recent_log_excerpt(n: int = 80) -> str:
    """Pull the tail of iron_mind_v6.log if it exists. Helps Claude diagnose
    self-bugs without asking. Capped at ~3000 chars."""
    log_file = BASE_DIR / "iron_mind_v6.log"
    if not log_file.exists():
        return "(no log file at " + str(log_file) + ")"
    try:
        # Read tail in a memory-friendly way
        with log_file.open("r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        tail = "".join(lines[-n:])
        return tail[-3000:]
    except Exception as e:
        return f"(log read failed: {e})"


def _gather_git_state(workdir: str) -> dict:
    """Capture git state so Claude knows what's already in flight."""
    out = {"workdir": workdir}
    if not Path(workdir).exists():
        out["error"] = "workdir does not exist"
        return out
    try:
        # Phase 2A.26 — utf-8-safe so non-ASCII glyphs in commit messages
        # (em-dashes, smart quotes, emoji) survive the dispatch prompt instead
        # of arriving at the engineer as cp1252 mojibake.
        b = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                           cwd=workdir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=5,
                           creationflags=NO_WINDOW, startupinfo=_hidden_si())
        out["branch"] = (b.stdout or "").strip() or "unknown"
        s = subprocess.run(["git", "status", "--short"],
                           cwd=workdir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=5,
                           creationflags=NO_WINDOW, startupinfo=_hidden_si())
        out["dirty_files"] = (s.stdout or "").strip()[:1000]
        l = subprocess.run(["git", "log", "-5", "--oneline"],
                           cwd=workdir, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=5,
                           creationflags=NO_WINDOW, startupinfo=_hidden_si())
        out["last_5_commits"] = (l.stdout or "").strip()[:1000]
    except Exception as e:
        out["error"] = str(e)
    return out


def _classify_task(task: str) -> str:
    """Cheap heuristic classifier. Used to pick allowed_tools default.
    Order matters: more-specific patterns first."""
    t = task.lower()
    # Schema first — schema migrations override generic "fix" language
    if any(k in t for k in ["schema migration", "migration", "alter table", "add column",
                             "drop column", "rename column"]):
        return "schema"
    # Investigate / diagnose — read-only intent
    if any(k in t for k in ["investigate", "look into", "why is", "why does", "find out",
                             "diagnose", "root cause", "trace back"]):
        return "investigate"
    # Test-only — narrow to phrases that are clearly about test code, not "test the X"
    if any(k in t for k in ["add a test", "add tests", "write a test", "write tests",
                             "pytest", "smoke test", "fix the test", "fix tests"]):
        return "test_only"
    # Refactor
    if any(k in t for k in ["refactor", "clean up the code", "reorganize", "extract method",
                             "split the file"]):
        return "refactor"
    # Features
    if any(k in t for k in ["add feature", "implement", "build a", "new endpoint",
                             "new tool", "new column"]):
        return "feature"
    # Bug fix — the most common path
    if any(k in t for k in ["fix", "bug", "broken", "failing", "crashing", "crashes",
                             "regression", "stack trace", "exception", "raises an error"]):
        return "bug_fix"
    return "bug_fix"  # safe default


def build_engineering_prompt(task: str, repo_info: dict, *,
                              extra_context: str = "",
                              include_self_log: bool = False,
                              bridge_token: str | None = None) -> str:
    """Assemble the full prompt that gets handed to Claude Code.
    This is THE prompt — make it fierce. Claude Code is staffing this task as
    a senior engineer, not as a chatty assistant."""

    workdir = repo_info["path"]
    git_state = _gather_git_state(workdir)
    iron_mind_path = str(BASE_DIR)
    cli_path = str(BASE_DIR / "iron_mind_cli.py")
    auto_pr = repo_info.get("auto_pr", False)
    test_cmd = repo_info.get("test_cmd") or "pytest -x --tb=short"
    self_edit_warning = repo_info.get("self_edit_warning", False)
    github_slug = repo_info.get("github_slug")

    self_log_block = ""
    if include_self_log:
        self_log_block = (
            "═══ IRON MIND RUNTIME LOG (last 80 lines) ═══\n"
            f"{_gather_recent_log_excerpt(80)}\n\n"
        )

    bridge_block = ""
    if bridge_token:
        bridge_block = (
            "═══ IRON MIND BRIDGE — CALL BACK INTO LIVE TOOLS ═══\n"
            "You can query Iron Mind's live tools (Outlook, Supabase, CRM, "
            "calendar, recent logs) mid-task. The bridge CLI is:\n"
            f"  python \"{cli_path}\" <tool_name> --args '<json_args>' --token {bridge_token}\n"
            "Examples:\n"
            f"  python \"{cli_path}\" list_tools\n"
            f"  python \"{cli_path}\" supa_get --args '{{\"table\":\"estimates\",\"filters\":{{\"id\":\"eq.X\"}},\"select\":\"*\"}}' --token {bridge_token}\n"
            f"  python \"{cli_path}\" tg_send_alex --args '{{\"text\":\"Engineering update: ...\"}}' --token {bridge_token}\n"
            f"  python \"{cli_path}\" get_recent_log_lines --args '{{\"n\":120}}' --token {bridge_token}\n"
            "Use these for context-gathering — do NOT use them as a substitute "
            "for reading the codebase.\n\n"
        )

    pr_block = ""
    if auto_pr and github_slug:
        pr_block = (
            "═══ DELIVERY: GITHUB PR (REQUIRED) ═══\n"
            f"GitHub slug: {github_slug}\n"
            "After you finish editing AND tests pass:\n"
            "  1. git checkout -b <branch> (e.g. fix/email-threading)\n"
            "  2. git add -A && git commit -m \"<conventional commit>\"\n"
            "  3. git push -u origin <branch>\n"
            "  4. gh pr create --title \"...\" --body \"...\" --label engineering\n"
            "Do NOT push to main directly. Do NOT open a PR if tests fail.\n"
            "PR body MUST include:\n"
            "  - Problem (what was broken)\n"
            "  - Root cause (why)\n"
            "  - Fix (what changed)\n"
            "  - Test plan (how you verified)\n"
            "  - Rollback (how to revert if it breaks prod)\n\n"
        )
    else:
        # Phase 2A.26 — root-cause fix for the engineer skip-commit failure
        # mode. The previous wording told the engineer "Do NOT git commit"
        # which directly contradicted the MANDATORY POST-TASK PROTOCOL above,
        # so the engineer obeyed the diff-only block, the protocol's commit
        # check failed, and the post-engineer verifier overrode ok=true →
        # ok=false ("engineer_skipped_commit"). The protocol is non-
        # negotiable: a local commit MUST land. DIFF-ONLY means no remote
        # push and no PR — it does NOT mean no commit.
        pr_block = (
            "═══ DELIVERY: LOCAL DIFF ONLY ═══\n"
            "This repo is in DIFF-ONLY mode (auto_pr=False or no GitHub slug).\n"
            "Make the edits in place. You MUST still create a local git\n"
            "commit per the MANDATORY POST-TASK PROTOCOL above — the\n"
            "post-engineer verifier checks `git log -1` and `git status` and\n"
            "will fail the task with engineer_skipped_commit if no fresh\n"
            "commit lands. Do NOT git push; do NOT open a PR. Alex reviews\n"
            "the local commit before any push or PR.\n"
            "If you're editing iron_mind_*.py, keep changes minimal and surgical —\n"
            "the launcher's pre-flight syntax check is the only safety net.\n\n"
        )

    self_edit_block = ""
    if self_edit_warning:
        self_edit_block = (
            "═══ SELF-EDIT WARNING ═══\n"
            "You are editing Iron Mind itself. Iron Mind is a live process; this\n"
            "edit will only take effect on next launcher restart. RULES:\n"
            "  1. NEVER break import-time. The launcher will refuse to boot.\n"
            "  2. Run `python -m py_compile <file>` after every edit.\n"
            "  3. Add a test or smoke-check if changing tool dispatch logic.\n"
            "  4. Do NOT add new dependencies without an install_iron_mind.ps1 update.\n"
            "  5. Never delete data/*.json — those are Alex's runtime state.\n\n"
        )

    return f"""You are the senior engineer Iron Mind dispatched to handle this task.
Iron Mind is the orchestrator (Gemini-powered) and your direct manager. Alex
is the user. Your work will be reported back to Alex via Telegram once you're
done.

═══ TASK ═══
{task}

═══ REPO ═══
Name: {repo_info.get("name", "?")}
Description: {repo_info.get("description", "")}
Working directory: {workdir}
Git state:
{json.dumps(git_state, indent=2)}

{self_log_block}{extra_context}═══ ENGINEERING DISCIPLINE ═══
1. PLAN FIRST. Use TodoWrite to lay out the steps before editing.
2. READ THE CODEBASE. Use Read/Grep/Glob to understand the actual code, not
   what you assume it does.
3. SIMPLEST CHANGE THAT FIXES IT. No drive-by refactors. No "while I'm here".
4. ROOT CAUSE > SYMPTOM. If a test is masking the bug, fix the bug, not the
   test.
5. TESTS MUST PASS. Run `{test_cmd}` (or the project's actual test command).
   If you can't make tests pass, do NOT open a PR — surface why instead.
6. NO SECRETS IN COMMITS. Never commit .env, API keys, tokens, or
   credentials.
7. HONESTY > CONFIDENCE. If you didn't actually verify something, say so.
   Don't paper over uncertainty.

MANDATORY POST-TASK PROTOCOL:
1. Before reporting OK, commit changes. On POSIX shells: `git add -A && git commit -m "<descriptive msg>"`. On Windows PowerShell 5.1 (the default `&&` is NOT supported): run them as two separate Bash tool calls OR chain with `;` and `if ($?) {{ ... }}`. Either way, BOTH the add and the commit MUST run before you report OK.
2. Run: `git log --oneline -1` — paste the raw output (with the new commit hash) in your report.
3. Run: `git status` — must show "nothing to commit, working tree clean" — paste raw output. If the tree is still dirty, the commit did NOT land — fix and re-commit.
4. EVERY verification claim MUST be paired with raw command output verbatim in fenced blocks. Required phrasing: "Ran: <cmd>. Output:" followed by raw paste. Forbidden: "verified", "confirmed", "all checks passed" without raw output. Hallucinated verification = automatic task failure.
5. If a command was not run, state "NOT RUN" — never invent results.
6. If commit fails, STOP and report verbatim. Never OK without commit landed.
7. Windows shell awareness. The runtime is Windows + PowerShell 5.1. Use the Bash tool for git/python/pytest (it's available on this box and gives POSIX-style chaining). Use PowerShell only for genuinely Windows-only ops (taskkill, Get-Service, registry, .ps1 scripts). Do NOT pipe `&&` inside a single PowerShell invocation — split into two calls.

{bridge_block}{pr_block}{self_edit_block}═══ FINAL OUTPUT (REQUIRED) ═══
End your work with a single JSON object on its own line, prefixed with
`IRON_MIND_RESULT:`. Like this exactly:

IRON_MIND_RESULT: {{"ok": true, "summary": "...", "files_changed": ["..."], "tests_passed": true, "pr_url": "https://...", "branch": "fix/...", "rollback": "..."}}

Required fields:
  - ok (bool): did you accomplish the task?
  - summary (str): 2-4 sentences on what you did and why
  - files_changed (list[str]): paths relative to repo root
  - tests_passed (bool|null): null if no tests run; true/false otherwise
  - pr_url (str|null): the PR you opened, or null
  - branch (str|null): the branch you used, or null
  - rollback (str): one sentence on how to revert if this breaks prod

If you got blocked or couldn't finish, set ok=false and put the blocker in
summary. Do not invent a PR URL.

GO. Be precise. Be elegant. Ship something Alex will be proud of."""


# ════════════════════════════════════════════════════════════════
# CLAUDE CODE SPAWN
# ════════════════════════════════════════════════════════════════

class _ClaudeRunResult:
    """Mutable holder collected during streaming. Converted to dict at end."""
    def __init__(self, invocation_id: str):
        self.invocation_id = invocation_id
        self.stream_events: list = []
        self.tool_uses: list = []
        self.assistant_text_chunks: list = []
        self.final_text: str = ""
        self.iron_mind_result: dict | None = None
        self.session_id: str | None = None
        self.exit_code: int | None = None
        self.stderr_excerpt: str = ""
        self.stdout_total_bytes: int = 0
        self.duration_sec: float = 0.0


def _parse_iron_mind_result(text: str) -> dict | None:
    """Find the IRON_MIND_RESULT: <json> tag in Claude's final output."""
    if not text:
        return None
    m = re.search(r"IRON_MIND_RESULT:\s*(\{.*\})", text, re.DOTALL)
    if not m:
        return None
    raw = m.group(1)
    # Trim to balanced braces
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


def _stream_reader(pipe, on_line: Callable[[str], None]):
    """Background thread: read lines from a subprocess pipe."""
    try:
        for line in iter(pipe.readline, ""):
            if not line:
                break
            on_line(line.rstrip("\n"))
    except Exception:
        pass
    finally:
        try:
            pipe.close()
        except Exception:
            pass


def _handle_stream_event(line: str, holder: _ClaudeRunResult,
                         tg_progress: Callable | None):
    """Parse a single stream-json event line. Best effort — falls back to
    treating the line as raw text if it's not JSON."""
    holder.stdout_total_bytes += len(line)
    line = line.strip()
    if not line:
        return
    if line.startswith("{"):
        try:
            ev = json.loads(line)
        except Exception:
            holder.assistant_text_chunks.append(line)
            return
        holder.stream_events.append(ev)
        et = ev.get("type")
        if et == "system" and ev.get("subtype") == "init":
            holder.session_id = ev.get("session_id")
        elif et == "assistant":
            msg = ev.get("message") or {}
            for blk in msg.get("content", []) or []:
                bt = blk.get("type")
                if bt == "text":
                    holder.assistant_text_chunks.append(blk.get("text", ""))
                elif bt == "tool_use":
                    holder.tool_uses.append({
                        "name": blk.get("name"),
                        "input_keys": list((blk.get("input") or {}).keys())[:12],
                        "ts": _now_pt().isoformat(timespec="seconds"),
                    })
                    if tg_progress:
                        try:
                            tg_progress(f"[claude] {blk.get('name')}")
                        except Exception:
                            pass
        elif et == "result":
            holder.final_text = ev.get("result") or ev.get("text") or ""
            if not holder.session_id:
                holder.session_id = ev.get("session_id")
    else:
        # Plain text fallback (--output-format text mode)
        holder.assistant_text_chunks.append(line)


# ════════════════════════════════════════════════════════════════
# DISPATCH DEDUPE — hardened: in-flight lock + 30-min completion window
# ════════════════════════════════════════════════════════════════
# Catches duplicate engineer dispatches at three layers:
#   (1) IN-FLIGHT LOCK: if same fingerprint is currently running, refuse.
#       Catches Telegram-split chunks that arrive in different polls
#       separated by a long agent_chat — chunk2's dispatch finds chunk1's
#       still in-flight and bails immediately.
#   (2) COMPLETION-TRACKED WINDOW: dispatch entry persists for 30 min after
#       the FIRST dispatch COMPLETES (not after it started). So a 12-min
#       engineer run + chunk2 arriving 1 min later = 13 min after start
#       = STILL within the 30-min completion window = dedupe fires.
#   (3) FINGERPRINT: same repo + same first 200 chars of task + same class
#       hashes identical, regardless of when chunks of a split message
#       arrive at the listener.
import hashlib as _hashlib_eng
import re as _re_eng
import threading as _threading_eng
_RECENT_ENGINEER_DISPATCHES: list = []  # (start_ts, end_ts_or_None, fingerprint, invocation_id)
_ENGINEER_DEDUPE_LOCK = _threading_eng.Lock()
ENGINEER_DEDUPE_COMPLETION_WINDOW_SEC = 1800  # 30 min after completion
# An in-flight (end_ts=None) entry older than this is a DEAD dispatch, not a
# running one -- the process crashed, was killed, or the function exited via an
# uncaught exception before marking end/drop. The promised "finally" that would
# resolve every exit path was never installed, so round-7 enumerated the known
# early-RETURNs; this ceiling is the structural backstop that self-heals ANY
# path it couldn't enumerate (exceptions in prompt-build / auth-inject / spawn,
# a hard process crash mid-run, future unannotated returns). 4h is far above the
# worst legitimate dispatch: a full 2-retry commit-hook chain at the 15-min
# default timeout is ~45 min, so a real run can never reach this. (stress round 8)
_IN_FLIGHT_STALE_CEILING_SEC = 4 * 3600


def _canonical_fingerprint(task: str, repo: str) -> str:
    """Phase 2A.7.1 — canonical fingerprint that survives whitespace,
    paraphrasing, and benign reformatting. Two dispatches that touch the
    same .py files and reference the same phase/step markers produce the
    same hash even when the surrounding prose differs."""
    task = task or ""
    repo = repo or ""
    lower = task.lower()
    files = sorted(set(_re_eng.findall(r'[a-z_]+\.py|/[a-z_/]+', lower)))
    markers = sorted(set(_re_eng.findall(
        r'phase\s+\d+[a-z]?\.?\d*|step\s+\d+', lower)))
    head = _re_eng.sub(r'\s+', ' ', task[:200].lower().strip())
    canonical = f"{repo}|{','.join(files)}|{','.join(markers)}|{head}"
    return _hashlib_eng.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()[:16]


def _check_recent_engineer_dispatch(fingerprint: str, current_id: str) -> dict | None:
    """Three-layer dedupe check. Returns prior dispatch info if blocked,
    None if cleared to proceed."""
    now = time.time()
    with _ENGINEER_DEDUPE_LOCK:
        # Prune entries. Keep: (a) in-flight entries young enough to still be a
        # live run, or (b) completed entries inside the 30-min window. Reap
        # in-flight entries older than the stale ceiling -- they are dead
        # dispatches (crash / kill / uncaught exception before end/drop) and
        # keeping them forever is exactly what wedges a fingerprint permanently.
        _RECENT_ENGINEER_DISPATCHES[:] = [
            s for s in _RECENT_ENGINEER_DISPATCHES
            if (s[1] is None and (now - s[0]) < _IN_FLIGHT_STALE_CEILING_SEC)
            or (s[1] is not None and (now - s[1]) < ENGINEER_DEDUPE_COMPLETION_WINDOW_SEC)
        ]
        for start_ts, end_ts, fp, iid in _RECENT_ENGINEER_DISPATCHES:
            if fp != fingerprint or iid == current_id:
                continue
            if end_ts is None:
                # In-flight — definitely a duplicate
                return {"invocation_id": iid,
                        "status": "in_flight",
                        "started_age_sec": int(now - start_ts),
                        "reason": (f"prior dispatch {iid} still running "
                                   f"({int(now - start_ts)}s in)")}
            # Completed but within window
            return {"invocation_id": iid,
                    "status": "recently_completed",
                    "started_age_sec": int(now - start_ts),
                    "completed_age_sec": int(now - end_ts),
                    "reason": (f"prior dispatch {iid} completed "
                               f"{int(now - end_ts)}s ago (within 30-min "
                               f"window)")}
    return None


def _record_engineer_dispatch_start(fingerprint: str, invocation_id: str) -> None:
    """Append an in-flight entry to the dedupe registry."""
    with _ENGINEER_DEDUPE_LOCK:
        _RECENT_ENGINEER_DISPATCHES.append(
            (time.time(), None, fingerprint, invocation_id)
        )


def _record_engineer_dispatch_end(invocation_id: str) -> None:
    """Mark an in-flight dispatch as completed by setting its end_ts."""
    now = time.time()
    with _ENGINEER_DEDUPE_LOCK:
        for i, (start_ts, end_ts, fp, iid) in enumerate(_RECENT_ENGINEER_DISPATCHES):
            if iid == invocation_id and end_ts is None:
                _RECENT_ENGINEER_DISPATCHES[i] = (start_ts, now, fp, iid)
                return


def _drop_engineer_dispatch(invocation_id: str) -> None:
    """Remove a dispatch entry entirely -- used when the engineer NEVER RAN
    (rate cap, CLI missing, spawn/stdin failure). Marking such a dispatch
    'completed' would occupy the 30-min dedupe window and silently skip a
    legitimate immediate retry, which reads to the operator as the same
    'dispatched but never runs' failure. No work happened, so leave no
    dedupe footprint at all (2026-06-15 stress round 7)."""
    with _ENGINEER_DEDUPE_LOCK:
        _RECENT_ENGINEER_DISPATCHES[:] = [
            s for s in _RECENT_ENGINEER_DISPATCHES if s[3] != invocation_id
        ]


def _resolve_claude_executable() -> str:
    """Return the FULL path to the claude executable so subprocess.Popen on
    Windows can find it. shutil.which() honors PATHEXT (.cmd/.bat) but
    Popen with shell=False does NOT auto-append extensions when given a
    bare 'claude'. Result: shutil.which finds claude.cmd from npm global,
    but Popen(['claude', ...]) returns FileNotFoundError. Resolve once."""
    full = shutil.which("claude")
    if full:
        return full
    # Common fallbacks on Windows when shutil.which misses
    candidates = [
        os.path.expandvars(r"%APPDATA%\npm\claude.cmd"),
        os.path.expandvars(r"%APPDATA%\npm\claude.ps1"),
        os.path.expandvars(r"%APPDATA%\npm\claude"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return "claude"  # last resort; will FileNotFoundError with a clear message


# Phase 2A.20 revert (2026-05-11) — Iron Mind runs `claude` exclusively
# under the Anthropic Max plan OAuth session at ~/.claude/. The API-key
# fallback was ripped out to keep marginal Anthropic cost at zero. This
# helper now just disables non-essential CLI traffic for the subprocess
# (telemetry / background OAuth probes) so a healthy session is the only
# moving part; staleness is detected by probe_cc_oauth_health(), not
# papered over with a second auth path.
# Env vars that would put the headless `claude -p` on METERED / redirected API
# usage instead of the $0 Max-plan OAuth subscription. STRIPPED on every spawn so
# a stray key (system env, an inherited shell var, a future .env line) can NEVER
# bill Iron Mind. Max plan only, by construction -- not by hope.
_BILLABLE_LLM_ENV = (
    "ANTHROPIC_API_KEY",        # metered Anthropic API key -> per-token billing
    "ANTHROPIC_AUTH_TOKEN",     # alt API auth -> billing
    "ANTHROPIC_BASE_URL",       # redirects the CLI off the Max OAuth endpoint
    "ANTHROPIC_CUSTOM_HEADERS",
    "CLAUDE_CODE_USE_BEDROCK",  # routes to AWS Bedrock (billed)
    "CLAUDE_CODE_USE_VERTEX",   # routes to GCP Vertex (billed)
)


def _local_oauth_token() -> str:
    """Long-lived Max-plan OAuth token from `claude setup-token`, read from env
    CLAUDE_CODE_OAUTH_TOKEN or the gitignored secrets.local.json
    ('claude_code_oauth_token'). This is the SUBSCRIPTION token (Max plan, $0
    marginal) — NOT a metered API key — so it keeps the headless brain
    authenticated WITHOUT the interactive-login token in ~/.claude/.credentials.json
    that silently expires/gets-revoked (the 401 'couldn't reach the Opus brain'
    failure). Fail-closed: returns '' if not provisioned."""
    import json as _json
    tok = (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        with open(os.path.join(BASE_DIR, "secrets.local.json"), encoding="utf-8") as f:
            return str(_json.load(f).get("claude_code_oauth_token") or "").strip()
    except Exception:
        return ""


def _inject_claude_auth(env: dict | None = None) -> dict:
    """Return a copy of env prepared for spawning the headless `claude` CLI.

    Iron Mind runs on the Max-plan OAuth subscription ONLY ($0 marginal cost).
    We inject NO API key AND we STRIP every var that could bill or redirect the
    CLI off the subscription (ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL / Bedrock /
    Vertex / ...). So even if such a var leaks into the environment, the spawned
    claude -p physically cannot run on metered API. Sets
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 so background telemetry / OAuth
    probes can't add latency to short-lived dispatches.

    If a long-lived Max-plan OAuth token is provisioned (secrets.local.json
    'claude_code_oauth_token', from `claude setup-token`), inject it as
    CLAUDE_CODE_OAUTH_TOKEN so the brain survives the interactive-login token
    expiring/being revoked — the recurring 401 brain-down. Still Max-plan OAuth,
    still $0; it's the subscription token, not a metered key."""
    out = dict(env) if env is not None else os.environ.copy()
    for _k in _BILLABLE_LLM_ENV:
        out.pop(_k, None)
    out.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    _tok = _local_oauth_token()
    if _tok:
        out["CLAUDE_CODE_OAUTH_TOKEN"] = _tok
    return out


def headless_auth_smoke_test(timeout_sec: int = 30) -> dict:
    """Boot-time probe: run `claude --print "ping"` with the headless env
    and verify (a) the subprocess exits within timeout, (b) the exit code
    is 0, (c) stderr does NOT contain any AUTH_PROMPT_PATTERNS marker
    (browser, oauth, sign-in, etc.). Returns
    {ok, reason, stderr_excerpt, duration_sec, auth_marker_hit}.

    Designed to be called once at launcher boot and the result piped to
    Telegram so Alex sees an OAuth regression IMMEDIATELY instead of
    discovering it the next time he asks for engineering work. Returns
    a structured dict — callers wanting a simple bool should call
    probe_cc_oauth_health() instead, which also handles event-logging,
    Telegram alerting, and degraded-state signaling."""
    started = time.time()
    out: dict = {"ok": False, "reason": "", "stderr_excerpt": "",
                 "duration_sec": 0.0, "auth_marker_hit": False}
    claude_path = _resolve_claude_executable()
    if not (shutil.which("claude") or os.path.isfile(claude_path)):
        out["reason"] = "claude CLI not on PATH"
        out["duration_sec"] = round(time.time() - started, 2)
        return out
    env = _inject_claude_auth()
    cmd = [claude_path, "--print", "--dangerously-skip-permissions",
           "--input-format", "text"]
    try:
        proc = subprocess.run(
            cmd, input="respond with exactly: PONG",
            capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=timeout_sec, env=env, cwd=str(BASE_DIR),
            creationflags=NO_WINDOW, startupinfo=_hidden_si(),
        )
    except subprocess.TimeoutExpired:
        out["reason"] = (f"timeout after {timeout_sec}s — likely interactive "
                         f"OAuth stall. Refresh the Max session by running "
                         f"`claude` in a terminal and completing the browser "
                         f"login.")
        out["duration_sec"] = round(time.time() - started, 2)
        return out
    except FileNotFoundError as e:
        out["reason"] = f"claude not invocable: {e}"
        out["duration_sec"] = round(time.time() - started, 2)
        return out
    except Exception as e:
        out["reason"] = f"subprocess.run failed: {e}"
        out["duration_sec"] = round(time.time() - started, 2)
        return out
    out["duration_sec"] = round(time.time() - started, 2)
    stderr = (proc.stderr or "")[-800:]
    out["stderr_excerpt"] = stderr
    low_stderr = stderr.lower()
    marker = next((m for m in AUTH_PROMPT_PATTERNS if m in low_stderr), None)
    if marker:
        out["auth_marker_hit"] = True
        out["reason"] = (f"OAuth prompt marker '{marker}' in stderr — Max "
                         f"plan session is stale. Refresh by running "
                         f"`claude` interactively and re-logging in.")
        return out
    if proc.returncode != 0:
        out["reason"] = (f"exit {proc.returncode}: "
                         f"{stderr.strip()[:200] or '(empty stderr)'}")
        return out
    text = (proc.stdout or "").strip()
    if not text:
        out["reason"] = "empty stdout — subprocess ran but produced no text"
        return out
    out["ok"] = True
    out["reason"] = "ok"
    out["stdout_excerpt"] = text[:200]
    return out


def _log_cc_auth_event(*, ok: bool, reason: str, source: str,
                       duration_sec: float = 0.0,
                       auth_marker_hit: bool = False,
                       stderr_excerpt: str = "") -> None:
    """Append a JSONL event row to data/cc_auth_events.jsonl. Best-effort;
    swallows any I/O exception so the probe itself never raises."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": _now_pt().isoformat(timespec="seconds"),
            "source": source,
            "ok": bool(ok),
            "reason": (reason or "")[:400],
            "auth_marker_hit": bool(auth_marker_hit),
            "duration_sec": round(float(duration_sec or 0.0), 2),
            "stderr_excerpt": (stderr_excerpt or "")[-400:],
        }
        with CC_AUTH_EVENTS_F.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        try:
            _LOG(f"[CC-OAUTH] event log write failed (non-fatal): {e}")
        except Exception:
            pass


def probe_cc_oauth_health(timeout_sec: int = 30, *,
                          source: str = "manual",
                          alert: bool = True,
                          signal_health_monitor: bool = True) -> bool:
    """Synthetic ping probe for the `claude` CLI's Max-plan OAuth session.
    Returns True iff the CLI responded without surfacing an auth prompt.

    On failure (timeout, non-zero exit with auth marker, or stderr-side
    auth marker): the subprocess has already been killed by subprocess.run's
    timeout path (or exited on its own); we append a row to
    data/cc_auth_events.jsonl, ping Alex on Telegram (if alert=True and
    tg_send is wired), and signal the health monitor to mark claude_auth
    DEGRADED so Tier.STRATEGIC dispatch routes through the Gemini Pro
    fallback chain until OAuth recovers.

    `source` annotates the log/alert ("boot", "weekly", "monitor", etc.).
    Iron Mind uses Max plan OAuth ONLY — there is no API-key fallback.
    """
    smoke = headless_auth_smoke_test(timeout_sec=timeout_sec)
    ok = bool(smoke.get("ok"))
    reason = smoke.get("reason", "")
    auth_marker_hit = bool(smoke.get("auth_marker_hit"))
    duration_sec = float(smoke.get("duration_sec") or 0.0)
    stderr_excerpt = smoke.get("stderr_excerpt", "")

    _log_cc_auth_event(
        ok=ok, reason=reason, source=source,
        duration_sec=duration_sec,
        auth_marker_hit=auth_marker_hit,
        stderr_excerpt=stderr_excerpt,
    )

    if ok:
        # Healthy — clear the claude_auth trigger if it was set.
        if signal_health_monitor:
            try:
                import iron_mind_health_monitor as _HM
                _HM.report_claude_auth(ok=True)
            except Exception:
                pass
        return True

    # Failed — degrade STRATEGIC tier and ping Alex.
    _LOG(f"[CC-OAUTH] probe FAIL ({source}): {reason[:200]}")
    if alert and _TG_SEND is not None:
        try:
            _TG_SEND(
                f"[cc-oauth] {source} probe FAILED. "
                f"Max plan session likely stale: {reason[:240]}. "
                f"Tier.STRATEGIC routing to Gemini Pro until you "
                f"refresh by running `claude` in a terminal and "
                f"re-completing the browser login."
            )
        except Exception:
            pass
    if signal_health_monitor:
        try:
            import iron_mind_health_monitor as _HM
            _HM.report_claude_auth(ok=False,
                                   reason=(reason or "oauth probe failed"))
        except Exception:
            pass
    return False


def _build_claude_command(task_prompt: str, allowed_tools: list[str],
                           stream_mode: bool, model: str | None,
                           extra_args: list[str]) -> list[str]:
    """Build the argv for the claude subprocess. The prompt is NOT included
    in argv -- it is piped to stdin in claude_engineer() to bypass Windows
    cmd.exe's 8191-char per-arg limit. Stream-JSON mode for structured
    parsing, plain --print as a fallback."""
    cmd = [_resolve_claude_executable(), "--print"]
    if stream_mode:
        cmd += ["--output-format", "stream-json", "--verbose", "--input-format", "text"]
    cmd += ["--dangerously-skip-permissions"]
    if allowed_tools:
        cmd += ["--allowedTools", ",".join(allowed_tools)]
    if model:
        cmd += ["--model", model]
    if extra_args:
        cmd += list(extra_args)
    # NOTE: task_prompt is NOT appended -- it goes to stdin instead.
    return cmd


# ════════════════════════════════════════════════════════════════
# Phase 2A.14 FIX 4 — Verification-count enforcement (commit hook v2).
# Parses the dispatch body for `═══ VERIFICATION (raw output, all N) ═══`
# and enforces that the engineer surfaced N distinct raw-output blocks in
# its final report. A "raw-output block" is either a fenced code block
# (```...```) or a numbered "1. <cmd>" line followed by a fenced block —
# we count fenced blocks since that's the unambiguous artifact the
# MANDATORY POST-TASK PROTOCOL requires ("Required phrasing: 'Ran: <cmd>.
# Output:' followed by raw paste").
# ════════════════════════════════════════════════════════════════

_VERIFICATION_COUNT_RE = re.compile(
    r"═══\s*VERIFICATION\s*\(raw output,\s*all\s*(\d+)\)\s*═══",
    re.IGNORECASE,
)


def _verify_engineer_verification_count(*, dispatch_body: str,
                                         engineer_report: str) -> dict:
    """Returns {ok, required, surfaced, reason}. Fails-open with ok=True
    when the dispatch body has no VERIFICATION header (older dispatches
    that predate the convention)."""
    out = {"ok": True, "required": 0, "surfaced": 0}
    if not dispatch_body or not engineer_report:
        return out
    m = _VERIFICATION_COUNT_RE.search(dispatch_body)
    if not m:
        return out
    try:
        required = int(m.group(1))
    except (TypeError, ValueError):
        return out
    if required <= 0:
        return out
    # Count fenced code blocks: every "```" toggles the fence; a complete
    # block is one open + one close, i.e. fence_count // 2.
    fence_count = engineer_report.count("```")
    surfaced = fence_count // 2
    out["required"] = required
    out["surfaced"] = surfaced
    if surfaced < required:
        out["ok"] = False
        out["reason"] = (
            f"Verification count mismatch: dispatch required {required}, "
            f"engineer surfaced {surfaced}."
        )
    return out


def _verify_post_engineer_commit(*, workdir: str,
                                  engineer_started_at: datetime) -> dict:
    """Phase 2A.9 FIX 1 — verify the engineer actually committed since the
    dispatch started. Three checks (all must pass): (1) git log -1 yields a
    HEAD commit timestamp >= engineer_started_at; (2) git status --porcelain
    is empty (no leftover unstaged/uncommitted changes). Returns
    {ok, head_hash, head_ts, started_ts, dirty, reason}.
    Fails-soft to ok=True only when git itself is unavailable (so non-git
    workdirs don't break the engineer flow)."""
    out = {"ok": False, "workdir": workdir,
           "started_ts": int(engineer_started_at.timestamp())}
    try:
        proc_log = subprocess.run(
            ["git", "log", "-1", "--format=%H|%ct"],
            cwd=workdir, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10,
            creationflags=NO_WINDOW, startupinfo=_hidden_si(),
        )
    except FileNotFoundError:
        # git not installed — fail-open with a note. Should never happen on
        # the dev box but we don't want to brick the engineer for it.
        return {"ok": True, "skipped": "git_not_installed"}
    except Exception as e:
        out["reason"] = f"git_log_error: {e}"
        return out

    if proc_log.returncode != 0:
        out["reason"] = (f"git_log_failed: rc={proc_log.returncode} "
                         f"stderr={(proc_log.stderr or '').strip()[:200]}")
        return out

    raw = (proc_log.stdout or "").strip()
    if "|" not in raw:
        out["reason"] = f"git_log_unparseable: {raw[:120]!r}"
        return out
    head_hash, head_ts_str = raw.split("|", 1)
    try:
        head_ts = int(head_ts_str.strip())
    except ValueError:
        out["reason"] = f"git_log_unparseable_ts: {head_ts_str!r}"
        return out
    out["head_hash"] = head_hash.strip()
    out["head_ts"] = head_ts

    if head_ts < out["started_ts"]:
        out["reason"] = (f"no new commit since dispatch start "
                         f"(head_ts={head_ts} < started_ts={out['started_ts']})")
        return out

    try:
        proc_st = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=workdir, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=10,
            creationflags=NO_WINDOW, startupinfo=_hidden_si(),
        )
    except Exception as e:
        out["reason"] = f"git_status_error: {e}"
        return out
    if proc_st.returncode != 0:
        out["reason"] = (f"git_status_failed: rc={proc_st.returncode} "
                         f"stderr={(proc_st.stderr or '').strip()[:200]}")
        return out
    dirty = (proc_st.stdout or "").strip()
    out["dirty"] = dirty
    if dirty:
        out["reason"] = (f"working tree dirty after engineer reported ok "
                         f"({len(dirty.splitlines())} entries)")
        return out

    out["ok"] = True
    return out


# Phase 2A.16 — Commit-hook v3. After a skip-commit / missing-hash failure
# claude_engineer can auto-redispatch up to N times with a stronger commit
# prompt. Per-task cap (carried via _commit_retry) prevents runaway respawns.
_COMMIT_REDISPATCH_MAX_RETRIES = 2

# Phase 2A.28 — NO-OP DETECTION. When the engineer correctly identifies that
# the dispatched work was ALREADY DONE in a prior session (e.g. "Phase 2A.X
# was already landed in commit ABCDEF from a prior session"), it returns
# ok=False because no new commit lands (the protocol expects new changes).
# The commit-hook v3 would then misread this as skip-commit → auto-redispatch
# → another no-op detection → another auto-redispatch → infinite duplicate
# dispatch loop until the retry cap is hit. Pattern observed today: V2, V3,
# 2A.26.2 all triggered 2-4× duplicate dispatches before the retry cap
# stopped them. The fix: if the engineer's final text contains a no-op
# signal, treat as ok=True with no_op=True and SKIP the commit-hook check
# (no commit is expected when no work was needed). Stops the loop cold.
_ENGINEER_NOOP_PATTERNS = (
    re.compile(r"\balready\s+landed\b", re.I),
    re.compile(r"\bprior\s+session\b", re.I),
    re.compile(r"\bfrom\s+a\s+prior\s+(run|session|dispatch|commit)\b", re.I),
    re.compile(r"\bphase\s+\S+\s+was\s+already\s+(complete|landed|shipped|deployed)\b", re.I),
    re.compile(r"\bno\s+(changes?\s+needed|work\s+needed|new\s+changes|action\s+required)\b", re.I),
    re.compile(r"\bcommit\s+[a-f0-9]{7,}\s+already\s+has\b", re.I),
    re.compile(r"\balready\s+(committed|merged|in\s+main|on\s+origin)\b", re.I),
    re.compile(r"\bidempotent\s+(no[\s\-]op|skip)\b", re.I),
)


def _detect_engineer_noop(final_text: str) -> dict | None:
    """Phase 2A.28 — return {pattern, excerpt} if engineer's final text
    indicates the dispatched work was already done in a prior session, else
    None. Caller uses this to override ok=false → ok=true with no_op=true,
    skipping the commit-hook check (no new commit expected on a no-op)."""
    if not final_text:
        return None
    for pat in _ENGINEER_NOOP_PATTERNS:
        m = pat.search(final_text)
        if m:
            start = max(0, m.start() - 60)
            end = min(len(final_text), m.end() + 100)
            return {"pattern": pat.pattern, "excerpt": final_text[start:end]}
    return None

ENGINEER_SKIPS_LOG = DATA_DIR / "engineer_skips.jsonl"


def _log_engineer_skip(record: dict) -> None:
    """Append-only audit trail of skip-commit / missing-hash failures.
    Phase 2A.16 — feeds the weekly self-improve loop so recurring skip-commit
    patterns surface as a tunable signal (which task classes skip most,
    whether retries land, etc.). Best-effort; never raises."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        record.setdefault("ts", _now_pt().isoformat(timespec="seconds"))
        with ENGINEER_SKIPS_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        _LOG(f"[ENGINEER] engineer_skips.jsonl write failed (non-fatal): {e}")


# Phase 2A.16 — Windows shell awareness. PowerShell 5.1 (the default on
# Alex's dev box) does NOT support `&&` / `||` pipeline chains, and `grep`
# is not on PATH. When dispatching shell commands into a Windows context
# we want to translate the most common POSIX idioms so engineer prompts /
# auto-generated commands degrade gracefully instead of erroring out.
#
# Conservative: we only translate the two idioms that cause real Iron Mind
# failures — `cmd1 && cmd2` → `cmd1; if ($?) { cmd2 }` and bare `grep` →
# `Select-String`. We leave quoting / pipe-of-pipes alone since those are
# the engineer's responsibility.




# ════════════════════════════════════════════════════════════════
# Phase 2A.17 — Engineer/Opus PRE-DISPATCH CONTRACT REVIEW.
#
# Before claude_engineer spawns a Sonnet engineer subprocess, we audit the
# outbound dispatch body for the failure modes that have repeatedly burned
# engineer minutes: file-existence violations, internal contradictions,
# missing risk tier, missing/mismatched verification count, and files-touched
# coherence. Two layers:
#
#   1. A fast deterministic heuristic catches the obvious dispatch-contract
#      violations (no RISK TIER block, no VERIFICATION block, etc.) without
#      paying for an Opus round-trip.
#   2. `claude_code_consult` then asks Opus to read the dispatch end-to-end
#      and return a structured verdict. Opus can catch semantic problems the
#      heuristic can't — "step 3 references a file that step 1 just deleted",
#      "files_touched lists 4 paths but the body only edits 2".
#
# Verdicts:
#   BLOCKER             — hard stop; dispatch refused, tg_send to Alex.
#   PROCEED_WITH_NOTES  — soft warning; tg_send the notes but proceed.
#   PROCEED             — clean, no notes worth surfacing.
#
# The contract review is best-effort. If Opus is unreachable (claude CLI
# missing, timeout, etc.) we fall back to the heuristic verdict instead of
# hard-blocking the engineer.
# ════════════════════════════════════════════════════════════════

@dataclass
class ReviewResult:
    """Structured verdict from `review_dispatch_contract`."""
    verdict: str                       # BLOCKER | PROCEED_WITH_NOTES | PROCEED
    notes: str = ""                    # human-readable summary
    findings: list = field(default_factory=list)  # list[str]
    source: str = "heuristic"          # heuristic | opus | opus_unavailable
    raw: str = ""                      # raw Opus response if any
    elapsed_sec: float = 0.0

    def to_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "notes": self.notes,
            "findings": list(self.findings),
            "source": self.source,
            "raw": self.raw[:2000] if self.raw else "",
            "elapsed_sec": round(self.elapsed_sec, 2),
        }


_DISPATCH_REVIEWER_PROMPT_TEMPLATE = (
    "You are a senior contract reviewer for Iron Mind dispatches headed to a "
    "Claude Code engineer subprocess. Your only job is to catch dispatch "
    "defects BEFORE the engineer burns time on broken instructions.\n"
    "\n"
    "Audit the dispatch body for these defects:\n"
    "  1. File-existence violations — does the body reference a file path "
    "that almost certainly doesn't exist (e.g. 'edit iron_mind_l3.py' when "
    "the project uses iron_mind_l4.py)?\n"
    "  2. Internal contradictions — does step 2 undo what step 1 says to do? "
    "Does the body claim 'no new files' then ask to 'create new_helper.py'?\n"
    "  3. Verification count integrity — if the body declares "
    "`VERIFICATION (raw output, all N)`, do the actual checks match N?\n"
    "  4. Risk tier presence — is a risk tier (LOW/MEDIUM/HIGH/CRITICAL) "
    "stated? Dispatches without an explicit risk tier are BLOCKER.\n"
    "  5. Files-touched coherence — if `Files touched` lists paths, does the "
    "body's instructions actually touch those exact files?\n"
    "\n"
    "Verdict rubric:\n"
    "  BLOCKER             — at least one defect makes the dispatch "
    "non-executable as written.\n"
    "  PROCEED_WITH_NOTES  — minor friction worth flagging but engineer can "
    "still ship.\n"
    "  PROCEED             — clean, ready to dispatch.\n"
    "\n"
    "Reply with EXACTLY this JSON object on a single line, prefixed "
    "`REVIEW_RESULT:` and nothing else after it:\n"
    "REVIEW_RESULT: {\"verdict\": \"BLOCKER|PROCEED_WITH_NOTES|PROCEED\", "
    "\"notes\": \"<one-paragraph summary>\", "
    "\"findings\": [\"<short bullet>\", ...]}\n"
    "\n"
    "═══ DISPATCH BODY UNDER REVIEW ═══\n"
    "{body}\n"
    "═══ END DISPATCH BODY ═══\n"
)


_RISK_TIER_RE = re.compile(
    r"\b(?:RISK[\s_-]*TIER|RISK)\s*[:=]\s*(LOW|MEDIUM|HIGH|CRITICAL)\b",
    re.IGNORECASE,
)
_NO_RISK_DECL_RE = re.compile(r"\bno\s+risk\s+tier\b", re.IGNORECASE)


def _dispatch_heuristic_check(body: str) -> ReviewResult:
    """Fast deterministic pre-screen. Catches the obvious dispatch-contract
    violations so we don't need Opus to tell us a dispatch has no risk tier.
    Returns a ReviewResult with source='heuristic'."""
    findings: list[str] = []
    body = body or ""

    # A positive "RISK TIER: <LEVEL>" declaration is the source of truth.
    # Only flag the failure-mode phrase when there's NO proper declaration --
    # otherwise the substring match false-positives on dispatches that merely
    # MENTION the phrase (quoting the gate's own error, naming the failure
    # mode in a context line, etc.) and the engineer never spawns. The live
    # 16:45 2026-06-16 Telegram-timeout was exactly this: dispatch declared
    # "RISK TIER: MEDIUM" yet was blocked because the body contained the
    # substring "no risk tier" elsewhere, the brain spent the rest of the
    # turn assuming the fix was running, and hit the 720s hard limit.
    if not _RISK_TIER_RE.search(body):
        if _NO_RISK_DECL_RE.search(body):
            findings.append("Dispatch explicitly states 'no risk tier present' — "
                            "every dispatch must declare LOW/MEDIUM/HIGH/CRITICAL.")
        else:
            findings.append("No RISK TIER (LOW/MEDIUM/HIGH/CRITICAL) declared. "
                            "Every dispatch must state risk before engineer spawn.")

    # Verification count integrity — if header says all N, count fenced
    # blocks (best-effort, mirrors _verify_engineer_verification_count).
    m = _VERIFICATION_COUNT_RE.search(body)
    if m:
        try:
            required = int(m.group(1))
        except (TypeError, ValueError):
            required = 0
        if required > 0:
            # Count "1. ", "2. " numbered verification entries inside the
            # VERIFICATION block. If fewer than required, that's a defect.
            after = body[m.end():]
            # Stop at the next ═══ header or end of body.
            next_section = re.search(r"\n═══", after)
            section = after[:next_section.start()] if next_section else after
            numbered = re.findall(r"^\s*(\d+)[\.\)]\s+", section, re.MULTILINE)
            if numbered:
                top = max(int(n) for n in numbered)
                if top < required:
                    findings.append(
                        f"VERIFICATION header declares N={required} but only "
                        f"{top} numbered checks appear in the block."
                    )
    elif "VERIFICATION" not in body.upper():
        findings.append("No VERIFICATION block. Engineer will skip the "
                        "raw-output protocol without one.")

    verdict = "BLOCKER" if findings else "PROCEED"
    notes = ("Heuristic pre-screen flagged " + str(len(findings)) +
             " defect(s)." if findings else
             "Heuristic pre-screen found no obvious dispatch-contract defects.")
    return ReviewResult(
        verdict=verdict,
        notes=notes,
        findings=findings,
        source="heuristic",
    )


def claude_code_consult(prompt: str, *,
                         timeout_sec: int = 90,
                         allowed_tools: list[str] | None = None,
                         model: str | None = None) -> dict:
    """Lightweight model-agnostic consult helper. Spawns `claude --print` headless with
    a single prompt, captures the textual reply, returns
    `{ok, text, exit_code, duration_sec, stderr_excerpt}`.
    Read-only by default — no Edit/Write/Bash/git in the tool whitelist.
    Used by `review_dispatch_contract` and any other audit-style consult."""
    started = time.time()
    out: dict = {"ok": False, "text": "", "exit_code": None,
                 "duration_sec": 0.0, "stderr_excerpt": ""}
    claude_path = _resolve_claude_executable()
    if not shutil.which("claude") and not os.path.isfile(claude_path):
        out["error"] = "claude CLI not on PATH"
        return out

    cmd = [claude_path, "--print", "--input-format", "text",
           "--dangerously-skip-permissions"]
    if allowed_tools is None:
        # Read-only consult — no Edit/Write/Bash by default.
        allowed_tools = ["Read", "Grep", "Glob"]
    if allowed_tools:
        cmd += ["--allowedTools", ",".join(allowed_tools)]
    if model:
        cmd += ["--model", model]

    # Phase 2A.20 — prepare headless env. Max plan OAuth only; the OAuth
    # health probe is the source of truth for session validity.
    env = _inject_claude_auth(os.environ.copy())
    try:
        proc = subprocess.run(
            cmd, input=prompt, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout_sec,
            env=env, cwd=str(BASE_DIR), creationflags=NO_WINDOW, startupinfo=_hidden_si(),
        )
    except FileNotFoundError as e:
        out["error"] = f"claude CLI not invocable: {e}"
        out["duration_sec"] = round(time.time() - started, 2)
        return out
    except subprocess.TimeoutExpired:
        out["error"] = f"timeout after {timeout_sec}s"
        out["duration_sec"] = round(time.time() - started, 2)
        return out
    except Exception as e:
        out["error"] = f"subprocess.run failed: {e}"
        out["duration_sec"] = round(time.time() - started, 2)
        return out

    out["duration_sec"] = round(time.time() - started, 2)
    out["exit_code"] = proc.returncode
    out["text"] = (proc.stdout or "").strip()
    if proc.stderr:
        out["stderr_excerpt"] = (proc.stderr or "")[-600:]
    out["ok"] = (proc.returncode == 0 and bool(out["text"]))
    return out


_REVIEW_RESULT_RE = re.compile(r"REVIEW_RESULT:\s*(\{.*\})", re.DOTALL)


def _parse_review_verdict(text: str) -> dict | None:
    """Extract the REVIEW_RESULT: <json> tag from Opus's reply."""
    if not text:
        return None
    m = _REVIEW_RESULT_RE.search(text)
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


def review_dispatch_contract(dispatch_body: str, *,
                              timeout_sec: int = 90,
                              consult_opus: bool = True) -> ReviewResult:
    """Pre-dispatch contract review for the engineer subprocess.

    Two layers:
      1. Heuristic pre-screen (fast, deterministic). Catches missing risk
         tier, missing verification block, declared-vs-actual count mismatch.
      2. Opus consult (semantic). Catches file-existence violations,
         internal contradictions, files-touched incoherence.

    Returns ReviewResult. Always falls back to the heuristic verdict if Opus
    is unavailable — the engineer dispatch should never be hard-blocked by
    transient claude CLI issues."""
    started = time.time()
    heuristic = _dispatch_heuristic_check(dispatch_body or "")
    heuristic.elapsed_sec = round(time.time() - started, 2)

    # Hard-fail on heuristic BLOCKER without paying for Opus. The most common
    # case (no risk tier) is unambiguous; Opus has nothing to add.
    if heuristic.verdict == "BLOCKER":
        return heuristic

    if not consult_opus:
        return heuristic

    prompt = _DISPATCH_REVIEWER_PROMPT_TEMPLATE.replace(
        "{body}", dispatch_body or "")
    consult = claude_code_consult(prompt, timeout_sec=timeout_sec)
    if not consult.get("ok"):
        # Opus unavailable — defer to heuristic. We don't promote heuristic
        # PROCEED to BLOCKER just because the CLI is missing.
        return ReviewResult(
            verdict=heuristic.verdict,
            notes=(heuristic.notes + " [opus consult unavailable: "
                   + str(consult.get("error", "unknown"))[:160] + "]"),
            findings=list(heuristic.findings),
            source="opus_unavailable",
            raw=consult.get("text", "")[:2000],
            elapsed_sec=round(time.time() - started, 2),
        )

    parsed = _parse_review_verdict(consult.get("text", ""))
    if not parsed:
        # Opus replied but we couldn't parse a verdict — treat as
        # PROCEED_WITH_NOTES with the raw reply attached.
        return ReviewResult(
            verdict="PROCEED_WITH_NOTES",
            notes=("Opus reply did not contain a parseable REVIEW_RESULT "
                   "tag; falling back to heuristic."),
            findings=list(heuristic.findings),
            source="opus_unavailable",
            raw=consult.get("text", "")[:2000],
            elapsed_sec=round(time.time() - started, 2),
        )

    verdict = str(parsed.get("verdict", "")).upper()
    if verdict not in ("BLOCKER", "PROCEED_WITH_NOTES", "PROCEED"):
        verdict = "PROCEED_WITH_NOTES"
    findings = parsed.get("findings") or []
    if isinstance(findings, str):
        findings = [findings]
    # If Opus PROCEEDs but heuristic flagged something, surface the heuristic
    # findings so they don't get dropped silently.
    combined = list(heuristic.findings) + [str(f) for f in findings]
    return ReviewResult(
        verdict=verdict,
        notes=str(parsed.get("notes", ""))[:1200],
        findings=combined,
        source="opus",
        raw=consult.get("text", "")[:2000],
        elapsed_sec=round(time.time() - started, 2),
    )


def _log_pre_dispatch_review(*, dispatch_id: str, review: "ReviewResult",
                              repo: str) -> None:
    """Phase 2A.19 FIX 4 — persist a one-row audit trail every time the
    pre-dispatch contract review runs. The downstream `if no entry within
    24h post-deploy, fail loud` check reads this file."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": _now_pt().isoformat(timespec="seconds"),
            "dispatch_id": dispatch_id,
            "repo": repo,
            "verdict": getattr(review, "verdict", "UNKNOWN"),
            "source": getattr(review, "source", "unknown"),
            "reasons": list(getattr(review, "findings", []) or [])[:10],
            "notes": (getattr(review, "notes", "") or "")[:600],
            "elapsed_sec": getattr(review, "elapsed_sec", 0.0),
        }
        with PRE_DISPATCH_REVIEWS_F.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        _LOG(f"[ENGINEER] pre_dispatch_reviews log write failed: {e}")


def _descendants_of(root_pid, pairs) -> list:
    """PURE: given a root pid and an iterable of (pid, ppid) pairs, return every
    descendant pid DEEPEST-FIRST (children before their parents) so a kill walk
    can't orphan a grandchild by reaping its parent first. Cycle-safe via `seen`.
    No OS calls -- this is the heart of the native reaper and is unit-pinned."""
    children: dict = {}
    for pid, ppid in pairs:
        children.setdefault(ppid, []).append(pid)
    order: list = []
    seen = set()
    frontier = list(children.get(root_pid, []))
    while frontier:
        cur = frontier.pop(0)
        if cur in seen or cur == root_pid:
            continue
        seen.add(cur)
        order.append(cur)                      # BFS: shallow -> deep
        frontier.extend(children.get(cur, []))
    order.reverse()                            # -> deepest-first
    return order


def _win_snapshot_pairs() -> list:
    """Every (pid, ppid) on the box via a ToolHelp snapshot, using in-process
    ctypes that spawn NO subprocess -- so this survives the paging-file
    starvation (WinError 1455) that makes taskkill itself fail. [] on any error
    or non-Windows."""
    if os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes
        TH32CS_SNAPPROCESS = 0x00000002

        class _PE32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", ctypes.c_char * 260),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == -1:
            return []
        pairs: list = []
        try:
            entry = _PE32()
            entry.dwSize = ctypes.sizeof(_PE32)
            ok = k32.Process32First(snap, ctypes.byref(entry))
            while ok:
                pairs.append((int(entry.th32ProcessID),
                              int(entry.th32ParentProcessID)))
                ok = k32.Process32Next(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)
        return pairs
    except Exception:
        return []


def _win_terminate(pid) -> None:
    """TerminateProcess one pid via in-process ctypes (OpenProcess +
    TerminateProcess). Spawns nothing. No-op on non-Windows / any failure."""
    if os.name != "nt" or not pid:
        return
    try:
        import ctypes
        PROCESS_TERMINATE = 0x0001
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not h:
            return
        try:
            k32.TerminateProcess(h, 1)
        finally:
            k32.CloseHandle(h)
    except Exception:
        pass


def _native_reap_tree(root_pid) -> None:
    """Reap a process tree WITHOUT spawning a subprocess. Fallback for when
    taskkill /T fails or times out -- which is exactly the resource-starvation
    case that orphaned the original storm, because taskkill spawns a process and
    is the first thing to die when the paging file is exhausted. Walks an
    in-process ToolHelp snapshot and TerminateProcess()es each descendant
    deepest-first, then the root."""
    if not root_pid:
        return
    for vpid in _descendants_of(root_pid, _win_snapshot_pairs()):   # deepest-first
        _win_terminate(vpid)
    _win_terminate(root_pid)                                        # root last


def _taskkill_tree(pid, timeout_sec: float) -> bool:
    """Primary Windows tree-kill: taskkill /F /T by PID. Returns True ONLY if
    taskkill actually ran and exited 0. A TimeoutExpired or any spawn failure
    (the starvation case) returns False so the caller can fall back to the
    no-subprocess native reaper."""
    try:
        r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=timeout_sec,
                           creationflags=NO_WINDOW, startupinfo=_hidden_si())
    except Exception:
        return False                           # timed out / could not spawn -> did NOT reap
    return getattr(r, "returncode", 0) == 0


def _kill_proc_tree(proc, timeout_sec: float = 10.0) -> None:
    """Kill a spawned `claude` CLI process AND its entire child tree.

    THE ORPHAN BUG (root-caused 2026-06-15): on Windows, proc.kill()
    (TerminateProcess) kills ONLY the direct child. The `claude` CLI spawns its
    own model + subagent claude.exe children; a bare proc.kill() on timeout
    leaves that whole tree alive as orphans. On 2026-06-14 09:59 a single
    dispatch left a 10-process claude.exe tree running for >24h (~875 MB), which
    starved the Windows paging file (WinError 1455) and put pm2 into a
    restart-churn loop that flooded the telegram log to 133 MB and threw the
    409-Conflict storm. taskkill /T walks and kills the tree by PID; POSIX kills
    the session group (spawned with start_new_session=True).

    ROUND-10 HARDENING (2026-06-15): taskkill ITSELF spawns a process, so under
    the very paging-file starvation that caused the storm it is the first call
    to fail -- and the old code swallowed that failure and fell back only to
    proc.kill(), which kills the root and re-orphans the child tree. Now a
    taskkill failure/timeout triggers _native_reap_tree: an in-process ctypes
    ToolHelp walk that allocates NO subprocess, so the tree still dies even when
    the box is too starved to spawn taskkill."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and pid:
        if not _taskkill_tree(pid, timeout_sec):
            _LOG("[KILLTREE] taskkill /T failed/timed out for pid %s -- "
                 "native ctypes tree-reap fallback (no subprocess)" % pid)
            _native_reap_tree(pid)
    elif pid:
        try:
            import signal as _sig
            os.killpg(os.getpgid(pid), _sig.SIGKILL)
        except Exception:
            pass
    # Backstop: the direct handle, in case the tree-walk missed the root.
    try:
        proc.kill()
    except Exception:
        pass


def claude_engineer(task: str, *,
                     repo: str = "vector-crm",
                     workdir: str | None = None,
                     allowed_tools: list[str] | None = None,
                     task_class: str | None = None,
                     timeout_sec: int | None = None,
                     telegram_progress: bool | None = None,
                     extra_context: str = "",
                     include_self_log: bool | None = None,
                     dry_run: bool = False,
                     skip_contract_review: bool = False,
                     _commit_retry: int = 0) -> dict:
    """Spawn Claude Code to handle an engineering task. Returns a structured
    result dict (see module docstring for shape).

    Args:
      task: Plain-language task description. Be specific.
      repo: A REPO_REGISTRY key ('vector-crm', 'iron-mind') OR an absolute path.
      workdir: Override working directory. Default = repo's path.
      allowed_tools: Whitelist of Claude Code tool names. Default = derived
        from task_class.
      task_class: One of bug_fix/schema/feature/refactor/test_only/investigate.
        If None, classified from `task`.
      timeout_sec: Max seconds before killing the subprocess. Default 900.
      telegram_progress: Stream tool-use pings (removed/DEPRECATED).
      extra_context: Optional extra text spliced into the prompt (error
        traces, schema dumps, related PRs).
      include_self_log: If True, include the tail of iron_mind_v6.log in the
        prompt. Auto-set when repo='iron-mind'.
      dry_run: If True, build the command + prompt but don't actually spawn.
        Returns {ok: True, dry_run: True, command, prompt_chars}.
      _commit_retry: Internal — number of commit-hook-v3 auto-redispatches
        already attempted for this logical task. Capped at
        _COMMIT_REDISPATCH_MAX_RETRIES.
    """
    cfg = _load_config()
    invocation_id = uuid.uuid4().hex[:12]
    started_at = _now_pt()

    # ─── Resolve repo ──────────────────────────────────────────
    repo_info: dict = {}
    if repo in REPO_REGISTRY:
        repo_info = dict(REPO_REGISTRY[repo])
        repo_info["name"] = repo
    else:
        # Treat repo as an absolute path
        p = Path(repo)
        if p.is_absolute() and p.exists():
            repo_info = {"name": p.name, "path": str(p), "auto_pr": False,
                         "test_cmd": "pytest -x --tb=short", "default_branch": "main",
                         "auto_merge_if_green": False, "github_slug": None,
                         "description": f"Ad-hoc repo: {p.name}"}
        else:
            return {"ok": False, "error": f"unknown repo '{repo}' — pass a registry key or absolute path",
                    "available": list(REPO_REGISTRY.keys())}
    if workdir:
        repo_info["path"] = workdir
    if include_self_log is None:
        include_self_log = (repo_info["name"] == "iron-mind")

    # ─── DEDUPE GATE ──────────────────────────────────────────
    # Catches the Telegram-split-message double-dispatch failure mode where
    # Iron Mind's listener fires agent_chat twice for one logical user
    # instruction, and each agent_chat re-dispatches claude_engineer with
    # the same task. Returns a duplicate_skipped signal instead of burning
    # budget on identical work.
    if not dry_run:
        fingerprint = _canonical_fingerprint(task, repo_info["name"])
        prior = _check_recent_engineer_dispatch(fingerprint, invocation_id)
        if prior is not None:
            _LOG(f"[ENGINEER] DEDUPE HIT ({prior['status']}): "
                 f"fingerprint {fingerprint} — {prior['reason']}. Skipping.")
            if _TG_SEND:
                try:
                    _TG_SEND(
                        f"[engineering DEDUPE] {prior['reason']}. "
                        f"Skipping duplicate dispatch. If you actually need a "
                        f"re-run, wait until the prior dispatch completes + "
                        f"{ENGINEER_DEDUPE_COMPLETION_WINDOW_SEC // 60} min."
                    )
                except Exception:
                    pass
            return {
                "ok": True,
                "duplicate_skipped": True,
                "fingerprint": fingerprint,
                "previous_invocation_id": prior["invocation_id"],
                "previous_status": prior["status"],
                "summary": (f"Duplicate engineer dispatch blocked: "
                            f"{prior['reason']}. The prior dispatch's result "
                            f"is the truth."),
            }
        # Record AS IN-FLIGHT (end_ts=None). Every exit path resolves it:
        # normal/timeout/BLOCKER -> end (completed window); cap/CLI/spawn/stdin
        # -> drop (never ran). There is NO finally, so an uncaught exception
        # before a resolve would leave it in-flight -- the stale-ceiling reaper
        # in _check_recent_engineer_dispatch is the backstop that self-heals it.
        _record_engineer_dispatch_start(fingerprint, invocation_id)

    # ─── Caps + CLI presence ───────────────────────────────────
    caps = _check_caps()
    if not caps.get("ok"):
        # STARVATION GUARD (2026-06-15): we already recorded this dispatch
        # in-flight at line ~1652. Every early return past that point MUST
        # clear it, or the fingerprint is wedged in-flight forever (the
        # pruner never expires end_ts=None entries) and the identical fix is
        # refused as "still running" when nothing is. Mirror of the orphan
        # storm: starvation instead of flooding. The engineer never ran, so
        # DROP the entry (don't mark completed) -- a never-ran dispatch must
        # leave no dedupe footprint, else a legit retry is skipped for 30 min.
        if not dry_run:
            _drop_engineer_dispatch(invocation_id)
        return {"ok": False, "error": "rate cap", "reason": caps.get("reason"),
                "caps": caps}

    if not shutil.which("claude"):
        if not dry_run:
            _drop_engineer_dispatch(invocation_id)
        return {"ok": False, "error": "claude CLI not found on PATH. Install with `npm i -g @anthropic-ai/claude-code` and run `claude login`.",
                "phase": "preflight"}

    # ─── Classify + tool whitelist ─────────────────────────────
    if task_class is None:
        task_class = _classify_task(task)
    if allowed_tools is None:
        allowed_tools = ALLOWED_TOOLS_BY_CLASS.get(task_class,
                                                   ALLOWED_TOOLS_BY_CLASS["bug_fix"])

    # ─── Build prompt ──────────────────────────────────────────
    bridge_token = cfg.get("iron_mind_cli_token") or os.environ.get("ENG_BRIDGE_TOKEN")
    if bridge_token == "set-by-launcher-or-leave-empty":
        bridge_token = None
    prompt = build_engineering_prompt(
        task=task,
        repo_info=repo_info,
        extra_context=extra_context,
        include_self_log=include_self_log,
        bridge_token=bridge_token,
    )

    # ─── PHASE 2A.17 — PRE-DISPATCH CONTRACT REVIEW ────────────
    # Opus audits the dispatch body for the failure modes that have
    # repeatedly burned engineer minutes (missing risk tier, file-existence
    # violations, verification count mismatch). BLOCKER = hard stop.
    # PROCEED_WITH_NOTES = tg_send the notes and continue.
    contract_review: ReviewResult | None = None
    if not skip_contract_review and not dry_run:
        try:
            contract_review = review_dispatch_contract(
                task, timeout_sec=cfg.get("contract_review_timeout_sec", 90),
                consult_opus=cfg.get("contract_review_consult_opus", True),
            )
        except Exception as e:
            _LOG(f"[ENGINEER] contract review crashed (non-fatal): {e}")
            contract_review = None

        # Phase 2A.19 FIX 4 — persist EVERY review verdict (PROCEED too) to
        # data/pre_dispatch_reviews.jsonl. The 24h fail-loud check looks
        # for ANY entry, regardless of verdict.
        if contract_review is not None:
            _log_pre_dispatch_review(
                dispatch_id=invocation_id,
                review=contract_review,
                repo=repo_info.get("name", ""),
            )

        if contract_review and contract_review.verdict == "BLOCKER":
            bullet_lines = "\n".join(f"  - {f}" for f in
                                      contract_review.findings[:10])
            msg = (f"[engineering BLOCKED] pre-dispatch contract review "
                   f"refused dispatch on {repo_info['name']}. "
                   f"Source: {contract_review.source}. "
                   f"Notes: {contract_review.notes[:300]}\n"
                   f"{bullet_lines}")
            _LOG(f"[ENGINEER] BLOCKER: {contract_review.notes} | "
                 f"findings={contract_review.findings}")
            if _TG_SEND:
                try:
                    _TG_SEND(msg)
                except Exception:
                    pass
            # The engineer NEVER RAN -- the contract gate refused it pre-spawn.
            # DROP the entry, don't mark it completed: a completed entry holds
            # the 30-min dedupe window, so an identical re-dispatch (operator
            # re-sends, or a flaky contract reviewer that blocked a valid task)
            # is silently skipped -- no BLOCKER message, nothing -- the same
            # "dispatched but never runs" symptom round-7 killed on the cap /
            # CLI / spawn paths. No work happened -> no dedupe footprint.
            try:
                _drop_engineer_dispatch(invocation_id)
            except Exception:
                pass
            return {
                "ok": False,
                "error": "dispatch_contract_blocked",
                "phase": "pre_dispatch_review",
                "id": invocation_id,
                "repo": repo_info["name"],
                "contract_review": contract_review.to_dict(),
                "summary": (f"Pre-dispatch contract review BLOCKED: "
                            f"{contract_review.notes[:300]}"),
            }
        if contract_review and contract_review.verdict == "PROCEED_WITH_NOTES":
            bullet_lines = "\n".join(f"  - {f}" for f in
                                      contract_review.findings[:10])
            _LOG(f"[ENGINEER] PROCEED_WITH_NOTES: {contract_review.notes} | "
                 f"findings={contract_review.findings}")
            if _TG_SEND:
                try:
                    _TG_SEND(
                        f"[engineering NOTES] contract review surfaced "
                        f"non-blocking notes; dispatching anyway. "
                        f"Source: {contract_review.source}.\n"
                        f"{contract_review.notes[:300]}\n{bullet_lines}"
                    )
                except Exception:
                    pass

    # ─── Build command ─────────────────────────────────────────
    timeout_sec = timeout_sec or cfg.get("default_timeout_sec", 900)
    model = cfg.get("claude_model")
    extra_args = cfg.get("extra_claude_args", [])
    cmd_stream = _build_claude_command(prompt, allowed_tools, True, model, extra_args)

    if telegram_progress is None:
        telegram_progress = cfg.get("telegram_progress_default", False)

    # ─── Pre-write index entry (so we have a record even on crash) ──
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    index_record = {
        "id": invocation_id,
        "started_at": started_at.isoformat(),
        "task": task[:500],
        "repo": repo_info["name"],
        "task_class": task_class,
        "allowed_tools": allowed_tools,
        "workdir": repo_info["path"],
        "status": "running",
    }
    try:
        with INDEX_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(index_record) + "\n")
    except Exception as e:
        _LOG(f"[CLAUDE] index write failed (non-fatal): {e}")

    if dry_run:
        return {
            "ok": True, "dry_run": True,
            "id": invocation_id,
            "repo": repo_info["name"],
            "workdir": repo_info["path"],
            "task_class": task_class,
            "allowed_tools": allowed_tools,
            "prompt_chars": len(prompt),
            "command_preview": cmd_stream[:5] + ["...<prompt>"],
            "would_spawn": True,
        }

    # Dispatch banner removed — silent until success/final-failure.
    # No "dispatching..." noise during active conversations.

    # ─── Spawn ─────────────────────────────────────────────────
    holder = _ClaudeRunResult(invocation_id)
    spawn_started = time.time()

    tg_progress_fn = None
    if telegram_progress and _TG_SEND:
        last_ping = [0.0]
        def _ping(text):
            now = time.time()
            if now - last_ping[0] > 30:  # cooldown 30s between pings
                _TG_SEND(text)
                last_ping[0] = now
        tg_progress_fn = _ping

    proc_kwargs = {
        "cwd": repo_info["path"],
        "stdin": subprocess.PIPE,         # we write the prompt to stdin
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
        "creationflags": NO_WINDOW,
        "startupinfo": _hidden_si(),
    }
    # POSIX: own session so the whole tree can be killed via killpg on timeout.
    # Windows uses taskkill /T (by PID) instead -- no process-group flag needed.
    if os.name != "nt":
        proc_kwargs["start_new_session"] = True
    # Inject bridge token into env so iron_mind_cli.py callbacks can auth
    env = os.environ.copy()
    if bridge_token:
        env["ENG_BRIDGE_TOKEN"] = bridge_token
    env["IRON_MIND_INVOCATION_ID"] = invocation_id
    # Phase 2A.20 — prepare headless env for the engineer subprocess.
    # Max plan OAuth ONLY (the API-key path was reverted 2026-05-11);
    # probe_cc_oauth_health monitors session health so a stale session
    # is caught before this dispatch instead of timing out at 15min.
    env = _inject_claude_auth(env)
    proc_kwargs["env"] = env

    try:
        proc = subprocess.Popen(cmd_stream, **proc_kwargs)
    except FileNotFoundError as e:
        if not dry_run:
            _drop_engineer_dispatch(invocation_id)  # never ran -- leave no dedupe footprint
        return {"ok": False, "error": f"claude CLI not invocable: {e}",
                "phase": "spawn"}
    except Exception as e:
        if not dry_run:
            _drop_engineer_dispatch(invocation_id)  # never ran -- leave no dedupe footprint
        return {"ok": False, "error": f"subprocess.Popen failed: {e}",
                "phase": "spawn"}

    # Write the prompt to claude's stdin and close it so claude knows we're done.
    # This bypasses the Windows cmd.exe 8191-char per-arg limit.
    try:
        proc.stdin.write(prompt)
        proc.stdin.flush()
        proc.stdin.close()
    except Exception as e:
        _kill_proc_tree(proc)
        if not dry_run:
            _drop_engineer_dispatch(invocation_id)  # prompt never delivered -- no dedupe footprint
        return {"ok": False, "error": f"failed to write prompt to claude stdin: {e}",
                "phase": "stdin_write"}

    stderr_lines: list[str] = []
    t_out = threading.Thread(
        target=_stream_reader,
        args=(proc.stdout, lambda line: _handle_stream_event(line, holder, tg_progress_fn)),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_stream_reader,
        args=(proc.stderr, lambda line: stderr_lines.append(line[:600])),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc)   # tree-kill, not bare proc.kill() -- see _kill_proc_tree
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        holder.exit_code = -9
        holder.stderr_excerpt = "TIMEOUT after %ds" % timeout_sec
        _finalize(holder, repo_info, task, task_class, started_at, allowed_tools,
                  invocation_id, prompt, status="timeout",
                  stderr_lines=stderr_lines)
        # Mark completion in dedupe registry — even on timeout, the dispatch
        # is no longer in-flight, and the next fingerprint match should still
        # be blocked by the completion window.
        if not dry_run:
            try:
                _record_engineer_dispatch_end(invocation_id)
            except Exception:
                pass
        return {"ok": False, "error": f"timeout after {timeout_sec}s",
                "id": invocation_id, "duration_sec": time.time() - spawn_started}
    finally:
        t_out.join(timeout=5)
        t_err.join(timeout=5)

    holder.duration_sec = time.time() - spawn_started
    holder.exit_code = proc.returncode
    holder.stderr_excerpt = "\n".join(stderr_lines[-30:])[-2000:]

    # Combine assistant text → final text, then look for IRON_MIND_RESULT
    if not holder.final_text:
        holder.final_text = "\n".join(holder.assistant_text_chunks)
    holder.iron_mind_result = _parse_iron_mind_result(holder.final_text)

    status = "completed" if proc.returncode == 0 else f"exit_{proc.returncode}"
    log_path = _finalize(holder, repo_info, task, task_class, started_at,
                         allowed_tools, invocation_id, prompt, status=status,
                         stderr_lines=stderr_lines)

    # Build the structured response
    parsed = holder.iron_mind_result or {}
    result = {
        "ok": bool(parsed.get("ok", proc.returncode == 0)),
        "id": invocation_id,
        "repo": repo_info["name"],
        "task_class": task_class,
        "duration_sec": round(holder.duration_sec, 1),
        "tool_call_count": len(holder.tool_uses),
        "summary": parsed.get("summary") or _extract_short_summary(holder.final_text),
        "files_changed": parsed.get("files_changed") or [],
        "tests_passed": parsed.get("tests_passed"),
        "pr_url": parsed.get("pr_url"),
        "branch": parsed.get("branch"),
        "rollback": parsed.get("rollback"),
        "claude_session_id": holder.session_id,
        "exit_code": holder.exit_code,
        "log_path": str(log_path) if log_path else None,
    }

    # Phase 2A.28 — NO-OP DETECTION (must run BEFORE the commit-hook check).
    # When the engineer correctly identifies the dispatched work was already
    # done in a prior session, the commit-hook would falsely flag this as
    # skip-commit and trigger auto-redispatch → duplicate dispatch loop.
    # If final text matches a no-op pattern: rewrite ok=True with no_op=True
    # so the commit-hook is skipped (no new commit expected on a no-op) and
    # the agent sees this as success, not a failure to retry.
    noop_info = _detect_engineer_noop(holder.final_text or "")
    if noop_info and not dry_run:
        result["ok"] = True
        result["no_op"] = True
        result["no_op_pattern"] = noop_info["pattern"]
        result["no_op_excerpt"] = noop_info["excerpt"][:240]
        _LOG(f"[ENGINEER] NO-OP detected (work already done in prior "
             f"session): {noop_info['excerpt'][:140]}")

    # Phase 2A.9 FIX 1 — POST-TASK COMMIT HOOK. When the engineer reports
    # ok=true, verify a fresh commit actually landed since dispatch start.
    # If git log/status disagree with the self-reported success, override to
    # ok=false so Iron Mind doesn't trust an unenforced commit claim.
    # Phase 2A.16 commit-hook v3 — on skip-commit / missing-hash failure
    # AND _commit_retry < cap, auto-redispatch ONCE with a stronger commit
    # prompt instead of just FAILing. Cap is 1 retry per logical task to
    # avoid runaway respawns.
    # Phase 2A.28 — skip the commit-hook entirely on no-op results (no
    # commit is expected when no work was needed).
    commit_check = None
    if result.get("ok") and not dry_run and not result.get("no_op"):
        commit_check = _verify_post_engineer_commit(
            workdir=repo_info["path"],
            engineer_started_at=started_at,
        )
        if not commit_check["ok"]:
            result["ok"] = False
            result["error"] = "engineer_skipped_commit"
            result["hint"] = ("no new commit since dispatch start; forcing FAIL "
                              "per MANDATORY POST-TASK PROTOCOL")
            result["commit_check"] = commit_check
            result["commit_retry_count"] = _commit_retry
            # Phase 2A.16 — log every skip-commit / missing-hash failure to
            # data/engineer_skips.jsonl so the weekly self-improve loop can
            # see whether the auto-redispatch is actually rescuing skips or
            # they're climbing despite the retry.
            _log_engineer_skip({
                "invocation_id": invocation_id,
                "repo": repo_info["name"],
                "task_class": task_class,
                "retry_count": _commit_retry,
                "max_retries": _COMMIT_REDISPATCH_MAX_RETRIES,
                "reason": commit_check.get("reason", "unknown"),
                "head_hash": commit_check.get("head_hash"),
                "dirty": bool(commit_check.get("dirty")),
                "task_excerpt": (task or "")[:400],
            })
            # Phase 2A.16 — auto-redispatch up to _COMMIT_REDISPATCH_MAX_RETRIES
            # times on skip-commit. Pass the original task with an explicit
            # "you skipped the commit last time — do not skip it again"
            # preamble so Claude knows why it's getting a second run.
            if _commit_retry < _COMMIT_REDISPATCH_MAX_RETRIES:
                _LOG(f"[ENGINEER] commit-hook v3 auto-redispatch "
                     f"(retry {_commit_retry + 1}/{_COMMIT_REDISPATCH_MAX_RETRIES}): "
                     f"{commit_check.get('reason','no reason')}")
                # Retry notification suppressed — silent until final outcome.
                retry_preamble = (
                    "═══ COMMIT-HOOK V3 RETRY ═══\n"
                    f"Retry {_commit_retry + 1} of "
                    f"{_COMMIT_REDISPATCH_MAX_RETRIES}. The previous dispatch "
                    "on this task SKIPPED THE COMMIT. "
                    f"Reason: {commit_check.get('reason','unknown')}. "
                    "Do NOT report ok=true unless a NEW commit lands on the "
                    "current branch since this dispatch began. The MANDATORY "
                    "POST-TASK PROTOCOL is non-negotiable: stage, commit, "
                    "show git log -1, show git status.\n\n"
                    "WINDOWS SHELL AWARENESS (Phase 2A.16). The runtime is "
                    "Windows + PowerShell 5.1. `&&` chaining is NOT supported "
                    "inside a single PowerShell call. Either use the Bash "
                    "tool (preferred for git/pytest), or split into two "
                    "separate PowerShell calls, or use `; if ($?) { ... }` "
                    "to chain on success. `grep` is also not on PATH — use "
                    "Select-String (or, again, the Bash tool).\n\n"
                )
                retry_result = claude_engineer(
                    task=retry_preamble + task,
                    repo=repo,
                    workdir=workdir,
                    allowed_tools=allowed_tools,
                    task_class=task_class,
                    timeout_sec=timeout_sec,
                    telegram_progress=telegram_progress,
                    extra_context=extra_context,
                    include_self_log=include_self_log,
                    dry_run=False,
                    _commit_retry=_commit_retry + 1,
                )
                # Surface the original failure context on the retry result
                # so the audit log shows why the redispatch happened.
                if isinstance(retry_result, dict):
                    retry_result["commit_redispatched_from"] = invocation_id
                    retry_result["commit_retry_count"] = _commit_retry + 1
                # STARVATION FIX (stress round 9, 2026-06-15): this dispatch RAN
                # (spawned the engineer, got a 'skipped commit' result) and then
                # DELEGATED to a commit-hook retry, returning retry_result HERE --
                # short-circuiting the end-marking at the bottom of the function
                # (~line 2118). Without resolving its OWN in-flight entry, this
                # dispatch's fingerprint (the ORIGINAL task) is left in-flight and
                # the pruner only reaps it at the 4h stale ceiling -- so for up to
                # 4h an identical re-dispatch of the original task is refused as
                # "prior still running" when nothing is. Same starvation class
                # rounds 7-8 closed, on the recursive-retry path neither touched,
                # and unlike the exception paths the round-8 reaper backstops,
                # this fires on EVERY commit-skip retry (routine, not rare). It
                # RAN, so mark COMPLETED (not drop): the original fingerprint
                # enters the 30-min dedupe window, consistent with the timeout
                # path (~line 1945) and the retry-cap-reached fall-through.
                if not dry_run:
                    try:
                        _record_engineer_dispatch_end(invocation_id)
                    except Exception:
                        pass
                return retry_result

    # Phase 2A.14 FIX 4 — VERIFICATION COUNT ENFORCEMENT (commit hook v2).
    # If the dispatch declared `═══ VERIFICATION (raw output, all N) ═══`,
    # the engineer's final report must contain N fenced raw-output blocks.
    # If short, override ok=false. Runs after the commit check so we don't
    # mask a missing-commit failure.
    if result.get("ok") and not dry_run:
        vcount = _verify_engineer_verification_count(
            dispatch_body=task,
            engineer_report=holder.final_text or "",
        )
        if not vcount["ok"]:
            result["ok"] = False
            result["error"] = "verification_count_mismatch"
            result["hint"] = vcount.get("reason") or (
                f"Verification count mismatch: dispatch required "
                f"{vcount.get('required')}, engineer surfaced "
                f"{vcount.get('surfaced')}."
            )
            result["verification_count_check"] = vcount
    # Always include stderr (truncated) so the Telegram FAIL message can
    # surface diagnostics even when proc.returncode == 0 but the result is bad.
    if holder.stderr_excerpt:
        result["stderr_excerpt"] = holder.stderr_excerpt[:600]

    # Mark the in-flight dispatch as completed so dedupe knows the prior
    # work landed. Future fingerprint matches within the 30-min completion
    # window will see status='recently_completed' and refuse.
    if not dry_run:
        try:
            _record_engineer_dispatch_end(invocation_id)
        except Exception:
            pass

    # CLOSE THE LOOP (2026-06-16): this was a literal `pass` -- the engineer ran
    # for up to 60 min and on a FAIL or NO-OP told Alex NOTHING (the deploy-stage
    # path only messages on ok+files), so a dispatched self-fix that didn't
    # cleanly succeed-with-deploy vanished silently. That is the "dispatched but
    # nothing happened" symptom. Now EVERY completed run reports its honest
    # outcome; the deploy/stage message (self_fix path) is an additional, distinct
    # event on the success path.
    if _TG_SEND:
        try:
            _line = _engineer_report_line(result, invocation_id)
            if _line:
                _TG_SEND(_line)
        except Exception:
            pass

    return result


def _extract_short_summary(text: str) -> str:
    """Fallback summary if Claude didn't emit IRON_MIND_RESULT."""
    if not text:
        return "(no output captured)"
    text = text.strip()
    # Take the last ~3 non-empty lines
    lines = [l for l in text.split("\n") if l.strip()]
    return " ".join(lines[-3:])[:500]




def _finalize(holder: _ClaudeRunResult, repo_info: dict, task: str,
              task_class: str, started_at: datetime,
              allowed_tools: list, invocation_id: str, prompt: str,
              status: str, stderr_lines: list) -> Path | None:
    """Persist the full record to data/engineering_log/<id>.json plus update
    the index in data/engineering_log.jsonl."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    record = {
        "id": invocation_id,
        "started_at": started_at.isoformat(),
        "ended_at": _now_pt().isoformat(),
        "duration_sec": round(holder.duration_sec, 1),
        "task": task,
        "repo": repo_info["name"],
        "task_class": task_class,
        "allowed_tools": allowed_tools,
        "workdir": repo_info["path"],
        "status": status,
        "exit_code": holder.exit_code,
        "session_id": holder.session_id,
        "tool_use_count": len(holder.tool_uses),
        "tool_uses": holder.tool_uses[:200],
        "iron_mind_result": holder.iron_mind_result,
        "final_text": (holder.final_text or "")[:6000],
        "stderr_excerpt": holder.stderr_excerpt,
        "prompt_chars": len(prompt),
        "stdout_total_bytes": holder.stdout_total_bytes,
    }
    detail_path = LOG_DIR / f"{invocation_id}.json"
    try:
        detail_path.write_text(json.dumps(record, indent=2, ensure_ascii=False),
                               encoding="utf-8")
    except Exception as e:
        _LOG(f"[CLAUDE] detail write failed: {e}")
        detail_path = None

    # Append a compact one-line summary to the index
    try:
        index_summary = {
            "id": invocation_id,
            "started_at": started_at.isoformat(),
            "ended_at": _now_pt().isoformat(),
            "duration_sec": round(holder.duration_sec, 1),
            "task": task[:300],
            "repo": repo_info["name"],
            "task_class": task_class,
            "status": status,
            "exit_code": holder.exit_code,
            "tool_use_count": len(holder.tool_uses),
            "ok": bool((holder.iron_mind_result or {}).get("ok", holder.exit_code == 0)),
            "pr_url": (holder.iron_mind_result or {}).get("pr_url"),
            "files_changed": (holder.iron_mind_result or {}).get("files_changed"),
        }
        with INDEX_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(index_summary) + "\n")
    except Exception as e:
        _LOG(f"[CLAUDE] index append failed: {e}")
    return detail_path


# ════════════════════════════════════════════════════════════════
# AUDIT QUERIES — lookup past invocations
# ════════════════════════════════════════════════════════════════

def list_engineering_runs(limit: int = 25, repo: str | None = None) -> list[dict]:
    """Read the index file. Returns most-recent first."""
    if not INDEX_FILE.exists():
        return []
    out: list[dict] = []
    try:
        with INDEX_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    if repo and rec.get("repo") != repo:
                        continue
                    if rec.get("status") == "running":
                        # skip preliminary records (we wrote both pre + post)
                        continue
                    out.append(rec)
                except Exception:
                    continue
    except Exception:
        return []
    out.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return out[:limit]


def get_engineering_run(invocation_id: str) -> dict:
    """Read the full detail record for a single invocation."""
    p = LOG_DIR / f"{invocation_id}.json"
    if not p.exists():
        return {"ok": False, "error": "not found"}
    try:
        return {"ok": True, **json.loads(p.read_text(encoding="utf-8"))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def engineering_retro(days: int = 7) -> dict:
    """Pattern review: success rate, avg duration, top task classes."""
    cutoff = _now_pt() - timedelta(days=days)
    if not INDEX_FILE.exists():
        return {"ok": True, "window_days": days, "runs": 0}
    runs = []
    try:
        with INDEX_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    ts = datetime.fromisoformat(rec.get("started_at", ""))
                    if ts >= cutoff and rec.get("status") != "running":
                        runs.append(rec)
                except Exception:
                    continue
    except Exception:
        return {"ok": False, "error": "index read failed"}

    if not runs:
        return {"ok": True, "window_days": days, "runs": 0}

    total = len(runs)
    succ = sum(1 for r in runs if r.get("ok"))
    avg_dur = sum(r.get("duration_sec", 0) for r in runs) / max(1, total)
    by_class: dict = {}
    by_repo: dict = {}
    prs = []
    for r in runs:
        by_class[r.get("task_class","?")] = by_class.get(r.get("task_class","?"), 0) + 1
        by_repo[r.get("repo","?")] = by_repo.get(r.get("repo","?"), 0) + 1
        if r.get("pr_url"):
            prs.append(r["pr_url"])
    return {
        "ok": True,
        "window_days": days,
        "runs": total,
        "success_rate": round(succ / total, 2),
        "avg_duration_sec": round(avg_dur, 1),
        "by_task_class": by_class,
        "by_repo": by_repo,
        "prs_opened": prs[:30],
    }


# ════════════════════════════════════════════════════════════════
# AUTO-ROUTING — detect engineering intent in user messages
# ════════════════════════════════════════════════════════════════

# Strong signals — likely engineering work
ENG_KEYWORDS_HIGH = [
    r"\bfix (?:the |this |a )?(?:[\w\s-]{1,40}?)?(?:bug|error|issue|crash|regression)\b",
    r"\bthe bug is\b", r"\bbroken\b", r"\bcrashing\b",
    r"\bopen a pr\b", r"\bgit push\b", r"\bship the fix\b",
    r"\brefactor\b", r"\badd a (?:feature|tool|endpoint|column)\b",
    r"\bschema (?:fix|migration|update)\b", r"\badd column\b",
    r"\b(?:add|write) (?:a |new )?tests?\b",
    r"\bclaude (?:code|engineer|fix)\b",
    r"\bdispatch claude\b", r"\bfile a pr\b",
    r"\bself[- ]heal\b", r"\bself[- ]correct\b",
    r"\bstack trace\b", r"\btraceback\b",
    r"\bin (?:the )?(?:vector-?crm|iron[- ]mind) repo\b",
]

# Weak signals — needs more context
ENG_KEYWORDS_LOW = [
    r"\berror\b", r"\bbug\b", r"\bfailing\b", r"\bnot working\b",
    r"\bstack trace\b", r"\btraceback\b", r"\bregression\b",
]


def detect_engineering_intent(user_message: str) -> dict:
    """Returns {is_engineering: bool, confidence: 0-1, signals: [...]}."""
    if not user_message:
        return {"is_engineering": False, "confidence": 0.0, "signals": []}
    msg = user_message.lower()
    high_hits = [p for p in ENG_KEYWORDS_HIGH if re.search(p, msg)]
    low_hits = [p for p in ENG_KEYWORDS_LOW if re.search(p, msg)]
    score = (1.0 * len(high_hits)) + (0.3 * len(low_hits))
    score = min(1.0, score / 2.0)
    return {
        "is_engineering": score >= 0.6,
        "confidence": round(score, 2),
        "signals": (high_hits + low_hits)[:8],
    }


# ════════════════════════════════════════════════════════════════
# SELF-CORRECTION — Iron Mind monitors itself
# ════════════════════════════════════════════════════════════════

def diagnose_self_health() -> dict:
    """Scan recent log lines for diagnosable failures. Returns the most
    actionable issue it finds, or {ok: True, healthy: True}."""
    log_excerpt = _gather_recent_log_excerpt(200)
    if not log_excerpt:
        return {"ok": True, "healthy": True, "reason": "no log"}
    issues = []
    # Repeated [CRITIC] rejections on the same theme
    n_crit = log_excerpt.count("[CRITIC] rejected")
    if n_crit >= 5:
        issues.append({"severity": "medium",
                       "kind": "critic_storm",
                       "evidence": f"{n_crit} critic rejections in tail"})
    # Repeated 503 / API errors
    n_503 = log_excerpt.count("503 key#")
    if n_503 >= 8:
        issues.append({"severity": "low",
                       "kind": "upstream_flakiness",
                       "evidence": f"{n_503} API-503s in tail (likely transient)"})
    # Hit max iterations multiple times
    n_iter = log_excerpt.count("hit max iterations")
    if n_iter >= 3:
        issues.append({"severity": "high",
                       "kind": "iteration_loops",
                       "evidence": f"{n_iter} max-iter forces in tail"})
    # Tool import failures at boot
    if "NOT loaded:" in log_excerpt:
        issues.append({"severity": "high",
                       "kind": "module_load_failure",
                       "evidence": "module(s) failed to load on boot"})
    # Duplicate function declaration (the May 7 bug)
    if "Duplicate function declaration" in log_excerpt:
        issues.append({"severity": "high",
                       "kind": "schema_dedupe",
                       "evidence": "duplicate function declaration in TOOL_SCHEMAS"})
    # DARK DATA-FEED probe (2026-07-04): a dead live-fundamentals feed produces NO crash, so a
    # pure log scan passes it green -- yet it blinds the grader's cyclical override and a trailing-
    # trough F leaks through (the MU false-F, invisible for a full turn). Actively PROBE the feed
    # with a canary instead of only scanning logs for crashes.
    try:
        import iron_mind_market_data as _MKT
        _canary = _MKT.live_fundamentals("NVDA")
        if not _canary or not any(_canary.get(k) for k in
                                  ("EPS Growth Next Year", "Profit Margin", "Return on Invested Capital")):
            issues.append({"severity": "high", "kind": "dark_live_feed",
                           "evidence": "live-fundamentals feed returned NO data for canary NVDA -- the "
                                       "grader's forward feed is DARK; the cyclical override is blind "
                                       "(trailing-trough grades will leak, e.g. MU shows F)"})
    except Exception as _fe:
        issues.append({"severity": "medium", "kind": "live_feed_probe_error",
                       "evidence": f"live-fundamentals probe errored: {str(_fe)[:90]}"})
    # ALLOWLIST GAP probe (2026-07-04 audit): reads the boot-time allowlist audit. A scheduled
    # task naming a tool it can't reach fails SILENTLY (the 4-dark-Mondays class, 5 catches so
    # far) -- surfacing it here means the hourly self-heal watchdog catches the 6th automatically.
    try:
        _al = json.loads((BASE_DIR / "data" / "allowlist_audit.json").read_text(encoding="utf-8"))
        for _g in (_al.get("task_gaps") or []):
            issues.append({"severity": "high", "kind": "task_tool_unreachable",
                           "evidence": (f"scheduled task {_g.get('task')!r} references tool(s) not in "
                                        f"any MCP allowlist: {_g.get('unreachable_tools')} -- the task "
                                        f"fires but the call silently no-ops")})
    except Exception:
        pass   # no audit file yet (pre-first-boot) -- not an issue in itself
    if not issues:
        return {"ok": True, "healthy": True}
    return {"ok": True, "healthy": False, "issues": issues, "log_chars": len(log_excerpt)}


# ════════════════════════════════════════════════════════════════
# SELF-FIX — operator-approved 2026-06-12: Iron Mind repairs its own
# plumbing while Alex is away from the computer.
# ════════════════════════════════════════════════════════════════

# Hard rails injected into EVERY self-fix dispatch. Full autonomy on plumbing;
# the money-safety locks are not plumbing.
_SELF_FIX_RAILS = """
SELF-FIX HARD RAILS (operator-ratified, non-negotiable):
1. SUITE IS THE GATE: run `python -m pytest tests/ -q` (the full tests/ suite)
   and it must pass 100% BEFORE any pm2 restart or commit. A fix that breaks
   a pin is not a fix.
2. SAFETY LOCKS ARE OFF-LIMITS: never weaken, bypass, or remove the ARM
   fail-safe, the account wall (AGENTIC_ACCOUNT), position/sector caps,
   circuit breakers, wash-sale gates, the trade-consent gate, validate_sandbox
   rejections, or any tests/test_stress_*.py / test_audit_*.py pin. You may
   FIX a defect in them only by making them STRICTER or correct, with a pin.
3. NEVER arm/disarm trading, place/cancel orders, or touch real-account data.
4. NEVER restart, stop, or start any pm2 process -- no `pm2` commands at all.
   You write the fix, run the suite, and git commit (clear message). The
   RESTART is Alex's key: he replies 'deploy' on Telegram and code fires it
   (two-key doctrine -- brain proposes, code executes on his word). State in
   your summary which processes need the restart.
5. Report honestly: what broke, root cause, what changed, test count, what
   you could NOT fix. A truthful FAIL beats a cosmetic OK.
"""

_SELF_FIX_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "Bash",
                   "TodoWrite", "WebFetch", "WebSearch"]


def _engineer_report_line(result: dict, invocation_id: str = "") -> str:
    """Pure: the honest one-line completion summary for a finished engineer run.
    EVERY completed run reports its outcome (was a `pass` stub -> fail/no-op runs
    vanished silently, the 'dispatched but nothing happened' symptom, 2026-06-16).
    The deploy/stage message on the success path is a separate, later event."""
    result = result or {}
    iid = str(invocation_id or result.get("id") or "")[:8]
    sm = (result.get("summary") or "").strip()[:220]
    if result.get("no_op"):
        return (f"[engineering no-op] #{iid} — nothing needed changing: "
                f"{sm or (result.get('no_op_excerpt') or '')[:160]}")
    if result.get("ok"):
        fn = len(result.get("files_changed") or [])
        return (f"[engineering OK] #{iid} — {sm or 'done'} ({fn} file(s) changed). "
                + ("Deploy status follows." if fn else "No files changed; nothing to deploy."))
    err = result.get("error") or result.get("hint") or f"exit {result.get('exit_code')}"
    se = (result.get("stderr_excerpt") or "").strip()
    return (f"[engineering FAIL] #{iid} — {err}"
            + (f": {sm}" if sm else "")
            + ". Nothing was changed or deployed."
            + (f" stderr: {se[:180]}" if se else ""))


def self_fix(task: str, extra_context: str = "") -> dict:
    """DETACHED self-repair (no chat-turn deadline). Spawns claude_engineer on
    the iron-mind repo in a background thread and returns immediately; the
    bridge's own [engineering OK]/[engineering FAIL] summary reaches Alex's
    Telegram when the run completes. Built because the 2026-06-12 1:05 PM
    'fix yourself' attempt ran the repair INSIDE the chat turn and died at
    every hard limit (600s subprocess, 720s turn)."""
    if not isinstance(task, str) or len(task.strip()) < 20:
        return {"ok": False, "error": "describe the defect concretely (symptoms, "
                "what you saw, when) -- a vague task wastes a 1-hour engineer run"}

    # Self-fix dispatches are plumbing repairs, never trading-safety-core.
    # If the brain forgot RISK TIER, inject MEDIUM rather than let the
    # heuristic gate block the dispatch (the 17:10 2026-06-16 failure).
    if not _RISK_TIER_RE.search(task):
        task = f"RISK TIER: MEDIUM (self-fix plumbing repair)\n\n{task}"

    def _run():
        try:
            r = claude_engineer(
                task=task,
                repo="iron-mind",
                task_class="bug_fix",
                allowed_tools=list(_SELF_FIX_TOOLS),
                timeout_sec=3600,
                extra_context=_SELF_FIX_RAILS + ("\n" + extra_context if extra_context else ""),
            )
            _stage_pending_deploy(task, r if isinstance(r, dict) else {})
        except Exception as e:
            _LOG(f"[SELF-FIX] background run crashed: {type(e).__name__}: {e}")
            if _TG_SEND:
                try:
                    _TG_SEND(f"[engineering FAIL] self-fix dispatcher crashed: {e}")
                except Exception:
                    pass

    threading.Thread(target=_run, daemon=True, name="self_fix").start()
    _LOG(f"[SELF-FIX] dispatched detached engineer: {task[:120]!r}")
    return {"ok": True, "dispatched": True,
            "note": ("Self-fix engineer dispatched in the background (up to 60 min, "
                      "no chat deadline). When it finishes: a green PLUMBING fix "
                      "AUTO-DEPLOYS (restarts the fleet itself) and Alex just gets an "
                      "[auto-fix deploying] note he can 'revert'; a fix touching the "
                      "TRADING SAFETY core (trader/thesis) stages for his 'deploy' word. "
                      "Do NOT wait or poll -- finish the conversation now.")}


# THE ONE HARD LINE (operator-ratified 2026-06-12): a self-written change to
# the TRADING SAFETY SYSTEM may never auto-deploy -- a bug here moves real
# money, and a green suite can't prove a safety-lock change is correct (the
# change could weaken the very test that guards it). Touch these files and the
# deploy drops to two-key (Alex's 'deploy' word) no matter how green the run.
# Everything else self-heals and self-restarts autonomously.
_SAFETY_LOCK_FILES = ("iron_mind_trader.py", "iron_mind_thesis.py",
                      # 2026-06-15 red-team: the robinhood layer holds the SECOND
                      # account wall (_AGENTIC_ACCOUNT) and the only live-order
                      # submit (_submit_order_to_broker) -- editing it is a
                      # trading-safety change, so it is two-key ALWAYS too.
                      "iron_mind_robinhood.py")
_PENDING_DEPLOY_PATH = BASE_DIR / "data" / "pending_deploy.json"
# THE ARM PATTERN, applied to self-deploy (operator-ratified 2026-06-12).
# The capability is fully built but FAIL-SAFE OFF: with the switch off
# (default), even a green plumbing fix STAGES for Alex's 'deploy' word --
# identical to the two-key behavior. Only when Alex deliberately sets
# SELF_DEPLOY_AUTO=1 does a green plumbing fix auto-deploy + self-restart.
# Flipping the env var IS the specific act of authorization, exactly like
# arming the trader -- a generic 'full control' instruction must never be
# enough to wire an unattended agent into the live fleet. The trading-safety
# core (trader/thesis) is two-key ALWAYS, switch on or off.
_SELF_DEPLOY_ARM_ENV = "SELF_DEPLOY_AUTO"


def _self_deploy_armed() -> bool:
    """Read the switch from the .env FILE first, os.environ as fallback.
    File-first matters twice over: (1) the MCP server process -- where this
    tool actually executes -- never loads .env into os.environ, so an env-only
    read would silently report OFF forever; (2) file-read-per-call means Alex
    arms or DISARMS by editing one line, effective immediately, no restart --
    a kill switch you have to redeploy to use is not a kill switch."""
    val = None
    try:
        with open(BASE_DIR / ".env", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith(_SELF_DEPLOY_ARM_ENV + "="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    if val is None:
        val = os.environ.get(_SELF_DEPLOY_ARM_ENV, "")
    return val.strip().lower() in ("1", "true", "yes", "on")
# Same three processes the telegram deploy path restarts; defined here so the
# self_fix thread can fire an autonomous restart without importing telegram.
_FLEET_RESTART_CMD = "pm2 restart iron-mind-mcp iron-mind-trader iron-mind-telegram"


def _touches_safety_locks(files: list) -> list:
    """Return the changed files that are trading-safety surfaces."""
    return [f for f in (files or [])
            if any(str(f).replace("\\", "/").endswith(lock)
                   for lock in _SAFETY_LOCK_FILES)]


def _run_suite_gate(timeout: int = 420) -> tuple:
    """Deterministically RUN the full test suite as the real deploy gate.

    2026-06-15 red-team finding: the engineer's self-reported `tests_passed` is
    advisory and was never actually checked OR re-run -- every deploy (auto AND
    the human 'deploy') just fired the fleet restart, so the strongest stated
    guarantee ('the full suite gates every deploy') was pure honor-system. A
    green suite is the floor that makes auto-deploy safe, so we run it ourselves
    here, fail-CLOSED. Returns (passed: bool, one_line_summary: str).
    """
    try:
        r = subprocess.run([sys.executable, "-m", "pytest", "tests/", "-q"],
                           cwd=str(BASE_DIR), capture_output=True, text=True,
                           timeout=timeout,
                           creationflags=NO_WINDOW if os.name == "nt" else 0)
        lines = [ln for ln in (r.stdout or "").strip().splitlines() if ln.strip()]
        summary = lines[-1][:200] if lines else f"(no pytest output, rc={r.returncode})"
        return (r.returncode == 0, summary)
    except subprocess.TimeoutExpired:
        return (False, f"suite gate TIMED OUT after {timeout}s -- failing closed")
    except Exception as e:
        return (False, f"suite gate could not run ({type(e).__name__}: {e}) -- failing closed")


def _stage_pending_deploy(task: str, result: dict) -> None:
    """A green self-fix with real changes either AUTO-DEPLOYS (plumbing -- full
    autonomy, operator-approved 2026-06-12) or STAGES for Alex's 'deploy' word
    (anything touching the trading safety system). Records the commit SHA so a
    bad auto-deploy is one 'revert' word away from rollback."""
    files = result.get("files_changed") or []
    if not (result.get("ok") and files):
        return   # FAIL or no-op: the bridge's own summary already told Alex
    sha = _current_head_sha()
    # SAFETY GATE keys on the GIT-DERIVED change set unioned with the LLM's
    # self-report (2026-06-15) -- never the LLM's claim alone. An engineer that
    # edits iron_mind_trader.py but omits it from files_changed (LLM error /
    # truncated JSON) would otherwise auto-deploy a trading-safety change that is
    # supposed to be two-key ALWAYS. The git diff can't be fooled.
    gate_files = sorted(set(files) | set(_git_changed_files(sha)))
    safety_hits = _touches_safety_locks(gate_files)
    pending = {
        "id": uuid.uuid4().hex[:8],
        "staged_at": _now_pt().isoformat(),
        "staged_at_epoch": time.time(),
        "task": task[:400],
        "summary": str(result.get("summary") or "")[:400],
        "files_changed": files[:40],
        "tests_passed": bool(result.get("tests_passed")),
        "commit_sha": sha,
        "safety_gated": bool(safety_hits),
    }

    # TWO-KEY when EITHER the safety core was touched OR self-deploy is not
    # armed. A safety-core change is two-key always; a plumbing change is
    # two-key until Alex flips SELF_DEPLOY_AUTO=1.
    if safety_hits or not _self_deploy_armed():
        pending["status"] = "ready"
        _write_pending(pending)
        if _TG_SEND:
            try:
                if safety_hits:
                    _TG_SEND(
                        f"[deploy ready -- YOUR KEY] self-fix #{pending['id']} touched the "
                        f"trading safety system ({', '.join(safety_hits)}) -- this needs your "
                        f"word even when green, and always will. {pending['summary'] or task[:160]}. "
                        "Reply 'deploy' within 24h; anything else leaves it staged.")
                else:
                    _TG_SEND(
                        f"[deploy ready] self-fix #{pending['id']} is green and staged: "
                        f"{pending['summary'] or task[:200]} ({len(files)} file(s), suite passed). "
                        "Reply 'deploy' within 24h to make it live "
                        "(auto-deploy is off -- flip SELF_DEPLOY_AUTO to let plumbing self-ship).")
            except Exception:
                pass
        return

    # AUTO-DEPLOY GATE: armed + plumbing + money-safety untouched -- but a green
    # suite is the floor, and we RUN it here rather than trust the engineer's
    # self-report (2026-06-15 red-team). Fail-closed: a red/uncertain suite does
    # NOT auto-ship -- it downgrades to staged-for-Alex so nothing breaks live.
    _suite_ok, _suite_sum = _run_suite_gate()
    if not _suite_ok:
        pending["status"] = "ready"
        pending["suite_gate"] = _suite_sum
        _write_pending(pending)
        if _TG_SEND:
            try:
                _TG_SEND(
                    f"[auto-deploy BLOCKED] self-fix #{pending['id']} was NOT shipped -- the "
                    f"full suite did not come back green when I re-ran it ({_suite_sum}). "
                    f"It's committed + staged ({pending['summary'] or task[:160]}); fix the "
                    "suite or say 'revert' to drop the commit. I will not auto-ship a red build.")
            except Exception:
                pass
        return
    # AUTO-DEPLOY: armed + plumbing fix + suite VERIFIED green + money-safety untouched.
    # Fire the fleet restart now; boot-side confirmation closes the loop. Reversible.
    pending["status"] = "deploying"
    pending["suite_gate"] = _suite_sum
    pending["auto"] = True
    pending["deploy_started"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    _write_pending(pending)
    if _TG_SEND:
        try:
            _TG_SEND(
                f"[auto-fix deploying] #{pending['id']} -- {pending['summary'] or task[:200]} "
                f"({len(files)} file(s); full suite re-run GREEN: {_suite_sum}; safety core "
                "untouched). Restarting the fleet now; I'll confirm when it's back. "
                "Reply 'revert' if it misbehaves.")
        except Exception:
            pass
    try:
        import iron_mind_subprocess_safe as _S
        _S.pm2(["restart", "iron-mind-mcp", "iron-mind-trader", "iron-mind-telegram"], detach=True)
    except Exception as e:
        _LOG(f"[SELF-FIX] auto-deploy restart failed: {e}")


def _write_pending(pending: dict) -> None:
    try:
        _PENDING_DEPLOY_PATH.write_text(json.dumps(pending, indent=1), encoding="utf-8")
    except Exception as e:
        _LOG(f"[SELF-FIX] pending-deploy write failed: {e}")


def _current_head_sha() -> str | None:
    try:
        import subprocess as _sp
        r = _sp.run(["git", "-C", str(BASE_DIR), "rev-parse", "HEAD"],
                    capture_output=True, text=True, timeout=10)
        return (r.stdout or "").strip() or None
    except Exception:
        return None


def _git_changed_files(sha: str | None) -> list:
    """The files actually changed by commit `sha`, from the GIT DIFF -- the
    deterministic source of truth for the safety gate (2026-06-15). The
    engineer's self-reported files_changed JSON can be wrong/truncated; a
    trader/thesis edit omitted from it would slip past the two-key gate under
    auto-deploy. Returns [] on any failure (caller unions with the LLM list, so
    the gate never sees FEWER files than reality)."""
    if not sha:
        return []
    try:
        import subprocess as _sp
        r = _sp.run(["git", "-C", str(BASE_DIR), "show", "--pretty=format:",
                     "--name-only", sha],
                    capture_output=True, text=True, timeout=10)
        return [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    except Exception:
        return []


# ════════════════════════════════════════════════════════════════
# TOOL REGISTRATION (consumed by iron_mind_v6 boot)
# ════════════════════════════════════════════════════════════════

def quick_fix(file: str, old_string: str, new_string: str,
              why: str = "") -> dict:
    """FAST in-turn self-repair — the "fix it in front of you" path (2026-06-16).

    self_fix dispatches a 60-min DETACHED engineer; right for big/exploratory work
    but a black box Alex never sees, and absurd overkill for a one-line repair.
    quick_fix is the opposite: a DETERMINISTIC single-edit fix done IN THE TURN,
    gated by the real test suite, AUTO-REVERTED on any failure, reported back
    immediately. It is Claude-Code's own edit→test→deploy loop, code-enforced:

      1. apply old_string → new_string in `file` (must match EXACTLY ONCE)
      2. AST-check (.py) → on fail: revert, report (nothing shipped)
      3. run the full test suite → on red: revert, report the failure (nothing shipped)
      4. on green: commit (+push), then deploy via the SAME safety gate as self_fix —
         trader/thesis/robinhood = TWO-KEY ALWAYS (stage, never auto-ship); other
         "plumbing" auto-deploys only when SELF_DEPLOY_AUTO is armed, else staged for
         Alex's 'deploy'. The fleet restart is DELAYED a few seconds so this tool's
         result returns before mcp recycles under it.

    Use for SURGICAL fixes (a guard, a band, a constant, a typo, a prompt line).
    For multi-file or exploratory work use self_fix (detached). A safety-lock change
    is tested in-turn but can ONLY stage — quick_fix never auto-ships money-safety.
    Returns {ok, deployed|staged|reverted, commit, suite, note/error}.
    """
    import subprocess as _sp
    import ast as _ast
    if not (isinstance(file, str) and file.strip()):
        return {"ok": False, "error": "file is required"}
    if not (isinstance(old_string, str) and old_string):
        return {"ok": False, "error": "old_string is required (exact text to replace)"}
    if old_string == new_string:
        return {"ok": False, "error": "old_string and new_string are identical — no change"}
    base = os.path.realpath(str(BASE_DIR))
    fp = file if os.path.isabs(file) else os.path.join(base, file)
    fp = os.path.realpath(fp)
    if not (fp == base or fp.startswith(base + os.sep)):
        return {"ok": False, "error": f"path escapes the repo: {file}"}
    if not os.path.exists(fp):
        return {"ok": False, "error": f"no such file: {file}"}
    rel = os.path.relpath(fp, base).replace("\\", "/")
    try:
        with open(fp, encoding="utf-8") as _f:
            original = _f.read()
    except Exception as e:
        return {"ok": False, "error": f"could not read {rel}: {e}"}
    n = original.count(old_string)
    if n == 0:
        return {"ok": False, "error": "old_string not found (must match EXACTLY, including whitespace)"}
    if n > 1:
        return {"ok": False, "error": f"old_string appears {n}× — add surrounding context so it's unique"}
    updated = original.replace(old_string, new_string, 1)

    def _revert():
        try:
            with open(fp, "w", encoding="utf-8") as _f:
                _f.write(original)
        except Exception as e:
            _LOG(f"[QUICK-FIX] REVERT FAILED for {rel}: {e}")

    try:
        with open(fp, "w", encoding="utf-8") as _f:
            _f.write(updated)
    except Exception as e:
        return {"ok": False, "error": f"write failed: {e}"}

    if rel.endswith(".py"):
        try:
            _ast.parse(updated)
        except SyntaxError as e:
            _revert()
            return {"ok": False, "reverted": True,
                    "error": f"edit produced a syntax error ({e}); reverted, nothing shipped"}

    passed, summary = _run_suite_gate()
    if not passed:
        _revert()
        return {"ok": False, "reverted": True, "suite": summary,
                "error": f"test suite RED after the edit ({summary}); reverted, nothing shipped"}

    msg = f"quick_fix: {why.strip() or ('edit ' + rel)}\n\nIn-turn surgical self-repair (suite green)."
    try:
        _sp.run(["git", "-C", base, "add", rel], capture_output=True, text=True,
                timeout=30, creationflags=NO_WINDOW if os.name == "nt" else 0)
        cr = _sp.run(["git", "-C", base, "commit", "-m", msg], capture_output=True,
                     text=True, timeout=30, creationflags=NO_WINDOW if os.name == "nt" else 0)
        if cr.returncode != 0:
            return {"ok": False, "error": f"suite green but commit failed: "
                    f"{((cr.stderr or '') + (cr.stdout or ''))[:200]}"}
    except Exception as e:
        return {"ok": False, "error": f"commit error: {e}"}
    sha = _current_head_sha()
    try:
        _sp.run(["git", "-C", base, "push"], capture_output=True, text=True,
                timeout=60, creationflags=NO_WINDOW if os.name == "nt" else 0)
    except Exception:
        pass   # push is best-effort; the fix is committed + will deploy locally

    gate_files = sorted(set([rel]) | set(_git_changed_files(sha)))
    safety_hits = _touches_safety_locks(gate_files)
    pid = uuid.uuid4().hex[:8]
    if safety_hits or not _self_deploy_armed():
        _write_pending({"id": pid, "status": "ready", "task": why[:400],
                        "summary": (why or rel)[:400], "files_changed": gate_files,
                        "commit_sha": sha, "safety_gated": bool(safety_hits),
                        "via": "quick_fix", "staged_at_epoch": time.time()})
        reason = (f"touches the trading-safety core ({', '.join(safety_hits)}) — two-key ALWAYS"
                  if safety_hits else "auto-deploy is off (SELF_DEPLOY_AUTO)")
        return {"ok": True, "deployed": False, "staged": True, "id": pid,
                "commit": sha, "suite": summary,
                "note": f"Fixed + suite-green + committed, but STAGED ({reason}). "
                        f"Say 'deploy' to ship #{pid}, or 'revert' to drop it."}

    # armed + plumbing + green: deploy with a DELAYED restart so this result
    # returns to the brain before mcp recycles under us.
    try:
        import iron_mind_subprocess_safe as _S
        if os.name == "nt":
            # hidden cmd (SW_HIDE + CREATE_NO_WINDOW, NO shell=True) so the delayed
            # restart never flashes a console; pm2 resolves via PATH inside cmd.
            _sp.Popen(["cmd", "/c", f"timeout /t 4 >nul & {_FLEET_RESTART_CMD}"],
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                      creationflags=NO_WINDOW, startupinfo=_S.hidden_startupinfo())
        else:
            _sp.Popen(["sh", "-c", f"sleep 4; {_FLEET_RESTART_CMD}"],
                      stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
    except Exception as e:
        return {"ok": True, "deployed": False, "staged": True, "commit": sha,
                "error": f"committed + green but restart dispatch failed: {e}; say 'deploy' to retry"}
    return {"ok": True, "deployed": True, "id": pid, "commit": sha, "suite": summary,
            "files": gate_files,
            "note": "Fixed, suite green, committed — fleet restarting now (~5s) to load it. "
                    "Reply 'revert' if it misbehaves."}


ENGINEERING_TOOL_IMPLS = {
    "self_fix": self_fix,
    "quick_fix": quick_fix,
    "claude_engineer": claude_engineer,
    "claude_status": claude_status,
    "list_engineering_runs": list_engineering_runs,
    "get_engineering_run": get_engineering_run,
    "engineering_retro": engineering_retro,
    "diagnose_self_health": diagnose_self_health,
    # auto_self_correct registered after definition below
}



def auto_self_correct(force: bool = False) -> dict:
    """If diagnose_self_health finds something high-severity, dispatch Claude
    on it (in PR-only iron-mind mode). Returns the dispatch result or a
    no-action verdict."""
    cfg = _load_config()
    if not cfg.get("self_correction_enabled", True):
        return {"ok": True, "dispatched": False, "reason": "disabled in config"}
    diag = diagnose_self_health()
    if diag.get("healthy"):
        return {"ok": True, "dispatched": False, "reason": "healthy"}
    issues = diag.get("issues", [])
    high = [i for i in issues if i.get("severity") == "high"]
    if not high and not force:
        return {"ok": True, "dispatched": False,
                "reason": "no high-severity issues",
                "issues_seen": issues}
    top = high[0] if high else issues[0]
    task = (
        f"Iron Mind self-diagnosed an issue: {top['kind']} -- {top['evidence']}.\n"
        f"Read the recent log tail (already attached) and the Iron Mind codebase. "
        f"Identify the root cause and produce a minimal patch. PR-only delivery -- "
        f"do NOT auto-merge. Iron Mind itself is what's running, so be surgical."
    )
    return claude_engineer(
        task=task,
        repo="iron-mind",
        task_class="bug_fix",
        include_self_log=True,
    )


_SELF_HEAL_STATE_PATH = BASE_DIR / "data" / "self_heal_watchdog.json"
_SELF_HEAL_DISPATCH_COOLDOWN = 6 * 3600   # don't re-dispatch the SAME issue within 6h
_SELF_HEAL_MIN_STRIKES = 2                 # confirm on 2 consecutive runs before dispatch (transient-proof)


def _read_self_heal_state() -> dict:
    try:
        return json.loads(_SELF_HEAL_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_self_heal_state(st: dict) -> None:
    try:
        _SELF_HEAL_STATE_PATH.write_text(json.dumps(st, indent=1), encoding="utf-8")
    except Exception as e:
        _LOG(f"[SELF-HEAL] state write failed: {e}")


def _pending_deploy_is_staged() -> bool:
    """True if a self-fix is already staged waiting on Alex's 'deploy' word -- don't
    pile a second engineer on top of one that's already queued for his key."""
    try:
        p = json.loads(_PENDING_DEPLOY_PATH.read_text(encoding="utf-8"))
        return bool(p) and p.get("status") in ("ready", "staged", None)
    except Exception:
        return False


def run_self_heal_watchdog(notify: bool = True, force: bool = False) -> dict:
    """The scheduled heartbeat that makes self-repair actually AUTONOMOUS (2026-07-04).

    The machinery (canary -> high-sev -> auto_self_correct -> engineer -> STAGED for Alex)
    already existed but NOTHING ran it on a clock -- so a dark feed at 3am sat undetected
    until someone chatted. This runs diagnose_self_health on a schedule and, on a CONFIRMED
    high-severity self-issue, dispatches the engineer to draft a fix that STAGES for Alex's
    one-word deploy (two-key intact -- it never auto-ships the safety core). Bounded so it
    can't spam-dispatch: needs 2 consecutive strikes (transient-proof), a 6h per-issue
    cooldown, and it stands down entirely if a fix is already staged. ALWAYS pings Alex on a
    confirmed issue so he's never blind, even when it doesn't re-dispatch. Read-mostly; the
    only action it can take is the same staged, two-key self-fix the brain could already fire.
    """
    diag = diagnose_self_health()
    st = _read_self_heal_state()
    now = time.time()

    if diag.get("healthy"):
        if st:                                   # clear strikes once we're clean again
            _write_self_heal_state({})
        return {"ok": True, "healthy": True, "action": "none"}

    issues = diag.get("issues", []) or []
    high = [i for i in issues if i.get("severity") == "high"]
    if not high and not force:
        return {"ok": True, "healthy": False, "action": "none",
                "note": f"{len(issues)} non-high issue(s), no dispatch", "issues": issues}

    top = (high[0] if high else issues[0])
    kind = top.get("kind", "unknown")
    strikes = (st.get("strikes", 0) + 1) if st.get("kind") == kind else 1
    last_dispatch = st.get("last_dispatch_epoch", 0) if st.get("kind") == kind else 0
    new_state = {"kind": kind, "strikes": strikes, "last_seen_epoch": now,
                 "last_dispatch_epoch": last_dispatch, "evidence": top.get("evidence", "")[:200]}

    # Stand down if a fix is already queued for Alex's key (don't stack engineers).
    if _pending_deploy_is_staged():
        _write_self_heal_state(new_state)
        if notify and _TG_SEND:
            try:
                _TG_SEND(f"[self-heal] still seeing '{kind}' but a fix is already STAGED — "
                         f"reply 'deploy' to ship it. ({top.get('evidence','')[:120]})")
            except Exception:
                pass
        return {"ok": True, "healthy": False, "action": "await_deploy", "kind": kind, "strikes": strikes}

    cooling = (now - last_dispatch) < _SELF_HEAL_DISPATCH_COOLDOWN if last_dispatch else False
    confirmed = strikes >= _SELF_HEAL_MIN_STRIKES

    if force or (confirmed and not cooling):
        new_state["last_dispatch_epoch"] = now
        _write_self_heal_state(new_state)
        _LOG(f"[SELF-HEAL] dispatching engineer on confirmed high-sev '{kind}' (strike {strikes})")
        disp = auto_self_correct(force=True)     # diagnose already done; force the staged dispatch
        if notify and _TG_SEND:
            try:
                _TG_SEND(f"🩺 [self-heal] confirmed '{kind}' — dispatched an engineer to draft a fix. "
                         f"It STAGES for your 'deploy' (nothing ships to the safety core on its own). "
                         f"{top.get('evidence','')[:140]}")
            except Exception:
                pass
        return {"ok": True, "healthy": False, "action": "dispatched", "kind": kind,
                "strikes": strikes, "dispatch": disp}

    # Confirmed-but-cooling, or first strike (possible transient): record + soft-ping, no dispatch.
    _write_self_heal_state(new_state)
    if notify and _TG_SEND and confirmed:        # only ping once it's past the transient window
        try:
            _TG_SEND(f"[self-heal] '{kind}' persists but a fix was dispatched recently (6h cooldown) — "
                     f"not re-dispatching. {top.get('evidence','')[:120]}")
        except Exception:
            pass
    return {"ok": True, "healthy": False,
            "action": ("cooldown" if cooling else "watching"),
            "kind": kind, "strikes": strikes,
            "note": ("awaiting cooldown" if cooling else f"strike {strikes}/{_SELF_HEAL_MIN_STRIKES} — "
                     "confirming it's not transient before dispatch")}


# Scheduled hourly by iron_mind_v6 boot; the prompt calls this ONE tool and reports.
SELF_HEAL_SCHEDULER_TASK = {
    "name": "self_heal_watchdog",
    "prompt": (
        "[SELF-HEAL WATCHDOG — hourly]\n\n"
        "Call iron_mind_claude.run_self_heal_watchdog(). It probes your own health (incl. the "
        "live-data canary) and, on a CONFIRMED high-severity self-issue, dispatches an engineer to "
        "draft a fix that STAGES for Alex's 'deploy'. It self-bounds (2-strike confirm + 6h cooldown "
        "+ stands down if a fix is already staged) and pings Alex itself. If it returns action 'none' "
        "or 'watching', output exactly NO_ACTION — do not narrate."
    ),
    "trigger": {"type": "interval", "minutes": 60},
    "window_note": "Self-heal watchdog — hourly detect + staged auto-fix",
}


# Register the post-definition tool now that the function exists.
ENGINEERING_TOOL_IMPLS["auto_self_correct"] = auto_self_correct
ENGINEERING_TOOL_IMPLS["run_self_heal_watchdog"] = lambda **_kw: run_self_heal_watchdog(notify=False)
