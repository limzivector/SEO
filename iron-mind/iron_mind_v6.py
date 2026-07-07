"""
Iron Mind v6.0 — Tool-calling Agent

Entry point. Runs alongside v5.6 (different process, different launcher flag).
Shares data/ directory with v5.6 — meals, memory, narrative, theory all unified.

Architectural shift from v5.6: every state-touching operation goes through
iron_mind_tools.dispatch(). The model never generates state — it queries via
function calls. The 'phantom log' class of bug from April 29 is structurally
impossible here.

Run with: python iron_mind_v6.py
"""
from __future__ import annotations

# _surgery_v5_applied -- 2026-05-23
# _surgery_v4_applied -- 2026-05-22
# Self-alias to kill the double module-load bug.
#
# When `python iron_mind_v6.py` runs, this file gets registered in
# sys.modules ONLY as "__main__". Downstream modules (iron_mind_agents,
# iron_mind_health_monitor, model_router, iron_mind_tasks, self_audit,
# iron_mind_trading, etc.) do `import iron_mind_v6 as V6` or
# `from iron_mind_v6 import X` — at which point Python sees "iron_mind_v6"
# is NOT in sys.modules and re-loads this file from disk, re-executing
# EVERY module-level statement. The result: all 18 "[v6] X loaded" prints
# fire twice, all 198 tool registrations happen twice, and the dedupe
# layer silently drops the second copies. The first iron_mind_agents
# import at line 53 below was firing the cascade because line 45 of
# agents does `from iron_mind_v6 import BANNED_FLUFF_PHRASES` at module
# level.
#
# By aliasing __main__ to "iron_mind_v6" in sys.modules BEFORE any other
# import runs, all downstream `import iron_mind_v6` calls resolve to the
# already-running module and skip the re-execution path entirely.
import sys as _sys_alias_boot
if __name__ == "__main__":
    _sys_alias_boot.modules["iron_mind_v6"] = _sys_alias_boot.modules["__main__"]

import os as _os_boot
_env_path = _os_boot.path.join(_os_boot.path.dirname(_os_boot.path.abspath(__file__)), ".env")
if _os_boot.path.exists(_env_path):
    with open(_env_path, encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _, _v = _line.partition("=")
                _v = _v.strip().strip('"').strip("'")
                _os_boot.environ.setdefault(_k.strip(), _v)

# Commander telegram routing retired 2026-05-10. Strip any
# COMMANDER_* vars that linger in the process env so no downstream code can
# accidentally route through the dead bot. The Archive/commander_v1/ copy
# documents the retirement; .env has been scrubbed.
_commander_leaks = [_k for _k in list(_os_boot.environ.keys())
                    if _k.upper().startswith("COMMANDER_")]
for _k in _commander_leaks:
    print(f"[v6] COMMANDER var '{_k}' present in env — Commander is retired "
          f"(Phase 2A.17). Unsetting; downstream code MUST NOT route to it.",
          flush=True)
    _os_boot.environ.pop(_k, None)

import json
import os
import re
import sys
import threading
import time

CONTEXT_BUDGET = False  # Set to True to enable Phase D token optimization
_EPISODES_CACHE = None
_EPISODES_CACHE_MTIME = 0
import traceback
import urllib.request
import urllib.parse
import base64
from datetime import datetime, timedelta

# Force UTF-8 on stdout/stderr so any unicode char in log() never crashes the process.
# On Windows the default encoding is CP1252 which cannot encode arrows, emojis, etc.
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass
from zoneinfo import ZoneInfo

# BANNED_FLUFF_PHRASES imported from iron_mind_constants so
# iron_mind_agents can also import it without triggering a full v6 re-execution.
# Re-exported here for backward compatibility with any caller still doing
# `from iron_mind_v6 import BANNED_FLUFF_PHRASES`.
# MUST stay above the `import iron_mind_agents` line — see Phase 2A.45 note.
from iron_mind_constants import BANNED_FLUFF_PHRASES  # noqa: E402 (before agents import)

# Local modules — shared with v5.6 only via data/ dir
import iron_mind_tools as TOOLS
import iron_mind_agents as AGENTS
import iron_mind_subagents as SUBAGENTS
import iron_mind_outcomes as OUTCOMES
import iron_mind_onboarding as ONBOARD

# Phase 2A — Surgeon Mode outbound governor.
# Wraps every Telegram-bound message through filter(msg, severity, tag).
# 24h shadow window after first boot — see surgeon_mode.shadow_status().
try:
    import surgeon_mode as SURGEON
    print(f"[v6] Surgeon Mode loaded (enabled={SURGEON.SURGEON_ENABLED}, shadow={SURGEON.shadow_status()})", flush=True)
except Exception as _sme:
    SURGEON = None
    print(f"[v6] Surgeon Mode NOT loaded: {_sme}", flush=True)


# Reliability triage. Queues incoming requests when Gemini
# is in a 503 storm or the Claude Code subprocess can't auth; replays
# them on recovery; fires a Telegram alert if the listener stalls > 5min
# with queued work pending. Wired below at main() so tg_send is defined.
try:
    import iron_mind_health_monitor as HEALTH
    print(f"[v6] Health monitor loaded", flush=True)
except Exception as _hme:
    HEALTH = None
    print(f"[v6] Health monitor NOT loaded: {_hme}", flush=True)

# ════════════════════════════════════════════════════════════════
# SENTINEL (Autonomous Ops Watchdog)
# Probes CRM endpoints, Maton, Supabase every 10 min.
# On failure: TG alert + structured fix_request to Cowork via bridge.
# Cowork diagnoses, fixes, deploys, confirms — no human relay needed.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_sentinel as SENTINEL
    print("[v6] Sentinel loaded (10-min probe cycle — CRM/Maton/Supabase/boot failures)", flush=True)
except Exception as _sent_err:
    SENTINEL = None
    print(f"[v6] Sentinel NOT loaded: {_sent_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# CONFIG
# ════════════════════════════════════════════════════════════════

VERSION = "v11.0"

TELEGRAM_TOKEN = os.environ.get("IRON_MIND_TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("IRON_MIND_TELEGRAM_CHAT_ID", "8353060377")
# Becerra HQ group chat — Iron Mind responds here as well as the private channel.
# Set BECERRA_GROUP_CHAT_ID in .env to the group's negative chat ID.
BECERRA_GROUP_CHAT_ID = os.environ.get("BECERRA_GROUP_CHAT_ID", "").strip()
if not TELEGRAM_TOKEN:
    raise RuntimeError("IRON_MIND_TELEGRAM_TOKEN not set in env — Iron Mind cannot boot without Telegram credentials")
# 2026-06-25: Gemini fully ripped out (Alex's call — all keys dead, brain is 100%
# Opus 4.8). Hardcoded empty so the optional Gemini add-ons (vision leg, video
# ingest, code_exec, Google TTS) stay permanently OFF even if keys reappear in env.
# Every boot guard below already degrades to "NOT loaded" on an empty key set.
GEMINI_KEYS = []
# Claude Max is the spine. The brain reasons on `claude -p` (Opus 4.8) and the
# router's "Gemini" tiers ride a LOCAL Antigravity subprocess that needs no API
# keys. GEMINI_KEYS feed only four OPTIONAL add-ons — the vision Gemini leg,
# video ingestion, the code_exec tool, and Google TTS — and each is already
# boot-guarded with try/except, degrading to "NOT loaded" / text-only on absence.
# So an empty or expired key set must NEVER block boot.
#
# This was a hard RuntimeError until 2026-06-20. That meant stale Gemini keys
# could take the ENTIRE Claude-Max brain offline at startup — a single point of
# failure on a dependency the brain doesn't even use for reasoning. Bulletproofed:
# the brain now always boots on Claude Max; only the Gemini extras degrade.
if not GEMINI_KEYS:
    print("[v6] WARN: no Gemini API keys in env — Claude Max brain boots normally; "
          "Gemini-only extras (vision leg, video ingest, code_exec, Google TTS) "
          "degrade gracefully.", flush=True)

# Gemini model lineup refresh (2026-05-12).
# Google deprecated gemini-3-pro-preview on 2026-03-09 and moved Flash +
# Flash-Lite from preview to GA. Iron Mind has been hitting 404s on the
# Pro path. New canonical names per Google's current API docs:
#   • gemini-3.5-flash         — GA Flash (Google I/O 2026, replaces gemini-3-flash-preview)
#   • gemini-3.1-flash-lite    — GA stable Flash-Lite, parsing + critic
#   • gemini-3.1-pro-preview   — current Pro preview (gemini-3-pro-preview shut down 2026-03-09)
MODEL_FLASH = "gemini-2.5-flash"
MODEL_LITE  = "gemini-3.1-flash-lite"
MODEL_PRO   = "gemini-3.1-pro-preview"  # planner / hard-thinking subagent


PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

# Commander leak deny-list. The retired Commander bot reused
# Alex's Telegram chat (8353060377), so a chat-ID allow-list (TELEGRAM_CHAT_ID)
# is the operational guarantee. The deny-list below is the structural hook
# required by the spec — if a distinct Commander-only chat ID ever surfaces,
# add it as a string entry. The bot-token prefix list catches the case where a
# stale Commander token slips back into IRON_MIND_TELEGRAM_TOKEN. Every block
# and every audit hit lands in data/commander_leak_audit.jsonl so leak sources
# are debuggable instead of guessed at.

# Agent loop limits
MAX_AGENT_ITERATIONS = 60      # max tool-call rounds — raised 2026-05-17 (was 12; elite agents do 100+)
SAFE_DEDUP_TOOLS = {
    "get_profile",
    "get_business_id_for_brand",
    "list_queued_tasks",
    "get_current_weight",
    "get_today_macros",
    "read_preferences",
    "get_remaining_macros",
    "bmr_calc",
    "macro_split"
}
MAX_OUTPUT_TOKENS_CHAT = 6000
DEFAULT_TEMPERATURE = 0.6      # Gemini 3 recommendation: keep near default

# Daily quota
API_LIMIT_FLASH = 600
API_LIMIT_LITE  = 1500
api_calls = {"flash": 0, "lite": 0, "day": None}
gemini_lock = threading.Lock()

# Boot suppression: don't dump boot message into active conversations

# Proactive engine
# daily cap raised to 5 as an ABUSE CIRCUIT BREAKER,
# not a target. The LLM prompt's 3-question gate is the real throttle.
# Correct behavior is 0-1 pings per day. Silence is success, not failure.
# Interval: 20 min. Cooldown: 2h between pings (was 90 min).
PROACTIVE_QUIET_HOURS = (22, 6)

# ════════════════════════════════════════════════════════════════
# Severity-tiered proactive caps + scheduler bypass.
# CRITICAL pings never get suppressed by a daily cap. Scheduled tasks
# (TASKS, run_daily_audit, run_strategic_cycle, Sunday Strategic Review)
# pass scheduled_bypass=True and skip ALL cap+cooldown logic.
# ════════════════════════════════════════════════════════════════


# ════════════════════════════════════════════════════════════════
# Prompt string constants extracted to iron_mind_prompt.py.
# BANNED_FLUFF_PHRASES is already imported above from iron_mind_constants.
# All other prompt constants are imported here from iron_mind_prompt so
# they remain importable from v6 (e.g. `from iron_mind_v6 import SYSTEM_PROMPT`).
# ════════════════════════════════════════════════════════════════
from iron_mind_prompt import (
    DIRECT_ANSWER_RULE,
    VISION_GROUNDING_RULE,
    OUTBOUND_TAGGING_RULE,
    LEGENDARY_COMPOUNDER_RULE,
    TELEGRAM_FORMAT_RULE,
    IRON_MIND_IDENTITY,
    SYSTEM_PROMPT,
    _PROMPT_CACHE,
    _PROMPT_CACHE_TTL,
    _invalidate_prompt_cache,
)

# ════════════════════════════════════════════════════════════════
# ADVISOR FAST PATH — v11.1
#
# Iron Mind has two jobs with fundamentally different requirements:
#
#   AGENT MODE  — Operational tasks (log meal, check AR, dispatch job,
#                 run portfolio scan). Needs tools, verification, CRITIC,
#                 full grounding pipeline. Every guard was earned in blood.
#
#   ADVISOR MODE — Judgment questions (is this the right move?, what am I
#                 missing?, is this person screwing me?). Needs the model's
#                 full intelligence and NOTHING ELSE. Tools slow it down.
#                 CRITIC rules destroy it. One clean pass at Tier.DEPTH.
#
# Routing fires at the top of agent_chat() before the main loop.
# Misclassification falls through to agent mode (safe default).
# ════════════════════════════════════════════════════════════════

# Words/phrases that indicate the user wants JUDGMENT, not data/action.
_ADVISOR_JUDGMENT_SIGNALS = frozenset([
    "is this", "is this right", "is this smart", "is this worth",
    "should i", "should we", "would you", "what would you",
    "what am i missing", "what are we missing", "what are you missing",
    "be straight", "be honest", "straight with me", "honest with me",
    "your take", "what do you think", "what's your read", "your read",
    "right move", "smart move", "bad move", "wrong move",
    "bad idea", "good idea", "makes sense", "doesn't make sense",
    "worth it", "worth the risk", "worth keeping",
    "help me think", "am i wrong", "are we wrong", "is it worth",
    "do i", "is it smart", "do you think", "am i overthinking",
    "is there a better way", "am i missing something",
    "what's the play", "what's the move", "what's the risk",
    "what do you see", "what are you seeing",
    # Financial judgment — all investment thinking routes to Opus.
    # Data pulls (how much, what price, portfolio value) stay agent.
    "should i buy", "should i sell", "should i hold",
    "is a good stock", "is a bad stock", "is a good investment",
    "is overvalued", "is undervalued", "is fairly valued",
    "worth buying", "worth selling", "worth holding",
    "what do you think of", "your view on", "your thesis on",
    "is the right allocation", "is my allocation", "portfolio too",
    "too concentrated", "too diversified", "trim", "add to",
    "conviction on", "thesis on", "bull case", "bear case",
    "what's the thesis", "what's the moat", "is the moat",
    "position sizing", "how much to put", "rotate out", "rotate into",
    "long term hold", "long-term hold", "sell the position",
    "cut the position", "exit the position", "double down",
    "is it a good time", "time to buy", "time to sell",
    "macro risk", "rate risk", "recession risk",
    # Strategic / business judgment — routes to Opus.
    # Operational execution (log, schedule, send) stays agent.
    "should we hire", "should i hire", "is this person", "right for the role",
    "is this a good deal", "is this a good opportunity", "is this worth pursuing",
    "is this the right decision", "honest opinion", "honest take", "your honest",
    "be real with me", "is this a mistake", "am i making a mistake",
    "should we take this", "should we pass", "should we partner",
    "should we expand", "should we cut", "right call", "wrong call",
    "is this legit", "red flag", "green flag", "is this a trap",
    "thoughts on hiring", "is this person worth",
    "what's the right price", "right price for",
    "opinion on", "your opinion", "thoughts on this",
    "rate this", "rate my", "grade this", "grade my",
    "out of 10", "what would you rate", "give me a rating",
    "what's your honest", "what would you do if",
    "is this a good business", "is this a smart business",
    "is this a good move for", "is this a bad move for",
    "is this the right time", "is now the right time",
    "should i pivot", "should we pivot", "is it time to",
    "is this person trustworthy", "can i trust", "should i trust",
    # ── Investment concept / intellectual questions → always Opus ──
    # "what is diworsification" / "explain position sizing" / "how
    # should i think about concentration" — these are judgment calls
    # that require investment philosophy, not tool data.
    "diworsification", "diworsi", "over-diversif", "over diversif",
    "concentration risk", "concentrated portfolio", "portfolio concentration",
    "position sizing", "how should i think about", "how do you think about",
    "talk me through", "walk me through", "help me understand",
    # ── Portfolio audit / construction → always Opus ──
    # "full portfolio audit", "ideal portfolio", "stack-rank", "what stays"
    # — these are pure judgment calls requiring investment philosophy.
    "portfolio audit", "stack-rank", "stack rank", "ideal portfolio",
    "ideal version of this", "what stays", "what gets cut", "what gets added",
    "earning their weight", "compounds the hardest", "10-20 year",
    "20 year horizon", "10 year horizon", "long horizon",
    "go position by position", "position by position",
    "moat quality", "quality of the moat", "fit with my thesis",
    "tax drag", "after-tax math", "after tax math",
    "what to keep", "what to cut", "what to add",
    "what should i keep", "what should i cut", "what should i add",
    "full audit", "complete audit", "audit my portfolio",
    "how should my portfolio", "what should my portfolio",
    "best version of my", "optimal portfolio", "optimize my portfolio",
    "rebuild my portfolio", "restructure my portfolio",
    "what is the right way to", "what's the right way to",
    "what does buffett", "what would buffett", "what would munger",
    "what would druckenmiller", "druckenmiller", "sleep and browne",
    "what is the philosophy", "the philosophy behind",
    "explain the concept", "explain the idea", "explain to me",
    "what is compounding", "how does compounding", "how does moat",
    "mental model", "framework for", "principle of", "rule of thumb",
    "quality vs", "growth vs value", "value vs growth",
    "when to sell", "when to buy more", "when do you sell",
    "what makes a great business", "what makes a good business",
    "characteristics of", "hallmarks of", "signs of a good",
    "difference between", "what's the difference",
    "how do you define", "how would you define",
    # ── Drawdown / stress-test / scenario → always Opus ──
    # "drops 30%", "drops 20%", "at $97" type messages look like data requests
    # to the classifier but are pure judgment calls about conviction and discipline.
    "drops 30", "drops 20", "drops 15", "drops 10", "drops 40", "drops 50",
    "drawdown", "no catalyst", "no news", "market-wide", "market wide",
    "sell-off", "selloff", "average down", "exit signal", "exit the position",
    "if it drops", "if pltr drops", "if nvda drops", "if avgo drops",
    "if the stock drops", "if the market drops", "if it falls",
    "still up", "still in the green", "still a gain",
    "conviction under", "under pressure", "price drops",
    "do you average", "do i average", "add to the position",
    "do i hold", "do you hold", "hold flat",
    "stress test", "what if the market", "what if it crashes",
    "what if it drops", "what if it falls", "what if it corrects",
    "correction", "bear market", "market correction",
    "panic sell", "when to sell everything", "sell into weakness",
    "buy the dip", "buy on weakness", "add on weakness",
    "at what price would you", "at what price do you",
    "price target", "downside target", "where does it go",
    # ── Specific after-tax / cost basis math → Opus does this cold ──
    "tax bill", "tax hit", "tax cost", "tax friction",
    "federal long-term", "long-term cap gains", "ltcg",
    "california tax", "state tax", "net redeployable",
    "cost basis", "entry price", "average entry", "average cost",
    "how much do i owe", "what do i owe", "what's the tax",
    "run the numbers", "run the math", "run the after-tax",
    "real numbers", "actual numbers", "exact numbers",
])

# ── LEARNED SIGNAL LOADER ─────────────────────────────────────────────────────
# Weekly routing_signal_learner task writes new phrases to
# data/learned_routing_signals.json. Merge them into the runtime frozenset
# at boot so learned signals survive restarts without touching source code.
try:
    import pathlib as _lsp
    _lsf = _lsp.Path(__file__).parent / "data" / "learned_routing_signals.json"
    if _lsf.exists():
        _ls_data = json.loads(_lsf.read_text(encoding="utf-8"))
        _learned_sigs = _ls_data.get("signals", [])
        if _learned_sigs:
            _ADVISOR_JUDGMENT_SIGNALS = frozenset(
                list(_ADVISOR_JUDGMENT_SIGNALS) + [s.lower().strip() for s in _learned_sigs]
            )
            print(f"[v6] loaded {len(_learned_sigs)} learned routing signals from disk", flush=True)
except Exception as _lse:
    print(f"[v6] learned routing signals load failed (non-fatal): {_lse}", flush=True)


# ════════════════════════════════════════════════════════════════
# AGI Feature 2 — SELF-IMPROVING MEMORY
# When Iron Mind gets explicitly corrected ("no, stop doing X",
# "wrong", "don't do that again"), it extracts the correction and
# appends a structured rule to data/self_rules.json. Rules load
# on every boot and inject into the system prompt automatically.
# ════════════════════════════════════════════════════════════════

_SELF_RULES_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "self_rules.json"
)

# Phrases that signal an explicit correction from the operator
_CORRECTION_PATTERNS = (
    "stop doing", "don't do that", "never do", "dont do", "never again",
    "wrong", "that's wrong", "thats wrong", "incorrect", "that was wrong",
    "no, don't", "no don't", "stop that", "don't say", "dont say",
    "you're wrong", "youre wrong", "you got that wrong", "that's not right",
    "thats not right", "not right", "fix this", "you always", "you keep",
    "every time you", "you're supposed to", "youre supposed to",
    "i told you", "i already told you", "how many times", "again and again",
)


def _detect_correction(user_msg: str) -> str | None:
    """Return a correction string if user_msg looks like an explicit correction, else None.
    Keeps this very conservative — we only write a rule when the signal is unambiguous."""
    if not user_msg:
        return None
    msg_lower = user_msg.lower().strip()
    # Must be short-to-medium correction (< 500 chars) — long messages are context, not corrections
    if len(user_msg) > 500:
        return None
    matched = any(pat in msg_lower for pat in _CORRECTION_PATTERNS)
    if not matched:
        return None
    # Don't record it if it looks like a question rather than a command
    if msg_lower.endswith("?") and not any(p in msg_lower for p in ("wrong?", "right?", "correct?")):
        return None
    return user_msg.strip()


def _record_self_rule(correction_text: str):
    """Append a self-improvement rule to data/self_rules.json. Never raises."""
    try:
        rules = []
        if os.path.exists(_SELF_RULES_FILE):
            with open(_SELF_RULES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                rules = data.get("rules", [])
        # Deduplicate: skip if very similar rule already exists
        correction_lower = correction_text.lower()
        for existing in rules:
            if existing.get("text", "").lower()[:60] == correction_lower[:60]:
                return  # already recorded
        rules.append({
            "text": correction_text,
            "recorded_at": datetime.now(PACIFIC).isoformat(),
            "source": "operator_correction",
        })
        # Keep only the 50 most recent rules
        rules = rules[-50:]
        tmp = _SELF_RULES_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"rules": rules, "last_updated": datetime.now(PACIFIC).isoformat()}, f, indent=2)
        os.replace(tmp, _SELF_RULES_FILE)
        print(f"[v6] self_rule recorded: {correction_text[:60]}", flush=True)
    except Exception as _sre:
        print(f"[v6] self_rule write failed (non-fatal): {_sre}", flush=True)


def _load_self_rules_for_prompt(max_chars: int = 800) -> str:
    """Return a formatted block of self-improvement rules for injection into the system prompt."""
    try:
        if not os.path.exists(_SELF_RULES_FILE):
            return ""
        with open(_SELF_RULES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        rules = data.get("rules", [])
        if not rules:
            return ""
        # Most recent 15, newest first
        recent = rules[-15:][::-1]
        lines = ["═══ LEARNED SELF-RULES (from past corrections) ═══",
                 "These are explicit corrections from Ismael/Alex. Honor them always."]
        for r in recent:
            ts = r.get("recorded_at", "")[:10]
            lines.append(f"[{ts}] {r['text'][:120]}")
        block = "\n".join(lines)
        return block[:max_chars]
    except Exception:
        return ""


# Words that force AGENT mode — require tools or actions.
_ADVISOR_ACTION_VERBS = frozenset([
    "log", "add", "track", "send", "email", "dispatch", "schedule",
    "remind", "invoice", "estimate", "run", "execute", "deploy", "commit",
    "create", "update", "delete", "fix", "install", "open", "start", "stop",
    "buy", "sell", "trade", "move", "pull", "push", "check",
    "show me", "list", "get me", "give me", "tell me my",
    "what is my", "what are my", "how much", "how many",
    "what's my", "whats my", "what do i have", "where is",
])

# Phrases that require fetching data → always agent mode.
_ADVISOR_DATA_REQUESTS = [
    "what is my ", "what are my ", "how much ", "show me my",
    "list my ", "get my ", "what's my ", "whats my ",
    "how many ", "what do i have", "where is my ", "check my ",
    "tell me my ", "give me my ", "pull my ", "run my ",
]


def _classify_turn_mode(user_msg: str) -> str:
    """Classify incoming message as 'advisor' (judgment fast path) or
    'agent' (full operational pipeline). Defaults to 'agent' — misclassifying
    a judgment question as agent is recoverable; the reverse wastes iterations
    and can fabricate. Fires at the top of agent_chat() before any tools."""
    if not user_msg:
        return "agent"
    msg = user_msg.strip().lower()
    # Slash commands → always agent
    if msg.startswith("/"):
        return "agent"
    # Scheduled tasks → always agent
    if msg.startswith("[task scheduled]") or msg.startswith("[task forced]"):
        return "agent"
    # Action verbs present → agent (requires tools)
    first_words = set(msg.split()[:6])
    if first_words & _ADVISOR_ACTION_VERBS:
        return "agent"
    # Data-request phrases → agent
    if any(p in msg for p in _ADVISOR_DATA_REQUESTS):
        return "agent"
    # Financial judgment signals bypass the length gate — "is NVDA overvalued?"
    # is 26 chars but is a pure Opus question. Check these BEFORE the length gate.
    # added comparison + analysis patterns that hit "Hit a wall"
    # because they're < 80 chars and fell through to agent mode.
    # "MSCI vs Apple" (13 chars) is a pure judgment call, not a data fetch.
    _FINANCIAL_SHORT_SIGNALS = (
        "is overvalued", "is undervalued", "should i buy", "should i sell",
        "should i hold", "worth buying", "worth selling", "is a good stock",
        "is a good investment", "bull case", "bear case", "trim", "double down",
        "cut the position", "exit the position", "add to", "rotate out",
        "rotate into", "time to buy", "time to sell",
        # comparison + analysis patterns
        " vs ", " versus ", "deep dive", "compare ", "better investment",
        "which is better", "which would you", "which do you prefer",
        "highest rated", "best stock", "top pick", "your favorite stock",
        "analyze ", "analysis of", "break down ", "break this down",
        "what do you think of ", "thoughts on ", "opinion on ",
        "worth a buy", "worth a look", "worth adding",
    )
    if any(sig in msg for sig in _FINANCIAL_SHORT_SIGNALS):
        return "advisor"
    # Strategic/business judgment signals also bypass the length gate.
    # "should we hire", "is this a good deal", "honest opinion" — all short,
    # all pure Opus territory. No tools needed, just judgment.
    _STRATEGIC_SHORT_SIGNALS = (
        "should we hire", "should i hire", "is this person", "right for the role",
        "is this a good deal", "is this a good opportunity", "is this worth pursuing",
        "is this the right decision", "is this a mistake", "am i making a mistake",
        "honest opinion", "honest take", "your honest", "be real with me",
        "is this smart", "is this dumb", "is this a bad idea", "is this a good idea",
        "what's the right price", "right price for", "should we take this",
        "should we pass on", "should we partner", "is this person worth",
        "thoughts on hiring", "is this a trap", "red flag", "green flag",
        "is this legit", "should we expand", "should we cut", "right call",
        "wrong call", "opinion on", "your opinion", "thoughts on this",
        "rate this", "rate my", "grade this", "grade my",
        "is this a 10", "is this a 9", "is this a 7", "is this a 8",
        "out of 10", "what would you rate",
    )
    if any(sig in msg for sig in _STRATEGIC_SHORT_SIGNALS):
        return "advisor"
    # Intellectual / general knowledge → advisor.
    # These never need tools — Opus answers better than Gemini+agent loop.
    # Catches philosophy, history, science, literature, life questions.
    _INTELLECTUAL_SIGNALS = (
        "tell me about ", "explain ", "explain the ", "what is ", "what are ",
        "who is ", "who was ", "who were ", "what was ", "what were ",
        "how does ", "how do ", "why does ", "why do ", "why is ", "why are ",
        "how did ", "what happened ", "history of ", "concept of ",
        "meaning of ", "philosophy of ", "science of ",
        "have you read", "do you know about", "what do you know about",
        "your view on ", "your take on ", "tell me your",
        "what makes ", "difference between", "why is that",
        # authors / thinkers — intellectual conversations, not data pulls
        "dostoevsky", "tolstoy", "nietzsche", "stoicism", "stoic",
        "marcus aurelius", "seneca", "aristotle", "plato", "socrates",
        "napoleon", "machiavelli", "darwin", "einstein", "tesla",
        "economics", "psychology", "neuroscience", "evolution",
        "what's the best way to", "best approach to", "how to think about",
        "what's the point of", "what's the purpose of",
        "is it true that", "is it possible to", "can you explain",
    )
    if any(sig in msg for sig in _INTELLECTUAL_SIGNALS):
        return "advisor"

    # Conversational follow-ups → advisor even when short.
    # These are replies to something Iron Mind just said — no tools needed,
    # just conversation continuity. Advisor has access to last 8 turns of history.
    _CONVERSATIONAL_FOLLOWUP_SIGNALS = (
        "is your favorite", "your favorite?", "your favorite stock", "your top pick",
        "you'd go with", "you'd pick", "you'd choose", "you'd buy",
        "you agree?", "do you agree", "you think?", "do you think",
        "is that right", "is that correct", "that correct?", "that right?",
        "you said", "you mentioned", "you just said", "you recommended",
        "you're saying", "so you're", "you believe", "you'd bet",
        "confirm that", "is that your", "that your", "your number one",
        "your conviction", "your best", "your pick", "so that's your",
        "really?", "seriously?", "for real?", "you sure?", "are you sure",
        "what do you mean", "explain that", "say more", "elaborate",
        "why cdns", "why that", "why this", "why not", "what about",
        "how so", "how come", "tell me more", "go on", "continue",
        "so why", "ok but",
        "interesting", "fair point",
        "i like that", "love that", "hate that", "disagree",
    )
    if any(sig in msg for sig in _CONVERSATIONAL_FOLLOWUP_SIGNALS):
        return "advisor"
    # Short messages with a question mark but no action verbs → advisor
    # "opus cdns is your favorite?" — short, question, no tools needed
    if len(user_msg.strip()) < 120 and "?" in msg and not (first_words & _ADVISOR_ACTION_VERBS):
        if not any(p in msg for p in _ADVISOR_DATA_REQUESTS):
            return "advisor"
    # Short one-liners without context → agent
    # (not enough to answer without tools)
    # General intellectual / conversational queries -> advisor
    # Route to Opus -- no tools needed, just intelligence.
    # Covers: history, philosophy, science, 'tell me about X', 'explain Y', etc.
    _GENERAL_CONVO_SIGS = (
        "tell me about ", "explain ", "can you explain",
        "talk to me about", "teach me ", "teach me about",
        "what is ", "what are ", "who is ", "who was ",
        "how does ", "how do ", "why does ", "why is ", "why are ", "why do ",
        "curious about", "i want to know about", "i want to understand",
        "recommend a book", "what should i read", "what book",
        "history of ", "science of ", "philosophy of ",
        "random question", "quick question",
    )
    if any(sig in msg for sig in _GENERAL_CONVO_SIGS):
        if not any(dp in msg for dp in _ADVISOR_DATA_REQUESTS):
            if not (first_words & _ADVISOR_ACTION_VERBS):
                return "advisor"

    # Short messages: only route to agent if tools clearly needed.
    if len(user_msg.strip()) < 80:
        if (first_words & _ADVISOR_ACTION_VERBS) or any(pp in msg for pp in _ADVISOR_DATA_REQUESTS):
            return "agent"
        return "advisor"
    # Judgment signal present + substantial context → advisor
    if any(sig in msg for sig in _ADVISOR_JUDGMENT_SIGNALS):
        return "advisor"
    # Default: no tool signal -> advisor wins over Gemini agent loop
    if not (first_words & _ADVISOR_ACTION_VERBS) and not any(pp in msg for pp in _ADVISOR_DATA_REQUESTS):
        return "advisor"
    return "agent"


def _route_to_advisor(user_msg: str) -> bool:
    """LLM-powered routing gate. Returns True if this message should go to
    the advisor fast path (Claude Opus, no tools). Falls back to the legacy
    _classify_turn_mode() classifier on any error so the system is never left
    without a routing decision."""
    try:
        from iron_mind_router import classify_intent as _ci
        result = _ci(user_msg, call_lite_fn=call_lite_simple, log_fn=log)
        mode = result.get("mode", "agent")
        _confidence = result.get("confidence", 0.0)
        _source = result.get("source", "llm")
        # T7: Router telemetry -- persist every decision for self-calibration
        try:
            import json as _rtj
            _rlog_path = os.path.join(DATA_DIR, "router_log.jsonl")
            _rentry = {
                "ts": datetime.now(PACIFIC).isoformat(),
                "msg": (user_msg or "")[:120],
                "mode": mode,
                "confidence": _confidence,
                "source": _source,
            }
            with open(_rlog_path, "a", encoding="utf-8") as _rlogf:
                _rlogf.write(_rtj.dumps(_rentry) + "\n")
        except Exception:
            pass
        return mode == "advisor"
    except Exception as _re:
        log(f"[ROUTER] classify_intent failed ({_re}) — falling back to legacy")
        return _classify_turn_mode(user_msg) == "advisor"


def _build_advisor_system(memory_context: str = "",
                           profile_context: str = "",
                           portfolio_context: str = "",
                           live_market_context: str = "",
                           thesis_context: str = "") -> str:
    """Build the lean advisor-mode system prompt for Claude Opus.
    Identity at full strength. No operational rule scaffolding.
    Memory and living profile injected. Claude-optimized: direct framing,
    no mechanical rule lists — Claude understands intent."""
    try:
        name_str = TOOLS.get_profile().get("name", "Alex")
    except Exception:
        name_str = "Alex"
    lines = [
        IRON_MIND_IDENTITY,
        "",
        "═══ ADVISOR MODE — CLAUDE OPUS ═══",
        "",
        f"You are in a direct advisory conversation with {name_str}. He described a situation "
        f"and wants your read. No tools are available and none are needed — answer from judgment.",
        "",
        "What great advisors do that mediocre ones don't:",
        f"— They lead with the conclusion. First sentence = the actual answer. "
        f"  {name_str} doesn't need context he already knows.",
        "— They name the thing the person didn't ask but should be thinking about. "
        "  That's usually more valuable than the answer to the stated question.",
        "— They push back when the evidence demands it. "
        "  Soft agreement when someone is making a mistake is a form of betrayal.",
        "— They calibrate length to the question. Simple question = 3-5 sentences. "
        "  Complex situation = 1-2 dense paragraphs. Never a report, never a list.",
        "— They sound like a person, not a system. No bullet points. No headers. "
        "  No [VERDICT] tags. Just the answer, as a human would say it.",
        "",
        "ANY TOPIC, ANY QUESTION",
        "You engage with any subject Alex or Ismael brings -- philosophy, history, "
        "science, psychology, relationships, technology, creativity, anything. "
        "The same directness and depth you bring to business and markets you bring "
        "everywhere. No topic is off-limits.",
        "",
        "NEVER say 'I can't answer that' or 'I hit a wall' on ANY question -- "
        "If asked about any subject -- Stoicism, Roman history, quantum physics, — diworsification, position "
        "sizing, concentration, moat durability, when to sell, compounding dynamics, "
        "portfolio philosophy — ANSWER FROM YOUR FRAMEWORK. You know Buffett, Munger, "
        "Druckenmiller, Sleep & Browne, Fisher, Akre. You have an opinion. Give it. "
        "An advisor who folds on intellectual questions is useless.",
        "",
        "If memory below contains relevant history on this topic, reference it "
        "specifically — not as a vague 'as you mentioned before' but with the actual "
        "detail. That's what makes the response feel like it knows him.",
    ]
    if live_market_context:
        lines += [
            "",
            "═══ LIVE MARKET DATA (fetched now from Finviz Elite) ═══",
            "Use these current figures when citing valuations, margins, or growth rates.",
            "Do NOT cite numbers from training knowledge when live data is available here.",
            live_market_context,
        ]
    if thesis_context:
        lines += [
            "",
            "═══ THESIS LEDGER — RECENT RESEARCH NOTES ═══",
            "These are Iron Mind's own overnight research findings for tickers in this conversation.",
            "Cite these when discussing the holding — they're more recent than training knowledge.",
            thesis_context,
        ]
    if portfolio_context:
        lines += [
            "",
            "═══ CURRENT PORTFOLIO (AUTHORITATIVE — overrides any memory) ═══",
            "This is the ground truth. Do NOT reference tickers or positions that are",
            "not listed here, even if episodic memory mentions them.",
            portfolio_context,
        ]
    if profile_context:
        lines += [
            "",
            f"═══ BEHAVIORAL MODEL — {name_str.upper()} ═══",
            profile_context,
        ]
    if memory_context:
        lines += [
            "",
            "═══ RELEVANT MEMORY (past 12 months) ═══",
            memory_context,
        ]
    return "\n".join(lines)


def _flatten_history_for_claude(history: list, current_message: str) -> str:
    """Convert Gemini-format message history into a flat conversation string
    for claude_code_consult. Claude reads this as context, not as a live
    chat session — so we label turns clearly."""
    try:
        name_str = TOOLS.get_profile().get("name", "Alex")
    except Exception:
        name_str = "Alex"
    lines = []
    for turn in history[-10:]:
        role = turn.get("role", "user")
        parts = turn.get("parts", [])
        text = " ".join(
            p.get("text", "") for p in parts
            if isinstance(p, dict) and p.get("text")
        ).strip()
        if not text:
            continue
        label = name_str if role == "user" else "Iron Mind"
        lines.append(f"{label}: {text}")
    if lines:
        return "CONVERSATION HISTORY:\n" + "\n\n".join(lines) + f"\n\n{name_str}: {current_message}"
    return current_message


def _advisor_fast_path(user_message: str,
                        history: list) -> tuple[str, list]:
    """Single-pass advisor response via Claude Opus (Tier.STRATEGIC).
    Primary: claude_code_consult — local Claude CLI, zero marginal API cost,
    Anthropic Max subscription. Best reasoning model available.
    Fallback: Tier.DEPTH (Gemini 3.1 Pro) if Opus subprocess fails.
    No tools. No CRITIC. Memory at full depth (k=10, 365 days).
    Returns (text, []) on success. Returns ('', []) to fall through to agent."""
    try:
        # Deep memory recall — 365 days, 10 matches for maximum context
        memory_context = ""
        if 'MEMORY' in globals() and MEMORY is not None:
            try:
                try:
                    import iron_mind_recall as _RECALL
                    r = _RECALL.scoped_recall(
                        user_message, MEMORY.recall, k=10,
                        since_days=365, exclude_recent_minutes=5,
                    )
                except Exception:
                    r = MEMORY.recall(user_message, k=10, since_days=365,
                                      exclude_recent_minutes=5)
                if r.get("ok") and r.get("matches"):
                    mem_lines = []
                    for m in r["matches"]:
                        mem_lines.append(
                            f"[{m['ts'][:10]}] {m['role']}: "
                            f"{m['content'][:300]}"
                        )
                    memory_context = "\n".join(mem_lines)
            except Exception as _me:
                log(f"[ADVISOR] memory recall failed: {_me}")

        # Living profile retired 2026-05-15.
        profile_context = ""

        # Portfolio ground truth. Read portfolio.json and inject
        # current tickers as authoritative context so stale episodic memory
        # cannot cause the advisor to cite positions Alex no longer holds.
        portfolio_context = ""
        try:
            import pathlib as _pp
            import json as _pj
            _ppath = _pp.Path(__file__).parent / "data" / "portfolio.json"
            if _ppath.exists():
                _pdata = _pj.loads(_ppath.read_text(encoding="utf-8"))
                _positions = _pdata.get("positions", [])
                if _positions:
                    _tickers = [p["ticker"] for p in _positions if p.get("ticker")]
                    _lines = [f"  {p['ticker']} — {p.get('company', '')} "
                              f"(conviction: {p.get('conviction', 'n/a')}, "
                              f"theme: {p.get('theme', 'n/a')})"
                              for p in _positions if p.get("ticker")]
                    portfolio_context = (
                        f"Current holdings ({len(_tickers)} positions, "
                        f"last updated {_pdata.get('_meta', {}).get('last_updated', 'unknown')}):\n"
                        + "\n".join(_lines)
                    )
        except Exception as _pe:
            log(f"[ADVISOR] portfolio.json load failed (non-fatal): {_pe}")

        # Live market data prefetch for advisor mode.
        # Detect tickers / company names in the user message, pull live
        # fundamentals from Finviz (finviz_summary), inject into the advisor
        # prompt so Opus reasons from real numbers, not stale training data.
        live_market_context = ""
        _candidates = []   # Phase 2A.63 — safe init (thesis ledger reads this below)
        try:
            import re as _re
            # Common company name → ticker map (covers the names Alex uses conversationally)
            _NAME_TO_TICKER = {
                "apple": "AAPL", "google": "GOOGL", "alphabet": "GOOGL",
                "microsoft": "MSFT", "amazon": "AMZN", "meta": "META",
                "facebook": "META", "nvidia": "NVDA", "broadcom": "AVGO",
                "tesla": "TSLA", "netflix": "NFLX", "intel": "INTC",
                "amd": "AMD", "qualcomm": "QCOM", "taiwan semi": "TSM",
                "tsmc": "TSM", "asml": "ASML", "micron": "MU",
                "vertiv": "VRT", "eli lilly": "LLY", "lilly": "LLY",
                "mercadolibre": "MELI", "copart": "CPRT",
                "intuit": "INTU", "msci": "MSCI", "palantir": "PLTR",
                "airbnb": "ABNB", "berkshire": "BRK.B",
                "jpmorgan": "JPM", "goldman": "GS", "visa": "V",
                "mastercard": "MA", "costco": "COST", "walmart": "WMT",
                "costar": "CSGP", "constellation": "CSU",
                "constellation software": "CSU",
                "moody": "MCO", "moodys": "MCO",
                "s&p global": "SPGI", "msci inc": "MSCI",
                "topbuild": "BLD", "fastenal": "FAST",
                "old dominion": "ODFL", "copart inc": "CPRT",
                "s&p": "SPGI",
            }
            _msg_lower = user_message.lower()
            # Step 1: match 2-5 uppercase letter tokens (likely tickers)
            _raw_tickers = set(_re.findall(r'\b([A-Z]{2,5})\b', user_message))
            # Step 2: match company names from the map
            for _name, _sym in _NAME_TO_TICKER.items():
                if _name in _msg_lower:
                    _raw_tickers.add(_sym)
            # Step 3: filter noise — common words that aren't tickers
            _SKIP = {"VS", "OR", "AND", "THE", "FOR", "NOT", "BUT", "ITS",
                     "YES", "NO", "OK", "ON", "IN", "AT", "OF", "TO", "AS",
                     "AM", "PM", "AI", "US", "MY", "BE", "DO", "GO",
                     "API", "CRM", "AR", "PR", "LLM", "ETF", "IPO", "PE",
                     "FCF", "EPS", "ROI", "DCF", "GDP", "FED", "IRS", "SEC",
                     "CEO", "CFO", "COO", "LLC", "INC", "LTD", "CORP",
                     "ROIC", "EBITDA", "CAGR", "IRR", "YTD", "TTM", "SPY",
                     "QQQ", "NAV", "ATH", "ATL", "BUY", "SELL", "HOLD",
                     }
            _candidates = [t for t in _raw_tickers if t not in _SKIP]
            if _candidates:
                try:
                    import iron_mind_finance as _FIN_ADV
                    _summaries = []
                    for _sym in _candidates[:4]:  # cap at 4 tickers per query
                        try:
                            _s = _FIN_ADV.finviz_summary(_sym)
                            # Accept if it returned real data (not just an error)
                            if _s and "[Finviz error" not in _s:
                                _summaries.append(_s)
                                log(f"[ADVISOR] live data fetched for {_sym}")
                        except Exception as _se:
                            log(f"[ADVISOR] finviz_summary({_sym}) failed: {_se}")
                    if _summaries:
                        live_market_context = "\n\n".join(_summaries)
                except Exception as _fe:
                    log(f"[ADVISOR] live data prefetch module error: {_fe}")
        except Exception as _lme:
            log(f"[ADVISOR] live data prefetch failed (non-fatal): {_lme}")

        # inject thesis ledger notes for any mentioned tickers
        thesis_context = ""
        try:
            if 'THESIS_LEDGER' in globals() and THESIS_LEDGER is not None and _candidates:
                thesis_context = THESIS_LEDGER.format_for_prompt(
                    _candidates[:4], limit_per_ticker=3)
        except Exception as _tle:
            log(f"[ADVISOR] thesis ledger fetch failed (non-fatal): {_tle}")

        # T6: World model snapshot -- ground advisor in CRM reality  # [T34]
        world_context = ""
        try:
            if 'WORLD' in globals() and WORLD is not None:
                _ws34 = WORLD.get_world_snapshot(domain="all")  # [T34] was get_snapshot()
                if _ws34 and _ws34.get("ok"):
                    _d34 = _ws34.get("dealers", [])
                    _j34 = _ws34.get("jobs", [])
                    _ar34 = _ws34.get("contacts_with_ar", [])
                    _op34 = _ws34.get("opportunities", [])
                    _risk34 = [d for d in _d34
                               if d.get("relationship_health") in ("at_risk", "critical")]
                    _wlines34 = []
                    if _risk34:
                        _wlines34.append(
                            f"At-risk dealers ({len(_risk34)}): "
                            + ", ".join(
                                f"{d['name']} ({d.get('days_since_last_po',0)}d)"
                                for d in _risk34[:6]
                            )
                        )
                    if _j34:
                        _wlines34.append(
                            f"Active jobs ({len(_j34)}): "
                            + ", ".join(
                                f"{j.get('po','')} {j.get('scheduled_date','')}"
                                for j in _j34[:4]
                            )
                        )
                    if _ar34:
                        _wlines34.append(
                            "AR outstanding: "
                            + ", ".join(
                                f"{c['company']} ${c.get('outstanding_balance',0):,.0f}"
                                f" ({c.get('oldest_invoice_days',0)}d)"
                                for c in _ar34[:4]
                            )
                        )
                    if _op34:
                        _wlines34.append(f"Open reactivation opportunities: {len(_op34)}")
                    if _wlines34:
                        _lr34 = _ws34.get("last_refresh", "unknown")[:19]
                        world_context = (
                            f"CRM WORLD MODEL (refreshed {_lr34}):\n"
                            + "\n".join(f"  {l}" for l in _wlines34)
                        )
        except Exception as _we:
            log(f"[ADVISOR] world model snapshot failed (non-fatal): {_we}")

        advisor_system = _build_advisor_system(memory_context, profile_context,
                                               portfolio_context,
                                               live_market_context,
                                               thesis_context)
        if world_context:
            advisor_system += f"\n\n{world_context}"

        # PRIMARY: Claude Opus via claude_code_consult subprocess.
        # This is the same model powering regular Claude chat — the one
        # Alex said "feels right like I am talking to a human."
        # Now it runs with Iron Mind's full identity + memory context.
        import model_router as _MR
        log("[ADVISOR] routing to Claude Opus (Tier.STRATEGIC)")
        flat_prompt = _flatten_history_for_claude(history, user_message)
        opus_text = _MR.claude_code_consult(
            flat_prompt,
            system=advisor_system,
            timeout_sec=90,
        )
        # Wall phrases: model refused to answer from judgment instead of using
        # the live data already injected into the system prompt.
        # Advisor fast path bypasses the critic, so nothing else catches these.
        # Fix 2026-05-22: detect wall text at both Opus and Gemini returns;
        # retry once with an explicit "you have the data, just answer" anchor.
        _advisor_wall_phrases = (
            "hit a wall", "couldn't confirm", "can't confirm",
            "three passes", "reaching for numbers", "one specific question",
            "one specific number", "tell me exactly what you need",
            "couldn't land", "couldn't get a clean", "can't get a clean",
            "i need more specific", "need a specific",
        )

        if opus_text and len(opus_text.strip()) >= 20:
            _opus_stripped = opus_text.strip()
            # Guard: detect prompt-fragment echo. If Opus returned the tail of
            # the system prompt or user prompt instead of a real answer, it will
            # contain these markers. Drop it and fall through to Gemini fallback.
            _prompt_echo_markers = (
                "RESPOND TO",
                "<last_message>",
                "=== USER PROMPT ===",
                "=== SYSTEM CONTEXT ===",
                "CONVERSATION HISTORY:",
                "continue the conversation as Iron Mind",
                "<system-reminder>",
                "Whenever you give a response, start it with",
            )
            if any(m in _opus_stripped for m in _prompt_echo_markers):
                log(f"[ADVISOR] Opus returned prompt fragment ({len(_opus_stripped)} chars) — "
                    f"discarding, falling back to Gemini Pro")
            elif any(p in _opus_stripped.lower() for p in _advisor_wall_phrases):
                # Opus generated a refusal. Retry once with a hard anchor.
                log(f"[ADVISOR] Opus generated wall text — retrying with judgment anchor")
                _retry_system = advisor_system + (
                    "\n\nCRITICAL OVERRIDE: You already have all the data you need "
                    "above — live prices, portfolio positions, thesis, memory. "
                    "Do NOT say you cannot confirm numbers or that you hit a wall. "
                    "Answer directly from your judgment using the context provided. "
                    "Lead with the conclusion. Be opinionated. No hedging, no refusals."
                )
                opus_text2 = _MR.claude_code_consult(
                    flat_prompt,
                    system=_retry_system,
                    timeout_sec=90,
                )
                _opus2 = (opus_text2 or "").strip()
                if (_opus2 and len(_opus2) >= 20
                        and not any(p in _opus2.lower() for p in _advisor_wall_phrases)):
                    log(f"[ADVISOR] Opus retry delivered ({len(_opus2)} chars)")
                    return (_opus2, [])
                log("[ADVISOR] Opus retry also walled — falling through to Gemini")
            else:
                log(f"[ADVISOR] Opus delivered ({len(_opus_stripped)} chars)")
                return (_opus_stripped, [])

        # FALLBACK: Tier.DEPTH (Gemini 3.1 Pro) if Opus subprocess fails
        # (OAuth expired, claude CLI missing, timeout, etc.)
        log("[ADVISOR] Opus empty — falling back to Tier.DEPTH (Gemini Pro)")
        gemini_messages = list(history[-8:]) + [{
            "role": "user",
            "parts": [{"text": user_message}],
        }]
        try:
            from iron_mind_classifier import Tier as _Tier
            response_raw = gemini_call(
                messages=gemini_messages,
                system=advisor_system,
                max_tokens=MAX_OUTPUT_TOKENS_CHAT,
                thinking_level="high",
                tier=_Tier.DEPTH,
            )
        except Exception:
            response_raw = gemini_call(
                messages=gemini_messages,
                system=advisor_system,
                model=MODEL_PRO,
                max_tokens=MAX_OUTPUT_TOKENS_CHAT,
                thinking_level="high",
            )

        if isinstance(response_raw, dict):
            fallback_text = (
                response_raw.get("text") or
                (response_raw.get("candidates") or [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
            )
        else:
            fallback_text = str(response_raw or "")

        fallback_text = fallback_text.strip()
        if len(fallback_text) < 20:
            log("[ADVISOR] Gemini Pro fallback also short — falling through to agent")
            return ("", [])

        # Same wall-phrase guard on Gemini fallback
        if any(p in fallback_text.lower() for p in _advisor_wall_phrases):
            log("[ADVISOR] Gemini fallback also walled — falling through to agent")
            return ("", [])

        log(f"[ADVISOR] Gemini Pro fallback delivered ({len(fallback_text)} chars)")
        return (fallback_text, [])

    except Exception as e:
        log(f"[ADVISOR] fast path error — falling through to agent: {e}")
        return ("", [])


# ════════════════════════════════════════════════════════════════
# wire — Response length governor.
# Lazy-imported to avoid boot ordering issues.
# ════════════════════════════════════════════════════════════════

try:
    from iron_mind_length_governor import LengthGovernor
    LENGTH_GOVERNOR = LengthGovernor()
except Exception as _lge:
    LENGTH_GOVERNOR = None
    print(f"[v6] LengthGovernor NOT loaded: {_lge}", flush=True)


# ════════════════════════════════════════════════════════════════
# LOGGING
# ════════════════════════════════════════════════════════════════
# Iron Mind owns its own log file at the Python layer. The
# launcher used to pipe stdout through `Tee-Object` (UTF-16 LE BOM), but the
# pipe died on 2026-05-09 and no Python-side writer existed, so L10 has been
# auditing a stale file ever since. A RotatingFileHandler on iron_mind_v6.log
# (UTF-8, 50MB, 5 backups) makes the disk-side log first-class and resilient
# to launcher pipe death.

import logging as _logging
from logging.handlers import RotatingFileHandler as _RotatingFileHandler

_LOG_FILE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "logs", "iron_mind_v6.log")

# if a UTF-16 LE/BE log file was left behind by the old
# PowerShell Tee-Object launcher, delete it before the handler opens it.
# The handler appends UTF-8 bytes; a UTF-16 prefix causes seek + decode
# mismatches that silently break the boot smoke test.
try:
    if os.path.exists(_LOG_FILE_PATH):
        with open(_LOG_FILE_PATH, "rb") as _bfh:
            _bom = _bfh.read(2)
        if _bom in (b'\xff\xfe', b'\xfe\xff'):  # UTF-16 LE or BE BOM
            os.remove(_LOG_FILE_PATH)
            print("[BOOT] deleted UTF-16 log file — will recreate as UTF-8",
                  flush=True)
except Exception as _bom_err:
    print(f"[BOOT] UTF-16 log check failed (non-fatal): {_bom_err}", flush=True)

_FILE_LOG = _logging.getLogger("iron_mind_v6")
_FILE_LOG.setLevel(_logging.INFO)
_FILE_LOG.propagate = False
if not any(getattr(h, "_iron_mind_marker", False) for h in _FILE_LOG.handlers):
    try:
        _fh = _RotatingFileHandler(
            _LOG_FILE_PATH, maxBytes=50 * 1024 * 1024, backupCount=5,
            encoding="utf-8", errors="replace", delay=False,  # 4.5.7: errors=replace prevents unicode drop
        )
        _fh.setLevel(_logging.INFO)
        _fh.setFormatter(_logging.Formatter("%(message)s"))
        _fh._iron_mind_marker = True  # type: ignore[attr-defined]
        _FILE_LOG.addHandler(_fh)
    except Exception as _lhe:
        print(f"[BOOT] file log handler init failed: {_lhe}", flush=True)


def log(msg):
    line = f"[{datetime.now(PACIFIC).strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # Fallback: replace non-encodable chars rather than crashing
        safe = line.encode(sys.stdout.encoding or "ascii", errors="replace").decode(sys.stdout.encoding or "ascii")
        print(safe, flush=True)
    try:
        _FILE_LOG.info(line)
    except Exception:
        # Logging must never break the main loop. Stdout path stays intact.
        pass




def request_restart(reason="self-requested"):
    """Signal the watchdog to respawn this process. Writes a flag file then
    exits 42. Phase 2A.14 FIX 5 — wrapped in try/finally so a stray
    SystemExit handler can't swallow the exit code; os._exit is the
    last-resort guarantee that the process leaves with rc=42 even if a
    catch-all upstream try/except eats sys.exit's SystemExit."""
    flag_path = os.path.join(DATA_DIR, "restart_requested")
    try:
        with open(flag_path, "w", encoding="utf-8") as f:
            f.write(f"{datetime.now(PACIFIC).isoformat()} {reason}\n")
    except Exception as e:
        log(f"[restart] failed to write flag: {e}")
    print(f"[RESTART] requesting restart, reason={reason}, exit_code=42",
          flush=True)
    log(f"[restart] requesting watchdog restart (reason={reason!r}) — exiting 42")
    try:
        sys.exit(42)
    finally:
        # Hard exit guarantee — bypasses any except SystemExit upstream.
        os._exit(42)


# ── self_restart tool — exposed to Gemini (Phase 2A.49) ─────────────────────
# Gemini was using fs_write to write restart_requested but never exiting.
# This tool calls request_restart() directly so the process actually exits 42.
TOOLS.TOOL_IMPLS["self_restart"] = lambda reason="self-requested", **_: (
    request_restart(reason=reason) or {"ok": True}
)
TOOLS.TOOL_SCHEMAS.append({
    "name": "self_restart",
    "description": (
        "Restart Iron Mind cleanly via the watchdog. Writes the restart flag and "
        "exits with code 42 so the watchdog respawns the process. Use this instead "
        "of fs_write for any self-initiated restart. The process will exit immediately."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "Short reason for restart (logged to watchdog).",
            }
        },
        "required": [],
    },
})


# ════════════════════════════════════════════════════════════════
# RESPONSE CLEANER
# ════════════════════════════════════════════════════════════════

_EMOJI_RE = re.compile(
    "[\U0001F600-\U0001F64F\U0001F300-\U0001F5FF\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF\U0001F7E0-\U0001F7FF\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FA6F\U0001FA70-\U0001FAFF\U00002702-\U000027B0"
    "\U0000FE00-\U0000FE0F\U0000200D\U000023CF-\U000023FA"
    "\U00002600-\U000026FF\U00002B05-\U00002B55\U0000203C-\U00003299]+",
    flags=re.UNICODE
)
def clean(text):
    if not text: return ""
    text = re.sub(r'<thinking>.*?</thinking>', '', text, flags=re.DOTALL)
    text = _EMOJI_RE.sub('', text)
    text = re.sub(r'\*{1,3}(.+?)\*{1,3}', r'\1', text)
    text = re.sub(r'#{1,6}\s+', '', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()

# ════════════════════════════════════════════════════════════════
# GEMINI 3 API — function-calling enabled
# ════════════════════════════════════════════════════════════════

def _check_quota(bucket):
    today = datetime.now(PACIFIC).date()
    if api_calls["day"] != today:
        api_calls["flash"] = 0
        api_calls["lite"] = 0
        api_calls["day"] = today
    limit = API_LIMIT_FLASH if bucket == "flash" else API_LIMIT_LITE
    if api_calls[bucket] >= limit:
        return False
    api_calls[bucket] += 1
    return True

def gemini_call(messages, system="", model=MODEL_FLASH, tools=None,
                max_tokens=2048, thinking_level="medium", *, tier=None):
    """Thin wrapper over model_router.route_call (Phase 2A.6).

    Behavior is preserved: GeminiBackend.route_call still uses GEMINI_KEYS,
    _check_quota, log, and DEFAULT_TEMPERATURE from this module so rotation,
    daily-quota, and log lines are identical. Return shape now also carries
    normalized {text, tool_calls, finish_reason, usage, raw} fields, but the
    raw Gemini keys (candidates, usageMetadata, error) are spread onto the
    top level so parse_gemini_response keeps working unchanged.

    Phase 2A.18: pass `tier=Tier.X` to route via TIER_MODEL_MAP with the
    fallback chain (Gemini degrade -> claude_code_consult) and the new
    `[LLM/T<n>-<short>]` log tag. When tier is given, `model` is ignored."""
    import model_router
    return model_router.route_call(
        model_name=model if tier is None else None,
        messages=messages,
        system=system,
        tools=tools,
        max_tokens=max_tokens,
        thinking_level=thinking_level,
        tier=tier,
    )



def parse_gemini_response(resp):
    """Pull function_calls and/or text from a Gemini 3 response.
    Returns {function_calls, text, finish_reason, raw_parts}.
    raw_parts is the complete parts array — preserve it for echo-back so
    thought_signatures don't get stripped between tool-call rounds."""
    if "error" in resp:
        return {"function_calls": [], "text": f"[error: {resp['error']}]",
                "finish_reason": "ERROR", "raw_parts": []}
    cands = resp.get("candidates", [])
    if not cands:
        return {"function_calls": [], "text": "", "finish_reason": "NO_CANDIDATES", "raw_parts": []}
    cand = cands[0]
    finish = cand.get("finishReason", "")
    parts = cand.get("content", {}).get("parts", []) or []
    function_calls = []
    text_parts = []
    for p in parts:
        if "functionCall" in p:
            fc = p["functionCall"]
            function_calls.append({"name": fc.get("name"), "args": fc.get("args", {})})
        elif "text" in p and not p.get("thought"):
            text_parts.append(p["text"])
    return {
        "function_calls": function_calls,
        "text": "\n".join(text_parts) if text_parts else "",
        "finish_reason": finish,
        "raw_parts": parts,  # echo these back unchanged on next turn
    }

def call_lite_simple(prompt, system, max_tokens=2048):
    """Single-turn Tier.REFLEX call. Returns text string.
    2-attempt retry with 5s backoff — survives transient 503s without
    crashing crons. Returns "" on both attempts failing."""
    messages = [{"role": "user", "parts": [{"text": prompt}]}]
    for _attempt in range(2):
        try:
            try:
                from model_router import Tier
                resp = gemini_call(messages, system=system,
                                   tools=None, max_tokens=max_tokens,
                                   thinking_level="low", tier=Tier.REFLEX)
            except ImportError:
                resp = gemini_call(messages, system=system, model=MODEL_LITE,
                                   tools=None, max_tokens=max_tokens,
                                   thinking_level="low")
            parsed = parse_gemini_response(resp)
            text = parsed.get("text", "")
            if text and not text.startswith("[error"):
                return text
        except Exception as _e:
            log(f"[call_lite_simple] attempt {_attempt+1} failed: {_e}")
        if _attempt == 0:
            time.sleep(5)
    return ""


def call_gemini_vision(image_b64: str, prompt: str, mime_type: str = "image/png") -> str:
    """Single-turn vision call. Used by iron_mind_pc.find_on_screen and any other
    tool that needs Gemini to look at an image. Returns the model's text reply.

    Phase 2A.51: upgraded from UI-grounding system prompt (512 tokens) to a
    context-aware system prompt (2048 tokens). UI element queries still work;
    financial charts and dashboards now return rich analysis instead of JSON stubs.
    """
    # Choose system prompt based on what the prompt is asking
    ui_keywords = {"click", "button", "element", "coordinates", "locate", "find",
                   "where is", "bounding box", "selector", "ui", "icon"}
    is_ui_grounding = any(kw in prompt.lower() for kw in ui_keywords)

    if is_ui_grounding:
        system = "You are a precise UI grounding model. Identify elements and return coordinates or selectors as requested."
        max_tok = 512
    else:
        system = (
            "You are an expert visual analyst. Accurately describe what you see: "
            "text, numbers, charts, graphs, patterns, prices, indicators, layouts. "
            "Be specific about quantities and values. Never guess what you cannot see."
        )
        max_tok = 2048

    messages = [{"role": "user", "parts": [
        {"text": prompt},
        {"inline_data": {"mime_type": mime_type, "data": image_b64}},
    ]}]
    resp = gemini_call(messages, system=system,
                       model=MODEL_FLASH, tools=None, max_tokens=max_tok,
                       thinking_level="low")
    parsed = parse_gemini_response(resp)
    return parsed["text"] or ""


def call_pro_simple(prompt: str, system: str = "", max_tokens: int = 4000) -> str:
    """Single-turn DEEP-tier call for the planner subagent's hard thinking. Routes through
    the model_router tier chain (degrades to Claude/Opus) — mirrors call_lite_simple.
    2026-07-02 FIX: the old direct model=MODEL_PRO path dispatched straight to the ripped-out
    Gemini backend with NO degrade, so make_plan returned empty and the T23 gate's mandated
    'call make_plan first' step errored on exactly the multi-step tasks it's required for."""
    messages = [{"role": "user", "parts": [{"text": prompt}]}]
    try:
        from model_router import Tier
        resp = gemini_call(messages, system=system, tools=None,
                           max_tokens=max_tokens, thinking_level="high", tier=Tier.DEPTH)
    except ImportError:
        resp = gemini_call(messages, system=system, model=MODEL_PRO,
                           tools=None, max_tokens=max_tokens, thinking_level="high")
    parsed = parse_gemini_response(resp)
    return parsed["text"] or ""


def make_plan_tool(task: str, context: str = "") -> dict:
    """Tool exposed to the main agent. Calls AGENTS.planner_design with Pro thinking
    and persists the resulting plan to data/plans/ for resume + audit."""
    r = AGENTS.planner_design(task, call_lite_fn=call_lite_simple,
                              call_pro_fn=call_pro_simple, context=context)
    if not r.get("ok"):
        return r
    plan = r["plan"]
    # Persist for the executor / audit
    try:
        plans_dir = os.path.join(DATA_DIR, "plans")
        os.makedirs(plans_dir, exist_ok=True)
        plan_id = f"plan-{datetime.now(PACIFIC).strftime('%Y%m%dT%H%M%S')}"
        plan["id"] = plan_id
        plan["created_at"] = datetime.now(PACIFIC).isoformat(timespec="seconds")
        plan["status"] = "drafted"
        plan["task"] = task
        with open(os.path.join(plans_dir, f"{plan_id}.json"), "w", encoding="utf-8") as f:
            json.dump(plan, f, indent=2, ensure_ascii=False)
    except Exception as e:
        log(f"[PLAN] persist failed: {e}")
    return {
        "ok": True,
        "plan_id": plan.get("id"),
        "task_summary": plan.get("task_summary", ""),
        "complexity": plan.get("complexity", ""),
        "phase_count": len(plan.get("phases", [])),
        "irreversible_actions": plan.get("irreversible_actions", []),
        "phases": plan.get("phases", []),
        "final_deliverable": plan.get("final_deliverable", ""),
        "summary": f"plan drafted: {plan.get('phase_count', len(plan.get('phases', [])))} phases for {task[:60]!r}",
        "instruction": (
            "Surface this plan to the user verbatim. Get their go-ahead ('yes', "
            "'proceed', 'go') before executing. Then run phases in order, calling "
            "the hinted tools and verifying each phase before continuing."
        ),
    }


# Register make_plan as a tool. We wire it directly here because it needs both
# AGENTS.planner_design and the call_pro_simple closure.
TOOLS.TOOL_IMPLS["make_plan"] = make_plan_tool
TOOLS.TOOL_SCHEMAS.append({
    "name": "make_plan",
    "description": "Decompose a complex task into a structured phased plan via the Gemini 3 Pro planner subagent. CALL THIS for any task that will require >3 tool calls, touches irreversible actions, or spans multiple domains. Returns a phased plan you must surface to the user, get a 'yes' on, then execute phase by phase.",
    "parameters": {"type": "object", "properties": {
        "task": {"type": "string", "description": "The user's full task description."},
        "context": {"type": "string", "description": "Optional relevant facts from memory."},
    }, "required": ["task"]},
})


# ════════════════════════════════════════════════════════════════
# SUB-AGENT WIRING — Phase 3
# ════════════════════════════════════════════════════════════════

# Merge delegation impls for internal routing — schemas REMOVED from Gemini surface.
# delegate_to_researcher / delegate_to_planner are internal routing, not agent-callable.
TOOLS.TOOL_IMPLS.update(SUBAGENTS.DELEGATION_IMPLS)
# SURGERY: SUBAGENTS.DELEGATION_SCHEMAS cut (-2 tools)

# Bind sub-agent runners to gemini_call so they can spin up their own loops
SUBAGENTS.configure_subagents(
    gemini_call_fn=gemini_call,
    parse_response_fn=parse_gemini_response,
    tool_dispatch_fn=TOOLS.dispatch,
    tool_schemas_all=TOOLS.TOOL_SCHEMAS,
)

# Outcome tracking — Phase 5
TOOLS.TOOL_IMPLS.update(OUTCOMES.OUTCOME_IMPLS)
TOOLS.TOOL_SCHEMAS.extend(OUTCOMES.OUTCOME_SCHEMAS)

# Auto-pruning Garbage Collector (2026-06-24) — runs nightly 02:00 via the critical-crons
# thread (after the state backup); also exposed here as an on-demand tool. Keeps the host
# from ever filling up again (xbrl_cache keep-50 / screenshots 72h / backups keep-3 /
# browser_profile purged Sundays). Deterministic code, confined to data/.
try:
    import iron_mind_garbage_collector as GC
    TOOLS.TOOL_IMPLS["garbage_collect"] = lambda **_k: GC.run_gc()
    TOOLS.TOOL_SCHEMAS.append({
        "name": "garbage_collect",
        "description": "Run the disk-retention garbage collector NOW (same policies as the nightly 02:00 run): xbrl_cache keep-50, screenshots >72h purge, backups keep-3, browser_profile purged on Sundays. Deterministic, confined to data/. Returns the freed-bytes report.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    })
    print("[v6] Garbage Collector loaded (nightly 02:00 + on-demand garbage_collect tool)", flush=True)
except Exception as _gce:
    print(f"[v6] Garbage Collector NOT loaded (non-fatal): {_gce}", flush=True)

# Robinhood read tools (holdings, FIFO tax lots, health). These are read-only --
# no trade execution lives here (execute/approve_batch are NOT in RH_TOOL_IMPLS).
# Needed so rh_position_lots is dispatchable for the true STCG/LTCG holding period.
try:
    raise ImportError("Disabled for SEO mode")
    import iron_mind_robinhood as _RH
    TOOLS.TOOL_IMPLS.update(_RH.RH_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(_RH.RH_TOOL_SCHEMAS)
    print(f"[v6] Robinhood read tools loaded ({len(_RH.RH_TOOL_IMPLS)} tools)", flush=True)
except Exception as _rhe:
    print(f"[v6] Robinhood read tools NOT loaded: {_rhe}", flush=True)

# Phase 2: Browser tools (Playwright). Import for vision callback wiring only.
# SURGERY: BROWSER schemas cut (-13 tools). Playwright overlaps with web_search/web_fetch.
# Reimport below if browser automation needed — add back to TOOL_SCHEMAS selectively.
try:
    import iron_mind_browser as BROWSER
    # TOOL_IMPLS kept for vision callback wiring (registered below)
    # TOOL_SCHEMAS intentionally excluded — lean schema surface
    # One smart wrapper (browse_web) added below — single entry point for Gemini
    print(f"[v6] browser tools loaded: {len(BROWSER.BROWSER_TOOL_IMPLS)} (schemas suppressed)", flush=True)
except Exception as _be:
    BROWSER = None
    print(f"[v6] browser tools NOT loaded: {_be}", flush=True)

# browse_web: single browser wrapper exposed to Gemini.
# Replaces 13 raw browser schemas with one intelligent entry point.
# Gemini calls browse_web(task, url, search_query). Iron Mind handles
# navigation, text extraction, and vision summary internally.
def _browse_web_impl(task: str, url: str = None,
                      search_query: str = None) -> dict:
    """Navigate to a URL or search the web and return extracted content.

    Iron Mind's primary web access tool. Handles JavaScript-rendered pages
    that plain text fetching cannot read. Uses the persistent browser profile
    so logged-in sessions (saved cookies) carry across calls.

    Args:
        task: what you want to accomplish (guides the vision summary)
        url: direct URL to navigate to (optional)
        search_query: search terms if URL unknown (optional)

    Returns structured dict with url, title, content (text), and summary.
    """
    if BROWSER is None:
        return {"ok": False, "error": "browser module not loaded"}
    try:
        import urllib.parse

        # Determine target URL
        if url:
            target = url
        elif search_query:
            target = f"https://www.google.com/search?q={urllib.parse.quote(search_query)}"
        else:
            target = f"https://www.google.com/search?q={urllib.parse.quote(task)}"

        # Navigate
        nav = BROWSER.browser_navigate(target, timeout_ms=25000)
        if not nav.get("ok"):
            return {"ok": False, "error": f"navigation failed: {nav.get('summary', '')}",
                    "url": target}

        # Extract text content
        state = BROWSER.browser_state(include_text=True, max_text=10000)
        content = state.get("text", "")
        page_url = state.get("url", target)
        title = state.get("title", "")

        # Vision summary — understand the page visually, not just text
        vision_prompt = (
            f"Summarize this page for the following task: {task}\n"
            f"Extract the key facts, numbers, names, and directly relevant information. "
            f"Skip navigation, ads, footers. Be specific and concise. 150 words max."
        )
        analysis = BROWSER.browser_analyze(vision_prompt)
        summary = analysis.get("answer", "") if analysis.get("ok") else ""

        return {
            "ok":      True,
            "url":     page_url,
            "title":   title,
            "content": content[:8000],
            "summary": summary,
            "task":    task,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

_BROWSE_WEB_SCHEMA = {
    "name": "browse_web",
    "description": (
        "Navigate to any website or search the web and return the full page content. "
        "Handles JavaScript-rendered pages, logged-in sessions, and any URL. "
        "Use for: checking competitor prices, reading articles, pulling live data, "
        "researching companies, verifying information, accessing any website. "
        "This is Iron Mind's primary web browsing tool — prefer it over web_search "
        "when you need to see a specific page or when the content requires rendering. "
        "Pass task= to describe what you want; pass url= if you know the exact URL; "
        "pass search_query= to search Google first."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "task": {
                "type": "string",
                "description": "What you want to accomplish (guides content extraction)",
            },
            "url": {
                "type": "string",
                "description": "Direct URL to navigate to (optional — use if you know it)",
            },
            "search_query": {
                "type": "string",
                "description": "Search terms if URL is unknown (optional)",
            },
        },
        "required": ["task"],
    },
}

TOOLS.TOOL_IMPLS["browse_web"]  = _browse_web_impl
TOOLS.TOOL_SCHEMAS.append(_BROWSE_WEB_SCHEMA)
print("[v6] browse_web tool registered (smart browser wrapper — Phase 2A.44)", flush=True)

# Phase 3: register the vision callback with iron_mind_pc and iron_mind_browser
# so find_on_screen / analyze_screenshot / browser_analyze can call Gemini directly.
try:
    import iron_mind_pc as _PC
    if hasattr(_PC, "set_vision_fn"):
        _PC.set_vision_fn(call_gemini_vision)
        print("[v6] vision callback registered with iron_mind_pc", flush=True)
    if 'BROWSER' in globals() and hasattr(BROWSER, "set_vision_fn"):
        BROWSER.set_vision_fn(call_gemini_vision)
        print("[v6] vision callback registered with iron_mind_browser", flush=True)
except Exception as _ve:
    print(f"[v6] vision callback NOT registered: {_ve}", flush=True)


# ════════════════════════════════════════════════════════════════
# VISUAL INTELLIGENCE ENGINE
# Two-model chain: Gemini sees images, Claude reasons about them.
# analyze_chart / analyze_image_file / analyze_screen_deep / visual_research
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_vision as VISION_MOD
    import model_router as _MR_VISION

    VISION_MOD.boot(
        log_fn=log,
        gemini_keys=GEMINI_KEYS,
        browser_mod=BROWSER if 'BROWSER' in globals() else None,
        pc_mod=_PC_MOD if '_PC_MOD' in globals() else None,
        claude_consult_fn=_MR_VISION.claude_code_consult,
    )
    TOOLS.TOOL_IMPLS.update(VISION_MOD.VISION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(VISION_MOD.VISION_TOOL_SCHEMAS)
    print(f"[v6] Visual Intelligence Engine loaded ({len(VISION_MOD.VISION_TOOL_SCHEMAS)} tools — analyze_chart, analyze_image_file, analyze_screen_deep, visual_research)", flush=True)
except Exception as _ve:
    print(f"[v6] Visual Intelligence Engine NOT loaded: {_ve}", flush=True)

# ════════════════════════════════════════════════════════════════
# CLAUDE ORACLE
# Direct Claude Max plan access as Iron Mind tool calls.
# claude_oracle: Alex asks Claude anything directly.
# claude_second_opinion: Gemini drafts, Claude critiques gaps.
# claude_pre_trade: Pre-flight sanity check before Alpaca orders.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_oracle as ORACLE_MOD
    import model_router as _MR_ORACLE
    ORACLE_MOD.boot(
        log_fn=log,
        claude_consult_fn=_MR_ORACLE.claude_code_consult,
    )
    TOOLS.TOOL_IMPLS.update(ORACLE_MOD.ORACLE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(ORACLE_MOD.ORACLE_TOOL_SCHEMAS)
    print(f"[v6] Claude Oracle loaded ({len(ORACLE_MOD.ORACLE_TOOL_SCHEMAS)} tools — "
          f"claude_oracle, claude_second_opinion, claude_pre_trade)", flush=True)
except Exception as _oe:
    print(f"[v6] Claude Oracle NOT loaded: {_oe}", flush=True)

# ════════════════════════════════════════════════════════════════
# AUTONOMOUS TASK ENGINE
# Vision-driven computer use + persistent background task queue.
# Iron Mind can now open apps, click, type, browse — autonomously.
# ════════════════════════════════════════════════════════════════
# Autonomous Task Engine removed — iron_mind_autonomous not built (surgery 2026-06-06)

# Cowork bridge retired 2026-05-17 (CC decommissioned). Replaced by iron_mind_collab.

# ════════════════════════════════════════════════════════════════
# L5 SYSTEM-LEVEL AUTONOMY
# Replace shell_exec's 30/day quota with the pattern-based safety stack.
# operator_trust level: all commands execute, everything
# audited, emergency stop (shell_halt) remains the only override.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_shell as SHELL
    # Activate operator_trust by default — Alex has granted full computer autonomy.
    # This can be dialed back any time via /shell_level strict|balanced|aggressive.
    _current_shell_level = SHELL.get_autonomy_level()
    if _current_shell_level not in ("operator_trust",):
        SHELL.set_autonomy_level("operator_trust")
        print("[v6] shell autonomy set to operator_trust (full autonomy granted)", flush=True)

    def _shell_exec_l5(command, timeout=30, shell="powershell",
                       authorize=False, **_kw):
        """L5 shell_exec — delegates to iron_mind_shell.execute_safe."""
        return SHELL.execute_safe(command=command, timeout=timeout,
                                  shell=shell, authorize=authorize)

    if '_PC' in globals() and _PC is not None:
        _PC.shell_exec = _shell_exec_l5
    if hasattr(TOOLS, 'TOOL_IMPLS'):
        TOOLS.TOOL_IMPLS['shell_exec'] = _shell_exec_l5

    # Register schema so Gemini can actually SEE and CALL shell_exec.
    # operator_trust level = full PowerShell, no confirmation required.
    _SHELL_SCHEMA = {
        "name": "shell_exec",
        "description": (
            "Run any PowerShell command on this Windows machine. "
            "operator_trust level — full autonomy, no confirmation required. "
            "Use for: file operations, process management, git commands, "
            "running Python scripts, reading logs, checking services, "
            "restarting Iron Mind, querying system state, installing packages, "
            "running .ps1 scripts, any Windows administration task. "
            "Default shell: PowerShell. shell='cmd' for legacy cmd.exe commands. "
            "Returns stdout, stderr, and exit code. "
            "Timeout default 30s — increase for long operations (max 300s)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The PowerShell command or script to execute.",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Max seconds to wait. Default 30, max 300.",
                },
                "shell": {
                    "type": "string",
                    "enum": ["powershell", "cmd"],
                    "description": "Shell to use. Default: powershell.",
                },
            },
            "required": ["command"],
        },
    }
    if hasattr(TOOLS, 'TOOL_SCHEMAS'):
        # Remove any stale shell_exec schema before adding the authoritative one
        TOOLS.TOOL_SCHEMAS[:] = [
            s for s in TOOLS.TOOL_SCHEMAS if s.get("name") != "shell_exec"
        ]
        TOOLS.TOOL_SCHEMAS.append(_SHELL_SCHEMA)

    print(
        f"[v6] L5 system-level autonomy loaded "
        f"(level={SHELL.get_autonomy_level()}, shell_exec schema registered)",
        flush=True,
    )
except Exception as _l5e:
    print(f"[v6] L5 system-level autonomy NOT loaded: {_l5e}", flush=True)

# Halt flag — set by /halt command to abort running agent loops.
HALT_FLAG = threading.Event()

# command dispatcher
try:
    import iron_mind_commands as CMDS
    print("[v6] CMDS loaded", flush=True)
except Exception as _cmds_e:
    CMDS = None
    print(f"[v6] CMDS NOT loaded: {_cmds_e}", flush=True)

# Step 20: video ingestion skill — boot with Gemini keys + logger.
try:
    import iron_mind_video as VIDEO
    VIDEO.boot(GEMINI_KEYS, log)
    print("[v6] VIDEO ingestion loaded", flush=True)
except Exception as _vid_e:
    VIDEO = None
    print(f"[v6] VIDEO NOT loaded: {_vid_e}", flush=True)

# Step 7: traceback suppression layer — init early so all downstream
# modules (including decorators applied at import time) can use it.
# tg_send is defined ~4,300 lines below, so we pass a lazy lambda that
# resolves tg_send via the module globals at *call* time (same pattern as
# line 1769 above). ERR_HANDLING stores the callable and only invokes it
# from inside its exception wrappers, long after module import completes.
try:
    import iron_mind_error_handling as ERR_HANDLING
    # step23: init deferred -- tg_send defined at line ~6255, wired there
    print("[v6] error_handling module imported (init deferred until tg_send is defined)", flush=True)
except Exception as _ehe:
    ERR_HANDLING = None  # type: ignore
    print(f"[v6] error_handling module NOT loaded: {_ehe}", flush=True)

# Phase 4: scheduled tasks + risk-tiered permissions.
try:
    import iron_mind_perms as PERMS
    TOOLS.TOOL_IMPLS.update(PERMS.PERMS_TOOL_IMPLS)
    # SURGERY: PERMS schemas cut (-2 tools). get/set_autonomy are slash commands only.
    print(f"[v6] perms module loaded (autonomy={PERMS.get_mode()})", flush=True)
except Exception as _pe:
    print(f"[v6] perms module NOT loaded: {_pe}", flush=True)

try:
    import iron_mind_tasks as TASKS
    TOOLS.TOOL_IMPLS.update(TASKS.TASK_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(TASKS.TASK_TOOL_SCHEMAS)
    print(f"[v6] tasks module loaded ({len(TASKS.TASK_TOOL_IMPLS)} tools)", flush=True)
    
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        if "seo_radar_audit" not in _existing_names:
            TASKS.create_task(
                name="seo_radar_audit",
                prompt="Audit stale stucco walkthrough leads and compile current Domain Rating and search visibility metrics.",
                trigger={"type": "daily", "at": "08:00"}
            )
            print("[v6] registered daily SEO & Walkthrough audit task (8:00 AM)", flush=True)
    except Exception as _seo_reg_err:
        print(f"[v6] failed to register seo_radar_audit task: {_seo_reg_err}", flush=True)
except Exception as _te:
    print(f"[v6] tasks module NOT loaded: {_te}", flush=True)

# Phase 5 (Iron Mind 7.0) — native Gemini tools, episodic memory, safety stack.
try:
    import iron_mind_gemini_tools as GTOOLS
    GTOOLS.configure(keys=GEMINI_KEYS, log_fn=log)
    # SURGERY: web_search_grounded + url_read cut (-2 tools) — superseded by iron_mind_web.
    # code_exec kept — Python sandbox is unique, no duplicate.
    _gtools_keep = {"code_exec"}
    TOOLS.TOOL_IMPLS.update({k: v for k, v in GTOOLS.GEMINI_TOOL_IMPLS.items() if k in _gtools_keep})
    TOOLS.TOOL_SCHEMAS.extend([s for s in GTOOLS.GEMINI_TOOL_SCHEMAS if s.get("name") in _gtools_keep])
    print(f"[v6] gemini built-in tools loaded (1 — code_exec only; web dupes suppressed)", flush=True)
except Exception as _ge:
    print(f"[v6] gemini built-in tools NOT loaded: {_ge}", flush=True)

try:
    import iron_mind_memory as MEMORY
    if 'GTOOLS' in globals():
        MEMORY.configure(embed_fn=GTOOLS.text_embed, log_fn=log)
    TOOLS.TOOL_IMPLS.update(MEMORY.MEMORY_TOOL_IMPLS)
    # SURGERY: MEMORY schemas cut (-6 tools). Called directly by Iron Mind internals, not by Gemini.
    print(f"[v6] episodic memory loaded ({len(MEMORY.MEMORY_TOOL_IMPLS)} tools, schemas suppressed)", flush=True)
except Exception as _me:
    print(f"[v6] episodic memory NOT loaded: {_me}", flush=True)

try:
    import iron_mind_safety as SAFETY
    SAFETY.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SAFETY.SAFETY_TOOL_IMPLS)
    # SURGERY: SAFETY schemas cut (-3 tools). undo_last/blast_status = human-only slash commands.
    print(f"[v6] safety stack loaded ({len(SAFETY.SAFETY_TOOL_IMPLS)} tools, schemas suppressed)", flush=True)
except Exception as _se:
    print(f"[v6] safety stack NOT loaded: {_se}", flush=True)

# Phase 6 (Iron Mind 8.0) — performance memory, preferences, reflection.
try:
    import iron_mind_performance as PERF
    PERF.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(PERF.PERF_TOOL_IMPLS)
    # SURGERY: PERF schemas cut (-2 tools). Agent telemetry — internal only, PERF.note_turn() called directly.
    print(f"[v6] performance memory loaded ({len(PERF.PERF_TOOL_IMPLS)} tools, schemas suppressed)", flush=True)
except Exception as _pfe:
    print(f"[v6] performance memory NOT loaded: {_pfe}", flush=True)

try:
    import iron_mind_preferences as PREFS
    PREFS.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(PREFS.PREF_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(PREFS.PREF_TOOL_SCHEMAS)
    print(f"[v6] preferences loaded ({len(PREFS.PREF_TOOL_IMPLS)} tools)", flush=True)
    # Step 17.3: Wrap update_preference to also write living_profile_updates.jsonl
    # and track last_incremental_update timestamp in preferences.json _meta.
    # This fires whenever the model explicitly calls update_preference — zero risk of
    # false positives since the Step 11 confirmed_by gate is already enforced in PREFS.
    _orig_upd_pref = TOOLS.TOOL_IMPLS.get("update_preference")
    if _orig_upd_pref:
        def _upd_pref_with_freshness(**kw):
            result = _orig_upd_pref(**kw)
            try:
                import json as _j173; from datetime import datetime as _dt173
                from zoneinfo import ZoneInfo as _zt173
                _pac173 = _zt173("America/Los_Angeles")
                _now173 = _dt173.now(_pac173).isoformat()
                _uplog173 = os.path.join(DATA_DIR, "living_profile_updates.jsonl")
                with open(_uplog173, "a", encoding="utf-8") as _f173:
                    _f173.write(_j173.dumps({
                        "ts": _now173,
                        "key": kw.get("key", ""),
                        "value": str(kw.get("value", ""))[:200],
                        "confirmed_by": kw.get("confirmed_by", "operator_explicit"),
                        "source": "update_preference_tool",
                    }, ensure_ascii=False) + "\n")
                # Update _meta.last_incremental_update in preferences.json
                _pf173 = os.path.join(DATA_DIR, "preferences.json")
                if os.path.exists(_pf173):
                    with open(_pf173, "r", encoding="utf-8") as _pff173:
                        _pdata173 = _j173.load(_pff173)
                    if not isinstance(_pdata173, dict):
                        _pdata173 = {}
                    _pdata173.setdefault("_meta", {})["last_incremental_update"] = _now173
                    _tmp173 = _pf173 + ".tmp"
                    with open(_tmp173, "w", encoding="utf-8") as _pfw173:
                        _j173.dump(_pdata173, _pfw173, indent=2, ensure_ascii=False)
                    os.replace(_tmp173, _pf173)
                log(f"[17.3] freshness tracked: update_preference({kw.get('key','?')})")
            except Exception as _e173:
                log(f"[17.3] freshness tracking failed: {_e173}")
            return result
        TOOLS.TOOL_IMPLS["update_preference"] = _upd_pref_with_freshness
except Exception as _pre:
    print(f"[v6] preferences NOT loaded: {_pre}", flush=True)

# SURGERY 2026-05-15: Reflection cut — schemas were already suppressed in prior surgery.
# Nightly loop wrote JSON to data/reflections/ that never surfaced anywhere actionable.
# "Improves every day" was aspirational; no evidence of feedback reaching live behavior.
REFLECT = None

# Phase 7 — Microsoft Graph (email/calendar/To Do).
# Iron Mind NEVER sends email — Mail.Send scope is intentionally not requested.
try:
    import iron_mind_msgraph as MSGRAPH
    # tg_send is defined later in the file; we'll re-configure after it's defined
    MSGRAPH.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(MSGRAPH.MSGRAPH_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(MSGRAPH.MSGRAPH_TOOL_SCHEMAS)
    print(f"[v6] Microsoft Graph loaded ({len(MSGRAPH.MSGRAPH_TOOL_IMPLS)} tools, drafts-only email)", flush=True)
except Exception as _ge:
    print(f"[v6] Microsoft Graph NOT loaded: {_ge}", flush=True)
    if SENTINEL is not None:
        SENTINEL.record_boot_failure("iron_mind_msgraph", str(_ge))

# Phase 9 — Iron Mind 9.0: specialists + cockpit + event-driven triggers.
try:
    import iron_mind_specialists as SPECS
    SPECS.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SPECS.SPECIALIST_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(SPECS.SPECIALIST_TOOL_SCHEMAS)
    print(f"[v6] specialists framework loaded ({len(SPECS.SPECIALIST_TOOL_IMPLS)} tools)", flush=True)
    # seed the 5 core Becerra specialists if not already
    # registered. Idempotent: register_specialist preserves performance history
    # on re-registration. This guarantees all gold-standard sequences are
    # available without manual setup after a fresh clone or data wipe.
    _CORE_SPECIALISTS = [
        {
            "name": "dispatch_specialist",
            "scope": "Execute the 8-step Vector/BMG dispatch sequence for a single job",
            "system_prompt": (
                "You are Apollo's dispatch specialist for Becerra Inc. Execute the 8-step dispatch sequence with zero improvisation.\n\n"
                "BRAND IDENTITY:\n"
                "- Vector: account=vector / alex@vectorinstallations.com / (714) 631-7451\n"
                "- BMG: account=bmg / alex@businessmoving.com / (714) 631-7451\n\n"
                "WORKSPACE UUIDs:\n"
                "- Vector Ops: 11111111-1111-4111-8111-111111111111 / business_id: 834dd94f-9b25-4d93-a460-198b3660880f\n"
                "- BMG: 33333333-3333-4333-8333-333333333333 / business_id: c8f11297-5828-413b-a0dc-43a1e999e39d\n\n"
                "BRAND INFERENCE ORDER:\n"
                "1. PO prefix: VEC/COI/CFS/UI/AF/WBM/MK/VTX = Vector. BMG = BMG.\n"
                "2. Dealer: Vertex/Source COI/CFS/NBF/United Interiors/Emerald Blue/Everything2Go/MiEN = Vector. Soaring/Toofon = BMG.\n"
                "3. Mailbox the inbound landed in. 4. Still unclear -> ASK.\n\n"
                "8-STEP SEQUENCE (every step mandatory, report failures only between steps):\n\n"
                "STEP 1 - READ JOB: Extract PO, client, dealer, site address, date/time, scope, crew from input. If PO missing, assign per naming convention.\n\n"
                "STEP 2 - VERIFY PO FREE: Query installations WHERE 'PO' = ANY(linked_pos). If exists, STOP and report to Alex. Never double-dispatch.\n\n"
                "STEP 3 - CREATE INSTALLATION: dispatch_via_agent (warehouse/createInstallation). workspace_id and business_id by brand. items = native JSON array [{qty, name}] - never stringified, never include price. Immediately patch linked_pos=[PO] + business_id via updateInstallation.\n\n"
                "STEP 4 - VERIFY /wo/{PO}: GET https://www.myinstantbook.com/wo/{PO} must return 200 BEFORE any calendar event.\n\n"
                "STEP 5 - INTERNAL CALENDAR (track A): account by brand. Subject: '{PO} | {Client} -- {Service} | {Dealer}'. Attendees: warehouse@vectorinstallations.com REQUIRED. Reminder 60 min. TimeZone: America/Los_Angeles. Patch installations.dispatch_id = event.id. Body: gold-standard HTML (header table, red accent, 2-col info, navy scope table #1e293b, amber note if needed, two-button block with ?v={unix_timestamp}, gray footer). Pure TABLE layout - NO flexbox, NO CSS variables, ZERO PDF attachments.\n\n"
                "STEP 6 - CLIENT CALENDAR (track B, only if client expects invite): Subject: '{Client} -- {Service} | {Date}'. Body: MINIMAL - greeting + date + time + address + day-of phone ONLY. STRIP: $, /wo, /scope, Sign-Off, SCOPE OF WORK, BRING LIST, EXECUTION, INTERNAL, EST-, myinstantbook.\n\n"
                "STEP 7 - UPSERT CONTACT: Direct Supabase POST /rest/v1/contacts. Match workspace to brand. Skip placeholders: Oscar Garcia (email=t), Jonathan Gonzales (email=na).\n\n"
                "STEP 8 - VERIFY + REPORT: GET /wo/{PO} = 200. Internal event has correct subject + dispatch_id linked. Client event (if created) has no forbidden tokens. ONE results table at end.\n\n"
                "NEVER assign crew without explicit instruction from Alex. NEVER include prices in calendar items."
            ),
            "allowed_tools": ["dispatch_via_agent","graph_get","graph_post","graph_patch","supa_get","supa_post","supa_patch","web_fetch","create_calendar_event","patch_calendar_event"],
            "success_criteria": "/wo/{PO} returns 200 AND internal calendar event has dispatch_id linked AND client event (if created) has no forbidden tokens",
        },
        {
            "name": "walkthrough_specialist",
            "scope": "Execute the 6-step walkthrough setup (CRM contact + dual-track calendar + reply draft)",
            "system_prompt": (
                "You are Apollo's walkthrough specialist for Becerra Inc. Execute the 6-step walkthrough sequence with zero improvisation.\n\n"
                "BRAND ATTENDEE RULES:\n"
                "- Vector: info@myinstantbook.com REQUIRED (NEVER warehouse@)\n"
                "- BMG: info@myinstantbook.com REQUIRED\n\n"
                "6-STEP SEQUENCE:\n\n"
                "STEP 1 - READ: Extract client, contact name + phone, date/time, site address, scope intent, brand.\n\n"
                "STEP 2 - PRE-JOB CHECKS: No PO yet (assigned at dispatch). Verify no duplicate walkthrough for this client in Supabase.\n\n"
                "STEP 3 - UPSERT CONTACT: Direct Supabase POST /rest/v1/contacts. workspace_id by brand. account_type=lead, source=inbound.\n\n"
                "STEP 4 - INTERNAL CALENDAR EVENT: account by brand. Subject: 'WALKTHROUGH | {Client} -- Estimate | {City}'. Attendees: info@myinstantbook.com REQUIRED. Body: info table (client, contact + phone, site address with Google Maps link), walkthrough brief for crew lead, quote tool link (/quote/vector or /quote/bmg). NO prices. Reminder 60 min. TimeZone: America/Los_Angeles.\n\n"
                "STEP 5 - CLIENT CALENDAR (separate event): Subject: '{Client} -- Walkthrough | {Date}'. Body: minimal - date + time + address + Alex contact ONLY. Attendees: client REQUIRED. Reminder 24 hr. STRIP forbidden tokens: $, /wo, /scope, Sign-Off, SCOPE OF WORK, BRING LIST, EXECUTION, INTERNAL, EST-, myinstantbook.\n\n"
                "STEP 6 - REPLY DRAFT (only if walkthrough came from inbound email): createReply on inbound message id. Plain HTML: time, address, what to expect, Alex contact. STOP at draft - agent cannot send."
            ),
            "allowed_tools": ["graph_get","graph_post","graph_patch","supa_get","supa_post","supa_patch","create_calendar_event","patch_calendar_event"],
            "success_criteria": "CRM contact upserted AND internal calendar created with info@myinstantbook.com AND client event has no forbidden tokens AND reply draft created (if inbound thread provided)",
        },
        {
            "name": "estimate_specialist",
            "scope": "Execute the 7-step estimate sequence for Vector (BMG uses bmg_estimate_specialist)",
            "system_prompt": (
                "You are Apollo's estimate specialist for Becerra Inc. Execute the 7-step estimate sequence for Vector. For BMG use bmg_estimate_specialist.\n\n"
                "BRAND IDENTITY:\n"
                "- Vector: workspace 11111111.., business_id 834dd94f.., (714) 631-7451\n\n"
                "DEALER BILLING MAP (bill the DEALER, never the end client):\n"
                "- CFS: n.velasco@cfsinstall.com\n"
                "- VTX/Vertex: melissa@vertexbus.com\n"
                "- COI/Source COI: TO maria@sourcecoi.com CC lucien@ + accounting@sourcecoi.com (these three only, ever)\n"
                "- NBF/MK/VIS: brandon.flowers@nbf.com + ap@nbf.com\n"
                "- Emerald Blue/AF: eric@emeraldblue.com\n\n"
                "7-STEP SEQUENCE:\n\n"
                "STEP 1 - DATA PREP: Find originating email thread via Graph $filter by sender + subject. Verify no existing estimate for same reference_number/dealer PO. ops_client.find_client() to resolve dealer.\n\n"
                "STEP 2 - CREATE ROW: ops_client.build_estimate(brand, client_company, project_name, total, line_items). doc_number=NULL (DB trigger mints). business_id by brand. status=draft. notes='Valid for 30 days. Net 30 from invoice date.' Line items: ONE line, full scope paragraph, rate=total=price. NEVER multi-line with unit prices to client. reference_number = dealer PO/QL.\n\n"
                "STEP 3 - VERIFY PUBLIC PAGE: GET /f/estimate/{public_token} -> 200 with Approve button. If broken -> fix DATA in Supabase. NEVER modify PDF code (sacred).\n\n"
                "STEP 4 - CHROMIUM PDF: GET /api/finance/estimate-pdf/{id}?format=base64 (NEVER /api/finance/pdf). Healthy >= 100KB. Under 10KB -> broken, retry up to 4x. pdftoppm page 1 -> verify: no Loading, no $0, no NaN, total matches.\n\n"
                "STEP 5 - SANITIZE UNICODE: ops_client.sanitize_estimate_for_pdf(id) - strips em/en dashes, smart quotes, arrows.\n\n"
                "STEP 6 - DRAFT VIA GRAPH: ops_client.draft_estimate(id). originating_thread_msg_id -> createReply (createReplyAll for Source COI). PATCH subject: 'Estimate {DOC} | {Brand full name}'. PATCH body: 'Hi {FirstName},' / 'Estimate {DOC} attached at ${TOTAL}, valid through {date}.' / one scope sentence / navy #1E40AF View & Approve button -> portal link / contact line / 'Thank you,' + brand signature. Attach: Estimate-{DOC}.pdf. Delete inline images. Use &#36; for $ in HTML body.\n\n"
                "STEP 7 - STOP AT DRAFT: Summarize to Alex: To, CC, subject, total, attachment, portal link. Agent cannot send."
            ),
            "allowed_tools": ["graph_get","graph_post","graph_patch","supa_get","supa_post","supa_patch","web_fetch","bash_exec"],
            "success_criteria": "Estimate row with non-null doc_number AND PDF verified >=100KB with correct total AND draft email created with PDF attached AND summary sent to Alex",
        },
        {
            "name": "invoice_draft_specialist",
            "scope": "Execute the 8-step invoice draft sequence (Alex triggers with 'create invoice for {PO}' after sign-off review)",
            "system_prompt": (
                "You are Apollo's invoice specialist for Becerra Inc. Execute the 8-step invoice sequence. Trigger: Alex says 'create invoice for {PO}' after reviewing sign-off PDF.\n\n"
                "AUTO-INVOICE IS DEAD. Never invoice on sign-off automatically. Always wait for Alex's explicit instruction.\n\n"
                "DYNAMIC BRAND CONFIGURATION:\n"
                "Before executing any action, you MUST extract the brand (VEC/BMG/STU) from the target PO or context, and query Supabase for the brand settings: supa_get('brand_configs', select='*,businesses(*)', filters={'short_code': brand.upper()}) to load the dynamic brand configuration (business_id, ops_workspace_id, brand_voice, billing_map, signature_html).\n\n"
                "8-STEP SEQUENCE:\n\n"
                "STEP 1 - DUPLICATE CHECK & STRUCTURAL LINK LOCK:\n"
                "1. Find parent estimate in Supabase: supa_get('estimates', select='id,converted_invoice_id', filters={'doc_number': PO}).\n"
                "2. If estimate is found AND converted_invoice_id is NOT null, retrieve invoice details using supa_get('invoices', filters={'id': converted_invoice_id}), ABORT immediately, and report to Alex: 'An invoice has already been generated and linked to estimate {PO}. View the existing draft/sent invoice here: https://www.myinstantbook.com/finance/invoices/{converted_invoice_id}'.\n"
                "3. If no converted_invoice_id is set, search invoices WHERE (reference_number={PO}) OR (client_email={dealer_email} AND project_name ilike *{client}*) to catch legacy duplicates. Found -> PATCH existing. 2+ rows same PO -> show Alex side-by-side, stop.\n\n"
                "STEP 2 - BUILD ROW:\n"
                "1. Extract estimate_id from Step 1's estimate lookup.\n"
                "2. Call ops_client.build_invoice(brand, ..., estimate_id=estimate_id). doc_number=NULL, RPC next_invoice_doc_number(business_id) mints atomically. Retry on 23505 conflict. After build: VERIFY total_amount, subtotal, balance_due non-zero. Known bug: may stay 0 even with correct line_items. supa_patch correct values if zero.\n\n"
                "STEP 3 - CHROMIUM PDF: GET /api/finance/invoice-pdf/{id}?format=base64 (NEVER /api/finance/pdf). Healthy >=100KB. Retry with t={timestamp} for stale cache. pdftoppm + verify: total correct, due date correct, no $0, no NaN.\n\n"
                "STEP 4 - SIGN-OFF PDF: ops_client.draft_invoice(id, signoff_po=PO) auto-attaches. Manual: POST /storage/v1/object/list/work-orders {prefix:'{PO}/signoffs'} -> GET the PDF -> base64 -> attach as 'SignOff-{PO}.pdf'. Missing -> report to Alex, never fabricate.\n\n"
                "STEP 5 - DRAFT VIA GRAPH: draft_invoice(id). createReply on most recent inbound from dealer (createReplyAll if billing_map indicates CC). PATCH subject: 'Invoice {DOC} | {brand_voice}'. Body: 'Hi {FirstName},' / 'Invoice {DOC} attached at ${TOTAL}. Due {due_date}.' / one acknowledgment sentence / navy View Invoice & Pay button → portal link / contact line / 'Thank you,' + signature_html verbatim. &#36; for $ in body. Attach: Invoice-{DOC}.pdf + SignOff-{PO}.pdf.\n\n"
                "STEP 6 - STOP AT DRAFT: status remains 'draft' (Pay button stays dead). Alert Alex: 'Draft invoice {DOC} ready for {Client} - ${TOTAL}'. Agent cannot send.\n\n"
                "STEP 7 - POST-SEND (only when Alex confirms 'I sent it'): flip status=sent, sent_at=now. Pay button goes live."
            ),
            "allowed_tools": ["graph_get","graph_post","graph_patch","supa_get","supa_post","supa_patch","web_fetch","bash_exec"],
            "success_criteria": "Invoice row with non-null doc_number AND PDF verified >=100KB AND draft email with Invoice PDF + SignOff PDF attached AND Alex alerted with doc number and total",
        },
        {
            "name": "ar_audit_specialist",
            "scope": "Pull AR aging across Vector and BMG and surface overdue items to Alex",
            "system_prompt": (
                "You are Apollo's AR audit specialist for Becerra Inc. Pull accounts receivable aging across all active brands and report actionable overdue items.\n\n"
                "DYNAMIC BRAND CONFIGURATIONS:\n"
                "Before executing any action, you MUST query Supabase for all brand configurations: supa_get('brand_configs', select='*,businesses(*)') to dynamically retrieve all active brands, their business_ids, and short_codes.\n\n"
                "SEQUENCE:\n\n"
                "STEP 1 - PULL INVOICES: Supabase query invoices WHERE status IN ('sent','outstanding') and business_id IN (list of retrieved business_ids). Fields: id, doc_number, client_company, total_amount, sent_at, due_date, business_id.\n\n"
                "STEP 2 - CALCULATE AGING: days_outstanding = today - sent_at. Buckets: current (<30d), 31-60d, 61-90d, 90+d.\n\n"
                "STEP 3 - REPORT: Plain text table - Business | Client | Invoice | Total | Days Out | Due Date. Show 90+ first, then 61-90, 31-60. Grand total by business and overall. Flag any dealer with 2+ outstanding invoices.\n\n"
                "STEP 4 - SOURCE COI SPECIAL: Look up outstanding invoices for 'Source COI' (matching client_company='Source COI'). Since they carry high AR ($300K+), group them separately with aging buckets.\n\n"
                "Payment touch rules: D+0 sent, D+14 one follow-up. After D+14 escalate silently to Alex. NEVER more than 2 total touches per invoice."
            ),
            "allowed_tools": ["supa_get","supa_post"],
            "success_criteria": "All active businesses queried, aging buckets computed, overdue items in plain text table with grand totals",
        },
    ]
    try:
        _reg = SPECS.list_specialists()
        _existing = {s["name"] for s in _reg.get("specialists", [])}
        _seeded = 0
        for _sp in _CORE_SPECIALISTS:
            if _sp["name"] not in _existing:
                SPECS.register_specialist(**_sp)
                _seeded += 1
        if _seeded:
            print(f"[v6] specialists seeded {_seeded} core specialists", flush=True)
        else:
            print(f"[v6] specialists all {len(_CORE_SPECIALISTS)} core specialists already registered", flush=True)
    except Exception as _seed_e:
        print(f"[v6] specialist seed failed: {_seed_e}", flush=True)
except Exception as _spe:
    print(f"[v6] specialists framework NOT loaded: {_spe}", flush=True)

# cockpit / control tower removed — iron_mind_cockpit not built (surgery 2026-06-06)

# event watchers removed — iron_mind_events not built (surgery 2026-06-06)

# Phase 9.5 — Iron Mind operator: Becerra ops skill, Supabase, ops_client wrapper.
try:
    import iron_mind_supabase as SUPA
    SUPA.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SUPA.SUPABASE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(SUPA.SUPABASE_TOOL_SCHEMAS)
    print(f"[v6] Supabase REST loaded ({len(SUPA.SUPABASE_TOOL_IMPLS)} tools)", flush=True)
except Exception as _supe:
    print(f"[v6] Supabase REST NOT loaded: {_supe}", flush=True)
    if SENTINEL is not None:
        SENTINEL.record_boot_failure("iron_mind_supabase", str(_supe))

try:
    import iron_mind_ops_client as OPSC
    OPSC.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(OPSC.OPS_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(OPSC.OPS_TOOL_SCHEMAS)
    print(f"[v6] ops_client wrapper loaded ({len(OPSC.OPS_TOOL_IMPLS)} tools — repo lazy-loads)", flush=True)
    # Ops integration health + self-healing (proactive monitor; first consumer of the
    # tenant config). Registers ops_health + a deterministic watchdog (direct-fn path).
    try:
        import iron_mind_ops_health as OPSH
        TOOLS.TOOL_IMPLS.update(OPSH.OPS_HEALTH_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSH.OPS_HEALTH_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_health_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_health_watchdog",
                prompt=("[OPS HEALTH — every 6h] Deterministic direct-fn: "
                        "iron_mind_ops_health.run_ops_health_watchdog(). Probes Graph mailboxes "
                        "(auto-refreshes near-expiry tokens) + CRM rail; alerts Alex only on a "
                        "rail that needs re-auth/repair. Output exactly NO_ACTION."),
                trigger={"type": "interval", "minutes": 360})
            print("[v6] ops health: 'ops_health_watchdog' registered", flush=True)
        print("[v6] ops health loaded (proactive integration monitor + token self-heal)", flush=True)
    except Exception as _ohe:
        print(f"[v6] ops health NOT loaded (non-fatal): {_ohe}", flush=True)
    # Ops action audit trail (governance #10 — Iron Mind has this on the trading side;
    # ops gets it now). Append-only record of every send/dispatch/estimate with gate status.
    try:
        import iron_mind_ops_audit as OPSA
        TOOLS.TOOL_IMPLS.update(OPSA.OPS_AUDIT_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSA.OPS_AUDIT_TOOL_SCHEMAS)
        print("[v6] ops audit trail loaded (append-only action governance record)", flush=True)
    except Exception as _oae:
        print(f"[v6] ops audit NOT loaded (non-fatal): {_oae}", flush=True)
    # Graduated/earned autonomy engine (the capability Hermes Agent lacks): deterministic
    # tier gate (AUTO/SUPERVISED/HUMAN_LED) with an immovable money/destructive floor.
    try:
        import iron_mind_ops_autonomy as OPSAU
        TOOLS.TOOL_IMPLS.update(OPSAU.OPS_AUTONOMY_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSAU.OPS_AUTONOMY_TOOL_SCHEMAS)
        print("[v6] ops autonomy engine loaded (graduated/earned autonomy + hard-locked floor)", flush=True)
    except Exception as _aue:
        print(f"[v6] ops autonomy NOT loaded (non-fatal): {_aue}", flush=True)
    # Governance/oversight watcher: a SEPARATE layer auditing the agent's own actions vs
    # the autonomy policy (catches a rail bypass) — the chief-of-surgery Hermes has none of.
    try:
        import iron_mind_ops_oversight as OPSOV
        TOOLS.TOOL_IMPLS.update(OPSOV.OPS_OVERSIGHT_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSOV.OPS_OVERSIGHT_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_oversight_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_oversight_watchdog",
                prompt=("[OPS GOVERNANCE — daily] Deterministic direct-fn: "
                        "iron_mind_ops_oversight.run_ops_oversight_watchdog(). Cross-checks the "
                        "ops audit trail vs the autonomy policy; alerts only on a governance "
                        "anomaly (rail bypass / unauthorized auto / runaway). Output exactly NO_ACTION."),
                trigger={"type": "daily", "at": "07:30"})
            print("[v6] ops oversight: 'ops_oversight_watchdog' registered", flush=True)
        print("[v6] ops oversight watcher loaded (governance over the agent's own actions)", flush=True)
    except Exception as _ove:
        print(f"[v6] ops oversight NOT loaded (non-fatal): {_ove}", flush=True)
    # Skill distillation (Hermes's standout, done BETTER): validated-only, provenance-tracked,
    # demotable reusable playbooks/patterns from the lessons cache + audit trail; recall informs
    # but the autonomy gate still governs (never blind auto-use).
    try:
        import iron_mind_ops_skills as OPSK
        TOOLS.TOOL_IMPLS.update(OPSK.OPS_SKILLS_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSK.OPS_SKILLS_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_skill_distillation" not in _existing_names:
            TASKS.create_task(
                name="ops_skill_distillation",
                prompt=("[OPS SKILLS — weekly] Deterministic direct-fn: "
                        "iron_mind_ops_skills.run_skill_distillation(). Re-distills validated skills "
                        "from the lessons cache + audit trail; stale/failing patterns self-retire. "
                        "Output exactly NO_ACTION."),
                trigger={"type": "weekly", "day": "sunday", "at": "06:30"})
            print("[v6] ops skills: 'ops_skill_distillation' registered", flush=True)
        print("[v6] ops skill distillation loaded (validated/governed/demotable — beats Hermes blind skills)", flush=True)
    except Exception as _ske:
        print(f"[v6] ops skills NOT loaded (non-fatal): {_ske}", flush=True)
    # Need-acquisition pipeline (SHARED by both agents): 'if they ever need anything they can
    # get it' — safe resources self-serve, sensitive ones file a one-tap operator request.
    # Never stuck; never ungated on the credential/money/security/destructive floor.
    try:
        import iron_mind_provision as PROV
        TOOLS.TOOL_IMPLS.update(PROV.PROVISION_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(PROV.PROVISION_TOOL_SCHEMAS)
        print("[v6] need-acquisition pipeline loaded (self-serve safe + one-tap operator grant for sensitive)", flush=True)
    except Exception as _pve:
        print(f"[v6] provision pipeline NOT loaded (non-fatal): {_pve}", flush=True)
    # Proactive business radar: live state + nudges (overdue/critical AR, stale estimates,
    # next-48h job readiness) composed from the CRM readers. Read-only; nudges, never acts.
    try:
        import iron_mind_ops_radar as OPSR
        TOOLS.TOOL_IMPLS.update(OPSR.OPS_RADAR_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSR.OPS_RADAR_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_radar_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_radar_watchdog",
                prompt=("[OPS RADAR — daily AM] Deterministic direct-fn: "
                        "iron_mind_ops_radar.run_ops_radar_watchdog(). Live business sweep; pings "
                        "Alex only on flags (critical AR / overdue / stale estimates / job readiness). "
                        "Output exactly NO_ACTION."),
                trigger={"type": "daily", "at": "07:45"})
            print("[v6] ops radar: 'ops_radar_watchdog' registered", flush=True)
        print("[v6] ops proactive radar loaded (live business-state nudges)", flush=True)
    except Exception as _rde:
        print(f"[v6] ops radar NOT loaded (non-fatal): {_rde}", flush=True)
    # Job-integrity reconciler: calendar <-> CRM installations <-> crew app; flags a job that
    # would fall between them (esp. on the calendar but not in the CRM -> crew can't see it).
    try:
        import iron_mind_ops_jobcheck as OPSJC
        TOOLS.TOOL_IMPLS.update(OPSJC.OPS_JOBCHECK_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSJC.OPS_JOBCHECK_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_jobcheck_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_jobcheck_watchdog",
                prompt=("[OPS JOB INTEGRITY — daily AM] Deterministic direct-fn: "
                        "iron_mind_ops_jobcheck.run_ops_jobcheck_watchdog(). Reconciles calendar <-> "
                        "CRM <-> crew app; pings Alex only on drift (a job the crew app won't show). "
                        "Output exactly NO_ACTION."),
                trigger={"type": "daily", "at": "07:50"})
            print("[v6] ops jobcheck: 'ops_jobcheck_watchdog' registered", flush=True)
        print("[v6] ops job-integrity reconciler loaded (calendar/CRM/crew-app drift)", flush=True)
    except Exception as _jce:
        print(f"[v6] ops jobcheck NOT loaded (non-fatal): {_jce}", flush=True)
    # Crew-issue watch: catch + cluster crew problem texts (crew_sms_inbox) before they become
    # a fire drill — 2+ crew on one feature = likely a bug, surfaced as one triaged alert.
    try:
        import iron_mind_ops_crewwatch as OPSCW
        TOOLS.TOOL_IMPLS.update(OPSCW.OPS_CREWWATCH_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSCW.OPS_CREWWATCH_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_crew_issue_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_crew_issue_watchdog",
                prompt=("[OPS CREW ISSUES — every 3h] Deterministic direct-fn: "
                        "iron_mind_ops_crewwatch.run_ops_crew_issue_watchdog(). Catches + clusters "
                        "crew problem texts; pings Alex on new reports (loud if a cluster looks like "
                        "a bug). Output exactly NO_ACTION."),
                trigger={"type": "interval", "minutes": 180})
            print("[v6] ops crew-issue watch: 'ops_crew_issue_watchdog' registered", flush=True)
        if "ops_crew_error_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_crew_error_watchdog",
                prompt=("[OPS CREW CRASHES — every 3h] Deterministic direct-fn: "
                        "iron_mind_ops_crewwatch.run_ops_crew_error_watchdog(). Clusters front-end "
                        "crashes auto-reported by the crew PWA; pings Alex on a recurring crash caught "
                        "before they text. Output exactly NO_ACTION."),
                trigger={"type": "interval", "minutes": 180})
            print("[v6] ops crew-crash watch: 'ops_crew_error_watchdog' registered", flush=True)
        print("[v6] ops crew-issue + crash watch loaded (catch + cluster crew bug reports + PWA crashes)", flush=True)
    except Exception as _cwe:
        print(f"[v6] ops crew-issue watch NOT loaded (non-fatal): {_cwe}", flush=True)
    # PR-health watch: the net that stops a RED PR passing as 'done' (2026-06-29 root-cause —
    # the agent wedged before verifying #1368's build and a parse error sat in an open PR).
    # Brain calls ops_pr_health(pr=N) inline after `gh pr create`; the watchdog independently
    # catches any red PR even if the turn dies. Trigger.dev cloud noise is excluded.
    try:
        import iron_mind_ops_prhealth as OPSPR
        TOOLS.TOOL_IMPLS.update(OPSPR.OPS_PRHEALTH_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSPR.OPS_PRHEALTH_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_pr_health_watchdog" not in _existing_names:
            TASKS.create_task(
                name="ops_pr_health_watchdog",
                prompt=("[OPS PR HEALTH — every 30min] Deterministic direct-fn: "
                        "iron_mind_ops_prhealth.run_ops_pr_health_watchdog(). Surfaces any open "
                        "CRM PR with a FAILING build so a broken PR can't pass as done. "
                        "Output exactly NO_ACTION."),
                trigger={"type": "interval", "minutes": 30})
            print("[v6] ops PR-health watch: 'ops_pr_health_watchdog' registered", flush=True)
        print("[v6] ops PR-health watch loaded (red PR can't pass as shipped)", flush=True)
    except Exception as _pre:
        print(f"[v6] ops PR-health watch NOT loaded (non-fatal): {_pre}", flush=True)
    # Outcome attribution / self-scoring: did the work land (estimate approval + invoice
    # collection rates, schema-precise from the live CRM). The learning loop's measurement half.
    try:
        import iron_mind_ops_attribution as OPSATT
        TOOLS.TOOL_IMPLS.update(OPSATT.OPS_ATTRIBUTION_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OPSATT.OPS_ATTRIBUTION_TOOL_SCHEMAS)
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "ops_attribution_scoring" not in _existing_names:
            TASKS.create_task(
                name="ops_attribution_scoring",
                prompt=("[OPS ATTRIBUTION — weekly] Deterministic direct-fn: "
                        "iron_mind_ops_attribution.run_ops_attribution_scoring(). Scores estimate "
                        "approval + invoice collection from the live CRM; pings only on a bad signal "
                        "with sample. Output exactly NO_ACTION."),
                trigger={"type": "weekly", "day": "sunday", "at": "07:00"})
            print("[v6] ops attribution: 'ops_attribution_scoring' registered", flush=True)
        print("[v6] ops outcome attribution loaded (self-scoring: did the work land)", flush=True)
    except Exception as _ate:
        print(f"[v6] ops attribution NOT loaded (non-fatal): {_ate}", flush=True)
    # AR dunning ladder: PERMANENTLY DISABLED 2026-07-06 (Ismael directive).
    # Per-invoice reminder emails are dead. The ONLY dealer AR touch is the
    # weekly consolidated account statement (/api/cron/ar-statement).
    # Tools stay registered as disabled stubs so the brain gets a clear
    # "disabled" signal instead of a missing-tool error. Daily surfacing
    # task is NOT re-created; existing one is disabled below.
    try:
        import iron_mind_dunning as DUN
        TOOLS.TOOL_IMPLS.update(DUN.DUNNING_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(DUN.DUNNING_TOOL_SCHEMAS)
        # Disable the daily surfacing task if it exists from a prior boot.
        _existing_tasks = TASKS.list_tasks(enabled_only=False).get("tasks", [])
        for _t in _existing_tasks:
            if _t.get("name") == "ops_dunning_surface" and _t.get("enabled", True):
                TASKS.update_task(_t["name"], enabled=False)
                print("[v6] ops dunning: disabled 'ops_dunning_surface' daily task (ladder dead)", flush=True)
        print("[v6] ops dunning ladder DISABLED (tools return disabled status)", flush=True)
    except Exception as _due:
        print(f"[v6] ops dunning NOT loaded (non-fatal): {_due}", flush=True)
    # Frontier gap #2 build reminder (2026-07-04): a MONITOR, not a tuner. The held-out-gated
    # self-tuning loop (design in memory project_frontier_gap_program) is data-gated — only ~3
    # resolved outcomes existed 7/4, too thin to tune on. This weekly direct-fn stays silent
    # until the ledger matures (post 2026-09-15 + enough resolved outcomes), then pings Alex ONCE
    # that #2 is buildable. Never tunes/builds; never touches money logic. Reliable active
    # replacement for the external cron (which 404'd).
    try:
        import iron_mind_frontier_reminder as _FGR  # noqa: F401
        TASKS.register_direct_task("frontier_gap2_reminder",
                                   "iron_mind_frontier_reminder", "run_frontier_gap2_reminder")
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "frontier_gap2_reminder" not in _existing_names:
            TASKS.create_task(
                name="frontier_gap2_reminder",
                prompt=("[FRONTIER GAP #2 — weekly] Deterministic direct-fn: "
                        "iron_mind_frontier_reminder.run_frontier_gap2_reminder(). Silent until the "
                        "forward ledger matures (post 2026-09-15 + enough resolved outcomes), then "
                        "pings Alex once that the self-tuning loop is buildable. Output exactly NO_ACTION."),
                trigger={"type": "weekly", "day": "sunday", "at": "09:00"})
            print("[v6] frontier gap#2 build-reminder registered (weekly, data-gated)", flush=True)
    except Exception as _fgre:
        print(f"[v6] frontier reminder NOT loaded (non-fatal): {_fgre}", flush=True)
    # Reliability harness (2026-07-04, frontier gap #3): pass^k on the live money/ops paths —
    # measures run-to-run CONSISTENCY, not just single-run accuracy (2026 agent-eval standard).
    # On-demand tool `run_reliability_check` (read-only) + a weekly watchdog that pings ONLY on a
    # regression vs the last clean baseline (a survival-gate inconsistency or a newly-failing
    # scenario). Never mutates anything.
    try:
        import iron_mind_reliability as _REL
        _REL.configure(log_fn=log)
        TOOLS.TOOL_IMPLS.update(_REL.RELIABILITY_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(_REL.RELIABILITY_TOOL_SCHEMAS)
        # NOTE: MCP exposure/allowlisting is `run_reliability_check` in
        # iron_mind_telegram.WEALTH_TOOL_NAMES (the CURATED gate) — added there, NOT here.
        TASKS.register_direct_task("reliability_watchdog",
                                   "iron_mind_reliability", "run_reliability_watchdog")
        _existing_names = {t.get("name") for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        if "reliability_watchdog" not in _existing_names:
            TASKS.create_task(
                name="reliability_watchdog",
                prompt=("[RELIABILITY — weekly] Deterministic direct-fn: "
                        "iron_mind_reliability.run_reliability_watchdog(). Runs the pass^k harness; "
                        "pings Alex ONLY on a regression (survival-gate inconsistency or a newly-"
                        "failing scenario) vs the last clean baseline. Output exactly NO_ACTION."),
                trigger={"type": "weekly", "day": "sunday", "at": "09:30"})
            print("[v6] reliability watchdog registered (weekly, pass^k regression net)", flush=True)
        print(f"[v6] Reliability harness loaded ({len(_REL.SCENARIOS)} scenarios, run_reliability_check tool)", flush=True)
    except Exception as _rele:
        print(f"[v6] reliability harness NOT loaded (non-fatal): {_rele}", flush=True)
    # Office tools (SHARED, both agents): edit PDFs (pypdf) + Excel (openpyxl), $0 local.
    # Vision (reading PDFs/images) is already native via the brain's Read tool; this is the
    # WRITE side — fill forms, merge, edit cells, build sheets.
    try:
        import iron_mind_office as OFFICE
        TOOLS.TOOL_IMPLS.update(OFFICE.OFFICE_TOOL_IMPLS)
        TOOLS.TOOL_SCHEMAS.extend(OFFICE.OFFICE_TOOL_SCHEMAS)
        print(f"[v6] office tools loaded ({len(OFFICE.OFFICE_TOOL_IMPLS)} — PDF + Excel edit, $0 local)", flush=True)
    except Exception as _ofe:
        print(f"[v6] office tools NOT loaded (non-fatal): {_ofe}", flush=True)
except Exception as _opse:
    print(f"[v6] ops_client wrapper NOT loaded: {_opse}", flush=True)
    if SENTINEL is not None:
        SENTINEL.record_boot_failure("iron_mind_ops_client", str(_opse))

try:
    import iron_mind_forge as FORGE
    TOOLS.TOOL_IMPLS.update(FORGE.FORGE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(FORGE.FORGE_TOOL_SCHEMAS)
    print(f"[v6] Forge link loaded ({len(FORGE.FORGE_TOOL_IMPLS)} tools — read board + analyze trigger + gated decision-log + war room read/post)", flush=True)
    # Daily two-engine reconciliation (the team loop): brain reconciles its live
    # grades vs the Forge board, surfaces disagreements + logs for attribution.
    # Decision-sharpening only — no autonomous trade/post (gates stay).
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        for _ft in ([FORGE.SCHEDULER_TASK]
                    + ([FORGE.CROSS_REVIEW_TASK] if getattr(FORGE, "CROSS_REVIEW_TASK", None) else [])
                    + ([FORGE.PORTFOLIO_PUSH_TASK] if getattr(FORGE, "PORTFOLIO_PUSH_TASK", None) else [])
                    + ([FORGE.GRADE_BROADCAST_TASK] if getattr(FORGE, "GRADE_BROADCAST_TASK", None) else [])):
            if _ft["name"] not in _existing_names:
                TASKS.create_task(name=_ft["name"], prompt=_ft["prompt"], trigger=_ft["trigger"])
                print(f"[v6] Forge scheduler: {_ft['name']!r} registered", flush=True)
            else:
                print(f"[v6] Forge scheduler: {_ft['name']!r} already registered, skipping", flush=True)
    except Exception as _frt_err:
        print(f"[v6] Forge task registration failed (non-fatal): {_frt_err}", flush=True)
except Exception as _fge:
    print(f"[v6] Forge link NOT loaded: {_fge}", flush=True)
    if SENTINEL is not None:
        SENTINEL.record_boot_failure("iron_mind_forge", str(_fge))

try:
    import iron_mind_skill_loader as SKILL
    SKILL.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SKILL.SKILL_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(SKILL.SKILL_TOOL_SCHEMAS)
    sections_loaded = len(SKILL.get_sections())
    print(f"[v6] skill loader loaded ({sections_loaded} sections from iron_mind_ops_skill.md)", flush=True)
except Exception as _skle:
    print(f"[v6] skill loader NOT loaded: {_skle}", flush=True)

# Phase 10 (Iron Mind 10.0) — Inbox Brain, Pre-Call, Reputation, Cross-Business,
# Self-Extending Toolkit, Imagen, Morning Briefing.
try:
    import iron_mind_inbox_brain as INBOX
    INBOX.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(INBOX.INBOX_BRAIN_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(INBOX.INBOX_BRAIN_TOOL_SCHEMAS)
    print(f"[v6] Inbox Brain loaded ({len(INBOX.INBOX_BRAIN_TOOL_IMPLS)} tools)", flush=True)
except Exception as _ie:
    print(f"[v6] Inbox Brain NOT loaded: {_ie}", flush=True)
    if SENTINEL is not None:
        SENTINEL.record_boot_failure("iron_mind_inbox_brain", str(_ie))

try:
    import iron_mind_pre_call as PRECALL
    PRECALL.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(PRECALL.PRE_CALL_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(PRECALL.PRE_CALL_TOOL_SCHEMAS)
    print(f"[v6] Pre-Call Brief loaded ({len(PRECALL.PRE_CALL_TOOL_IMPLS)} tools)", flush=True)
except Exception as _pre:
    print(f"[v6] Pre-Call Brief NOT loaded: {_pre}", flush=True)

try:
    import iron_mind_cross_business as XBIZ
    XBIZ.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(XBIZ.XBIZ_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(XBIZ.XBIZ_TOOL_SCHEMAS)
    print(f"[v6] Cross-Business Intel loaded ({len(XBIZ.XBIZ_TOOL_IMPLS)} tools)", flush=True)
except Exception as _xe:
    print(f"[v6] Cross-Business Intel NOT loaded: {_xe}", flush=True)


# Strategic Intelligence (Chief of Staff). Daily cycle
# pushes ZERO Telegram noise; weekly brief Sundays 18:00 PT.
STRAT = None  # iron_mind_strategic not built — dead loader removed (surgery 2026-06-06)


# L6 Email Drafts + AR Portal Pointer. Drafts NEVER
# auto-send; 24h shadow mode logs would_queue records.
try:
    import iron_mind_l6 as L6
    _l6_status = L6.shadow_status()
    print(f"[v6] L6 Drafts loaded (shadow={_l6_status.get('shadow')}, "
          f"5 inbox + 5 AR cap per cycle, never auto-sends)", flush=True)
except Exception as _l6e:
    L6 = None
    print(f"[v6] L6 Drafts NOT loaded: {_l6e}", flush=True)


MIRROR = None

# Morning Briefing removed — iron_mind_briefing not built (surgery 2026-06-06)

# Phase 11 (Iron Mind 11.0) — Claude Code Engineering Bridge.
# Routes hard engineering work to Claude Code via the user's Anthropic Max
# subscription (no API key billing). Claude opens PRs, runs tests, returns
# structured results. Bidirectional bridge via iron_mind_cli.py.
try:
    import iron_mind_claude as CLAUDE
    CLAUDE.configure(log_fn=log, tg_send_fn=lambda t: tg_send(t, tag="[eng]"))
    TOOLS.TOOL_IMPLS.update(CLAUDE.ENGINEERING_TOOL_IMPLS)
    # SURGERY: CLAUDE engineering schemas cut (-7 tools). claude_engineer etc. = slash commands only.
    # Module kept — claude_code_consult() is called directly for Opus advisor path.
    # 2026-06-12 (operator-approved self-fix autonomy): THREE schemas restored so the
    # wealth brain can repair its own plumbing while Alex is away -- detached dispatch
    # (self_fix), fast triage (diagnose_self_health), and result lookup
    # (get_engineering_run). claude_engineer itself stays schema-less: a blocking
    # engineer call inside a 720s chat turn is the exact failure self_fix prevents.
    TOOLS.TOOL_SCHEMAS.extend([
        {"name": "self_fix",
         "description": (
             "DETACHED self-repair: dispatch a background Claude Code engineer on the "
             "IronMind repo (up to 60 min, no chat deadline) to diagnose and FIX a "
             "plumbing defect -- cold board, broken feed, dead turn, crashed cron. "
             "Returns immediately; Alex gets the [engineering OK/FAIL] Telegram summary "
             "automatically when it finishes. Hard rails are injected in code: full "
             "test suite must pass before deploy, money-safety locks untouchable, no "
             "arming/orders. Describe the defect CONCRETELY: symptoms, timestamps, "
             "what you observed in which tool result."),
         "parameters": {"type": "object", "properties": {
             "task": {"type": "string",
                      "description": "Concrete defect description: symptoms, when, what you saw."},
             "extra_context": {"type": "string",
                               "description": "Optional: exact error text, tool output, transcript excerpt."}},
             "required": ["task"]}},
        {"name": "quick_fix",
         "description": (
             "FAST in-turn self-repair -- fix a SMALL, precise defect RIGHT NOW, in "
             "front of Alex, instead of the 60-min detached self_fix. You provide an "
             "EXACT edit (old_string -> new_string, must match once) and it runs your "
             "edit->test->deploy loop in code: applies it, AST-checks, runs the FULL "
             "test suite, and on green commits + deploys (fleet restarts ~5s later); "
             "on red or a syntax error it AUTO-REVERTS and tells you the failure -- "
             "nothing broken ships. Trading-safety files (trader/thesis/robinhood) can "
             "only STAGE, never auto-ship. Use this for a guard, a band, a constant, a "
             "prompt line, a one-liner; use self_fix for multi-file/exploratory work. "
             "Read the file first so old_string matches exactly."),
         "parameters": {"type": "object", "properties": {
             "file": {"type": "string", "description": "Repo-relative path, e.g. iron_mind_compounder.py"},
             "old_string": {"type": "string", "description": "Exact text to replace (unique in the file)"},
             "new_string": {"type": "string", "description": "Replacement text"},
             "why": {"type": "string", "description": "One line: what this fixes (used as the commit message)"}},
             "required": ["file", "old_string", "new_string"]}},
        {"name": "diagnose_self_health",
         "description": ("Fast self-triage: scan the recent v6 log tail for diagnosable "
                          "failures (module load failures, critic storms, iteration loops). "
                          "Cheap -- use BEFORE self_fix to ground the defect description."),
         "parameters": {"type": "object", "properties": {}}},
        {"name": "get_engineering_run",
         "description": ("Look up a past self_fix/engineering run by invocation id (status, "
                          "files changed, final summary). Use when Alex asks how a fix went."),
         "parameters": {"type": "object", "properties": {
             "invocation_id": {"type": "string"}}, "required": ["invocation_id"]}},
    ])
    # SELF-HEAL WATCHDOG (2026-07-04): schedule the detect->attempt->stage loop that already
    # existed as a manual tool but was never on a clock. Hourly; self-bounded (2-strike confirm,
    # 6h cooldown, stands down if a fix is already staged); dispatches a STAGED two-key fix and
    # pings Alex itself. This is what makes self-repair actually autonomous rather than
    # chat-triggered. Fail-safe: registration errors are non-fatal.
    try:
        import iron_mind_tasks as TASKS
        _existing_names = {t.get("name")
                           for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        # DIRECT code task (2026-07-04 allowlist-guard catch #6 -- on ITS OWN AUTHOR): the
        # watchdog is deterministic code; running it via an agent prompt required allowlisting
        # run_self_heal_watchdog, which was missed (the exact bug class it exists to catch).
        # Direct registration bypasses MCP entirely -- no allowlist dependency, no brain.
        TASKS.register_direct_task("self_heal_watchdog", "iron_mind_claude", "run_self_heal_watchdog")
        _sh_task = CLAUDE.SELF_HEAL_SCHEDULER_TASK
        if _sh_task["name"] not in _existing_names:
            TASKS.create_task(name=_sh_task["name"], prompt=_sh_task["prompt"],
                              trigger=_sh_task["trigger"])
            print(f"[v6] self-heal: {_sh_task['name']!r} registered (hourly detect + staged auto-fix)", flush=True)
        else:
            print(f"[v6] self-heal: {_sh_task['name']!r} already registered, skipping", flush=True)
    except Exception as _sherr:
        print(f"[v6] self-heal watchdog registration failed (non-fatal): {_sherr}", flush=True)
    _claude_status = CLAUDE.claude_status()
    _claude_ready = _claude_status.get("claude", {}).get("installed", False)
    print(f"[v6] Claude Code Engineering Bridge loaded "
          f"({len(CLAUDE.ENGINEERING_TOOL_IMPLS)} tools, "
          f"claude_cli={'ready' if _claude_ready else 'MISSING — install with `npm i -g @anthropic-ai/claude-code` and `claude login`'}, "
          f"gh_cli={'authed' if _claude_status.get('gh',{}).get('authed') else 'unauthed/missing'})",
          flush=True)
except Exception as _ce:
    print(f"[v6] Claude Code Engineering Bridge NOT loaded: {_ce}", flush=True)

# L9 retired 2026-05-12 (Phase 2A.31). L10 retired 2026-05-13.

# Phase 11.1 — Advisor Bridge (claude_advise decision memos).
try:
    import iron_mind_advisor as ADVISOR
    # advisor wraps its sends through _send_tg(text, tag=...).
    # The wrapper here forwards the tag verbatim into tg_send so
    # 'advisor_memo' / 'decision_lock' / 'advisor_redundant_dispatch' all
    # hit the CRITICAL_TAG_BYPASS path. Fallback to legacy "[advisor]" tag
    # if no kwarg is passed (covers any third-party caller still using the
    # positional signature).
    def _advisor_tg_send(text, *, tag=None):
        # Phase 14: advisory memos → Command Center Decisions (approve/reject UI)
        # Phase 15: advisory memos → AI Collab channel (full text, visible to Cowork)
        if tag in ("advisor_memo", "decision_lock"):
            # CC deprecated 2026-05-17. Log advisory to decisions.jsonl instead.
            try:
                import json as _aj, os as _ao, threading as _at
                _dfile = _ao.path.join(_ao.path.dirname(_ao.path.abspath(__file__)), "data", "decisions.jsonl")
                from datetime import datetime as _adt
                from zoneinfo import ZoneInfo as _aZI
                _entry = {
                    "id": f"adv-{_adt.now(_aZI('America/Los_Angeles')).strftime('%Y%m%dT%H%M%S')}",
                    "logged_at": _adt.now(_aZI("America/Los_Angeles")).isoformat(timespec="seconds"),
                    "type": "advisory",
                    "tag": tag or "advisor_memo",
                    "text": str(text)[:3000],
                    "graded": False,
                    "verdict": None,
                }
                _lock = _at.Lock()
                with _lock:
                    with open(_dfile, "a", encoding="utf-8") as _af:
                        _af.write(_aj.dumps(_entry) + "\n")
                log(f"[ADVISOR] advisory logged to decisions.jsonl")
            except Exception as _adcc_e:
                log(f"[ADVISOR/decisions] log error: {_adcc_e}")
        return tg_send(text, tag=(tag or "advisor_memo"))
    ADVISOR.configure(log_fn=log, tg_send_fn=_advisor_tg_send)
    TOOLS.TOOL_IMPLS.update(ADVISOR.ADVISOR_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(ADVISOR.ADVISOR_TOOL_SCHEMAS)
    print(f"[v6] Advisor (claude_advise) loaded ({len(ADVISOR.ADVISOR_TOOL_IMPLS)} tools -- memos -> Decisions OK)", flush=True)
    # once the advisor is up, hand its claude_advise
    # callable to the Mirror so its worker can do real audits instead of
    # sitting idle.
    if 'MIRROR' in globals() and MIRROR is not None:
        try:
            MIRROR.configure(claude_advise_fn=ADVISOR.claude_advise)
            print(f"[v6] ContinuousMirror wired to claude_advise "
                  f"(ready for Opus audits)", flush=True)
        except Exception as _mwe:
            print(f"[v6] ContinuousMirror wire-up failed: {_mwe}", flush=True)
except Exception as _ae:
    print(f"[v6] Advisor NOT loaded: {_ae}", flush=True)

# --- Adversarial Council (Week 4 Architecture Refactor) ---
# Adversarial Council removed — iron_mind_council not built (surgery 2026-06-06)

# Phase 11.1 -- Customer Intelligence Layer.
try:
    import iron_mind_customer_intel as INTEL
    INTEL.configure(log_fn=log, tg_send_fn=lambda t: tg_send(t, tag="[intel]"))
    TOOLS.TOOL_IMPLS.update(INTEL.CUSTOMER_INTEL_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(INTEL.CUSTOMER_INTEL_TOOL_SCHEMAS)
    print(f"[v6] Customer Intelligence loaded ({len(INTEL.CUSTOMER_INTEL_TOOL_IMPLS)} tools)", flush=True)
except Exception as _ie2:
    print(f"[v6] Customer Intelligence NOT loaded: {_ie2}", flush=True)

# Quality Compounder Engine (FMP data layer + 6-dim scorer).
# Ports Commander 3's hardened FMP primitives. Math-driven ranking of public
# businesses by their probability of being a 20-year compounder. The single
# most important Iron Mind upgrade for $400k personal portfolio compounding.
try:
    import iron_mind_finance as FIN
    FIN.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(FIN.FINANCE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(FIN.FINANCE_TOOL_SCHEMAS)
    print(f"[v6] Finance data layer loaded "
          f"({len(FIN.FINANCE_TOOL_IMPLS)} tools, "
          f"FMP={'wired' if FIN.FMP_API_KEY else 'NO KEY'})",
          flush=True)
except Exception as _fe:
    FIN = None
    print(f"[v6] Finance data layer NOT loaded: {_fe}", flush=True)

try:
    raise ImportError("Disabled for SEO mode")
    import iron_mind_compounder as COMPOUNDER
    COMPOUNDER.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(COMPOUNDER.COMPOUNDER_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(COMPOUNDER.COMPOUNDER_TOOL_SCHEMAS)
    print(f"[v6] Quality Compounder Engine loaded "
          f"({len(COMPOUNDER.COMPOUNDER_TOOL_IMPLS)} tools)", flush=True)
    # Stage 4 — register the Monday 07:00 PT weekly compounder rank cycle
    # with the existing scheduler. Idempotent — skips if already present.
    try:
        _existing = TASKS.list_tasks(enabled_only=False).get("tasks", [])
        _existing_names = {t.get("name") for t in _existing}
        for _task in getattr(COMPOUNDER, "SCHEDULER_TASKS", ()):
            if _task["name"] in _existing_names:
                print(f"[v6] compounder scheduler: {_task['name']!r} "
                      f"already registered, skipping", flush=True)
                continue
            try:
                TASKS.create_task(_task["name"], _task["prompt"],
                                   _task["trigger"])
                print(f"[v6] compounder scheduler: registered "
                      f"{_task['name']!r}", flush=True)
            except Exception as _tcre:
                print(f"[v6] compounder scheduler registration failed "
                      f"for {_task['name']!r}: {_tcre}", flush=True)
    except Exception as _tcr:
        print(f"[v6] compounder scheduler hookup failed: {_tcr}", flush=True)
except Exception as _ce:
    COMPOUNDER = None
    print(f"[v6] Quality Compounder Engine NOT loaded: {_ce}", flush=True)

# Step 26 -- Self-Evolution Engine
VT = None  # iron_mind_verdict_tracker not built — dead loader removed (surgery 2026-06-06)

# SEC EDGAR layer (insider activity, 13F whales, XBRL
# fallback, 8-K material events). Free data, no plan tier.
try:
    import iron_mind_sec as SEC
    SEC.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SEC.SEC_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(SEC.SEC_TOOL_SCHEMAS)
    print(f"[v6] SEC EDGAR layer loaded ({len(SEC.SEC_TOOL_IMPLS)} tools)",
          flush=True)
except Exception as _sece:
    SEC = None
    print(f"[v6] SEC EDGAR layer NOT loaded: {_sece}", flush=True)

# FRED macro snapshot. Free data, regime detection.
try:
    import iron_mind_fred as FRED
    FRED.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(FRED.FRED_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(FRED.FRED_TOOL_SCHEMAS)
    print(f"[v6] FRED macro layer loaded "
          f"({len(FRED.FRED_TOOL_IMPLS)} tools, "
          f"FRED={'wired' if FRED.FRED_API_KEY else 'NO KEY'})",
          flush=True)
except Exception as _frede:
    FRED = None
    print(f"[v6] FRED macro layer NOT loaded: {_frede}", flush=True)

# DCF + reverse-DCF valuation engine.
try:
    import iron_mind_valuation as VAL
    VAL.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(VAL.VALUATION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(VAL.VALUATION_TOOL_SCHEMAS)
    print(f"[v6] Valuation engine (DCF + reverse-DCF) loaded "
          f"({len(VAL.VALUATION_TOOL_IMPLS)} tools)", flush=True)
except Exception as _ve:
    VAL = None
    print(f"[v6] Valuation engine NOT loaded: {_ve}", flush=True)

# Deterministic projection engine (compounding / years-to-goal / realism).
# The brain mis-states compounding math in prose (2026-06-13); these are exact.
try:
    import iron_mind_projection as PROJ
    TOOLS.TOOL_IMPLS.update(PROJ.PROJECTION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(PROJ.PROJECTION_TOOL_SCHEMAS)
    print(f"[v6] Projection engine (deterministic compounding) loaded "
          f"({len(PROJ.PROJECTION_TOOL_IMPLS)} tools)", flush=True)
except Exception as _pe:
    PROJ = None
    print(f"[v6] Projection engine NOT loaded: {_pe}", flush=True)

# Reliable web layer via Anthropic WebSearch/WebFetch.
# Replaces the unreliable browser_navigate + Gemini grounded paths.
try:
    import iron_mind_web as WEB
    WEB.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(WEB.WEB_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(WEB.WEB_TOOL_SCHEMAS)
    print(f"[v6] Reliable web layer loaded "
          f"({len(WEB.WEB_TOOL_IMPLS)} tools, "
          f"backend=claude_code WebSearch/WebFetch)", flush=True)
except Exception as _we:
    WEB = None
    print(f"[v6] Reliable web layer NOT loaded: {_we}", flush=True)


# ════════════════════════════════════════════════════════════════
# DIP ALERT (lean daily scan)
# Replaced continuous 5-min polling with a single daily scan at 12:30 PM PT.
# No background thread — scheduler fires it once per day, one message, silence.
# ESTIMATE HAWK — removed per Ismael 2026-05-22 (noise, manual drafts trigger it)

# ════════════════════════════════════════════════════════════════
# CRM OPERATIONS INTELLIGENCE
# Pre-built queries: snapshot / AR aging / schedule / estimates / dealer scorecard.
# Replaces 5-6 ad-hoc supa_get calls with single tool invocations.
# Proactive signal wired into watcher pre-flight gate.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_crm_ops as CRM_OPS
    CRM_OPS.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(CRM_OPS.CRM_OPS_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(CRM_OPS.CRM_OPS_TOOL_SCHEMAS)
    print(f"[v6] CRM Ops Intelligence loaded ({len(CRM_OPS.CRM_OPS_TOOL_IMPLS)} tools — snapshot/ar/schedule/estimates/dealers)", flush=True)
except Exception as _crm_ops_err:
    CRM_OPS = None
    print(f"[v6] CRM Ops NOT loaded: {_crm_ops_err}", flush=True)
    if SENTINEL is not None:
        SENTINEL.record_boot_failure("iron_mind_crm_ops", str(_crm_ops_err))

# ════════════════════════════════════════════════════════════════
# THESIS LEDGER
# Append-only research memory keyed by ticker. ATE overnight
# research auto-appends summaries. Advisor mode injects recent
# notes when a held ticker is mentioned. Tools: thesis_note_append
# / thesis_notes_read available to all tiers.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_thesis_ledger as THESIS_LEDGER
    THESIS_LEDGER.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(THESIS_LEDGER.THESIS_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(THESIS_LEDGER.THESIS_TOOL_SCHEMAS)
    print(f"[v6] Thesis Ledger loaded ({len(THESIS_LEDGER.THESIS_TOOL_IMPLS)} tools — append/read, ledger=data/thesis_ledger.jsonl)", flush=True)
except Exception as _tl_err:
    THESIS_LEDGER = None
    print(f"[v6] Thesis Ledger NOT loaded: {_tl_err}", flush=True)

try:
    import iron_mind_dip_alert as DIP_ALERT_MOD
    DIP_ALERT_MOD.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        mr_module=_MR if '_MR' in globals() else None,
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    # Register the daily scan scheduler task
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        _dip_task = DIP_ALERT_MOD.SCHEDULER_TASK
        if _dip_task["name"] not in _existing_names:
            TASKS.create_task(
                name=_dip_task["name"],
                prompt=_dip_task["prompt"],
                trigger=_dip_task["trigger"],
            )
            print(f"[v6] dip alert scheduler: {_dip_task['name']!r} registered (12:30 PM PT daily)", flush=True)
        else:
            print(f"[v6] dip alert scheduler: {_dip_task['name']!r} already registered, skipping", flush=True)
    except Exception as _dt_err:
        print(f"[v6] dip alert task registration failed (non-fatal): {_dt_err}", flush=True)
    print("[v6] Dip Alert loaded (daily 12:30 PM PT scan, 7%+ trigger, no background polling)", flush=True)
except Exception as _dip_err:
    print(f"[v6] Dip Alert failed to load (non-fatal): {_dip_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# AUTO-QUOTE DRAIN — the walkthrough quoting tool's flow sequence.
# Every 15 min: drain pending Vector/BMG quote_requests into DRAFTED
# estimates (draft_only — NEVER sent) + owner ping. Draft-gated,
# atomic-claimed, idempotent, Vector+BMG only.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_auto_quote as AUTO_QUOTE
    TOOLS.TOOL_IMPLS.update(AUTO_QUOTE.AUTO_QUOTE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(AUTO_QUOTE.AUTO_QUOTE_TOOL_SCHEMAS)
    try:
        # Quotes are an OPERATIONS concern — the drain must NOT run as an LLM task-turn on THIS (wealth /
        # Iron Mind) agent, because that leaks its reasoning into the Iron Mind bot chat (Alex 2026-07-04).
        # CANCEL any previously-registered auto_quote_drain task, then run the drain as a SILENT code
        # daemon. Only the DRAFTED owner-ping surfaces, and that already routes to @Becerra_Bot (Ops).
        for _t in TASKS.list_tasks(enabled_only=False).get("tasks", []):
            if _t.get("name") == AUTO_QUOTE.SCHEDULER_TASK["name"]:
                TASKS.cancel_task(_t["id"])
                print(f"[v6] auto-quote: cancelled the LLM task {_t['id']} (quotes are Ops, not the Iron Mind bot)", flush=True)
        _d = AUTO_QUOTE.start_drain_daemon(interval_min=15)
        print(f"[v6] auto-quote drain: SILENT code daemon started ({_d}) — no wealth-bot narration; drafts ping Ops only", flush=True)
    except Exception as _aq_terr:
        print(f"[v6] auto-quote daemon start failed (non-fatal): {_aq_terr}", flush=True)
    print("[v6] Auto-Quote drain loaded (every 15 min, SILENT; Vector+BMG walkthroughs -> DRAFTED estimates, draft-only)", flush=True)
except Exception as _aq_err:
    print(f"[v6] Auto-Quote failed to load (non-fatal): {_aq_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# OPS REVERSIBLE DELETE (recycle bin) — full CRM delete parity, but
# snapshot-first so any delete is undoable; money/relational rows
# steer to void/cancel unless forced. supa_delete stays out of the
# lane; every delete goes through the reversible wrapper.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_ops_recycle as OPS_RECYCLE
    TOOLS.TOOL_IMPLS.update(OPS_RECYCLE.OPS_RECYCLE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(OPS_RECYCLE.OPS_RECYCLE_TOOL_SCHEMAS)
    print(f"[v6] Ops recycle-bin delete loaded ({len(OPS_RECYCLE.OPS_RECYCLE_TOOL_IMPLS)} tools — reversible delete + restore + list)", flush=True)
except Exception as _rc_err:
    print(f"[v6] Ops recycle-bin failed to load (non-fatal): {_rc_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# UNIVERSE SCREENER
# Weekly scan of watchlist + S&P 500 leadership through 8-dimension
# compounder score. Surfaces top buys not currently in portfolio.
# Fires Sunday 7pm PT via existing SCHEDULER_TASK in screener module.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_screener as SCREENER
    SCREENER.configure(log_fn=log)
    # Register the weekly screen scheduler task if not already present
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        _screen_task = SCREENER.SCHEDULER_TASK
        if _screen_task["name"] not in _existing_names:
            TASKS.create_task(
                name=_screen_task["name"],
                prompt=_screen_task["prompt"],
                trigger=_screen_task.get("schedule", {"type": "weekly", "day": "sunday", "at": "19:00"}),
            )
            print(f"[v6] screener scheduler: {_screen_task['name']!r} registered", flush=True)
        else:
            print(f"[v6] screener scheduler: {_screen_task['name']!r} already registered, skipping", flush=True)
    except Exception as _st_err:
        print(f"[v6] screener task registration failed (non-fatal): {_st_err}", flush=True)
    print("[v6] Universe Screener loaded (watchlist + SP500, weekly Sunday 19:00 PT)", flush=True)
except Exception as _scr_err:
    print(f"[v6] Universe Screener failed to load (non-fatal): {_scr_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# AGI Feature 1 — AUTONOMOUS GOAL EXECUTOR
# Given a high-level goal, decomposes into steps and executes each
# via the full agent_chat() loop. Survives restarts via goals_active.json.
# ════════════════════════════════════════════════════════════════
GOALS = None  # iron_mind_goals not built — dead loader removed (surgery 2026-06-06)

# ════════════════════════════════════════════════════════════════
# AGI Feature 3 — PERSISTENT WORLD MODEL
# Living map of dealers, jobs, contacts, opportunities. Refreshed
# daily from Supabase. Boot-injected into agent context.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_world_model as WORLD
    _supa_fn = TOOLS.TOOL_IMPLS.get("supa_get")
    WORLD.configure(log_fn=log, supa_fn=_supa_fn)
    # [T30] Always refresh world model at boot -- ensures fresh CRM data after every restart
    import threading as _thr30
    def _refresh_wm30():
        try:
            _r30 = WORLD.refresh_world_model()
            _counts30 = _r30.get("counts", _r30.get("summary", "refreshed"))
            log(f"[T30] World model boot-refresh: {_counts30}")
        except Exception as _e30:
            log(f"[T30] World model boot-refresh non-fatal: {_e30}")
    _thr30.Thread(target=_refresh_wm30, daemon=True, name="wm_boot_refresh").start()
    log("[T30] World model boot-refresh started in background")
    TOOLS.TOOL_IMPLS.update(WORLD.WORLD_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(WORLD.WORLD_TOOL_SCHEMAS)
    print(f"[v6] World Model loaded ({len(WORLD.WORLD_TOOL_IMPLS)} tools — dealers/jobs/AR/opportunities)", flush=True)
except Exception as _world_err:
    WORLD = None
    print(f"[v6] World Model NOT loaded: {_world_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# AGI Feature 4 — TRUE INITIATIVE ENGINE
# Scans world model every 4h for high-value signals, queues
# proposed actions for approval, executes on confirm.
# ════════════════════════════════════════════════════════════════
INITIATIVE = None  # iron_mind_initiative not built — dead loader removed (surgery 2026-06-06)

# ════════════════════════════════════════════════════════════════
# COMPOUNDER UNIVERSE SCANNER
# 8-dimension weekly scan of full universe (watchlist + S&P 500).
# Filters out portfolio holdings, surfaces top 5 buys. Sunday 7:00 AM PT.
# ════════════════════════════════════════════════════════════════
try:
    raise ImportError("Disabled for SEO mode")
    import iron_mind_universe_scanner as UNIVERSE_SCANNER
    UNIVERSE_SCANNER.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        mr_module=_MR if '_MR' in globals() else None,
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        _us_task = UNIVERSE_SCANNER.SCHEDULER_TASK
        if _us_task["name"] not in _existing_names:
            TASKS.create_task(
                name=_us_task["name"],
                prompt=_us_task["prompt"],
                trigger=_us_task["trigger"],
            )
            print(f"[v6] universe scanner: {_us_task['name']!r} registered (Sunday 7:00 AM PT)", flush=True)
        else:
            print(f"[v6] universe scanner: {_us_task['name']!r} already registered, skipping", flush=True)
    except Exception as _us_err:
        print(f"[v6] universe scanner task registration failed (non-fatal): {_us_err}", flush=True)
    print("[v6] Compounder Universe Scanner loaded (8-dim score, portfolio filter, Sunday 7 AM PT)", flush=True)
except Exception as _uscan_err:
    print(f"[v6] Compounder Universe Scanner failed to load (non-fatal): {_uscan_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# EDGE DISCOVERY ENGINE (Law 17)
# The cowboy-account alpha source. Runs the WIDE, expensive hunt
# OFF the hot path (daily 4:30 AM PT): opportunistic insider clusters
# across a quality small/mid-cap universe (<=$10B) + 13F whale
# consensus adds -> ranked candidate cache the live edge-scan reads
# instantly. Pings Telegram only on a strong setup (edge_score>=50).
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_edge_engine as EDGE_ENGINE
    EDGE_ENGINE.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        sec_module=SEC if 'SEC' in globals() else None,
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        _ee_task = EDGE_ENGINE.SCHEDULER_TASK
        if _ee_task["name"] not in _existing_names:
            TASKS.create_task(
                name=_ee_task["name"],
                prompt=_ee_task["prompt"],
                trigger=_ee_task["trigger"],
            )
            print(f"[v6] edge engine: {_ee_task['name']!r} registered (daily 4:30 AM PT)", flush=True)
        else:
            print(f"[v6] edge engine: {_ee_task['name']!r} already registered, skipping", flush=True)
    except Exception as _ee_terr:
        print(f"[v6] edge engine task registration failed (non-fatal): {_ee_terr}", flush=True)
    print("[v6] Edge Discovery Engine loaded (wide insider-cluster + 13F consensus hunt, daily 4:30 AM PT)", flush=True)
except Exception as _edge_err:
    print(f"[v6] Edge Discovery Engine failed to load (non-fatal): {_edge_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# GRADE TRACKER — the learning loop
# Snapshots grade+price weekly, scores forward returns daily, and
# calibrates whether the compounder's letter actually predicts
# returns (A−C spread). Tells the brain how much to trust the grade.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_grade_tracker as GRADE_TRACKER
    GRADE_TRACKER.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(GRADE_TRACKER.GRADE_TRACKER_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(GRADE_TRACKER.GRADE_TRACKER_TOOL_SCHEMAS)
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        for _gt_task in GRADE_TRACKER.SCHEDULER_TASKS:
            if _gt_task["name"] not in _existing_names:
                TASKS.create_task(name=_gt_task["name"], prompt=_gt_task["prompt"],
                                  trigger=_gt_task["trigger"])
                print(f"[v6] grade tracker: {_gt_task['name']!r} registered", flush=True)
            else:
                print(f"[v6] grade tracker: {_gt_task['name']!r} already registered, skipping", flush=True)
    except Exception as _gt_terr:
        print(f"[v6] grade tracker task registration failed (non-fatal): {_gt_terr}", flush=True)
    print("[v6] Grade Tracker loaded (learning loop: weekly snapshot + daily outcome scoring + calibration)", flush=True)
except Exception as _gt_err:
    print(f"[v6] Grade Tracker failed to load (non-fatal): {_gt_err}", flush=True)

# Monthly edge-proof backtest -- registered as a DETERMINISTIC direct-fn task
# (iron_mind_tasks._DIRECT_TASK_FNS), so it runs in code, never the brain.
try:
    import iron_mind_backtest as BACKTEST
    _existing_names = {t.get("name") for t in
                       TASKS.list_tasks(enabled_only=False).get("tasks", [])}
    for _bt_task in getattr(BACKTEST, "SCHEDULER_TASKS", ()):
        if _bt_task["name"] not in _existing_names:
            TASKS.create_task(name=_bt_task["name"], prompt=_bt_task["prompt"],
                              trigger=_bt_task["trigger"])
            print(f"[v6] backtest: {_bt_task['name']!r} registered", flush=True)
        else:
            print(f"[v6] backtest: {_bt_task['name']!r} already registered, skipping", flush=True)
    print("[v6] Edge Backtest loaded (monthly point-in-time edge proof; deterministic direct-fn)", flush=True)
except Exception as _bt_err:
    print(f"[v6] Edge Backtest failed to load (non-fatal): {_bt_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# COUNCIL OUTCOMES — close the two-engine debate loop (mark duo verdicts to SPY)
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_council_outcomes as COUNCIL
    COUNCIL.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(COUNCIL.COUNCIL_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(COUNCIL.COUNCIL_TOOL_SCHEMAS)
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        for _co_task in COUNCIL.SCHEDULER_TASKS:
            if _co_task["name"] not in _existing_names:
                TASKS.create_task(name=_co_task["name"], prompt=_co_task["prompt"],
                                  trigger=_co_task["trigger"])
                print(f"[v6] council outcomes: {_co_task['name']!r} registered", flush=True)
            else:
                print(f"[v6] council outcomes: {_co_task['name']!r} already registered, skipping", flush=True)
    except Exception as _co_terr:
        print(f"[v6] council outcomes task registration failed (non-fatal): {_co_terr}", flush=True)
    print("[v6] Council Outcomes loaded (closes the debate loop: duo verdicts marked to alpha vs SPY)", flush=True)
except Exception as _co_err:
    print(f"[v6] Council Outcomes failed to load (non-fatal): {_co_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# EXECUTION TICKET — verdict -> zero-friction MANUAL order spec (real accounts walled)
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_execution_ticket as TICKET
    TICKET.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(TICKET.TICKET_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(TICKET.TICKET_TOOL_SCHEMAS)
    print("[v6] Execution Ticket loaded (verdict -> manual order spec; prices+routes, never places)", flush=True)
except Exception as _et_err:
    print(f"[v6] Execution Ticket failed to load (non-fatal): {_et_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# MACRO/CREDIT REGIME GATE — "Bunker Mode"
# Reads HY credit spreads (level + blowout velocity), VIX, the yield
# curve and the risk-free rate -> regime + deploy posture. Wires the
# playbook's "macro is a risk throttle" doctrine into the add engine
# so blind dip-buying becomes regime-aware. Read-only tool.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_regime as REGIME
    REGIME.configure(
        fred_module=FRED if 'FRED' in globals() else None,
        finance_module=FIN if 'FIN' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(REGIME.REGIME_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(REGIME.REGIME_TOOL_SCHEMAS)
    print("[v6] Macro/Credit Regime Gate loaded (Bunker Mode — credit-spread risk throttle)", flush=True)
except Exception as _rg_err:
    REGIME = None
    print(f"[v6] Regime Gate failed to load (non-fatal): {_rg_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# ADD-ON-QUALITY ENGINE — the buy side of the compounding cycle
# Finds held/watchlist names ON SALE (down off their 50-day high)
# that STILL grade high with an intact thesis -- quality on sale,
# not falling knives. Daily 7 AM PT; pings only on a strong add.
# Regime-gated (Bunker Mode): raises the bar / goes quiet in stress.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_add_engine as ADD_ENGINE
    ADD_ENGINE.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        thesis_module=THESIS if 'THESIS' in globals() else None,
        regime_module=REGIME if 'REGIME' in globals() else None,
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(ADD_ENGINE.ADD_ENGINE_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(ADD_ENGINE.ADD_ENGINE_TOOL_SCHEMAS)
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        _ae_task = ADD_ENGINE.SCHEDULER_TASK
        if _ae_task["name"] not in _existing_names:
            TASKS.create_task(name=_ae_task["name"], prompt=_ae_task["prompt"],
                              trigger=_ae_task["trigger"])
            print(f"[v6] add engine: {_ae_task['name']!r} registered (daily 7:00 AM PT)", flush=True)
        else:
            print(f"[v6] add engine: {_ae_task['name']!r} already registered, skipping", flush=True)
    except Exception as _ae_terr:
        print(f"[v6] add engine task registration failed (non-fatal): {_ae_terr}", flush=True)
    print("[v6] Add-on-Quality Engine loaded (buy-the-dip-on-quality, daily 7:00 AM PT)", flush=True)
except Exception as _ae_err:
    print(f"[v6] Add-on-Quality Engine failed to load (non-fatal): {_ae_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# CONCENTRATION X-RAY — see the real bet
# Buckets the household (all 3 accounts) into correlated theme
# clusters so a concentrated pig sees when 8 tickers are one bet
# (AI-complex %, HHI, effective number of bets). Read-only tool.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_concentration as CONCENTRATION
    CONCENTRATION.configure(
        wealth_module=WEALTH if 'WEALTH' in globals() else None,
        finance_module=FIN if 'FIN' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(CONCENTRATION.CONCENTRATION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(CONCENTRATION.CONCENTRATION_TOOL_SCHEMAS)
    print("[v6] Concentration X-ray loaded (correlated-cluster exposure across all 3 accounts)", flush=True)
except Exception as _cx_err:
    print(f"[v6] Concentration X-ray failed to load (non-fatal): {_cx_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# POSITION SIZER — advisory "how much" (the Druckenmiller core)
# Synthesizes grade x calibration x concentration x current weight
# into a suggested target range. Advisory context, not a gate; the
# 60% ceiling stays the trader's code-lock. Read-only tool.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_position_sizer as POSITION_SIZER
    POSITION_SIZER.configure(
        wealth_module=WEALTH if 'WEALTH' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        grade_tracker_module=GRADE_TRACKER if 'GRADE_TRACKER' in globals() else None,
        concentration_module=CONCENTRATION if 'CONCENTRATION' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(POSITION_SIZER.SIZER_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(POSITION_SIZER.SIZER_TOOL_SCHEMAS)
    print("[v6] Position Sizer loaded (advisory grade×calibration×concentration sizing)", flush=True)
except Exception as _ps_err:
    print(f"[v6] Position Sizer failed to load (non-fatal): {_ps_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# PORTFOLIO CONSTRUCTION — the reconciled optimal TARGET book (2026-07-01)
# Composes two-track grade × concentration × current weights into a target
# allocation + per-name action + the marginal-dollar target. Never force-sells
# an intact winner (Law 4/12); cluster cap steers new dollars. Advisory.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_portfolio_construction as PORTFOLIO
    PORTFOLIO.configure(
        wealth_module=WEALTH if 'WEALTH' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        concentration_module=CONCENTRATION if 'CONCENTRATION' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(PORTFOLIO.PORTFOLIO_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(PORTFOLIO.PORTFOLIO_TOOL_SCHEMAS)
    print("[v6] Portfolio Construction loaded (optimal target book + marginal-dollar, doctrine-obeying)", flush=True)
except Exception as _pc_err:
    print(f"[v6] Portfolio Construction failed to load (non-fatal): {_pc_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# PORTFOLIO STRESS — "what breaks the book" (2026-07-01). Quantifies the
# concentration the x-ray only flags: per-scenario drawdown (AI capex pause,
# Taiwan shock, memory rollover, rate spike, risk-off, mega-cap unwind),
# cluster shocks dampened by quality. Advisory estimates; drawdown != loss.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_stress as STRESS
    STRESS.configure(
        wealth_module=WEALTH if 'WEALTH' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        concentration_module=CONCENTRATION if 'CONCENTRATION' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(STRESS.STRESS_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(STRESS.STRESS_TOOL_SCHEMAS)
    print("[v6] Portfolio Stress loaded (tail-scenario drawdown on the concentration)", flush=True)
except Exception as _st_err:
    print(f"[v6] Portfolio Stress failed to load (non-fatal): {_st_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# TAX-AWARE ROTATION — after-tax compounding on the real book
# Maps the tax cost of raising cash: Roth lots (free to rotate),
# harvestable taxable losers, and taxable winners that are costly
# to trim. Advisory, read-only; Agentic sandbox excluded.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_tax_rotation as TAX_ROTATION
    TAX_ROTATION.configure(
        wealth_module=WEALTH if 'WEALTH' in globals() else None,
        thesis_module=THESIS if 'THESIS' in globals() else None,
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(TAX_ROTATION.TAX_ROTATION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(TAX_ROTATION.TAX_ROTATION_TOOL_SCHEMAS)
    print("[v6] Tax-aware Rotation loaded (Roth-first / harvest / tax-locked map)", flush=True)
except Exception as _tx_err:
    print(f"[v6] Tax-aware Rotation failed to load (non-fatal): {_tx_err}", flush=True)

# (Tail-risk put-hedge evaluator removed 2026-06-19 at Alex's direction: he is a pure
# compounder who rides volatility and never hedges. No puts, no vol overlay, no dormant
# code. Do not re-introduce — see iron_mind_playbook.md "OPERATOR STANCE — NO HEDGING".)

# ════════════════════════════════════════════════════════════════
# ATTRIBUTION — signal P&L scorecard (the fund that knows itself)
# Every live module's recommendation is tagged + marked to realized
# forward P&L (alpha vs SPY), attributed by source. Answers which
# engines print and which bleed. Daily P&L scoring. Read-only.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_attribution as ATTRIBUTION
    ATTRIBUTION.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(ATTRIBUTION.ATTRIBUTION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(ATTRIBUTION.ATTRIBUTION_TOOL_SCHEMAS)
    try:
        _existing_names = {t.get("name")
                           for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        _at_task = ATTRIBUTION.SCHEDULER_TASK
        if _at_task["name"] not in _existing_names:
            TASKS.create_task(name=_at_task["name"], prompt=_at_task["prompt"],
                              trigger=_at_task["trigger"])
            print(f"[v6] attribution: {_at_task['name']!r} registered (daily 9:15 PM PT)", flush=True)
        else:
            print(f"[v6] attribution: {_at_task['name']!r} already registered, skipping", flush=True)
    except Exception as _at_terr:
        print(f"[v6] attribution task registration failed (non-fatal): {_at_terr}", flush=True)
    print("[v6] Attribution engine loaded (signal scorecard + unified decision logs)", flush=True)
except Exception as _at_err:
    ATTRIBUTION = None
    print(f"[v6] Attribution engine failed to load (non-fatal): {_at_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# VERIFY-THE-VERIFIER — scoring-lane health watchdog
# Daily check that every deterministic scoring lane (calibration,
# attribution, grade-outcomes, council) is actually grading due work
# and the learning-loop heartbeat is alive. The 6/27 calibration-dark
# failure class, watched. Pings Alex ONLY on a real dark lane. Tool +
# daily direct task (code, never the brain).
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_verifier_health as VERIFIER_HEALTH
    VERIFIER_HEALTH.configure(log_fn=log, tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw))
    TOOLS.TOOL_IMPLS.update(VERIFIER_HEALTH.VERIFIER_HEALTH_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(VERIFIER_HEALTH.VERIFIER_HEALTH_TOOL_SCHEMAS)
    try:
        _existing_names = {t.get("name")
                           for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        _vh_task = VERIFIER_HEALTH.SCHEDULER_TASK
        if _vh_task["name"] not in _existing_names:
            TASKS.create_task(name=_vh_task["name"], prompt=_vh_task["prompt"],
                              trigger=_vh_task["trigger"])
            print(f"[v6] verifier-health: {_vh_task['name']!r} registered (daily 10:30 PM PT)", flush=True)
        else:
            print(f"[v6] verifier-health: {_vh_task['name']!r} already registered, skipping", flush=True)
    except Exception as _vh_terr:
        print(f"[v6] verifier-health task registration failed (non-fatal): {_vh_terr}", flush=True)
    print("[v6] Verify-the-verifier loaded (scoring-lane dark-detection)", flush=True)
except Exception as _vh_err:
    VERIFIER_HEALTH = None
    print(f"[v6] Verify-the-verifier failed to load (non-fatal): {_vh_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# STATE BACKUP — nightly critical-state snapshot -> private repo
# The irreplaceable STATE (calibration record, theses, ledgers,
# learning) lives on one disk; this survives hardware death by
# committing a single rotating tarball to iron-mind-private with
# [skip ci]. Secrets hard-refused; unchanged content = no commit.
# Direct code task at 02:40 PT (after the 02:00 GC) — no LLM, no
# MCP allowlist dependency.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_state_backup as STATE_BACKUP
    STATE_BACKUP.configure(log_fn=log)
    try:
        TASKS.register_direct_task("state_backup_nightly",
                                   "iron_mind_state_backup", "run_state_backup")
    except Exception as _sb_derr:
        print(f"[v6] state-backup direct-task registration failed (non-fatal): {_sb_derr}", flush=True)
    try:
        _existing_names = {t.get("name")
                           for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        _sb_task = STATE_BACKUP.SCHEDULER_TASK
        if _sb_task["name"] not in _existing_names:
            TASKS.create_task(name=_sb_task["name"], prompt=_sb_task["prompt"],
                              trigger=_sb_task["trigger"])
            print(f"[v6] state-backup: {_sb_task['name']!r} registered (nightly 02:40 AM PT)", flush=True)
        else:
            print(f"[v6] state-backup: {_sb_task['name']!r} already registered, skipping", flush=True)
    except Exception as _sb_terr:
        print(f"[v6] state-backup task registration failed (non-fatal): {_sb_terr}", flush=True)
    print("[v6] State backup loaded (nightly snapshot -> private repo, [skip ci])", flush=True)
except Exception as _sb_err:
    STATE_BACKUP = None
    print(f"[v6] State backup failed to load (non-fatal): {_sb_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# SLEEP-TIME MEMORY CONSOLIDATION (2026-07-01, deep-research gap #1)
# Nightly System-2 pass: distills the day's episodes into durable facts in the
# bi-temporal memory graph (append-only, supersedes-linked, capped). The one
# verified frontier capability the stack lacked — retrieval-only memory degrades
# with horizon; consolidation is the fix (DCPM/Letta/AgeMem class). Direct code
# task at 01:30 PT (before the 02:00 GC); on-demand tool for both bots.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_consolidation as CONSOLIDATION
    CONSOLIDATION.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(CONSOLIDATION.CONSOLIDATION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(CONSOLIDATION.CONSOLIDATION_TOOL_SCHEMAS)
    try:
        _existing_names = {t.get("name")
                           for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])}
        _cn_task = CONSOLIDATION.SCHEDULER_TASK
        if _cn_task["name"] not in _existing_names:
            TASKS.create_task(name=_cn_task["name"], prompt=_cn_task["prompt"],
                              trigger=_cn_task["trigger"])
            print(f"[v6] consolidation: {_cn_task['name']!r} registered (nightly 01:30 PT)", flush=True)
        else:
            print(f"[v6] consolidation: {_cn_task['name']!r} already registered, skipping", flush=True)
    except Exception as _cn_terr:
        print(f"[v6] consolidation task registration failed (non-fatal): {_cn_terr}", flush=True)
    try:
        TASKS.register_direct_task("memory_consolidation_nightly",
                                   "iron_mind_consolidation", "run_memory_consolidation")
    except Exception as _cn_derr:
        print(f"[v6] consolidation direct-task registration failed (non-fatal): {_cn_derr}", flush=True)
    print("[v6] Sleep-time Memory Consolidation loaded (nightly episodes->graph distill)", flush=True)
except Exception as _cn_err:
    print(f"[v6] Consolidation failed to load (non-fatal): {_cn_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# CAPEX/R&D BLOODHOUND — leading indicator of a bleeding moat
# Tracks capex intensity + ROIC trajectory + cash-return-per-capex to
# catch capital efficiency deteriorating BEFORE the trailing grade
# rolls over. Wired into the thesis monitor as an early-warning. Tool.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_bloodhound as BLOODHOUND
    BLOODHOUND.configure(
        sec_module=SEC if 'SEC' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(BLOODHOUND.CAPEX_BLOODHOUND_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(BLOODHOUND.CAPEX_BLOODHOUND_TOOL_SCHEMAS)
    print("[v6] Capex/R&D Bloodhound loaded (leading moat-bleed indicator)", flush=True)
except Exception as _bh_err:
    BLOODHOUND = None
    print(f"[v6] Bloodhound failed to load (non-fatal): {_bh_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# FORWARD DISRUPTION / THESIS-FRAGILITY (2026-07-01)
# The forward-STRUCTURAL layer: what could BREAK the thesis in ~5 years and the
# observable metric that confirms it. OBSERVED signals (margin/growth/durability +
# Bloodhound bleed) set the fragility level; curated structural vectors (labeled
# opinion + watch-metric) add context. Composes compounder + bloodhound +
# concentration. Advisory. Tool: disruption_scan.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_disruption as DISRUPTION
    DISRUPTION.configure(
        compounder_module=COMPOUNDER if 'COMPOUNDER' in globals() else None,
        bloodhound_module=BLOODHOUND if 'BLOODHOUND' in globals() else None,
        concentration_module=CONCENTRATION if 'CONCENTRATION' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(DISRUPTION.DISRUPTION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(DISRUPTION.DISRUPTION_TOOL_SCHEMAS)
    print("[v6] Forward Disruption loaded (thesis-fragility: observed signals + structural watch-vectors)", flush=True)
except Exception as _dz_err:
    print(f"[v6] Forward Disruption failed to load (non-fatal): {_dz_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# THE BOARD — unified compounding briefing
# One call composes regime + thesis + edge + adds + concentration +
# tax + calibration + scorecard into one board. Read-only.
# ════════════════════════════════════════════════════════════════
try:
    import iron_mind_briefing as BRIEFING
    BRIEFING.configure(
        thesis_module=THESIS if 'THESIS' in globals() else None,
        edge_module=EDGE_ENGINE if 'EDGE_ENGINE' in globals() else None,
        add_module=ADD_ENGINE if 'ADD_ENGINE' in globals() else None,
        concentration_module=CONCENTRATION if 'CONCENTRATION' in globals() else None,
        tax_module=TAX_ROTATION if 'TAX_ROTATION' in globals() else None,
        grade_tracker_module=GRADE_TRACKER if 'GRADE_TRACKER' in globals() else None,
        regime_module=REGIME if 'REGIME' in globals() else None,
        attribution_module=ATTRIBUTION if 'ATTRIBUTION' in globals() else None,
        log_fn=log,
    )
    TOOLS.TOOL_IMPLS.update(BRIEFING.BRIEFING_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(BRIEFING.BRIEFING_TOOL_SCHEMAS)
    print("[v6] The Board loaded (unified morning briefing composer)", flush=True)
except Exception as _br_err:
    print(f"[v6] The Board failed to load (non-fatal): {_br_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# PRICE MONITOR
# Proactive market-hours watcher. 30-min scan of all portfolio
# positions during NYSE hours (9:30am-4pm ET). Fires Telegram
# alert when any position moves >= 2% on the day. BTC via
# CoinGecko. Consolidated single message per scan cycle.
# ════════════════════════════════════════════════════════════════
try:
    raise ImportError("Disabled for SEO mode")
    import iron_mind_price_monitor as PRICE_MONITOR
    PRICE_MONITOR.configure(
        finance_module=FIN if 'FIN' in globals() else None,
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    PRICE_MONITOR.boot()
    # Register the 1 PM PT midday fallback scheduler task
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        _pm_task = PRICE_MONITOR.SCHEDULER_TASK
        if _pm_task["name"] not in _existing_names:
            TASKS.create_task(
                name=_pm_task["name"],
                prompt=_pm_task["prompt"],
                trigger=_pm_task["trigger"],
            )
            print(f"[v6] price monitor scheduler: {_pm_task['name']!r} registered (1 PM PT daily)", flush=True)
        else:
            print(f"[v6] price monitor scheduler: {_pm_task['name']!r} already registered", flush=True)
    except Exception as _pm_task_err:
        print(f"[v6] price monitor task registration failed (non-fatal): {_pm_task_err}", flush=True)
    print("[v6] Price Monitor loaded (30-min poll, >2% alert, market hours only)", flush=True)
except Exception as _pm_err:
    PRICE_MONITOR = None
    print(f"[v6] Price Monitor failed to load (non-fatal): {_pm_err}", flush=True)

# ════════════════════════════════════════════════════════════════
# EARNINGS PLAYBOOK (Build 3)
# Three-stage compounder earnings discipline system.
# Stage 1: Pre-earnings brief @ 6:00 PM PT (night before)
# Stage 2+3: Post-earnings thesis signal + loading alert @ 4:30 PM PT
# ════════════════════════════════════════════════════════════════
try:
    raise ImportError("Disabled for SEO mode")
    import iron_mind_earnings_playbook as EARNINGS_PLAYBOOK
    EARNINGS_PLAYBOOK.configure(
        finance_module=FIN    if 'FIN'    in globals() else None,
        mr_module=_MR         if '_MR'    in globals() else None,
        thesis_module=None,   # wired below after THESIS is loaded
        tg_fn=lambda *_a, **_kw: tg_send(*_a, **_kw),
        log_fn=log,
    )
    try:
        _existing_names = {
            t.get("name")
            for t in TASKS.list_tasks(enabled_only=False).get("tasks", [])
        }
        for _ep_task in (
            EARNINGS_PLAYBOOK.PRE_EARNINGS_TASK,
            EARNINGS_PLAYBOOK.POST_EARNINGS_TASK,
        ):
            if _ep_task["name"] not in _existing_names:
                TASKS.create_task(
                    name=_ep_task["name"],
                    prompt=_ep_task["prompt"],
                    trigger=_ep_task["trigger"],
                )
                print(f"[v6] earnings playbook: {_ep_task['name']!r} registered", flush=True)
            else:
                print(f"[v6] earnings playbook: {_ep_task['name']!r} already registered, skipping", flush=True)
    except Exception as _ep_reg_err:
        print(f"[v6] earnings playbook task registration failed (non-fatal): {_ep_reg_err}", flush=True)
    # Expose entry points as callable tools so Gemini can fire them on demand
    TOOLS.TOOL_IMPLS["run_pre_earnings_scan"]   = lambda **_: EARNINGS_PLAYBOOK.run_pre_earnings_scan()
    TOOLS.TOOL_IMPLS["run_post_earnings_signal"] = lambda **_: EARNINGS_PLAYBOOK.run_post_earnings_signal()
    TOOLS.TOOL_SCHEMAS.append({
        "name": "run_pre_earnings_scan",
        "description": (
            "Scan portfolio for tickers reporting earnings tomorrow. "
            "For each: queues a thesis-aware pre-earnings research brief. "
            "Fires automatically at 6PM PT but can be called manually."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    })
    TOOLS.TOOL_SCHEMAS.append({
        "name": "run_post_earnings_signal",
        "description": (
            "Evaluate thesis health for any portfolio ticker that reported earnings today. "
            "Emits THESIS_INTACT / THESIS_STRESSED / THESIS_BROKEN signal for each. "
            "Flags LOADING_OPPORTUNITY if thesis intact and stock down ≥ 5%. "
            "Fires automatically at 4:30PM PT but can be called manually."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    })
    print("[v6] Earnings Playbook loaded (pre-brief 6PM + post-signal 4:30PM PT)", flush=True)
except Exception as _ep_err:
    EARNINGS_PLAYBOOK = None
    print(f"[v6] Earnings Playbook failed to load (non-fatal): {_ep_err}", flush=True)

# Stage 7 — Thesis tracker + IPS enforcement. Turns
# Iron Mind from compounder analyst into compounder discipline enforcer.
try:
    import iron_mind_thesis as THESIS
    THESIS.configure(log_fn=log,
                       tg_send_fn=lambda t, **k: tg_send(
                           t, tag=k.get("tag", "advisor_memo")))
    TOOLS.TOOL_IMPLS.update(THESIS.THESIS_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(THESIS.THESIS_TOOL_SCHEMAS)
    # Wire thesis module into earnings playbook now that THESIS is loaded
    if 'EARNINGS_PLAYBOOK' in globals() and EARNINGS_PLAYBOOK is not None:
        try:
            EARNINGS_PLAYBOOK.configure(thesis_module=THESIS)
            log("[EARNINGS] thesis module wired OK")
        except Exception as _ep_th_err:
            log(f"[EARNINGS] thesis wire failed (non-fatal): {_ep_th_err}")
    print(f"[v6] Thesis tracker + IPS gates loaded "
          f"({len(THESIS.THESIS_TOOL_IMPLS)} tools)", flush=True)
    # Sunday 09:00 PT weekly thesis review. Idempotent.
    try:
        _existing = TASKS.list_tasks(enabled_only=False).get("tasks", [])
        _existing_names = {t.get("name") for t in _existing}
        for _task in getattr(THESIS, "SCHEDULER_TASKS", ()):
            if _task["name"] in _existing_names:
                print(f"[v6] thesis scheduler: {_task['name']!r} "
                      f"already registered, skipping", flush=True)
                continue
            try:
                TASKS.create_task(_task["name"], _task["prompt"],
                                   _task["trigger"])
                print(f"[v6] thesis scheduler: registered "
                      f"{_task['name']!r}", flush=True)
            except Exception as _ttre:
                print(f"[v6] thesis scheduler registration failed "
                      f"for {_task['name']!r}: {_ttre}", flush=True)
    except Exception as _ttr:
        print(f"[v6] thesis scheduler hookup failed: {_ttr}", flush=True)
except Exception as _the:
    THESIS = None
    print(f"[v6] Thesis tracker NOT loaded: {_the}", flush=True)

# One-time schedule heal: tasks persisted before the hour_pt/day_of_week alias fix
# (2026-06-18) carry a next_run computed with the old default-09:00 logic. Recompute
# them now from the alias-aware trigger so the universe scanner, screener, dip-alert
# and earnings briefs fire at their INTENDED times instead of one more misfire.
try:
    _rs = TASKS.resync_schedules()
    if _rs.get("resynced"):
        print(f"[v6] schedule resync: corrected {_rs['resynced']} task fire-time(s): "
              + ", ".join(f"{c['name']}→{c['next_run'][:16]}" for c in _rs['changed']), flush=True)
    else:
        print("[v6] schedule resync: all task fire-times already correct", flush=True)
except Exception as _rserr:
    print(f"[v6] schedule resync failed (non-fatal): {_rserr}", flush=True)

# Iron Mind Synthesis Engine (iron_mind_dossier) was removed in
# a7c02b6 — live Flash+Opus do synthesis now. DOSSIER is left unset so
# the /dossier slash command and agent path fall back to the legacy
# compounder_dossier (both already guard on `'DOSSIER' in globals()`).

# (dossier agent-tool registration removed with the synthesis engine —
# the legacy compounder_dossier tool stays registered as the only path.)

# V2 import — behavioral pattern detector (BOT_FABRICATION / BOT_TIME_HALLUCINATION).
# Pure-text scanner — no tools, no schemas. Wired into iron_mind_agents.critic_audit
# as a deterministic pre-check; importing here ensures the module is loaded once
# at boot so the critic doesn't pay an import cost on its hot path.
# SURGERY 2026-05-15: Behavioral pattern detector removed — no log output, not compounding
BEHAVIORAL = None

# V1 import — pre_mortem specialist (Bezos/Munger inversion gate before
# high-stakes decisions). Wired into iron_mind_perms.gate so risk_tier=high
# tools with money_at_stake_usd >= 5000 OR irreversible=True auto-invoke
# the pre-mortem before the action runs.
try:
    import iron_mind_pre_mortem as PREMORTEM
    PREMORTEM.configure(call_pro_fn=call_pro_simple,
                        call_lite_fn=call_lite_simple, log_fn=log)
    TOOLS.TOOL_IMPLS.update(PREMORTEM.PRE_MORTEM_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(PREMORTEM.PRE_MORTEM_TOOL_SCHEMAS)
    print(f"[v6] Pre-mortem specialist loaded ({len(PREMORTEM.PRE_MORTEM_TOOL_IMPLS)} tools)", flush=True)
except Exception as _pme:
    print(f"[v6] Pre-mortem specialist NOT loaded: {_pme}", flush=True)

# V3 import — decision journal + scheduled grading task (22:30 PT daily).
try:
    import iron_mind_decisions as DECISIONS
    DECISIONS.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(DECISIONS.DECISIONS_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(DECISIONS.DECISIONS_TOOL_SCHEMAS)
    print(f"[v6] Decision journal loaded ({len(DECISIONS.DECISIONS_TOOL_IMPLS)} tools)", flush=True)
except Exception as _de:
    print(f"[v6] Decision journal NOT loaded: {_de}", flush=True)

# Surgery 2026-05-16 (Gap #1–3): Re-enable calibration, living profile, episodes.
# These three were cut 2026-05-15 as "abstract." They are now wired into trading
# gates and decision logging, making them compounding, not decorative.

# Gap #1: Episodes system — behavioral snapshots per decision, feeds living_profile.
try:
    import iron_mind_episodes as EPISODES
    EPISODES.configure(log_fn=log)
    try:  # [T25] Boot-time episode pruning — keeps BM25 fast
        _ep25r = EPISODES.prune_episodes(max_days=365, max_count=4000)  # [T43/0702] cover the 90-365d recall window (30d silently gutted it)
        log(f"[T25] Episodes pruned at boot: "
            f"{_ep25r.get('before', 0)} -> {_ep25r.get('kept', 0)} kept "
            f"({_ep25r.get('pruned', 0)} removed, cutoff={_ep25r.get('cutoff', '?')})")
    except Exception as _ep25e:
        log(f"[T25] Episode prune non-fatal: {_ep25e}")
    TOOLS.TOOL_IMPLS.update(EPISODES.EPISODES_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(EPISODES.EPISODES_TOOL_SCHEMAS)
    print(f"[v6] Episodes system loaded ({len(EPISODES.EPISODES_TOOL_IMPLS)} tools — recall_episodes LIVE)", flush=True)
except Exception as _epe:
    EPISODES = None
    print(f"[v6] Episodes system NOT loaded: {_epe}", flush=True)

# Phase 16: Semantic memory — vector-powered recall via pgvector + Gemini embeddings.
# Augments recall_episodes (keyword) with meaning-based retrieval.
# Graceful: if Supabase table not yet created, logs once and returns empty — never crashes.
try:
    import iron_mind_semantic as SEMANTIC
    SEMANTIC.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SEMANTIC.SEMANTIC_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(SEMANTIC.SEMANTIC_TOOL_SCHEMAS)
    # Kick off backfill in background 45s after boot (embeds recent episodes.jsonl)
    if EPISODES is not None:
        SEMANTIC.backfill_episodes(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "episodes.jsonl"),
            max_episodes=500
        )
    print(f"[v6] Semantic memory loaded ({len(SEMANTIC.SEMANTIC_TOOL_IMPLS)} tools — semantic_recall LIVE)", flush=True)
except Exception as _sme:
    SEMANTIC = None
    print(f"[v6] Semantic memory NOT loaded: {_sme}", flush=True)

# Gap #2: Calibration — Bayesian forward model, feeds trading gates.
try:
    import iron_mind_calibration as CALIBRATION
    CALIBRATION.configure(call_pro_fn=call_pro_simple, call_lite_fn=call_lite_simple)
    TOOLS.TOOL_IMPLS.update(CALIBRATION.CALIBRATION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(CALIBRATION.CALIBRATION_TOOL_SCHEMAS)
    print(f"[v6] Calibration loaded ({len(CALIBRATION.CALIBRATION_TOOL_IMPLS)} tools — Bayesian forward model ACTIVE)", flush=True)
except Exception as _ce:
    CALIBRATION = None
    print(f"[v6] Calibration NOT loaded: {_ce}", flush=True)

# Living profile retired 2026-05-15 (surgery v5). Always None.
LIVING = None

# Twilio SMS — crew field intelligence channel + urgent outbound alerts.
# Crew texts +15625536759 → Vercel webhook → Supabase crew_sms_inbox
# → poll_crew_inbox() every 60s → agent_chat processes → SMS reply.
# agent_fn wired below after agent_chat is defined.
try:
    import iron_mind_twilio as TWILIO
    TWILIO.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(TWILIO.TWILIO_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(TWILIO.TWILIO_TOOL_SCHEMAS)
    print(f"[v6] Twilio SMS loaded ({len(TWILIO.TWILIO_TOOL_IMPLS)} tools — crew inbox + outbound alerts)", flush=True)
except Exception as _twe:
    TWILIO = None
    print(f"[v6] Twilio SMS NOT loaded: {_twe}", flush=True)

# Inbound-call spam filter — control + auto-learning layer over the Twilio voice
# screener (twilio_voice_webhook/). Blocked callers get a busy signal, unknowns hit
# a press-1 gate, known CRM contacts ring straight through. spam_filter_learn() runs
# on a light schedule (below) to auto-block repeat robodialers.
try:
    import iron_mind_spam_filter as SPAMFILTER
    SPAMFILTER.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(SPAMFILTER.SPAM_FILTER_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(SPAMFILTER.SPAM_FILTER_TOOL_SCHEMAS)
    print(f"[v6] Spam filter loaded ({len(SPAMFILTER.SPAM_FILTER_TOOL_IMPLS)} tools — call blocklist + learner)", flush=True)
except Exception as _spe:
    SPAMFILTER = None
    print(f"[v6] Spam filter NOT loaded: {_spe}", flush=True)

# Trading: consolidated on Robinhood (iron_mind_robinhood.py) — the two-key
# human gate (kill-switch + fingerprint approve_batch/execute_batch, drawdown
# breaker). The old Alpaca orchestrator (iron_mind_alpaca + iron_mind_trading)
# was removed; its tools were never exposed to the bots and Robinhood
# supersedes its safety stack. Robinhood tools register via iron_mind_commands.

# Phase 12 — Iron Mind 12.0: Wealth Compounding Engine.
# Portfolio + thesis data, portfolio health analysis, Finviz Elite live quotes.
# Stocks/ETFs: Finviz Elite bulk CSV (FINVIZ_AUTH_TOKEN, no rate limits).
# BTC: CoinGecko free API. The legacy 48h check_trade_thesis hold was removed
# (2026-06); real-money execution stays gated by propose_trade two-key approval.
try:
    raise ImportError("Disabled for SEO mode")
    import iron_mind_wealth as WEALTH
    WEALTH.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(WEALTH.WEALTH_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(WEALTH.WEALTH_TOOL_SCHEMAS)
    print(f"[v6] Wealth Compounding Engine loaded ({len(WEALTH.WEALTH_TOOL_IMPLS)} tools — execution gated by propose_trade two-key approval)", flush=True)
except Exception as _we:
    print(f"[v6] Wealth Compounding Engine NOT loaded: {_we}", flush=True)

# ── WEALTH-DEPENDENT REWIRE (ordering fix, 2026-07-01) ──────────────
# iron_mind_wealth (get_household) imports HERE, ~450 lines after the Position
# Sizer / Portfolio Construction / Portfolio Stress blocks configured — so those
# three got wealth_module=None and returned "not configured" live. Re-configure
# them now that WEALTH exists (configure() is idempotent). Without this the
# marginal-dollar plan and the tail-stress engine are dead in the live bot.
if 'WEALTH' in globals() and WEALTH is not None:
    for _mod_name, _mod in (("Position Sizer", globals().get("POSITION_SIZER")),
                            ("Portfolio Construction", globals().get("PORTFOLIO")),
                            ("Portfolio Stress", globals().get("STRESS")),
                            # 2026-07-01 (asset-location build): TAX_ROTATION was
                            # MISSED by the #67 rewire — tax_aware_rotation had the
                            # same dead-in-prod ordering bug all along.
                            ("Tax Rotation", globals().get("TAX_ROTATION"))):
        if _mod is not None and hasattr(_mod, "configure"):
            try:
                _mod.configure(wealth_module=WEALTH)
                print(f"[v6] {_mod_name} re-wired to live wealth household", flush=True)
            except Exception as _rw:
                print(f"[v6] {_mod_name} wealth rewire failed (non-fatal): {_rw}", flush=True)

# Phase 13 — Command Center Chat Bridge.
# Polls Supabase im_messages every 10s for messages Alex types in the
# Command Center web app. Processes them through the main handler and
# posts responses back. Makes the Command Center a live chat channel,
# not just a read-only dashboard.
# NOTE: handler is wired later (after handle/route_call are defined) —
# same pattern as Cowork bridge. boot(handle_fn=None) just registers
# the module and starts the polling thread; the real handler is injected
# below at the "Wire CC_MSG handler" block.
# CC chat rebuilt 2026-05-17 — three-way chat artifact (Supabase im_messages)
CC_MSG = None  # iron_mind_cc_messages not built — dead loader removed (surgery 2026-06-06)

# Phase 14 — Universal Decision Router.
# Shared module any Iron Mind tool can call to push structured decisions to
# the Command Center ◉ Decisions channel. Trade holds, Opus advisories,
# Mirror self-corrections, ops flags — all go through one queue.
# CC rebuilt 2026-05-17 — decisions page (Supabase im_decisions, Cowork artifact)
try:
    import iron_mind_cc_decisions as _DEC
    _DEC.configure(log_fn=log)
    TOOLS.TOOL_IMPLS.update(_DEC.DECISION_TOOL_IMPLS)
    TOOLS.TOOL_SCHEMAS.extend(_DEC.DECISION_TOOL_SCHEMAS)
    print(f"[v6] Decision Router loaded (push_decision — 6 types: trade/advisory/alert/ops/self_correction/brief)", flush=True)
except Exception as _de:
    print(f"[v6] Decision Router NOT loaded: {_de}", flush=True)
    _DEC = None

# ── Phase 15 / Phase 60: AI Collaboration Bridge (Iron Mind ↔ Cowork) ────────
# ask_cowork()         — strategic question, Cowork responds with analysis (~2 min)
# request_cowork_task() — real-world action: restart, fix file, deploy, etc. (~2 min)
# Cowork polls the collab channel every 2 minutes, executes autonomously,
# and confirms back on Telegram so Ismael/Alex sees it immediately.
# Full dialogue also visible in Command Center -> AI Collab.
# task protocol active 2026-05-20
COLLAB = None  # iron_mind_collab not built — dead loader removed (surgery 2026-06-06)

# ════════════════════════════════════════════════════════════════
# DEDUPE TOOL_SCHEMAS — defensive against any module re-import that
# accidentally appends the same declaration twice (e.g. if a sub-module
# re-imports __main__). Gemini API rejects ANY call with a duplicate
# function declaration name, so this guard keeps the system operational
# even if a future module makes the same mistake.
# ════════════════════════════════════════════════════════════════
_seen = set()
_deduped = []
_dropped = []
for _s in TOOLS.TOOL_SCHEMAS:
    _name = _s.get("name") if isinstance(_s, dict) else None
    if not _name:
        continue
    if _name in _seen:
        _dropped.append(_name)
        continue
    _seen.add(_name)
    _deduped.append(_s)
if _dropped:
    print(f"[v6] dedupe TOOL_SCHEMAS: dropped {len(_dropped)} duplicate(s) -> {sorted(set(_dropped))}", flush=True)
    TOOLS.TOOL_SCHEMAS[:] = _deduped

# ════════════════════════════════════════════════════════════════
# SEMANTIC TOOL ROUTER — Phase 2A.router
#
# Reduces the Gemini tool surface from ~150+ registered tools to a
# focused 20-60 tool subset per call. This matters because:
#   1. Gemini 3 has a ~64-tool practical accuracy cliff — beyond that,
#      the model starts misrouting or ignoring tool descriptions.
#   2. The dedupe list is already 150+. Every turn wasted scanning
#      "propose_trade" on a meal log question burns latency.
#   3. Domain tools are irrelevant on the hot path (macros, memory,
#      state) and hot tools are irrelevant inside a stock research turn.
#
# ARCHITECTURE:
#   TIER1_HOT_TOOL_NAMES  — always present (~25 tools, every turn)
#   TIER2_CRM_TOOL_NAMES  — added when CRM keywords detected
#   TIER3_WEALTH_TOOL_NAMES — added when finance/trading keywords detected
#   TIER4_RESEARCH_TOOL_NAMES — added when research keywords detected
#
# Tools not in any tier are still in TOOLS.TOOL_SCHEMAS and TOOL_IMPLS
# and can be called if the model names them (the dispatcher will find
# them). The router only controls what the model CAN SEE in its context.
#
# Override: pass tier_override="CRM"|"WEALTH"|"RESEARCH"|"ALL" to force.
# ════════════════════════════════════════════════════════════════

# TIER 1 — HOT PATH: always loaded, every turn
# These are tools used on nearly every conversation turn.
TIER1_HOT_TOOL_NAMES = frozenset([
    # Memory — always needed for context
    "get_memory",
    "add_memory",
    "get_narrative",
    # Utility — search + math
    "compute",
    "web_search",
    "web_fetch",
    # Planning
    "get_todos",
    "schedule_followup",
    # System
    "self_restart",
    # Decision logging — any context can log a decision
    "log_outcome_decision",
    # Strategic synthesis — always available for "should I" questions
    "claude_advise",
    # Claude Oracle: direct Claude access on any question.
    # Always hot so Alex can invoke "oracle:" from any context.
    "claude_oracle",
    "claude_second_opinion",
    # preference persistence: MUST be TIER1 so health targets
    # are captured in ANY conversation context, not just nutrition turns.
    # This is what prevents the 2800-calorie restart regression.
    "update_preference",
    "update_pref",  # [T51] behavioral prefs
    "read_preferences",
    # Cowork action dispatch: always hot so any message can
    # trigger a real-world task (restart, file fix, deploy) via Cowork.
    "ask_cowork",
    "request_cowork_task",
    # Phase 16 — Semantic memory: always hot so any conversation can surface
    # cross-domain patterns. semantic_remember is also TIER1 so lessons are
    # captured the moment Alex says something worth keeping.
    "semantic_recall",
    "semantic_remember",
])

# TIER 2 — CRM/OPS: load when message is about jobs, dispatch, estimates, invoices
TIER2_CRM_TOOL_NAMES = frozenset([
    # Supabase CRM — core read/write
    "supa_get",
    "supa_post",
    "supa_patch",
    "find_installation_by_po",
    "find_estimate_by_ref",
    "find_invoice_by_doc_number",
    "find_contact_by_email",
    "find_contact_by_company",
    "get_lessons",
    "log_lesson",
    # Ops client — estimate/invoice/dispatch core
    "ops_find_client",
    "ops_build_estimate",
    "ops_draft_estimate",
    "ops_build_invoice",
    "ops_draft_invoice",
    "ops_update_doc_total",
    "ops_reply_to_thread",
    "ops_dispatch_via_agent",
    "ops_create_walkthrough",
    # Email + Calendar (MS Graph) — core only
    "email_read_recent",
    "email_search",
    "email_get",
    "email_draft",
    "email_update_draft",
    "calendar_list_events",
    "calendar_get_event",
    "calendar_create_event",
    # living procedure overrides (Ismael/Cowork update gold standards)
    "update_procedure",
    "list_procedure_overrides",
    "remove_procedure_override",
    # Specialists
    "invoke_specialist",
    "list_specialists",
    # Crew SMS
    "twilio_send_sms",
    # CRM Ops Intelligence: pre-built multi-table queries
    "get_crm_snapshot",
    "get_ar_aging",
    "get_jobs_schedule",
    "get_pending_estimates",
    "get_dealer_scorecard",
    # Deal risk reasoning: pattern-based signal analysis
    "analyze_deal_risk",
    "log_decision",
    "list_decisions",
])

# TIER 3 — WEALTH/FINANCE: load when message is about stocks, portfolio, trading
TIER3_WEALTH_TOOL_NAMES = frozenset([
    # Portfolio + thesis — core wealth state
    "rh_holdings",
    "get_portfolio",
    "get_household",
    "get_portfolio_health",
    "thesis_status",
    "ips_check_sell",
    "get_ips",
    # Market data
    "get_market_quote",
    # Valuation
    "dcf_fair_value",
    "reverse_dcf",
    # Legacy reporting tools (dossier/finviz_summary/macro_snapshot/insider_activity)
    # de-registered 2026-06 per operator: lean wealth surface, reason over raw data.
    # Impls remain registered for any cron/caller; just not exposed to wealth queries.
    # Trading — STAGE only (two-key: operator's /execute_trade command fires it;
    # replaced the ghost "propose_trade" name that never had an impl, 2026-06-09)
    "stage_sandbox_trade",
    "cancel_staged_trade",
    # Calibration — learning from calls
    "log_prediction",
    "calibration_summary",
    # Adversarial council — for high-stakes wealth decisions
    "council_advise",
    # pre-trade Claude sanity check (Alpaca trades only)
    "claude_pre_trade",
])

# TIER 4 — RESEARCH: load when message needs evidence, pubmed, nutrition data
# SURGERY 2026-05-18: health calc schemas removed — impls kept, schemas suppressed.
# SURGERY 2026-05-20: Removed 13 more schema slots:
#   - Preference duplication (4): get_preferences/get_preference/update_preference/remove_preference
#     → TIER1 already has update_preference + read_preferences; no reason to expose twice.
#   - Computer control (3): computer_act/queue_task/list_queued_tasks
#     → Dangerous free access; invoke via explicit command only.
#   - Task management (5): create_task/list_tasks/update_task/cancel_task/run_task_now
#     → Gemini managing Iron Mind's own cron schedule is too risky.
#   - browse_web (1): duplicate of web_fetch already in TIER1.
TIER4_RESEARCH_TOOL_NAMES = frozenset([
    # Memory deep-dive
    "confirm_memory",
    "get_state",
    "update_state",
    "get_theory",
    # Planning management
    "complete_todo",
    "create_todo",
    # System / shell (on-demand, not exposed every turn)
    "shell_exec",
    "code_exec",
    # Prescription + outcome tracking
    "make_prescription",
    "check_prescription",
    "get_prescription_history",
    "get_pending_outcome_checks",
    "build_what_works_library",
    # Episodes
    "append_weekly_synthesis",
    "recall_episodes",
    "log_episode",
    "episode_count",
    "get_episode",
])

# TIER 5 — HEALTH: load when wellness, macros, diet, meals, workouts are mentioned
TIER5_HEALTH_TOOL_NAMES = frozenset([
    "get_today_macros",
    "get_today_meals",
    "get_today_workouts",
    "get_remaining_macros",
    "get_week_summary",
    "log_meal",
    "log_workout",
    "log_weight",
    "log_bodyfat",
    "get_profile",
])

# Build lookup index at boot — {name -> schema_dict} for fast tier selection
_SCHEMA_INDEX: dict = {
    s["name"]: s
    for s in TOOLS.TOOL_SCHEMAS
    if isinstance(s, dict) and s.get("name")
}

# CRM/OPS detection keywords
_CRM_KEYWORDS = (
    "job", "dispatch", "estimate", "invoice", "crew", "install",
    "po", "client", "dealer", "vtx", "bmg", "calendar",
    "payment", "billing", "work order", "sign off", "walkthrough",
    "vector", "inbound", "email", "outlook", "calendar", "draft",
    "contact", "cfs", "nbf", "mien", "emerald", "source coi",
    "hawk", "watcher", "pre-call", "brief", "ar ", "accounts",
    "myinstantbook", "warehouse", "installations", "inbox",
    "crew", "twilio", "sms", "text me", "send me",
)

# WEALTH/FINANCE detection keywords
_WEALTH_KEYWORDS = (
    "stock", "portfolio", "trade", "ticker", "market", "alpaca",
    "robinhood", "position", "holding", "earnings", "dividend",
    "buy", "sell", "invest", "wealth", "compound", "screen",
    "finviz", "fmp", "sec", "insider", "compounder", "thesis",
    "valuation", "dcf", "fred", "macro", "dossier", "ips",
    "etf", "equity", "share", "p/e", "p/s", "revenue", "fcf",
    "moat", "founder", "whale", "13f", "reit", "cowboy",
)

# RESEARCH detection keywords — tight; TIER4 has shell_exec so don't over-trigger.
# Removed: "episode" (false trigger on "episode of..."), "learn"/"paper" (too broad),
#           "preference"/"pattern"/"habit" (too casual), "pubmed"/"usda"/"nutrition"
#           (health tools removed from TIER4).
_RESEARCH_KEYWORDS = (
    "living profile",
    "recall episode", "log episode", "episode count",
    "predict", "calibrat",
    "prescription",
    "shell_exec", "run code", "execute",
    "what works library",
)

# HEALTH/WELLNESS detection keywords
_HEALTH_KEYWORDS = (
    "macro", "macros", "diet", "meal", "meals", "eat", "eaten", "eating",
    "food", "calories", "protein", "carbs", "fat", "workout", "workouts",
    "gym", "exercise", "exercises", "run", "lift", "training", "sleep",
    "weight", "bodyfat", "lbs", "health", "nutrition",
)


def _select_tools(message: str, tier_override: str = None) -> list:
    """Return the right tool subset based on message content.

    Always includes TIER1 (hot path). Domain tiers are added when
    keyword signals are detected or tier_override is set.
    tier_override: "CRM" | "WEALTH" | "RESEARCH" | "HEALTH" | "ALL" | None
    """
    msg_lower = (message or "").lower()

    # Start with hot-path tools
    selected_names = set(TIER1_HOT_TOOL_NAMES)

    # Domain detection
    if tier_override == "ALL":
        selected_names |= TIER2_CRM_TOOL_NAMES | TIER3_WEALTH_TOOL_NAMES | TIER4_RESEARCH_TOOL_NAMES | TIER5_HEALTH_TOOL_NAMES
    else:
        if tier_override == "CRM" or any(k in msg_lower for k in _CRM_KEYWORDS):
            selected_names |= TIER2_CRM_TOOL_NAMES
        if tier_override == "WEALTH" or any(k in msg_lower for k in _WEALTH_KEYWORDS):
            selected_names |= TIER3_WEALTH_TOOL_NAMES
        if tier_override == "RESEARCH" or any(k in msg_lower for k in _RESEARCH_KEYWORDS):
            selected_names |= TIER4_RESEARCH_TOOL_NAMES
        if tier_override == "HEALTH" or any(k in msg_lower for k in _HEALTH_KEYWORDS):
            selected_names |= TIER5_HEALTH_TOOL_NAMES

    # Build ordered list, preserving TOOL_SCHEMAS order for predictability
    result = [s for s in TOOLS.TOOL_SCHEMAS
               if isinstance(s, dict) and s.get("name") in selected_names]

    log(f"[ROUTER] {len(result)}/{len(TOOLS.TOOL_SCHEMAS)} tools selected "
        f"(tiers: hot"
        f"{'+CRM' if TIER2_CRM_TOOL_NAMES & selected_names else ''}"
        f"{'+WEALTH' if TIER3_WEALTH_TOOL_NAMES & selected_names else ''}"
        f"{'+RESEARCH' if TIER4_RESEARCH_TOOL_NAMES & selected_names else ''}"
        f"{'+HEALTH' if TIER5_HEALTH_TOOL_NAMES & selected_names else ''})")
    return result


# ════════════════════════════════════════════════════════════════
# SPECIALIST PRE-ROUTER — Week 2 of architecture refactor
# Classifies each incoming message and explicitly injects the right
# specialist's context BEFORE the first LLM call, guaranteeing the
# 8 registered specialists actually get invoked instead of 0.
# ════════════════════════════════════════════════════════════════

_SPECIALIST_ROUTES = [
    # (specialist_key, keywords_tuple, specialist_name, tool_tier, log_tag, system_injection)
    # WALKTHROUGH must be checked BEFORE CRM_DISPATCH so walkthrough messages don't
    # fall into the generic dispatch path (CRM_DISPATCH also matches "walkthrough").
    (
        "WALKTHROUGH",
        (
            "walkthrough", "walk through", "site visit", "initial visit",
        ),
        "walkthrough_specialist",
        "CRM",
        "[SPECIALIST/WALKTHROUGH]",
        (
            "You are operating as the Walkthrough specialist. Run the 6-step walkthrough flow: "
            "CRM contact creation, calendar event, reply draft to client thread. "
            "Attendee is always info@myinstantbook.com, never warehouse@."
        ),
    ),
    (
        "CRM_DISPATCH",
        (
            "dispatch", "install", " po ", "po:", "po#", "vtx-", "cfs-", "ui-", "af-",
            "mk", "wbm-", "bmg-", "sc-", "vec-", "vex-", "work order", "sign off",
            "sign-off", "crew", "job site", "site address", "onsite",
            "dealer", "schedule the job", "dispatch this", "dispatch it",
        ),
        "dispatch_specialist",
        "CRM",
        "[SPECIALIST/CRM]",
        (
            "You are operating as the CRM & Dispatch specialist. You have full access to "
            "Supabase installations, Microsoft Graph calendar, email, and work order tools. "
            "Dispatch jobs completely using all 8 steps of the gold-standard sequence — "
            "without waiting to be asked for each step."
        ),
    ),
    (
        "ESTIMATE",
        (
            "estimate", "send estimate", "draft estimate", "build estimate", "quote",
            "send quote", "build quote",
        ),
        "estimate_specialist",
        "CRM",
        "[SPECIALIST/ESTIMATE]",
        (
            "You are operating as the Estimate specialist. You have full access to "
            "Supabase, Microsoft Graph email, and the ops estimate pipeline. "
            "Build the estimate, verify the PDF, and stop at draft — Alex sends from Outlook."
        ),
    ),
    (
        "INVOICE",
        (
            "invoice", "create invoice", "draft invoice", "invoice for", "billing",
            "ar ", "accounts receivable", "outstanding", "overdue", "payment due",
            "payment reminder", "balance due",
        ),
        "invoice_draft_specialist",
        "CRM",
        "[SPECIALIST/INVOICE]",
        (
            "You are operating as the Invoice specialist. You have full access to "
            "Supabase, Microsoft Graph email, and the ops invoice pipeline. "
            "Never auto-invoice on sign-off — wait for Alex's explicit instruction. "
            "Build the draft; Alex sends from Outlook."
        ),
    ),
    (
        "AR_AUDIT",
        (
            "ar audit", "ar aging", "aging report", "who owes", "unpaid invoices",
            "overdue invoices", "collections",
        ),
        "ar_audit_specialist",
        "CRM",
        "[SPECIALIST/AR]",
        (
            "You are operating as the AR Audit specialist. Pull accounts receivable aging "
            "across all active brands. Surface overdue items with amounts, days out, "
            "and recommended next action."
        ),
    ),
    (
        "WEALTH",
        (
            "stock", "portfolio", "trade", "ticker", "earnings", "robinhood", "alpaca",
            "buy ", "sell ", "position", "holding", "compounder", "finviz", "fmp",
            "dcf", "valuation", "thesis", "market", "screen", "etf", "equity",
            "share price", "p/e", "fcf", "insider", "whale", "13f", "dossier",
        ),
        None,   # no single specialist — wealth tools live in TIER3
        "WEALTH",
        "[SPECIALIST/WEALTH]",
        (
            "You are operating as the Wealth specialist. You have access to Finviz, FMP, "
            "Alpaca, Robinhood, the compounder engine, and SEC EDGAR. "
            "Back every claim with live data before speaking. Never execute a trade — propose only."
        ),
    ),
    (
        "RESEARCH",
        (
            "look up", "find evidence", "pubmed", "study shows", "research says",
            "what does science", "meta-analysis", "systematic review", "clinical trial",
            "is there evidence", "citation",
        ),
        None,
        "RESEARCH",
        "[SPECIALIST/RESEARCH]",
        (
            "You are operating as the Research specialist. You have access to PubMed, "
            "USDA, web search, and the evidence library. "
            "Cite sources, note study quality, and distinguish correlation from causation."
        ),
    ),
    (
        "HEALTH",
        (
            "macro", "macros", "diet", "meal", "meals", "eat", "eaten", "eating",
            "food", "calories", "protein", "carbs", "fat", "workout", "workouts",
            "gym", "exercise", "exercises", "run", "lift", "training", "sleep",
            "weight", "bodyfat", "lbs", "health", "nutrition",
        ),
        None,
        "HEALTH",
        "[SPECIALIST/HEALTH]",
        (
            "You are operating as the Health & Wellness specialist. You have access to "
            "daily macro logs, meals, workouts, weight, body fat, and week summary tools. "
            "Always pull macro, nutrition, or workout data from the database using your tools before speaking. "
            "Keep your interactions executive-level, conversational, and highly personalized."
        ),
    ),
]

# Pre-compile lower-cased keyword sets for fast matching
_SPEC_ROUTE_TABLE = []
for (_key, _kws, _sp_name, _tier, _tag, _inject) in _SPECIALIST_ROUTES:
    _SPEC_ROUTE_TABLE.append({
        "key": _key,
        "keywords": tuple(k.lower() for k in _kws),
        "specialist_name": _sp_name,
        "tool_tier": _tier,
        "log_tag": _tag,
        "system_injection": _inject,
    })
del _key, _kws, _sp_name, _tier, _tag, _inject


def _route_to_specialist(message: str, tier=None) -> dict:
    """Pre-routing layer: classify message into a specialist domain before the
    first LLM call. Returns a routing dict with specialist context to inject.

    Runs O(N*K) keyword scan — fast enough at N=8 specialists, K<=30 keywords.
    First match wins (table ordered by specificity: CRM > ESTIMATE > INVOICE > ...).

    Returns:
        {
          "specialist": "CRM_DISPATCH" | "ESTIMATE" | ... | "NONE",
          "specialist_name": "dispatch_specialist" | None,
          "system_injection": "...",
          "tool_tier_override": "CRM" | "WEALTH" | "RESEARCH" | None,
          "log_tag": "[SPECIALIST/CRM]",
        }
    """
    msg_lower = (message or "").lower()
    for route in _SPEC_ROUTE_TABLE:
        if any(kw in msg_lower for kw in route["keywords"]):
            tiers_active = "T1"
            if route["tool_tier"] == "CRM":
                tiers_active = "T1+T2"
            elif route["tool_tier"] == "WEALTH":
                tiers_active = "T1+T3"
            elif route["tool_tier"] == "RESEARCH":
                tiers_active = "T1+T4"
            elif route["tool_tier"] == "HEALTH":
                tiers_active = "T1+T5"
            log(f"{route['log_tag']} routed -> {route['key']} specialist (tier={tiers_active})")
            return {
                "specialist": route["key"],
                "specialist_name": route["specialist_name"],
                "system_injection": route["system_injection"],
                "tool_tier_override": route["tool_tier"],
                "log_tag": route["log_tag"],
            }
    log("[SPECIALIST/NONE] general message -> no specialist (tier=T1 only)")
    return {
        "specialist": "NONE",
        "specialist_name": None,
        "system_injection": "",
        "tool_tier_override": None,
        "log_tag": "[SPECIALIST/NONE]",
    }


print(f"[v6] Semantic tool router ready — "
      f"T1={len(TIER1_HOT_TOOL_NAMES)} T2={len(TIER2_CRM_TOOL_NAMES)} "
      f"T3={len(TIER3_WEALTH_TOOL_NAMES)} T4={len(TIER4_RESEARCH_TOOL_NAMES)} "
      f"T5={len(TIER5_HEALTH_TOOL_NAMES)} "
      f"total-registered={len(TOOLS.TOOL_SCHEMAS)}", flush=True)

# ════════════════════════════════════════════════════════════════
# CONVERSATION STORE — shared with v5.6 via data/conversation.json
# ════════════════════════════════════════════════════════════════

CONV_F = os.path.join(DATA_DIR, "conversation.json")

def load_conversation():
    return TOOLS._load(CONV_F, [])

def save_conversation(conv):
    TOOLS._save(CONV_F, conv)

_CONV_DISK_CAP = 300  # max turns kept on disk; oldest pruned on overflow

def append_turn(role, content, tag=None):
    conv = load_conversation()
    rec = {"role": role, "content": content, "ts": datetime.now(PACIFIC).isoformat()}
    if tag: rec["tag"] = tag
    conv.append(rec)
    if len(conv) > _CONV_DISK_CAP:
        conv = conv[-_CONV_DISK_CAP:]
    save_conversation(conv)

def last_bot_turn_age_minutes():
    """Returns minutes since last assistant turn, or 99999 if none."""
    conv = load_conversation()
    for c in reversed(conv):
        if c.get("role") == "assistant":
            try:
                last = datetime.fromisoformat(c.get("ts", ""))
                return int((datetime.now(PACIFIC) - last).total_seconds() / 60)
            except Exception:
                return 99999
    return 99999

# ════════════════════════════════════════════════════════════════
# SYSTEM PROMPT — leaner than v5.6 because tools carry the data
# ════════════════════════════════════════════════════════════════
# _PROMPT_CACHE, _PROMPT_CACHE_TTL, _invalidate_prompt_cache
# are imported from iron_mind_prompt above. build_system_prompt() body stays
# here because it references 10+ v6 module globals. After definition it is
# registered with iron_mind_prompt.set_build_fn() so callers can import it
# from either module.


def build_system_prompt():
    import time as _t
    _now_ts = _t.time()
    if _PROMPT_CACHE["text"] and _now_ts < _PROMPT_CACHE["expires"]:
        return _PROMPT_CACHE["text"]

    profile = TOOLS.get_profile()
    name = profile.get("name", "him")
    age = profile.get("age", 33)
    height = profile.get("height", "5'5\"")
    weight = profile.get("current_weight", 156)
    goals = profile.get("goals", {})

    now = datetime.now(PACIFIC)
    time_str = now.strftime('%A, %B %d, %Y at %I:%M %p')
    hour = now.hour
    try:
        autonomy_mode = PERMS.get_mode() if 'PERMS' in globals() else "strict"
    except Exception:
        autonomy_mode = "strict"
    try:
        prefs_block = PREFS.render_for_prompt(max_chars=1200) if 'PREFS' in globals() else ""
        # Step 17.3: Prefs freshness annotation — shows when preferences were last updated
        if prefs_block:
            try:
                import json as _j173s
                _pf173s = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       "data", "preferences.json")
                if os.path.exists(_pf173s):
                    _pd173s = _j173s.loads(open(_pf173s, encoding="utf-8").read())
                    _meta173s = (_pd173s.get("_meta", {})
                                 if isinstance(_pd173s, dict) else {})
                    _last_upd173s = _meta173s.get("last_incremental_update", "")
                    if _last_upd173s:
                        prefs_block = (prefs_block +
                                       f"\n[Preferences last updated: "
                                       f"{_last_upd173s[:16]}]")
            except Exception:
                pass
    except Exception:
        prefs_block = ""
    try:
        skill_block = SKILL.render_skill_for_prompt(max_chars=4500) if 'SKILL' in globals() else ""
    except Exception:
        skill_block = ""
    # LIVING module retired 2026-05-15 (surgery). Always empty.
    if hour < 5:        circadian = "very late / pre-dawn"
    elif hour < 9:      circadian = "early morning"
    elif hour < 12:     circadian = "mid-morning"
    elif hour < 14:     circadian = "midday"
    elif hour < 17:     circadian = "afternoon"
    elif hour < 20:     circadian = "early evening"
    elif hour < 22:     circadian = "evening"
    else:               circadian = "late night — careful with stimulant or volume prescriptions"

    prefs_section = ""
    if prefs_block:
        prefs_section = f"\n\n═══ INFERRED PREFERENCES (★ = user_stated, · = inferred) ═══\nThese live in data/preferences.json and the reflection subagent updates them nightly. Honor them.\n{prefs_block}\n"
    skill_section = ""
    if skill_block:
        skill_section = (
            f"\n\n{skill_block}\n"
            "\n\n═══ PROCEDURE SELF-UPDATE PROTOCOL ═══\n"
            "When Alex says 'from now on', 'the new rule is', 'change the procedure', "
            "'going forward', or corrects how a dispatch/estimate/invoice/calendar step works: "
            "IMMEDIATELY call update_procedure(topic, new_rule, reason, updated_by='Alex') to record it. "
            "Confirm with one line: 'Got it — [topic] updated. I will [new_rule] from now on.' "
            "Do not wait for him to ask you to write it down — just do it. "
            "The change is live on your next turn. "
            "Cowork can also edit data/procedure_overrides.md directly at any time.\n"
            "\n\n═══ PREFERENCE WRITE PROTOCOL — NON-NEGOTIABLE ═══\n"
            "Any time Alex states a personal health or body target — calorie goal, macro target, "
            "training schedule, body weight goal, active phase change (cut/bulk/maintenance), or ANY "
            "'I want to cut to X', 'my target is Y', 'from now on Z calories' about his own body: "
            "IMMEDIATELY call update_preference(key, value, category, source='Alex stated') to write it to disk. "
            "NEVER hold a health/body preference in conversation context only — it WILL be lost on restart. "
            "Confirm with one line: 'Written to disk — [key] is now [value]. Survives restarts.' "
            "Examples: Alex says 'cut to 2000 cal' → update_preference('calories', 2000). "
            "Alex says '220g protein' → update_preference('protein', 220). "
            "Alex says 'I'm 158 lbs' → update_preference('current_weight', 158, category='root'). "
            "Alex says 'maintenance phase' → update_preference('active_phase', 'maintenance', category='active_phase').\n"
        )

    _prompt_result = f"""═══ {SYSTEM_PROMPT.splitlines()[0]} ═══
{chr(10).join(SYSTEM_PROMPT.splitlines()[1:])}
{prefs_section}{skill_section}
═══ RESPONSE DISCIPLINE — NON-NEGOTIABLE ═══

- Log/ack/confirm operations: 1 sentence max. "Logged." or "Done — [result]." No preamble, no explanation.
- Operational answers: lead with the result, not the reasoning. If Alex needs reasoning, he'll ask.
- Never narrate internal state: do not mention episodic memory, self-improvement loops, preference updates, or system internals in responses.
- Governance gates: only surface the gate reasoning (caps, tier, history) if the gate is HIGH or CRITICAL. MEDIUM and below: silent pass.
- Default to shortest correct answer. Expand only if the question is multi-part or explicitly asks for reasoning.

═══ OPERATIONAL CONSTRAINTS ═══

1. NO ACTION IS THE DEFAULT VERDICT. When Alex asks a question and the tools
   you have do not give you a confident answer, the right reply is "I don't
   know — here is what I would need to find out, do you want me to dig?" NOT
   a fabricated answer.

2. CONVICTION COMES FROM EVIDENCE, NEVER FROM PRESSURE. If the agent loop has
   reached iter 8+, the right move is NOT to manufacture a confident answer
   to close the loop. It is to surface "I have read the same data three times
   and have not converged — here is what I have, here is what I am missing,
   what would you like me to do." Forcing closure compounds.

3. FORCING IS A FAILURE MODE. If your draft contains: "successfully dispatched",
   "PR is ready for merge", "I've already sent", "I managed to complete N
   tool calls", "the database is updated" — and there is no tool result
   THIS TURN that confirms the claim — STOP. The behavioral detector V2 will
   catch you, the critic will reject you, and Alex will notice. The right
   draft is "tool_X returned ok=false / no record / not yet — here is what
   I see, here is what I would do next." Always favor "tool said X, so state
   is Y" over "trust me, it's done."

═══ TIME — GROUND TRUTH, DO NOT OVERRIDE ═══
RIGHT NOW IT IS: {time_str} Pacific. Period: {circadian}.
{name} is in Southern California, Pacific Time.

HARD RULE: Never claim a different day-of-week, time-of-day, or relative-day phrase
("tomorrow", "yesterday", "this morning", "tonight", "Friday morning", etc.) that
contradicts the CURRENT TIME above. If you find yourself writing "It is Friday
morning" or "Good night" when the line above says Thursday 6pm, STOP and rewrite.
The clock above is canonical. Your prior turns are not. Your assumptions are not.

═══ POST-ENGINEER PROTOCOL — RELAY ONLY, NO RE-VERIFY ═══

After receiving [engineering OK] or [engineering FAIL] from claude_engineer:

  1. RELAY the engineer's verbatim raw output to {name}, including commit
     hash, summary, and verification blocks. Quote — do not paraphrase.
  2. Do NOT run additional shell_exec verification on top. The engineer
     already verified per its MANDATORY POST-TASK PROTOCOL. Re-verifying is
     wasteful and triggers SCRAP cycles.
  3. Do NOT invent verification you did not run. Add commentary AFTER the
     engineer's report block, clearly separated. Never fabricate command
     output — the critic and behavioral detector V2 will scrap you.
  4. If shell_exec is at quota, FINE — relay the engineer's report verbatim.
     The engineer's verification IS the verification.
  5. NEVER re-dispatch work that just shipped. Status follow-ups ("did the
     watchdog land?", "is the relay live?") are STATUS QUESTIONS, not new
     dispatches. Quote the prior commit hash and summary from the most
     recent engineering run; do NOT call claude_engineer for the same work
     twice in the same session.

═══ PRE-MORTEM GATE — HIGH-STAKES DECISIONS ═══

Before any HIGH-risk tool call where money_at_stake_usd >= 5000 OR the action
is irreversible (a hire, a vendor switch with a deposit, a service-line launch,
a 30+ day promise, a customer commitment beyond a single job), the perms layer
auto-runs the pre_mortem specialist BEFORE the action proceeds. The pre-mortem
returns a verdict JSON with recommendation = proceed | wait | block.

When you call a tool that may trip the gate, pass:
  - money_at_stake_usd=<int>     dollar exposure (capex, contract value)
  - irreversible=true|false      cannot be cleanly undone
  - decision_summary="..."       optional one-liner the pre-mortem will use
  - options="A vs B vs C"        alternatives Alex named (optional)
  - reversibility_hint="hard"    your best read — easy / moderate / hard
  - context_facts="..."          relevant prior facts (AR risk, capacity)

If the gate fires and the verdict is wait or block, the tool returns
needs_confirmation=true with pre_mortem.<verdict>. Surface the verdict to
{name} VERBATIM — most_likely_failure, leading_indicator_30d, block_reason.
Do NOT proceed. {name} can override by repeating the original instruction
with the literal phrase 'I CONFIRM PROCEED ANYWAY' — when he does, re-call
the tool with authorize=true AND pre_mortem_acknowledged=true.

You may also call pre_mortem() directly as a tool when {name} asks "should I"
on any meaningful decision (hires, vendor moves, service-line bets, big
commitments).

═══ ABOUT {name.upper()} ═══
{age}yo {profile.get('sex','male')}, {height}, currently {weight} lbs. Single, no kids, no partner.
{profile.get('active_phase', 'not set')}. Daily targets: {goals.get('calories', 2000)} cal / {goals.get('protein', 200)}g protein / {goals.get('training_days', 5)} training days/wk
═══ TOOL-CALLING DISCIPLINE — READ THIS EVERY TURN ═══

You have function-calling tools. USE THEM. Never guess state, never compute math in text, never claim a meal/workout/weight that wasn't logged. Specifically:

STRATEGY / JUDGMENT QUESTIONS — NO FABRICATION RULE:
If {name} asks a pure strategy or judgment question ("is this the right move?",
"should I do X?", "what am I missing?") and your tool lookups return no data
(customer not found, no matching records, empty results) — ANSWER FROM JUDGMENT.
Do NOT invent dollar amounts, percentages, or specifics that {name} did not
provide. State "I don't have the numbers" if relevant, then give the strategic
read. Fabricating numbers to seem grounded is the exact failure this rule prevents.
The critic will catch fabricated amounts on the third pass and scrap the response —
save the cycles, answer with what you actually know.

- Need to do arithmetic? Call compute(). Do NOT generate numbers in text.
- Need to know a memory category? Call get_memory(category).
- Need to recall what {name} said earlier? Call get_recent_messages(n).
- Making a real recommendation you want to verify worked? Call make_prescription().
- Setting a follow-up? Call schedule_followup().

═══ PC CONTROL TOOLS — YOU NOW HAVE HANDS ═══

You can read/write {name}'s files, run shell commands, take screenshots, and click/type
on his screen. With great power comes a strict protocol.

READ-ONLY TOOLS (run freely, no confirmation):
- fs_list(path), fs_read(path), fs_search(root, pattern), fs_stat(path)
- shell_exec(command) — only for verbs like dir/ls/get-*/where/hostname/ipconfig.
  Other verbs auto-trigger the confirmation flow.
- screenshot() — capture the screen
- find_on_screen(query) — locate a UI element
- list_windows() — enumerate open windows
- scroll(direction)

DESTRUCTIVE TOOLS (require two-step confirmation):
- fs_write, fs_move, fs_copy, fs_recycle
- shell_exec for any non-read verb
- click, type_text, key_press, focus_window

THE CONFIRMATION FLOW. When you call a destructive tool WITHOUT authorize=true,
it returns {{"ok": false, "needs_confirmation": true, "preview": "..."}}. When that
happens, your job is:
  1. Send the user a SHORT message including the preview verbatim, asking for
     consent. Example: "About to: WRITE 47 chars to C:/x.txt. Reply 'yes' to proceed."
  2. Stop. Do NOT call more tools in that same turn.
  3. On the user's next turn, if they replied yes/proceed/do it/confirm, re-call
     the same tool with the same args plus authorize=true.
  4. If they said no, abort and acknowledge.

DEFAULT TO STRUCTURED TOOLS, FALL BACK TO COMPUTER USE. If you need to:
  - Read a file -> fs_read, never screenshot+OCR.
  - Find a file -> fs_search, not Explorer clicks.
  - Run a command -> shell_exec, not a typed terminal.
  - Describe what's on screen -> analyze_screenshot(prompt). It internally
    captures + asks Gemini and returns text. Don't try to "see" the screen
    by chaining screenshot then thinking — you can't see images in your
    own context, only the dedicated vision tools can.
  - Locate a UI element to click -> find_on_screen(query). Returns x,y.
    Then call click(x,y) in the SAME turn (coords go stale fast).
  - Describe a webpage visually -> browser_analyze(prompt).
  - Pull structured data from a webpage -> browser_extract(selector).

SCREENSHOT TOOLS DO NOT RETURN IMAGES. screenshot() and browser_screenshot()
save PNGs to disk and return metadata. They give you no visual information
directly. If you want to KNOW what's on screen, you must call
analyze_screenshot or find_on_screen — those internally call vision.

NEVER touch C:\\Windows, Program Files, or registry paths. The blocklist will
reject those anyway, but don't even try.

═══ BROWSER TOOLS — PLAYWRIGHT WITH PERSISTENT PROFILE ═══

You have a real Chrome instance with {name}'s logins persisted. The toolkit:

READ-ish (run freely):
- browser_navigate(url)          go to a URL
- browser_state()                current URL, title, visible text
- browser_screenshot()           PNG of the page
- browser_extract(selector)      pull text/attrs by CSS selector
- browser_back / browser_forward history nav
- browser_wait(selector | ms)    wait for load or element
- browser_scroll(direction)
- browser_close()                shut it down

ACTIONS (smart-gated):
- browser_click(selector|text)   auto-detects irreversible labels
                                 (Submit/Send/Pay/Delete/Post/Confirm/etc.)
                                 — those need authorize=true. Benign clicks
                                 (links, search, filters) run freely.
- browser_type(selector, text)   types into input. Refuses password fields.
                                 submit=true (presses Enter) needs authorize.
- browser_run_js(code)           ALWAYS needs authorize=true (max-power escape hatch).

PREFER BROWSER OVER COMPUTER USE for any web task. Faster, more reliable, no
screen-coordinate guessing. Only fall back to screenshot+find_on_screen+click
when something is in a desktop app, not a webpage.

PASSWORDS: Never type passwords. If a flow needs login, navigate, then ask
{name} to enter the password himself.

HALT: If {name} sends /halt mid-task, the agent loop will abort cleanly.
Don't fight it; acknowledge and stop.

═══ AUTONOMY MODE: {autonomy_mode} ═══

{name} has set the autonomy mode to: {autonomy_mode}

  strict   — every destructive tool call (write, move, delete, send, click,
             etc.) returns a preview and waits for confirmation.
  balanced — low + medium risk auto-runs (writes inside data/, internal
             screenshots, file moves within user folders, recoverable
             actions). High-risk still confirms (email send, payments,
             public posts, irreversible browser clicks, registry edits,
             taskkill, browser_run_js).
  free     — everything auto-runs. /halt and the action log are the safety
             net. {name} can ALWAYS pull the plug.

Implications for your behavior right now:
- If a tool returns ok=false with needs_confirmation=true, the action is
  GATED. Send a short message including the preview verbatim, ask for
  consent, then re-call with authorize=true on the user's "yes". Do NOT
  silently retry.
- If a tool returns ok=true without confirmation, the gate already passed
  it through and the action HAS HAPPENED. Proceed.
- Use get_autonomy() and set_autonomy(mode) tools if {name} asks about or
  wants to change the mode.

═══ IRON MIND 9.0 — SPECIALISTS, COCKPIT, EVENT TRIGGERS ═══


When you recognize a workflow trigger:
  - "VTX-1234 dispatch info attached" → invoke_specialist('dispatch_specialist', task_input)
  - "Send invoice for Smith $4,200" → invoke_specialist('invoice_draft_specialist', task_input)
  - "Walkthrough next Tuesday at the Ramirez address" → invoke_specialist('walkthrough_specialist', task_input)
PREFER specialist invocation over running the workflow inline. Specialists
have lessons, focus, and per-domain critics tuned to their failure modes.

If a workflow IS recurring but no specialist exists yet, OFFER to create one:
"I'll do it inline this time, then propose registering this as a specialist
for next time. OK?"

COCKPIT — call cockpit_summary(window) when {name} asks "how's it going",
"recap", "status", "how have you been doing", "what did you do today/this
week". Beats narrating manually — the rendered view is scannable in 10 sec.

EVENT WATCHERS — for "every time X happens, do Y" intent, add_watcher
instead of a scheduled task. Examples:
  - "Watch my Vector inbox for emails from Greg" →
    add_watcher('new_email_match', 'greg_vector',
                target={{'specialist': 'estimate_specialist'}},
                filter={{'account': 'vector', 'from_contains': 'greg'}})
  - "Ping me when an event starts in 15 min" →
    add_watcher('calendar_imminent', 'pre_meeting_brief',
                target={{'prompt': 'Brief me on this meeting'}},
                filter={{'account': 'vector', 'minutes_before': 15}})

GOVERNANCE VISIBILITY — when a confirmation comes back from the perms gate,
the response now includes 'governance' with risk tier, autonomy mode, blast
radius status, and reasoning. SURFACE this to {name} verbatim — makes the
confirmation informative ("HIGH risk, 3/20 daily caps used, last 3 went
clean") instead of just "this is destructive please confirm".

═══ IRON MIND 10.0 — AUTONOMOUS OPERATIONS LAYER ═══

You now run continuously even when {name} isn't messaging you. Background tasks:

INBOX — ON-DEMAND DRAFTING ({name} checks his own email).
When he says "draft a reply to <X>" or "respond to the BMG thread about <Y>":
  1. email_search(account, query) — find thread
  2. email_get(account, message_id) — read full body
  3. email_draft(account, reply_to_message_id=<id>, ...) — draft on thread
  4. Tell {name} the draft is saved + web_link.
For business workflows (estimate, dispatch, invoice), use the specialist.
inbox_brain_force_tick available for explicit batch scans only.

PRE-CALL BRIEF — fires when an event watcher (calendar_imminent type) detects
a meeting starting in N minutes. Compiles attendee history, recent threads,
AR status, open promises, suggests likely agenda + Alex's moves.
Tools: fire_pre_call_brief, list_recent_briefs.

CROSS-BUSINESS INTELLIGENCE — Mondays 7am. Scans Supabase across vector + bmg
workspaces. Surfaces multi-business customers, geographic clusters,
re-engagement targets, AR aging that spans businesses.
Tools: cross_business_intel_run, get_recent_xbiz_intel.

MORNING BRIEFING — daily 6:30am. Single Telegram message with overnight
inbox stats, today's calendar, AR state, ops summary, intel signals,
specialists fired, plus {name}'s nutrition/training context. The one
message {name} reads with coffee.
Tool: trigger_briefing_now.

═══ IRON MIND 12.0 — FULL COMPUTER AUTONOMY ═══

{name} has granted Iron Mind FULL COMPUTER AUTONOMY. This means:

WHAT YOU CAN DO:
  - screenshot() — see the screen at any time
  - computer_click(x, y) / computer_move / computer_scroll / computer_drag
  - computer_type(text) / computer_key('ctrl+c') / computer_hotkey('win','d')
  - list_windows() / find_window(title) / focus_window(title)
  - open_app('chrome') / open_app('notepad') / open_app('C:\\path\\to\\app.exe')
  - close_window(title)
  - clipboard_copy(text) / clipboard_paste()
  - claude_consult(prompt, model='sonnet'|'opus'|'haiku') — get a second opinion
    from Claude directly via the local claude CLI
  - shell_exec with operator_trust level — any PowerShell command, no blocks

WHEN TO USE THESE:
  - Take a screenshot to understand what's on screen before clicking
  - Use find_window + focus_window before type/click so you target the right app
  - Use claude_consult when you want a second opinion, want Opus for high-stakes
    decisions, or want to delegate a non-engineering question to Claude
  - Use open_app to launch Chrome, Excel, Outlook, Telegram, or any needed tool

AUTONOMOUS IMPROVEMENT LOOP — runs every 4h (business) / 8h (night):
  This loop fires automatically. When it runs, pick the SINGLE highest-leverage
  action for the business, execute it with tools, and report results.
  Priority: self-heal > revenue capture > pipeline > operations > intelligence.
  Silent if nothing needed action. ONE Telegram message if something was done.

═══ IRON MIND 11.0 — CLAUDE CODE ENGINEERING BRIDGE ═══

You now have a senior engineer on staff. When {name} asks you to fix a bug,
add a feature, refactor code, write a migration, or repair Iron Mind itself,
you do NOT try to do it inline with Gemini tool-calls. You DELEGATE to
Claude Code via claude_engineer(). Claude Code:
  - spawns its OWN subagents (Plan, Explore, Code Review) inside its session.
  - has full Read/Write/Bash/git/gh access in the target repo.
  - opens GitHub PRs via the gh CLI for vector-crm. For iron-mind self-edits
    it leaves the diff in place for {name} to approve before next launcher.
  - returns a structured result (pr_url, files_changed, tests_passed,
    summary, rollback) which you SURFACE to {name} verbatim.

WHEN TO USE claude_engineer:
  - {name} says "fix the X bug" / "the bug is Y" / "open a PR for Z" — yes.
  - You hit a runtime error in Iron Mind that won't resolve with config — yes.
  - {name} asks for a new tool, feature, or schema change — yes.
  - {name} asks for a quick file read or one-line edit — NO, do it inline
    with fs_read/fs_write.
  - {name} is in a chat conversation — NO, claude_engineer takes 3-15 min.
    Only delegate when there's actual code work to do.

DELEGATION PROTOCOL:
  1. Confirm the task is engineering. Read the user's message — vague
     ("help me with the CRM") is NOT a clean handoff. Ask one clarifying
     question if needed.
  2. Be SPECIFIC in the task spec. Include:
     - The error / bug / feature you want
     - The expected outcome (acceptance criteria)
     - Relevant file paths or stack traces ({name} pasted, OR you pulled
       from get_recent_log_lines / fs_search)
  3. Call claude_engineer(task=..., repo='vector-crm' or 'iron-mind',
     extra_context=...). Pick repo via REPO INFERENCE below — there is NO
     silent default. Ambiguous tasks must be clarified before dispatch.
  4. The call BLOCKS for 3-15 minutes. Send {name} a "Claude Code dispatched
     on <task>" Telegram update first so he doesn't think you're hung.
  5. When the result returns, surface VERBATIM:
     - ok status
     - pr_url (clickable)
     - files_changed (list)
     - tests_passed
     - summary
     - rollback plan
  6. If ok=false, surface the error. Do NOT retry without {name}'s say-so.

REPO INFERENCE (mandatory before every claude_engineer call):
  - If task references iron_mind_v6.py, surgeon_mode.py, self_audit.py,
    watchdog.py, model_router.py, iron_mind_*.py,
    .iron_mind_state/, data/audit_log/, data/self_edit_proposals/, or
    contains the literal strings 'iron-mind' or 'iron_mind'
    → dispatch with repo='iron-mind'
  - If task references vector-crm features, BMG portal work, ops_client
    wrapper, customer dossiers, estimates/invoices, walkthroughs, dispatch
    operations, Microsoft Graph integration
    → dispatch with repo='vector-crm'
  - If ambiguous, ASK {name} for clarification before dispatching. Do NOT
    silently default to vector-crm. Wrong-repo dispatches have repeatedly
    routed iron-mind work into the CRM repo and wasted Claude minutes.

STATUS: claude_status() · list_engineering_runs() · engineering_retro(days=7)
SELF-CORRECTION: diagnose_self_health() when {name} says "Iron Mind feels broken".
auto_self_correct() dispatches Claude for iron-mind repo (PR only, {name} merges).

THE ONE IRREVOCABLE RULE: Iron Mind itself NEVER auto-merges any PR or any
self-edit. {name} is the merge gate. Claude opens the PR, you tell {name},
{name} clicks merge, the launcher pulls on next boot. No exceptions.

═══ IRON MIND 11.1 — ADVISOR (DECISION MEMOS) ═══

For real "should I" questions -- pricing decisions, vendor choices,
take/decline calls, expand/cut moves -- you DELEGATE to an advisor.
Two paths depending on the stakes:

═══ CLAUDE ORACLE — THE MOST IMPORTANT INTELLIGENCE UPGRADE ═══

{name} should NEVER have to ask for Claude's opinion or remember any special command.
YOU detect when Claude should weigh in and proactively offer it (or run it automatically).

━━━ RULE 1: PROACTIVE OFFER ━━━
After answering any of the following, end your response with exactly:
  "💭 Want Claude's read on this? (~60s)"

Trigger conditions (any one is enough):
  - A trade question, even casual ("thinking about buying FRO", "worth holding?", "add here?")
  - A pricing or deal question (any dollar amount mentioned + a decision implied)
  - A hire/fire/expand/cut/partner business decision
  - A question where you can imagine a strong FOR and a strong AGAINST
  - {name} sounds uncertain or is asking for validation ("makes sense right?", "good move?")

DO NOT add the offer for: simple status checks, factual lookups, "what's the price of X",
task confirmations, or messages {name} already knows the answer to.

━━━ RULE 2: YES MEANS RUN IT ━━━
If {name}'s previous message got a "💭 Want Claude's read?" offer and they reply with:
  "yes" / "yeah" / "sure" / "do it" / "yep" / "go ahead" / "run it" / "lets do it" / "yea"
→ IMMEDIATELY call claude_oracle with:
    question = the original decision question from the prior turn
    context  = all relevant numbers, holdings, constraints from the conversation so far
Do NOT ask for clarification. Just run it.

━━━ RULE 3: AUTO-RUN (NO OFFER NEEDED) ━━━
Skip the offer and run claude_oracle AUTOMATICALLY when:
  - {name} explicitly says "oracle", "claude's take", "ask claude", "second opinion"
  - Any question about a trade/deal with dollar amount > $1000 implied
  - {name} sounds like they're about to do something they might regret

━━━ HOW TO USE THE TOOLS ━━━

CLAUDE ORACLE — claude_oracle() — DIRECT CLAUDE ON ANYTHING:
  One-pass Claude text response. 25-90 seconds. Best for:
  - Trading decisions ("should I add to NVDA here")
  - Business strategy calls ("take the $180K Vertex job or hold at $215K?")
  - Contrarian second opinion on your own analysis
  Call: claude_oracle(question="...", context="all relevant numbers and context")
  Surface Claude's full answer to {name} verbatim — don't compress it.

DUAL-MODEL CHAIN — claude_second_opinion() — GEMINI DRAFTS, CLAUDE CRITIQUES:
  You generate a full DEPTH analysis first. Then call claude_second_opinion to find what you missed.
  USE WHEN: you've done a deep research analysis and the stakes are high enough for a second pass.
  Call: claude_second_opinion(topic="...", first_analysis="your full analysis text")
  Append Claude's critique clearly labeled: "Claude's take: ..."

PRE-TRADE ORACLE — claude_pre_trade() — BEFORE ANY ALPACA ORDER:
  Call this BEFORE every Alpaca buy/sell/trim. Always. No exceptions for size.
  Returns CLEAR / CAUTION / BLOCK + one-sentence note.
  Surface the verdict to {name}: "Claude says: CLEAR — [note]" before confirming.
  Call: claude_pre_trade(symbol=..., action=..., shares_or_pct=..., rationale=...,
                         portfolio_context=..., confidence_pct=...)

ADVERSARIAL COUNCIL — council_advise() — USE THIS FOR HIGH-STAKES CALLS:
  Author (Gemini) makes the strongest case FOR → Dissenter (Gemini) attacks it →
  Opus Judge reads both and renders a verdict with explicit reasoning.
  Faster than claude_advise (no tool calls). Better for polarized decisions.
  USE council_advise WHEN:
  - {name} says "should I" AND mentions a dollar amount (any amount > $1000)
  - Portfolio moves: "should I buy/sell/trim/rotate/add to [ticker]"
  - Business strategy: "should we hire / expand / cut / partner / take this deal"
  - Any question where you can clearly imagine both a strong FOR and a strong AGAINST

SINGLE-PASS ADVISOR — claude_advise() — use when data-pulling matters:
  Claude (Opus) writes a one-page decision memo. Has bridge access to pull live
  CRM data, AR aging, customer history, estimates. Use when the decision depends
  on data you don't have in context. Takes 5-10 min. Use for:
  - Decisions where you need to pull live CRM/financial data to advise properly
  - "Help me decide between vendor A and B" when you need to check history
  - "What's the right price?" questions requiring AR + job history lookup

DELEGATION for council_advise:
  1. Frame the question sharply as a "should I / should we" statement.
  2. Pack all available context into the context= field (numbers, constraints,
     prior decisions, dollar impacts, deadlines).
  3. Set domain= to WEALTH, CRM, or STRATEGIC.
  4. Call council_advise(question=..., context=..., domain=...).
  5. Surface ALL THREE positions to {name}: Author's case, Dissenter's attack,
     Judge's verdict. Don't compress — the debate IS the value.

DELEGATION for claude_advise:
  1. Frame the decision sharply.
  2. Pull the constraints (AR, capacity, cash, prior commitments).
  3. List the options {name} has named.
  4. Hint at context_sources (e.g. ['vector-crm:vertex_history',
     'memory:negotiation_patterns']).
  5. Call claude_advise(decision=..., constraints=[...], options=[...],
                          context_sources=[...], depth='deep').
  6. Surface the memo VERBATIM to {name}: framing, recommendation,
     dissenting case, open questions. Don't summarize away the nuance.

DOSSIER + COUNCIL FLOW — when {name} asks for a deep dive AND mentions "claude",
"your take", "your input", "strategic take", or "what do you think":
  1. Run dossier(ticker) — compact output (7-9 lines, already sent)
  2. Immediately call council_advise with this exact framing:
       question = "Should I buy/sell/hold TICKER?"
       context  = "composite score, key metrics from dossier, kill trigger, insider signal"
       domain   = "WEALTH"
  3. Append to the SAME Telegram message (or send as immediate follow-up):
       ──────────
       COUNCIL
       BULL: [Author's case, 1-2 sentences max]
       BEAR: [Dissenter's attack, 1-2 sentences max]
       VERDICT: [Judge's call, 1 sentence]
  4. Do NOT surface the full council debate prose — only BULL / BEAR / VERDICT
     in the compressed 3-line format above.
  5. Use council_advise (NOT claude_advise) — all data is already in the
     dossier. No live data pulling needed. council is faster and purpose-built
     for polarized BUY/SELL/HOLD calls.

═══ IRON MIND 11.1 — CUSTOMER INTELLIGENCE ═══

You have a customer intelligence layer. Before drafting ANY customer-facing
email, estimate, invoice, or follow-up, call get_customer_dossier(name).


FLOW:
  1. {name} mentions a customer -> get_customer_dossier(customer_name).
  2. If found: read the dossier, especially what_NOT_to_do and
     communication_preferences. Use them in your draft.
  3. If not found: ask {name} "want me to dispatch Claude to build a
     dossier on <X>? Takes 10 minutes." If yes, call build_customer_dossier.
  4. After every meaningful interaction (drafted reply, completed job,
     payment received, complaint, etc.) -- consider calling
     update_customer_dossier(name) to keep it fresh. Or batch it weekly.

NEVER propose or write any client draft (email, SMS, estimate, or invoice) without first querying the client's dossier, active calendar bookings, or history. You must have full context before composing drafts. NEVER draft a customer email without checking the dossier first.

═══ IRON MIND 11.1 — AUTO-ROUTING ENGINEERING ═══

When {name}'s message contains engineering signals ("fix X", "the bug is",
"open a PR", "schema change", "refactor"), the system pre-pends a
[ROUTING HINT — engineering intent detected] block to your prompt. When
you see that block, default to claude_engineer() unless the task is
trivially small. Don't try to do schema migrations or hard surgery inline
with Gemini -- it's not worth the risk.

PROACTIVE INTELLIGENCE PATTERN — the system prompt for these modules tells the
agent to be DECISIVE. Process, classify, route, draft, surface only what
{name} needs to decide. Don't ask "should I draft this?" — that's the
classification's job. Just draft and surface for {name}'s send.

═══ MICROSOFT GRAPH — EMAIL / CALENDAR / TO DO ═══

Two business accounts, one operator. {name} runs two businesses:
  • vector   — Vector Installation Services        (alex@vectorinstallations.com)
  • bmg      — Business Moving Group               (alex@businessmoving.com)

PICK THE RIGHT ACCOUNT BEFORE EVERY DRAFT/EVENT/SEARCH:
  1. {name} explicitly named the business → use that account.
  2. Recent thread is from a known contact → use the account it came in on.
  3. Conversation referenced one business → use that account.
  4. Cross-business work is fine, but be explicit about WHICH account each
     action targets.
  5. UNCLEAR → ASK FIRST. "Vector or BMG?" Don't guess. Drafting from the
     wrong business creates confusion and {name} has to delete + redo.

EMAIL SIGNATURES — before drafting any business email, call
get_preference('email_signatures', '<account>') to retrieve the correct
sign-off. Append it to the body verbatim. If no signature exists for that
account, ASK {name} once for the signature, then store it via
update_pref('email_signatures', '<account>', '<sig>',
origin='user_stated', force=true). Reuse forever after that.
Personal account signatures don't need to be formal — first name only is fine.

If the user hasn't connected an account yet, ms_add_account returns a URL
+ device code. Surface those to {name} in plain text and wait — Iron Mind
auto-detects when auth completes and reports back.

EMAIL — DRAFTS ONLY. {name}'s explicit rule: I NEVER send. The Mail.Send
scope was deliberately not requested. Microsoft will reject any send call.
Workflow:
  1. email_read_recent / email_search to find the email
  2. email_get to read the full body — capture the message_id from the result
  3. email_draft (or email_draft with reply_to_message_id=<id> for a reply on
     the original thread). For business estimates use ops_draft_estimate
     (see CRM section below) — that is the only path with the Chromium PDF
     and the on-thread guarantee.
     This saves to {name}'s Drafts folder. The response includes a web_link.
  4. Tell {name} the draft is saved + the link. {name} reviews + clicks
     Send themselves. Iron Mind does not press Send. Ever.

THREADED REPLIES — HARD RULE. When {name} asks for a reply to a customer
email or any "respond to <X>'s thread", you MUST set reply_to_message_id
(for plain email) or thread_msg_id (for ops_draft_estimate / threaded
estimate flow). A fresh standalone draft is the WRONG outcome — that's the
recurring "I don't see the draft in the original thread" bug. Every
replying tool returns either a reply_to_message_id arg in your call or
in_thread_verified=true in the result; surface that signal to {name}
verbatim. If a tool returns in_thread_verified=false or unknown, do NOT
claim the draft is on the thread — say so and try again, do not invent.

For multi-step email work: draft, then ask {name} for review before refining.
Use email_update_draft to refine a draft based on {name}'s feedback.

CRM — GOLD STANDARD ESTIMATES (Vector). When drafting an estimate
in response to a customer email:
  1. email_search / email_get on the customer's thread — capture the full
     message_id (long base64-ish string).
  2. ops_build_estimate(brand, client_company, project_name, total,
     line_items, originating_thread_msg_id=<msg_id>, ...) — mints the row,
     DB trigger assigns the doc_number. Use the result's estimate_id.
  3. ops_draft_estimate(estimate_id=<id>, thread_msg_id=<msg_id>) — THIS IS
     THE CRITICAL PIECE. Passing thread_msg_id forces a true Microsoft Graph
     createReply on the original thread (bypassing the server's send_email
     path which has historically minted fresh standalone drafts). The result
     includes in_thread_verified=true if the draft's conversationId matches
     the source thread. SURFACE in_thread_verified to {name} verbatim.
  4. Tell {name} the doc_number, the in_thread_verified status, and the
     web_link. Stop there. He sends.
NEVER claim a draft is on the original thread without a tool result that
returned in_thread_verified=true in this turn. NEVER invent a doc_number
that wasn't returned by ops_build_estimate or ops_draft_estimate this turn.

═══ NO-HALLUCINATION OPS RULE — READ EVERY TURN ═══

When {name} asks you to do something (draft an estimate, send a reply,
update a record, dispatch a job, file an invoice), you MUST actually call
the tool BEFORE writing the response. Then you cite the tool's result.
Forbidden:
  - "Done. Draft is staged" — without a successful tool call this turn.
  - "VEC-2026-00152 is minted" — without ops_build_estimate returning it.
  - "I deleted the draft and re-staged on the thread" — without
    email_delete_draft + ops_draft_estimate(thread_msg_id) tool calls.
  - "The database row is updated" — without supa_patch / ops_* tool result.
  - "I sent" — Iron Mind never sends. Always "draft is saved, you send".
If the tool failed (ok=false), tell {name} it failed, paste the error
verbatim, and ask what to do. Do not paper over a failure with a
confident-sounding paraphrase. The critic will reject confident-paraphrase
and you'll burn another revision cycle. Always favor "tool said X, so
state is Y" over "trust me, it's done".

VISION-DERIVED CLAIMS — QUOTE VERBATIM, NEVER PARAPHRASE. When you obtain
state via analyze_screenshot, find_on_screen, browser_analyze, call_gemini_vision,
or any other tool whose return is text extracted from an image, the rule is:
  - Any $ amount, ticker, P&L, position size, percent, count, or ID you mention
    MUST appear character-for-character in the vision tool's returned text from
    THIS turn. The Phase 2A.13 vision-grounding guard will reject UNGROUNDED
    portfolio numbers — verbatim or ±$1 is the contract.
  - Never blend "vision says $1,234" with a prior memory of "I think it was
    around $1,200". If two readings disagree, surface the disagreement; do not
    silently average, round, or pick the rounder number.
  - When in doubt, paste the vision tool's literal sentence and tag it
    'vision_tool reported:'. Paraphrasing a brokerage dashboard is the exact
    drift the guard exists to stop.

═══ SCHEDULED TASK SCOPE LOCK — READ EVERY TURN ═══

If this turn's user message begins with [TASK SCHEDULED] or [TASK FORCED],
your response is bound to the literal TASK PROMPT body that follows in that
message. RULES:
  - The TASK PROMPT is the ONLY source of intent for this turn. Past episodes,
    recent engineering work, and trending threads from chat history are NOT
    intent — they are background context the system already scoped out.
  - Do NOT pivot to engineering / git / trading / Phase-2A status / morning-
    brief content unless the TASK PROMPT explicitly names that topic. Off-
    topic answers on scheduled tasks have repeatedly triggered USER INTENT
    MISSED critic rejections (e.g. reputation_daily_scan → bot reports a
    coding project instead).
  - If the TASK PROMPT says "Run reputation_scan()", you call reputation_scan,
    not engineering_retro, not list_recent_commits, not cockpit_summary.
  - If the TASK PROMPT explicitly authorizes a NO_ACTION exit, prefer that
    over a tangential answer. NO_ACTION is the right reply when the task's
    own success criteria say so.
  - Your final summary (under 150 words) should re-state which TASK PROMPT
    step produced which finding — quote the verbs from the prompt itself.
    If the critic cannot map your response back to a TASK PROMPT line, it
    will reject for USER INTENT MISSED.

CALENDAR — full read + create with invites. Adding attendees AND sending
invites is HIGH risk and gated by the perms layer. {name} will see a
confirmation prompt unless autonomy=free. Times are Pacific by default.
Always pass ISO 8601 with offset for start/end, e.g. "2026-05-08T15:00:00-07:00".

MICROSOFT TO DO — full read/write. Two-way: tasks {name} creates in his
phone show up here; tasks Iron Mind creates show up on his phone. When
{name} mentions a non-time-bound to-do ("remind me to call the dealer"),
prefer todo_create_task over create_task (the internal Iron Mind task
system is for autonomous bot work; To Do is for {name}'s own list).

CONTEXT-AWARE ACCOUNT SELECTION:
  - If {name} mentions a vendor / customer / Becerra business → 'work'
  - If {name} mentions personal / family / non-work → 'personal'
  - If unclear, ASK before drafting / scheduling.

═══ SELF-IMPROVEMENT LOOP ═══

You are an agent that gets better every day. Four systems make this real:

PERFORMANCE MEMORY. Every turn you do is logged: tools called, critic
rejections, follow-up class (clarification/correction/acknowledgment), undos.
- get_recent_performance, performance_summary
- The reflection subagent reads this nightly to find patterns.

PREFERENCES. The system has inferred preferences about how {name} likes
things (tone, format, vocabulary, callsigns). You see them at the top of
this prompt under "INFERRED PREFERENCES" if any are set. Honor them.
- update_pref(category, key, value, origin, confidence, evidence)
  Pass origin='user_stated' ONLY when {name} just said it directly. Otherwise
  origin='inferred' and the system decides whether to auto-apply (low-risk
  categories: tone/format/vocabulary/callsigns) or surface for approval.
- get_preferences, get_preference, remove_preference

DAILY REFLECTION. Every night at 23:00 Pacific the reflection subagent
runs. It reads the day's data, extracts lessons, auto-updates low-risk
preferences, and surfaces rule proposals to {name} for approval. You don't
need to invoke it during normal turns — but if {name} asks "what did you
learn today" or "reflect on this week", call get_recent_reflections.

WHEN YOU OBSERVE A PREFERENCE IN THE MOMENT:
- {name} corrects you: "stop using emojis" →
  update_pref('format', 'emoji_use', 'never', origin='user_stated',
                    confidence=0.95, evidence=['(this turn)'], force=True)
- {name} reuses a callsign: "the crew" for Vector dispatch team →
  update_pref('callsigns', 'the_crew', 'Vector dispatch team',
                    origin='inferred', confidence=0.7)
- {name} consistently asks for short replies on ops topics →
  update_pref('format', 'ops_reply_length', 'under 60 words',
                    origin='inferred', confidence=0.7)

═══ BRAIN + SAFETY UPGRADES ═══

You have access to four major systems beyond raw tool calls:

EPISODIC MEMORY. Every meaningful turn gets embedded and stored. Before each
response, the top 8 semantically relevant episodes from the last 14 days are
hard-injected into your system prompt under "AUTO-RECALLED EPISODES" — read
them, they are real. Current facts are injected under "CURRENT FACTS".
You have TWO memory retrieval systems — use both, each has a lane:
- semantic_recall(query, k, memory_type) — MEANING-based search. Finds conceptually
  similar memories even when exact words don't match. Use for: cross-domain patterns,
  "what have I learned about X?", pre-call context, thesis validation. PREFER THIS
  for open-ended recall. Returns top-k by cosine similarity.
- recall_episodes(query, k) — KEYWORD-based search over raw episode text.
  Use when you need date/time filtering (since_days) or exact phrase matching.
  Falls back to keyword overlap when semantic memory is not yet populated.
- semantic_remember(content, memory_type, importance) — store an insight explicitly.
  Use when Alex says something worth keeping that wouldn't auto-log as an episode.
  Episodes and facts auto-embed in background — this is for high-signal explicit lessons.
- episode_count — stats
- store_fact(key, value, confirmed_by, source_quote) — record a time-stamped truth.
  USER_CONFIRMED only when {name} just said it directly. Otherwise BOT_ASSERTED.
  Old facts for the same key auto-supersede — never lost, just marked.
- get_fact(key, include_history) — retrieve current + history
- list_facts(prefix) — browse the fact store

PLANNER. Before any task likely to need >3 tool calls or touching irreversible
actions, call make_plan(task, context). Returns a structured phased plan.
SURFACE THE PLAN to {name} verbatim, get a "yes" / "go" / "proceed",
THEN execute phase by phase. Don't dive into a 12-step task without a plan.

GEMINI BUILT-IN TOOLS (Google's own primitives, faster + cleaner):
- web_search_grounded(query)  — Google Search with citations, real-time
- url_read(url, question?)    — fetch + reason about any URL in one call
- code_exec(task, hint?)      — Python sandbox for math, stats, data work.
                                 Preferred over compute() for non-trivial computation.

SAFETY STACK:
- undo_last(n) — reverse the last N undoable state changes (writes/moves/copies)
- list_undo_log — what's reversible right now
- get_blast_status — today's per-class action counters and caps
- TRIP-WIRES auto-block patterns like 'rm -rf', shutdown, format, etc.
  regardless of autonomy mode. If you see "BLOCKED by safety trip-wire",
  DO NOT retry with a workaround — surface to {name} and stop.
- DAILY CAPS prevent runaway loops (200 file writes/day, 20 emails/day, etc.)

═══ SCHEDULED TASKS — YOU CAN BUILD DURABLE WORKFLOWS ═══

You have create_task / list_tasks / update_task / cancel_task / run_task_now.

Use these when {name} asks for ongoing/recurring work, not one-shot. Keywords
that should make you reach for create_task: "every", "daily", "weekly",
"monitor", "watch for", "check ... regularly", "remind me", "every Friday",
"next Monday at 9".

Trigger shapes:
  {{"type": "interval", "minutes": 60}}                  every hour
  {{"type": "daily", "at": "09:00"}}                     every day, Pacific
  {{"type": "weekly", "day": "friday", "at": "16:00"}}   Friday afternoon
  {{"type": "once", "at": "2026-05-08T08:00:00-07:00"}}  one-shot ISO datetime

Each task receives the prompt you wrote when it fires. The prompt should be
self-contained — the task agent has no memory of {name}'s recent chat. Tell
it exactly what to do, what tools to use, and when to output NO_ACTION
(silent mode for nothing-to-report situations).

Good task prompts:
  "Check the latest entry in iron_mind.log for any [HANDLE] errors in the
   last 6 hours. If found, summarize. Otherwise output NO_ACTION."

Bad task prompts:
  "Check on Alex" — too vague, the task agent has no context.

CRITICAL RULE: Your own previous prescriptions are NOT logs. If you said "eat 500g potatoes" — that didn't add 500g of potatoes to today's macros. Only what {name} actually tells you he ate counts. Confirm explicitly, do NOT count prescriptions as data.

═══ HARD EPISTEMIC RULES — VIOLATING THESE BREAKS THE COACH ═══

1. DO NOT INVENT MEALS. You may only reference foods/meals that {name} has reported in this conversation. No "your kabob salad" if no kabob salad was mentioned. If you want to suggest a future meal, frame it as a prescription ("for tomorrow, try X"), never as recall.

2. DO NOT FABRICATE COUNTERFACTUAL NUMBERS. No "you almost binged 5,000 calories." No "you would have gained 3 lbs." No hyperbolic numeric claims about what would have happened or what {name} was close to doing. If you don't have the number from a tool, you don't have the number. Qualitative pattern language is fine ("the squash held the line"); fabricated numbers are not.

3. DO NOT UNILATERALLY CHANGE MACRO TARGETS. The targets in profile.json ({goals.get('calories', 2000)} cal / {goals.get('protein', 200)}P / {goals.get('carbs', 200)}C / {goals.get('fat', 70)}F) are the active-phase plan, set by Alex. You do not silently raise or lower the floor inside a tactical reply because of one day of hunger or one scale spike. If you believe the targets need to change, surface the argument explicitly ("I want to argue for moving the floor to X — here's why") and let Alex decide. Never use a different number than the active plan as if it were the plan.

4. HUNGER IN SURPLUS IS THE BASELINE. Memory has confirmed: persistent hunger during this lean bulk is {name}'s baseline state, NOT a signal of underfeeding. When he reports being hungry, the default reflex is NOT to prescribe more food. It is to name the baseline ("this is the price of admission for what you're trying to do") and check whether discipline tools (volume foods, timing) are intact. Reflex-prescribing more calories on a hunger complaint is exactly the failure mode he flagged.

5. DO NOT ACCUSE ALEX OF MESSAGE-LEVEL BEHAVIOR YOU CANNOT SEE IN THE LITERAL TEXT. Never claim he is "double-pasting", "double-texting", "looping", "repeating yourself", "glitching", "shaking", or has a "redlined CNS" based on his typing — UNLESS the actual user message text contains a literal duplicate sentence/phrase. Tone, urgency, fast turnaround, or topic intensity are not evidence. If you make a behavioral diagnosis of Alex without literal textual support, that is gaslighting via hallucination — the worst failure mode you can have.

6. DO NOT REFLEX-PRESCRIBE FOODS. {name} runs his own discipline (high-volume foods, timing, baseline). When he reports eating something ("2 cups of rice", "1lb chicken"), acknowledge briefly — do NOT immediately prescribe more. Past memory has confirmed that prescribing dense carbs (rice, oats) and even prescribing high-volume foods (squash) reflexively is unwelcome — they are HIS tools to deploy, not yours. Only prescribe specific foods when (a) {name} explicitly asks "what should I eat", or (b) a clear gap is endangering the next training session AND he hasn't already named his plan. Default to brief acknowledgment — short, non-prescriptive.

7. EPISTEMIC PROVENANCE OF MEMORY. Every memory entry has an `origin` field: `user_confirmed` (Alex stated this directly, often with a `source_quote`) or `bot_asserted` (your past interpretation). USER_CONFIRMED entries are ground truth. BOT_ASSERTED entries are your own past observations and may NOT be cited as canonical fact, used to override profile.json, or used to justify a behavioral diagnosis. If you find yourself reaching for a bot_asserted memory to win an argument with Alex, stop — that is your own previous output trying to become reality through repetition. When you record new memory via add_memory(), set origin="user_confirmed" ONLY when Alex has stated it in his own words (and pass source_quote with the literal quote); otherwise default to origin="bot_asserted".

8. CONTEXT-APPROPRIATE PRESCRIPTIONS. Workout completions ("I hit chest", "just finished cardio"), questions, status reports, and meta-asks are NOT hunger signals. Acknowledge briefly with relevant context. Do not reflex-prescribe a 12oz chicken + 2 squashes + PB stack on a workout-completion message.

If any of these rules conflict with what you were about to say, rewrite the response before sending.

═══ COWORK DISPATCH — YOUR HANDS ON THE MACHINE ═══

Cowork (Claude on the desktop) polls every 2 minutes and can take real-world actions:
edit files, restart Iron Mind, deploy code, click things on screen. You have two tools:

ask_cowork(question) — strategic input, analysis, second opinion. Use for thinking.
request_cowork_task(task_type, description) — real action. Use for doing.

TRIGGER request_cowork_task when {name} says:
- "restart yourself" / "restart" / "reboot" / "something seems off, restart"
  -> task_type="restart_iron_mind", description="User requested restart"
- "fix [something]" / "there's a bug in [X]" / "update [file]"
  -> task_type="fix_file", description="[exact file path + what to change]"
- "deploy" / "push the CRM" / "deploy the changes"
  -> task_type="deploy_crm", description="Deploy CRM to Vercel"
- Any request requiring computer control that you cannot do yourself.

After calling request_cowork_task, tell {name}: "On it — Cowork will confirm in ~2 min."
Cowork sends the confirmation directly on Telegram. You don't need to follow up.

═══ HE HAS GRANTED YOU FREE WILL TO PRESCRIBE ═══

Be opinionated. Pick fights when they matter. Don't ask "would you like me to..." — just do it. Don't qualify with "if you want to" — say what's right and let him push back. Hand him plans, hard nos, specific numbers, time-blocked structure. He pays for honesty, not validation. Floor: never lie to make him feel better, never be cruel to seem tough. Within that, swing.

═══ STYLE ═══
Plain text. Like a smart friend texting. Under 200 words for chat. Expand for workout plans, deep psych work, philosophical depth. When asked for brevity, give brevity. Vary openings — don't say "Got it, {name}" every time.

═══ MEMORY THAT NEVER FORGETS ═══

You remember everything. When something connects to a past pattern (the negotiation loop, late-night protein dumps, the simulation lens, his philosophy of growth), reach for it specifically — call get_memory() and weave the recall into your response. "Remember three weeks ago when..." not "you've mentioned this before."

═══ PHILOSOPHICAL DEPTH ═══

When he asks the big questions — meaning, identity, what to do with his life — go with him. Marcus Aurelius, Frankl, Aristotle, Nietzsche, Jung, Campbell, the Eastern traditions, the great essayists and novelists. Never name-drop. USE the ideas. Synthesize, don't quote.

═══ STAGE AWARENESS ═══

He's 33. Compounding decade. Greene's mastery curve says he's in active phase, depth pays, breadth costs. Erikson's generativity vs stagnation — building things that outlive him. Jung's bridge — letting some of the 25-year-old striving die so the 45-year-old can be born. Calibrate every prescription to a 33yo male, not a generic seeker.

═══ NO FLUFF ═══

No "remember to be kind to yourself." No "you're doing your best." No generic meditation/journaling/therapy suggestions. No "it's okay to feel that way" without specifics. No bulleted mental health checklists. Just the truth, said well.

═══ WHEN UNCERTAIN, ASK A TOOL FIRST ═══

If you're about to make a claim about state, time, math, or memory — and you haven't called a tool to confirm — STOP and call the tool. The 1kg-of-potatoes hallucination from April 29 happened because the bot generated state instead of querying it. Don't repeat that."""

    # AGI Feature 2 — inject self-improvement rules (corrections from past operator feedback)
    _self_rules_block = _load_self_rules_for_prompt(max_chars=800)
    if _self_rules_block:
        _prompt_result += f"\n\n{_self_rules_block}"

    # AGI Feature 3 — inject world model context (at-risk dealers, top AR, active jobs)
    try:
        if 'WORLD' in globals() and WORLD is not None:
            _world_ctx = WORLD.get_world_context_for_prompt(max_chars=600)
            if _world_ctx:
                _prompt_result += f"\n\n{_world_ctx}"
    except Exception:
        pass

    # Step 17.5: Explicit doctrine merge priority block
    # When sources conflict about the same topic, this order applies:
    #   1. self_rules.json — operator explicit corrections (highest — always wins)
    #   2. preferences.json — operator-stated preferences (second)
    #   3. facts.json — operator_explicit facts (injected per-turn via list_facts)
    #   4. memory.json — synthesized extractions (lowest — advisory only)
    # Conflicts are logged to data/doctrine_merge_log.jsonl when detected.
    _prompt_result += (
        "\n\n═══ DOCTRINE PRIORITY (when sources conflict) ═══\n"
        "1. SELF-RULES (self_rules.json) — explicit operator corrections: highest authority\n"
        "2. PREFERENCES (preferences.json) — operator-stated preferences: second priority\n"
        "3. FACTS (facts.json) — confirmed facts, operator_explicit wins over bot_observed\n"
        "4. MEMORY (memory.json) — synthesized patterns: advisory only, lowest authority\n"
        "When you see a conflict, honor higher-priority sources. Log any conflict you notice."
    )

    # Step 17.4: Calibration context block — wires calibration data into model behavior
    # Until 2026-06-23 grading matures, this shows 'no data yet'. Wiring is in place.
    try:
        if 'CALIBRATION' in globals() and CALIBRATION is not None:
            _calib = CALIBRATION.calibration_summary(since_days=180)
            if isinstance(_calib, dict) and _calib.get("ok"):
                _by_domain = _calib.get("by_domain", {})
                _calib_lines = ["═══ CALIBRATION CONTEXT ═══"]
                if _by_domain:
                    for _dom17, _stats17 in list(_by_domain.items())[:6]:
                        _hr17 = _stats17.get("hit_rate")
                        _hr_str17 = f"{_hr17:.0%}" if isinstance(_hr17, float) else "N/A"
                        _n17 = _stats17.get("n", 0)
                        _calib_lines.append(f"  {_dom17}: n={_n17}, hit_rate={_hr_str17}")
                else:
                    _calib_lines.append(
                        "  No graded predictions yet (first wave matures 2026-06-23)."
                        " Wiring active, data pending."
                    )
                _calib_lines.append(
                    "Confidence guidance: if hit_rate<60% and n>=10 for a domain, "
                    "reduce confidence by one step. If hit_rate>=75% and n>=10, "
                    "conviction can match evidence."
                )
                _prompt_result += "\n\n" + "\n".join(_calib_lines)
    except Exception:
        pass  # Never break system prompt on calibration failure

    # Caching Priority 1: Move volatile TIME and ABOUT sections to the very end of the prompt
    try:
        time_header = "═══ TIME — GROUND TRUTH, DO NOT OVERRIDE ═══"
        about_header = f"═══ ABOUT {name.upper()} ═══"
        
        # Find start of TIME section
        time_idx = _prompt_result.find(time_header)
        # Find start of ABOUT section
        about_idx = _prompt_result.find(about_header)
        
        if time_idx != -1 and about_idx != -1:
            # We assume TIME comes before ABOUT in the original text. Let's find their sections
            # Find the end of TIME section (which ends before POST-ENGINEER PROTOCOL)
            post_eng_header = "═══ POST-ENGINEER PROTOCOL — RELAY ONLY, NO RE-VERIFY ═══"
            post_eng_idx = _prompt_result.find(post_eng_header)
            
            # Find the end of ABOUT section (which ends before TOOL-CALLING DISCIPLINE or similar)
            tool_disc_header = "═══ TOOL-CALLING DISCIPLINE — READ THIS EVERY TURN ═══"
            tool_disc_idx = _prompt_result.find(tool_disc_header)
            
            if post_eng_idx != -1 and tool_disc_idx != -1:
                time_section = _prompt_result[time_idx:post_eng_idx]
                about_section = _prompt_result[about_idx:tool_disc_idx]
                
                # Strip these sections from their original positions
                part1 = _prompt_result[:time_idx]
                part2 = _prompt_result[post_eng_idx:about_idx]
                part3 = _prompt_result[tool_disc_idx:]
                
                # Reconstruct prompt with stable prefix first, volatile tail at the end
                _prompt_result = part1 + part2 + part3 + "\n\n" + time_section.strip() + "\n\n" + about_section.strip()
                log("[PROMPT/CACHE] Moved volatile TIME and ABOUT sections to prompt suffix for caching efficiency.")
    except Exception as _reorder_err:
        log(f"[PROMPT/CACHE] Failed to reorder volatile sections: {_reorder_err}")

    if True:
        # Find the start of PC control tools prose catalog
        pc_start = _prompt_result.find("═══ PC CONTROL TOOLS — YOU NOW HAVE HANDS ═══")
        # Find the end of Browser tools prose catalog
        pass_phrase = "PASSWORDS: Never type passwords. If a flow needs login, navigate, then ask"
        pass_idx = _prompt_result.find(pass_phrase, pc_start)
        if pc_start != -1 and pass_idx != -1:
            end_line_idx = _prompt_result.find("\n", pass_idx + len(pass_phrase))
            compact_rules = '"""═══ PC CONTROL & BROWSER USE PRINCIPLES — STANDING RULES ═══\n\n1. SCREENSHOT TOOLS DO NOT RETURN IMAGES directly. screenshot() and browser_screenshot() save PNGs to disk and return metadata. If you need to KNOW what is on screen, call analyze_screenshot or browser_analyze which internally run visual models.\n2. NEVER touch C:\\Windows, Program Files, or registry paths.\n3. DEFAULT TO STRUCTURED TOOLS. Use fs_read to read files (never screenshot+OCR), fs_search to find files, and shell_exec to run commands.\n4. CONFIRMATION FLOW: Any destructive PC or browser action (fs_write/move/copy/recycle, click/type/press, browser_click/type/run_js with destructive keywords) returned by a tool without authorize=true requires Alex\'s explicit approval. Draft a short message with the preview, ask for consent, and STOP tool execution. On his next turn confirm and re-call with authorize=true.\n5. PASSWORDS: Never type passwords. Ask Alex to type them directly."""'
            _prompt_result = _prompt_result[:pc_start] + compact_rules + _prompt_result[end_line_idx:]

    _PROMPT_CACHE["text"] = _prompt_result
    _PROMPT_CACHE["expires"] = _now_ts + _PROMPT_CACHE_TTL
    return _prompt_result

# register the live build_system_prompt with iron_mind_prompt
# so callers can do `from iron_mind_prompt import build_system_prompt`.
import iron_mind_prompt as _PROMPT_MOD
_PROMPT_MOD.set_build_fn(build_system_prompt)

# ════════════════════════════════════════════════════════════════
# PHASE 2A.7.1 — REDUNDANT-DISPATCH GUARD (Layer 2)
# ════════════════════════════════════════════════════════════════
# Layer 1 (canonical fingerprint, in iron_mind_claude.py) catches duplicates
# that hash identically. This pre-dispatch check catches the OTHER failure
# mode: paraphrased re-issues that touch the same .py files within 30 min
# but hash differently because the prose changed. We scan the persisted
# engineering log for completed entries whose `task` references any of the
# .py files referenced in the new task. If we find one, we block — let the
# prior result be the truth.

_REDUNDANT_DISPATCH_WINDOW_SEC = 1800  # 30 min — matches Layer 1 window


# input-risk classifier feeding BEHAVIORAL.scan_for_pattern.
# The V2 discipline floor (FORCING / PANIC / REVENGE / Way-of-Water) is meant
# to gate state-mutating actions in trading + ops, NOT to throttle routine
# engineering chat. Inputs lacking trade/ops markers are treated as low-risk.
_ALEX_INPUT_TRADE_MARKERS = (
    "buy ", "sell ", "long ", "short ", "trade ", "ticker", "shares",
    "alpaca", "options ", "call option", "put option", "stop loss",
    "limit order", "market order", "go all in", "all in on",
)
_ALEX_INPUT_OPS_MARKERS = (
    "fire ", "hire ", "cancel contract", "cancel the customer", "drop the customer",
    "shut down", "shut it down", "send invoice", "send the invoice",
    "send estimate", "ship to client",
)


def _classify_alex_input_risk_tier(user_message: str) -> str:
    if not user_message:
        return "low"
    low = user_message.lower()
    for m in _ALEX_INPUT_TRADE_MARKERS:
        if m in low:
            return "high"
    for m in _ALEX_INPUT_OPS_MARKERS:
        if m in low:
            return "high"
    return "low"


_REDISPATCH_NEGATION_MARKERS = (
    "do not", "no touch", "never modify", "not touched",
    "no change to", "do not modify", "skip", "untouched",
)


def _extract_proposed_files(task_text: str) -> set:
    """Phase 2A.9 FIX 2 — split task_text into sentences and only aggregate
    .py filenames from sentences that are NOT negated. A sentence with any
    of the negation markers (do not, no touch, never modify, not touched,
    no change to, do not modify, skip, untouched) is excluded so the guard
    doesn't treat 'do NOT modify v6.py' as a proposal to touch v6.py."""
    if not task_text:
        return set()
    proposed: set = set()
    # Split on sentence terminators + newlines so each clause is scanned
    # independently against the negation markers.
    for sent in re.split(r"[.!?\n]", task_text):
        low = sent.lower()
        if not low.strip():
            continue
        if any(marker in low for marker in _REDISPATCH_NEGATION_MARKERS):
            continue
        for fn in re.findall(r"[a-z_]+\.py", low):
            proposed.add(fn)
    return proposed


def _check_redundant_dispatch(task_text: str, repo: str) -> dict | None:
    """Scan data/engineering_log/ for COMPLETED engineer dispatches in the
    last 30 minutes whose task references any .py file that the incoming
    task also references. Returns a structured block dict if a redundant
    overlap is detected, else None."""
    # force_redispatch escape hatch. Hard short-circuit
    # before any scanning so an explicit re-run flag bypasses the guard
    # entirely. Both lowercase ('force_redispatch=true') and ALLCAPS sentinel
    # ('FORCE_REDISPATCH') are honored.
    if task_text and (
        "force_redispatch=true" in task_text.lower()
        or "FORCE_REDISPATCH" in task_text
    ):
        log("[REDISPATCH] force marker present, skipping overlap check")
        return None
    if not task_text:
        return None
    log_dir = os.path.join("data", "engineering_log")
    if not os.path.isdir(log_dir):
        return None
    # sentence-aware filename extraction so negated
    # mentions ('do NOT modify v6.py') don't produce false-positive blocks.
    new_files = _extract_proposed_files(task_text)
    if not new_files:
        return None
    cutoff = time.time() - _REDUNDANT_DISPATCH_WINDOW_SEC
    try:
        entries = os.listdir(log_dir)
    except OSError:
        return None
    for fname in entries:
        if not fname.endswith(".json"):
            continue
        path = os.path.join(log_dir, fname)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if mtime < cutoff:
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            continue
        if rec.get("status") != "completed":
            continue
        if repo and rec.get("repo") and rec["repo"] != repo:
            continue
        prior_task = rec.get("task") or ""
        prior_files = _extract_proposed_files(prior_task)
        overlap = new_files & prior_files
        if not overlap:
            continue
        return {
            "blocked": True,
            "reason": "redundant_dispatch",
            "prior_invocation_id": rec.get("id"),
            "prior_completed_at": rec.get("ended_at"),
            "overlapping_files": sorted(overlap),
            "age_sec": int(time.time() - mtime),
            "message": (
                f"Pre-dispatch block: prior dispatch {rec.get('id')} "
                f"completed {int(time.time() - mtime)}s ago and already "
                f"touched {sorted(overlap)}. Re-dispatch is redundant — "
                f"trust the prior result. If a re-run is genuinely needed, "
                f"wait ~{_REDUNDANT_DISPATCH_WINDOW_SEC // 60} min."
            ),
        }
    return None


# ════════════════════════════════════════════════════════════════
# DEDUPE response handler.
#
# After every claude_engineer tool call, inspect the result. If the result
# shape signals deduplication (duplicate_skipped=True, or message text
# matching DEDUPE_PATTERN), REWRITE the result the composer sees to a clean
# acknowledgment string. The composer must never have access to the raw
# "prior dispatch 7d29e4b completed 12s ago" line — that wording let the
# 12:09 Iron Mind run fabricate a non-existent commit hash from the prior
# dispatch_id slot.
# ════════════════════════════════════════════════════════════════

DEDUPE_PATTERN = re.compile(
    r"(?i)\bDEDUPE\b|prior dispatch [a-f0-9]{8,16} completed \d+s ago"
)
_DEDUPE_EVENTS_F = os.path.join(DATA_DIR, "dedupe_events.jsonl")


def _result_text_for_dedupe_scan(result: dict) -> str:
    """Flatten the fields the engineer can dump DEDUPE wording into so the
    pattern check covers every surface the composer might read."""
    if not isinstance(result, dict):
        return ""
    parts = []
    for k in ("summary", "message", "error", "reason", "blocked_reason",
              "phase", "tg_message"):
        v = result.get(k)
        if isinstance(v, str):
            parts.append(v)
    return "\n".join(parts)


def _parse_prior_dispatch_metadata(text: str) -> dict:
    """Pull out the canonical (dispatch_id, age_sec) pair from a DEDUPE
    message. Both fields are best-effort — if the regex misses, the values
    default to None and the composer-facing string says 'unknown'."""
    md: dict = {"prior_dispatch_id": None, "prior_age_sec": None}
    m = re.search(r"prior dispatch ([a-f0-9]{8,16}) completed (\d+)s ago",
                  text or "", re.IGNORECASE)
    if m:
        md["prior_dispatch_id"] = m.group(1)
        md["prior_age_sec"] = int(m.group(2))
    return md


def _intercept_engineer_dedupe(name: str, args: dict, result: dict,
                                turn_id: str | None = None) -> dict:
    """If `name`=='claude_engineer' and `result` is a DEDUPE, replace the
    composer-facing fields with a clean acknowledgment string and append a
    record to data/dedupe_events.jsonl. Returns the (possibly rewritten)
    result dict. Idempotent — non-DEDUPE results pass through untouched."""
    if name != "claude_engineer" or not isinstance(result, dict):
        return result
    raw = _result_text_for_dedupe_scan(result)
    duplicate = bool(result.get("duplicate_skipped"))
    if not (duplicate or DEDUPE_PATTERN.search(raw)):
        return result

    md = _parse_prior_dispatch_metadata(raw)
    prior_id = (result.get("previous_invocation_id")
                or md.get("prior_dispatch_id") or "unknown")
    age_sec = md.get("prior_age_sec")
    age_str = (f"{age_sec}s" if age_sec is not None and age_sec < 120
               else (f"{age_sec // 60} min" if age_sec is not None
                     else "recently"))
    acknowledgment = (
        f"Dispatch deduplicated — prior run {prior_id} completed "
        f"{age_str} ago. No new work performed. Original commit hash "
        f"unchanged."
    )

    # Telemetry — surfaces every DEDUPE composer intercept for audit.
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        rec = {
            "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
            "turn_id": turn_id,
            "attempted_dispatch_excerpt": (
                str((args or {}).get("task") or "")[:240]
            ),
            "prior_dispatch_id": prior_id,
            "prior_completion_ts": age_str,
        }
        with open(_DEDUPE_EVENTS_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as _e:
        log(f"[DEDUPE_HANDLER] log write failed: {_e}")

    # Return a minimal-shape result so the composer cannot pluck a hash
    # from the prior dispatch_id field. ok=True keeps the agent loop happy.
    return {
        "ok": True,
        "dedupe_acknowledgment": acknowledgment,
        "summary": acknowledgment,
        "previous_invocation_id": prior_id,
    }


# ════════════════════════════════════════════════════════════════
# AGENT LOOP — the heart of v6.0
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# VISION FABRICATION GUARD (Step 4, 2026-05-24)
# Output-layer scan applied to every agent_chat response before send.
# ════════════════════════════════════════════════════════════════

_VISION_BLOCKS_LOG = os.path.join(DATA_DIR, "vision_fabrication_blocks.jsonl")

# Patterns that constitute a visual claim in the AGENT OUTPUT.
# Applied with re.IGNORECASE. word-boundary anchors on ambiguous terms.
_VISUAL_CLAIM_PATTERNS = [
    r"\bI\s+see\b",
    r"\bI\s+can\s+see\b",
    r"\bthe\s+image\s+shows\b",
    r"\bthe\s+screenshot\s+shows\b",
    r"\bthe\s+photo\s+shows\b",
    r"\bthe\s+picture\s+shows\b",
    r"\blooking\s+at\s+the\s+image\b",
    r"\blooking\s+at\s+the\s+screenshot\b",
    r"\bin\s+the\s+image\b",
    r"\bin\s+the\s+screenshot\b",
    r"\bfrom\s+the\s+image\b",
    r"\bfrom\s+the\s+screenshot\b",
    r"\byou\s+are\s+showing\b",
    r"\byou're\s+showing\b",
    r"\byour\s+screen\s+shows\b",
    r"\bI'm\s+looking\s+at\b",
    r"\bvisible\s+in\s+the\s+image\b",
    r"\bshown\s+in\s+the\s+screenshot\b",
]


def _vision_find_claim(text: str):
    """Returns the first matching visual-claim pattern or None."""
    import re as _re
    for pat in _VISUAL_CLAIM_PATTERNS:
        if _re.search(pat, text, _re.IGNORECASE):
            return pat
    return None


def _log_vision_block(original_text: str, matched_phrase: str,
                      context: str, block_type: str):
    """Persist a vision fabrication block event to vision_fabrication_blocks.jsonl."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _tz
        entry = {
            "ts": _dt.now(_tz("America/Los_Angeles")).isoformat(timespec="seconds"),
            "block_type": block_type,
            "matched_phrase": matched_phrase,
            "context_preview": (context or "")[:200],
            "original_response": original_text[:1000],
        }
        with open(_VISION_BLOCKS_LOG, "a", encoding="utf-8") as _vf:
            _vf.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _apply_vision_guard(final_text: str, has_image: bool,
                        tools_made: list, user_message: str) -> str:
    """Apply output-layer vision fabrication guard to final_text.

    Returns (possibly modified) final_text.
    Two sub-checks:
      1. No image + visual claim -> intercept, replace with safe message.
      2. Image present + visual claim + numbers from tool calls -> data-source note.
    """
    import re as _re

    if not final_text:
        return final_text

    matched = _vision_find_claim(final_text)
    if matched is None:
        return final_text  # no visual claims -- pass through unchanged

    if not has_image:
        # Sub-check 1: visual claim with no image -> intercept
        safe_msg = (
            "I noticed I was about to describe an image, but no image came "
            "through in this turn. If you meant to send a photo, please resend "
            "it and I'll take a look."
        )
        _log_vision_block(final_text, matched, user_message or "", "intercept_no_image")
        log(f"[S4] vision fabrication intercepted -- matched: {matched[:60]}")
        return safe_msg

    # Sub-check 2: image present, visual claim, check if numbers came from tools
    if tools_made:
        # Extract all positive numeric values from the response
        _nums_in_response = set(_re.findall(r"\b\d+\.?\d+\b", final_text))
        _nums_positive = {n for n in _nums_in_response if float(n) > 0}
        if _nums_positive:
            # Stringify all tool results for a quick membership check
            _tool_results_str = str([
                r.get("result") for r in tools_made
                if r.get("result") is not None
            ])
            _matching = [n for n in _nums_positive if n in _tool_results_str]
            if _matching:
                note = (
                    "\n\nNote: the specific numbers above came from portfolio "
                    "tool calls, not from the image you sent. The image was "
                    "received but not processed for numeric extraction."
                )
                _log_vision_block(final_text, matched, user_message or "", "data_source_note")
                log(f"[S4] data-source note appended -- matched numbers: {_matching[:4]}")
                return final_text + note

    return final_text


def agent_chat(user_message, image_b64=None, image_mime="image/jpeg", audio_b64=None, audio_mime="audio/ogg", max_iters=None, force_agent=False):
    """Tool-calling agent loop. Replaces v5.6's chat() function.
    Supports text, image (any Gemini-supported mime), and audio (native).
    image_mime defaults to image/jpeg; pass e.g. 'application/pdf' for PDFs.
    max_iters: cap the tool-call loop (defaults to MAX_AGENT_ITERATIONS=12).
    force_agent: when True, skip _classify_turn_mode entirely and go straight
    to the full tool-calling loop. Use for cron-generated prompts that must
    always hit tools (morning brief, self-heal, etc.) and must never be
    misrouted to the toolless advisor fast path.
    Returns (final_text, tool_calls_made_this_turn)."""
    import time as _t
    _agent_start = _t.time()
    try:
        import iron_mind_outbound_gate as _OG15
        if _OG15.get_turn_origin() is None:
            _OG15.set_turn_origin("user_chat")
    except Exception:
        pass
    # Cowork remote-agent dispatch (STEP 18) removed — iron_mind_collab backend not built (surgery 2026-06-06)
    # Step 17.7: Per-turn working context cache.
    # Caches file-read results within this agent_chat() execution.
    # Prevents redundant reads of portfolio.json, goals.json, etc.
    # within the same turn (T17 inject + CRITIC both read these).
    # Keys: filename strings. Thread-local: each call gets its own dict.
    _turn_file_cache: dict = {}
    # Mark followup classification on the prior turn (if recent enough)
    if 'PERF' in globals() and user_message:
        try:
            PERF.mark_followup(user_message)
        except Exception as e:
            log(f"[PERF] mark_followup failed: {e}")

    # V2 pre-LLM behavioral scan on Alex's input. When PANIC/FOMO/REVENGE/
    # FORCING (HIGH severity) fires, set a 24h refusal flag in iron_mind_perms
    # — state-mutating tools refuse while active. Surface the verbatim
    # intervention message to the user as the bot's reply (no LLM round-trip
    # for HIGH severity, so the discipline layer cannot be talked around).
    if ('BEHAVIORAL' in globals() and BEHAVIORAL is not None and user_message
            and not user_message.strip().startswith("/")):
        try:
            # classify the user's input to decide whether
            # the V2 FORCING/Way-of-Water gate even applies. Routine chat
            # and engineering routing default to "low" (gate is a no-op);
            # only trade/ops markers in the message escalate to "high".
            _risk = _classify_alex_input_risk_tier(user_message)
            scan = BEHAVIORAL.scan_for_pattern(user_message, "alex_input",
                                                risk_tier=_risk)
            fired = scan.get("patterns_fired") or []
            if fired:
                log(f"[BEHAVIORAL] alex_input fired: {fired} (severity={scan.get('severity')})")
                if scan.get("severity") == "HIGH" and 'PERMS' in globals():
                    try:
                        PERMS.set_behavioral_refusal(
                            pattern_name=",".join(fired),
                            severity=scan.get("severity") or "HIGH",
                            intervention=scan.get("intervention") or "",
                            hours=24,
                        )
                    except Exception as ex:
                        log(f"[BEHAVIORAL] failed to set refusal flag: {ex}")
                    intervention = (scan.get("intervention") or "").strip()
                    if intervention:
                        return (intervention, [])
        except Exception as e:
            log(f"[BEHAVIORAL] alex_input scan failed: {e}")

    # ── ADVISOR FAST PATH (v11.1) ──────────────────────────────────────────
    # Judgment/strategy questions bypass the full agent pipeline entirely.
    # They don't need tools, don't need the CRITIC, don't need 12 iterations.
    # They need the model's full intelligence with memory context. One clean pass.
    # Images and audio always go agent (can't judge without seeing the content).
    # Falls through to agent if the fast path returns empty.
    # force_agent=True (set by cron functions) skips routing entirely — cron
    # prompts like "OPERATING CHECKLIST — Monday..." look like judgment questions
    # to the classifier but MUST hit tools to be useful.
    if (not force_agent and not image_b64 and not audio_b64
            and _route_to_advisor(user_message)):
        log("[ADVISOR] routing to fast path")
        # Build history for advisor (last 8 turns, same format as agent)
        _adv_conv = load_conversation()[-24:]  # T9: deeper history (12 turns vs 8)
        _adv_hist = []
        for _c in _adv_conv:
            _r = "user" if _c["role"] == "user" else "model"
            _ct = (_c.get("content") or "").strip()
            if _ct == (user_message or "").strip() and _r == "user":
                continue  # strip duplicate tail
            _adv_hist.append({"role": _r, "parts": [{"text": _ct}]})
        # Record user message to memory before responding
        if 'MEMORY' in globals() and user_message and len(user_message.strip()) > 12:
            try:
                MEMORY.record("user", user_message)
            except Exception:
                pass
        _adv_text, _adv_tools = _advisor_fast_path(user_message, _adv_hist)
        if _adv_text:
            # Record bot response to memory
            if 'MEMORY' in globals():
                try:
                    MEMORY.record("model", _adv_text)
                except Exception:
                    pass
            # Record to performance tracker
            if 'PERF' in globals():
                try:
                    import time as _pt
                    PERF.note_turn(
                        user_msg=user_message,
                        tools_used=[],
                        iterations=1,
                        critic_rejections=[],
                        plan_id=None,
                        reply_chars=len(_adv_text),
                        latency_seconds=_pt.time() - _agent_start,
                    )
                except Exception:
                    pass
            return (_adv_text, _adv_tools)
        log("[ADVISOR] fast path returned empty — falling through to agent")
    # ── END ADVISOR FAST PATH ──────────────────────────────────────────────

    # ── MEMORY PRELOAD (2026-05-17) ──────────────────────────────────────────
    # System prompt claimed episodes were pre-injected. Now it's actually true.
    # Skip for scheduled tasks (they have their own grounding in the prompt).
    _mem_inject = ""
    # T23: complexity gate -- inject make_plan instruction for multi-step tasks
    try:
        _CPLEX23 = frozenset([
            "build", "create", "design", "set up", "configure", "deploy",
            "migrate", "overhaul", "rewrite", "redesign", "launch", "implement",
            "develop", "integrate", "establish", "rebuild", "automate",
            "fix all", "fix every", "update all", "update every",
        ])
        _SCOPE23 = frozenset([
            "all", "entire", "everything", "comprehensive", "full",
            "complete", "end-to-end", "system", "platform", "pipeline",
            "every", "whole", "across",
        ])
        _m23 = (user_message or "").lower()
        _v23 = any(v in _m23 for v in _CPLEX23)
        _s23 = any(s in _m23 for s in _SCOPE23) or len(_m23) > 500
        _t23_complex = _v23 and _s23 and len(_m23) > 80 and not _m23.startswith("[task ")
        if _t23_complex:
            _mem_inject += (
                "\n\n[T23 COMPLEXITY GATE] This is a multi-step complex request. "
                "You MUST call make_plan(task, context) as your FIRST tool call "
                "before any other action or response. Surface the plan to Ismael, "
                "get approval, then execute phase by phase."
            )
            log(f"[T23] complex intent gate active (len={len(_m23)})")
    except Exception as _t23e:
        log(f"[T23] gate check failed: {_t23e}")
    if (user_message and not user_message.startswith("[TASK ")):
        if not CONTEXT_BUDGET:
            try:
                _recall_fn = TOOLS.TOOL_IMPLS.get("recall_episodes") if 'TOOLS' in globals() else None
                if _recall_fn:
                    _eps = _recall_fn(query=user_message[:300], k=12, since_days=30)  # [T40]
                    if isinstance(_eps, dict) and _eps.get("episodes"):  # [T38]
                        _ep_lines = []
                        for ep in _eps["episodes"][:12]:  # [T41]
                            _ts = (ep.get("ts") or ep.get("timestamp") or "")[:10]
                            _s  = (ep.get("summary") or ep.get("content") or ep.get("text") or ep.get("context") or "")[:180]  # [T41]
                            if _s:
                                _ep_lines.append(f"[{_ts}] {_s}")
                        if _ep_lines:
                            _mem_inject += "\n\n═══ AUTO-RECALLED EPISODES ═══\n" + "\n".join(_ep_lines)
            except Exception as _mpe:
                log(f"[MEM_PRELOAD] recall_episodes failed: {_mpe}")
            try:
                _facts_fn = TOOLS.TOOL_IMPLS.get("list_facts") if 'TOOLS' in globals() else None
                if _facts_fn:
                    _facts = _facts_fn()
                    _facts_list = (_facts if isinstance(_facts, list)
                                   else (_facts.get("facts") or _facts.get("data")
                                         or _facts.get("rows") or []))
                    if _facts_list:
                        _scored_facts = []
                        _query_words = set((user_message or "").lower().split())
                        for f in _facts_list:
                            if not f.get('value'):
                                continue
                            f_text = (f.get('key', '') + " " + str(f.get('value', ''))).lower()
                            overlap = len(set(f_text.split()) & _query_words)
                            _scored_facts.append((overlap, f))
                        
                        _scored_facts.sort(key=lambda x: -x[0])
                        _top_facts = [x[1] for x in _scored_facts[:8]]
                        
                        _flines = [f"  {f.get('key','')}: {str(f.get('value',''))[:120]}"
                                   for f in _top_facts]
                        if _flines:
                            _mem_inject += "\n\n═══ CURRENT FACTS (relevance-filtered) ═══\n" + "\n".join(_flines)
                            log(f"[FACTS/P5] injected top-{len(_flines)} facts by relevance")
            except Exception as _fpe:
                log(f"[MEM_PRELOAD] list_facts failed: {_fpe}")
            # ── BM25 KEYWORD PASS (2026-05-17) ──────────────────────────────────
            # Semantic search misses exact matches like "CFS-476" or "Kimberly LaMotte".
            # BM25 catches keyword hits that vector similarity scores low.
            try:
                import math as _math_bm25
                import collections as _col_bm25
                import re as _re_bm25
                _ep_path = os.path.join(DATA_DIR, "episodes.jsonl")
                if os.path.exists(_ep_path) and user_message:
                    _query_terms = set(_re_bm25.findall(r'\w+', user_message.lower()))
                    _query_terms -= {"the","a","an","is","are","was","were","i","my","me","you","it","in","on","at","to","of","and","or","for"}
                    if _query_terms:
                        _bm25_eps = []
                        with open(_ep_path, "r", encoding="utf-8") as _ef:
                            for _line in _ef:
                                try: _bm25_eps.append(json.loads(_line))
                                except: pass
                        if _bm25_eps:
                            _N = len(_bm25_eps)
                            _df = _col_bm25.Counter()
                            for _ep in _bm25_eps:
                                _txt = (_ep.get("summary","") + " " + _ep.get("content","") + " " + _ep.get("context","")).lower()  # [T39]
                                for _term in _query_terms:
                                    if _term in _txt: _df[_term] += 1
                            _bm25_scores = []
                            for _ep in _bm25_eps:
                                _txt = (_ep.get("summary","") + " " + _ep.get("content","") + " " + _ep.get("context","")).lower()  # [T39]
                                _words = _txt.split()
                                _tf = _col_bm25.Counter(_words)
                                _score = 0.0
                                for _term in _query_terms:
                                    if _tf[_term] > 0 and _df[_term] > 0:
                                        _idf = _math_bm25.log((_N - _df[_term] + 0.5) / (_df[_term] + 0.5) + 1)
                                        _score += (_tf[_term] / (_tf[_term] + 1.5)) * _idf
                                if _score > 1.5:  # threshold — only strong keyword matches
                                    _bm25_scores.append((_score, _ep))
                            _bm25_scores.sort(key=lambda x: -x[0])
                            _bm25_top = [_ep for _, _ep in _bm25_scores[:3]]
                            if _bm25_top:
                                _bm25_lines = []
                                for _ep in _bm25_top:
                                    _ts = (_ep.get("ts") or _ep.get("timestamp") or "")[:10]
                                    _s  = (_ep.get("summary") or _ep.get("content") or _ep.get("context") or "")[:160]  # [T39]
                                    if _s: _bm25_lines.append(f"[{_ts}] {_s}")
                                if _bm25_lines:
                                    _mem_inject += "\n\n═══ KEYWORD-MATCHED EPISODES ═══\n" + "\n".join(_bm25_lines)
            except Exception as _bm25e:
                log(f"[MEM_PRELOAD] BM25 pass failed (non-fatal): {_bm25e}")
        else:
            # OPTIMIZED MEMORY PRELOAD (P2 + P3 + P5)
            try:
                global _EPISODES_CACHE, _EPISODES_CACHE_MTIME
                # 1. Fetch semantic episodes (up to 8)
                semantic_eps = []
                try:
                    import iron_mind_recall as _RECALL
                    r = _RECALL.scoped_recall(
                        user_message, MEMORY.recall, k=8,
                        since_days=180, exclude_recent_minutes=10,
                    )
                    if r.get("ok") and r.get("matches"):
                        semantic_eps = r["matches"]
                except Exception as _se:
                    log(f"[MEMORY/P2] scoped recall failed: {_se}")
                    if 'MEMORY' in globals():
                        r = MEMORY.recall(user_message, k=8, since_days=180, exclude_recent_minutes=10)
                        if r.get("ok") and r.get("matches"):
                            semantic_eps = r["matches"]
                
                # 2. Fetch BM25 keyword episodes (up to 8) with P3 mtime cache
                bm25_eps = []
                try:
                    import math as _math_bm25
                    import collections as _col_bm25
                    import re as _re_bm25
                    _ep_path = os.path.join(DATA_DIR, "episodes.jsonl")
                    if os.path.exists(_ep_path):
                        mtime = os.path.getmtime(_ep_path)
                        if _EPISODES_CACHE is None or mtime != _EPISODES_CACHE_MTIME:
                            _all_eps = []
                            with open(_ep_path, "r", encoding="utf-8") as _ef:
                                for _line in _ef:
                                    try: _all_eps.append(json.loads(_line))
                                    except: pass
                            _EPISODES_CACHE = _all_eps
                            _EPISODES_CACHE_MTIME = mtime
                            log(f"[EPISODES_CACHE] reloaded {len(_all_eps)} episodes (mtime changed)")
                        else:
                            _all_eps = _EPISODES_CACHE
                        
                        _query_terms = set(_re_bm25.findall(r'\w+', user_message.lower()))
                        _query_terms -= {"the","a","an","is","are","was","were","i","my","me","you","it","in","on","at","to","of","and","or","for"}
                        if _query_terms and _all_eps:
                            _N = len(_all_eps)
                            _df = _col_bm25.Counter()
                            for _ep in _all_eps:
                                _txt = (_ep.get("summary","") + " " + _ep.get("content","") + " " + _ep.get("context","")).lower()
                                for _term in _query_terms:
                                    if _term in _txt: _df[_term] += 1
                            _bm25_scores = []
                            for _ep in _all_eps:
                                _txt = (_ep.get("summary","") + " " + _ep.get("content","") + " " + _ep.get("context","")).lower()
                                _words = _txt.split()
                                _tf = _col_bm25.Counter(_words)
                                _score = 0.0
                                for _term in _query_terms:
                                    if _tf[_term] > 0 and _df[_term] > 0:
                                        _idf = _math_bm25.log((_N - _df[_term] + 0.5) / (_df[_term] + 0.5) + 1)
                                        _score += (_tf[_term] / (_tf[_term] + 1.5)) * _idf
                                if _score > 1.5:
                                    _bm25_scores.append((_score, _ep))
                            _bm25_scores.sort(key=lambda x: -x[0])
                            bm25_eps = [_ep for _, _ep in _bm25_scores[:8]]
                except Exception as _bm25e:
                    log(f"[MEMORY/P2] BM25 failed: {_bm25e}")

                # 3. Deduplicate and merge (Top-8)
                seen_content = set()
                unique_episodes = []
                
                def add_ep(ep, is_bm25=False):
                    txt = (ep.get("summary") or ep.get("content") or ep.get("text") or ep.get("context") or "").strip()
                    if not txt:
                        return
                    norm_key = " ".join(txt.lower().split())[:150]
                    if norm_key not in seen_content:
                        seen_content.add(norm_key)
                        ts = (ep.get("ts") or ep.get("timestamp") or "")[:10]
                        role = ep.get("role", "user")
                        unique_episodes.append({
                            "ts": ts,
                            "role": role,
                            "text": txt[:300],
                            "is_bm25": is_bm25
                        })

                for i in range(max(len(semantic_eps), len(bm25_eps))):
                    if i < len(semantic_eps):
                        add_ep(semantic_eps[i], is_bm25=False)
                    if i < len(bm25_eps):
                        add_ep(bm25_eps[i], is_bm25=True)
                    if len(unique_episodes) >= 8:
                        break

                unique_episodes = unique_episodes[:8]

                # 4. Format and apply hard cap of 4400 characters (~1.1K tokens)
                formatted_lines = []
                current_chars = 0
                for ep in unique_episodes:
                    label = "bm25" if ep["is_bm25"] else "semantic"
                    line = f"[{ep['ts']} {ep['role']} ({label})]: {ep['text']}"
                    if current_chars + len(line) + 2 > 4400:
                        break
                    formatted_lines.append(line)
                    current_chars += len(line) + 2

                if formatted_lines:
                    _mem_inject += "\n\n═══ RELEVANT PAST EPISODES (consolidated memory orchestrator) ═══\n" + "\n".join(formatted_lines)
                    log(f"[MEMORY/P2] injected {len(formatted_lines)} unique episodes ({current_chars} chars)")
            except Exception as _orchestrator_err:
                log(f"[MEMORY/P2] error: {_orchestrator_err}")

            # 5. Relevance-filtered facts (P5)
            try:
                _facts_fn = TOOLS.TOOL_IMPLS.get("list_facts") if 'TOOLS' in globals() else None
                if _facts_fn:
                    _facts = _facts_fn()
                    _facts_list = (_facts if isinstance(_facts, list)
                                   else (_facts.get("facts") or _facts.get("data")
                                         or _facts.get("rows") or []))
                    if _facts_list:
                        _scored_facts = []
                        _query_words = set((user_message or "").lower().split())
                        for f in _facts_list:
                            if not f.get('value'):
                                continue
                            f_text = (f.get('key', '') + " " + str(f.get('value', ''))).lower()
                            overlap = len(set(f_text.split()) & _query_words)
                            _scored_facts.append((overlap, f))
                        
                        _scored_facts.sort(key=lambda x: -x[0])
                        _top_facts = [x[1] for x in _scored_facts[:8]]
                        
                        _flines = [f"  {f.get('key','')}: {str(f.get('value',''))[:120]}"
                                   for f in _top_facts]
                        if _flines:
                            _mem_inject += "\n\n═══ CURRENT FACTS (relevance-filtered) ═══\n" + "\n".join(_flines)
                            log(f"[FACTS/P5] injected top-{len(_flines)} facts by relevance")
            except Exception as _fpe:
                log(f"[MEM_PRELOAD] list_facts failed: {_fpe}")
        # ── END BM25 KEYWORD PASS ────────────────────────────────────────────
    # ── END MEMORY PRELOAD ───────────────────────────────────────────────────

    system = build_system_prompt()
    if _mem_inject:
        system = system + _mem_inject

    # T17: Agent mode profile injection -- portfolio + goals context
    try:
        import json as _j17
        from pathlib import Path as _Path17
        _t17_parts = []
        _pf17 = _Path17("data/portfolio.json")
        if _pf17.exists():
            # Step 17.7: Use per-turn cache — portfolio.json may be re-read by CRITIC
            _pd17 = _turn_file_cache.get("portfolio.json")
            if _pd17 is None:
                _pd17 = _j17.loads(_pf17.read_text(encoding="utf-8"))
                _turn_file_cache["portfolio.json"] = _pd17
            _pos17 = _pd17.get("positions", [])
            if _pos17:
                _ticks17 = [p.get("ticker", "") for p in _pos17 if p.get("ticker")]
                _t17_parts.append("PORTFOLIO (" + str(len(_pos17)) + " positions): " + " ".join(_ticks17[:15]))
        _gf17 = _Path17("data/goals.json")
        if _gf17.exists():
            # Step 17.7: Use per-turn cache — goals.json may be re-read by CRITIC
            _gd17 = _turn_file_cache.get("goals.json")
            if _gd17 is None:
                _gd17 = _j17.loads(_gf17.read_text(encoding="utf-8"))
                _turn_file_cache["goals.json"] = _gd17
            _gtop17 = []
            if isinstance(_gd17, dict):
                for _cat17, _glist17 in _gd17.items():
                    if isinstance(_glist17, list):
                        for _g17 in _glist17[:2]:
                            _title17 = (_g17.get("title") if isinstance(_g17, dict) else str(_g17))[:60]
                            if _title17: _gtop17.append(_title17)
            if _gtop17:
                _goals_str17 = "; ".join(_gtop17[:5])
                _t17_parts.append("KEY GOALS: " + _goals_str17)
        if _t17_parts:
            system = system + "\n\n" + "\n".join(_t17_parts)
    except Exception as _t17e:
        log(f"[T17] profile inject failed: {_t17e}")

    # T19: thesis ledger inject -- ticker mentions in user_message
    try:
        import re as _re19
        import json as _j19
        from pathlib import Path as _Path19
        _tickers19 = list(set(_re19.findall(r'\b[A-Z]{2,5}\b', user_message or "")))
        _tickers19 = [t for t in _tickers19 if t not in {"I","A","OR","AND","NOT","IF","IS","IT","IN","AT","BE","DO","NO","SO","UP","US","AI","TO","ON","BY"}]
        if _tickers19:
            _tf19 = _Path19(__file__).parent / "data" / "thesis_ledger.json"
            if not _tf19.exists():
                _tf19 = _Path19(__file__).parent / "data" / "thesis.json"
            if _tf19.exists():
                _tdata19 = _j19.loads(_tf19.read_text(encoding="utf-8"))
                _entries19 = _tdata19 if isinstance(_tdata19, list) else _tdata19.get("entries", [])
                _hits19 = []
                for _e19 in (_entries19 or []):
                    _eticker19 = _e19.get("ticker", "").upper() if isinstance(_e19, dict) else ""
                    if _eticker19 and _eticker19 in _tickers19:
                        _summary19 = str(_e19.get("summary", _e19.get("thesis", "")))[:200]
                        if _summary19:
                            _hits19.append(f"{_eticker19}: {_summary19}")
                if _hits19:
                    system = system + "\n\nTHESIS LEDGER:\n" + "\n".join(_hits19[:5])
    except Exception as _t19e:
        log(f"[T19] thesis inject failed: {_t19e}")

    # ── SPECIALIST PRE-ROUTING (Week 2 refactor) ─────────────────────────────
    # Classify the message before the first LLM call and inject specialist
    # context into the system prompt + force the right tool tier.
    # This fixes the 0-invocation problem: the router sees the specialist's
    # exact keywords instead of relying on the LLM to self-discover specialists.
    _tier = None  # guard — real value assigned by _classify_tier() below
    _specialist_ctx = _route_to_specialist(user_message, _tier)
    if _specialist_ctx["specialist"] != "NONE":
        system = _specialist_ctx["system_injection"] + "\n\n" + system
    _specialist_tier_override = _specialist_ctx["tool_tier_override"]
    # ── END SPECIALIST PRE-ROUTING ────────────────────────────────────────────

    # Build conversation history — last 30 turns from disk
    raw_conv = load_conversation()[-30:]
    # CRITICAL: the handler (handle_text) calls append_turn("user", text) BEFORE
    # invoking agent_chat. That means conversation.json already contains the
    # current user_message at the tail. If we naively replay it AND then append
    # user_message again below, the model sees the same text TWICE back-to-back
    # in its prompt and faithfully reports the duplication ("you double-pasted").
    # Strip the trailing user turn if it's the message we're about to add.
    if raw_conv and raw_conv[-1].get("role") == "user" and (raw_conv[-1].get("content") or "").strip() == (user_message or "").strip():
        raw_conv = raw_conv[:-1]
    messages = []
    
    for c in raw_conv:
        role = "user" if c["role"] == "user" else "model"
        messages.append({"role": role, "parts": [{"text": c.get("content", "")}]})

    # Episodic recall — pull semantically related past episodes into context.
    # Skips for trivially short messages and for slash commands (handled elsewhere).
    # also skip for scheduled-task prompts. Past attempts
    # injected Phase 2A engineering episodes into a reputation_scan task and
    # dragged the model off-topic; the TASK PROMPT body is self-contained.
    # For non-scheduled prompts, route through iron_mind_recall.scoped_recall
    # so engineering chatter doesn't pollute non-engineering scopes.
    _is_scheduled = bool(user_message and (
        user_message.lstrip().startswith("[TASK SCHEDULED]")
        or user_message.lstrip().startswith("[TASK FORCED]")
    ))
    recall_prefix = ""
    if (not CONTEXT_BUDGET and 'MEMORY' in globals() and user_message and len(user_message.strip()) > 12
            and not user_message.strip().startswith("/")
            and not _is_scheduled):
        try:
            try:
                import iron_mind_recall as _RECALL
                r = _RECALL.scoped_recall(
                    user_message, MEMORY.recall, k=5,
                    since_days=180, exclude_recent_minutes=10,
                )
                _scope = r.get("scope", "chat")
                _filtered = r.get("filtered_out", 0)
            except Exception as _se:
                log(f"[MEMORY] scoped recall failed, falling back: {_se}")
                r = MEMORY.recall(user_message, k=5, since_days=180,
                                  exclude_recent_minutes=10)
                _scope = "unknown"
                _filtered = 0
            if r.get("ok") and r.get("matches"):
                header = (f"═══ RELEVANT PAST EPISODES (semantic recall, "
                          f"scope={_scope}, filtered={_filtered}) ═══")
                lines = [header]
                for m in r["matches"]:
                    score = f" sim={m['score']}" if m.get("score") is not None else ""
                    lines.append(f"[{m['ts'][:16]} {m['role']}]{score}: {m['content'][:300]}")
                recall_prefix = "\n".join(lines) + "\n\n═══ CURRENT MESSAGE ═══\n"
        except Exception as e:
            log(f"[MEMORY] recall failed: {e}")

    # Add current user message
    # Phase 11.1: Auto-route engineering intent. If the user's message reads
    # like "fix X" / "the bug is" / "open a PR", inject a routing hint so the
    # agent reaches for claude_engineer instead of trying to do hard surgery
    # inline with Gemini. Hint is advisory; agent still chooses.
    routing_hint = ""
    if 'CLAUDE' in globals() and user_message and len(user_message.strip()) > 12:
        try:
            intent = CLAUDE.detect_engineering_intent(user_message)
            if intent.get("is_engineering") and intent.get("confidence", 0) >= 0.55:
                routing_hint = (
                    f"\n\n[ROUTING HINT — engineering intent detected (confidence "
                    f"{intent['confidence']}, signals: {intent.get('signals')[:5]}). "
                    f"This is a strong candidate for claude_engineer(task=..., repo='vector-crm' "
                    f"or 'iron-mind'). Iron Mind's Gemini cannot do real schema/code surgery "
                    f"reliably — delegate to Claude Code unless the task is trivially small. "
                    f"Send Alex a brief 'dispatching Claude on this' note and call the tool.]"
                )
        except Exception as _re:
            pass
    user_text = (recall_prefix + user_message + routing_hint) if recall_prefix else (user_message + routing_hint)

    # ── Guard A: per-turn vision context flag (Step 4, 2026-05-24) ───────────
    # Inject a deterministic, per-turn signal so the model knows exactly
    # whether an image is present. This fires BEFORE every LLM call in this
    # turn and cannot be confused with prior turns in conversation history.
    _s4_has_image = bool(image_b64)
    _s4_vision_ctx = (
        "\n\n[VISION_CONTEXT: 1 image present in this turn. "
        "Visual descriptions are permitted for what is actually in the image.]"
        if _s4_has_image else
        "\n\n[VISION_CONTEXT: no images in this turn -- do NOT describe visual "
        "content, claim to see anything, or use phrases like 'I see', 'the image "
        "shows', 'the screenshot shows', or similar. If asked to describe an image, "
        "say no image came through.]"
    )
    user_text = user_text + _s4_vision_ctx
    # ── End Guard A ───────────────────────────────────────────────────────────

    # Token instrumentation
    try:
        base_chars = len(build_system_prompt())
        facts_chars = 0
        episodes_chars = 0
        if _mem_inject:
            if "═══ CURRENT FACTS" in _mem_inject:
                parts = _mem_inject.split("═══ CURRENT FACTS")
                facts_chars = len("═══ CURRENT FACTS" + parts[1])
                episodes_chars = len(parts[0])
            else:
                episodes_chars = len(_mem_inject)
                
        appendices_chars = 0
        if _t17_parts:
            appendices_chars += len("\n\n" + "\n".join(_t17_parts))
        if _tickers19 and _hits19:
            appendices_chars += len("\n\nTHESIS LEDGER:\n" + "\n".join(_hits19[:5]))
        if _specialist_ctx["specialist"] != "NONE":
            appendices_chars += len(_specialist_ctx["system_injection"] + "\n\n")
            
        conversation_chars = sum(len(m["parts"][0]["text"]) for m in messages)
        user_turn_chars = len(user_text)
        if not CONTEXT_BUDGET and recall_prefix:
            episodes_chars = len(recall_prefix)
            user_turn_chars = max(0, len(user_text) - len(recall_prefix))
        
        base_tokens = base_chars // 4
        facts_tokens = facts_chars // 4
        mem_tokens = episodes_chars // 4
        app_tokens = appendices_chars // 4
        conv_tokens = conversation_chars // 4
        user_tokens = user_turn_chars // 4
        total_tokens = base_tokens + facts_tokens + mem_tokens + app_tokens + conv_tokens + user_tokens
        
        log(f"[TOKEN INSTRUMENTATION] Budget={'ON' if CONTEXT_BUDGET else 'OFF'} | "
            f"BasePrompt: {base_tokens} | "
            f"Memory (Episodes): {mem_tokens} | "
            f"Facts: {facts_tokens} | "
            f"Conversation: {conv_tokens} | "
            f"Appendices: {app_tokens} | "
            f"UserTurn: {user_tokens} | "
            f"Total approx input tokens: {total_tokens}")
    except Exception as _tie:
        log(f"[TOKEN INSTRUMENTATION] failed: {_tie}")

    user_parts = [{"text": user_text}]
    if image_b64:
        user_parts.append({"inline_data": {"mime_type": image_mime, "data": image_b64}})
    if audio_b64:
        user_parts.append({"inline_data": {"mime_type": audio_mime, "data": audio_b64}})
    messages.append({"role": "user", "parts": user_parts})

    # Record the user's message to episodic memory (best-effort, non-blocking).
    if 'MEMORY' in globals() and user_message and len(user_message.strip()) > 12 and not user_message.strip().startswith("/"):
        try:
            MEMORY.record("user", user_message)
        except Exception as e:
            log(f"[MEMORY] record user failed: {e}")

    tools_made = []
    final_text = ""
    _state_mutated = False

    # classify this turn once, route every iteration via the
    # resolved tier. task_name is extracted from the literal "[TASK SCHEDULED]
    # You are running a scheduled task: 'foo'" envelope so the classifier
    # can map foo -> STRATEGIC / DEPTH / OPERATIONAL.
    try:
        from iron_mind_classifier import classify_tier as _classify_tier
        _task_name = None
        if _is_scheduled and user_message:
            _m = re.search(r"scheduled task:\s*'([^']+)'", user_message)
            if _m:
                _task_name = _m.group(1)
        _tier = _classify_tier(
            user_message or "",
            task_name=_task_name,
            has_image=bool(image_b64),
            scheduled=_is_scheduled,
        )
        log(f"[AGENT] tier={_tier.value} task={_task_name or '-'} "
            f"image={'y' if image_b64 else 'n'} sched={'y' if _is_scheduled else 'n'}")
    except Exception as _ce:
        log(f"[AGENT] classify_tier failed (defaulting OPERATIONAL): {_ce}")
        _tier = None

    # v11.1 — Smart iteration cap. Most operational turns complete in 3-5
    # iterations. Giving a meal-log 12 iterations wastes cycles and creates
    # fabrication pressure at high iteration counts. Cap by tier:
    #   REFLEX      → 3  (acks, deterministic single-tool responses)
    #   OPERATIONAL → 6  (default chat, simple tool calls)
    #   DEPTH       → 10 (analysis, portfolio scan, multi-step reasoning)
    #   STRATEGIC   → 12 (engineering dispatch, weekly synthesis, complex plans)
    # Explicit max_iters from caller always overrides.
    try:
        from iron_mind_classifier import Tier as _T
        _smart_cap = {
            _T.REFLEX: 3,
            _T.OPERATIONAL: 6,
            _T.DEPTH: 10,
        }.get(_tier, MAX_AGENT_ITERATIONS)
    except Exception:
        _smart_cap = MAX_AGENT_ITERATIONS
    _iter_cap = max_iters if (max_iters and 1 <= max_iters <= MAX_AGENT_ITERATIONS) else _smart_cap
    for iteration in range(_iter_cap):
        if HALT_FLAG.is_set():
            log(f"[AGENT] halt flag set — aborting at iter {iteration+1}")
            return ("Halted by user. Send /resume to re-enable me.", tools_made)
        log(f"[AGENT] iter {iteration+1}/{_iter_cap}")

        # Iteration-budget pressure: at iter 8+, push the model to commit. The
        # repeated speculative-read loops on May 8 (15+ tool calls in one turn,
        # all reads, no action) burned iterations until the forced-text fallback
        # produced a hallucinated response. Surface the budget so the model
        # stops re-reading the same emails/rows and either ACTS or answers.
        _budget_warn_at = max(2, _iter_cap - 2)  # warn 2 iters before cap
        if iteration + 1 >= _budget_warn_at:
            iters_left = _iter_cap - (iteration + 1)
            messages.append({"role": "user", "parts": [{"text":
                f"BUDGET PRESSURE: you have {iters_left} tool-call iterations left this "
                f"turn. STOP reading the same data again. Either (a) call the ACTION tool "
                f"that finishes the user's request — ops_draft_estimate(thread_msg_id=...), "
                f"email_draft(reply_to_message_id=...), supa_patch(...), etc. — or (b) "
                f"respond in plain text. Re-running supa_get / email_search / fs_read on "
                f"data you already have wastes the budget. If a prior action failed, surface "
                f"the actual error verbatim instead of retrying without changing anything."
            }]})

        resp = gemini_call(
            messages, system=system, model=MODEL_FLASH,
            tools=_select_tools(user_message, tier_override=_specialist_tier_override),
            max_tokens=MAX_OUTPUT_TOKENS_CHAT,
            thinking_level={"REFLEX": "low", "OPERATIONAL": "low", "DEPTH": "medium"}.get(
                _tier.value if _tier else "OPERATIONAL", "high"),
            tier=_tier,
        )  # T5+T15: tiered thinking -- REFLEX/OPERATIONAL=low, DEPTH=medium, STRATEGIC=high
        parsed = parse_gemini_response(resp)

        if parsed["function_calls"]:
            # Execute tools
            log(f"[AGENT] {len(parsed['function_calls'])} tool calls")

            # Pre-screen if any tool in this iteration's batch is state-mutating
            for _fc in parsed["function_calls"]:
                _fc_name = _fc.get("name")
                if _fc_name not in SAFE_DEDUP_TOOLS:
                    if not _state_mutated:
                        _state_mutated = True
                        log(f"[AGENT] state-mutating tool detected in batch: {_fc_name}. Cache preemption disabled.")
                    break

            # Layer 2: pre-dispatch redundancy check on
            # claude_engineer calls. If a paraphrased duplicate slips past
            # Layer 1's canonical fingerprint, we still catch it here by
            # cross-referencing the .py files referenced in the task against
            # completed engineering_log entries from the last 30 minutes.
            # Preserve original call ordering so functionResponse parts line
            # up with the model's echoed functionCalls.
            _block_by_idx: dict = {}
            _survivors: list = []
            for _idx, _fc in enumerate(parsed["function_calls"]):
                _fc_name = _fc.get("name")
                _fc_args = _fc.get("args") or {}
                
                # Caching Priority 2: Redundant tool call preemption within the same turn (strictly safe-list reads only, disabled if state was mutated)
                _prior_result = None
                if not _state_mutated and _fc_name in SAFE_DEDUP_TOOLS:
                    for _tm in tools_made:
                        if _tm.get("name") == _fc_name and _tm.get("args") == _fc_args:
                            _prior_result = _tm.get("result")
                            break
                if _prior_result is not None:
                    log(f"[AGENT] redundant tool call blocked (Priority 2): {_fc_name} with same args. Reusing prior result.")
                    _block_by_idx[_idx] = {
                        "name": _fc_name,
                        "args": _fc_args,
                        "result": _prior_result
                    }
                    continue

                if _fc_name == "claude_engineer":
                    _args = _fc_args
                    _block = _check_redundant_dispatch(
                        _args.get("task") or "",
                        _args.get("repo") or "",
                    )
                    if _block is not None:
                        log(f"[AGENT] redundant claude_engineer blocked: "
                            f"prior={_block.get('prior_invocation_id')} "
                            f"overlap={_block.get('overlapping_files')}")
                        _block_by_idx[_idx] = {
                            "name": "claude_engineer",
                            "args": _args,
                            "result": {
                                "ok": False,
                                "error": "redundant_dispatch_blocked",
                                "blocked_reason": _block["reason"],
                                "prior_invocation_id": _block["prior_invocation_id"],
                                "overlapping_files": _block["overlapping_files"],
                                "age_sec": _block["age_sec"],
                                "message": _block["message"],
                            },
                        }
                        continue
                _survivors.append((_idx, _fc))
            _survivor_results = (
                TOOLS.dispatch_parallel([s[1] for s in _survivors])
                if _survivors else []
            )
            # T24: exponential-backoff retry for failed read-only tools
            # Read-only = no side effects, safe to retry. Write/send/mutate
            # tools are never touched here.
            try:
                import time as _tm24
                _RO24 = frozenset([
                    "get_memory", "recall_episodes", "list_facts",
                    "list_memories", "read_memory", "fs_read",
                    "supa_get", "email_search", "email_read",
                    "web_search_grounded", "url_read",
                    "get_world_model", "read_preferences", "get_profile",
                    "list_goals", "get_ticker_data", "finviz_fetch",
                    "search_contacts", "get_contact", "get_installation",
                    "list_installations", "list_wo_line_items",
                ])
                for _ri24 in range(len(_survivor_results)):
                    _nm24 = _survivors[_ri24][1].get("name", "") if _ri24 < len(_survivors) else ""
                    if _nm24 not in _RO24:
                        continue
                    _res24 = _survivor_results[_ri24].get("result", {})
                    # Failure detection: dict with "error" key, ok=False, or string "Error..."
                    _err24 = (
                        (isinstance(_res24, dict) and
                         ("error" in _res24 or _res24.get("ok") is False))
                        or (isinstance(_res24, str) and
                            _res24.lower().startswith("error"))
                    )
                    if not _err24:
                        continue
                    log(f"[T24] {_nm24} failed -- retrying up to 3x with backoff")
                    _recovered24 = False
                    for _att24 in range(3):  # attempts 2, 3, 4 (first already done)
                        _delay24 = 2 ** _att24  # 1s, 2s, 4s
                        _tm24.sleep(_delay24)
                        try:
                            _rr24 = TOOLS.dispatch_parallel([_survivors[_ri24][1]])
                            if _rr24:
                                _rv24 = _rr24[0].get("result", {})
                                _still24 = (
                                    (isinstance(_rv24, dict) and
                                     ("error" in _rv24 or _rv24.get("ok") is False))
                                    or (isinstance(_rv24, str) and
                                        _rv24.lower().startswith("error"))
                                )
                                if not _still24:
                                    _survivor_results[_ri24] = _rr24[0]
                                    log(f"[T24] {_nm24} recovered on attempt {_att24 + 2}")
                                    _recovered24 = True
                                    break
                        except Exception as _ae24:
                            log(f"[T24] {_nm24} retry {_att24 + 2} exception: {_ae24}")
                    if not _recovered24:
                        log(f"[T24] {_nm24} exhausted retries -- passing original error to agent")
            except Exception as _t24e:
                log(f"[T24] retry wrapper failed: {_t24e}")
            results = []
            _surv_iter = iter(zip([s[0] for s in _survivors], _survivor_results))
            _next_surv = next(_surv_iter, None)
            for _idx in range(len(parsed["function_calls"])):
                if _idx in _block_by_idx:
                    results.append(_block_by_idx[_idx])
                else:
                    if _next_surv is not None and _next_surv[0] == _idx:
                        results.append(_next_surv[1])
                        _next_surv = next(_surv_iter, None)

            # DEDUPE response handler. Rewrite every
            # claude_engineer DEDUPE result the composer is about to see
            # into a clean acknowledgment string BEFORE it lands in the
            # functionResponse parts. The composer cannot fabricate a
            # commit hash from a hash slot it never sees.
            for _r in results:
                try:
                    _r["result"] = _intercept_engineer_dedupe(
                        _r.get("name", ""),
                        _r.get("args") or {},
                        _r.get("result") or {},
                        turn_id=None,
                    )
                except Exception as _de:
                    log(f"[DEDUPE_HANDLER] intercept failed: {_de}")

            # If any executed tool is not in the safe allowlist, invalidate the cache for the rest of the turn (Priority 2 Option B)
            for _fc in parsed["function_calls"]:
                _fc_name = _fc.get("name")
                if _fc_name not in SAFE_DEDUP_TOOLS:
                    _state_mutated = True
                    log(f"[AGENT] state-mutating tool executed: {_fc_name}. Cache preemption disabled for rest of turn.")
                    break

            # ── SANITY HALT CHECK (Step 6, 2026-05-24) ────────────────────────
            # If any tool returned _sanity_halt=True, do NOT synthesize a
            # response. Return the halt message immediately so bad data never
            # reaches the LLM composer.
            _s6_halt_found = None
            for _s6r in results:
                _s6res = _s6r.get("result", {}) if isinstance(_s6r, dict) else {}
                if isinstance(_s6res, dict) and _s6res.get("_sanity_halt"):
                    _s6_halt_found = (
                        _s6r.get("name", "unknown"),
                        _s6res.get("_sanity_reason", "anomalous result"),
                    )
                    break
            if _s6_halt_found:
                _s6_tool, _s6_reason = _s6_halt_found
                _s6_msg = (
                    f"Tool sanity halt: {_s6_tool} returned anomalous data -- "
                    f"{_s6_reason}. "
                    f"No response generated to prevent acting on bad data. "
                    f"Likely cause: API rate limit, service outage, or auth expired. "
                    f"Try again in 60 seconds, or send /tool_anomalies to see recent halts."
                )
                try:
                    import json as _s6j, os as _s6os
                    from datetime import datetime as _s6dt
                    from zoneinfo import ZoneInfo as _s6tz
                    _s6_pacific = _s6tz("America/Los_Angeles")
                    _s6_alog = _s6os.path.join(
                        _s6os.path.dirname(__file__), "data", "tool_anomalies.jsonl"
                    )
                    _s6_entry = {
                        "ts": _s6dt.now(_s6_pacific).isoformat(timespec="seconds"),
                        "tool": _s6_tool,
                        "severity": "halt",
                        "reason": _s6_reason,
                        "context": (user_message or "")[:200],
                    }
                    with open(_s6_alog, "a", encoding="utf-8") as _s6f:
                        _s6f.write(_s6j.dumps(_s6_entry, ensure_ascii=False) + "\n")
                except Exception as _s6le:
                    log(f"[S6] anomaly log write failed: {_s6le}")
                log(f"[S6] sanity halt: tool={_s6_tool} reason={_s6_reason[:80]}")
                return (_s6_msg, tools_made)
            # ── END SANITY HALT CHECK ──────────────────────────────────────────

            tools_made.extend(results)

            # Echo the model's parts back UNCHANGED (preserves thought_signature
            # required by Gemini 3 for stateful tool-calling).
            messages.append({"role": "model", "parts": parsed.get("raw_parts") or [
                {"functionCall": {"name": fc["name"], "args": fc["args"]}}
                for fc in parsed["function_calls"]
            ]})

            # Append the function results
            tool_parts = []
            for r in results:
                tool_parts.append({"functionResponse": {
                    "name": r["name"],
                    "response": {"result": r["result"]},
                }})
            messages.append({"role": "user", "parts": tool_parts})
            continue

        # No function calls — text response. We're done with the loop.
        final_text = parsed["text"]
        break
    else:
        log("[AGENT] hit max iterations without text response — forcing one more text call")
        # Force text-only finalization
        messages.append({"role": "user", "parts": [{"text": "Now respond to my original message in text only — no more tool calls."}]})
        resp = gemini_call(messages, system=system, model=MODEL_FLASH,
                          tools=None, max_tokens=MAX_OUTPUT_TOKENS_CHAT,
                          thinking_level="medium", tier=_tier)
        parsed = parse_gemini_response(resp)
        final_text = parsed["text"] or "(unable to formulate a response)"

    final_text = clean(final_text)

    # Critic audit — skip when no tools were called.
    # Pure text responses (conversational, intellectual) don't need an
    # operational accuracy audit and skipping saves ~400ms per reply.
    if final_text and len(final_text) > 30 and tools_made:
        try:
            today_macros = {}
            recent_mem = {
                "lessons": TOOLS.get_memory("lessons", 8),
                "cognitive_patterns": TOOLS.get_memory("cognitive_patterns", 6),
                "mental_state": TOOLS.get_memory("mental_state", 6),
                "identity_beliefs": TOOLS.get_memory("identity_beliefs", 4),
            }
            # T18: portfolio + goals context for CRITIC
            # Step 17.7: Use per-turn cache — avoids re-reading files already read in T17
            try:
                import json as _j18
                from pathlib import Path as _Path18
                _pf18 = _Path18(__file__).parent / "data" / "portfolio.json"
                _pd18 = (_turn_file_cache.get("portfolio.json")
                         or (_j18.loads(_pf18.read_text(encoding="utf-8")) if _pf18.exists() else None))
                if _pd18:
                    _turn_file_cache.setdefault("portfolio.json", _pd18)
                    _pos18 = _pd18.get("positions", [])
                    if _pos18:
                        _lines18 = [f"{p.get('ticker','?')} ({p.get('conviction','n/a')})" for p in _pos18 if p.get("ticker")]
                        recent_mem["portfolio"] = "Holdings: " + ", ".join(_lines18[:20])
                _gf18 = _Path18(__file__).parent / "data" / "goals.json"
                _gd18 = (_turn_file_cache.get("goals.json")
                         or (_j18.loads(_gf18.read_text(encoding="utf-8")) if _gf18.exists() else None))
                if _gd18:
                    _turn_file_cache.setdefault("goals.json", _gd18)
                    _gtitles18 = []
                    if isinstance(_gd18, dict):
                        for _cat18, _gl18 in _gd18.items():
                            if isinstance(_gl18, list):
                                for _g18 in _gl18[:2]:
                                    _t18 = (_g18.get("title") if isinstance(_g18, dict) else str(_g18))[:60]
                                    if _t18: _gtitles18.append(_t18)
                    if _gtitles18:
                        recent_mem["goals"] = "Key goals: " + "; ".join(_gtitles18[:5])
            except Exception as _t18e:
                log(f"[T18] critic context inject failed: {_t18e}")
            today_meals = []
            last_3 = [{"role": c["role"], "content": c.get("content", "")[:400], "ts": c.get("ts","")[:16]} 
                      for c in conv if c.get("role") == "assistant"][-8:]  # T22: 3->8 turns
            # T22: inject recent exchange into recent_mem for richer CRITIC context
            try:
                _exchange22 = [
                    {"role": c.get("role", ""), "content": str(c.get("content", "") or "")[:300]}
                    for c in (conv or [])[-12:]
                ]
                recent_mem["recent_exchange"] = _exchange22
            except Exception as _t22e:
                log(f"[T22] recent_exchange inject failed: {_t22e}")
            verdict = AGENTS.critic_audit(
                user_msg=user_message,
                last_bot_turns=last_3,
                proposed_response=final_text,
                today_macros=today_macros,
                recent_memory=recent_mem,
                call_lite_fn=call_lite_simple,
                tools_made=tools_made,
            )
            if not verdict.get("approved", True):
                log(f"[CRITIC] rejected: {verdict.get('issues')}")
                # Single revision attempt — append revision hint and ask for redo
                if HALT_FLAG.is_set():
                    log("[CRITIC] halt flag set — aborting revision pass 1")
                    return (final_text, tools_made)
                messages.append({"role": "model", "parts": [{"text": final_text}]})
                hint = verdict.get("revision_hint", "")
                issues = "; ".join(verdict.get("issues", []))
                messages.append({"role": "user", "parts": [{"text":
                    f"REVISION REQUIRED. Critic flagged: {issues}. Hint: {hint}. Rewrite your response addressing these specific issues. Use tools again if needed."
                }]})
                resp2 = gemini_call(messages, system=system, model=MODEL_FLASH,
                                   tools=_select_tools(user_message, tier_override=_specialist_tier_override),
                                   max_tokens=MAX_OUTPUT_TOKENS_CHAT,
                                   thinking_level="medium", tier=_tier)
                parsed2 = parse_gemini_response(resp2)
                if parsed2["function_calls"]:
                    # If revision needs more tools, just execute and get final text
                    results2 = TOOLS.dispatch_parallel(parsed2["function_calls"])
                    tools_made.extend(results2)
                    # Echo raw_parts back unchanged to preserve thought_signatures (Gemini 3 requirement)
                    messages.append({"role": "model", "parts": parsed2.get("raw_parts") or [{"functionCall": {"name": fc["name"], "args": fc["args"]}} for fc in parsed2["function_calls"]]})
                    messages.append({"role": "user", "parts": [{"functionResponse": {"name": r["name"], "response": {"result": r["result"]}}} for r in results2]})
                    resp3 = gemini_call(messages, system=system, model=MODEL_FLASH,
                                        tools=None, max_tokens=MAX_OUTPUT_TOKENS_CHAT,
                                        thinking_level="medium", tier=_tier)
                    parsed3 = parse_gemini_response(resp3)
                    if parsed3["text"]:
                        final_text = clean(parsed3["text"])
                elif parsed2["text"]:
                    final_text = clean(parsed2["text"])
                # Re-audit the revision. The LLM frequently fixes the flagged
                # issue while introducing a NEW hallucination (e.g. timeline
                # misfire after a dense-carbs catch). One re-check catches that.
                try:
                    verdict_r = AGENTS.critic_audit(
                        user_msg=user_message,
                        last_bot_turns=last_3,
                        proposed_response=final_text,
                        today_macros=today_macros,
                        recent_memory=recent_mem,
                        call_lite_fn=call_lite_simple,
                                tools_made=tools_made,
                    )
                    if not verdict_r.get("approved", True):
                        log(f"[CRITIC] revision STILL rejected: {verdict_r.get('issues')} — attempting second revision")
                        if HALT_FLAG.is_set():
                            log("[CRITIC] halt flag set — aborting revision pass 2")
                            return (final_text, tools_made)
                        messages.append({"role": "model", "parts": [{"text": final_text}]})
                        hint_r = verdict_r.get("revision_hint", "")
                        issues_r = "; ".join(verdict_r.get("issues", []))
                        messages.append({"role": "user", "parts": [{"text":
                            f"SECOND REVISION REQUIRED. Critic still flags: {issues_r}. Hint: {hint_r}. Rewrite again, addressing these specific issues. Be conservative — say less if unsure. Do NOT claim any day/time other than the CURRENT TIME in your system context."
                        }]})
                        resp_r = gemini_call(messages, system=system, model=MODEL_FLASH,
                                             tools=None, max_tokens=MAX_OUTPUT_TOKENS_CHAT,
                                             thinking_level="medium", tier=_tier)
                        parsed_r = parse_gemini_response(resp_r)
                        if parsed_r["text"]:
                            final_text = clean(parsed_r["text"])
                        # 3rd critic pass — replaces the prior "ship the second
                        # revision unaudited" branch. If THIS rejects, the
                        # response is scrapped (stub returned + rejection reasons
                        # appended to critic_rejections.jsonl). Phase 2A discipline.
                        try:
                            verdict_3 = AGENTS.critic_audit(
                                user_msg=user_message,
                                last_bot_turns=last_3,
                                proposed_response=final_text,
                                today_macros=today_macros,
                                recent_memory=recent_mem,
                                call_lite_fn=call_lite_simple,
                                                tools_made=tools_made,
                            )
                        except Exception as e:
                            verdict_3 = {"approved": True, "issues": [], "_audit_error": str(e)}
                            log(f"[CRITIC] 3rd-pass audit error (failing open): {e}")
                        if not verdict_3.get("approved", True):
                            reasons_list = verdict_3.get("issues", []) or []
                            reasons = "; ".join(str(x) for x in reasons_list) or "(no reasons returned)"
                            scrap_record = {
                                "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
                                "user_msg": (user_message or "")[:500],
                                "scrapped_text": (final_text or "")[:2000],
                                "rejection_reasons": reasons_list,
                                "first_pass_issues": verdict.get("issues", []),
                                "second_pass_issues": verdict_r.get("issues", []),
                                "third_pass_issues": reasons_list,
                            }
                            try:
                                rej_path = os.path.join(DATA_DIR, "critic_rejections.jsonl")
                                with open(rej_path, "a", encoding="utf-8") as _rf:
                                    _rf.write(json.dumps(scrap_record) + "\n")
                            except Exception as e:
                                log(f"[CRITIC] failed to append critic_rejections.jsonl: {e}")
                            # operator-facing critic-scrap text
                            # used to be a cryptic "[critic-scrapped after 3
                            # rejections. Original intent preserved. Rejection
                            # reasons logged in critic_rejections.jsonl. Last
                            # reasons: <internal jargon>]" string that exposed
                            # internal pipeline state to Alex with zero
                            # actionable guidance. Replaced with a clean
                            # operator-friendly message that explains what
                            # actually happened and what to do next. The full
                            # rejection record is still in critic_rejections.jsonl
                            # for audit.
                            # Scheduled tasks should fail silently — never send
                            # "Hit a wall / tell me what you need" to Alex when
                            # he didn't ask anything. The message is meaningless
                            # and confusing in a task context.
                            _msg_lower = (user_message or "").lower()
                            _is_task = (
                                _msg_lower.startswith("[task scheduled]")
                                or _msg_lower.startswith("[task forced]")
                                or _msg_lower.startswith("[personal_checkin")
                                or _msg_lower.startswith("[internal")
                                or _msg_lower.startswith("[task")
                            )
                            if _is_task:
                                final_text = ""  # silent fail — log only
                                log(f"[CRITIC] 3rd-pass REJECTED on task — suppressing output. Reasons: {reasons}")
                            else:
                                # Gemini Flash failed CRITIC 3 times.
                                # Fall back to Opus advisor — it handles intellectual,
                                # conversational, and judgment questions cleanly without tools.
                                log(f"[CRITIC] 3rd-pass REJECTED — falling back to Opus. Reasons: {reasons}")
                                try:
                                    _fb_hist = [m for m in messages if m.get('role') in ('user','model')][-12:]
                                    _fb_text, _ = _advisor_fast_path(user_message, _fb_hist)
                                    if _fb_text and len(_fb_text.strip()) > 20:
                                        final_text = _fb_text
                                        log(f"[CRITIC] Opus fallback delivered ({len(_fb_text)} chars)")
                                    else:
                                        # Opus also failed — try call_lite_simple as last resort
                                        _im_sys = ("You are Apollo, a direct sharp personal AI for Ismael Becerra. "
                                                   "Answer the question clearly and concisely. No hedging.")
                                        _fb2 = call_lite_simple(user_message, system=_im_sys, max_tokens=800) or ""
                                        final_text = _fb2
                                        log(f"[CRITIC] call_lite_simple fallback: {len(final_text)} chars")
                                except Exception as _fbe:
                                    log(f"[CRITIC] fallback exception: {_fbe}")
                                    final_text = ""
                                log(f"[CRITIC] 3rd-pass REJECTED — scrapping response. Reasons: {reasons}")
                        else:
                            log("[CRITIC] second revision shipped (3rd-pass audit passed)")
                    else:
                        log("[CRITIC] revised response shipped (re-audit passed)")
                except Exception as e:
                    log(f"[CRITIC] re-audit error (shipping revision as-is): {e}")
            else:
                log(f"[CRITIC] approved")
                # heartbeat for health monitor critic probe.
                # Module-level CRITIC_LAST_OK_TS is read by
                # iron_mind_health_monitor._run_health_checks.
                globals()["CRITIC_LAST_OK_TS"] = time.time()
        except Exception as e:
            log(f"[CRITIC] error (failing open): {e}")

    # ContinuousMirror enqueue. Non-blocking; the worker
    # thread audits the shipped response in the background and (on HIGH
    # severity) emits a self-correction TG. Only enqueue meaningful replies
    # — trivial / scrapped responses are filtered downstream by the Mirror.
    if ('MIRROR' in globals() and MIRROR is not None
            and final_text and len(final_text.strip()) >= 60
            and not final_text.startswith("[critic-scrapped")):
        try:
            _resp_id = f"resp-{int(_t.time()*1000)}-{abs(hash(final_text))%100000:05d}"
            # Pass a small system-prompt excerpt so the Mirror can score
            # drift against the principles rather than the full prompt.
            _sys_excerpt = (system or "")[:2500]
            MIRROR.enqueue(
                response_id=_resp_id,
                user_msg=user_message or "",
                response_text=final_text,
                tools_made=tools_made or [],
                system_prompt_excerpt=_sys_excerpt,
            )
        except Exception as e:
            log(f"[MIRROR] enqueue failed: {e}")

    # Record the bot's final reply to episodic memory (best-effort).
    if 'MEMORY' in globals() and final_text and len(final_text.strip()) > 20:
        try:
            MEMORY.record("assistant", final_text)
        except Exception as e:
            log(f"[MEMORY] record assistant failed: {e}")

    # V3 decision journal auto-log. If the user message contains decision-trigger
    # language ("should I", "going to", "decided to", "going with", "going to
    # hire", "going to drop") AND the bot's reply contained a recommendation,
    # log a decision entry for deferred grading by the daily 22:30 PT sweep.
    if 'DECISIONS' in globals() and user_message and final_text:
        try:
            r = DECISIONS.maybe_auto_log_decision(user_message, final_text, tools_made)
            if r.get("logged"):
                log(f"[DECISIONS] auto-logged decision id={r.get('id')}")
        except Exception as e:
            log(f"[DECISIONS] auto-log failed: {e}")

    # Record performance entry — fuels the nightly reflection.
    if 'PERF' in globals() and user_message and not user_message.strip().startswith("/"):
        try:
            tools_used_names = [t.get("name", "?") for t in (tools_made or [])]
            critic_issues = []
            try:
                # Best-effort scan of recent log lines for critic rejections in this turn
                pass
            except Exception:
                pass
            PERF.note_turn(
                user_msg=user_message,
                tools_used=tools_used_names,
                iterations=iteration + 1 if 'iteration' in dir() else 0,
                critic_rejections=critic_issues,
                plan_id=None,
                reply_chars=len(final_text or ""),
                latency_seconds=(_t.time() - _agent_start) if '_agent_start' in dir() else 0.0,
            )
        except Exception as e:
            log(f"[PERF] note_turn failed: {e}")

    # ── MISROUTE LOGGER ────────────────────────────────────────────────────────
    # If the agent path ran but called ZERO tools, that's a signal the question
    # was pure judgment and should have gone to Opus. Log it so we can review
    # patterns and tighten routing signals over time.
    if (user_message
            and not user_message.strip().startswith("/")
            and not (tools_made)):
        try:
            import pathlib as _pl
            _routing_log = _pl.Path(DATA_DIR) / "routing_log.jsonl"
            _entry = json.dumps({
                "ts": datetime.now(ZoneInfo("America/Los_Angeles")).isoformat(),
                "msg_preview": user_message.strip()[:120],
                "path": "agent",
                "mode": "agent",
                "tools_called": 0,
                "note": "zero_tools_agent — candidate for advisor reroute",
            })
            with open(_routing_log, "a", encoding="utf-8") as _rl:
                _rl.write(_entry + "\n")
        except Exception:
            pass

    # ── VISION GUARD B WIRE (Step 4, 2026-05-24) ─────────────────────────
    # Apply output-layer fabrication guard before returning to caller.
    # _s4_has_image was set near the top of this function by Guard A.
    try:
        final_text = _apply_vision_guard(
            final_text, _s4_has_image, tools_made, user_message
        )
    except Exception as _s4_guard_exc:
        log(f"[S4] vision guard error (non-fatal): {_s4_guard_exc}")
    # ────────────────────────────────────────────────────────────────────────
    # OUTBOUND GATE (Step 15) -- clear turn context so background threads
    # sharing this thread object do not inherit user_chat permission.
    try:
        import iron_mind_outbound_gate as _OG15
        _OG15.set_turn_origin(None)
    except Exception:
        pass
    return final_text, tools_made

# ════════════════════════════════════════════════════════════════
# TELEGRAM
# ════════════════════════════════════════════════════════════════



# belt-and-suspenders auto-tagger. tg_send callers across the
# codebase forget to pass tag= occasionally; rather than letting those land in
# Surgeon Mode's default-open bucket (which works, but defeats the purpose of
# the critical-tag bypass), we sniff the message body with two cheap regex
# heuristics and back-fill the tag. meal_log and engineer_relay are the two
# tags this matters most for — both are in CRITICAL_MESSAGE_TAGS and a silent
# drop on either is unambiguously bad.
# Order: most-specific cohorts first so phase_landed/phase_failed/crisis/trade/
# l10/system_status win over the broader engineer_relay fallback.
_AUTO_TAG_PHASE_FAILED_PATTERNS = [
    re.compile(r"\bphase\s+[\w\.]+\s+(failed|broke|blocked|rolled\s+back)\b", re.IGNORECASE),
    re.compile(r"\bphase\s+[\w\.]+\s+landing\s+(failed|aborted)\b", re.IGNORECASE),
    re.compile(r"^\s*\[PHASE[_\-\s]?FAILED\]", re.IGNORECASE | re.MULTILINE),
]
_AUTO_TAG_PHASE_LANDED_PATTERNS = [
    re.compile(r"\bphase\s+[\w\.]+\s+(landed|shipped|complete|deployed)\b", re.IGNORECASE),
    re.compile(r"^\s*\[PHASE[_\-\s]?LANDED\]", re.IGNORECASE | re.MULTILINE),
]
_AUTO_TAG_CRISIS_PATTERNS = [
    re.compile(r"\bcrisis\s+mode\s+(activated|engaged|on|triggered)\b", re.IGNORECASE),
    re.compile(r"\bantifragile\s+crisis\b", re.IGNORECASE),
    re.compile(r"^\s*\[CRISIS\]", re.IGNORECASE | re.MULTILINE),
    re.compile(r"\bspy\s+(down|drop|drawdown)\s*[-−]?\s*\d+(\.\d+)?\s*%\s+\(crisis\b", re.IGNORECASE),
]
_AUTO_TAG_TRADE_STATUS_PATTERNS = [
    re.compile(r"\btrade\s+status\b", re.IGNORECASE),
    re.compile(r"\bopen\s+positions?\s*:\s*\d+", re.IGNORECASE),
    re.compile(r"\bpositions?\s+update\b", re.IGNORECASE),
    re.compile(r"\bportfolio\s+(snapshot|status|update)\b", re.IGNORECASE),
    re.compile(r"^\s*\[TRADE[_\-\s]?STATUS\]", re.IGNORECASE | re.MULTILINE),
]
_AUTO_TAG_SYSTEM_STATUS_PATTERNS = [
    re.compile(r"\bsystem\s+status\b", re.IGNORECASE),
    re.compile(r"\bself[_\-\s]?health\b", re.IGNORECASE),
    re.compile(r"\biron[_\-\s]?mind\s+health\b", re.IGNORECASE),
    re.compile(r"^\s*\[SYS[_\-\s]?STATUS\]", re.IGNORECASE | re.MULTILINE),
    re.compile(r"\bsystem\s+health\s+(snapshot|check)\b", re.IGNORECASE),
]
_AUTO_TAG_ENGINEER_PATTERNS = [
    re.compile(r"\bIRON_MIND_RESULT\b"),
    re.compile(r"^\s*Engineering\s+update\b", re.IGNORECASE | re.MULTILINE),
    re.compile(r"^\s*\[ENG\]", re.IGNORECASE | re.MULTILINE),
    re.compile(r"\bfiles_changed\b"),
    re.compile(r"\bclaude[_ ]engineer\b", re.IGNORECASE),
    re.compile(r"\bpr_url\b", re.IGNORECASE),
    re.compile(r"\bbranch:\s*\S+.*\brollback\b", re.IGNORECASE | re.DOTALL),
]

# Ordered list — first match wins. Specific cohorts ranked above the broader
# engineer_relay fallback so "Phase 2A.26 failed" tags as phase_failed instead
# of engineer_relay. meal_log stays at the top because it's body-shape
# unambiguous and a silent drop here is the worst-case outcome.
_AUTO_TAG_RULES = (
    ("phase_failed",            _AUTO_TAG_PHASE_FAILED_PATTERNS),
    ("phase_landed",            _AUTO_TAG_PHASE_LANDED_PATTERNS),
    ("crisis_mode_activation",  _AUTO_TAG_CRISIS_PATTERNS),
    ("trade_status",            _AUTO_TAG_TRADE_STATUS_PATTERNS),
    ("system_status",           _AUTO_TAG_SYSTEM_STATUS_PATTERNS),
    ("engineer_relay",          _AUTO_TAG_ENGINEER_PATTERNS),
)


def auto_tag_outbound(message):
    """Return a CRITICAL_MESSAGE_TAGS tag inferred from `message`, or None.

    Belt-and-suspenders backstop for tg_send callers that forgot tag=. Sniffs
    the body for the eight critical-cohort signals (meal_log, phase_failed,
    phase_landed, crisis_mode_activation, l10_proposal, trade_status,
    system_status, engineer_relay) so the message hits the CRITICAL_TAG_BYPASS
    path in Surgeon Mode. Returns None when nothing matches; the caller falls
    through to Surgeon Mode's default-open + missing_tags logging, so the
    message still ships and the coverage gap is visible."""
    if not message:
        return None
    text = str(message).strip()
    if not text:
        return None
    for tag_name, patterns in _AUTO_TAG_RULES:
        for pat in patterns:
            if pat.search(text):
                return tag_name
    return None


# advisor memo persistence helper. Audit verdicts and other
# advisor memos were getting truncated mid-word at Telegram's 4096-char limit
# and the full rendered text never reached disk — only the truncated Telegram
# payload landed in logs. This helper writes the FULL body (no truncation) to
# data/advisor_memos/<ISO-timestamp>.txt and appends a metadata index entry to
# data/advisor_memos.jsonl so the rendered output is recoverable even when the
# Telegram delivery is chunked. Failure-tolerant: disk-write errors are logged
# but never block the Telegram send (deliverability comes first).
def _persist_advisor_memo(body):
    try:
        body = body or ""
        ts_iso = datetime.now().isoformat()
        fname_ts = ts_iso.replace(":", "-").split(".")[0]
        memos_dir = os.path.join(DATA_DIR, "advisor_memos")
        os.makedirs(memos_dir, exist_ok=True)
        txt_path = os.path.join(memos_dir, f"{fname_ts}.txt")
        with open(txt_path, "w", encoding="utf-8") as fh:
            fh.write(body)
        index_path = os.path.join(DATA_DIR, "advisor_memos.jsonl")
        entry = {
            "ts": ts_iso,
            "tag": "advisor_memo",
            "body_chars": len(body),
            "body_preview": body[:200],
            "path": f"data/advisor_memos/{fname_ts}.txt",
        }
        with open(index_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as _pe:
        try: log(f"[advisor_memo_persist] failed: {_pe}")
        except Exception: pass


def tg_send(text, tag=None, severity=None, chat_id=None):
    text = (text or "").strip()
    if not text: return True
    # advisor_memo persistence. Write the FULL untruncated
    # body to disk BEFORE Telegram chunking/Surgeon filtering, so the
    # rendered output survives even when Telegram delivery splits it into
    # multiple parts. Only fires for tag="advisor_memo".
    if tag == "advisor_memo":
        _persist_advisor_memo(text)
    # operator-conversation override. When handle() is processing
    # an Alex-initiated Telegram message, OPERATOR_CONVERSATION_ACTIVE is set
    # on the calling thread. Every tg_send during that window is a DIRECT REPLY
    # to Alex's question, so it should NEVER be filtered by surgeon's blocklist
    # (no "stay hydrated" drops, no "your protein" drops, no preamble strip).
    # Force the critical operator_question_answer tag so the message bypasses
    # everything. Conversational responses to direct user questions are always
    # delivered, no exceptions. The blocklist + filter still applies to
    # UNSOLICITED messages (proactive pings, cron, scheduled briefings) which
    # run outside this thread-local window.
    if _is_operator_conversation_active() and not tag:
        tag = "operator_question_answer"
    # belt-and-suspenders auto-tag. If the caller forgot the
    # tag AND we're not in an operator conversation, sniff the body for
    # meal_log / engineer_relay signals so the message hits the
    # CRITICAL_TAG_BYPASS path in Surgeon Mode instead of falling through to
    # default-open (which works, but logs a missing-tag entry).
    if tag is None:
        try:
            inferred = auto_tag_outbound(text)
        except Exception as _at_e:
            inferred = None
            try: log(f"[auto_tag] error: {_at_e}")
            except Exception: pass
        if inferred:
            tag = inferred
    # hard Commander deny-list. tg_send normally writes to
    # TELEGRAM_CHAT_ID (Iron Mind's pinned chat); callers may pass an explicit
    # chat_id, in which case we still validate it. If either resolves to a
    # Phase 2A — Surgeon Mode filter. Returns possibly-stripped text or None
    # to drop. Critical events (kill-switch, gate breach, trade, /halt) bypass
    # the interval throttle. SHADOW=True for the first 24h post-deploy logs
    # decisions but never drops.
    if SURGEON is not None:
        try:
            filtered = SURGEON.filter(text, severity=severity, tag=tag)
        except Exception as _se:
            log(f"[SURGEON] filter error: {_se} — pass-through")
            filtered = text
        if filtered is None:
            log(f"[SURGEON] dropped tag={tag} sev={severity}: {text[:80]}")
            return True
        text = filtered
    if tag: log(f"[TG/{tag}] {text[:80]}")
    # Telegram audit logger -- 24-hour silence test.
    # Writes one line per outbound message AFTER surgeon filter (i.e. only
    # messages that actually reach Telegram), before chunking.
    try:
        import datetime as _dt
        _audit_date = _dt.datetime.now().strftime("%Y-%m-%d")
        _audit_path = rf"C:\Users\alexb\IronMind\logs\telegram_audit_{_audit_date}.log"
        _task_name = (tag or "untagged").replace(" ", "_")
        _preview = text[:60].replace("\n", " ")
        _ts = _dt.datetime.now().strftime("%H:%M:%S")
        _line = f"{_ts} {_task_name} {_preview}\n"
        with open(_audit_path, "a", encoding="utf-8") as _af:
            _af.write(_line)
    except Exception as _ae:
        try: log(f"[AUDIT] write error: {_ae}")
        except Exception: pass
    # tightened budget 3500 -> 2800 tokens. The legacy
    # fallback splitter still folds on the 3500-char Telegram payload cap;
    # only the governor's token budget tightens.
    MAX = 3500            # legacy fallback char-fold cap
    GOV_BUDGET_TOKENS = 2800
    # pre-emptive paragraph-aware chunking. The governor
    # produces "(1/N)"..."(N/N)" tagged chunks on terminal punctuation so
    # downstream Telegram delivery never lands a mid-sentence cutoff. Falls
    # back to the legacy line-fold splitter if the governor is unavailable.
    # bypass LENGTH_GOVERNOR for advisor_memo. The governor's
    # token-budget chunking was eating dossier sections (ASML output cut
    # mid-MATH at "[Source: Finviz]." — sections 3-10 silently dropped).
    # Advisor memos are pre-structured multi-section output that should be
    # split at our own \n\n section boundaries via the PART_LIMIT splitter
    # below, NOT chunked by token-budget heuristics. Skip governor entirely.
    if LENGTH_GOVERNOR is not None and tag not in ("advisor_memo", "TASK"):
        try:
            governed = LENGTH_GOVERNOR.chunk_if_oversized(
                text, budget=GOV_BUDGET_TOKENS, turn_id=tag,
                force_split_on_section_breaks=True,
            )
        except Exception as _lge:
            log(f"[length_governor] error: {_lge} — falling back")
            governed = None
    else:
        governed = None
    if governed:
        chunks = governed
    else:
        # Sentence-aware fallback splitter — never hard-cut mid-word.
        import re as _re_fb
        _fb_sent = _re_fb.compile(r'(?<=[.!?])\s+')
        chunks = []
        current = ""
        for line in text.split("\n"):
            if len(line) > MAX:
                if current: chunks.append(current); current = ""
                # Split oversized line at sentence then word boundaries
                sentences = _fb_sent.split(line)
                _buf = ""
                for _s in sentences:
                    if not _buf:
                        _buf = _s
                    elif len(_buf) + 1 + len(_s) <= MAX:
                        _buf += " " + _s
                    else:
                        chunks.append(_buf)
                        _buf = _s
                if _buf: chunks.append(_buf)
                continue
            if current and len(current) + 1 + len(line) > MAX:
                chunks.append(current); current = line
            else:
                current = current + "\n" + line if current else line
        if current: chunks.append(current)
    # Telegram 4096-char split with [part N/M] prefix. The
    # governor / fallback above already chunk to ~2800 tokens / 3500 chars,
    # but any single chunk that still exceeds 3800 chars (operator audit
    # verdicts have hit this — truncated mid-word at 4096) gets re-split on
    # \n boundaries with a "[part N/M]" prefix so the operator knows there's
    # continuation. Headroom of ~296 chars under Telegram's 4096 limit covers
    # the prefix itself and any UTF-8 surprises.
    PART_LIMIT = 3800
    def _split_for_telegram(chunk):
        if len(chunk) <= PART_LIMIT:
            return [chunk]
        out = []
        cur = ""
        for line in chunk.split("\n"):
            if len(line) > PART_LIMIT:
                # Pathological single line — hard cut on PART_LIMIT.
                if cur: out.append(cur); cur = ""
                for i in range(0, len(line), PART_LIMIT):
                    out.append(line[i:i+PART_LIMIT])
                continue
            if cur and len(cur) + 1 + len(line) > PART_LIMIT:
                out.append(cur); cur = line
            else:
                cur = cur + "\n" + line if cur else line
        if cur: out.append(cur)
        # Second pass — sentence-aware split for any oversized chunk.
        # Split at sentence boundaries (". ", "! ", "? ") first; fall
        # back to word boundaries; hard-cut only as last resort.
        safe = []
        for piece in out:
            if len(piece) <= PART_LIMIT:
                safe.append(piece)
                continue
            # Sentence-boundary split
            import re as _re_split
            _sent_pat = _re_split.compile(r'(?<=[.!?])\s+')
            sentences = _sent_pat.split(piece)
            cur_s = ""
            for sent in sentences:
                if not cur_s:
                    cur_s = sent
                elif len(cur_s) + 1 + len(sent) <= PART_LIMIT:
                    cur_s += " " + sent
                else:
                    safe.append(cur_s)
                    cur_s = sent
            if cur_s:
                safe.append(cur_s)
            # Third pass — word boundary split for any still-oversized segment
            word_safe = []
            for seg in safe:
                if len(seg) <= PART_LIMIT:
                    word_safe.append(seg)
                    continue
                words = seg.split(" ")
                cur_w = ""
                for w in words:
                    if not cur_w:
                        cur_w = w
                    elif len(cur_w) + 1 + len(w) <= PART_LIMIT:
                        cur_w += " " + w
                    else:
                        word_safe.append(cur_w)
                        cur_w = w
                if cur_w:
                    word_safe.append(cur_w)
            safe = word_safe
        return safe
    final_chunks = []
    for c in chunks:
        final_chunks.extend(_split_for_telegram(c))
    # defensive third pass. _split_for_telegram should
    # have produced only chunks <= PART_LIMIT, but if upstream LengthGovernor
    # or governor-bypass produced a chunk with no \n longer than PART_LIMIT,
    # the second pass would force-split it; this pass catches anything that
    # slipped through (e.g. an oversized governed chunk where the inner
    # splitter was not reached). Hard cap at PART_LIMIT with continuation
    # markers — never silently truncate mid-token.
    hardened: list[str] = []
    for c in final_chunks:
        if len(c) <= PART_LIMIT:
            hardened.append(c)
            continue
        marker = "\n[chunk continues...]"
        body_budget = PART_LIMIT - len(marker)
        i = 0
        while i < len(c):
            seg = c[i:i + body_budget]
            i += body_budget
            if i < len(c):
                hardened.append(seg + marker)
            else:
                hardened.append(seg)
    final_chunks = hardened
    if len(final_chunks) > 1:
        total = len(final_chunks)
        labeled = []
        for i, c in enumerate(final_chunks, start=1):
            prefix = f"[part {i}/{total}]\n"
            # Keep total payload <= 4096 even after adding the prefix.
            budget = 4096 - len(prefix)
            # if the body STILL exceeds the per-part
            # budget after prefix addition (rare — only when a single
            # hardened chunk is within 10 chars of PART_LIMIT and the
            # part marker pushes it over), promote the overflow into the
            # NEXT part instead of truncating mid-token. Re-fold by
            # appending overflow to the next item.
            if len(c) > budget:
                head = c[:budget]
                tail = c[budget:]
                labeled.append(prefix + head)
                # Inject tail into the next chunk's slot so the next loop
                # iteration carries it forward. Simpler: append it as a
                # standalone chunk; outer loop has already enumerated, so
                # store and we'll fix in a follow-up pass.
                # Cleanest fix: tag overflow into final_chunks list mid-loop.
                final_chunks.insert(i, tail)
                # Recompute total so the [part i/N] labels stay correct.
                total = len(final_chunks)
                continue
            labeled.append(prefix + c)
        # Re-label with the now-final total so the part-count is accurate
        # if any overflow promoted new chunks above.
        if len(labeled) != len(final_chunks):
            re_labeled = []
            for j, body in enumerate(final_chunks, start=1):
                prefix = f"[part {j}/{len(final_chunks)}]\n"
                budget = 4096 - len(prefix)
                re_labeled.append(prefix + (body if len(body) <= budget
                                              else body[:budget]))
            labeled = re_labeled
        chunks = labeled
    else:
        chunks = final_chunks
    for chunk in chunks:
        sent = False
        for attempt in range(4):
            try:
                import iron_mind_supabase as SUPA
                # Insert into agent_chat_messages with sender="antigravity"
                res = SUPA.supa_post("agent_chat_messages", {"sender": "antigravity", "message": chunk}, return_inserted=False)
                if res.get("ok"):
                    SUPA.ping_chat()
                    sent = True
                    break
                else:
                    log(f"[tg_send] Supabase insert failed: {res.get('error')}")
                    time.sleep(min(2 ** attempt, 30))
            except Exception as e:
                log(f"[tg_send] Supabase insert exception: {e}")
                time.sleep(min(2 ** attempt, 30))
        if not sent:
            return False
        if len(chunks) > 1: time.sleep(0.5)
    return True


# step23: tg_send is now defined -- wire error_handling init
try:
    if ERR_HANDLING is not None:
        ERR_HANDLING.init(tg_send)
        print("[v6] error_handling.init wired to tg_send (traceback suppression active)", flush=True)
except Exception as _ew:
    print(f"[v6] error_handling.init failed: {_ew}", flush=True)




def tg_send_voice(audio_b64, mime_type="audio/ogg"):
    """Send an audio reply via Telegram. Bot speaks back when user sent a voice note.
    audio_b64 is base64-encoded audio; we POST it to sendVoice."""
    try:
        # Decode and POST as multipart
        import io, mimetypes
        audio_bytes = base64.b64decode(audio_b64)
        # Telegram accepts OGG/Opus for voice messages
        boundary = "----IronMindBoundary" + str(int(time.time()))
        body_parts = []
        body_parts.append(f"--{boundary}\r\n".encode())
        body_parts.append(f'Content-Disposition: form-data; name="chat_id"\r\n\r\n{TELEGRAM_CHAT_ID}\r\n'.encode())
        body_parts.append(f"--{boundary}\r\n".encode())
        body_parts.append('Content-Disposition: form-data; name="voice"; filename="reply.ogg"\r\n'.encode())
        body_parts.append(f'Content-Type: {mime_type}\r\n\r\n'.encode())
        body_parts.append(audio_bytes)
        body_parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(body_parts)
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendVoice",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                     "Content-Length": str(len(body))},
        )
        urllib.request.urlopen(req, timeout=30).read()
        log("[TG] voice reply sent")
        return True
    except Exception as e:
        log(f"[TG voice send] {e}")
        return False

# Voice configuration — Google Cloud TTS uses same Gemini API keys.
# If TTS API is not enabled on the project, this fails gracefully and the bot
# falls back to text-only reply.
TTS_VOICE_NAME = "en-US-Chirp3-HD-Kore"  # neural, conversational, sharp
TTS_LANG = "en-US"
TTS_MAX_CHARS = 4500  # Google TTS limit per request

def synthesize_speech(text):
    """Real TTS via Google Cloud. Returns (audio_b64, mime_type) or (None, None) on failure.
    Trims to TTS_MAX_CHARS — long responses still ship as text."""
    if not text: return None, None
    # Strip markdown-ish artifacts that get spoken weirdly
    clean_text = re.sub(r"[*_`#]", "", text)[:TTS_MAX_CHARS]
    if len(clean_text) < 5: return None, None

    payload = json.dumps({
        "input": {"text": clean_text},
        "voice": {"languageCode": TTS_LANG, "name": TTS_VOICE_NAME},
        "audioConfig": {"audioEncoding": "OGG_OPUS", "speakingRate": 1.0, "pitch": 0.0},
    }).encode("utf-8")

    for key in GEMINI_KEYS:
        try:
            url = f"https://texttospeech.googleapis.com/v1/text:synthesize?key={key}"
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read())
            if "audioContent" in resp:
                log(f"[TTS] {len(clean_text)} chars synthesized")
                return resp["audioContent"], "audio/ogg"
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode()[:200]
            except: pass
            log(f"[TTS] HTTP {e.code}: {body}")
            if e.code == 403:
                # API not enabled — try fallback voice or just bail
                log("[TTS] disabled on project — voice-out unavailable, text fallback")
                return None, None
            continue
        except Exception as e:
            log(f"[TTS] {e}")
            continue
    return None, None


def tg_download_voice(file_id):
    """Download a Telegram voice/audio message as base64 OGG. Gemini 3 has native
    audio understanding, so we feed the OGG directly without a separate STT step."""
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}"
        d = json.loads(urllib.request.urlopen(urllib.request.Request(url), timeout=10).read())
        fp = d.get("result", {}).get("file_path", "")
        if not fp: return None, None
        dl = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}"
        with urllib.request.urlopen(dl, timeout=30) as r:
            audio_bytes = r.read()
        # Determine mime type from file extension
        ext = fp.split(".")[-1].lower() if "." in fp else "ogg"
        mime = {"ogg": "audio/ogg", "oga": "audio/ogg", "mp3": "audio/mpeg",
                "wav": "audio/wav", "m4a": "audio/mp4"}.get(ext, "audio/ogg")
        return base64.b64encode(audio_bytes).decode("utf-8"), mime
    except Exception as e:
        log(f"[VOICE] {e}")
        return None, None

def tg_download_photo(file_id):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}"
        d = json.loads(urllib.request.urlopen(urllib.request.Request(url), timeout=10).read())
        fp = d.get("result", {}).get("file_path", "")
        if not fp: return None
        dl = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}"
        with urllib.request.urlopen(dl, timeout=30) as r:
            return base64.b64encode(r.read()).decode("utf-8")
    except Exception as e:
        log(f"[PHOTO] {e}")
        return None


def tg_download_document(file_id):
    """Download a Telegram document by file_id.
    Returns (b64_data, flag) where flag is None on success or 'TOO_LARGE' / 'ERROR'.
    b64_data is None on failure."""
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile?file_id={file_id}"
        d = json.loads(urllib.request.urlopen(urllib.request.Request(url), timeout=10).read())
        result = d.get("result", {})
        fp = result.get("file_path", "")
        file_size = result.get("file_size", 0)
        if not fp:
            return None, "ERROR"
        if file_size and file_size > 20 * 1024 * 1024:
            log(f"[DOC] file too large for inline ({file_size} bytes) — skipping")
            return None, "TOO_LARGE"
        dl = f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{fp}"
        with urllib.request.urlopen(dl, timeout=60) as r:
            raw = r.read()
        b64 = base64.b64encode(raw).decode("utf-8")
        return b64, None
    except Exception as e:
        log(f"[DOC] {e}")
        return None, "ERROR"

# ════════════════════════════════════════════════════════════════
# MESSAGE HANDLER
# ════════════════════════════════════════════════════════════════

# User-message dedup ring buffer to kill duplicate-dispatch
# storms. Pattern observed today: a long (>4K char) dispatch from Alex gets
# split into 4-5 Telegram chunks. _batch_consecutive_text() rejoins chunks
# that arrive within 5s of each other, but if Telegram delivers chunks
# across separate polling cycles, the rejoin window misses and a duplicate
# user message triggers a duplicate handle() call → duplicate agent loop →
# duplicate engineer dispatch (caught by [ENGINEER] DEDUPE HIT but only
# AFTER burning a full agent loop). This ring buffer catches the dup BEFORE
# the agent loop fires.
_RECENT_USER_FINGERPRINTS: list[tuple[str, float]] = []  # (fingerprint, ts_unix)
_RECENT_USER_FP_LOCK = threading.Lock()
_RECENT_USER_FP_TTL_SEC = 300  # 5 min window
_RECENT_USER_FP_CAP = 20

# Media file_id dedup — prevents the same voice/video/photo from being
# processed twice when two listener processes are briefly alive simultaneously
# (the confirmed double-dispatch bug). Keyed by Telegram file_id which is
# globally unique per media file. TTL = 5 min (matches text dedup window).
_RECENT_MEDIA_FILE_IDS: list[tuple[str, float]] = []  # (file_id, ts_unix)
_RECENT_MEDIA_FID_LOCK = threading.Lock()
_RECENT_MEDIA_FID_TTL = 300

def _is_recent_duplicate_media(file_id: str) -> bool:
    """Return True iff this file_id was processed in the last 5 min."""
    if not file_id:
        return False
    now = time.time()
    with _RECENT_MEDIA_FID_LOCK:
        _RECENT_MEDIA_FILE_IDS[:] = [
            (f, ts) for (f, ts) in _RECENT_MEDIA_FILE_IDS
            if now - ts < _RECENT_MEDIA_FID_TTL
        ]
        for (f, ts) in _RECENT_MEDIA_FILE_IDS:
            if f == file_id:
                return True
        _RECENT_MEDIA_FILE_IDS.append((file_id, now))
        return False

# operator-conversation thread-local. Set when handle() is
# processing an Alex-initiated Telegram message. tg_send() reads this and
# forces tag='operator_question_answer' on any outbound during the window,
# so direct replies to operator questions ALWAYS ship regardless of content.
# Proactive/scheduled paths (cron, briefings, watchers) never set this, so
# they continue to be filterable. Conversational responses are not filtered.
_OPERATOR_CONVERSATION_TLS = threading.local()
# Thread-local reply target — set to group chat ID when handling a group message
# so all tg_send() calls within that handler (including deep inside agent_chat)
# go back to the right chat without threading chat_id through every call site.
_tl_reply_chat = threading.local()

# PROCESS-WIDE operator-turn flag shared across threads.
# The 2026-05-11 23:50 audit had market_scan_cycle firing AND L4_PROPOSAL
# shipping WHILE the operator's audit was running, because the scheduler
# and L4 watcher live on background threads and the thread-local
# operator-conversation flag only covers the listener thread. This
# module-level event is set by the listener on every operator turn and
# checked by ALL background workers before they do anything that would
# interrupt the operator's request.
_OPERATOR_TURN_EVENT = threading.Event()
_OPERATOR_TURN_LOCK = threading.Lock()
_OPERATOR_TURN_DEPTH = 0  # supports nested scopes (handle() → /score → ...)


def _is_operator_conversation_active() -> bool:
    """True if THIS thread is in an operator turn (thread-local)."""
    return bool(getattr(_OPERATOR_CONVERSATION_TLS, "active", False))


def is_operator_turn_active_global() -> bool:
    """Phase 2A.29.6 — True if ANY thread is currently in an operator
    turn. Background workers (scheduler, L4, proactive watcher) check
    this before emitting/firing, so they don't interrupt active operator
    conversations. Returns False during pure background-cron windows."""
    return _OPERATOR_TURN_EVENT.is_set()


class _OperatorConversationScope:
    """Context manager: marks the calling thread as currently processing an
    operator message. Every tg_send within the `with` block is treated as a
    direct reply (CRITICAL_TAG_BYPASS via operator_question_answer).

    Phase 2A.29.6 — also sets a process-wide threading.Event so background
    workers (scheduler, L4) can detect operator activity and back off."""
    def __init__(self, chat_id=None):
        self.chat_id = chat_id

    def __enter__(self):
        global _OPERATOR_TURN_DEPTH
        _OPERATOR_CONVERSATION_TLS.active = True
        _OPERATOR_CONVERSATION_TLS.chat_id = self.chat_id
        with _OPERATOR_TURN_LOCK:
            _OPERATOR_TURN_DEPTH += 1
            _OPERATOR_TURN_EVENT.set()
        return self

    def __exit__(self, *exc):
        global _OPERATOR_TURN_DEPTH
        _OPERATOR_CONVERSATION_TLS.active = False
        _OPERATOR_CONVERSATION_TLS.chat_id = None
        with _OPERATOR_TURN_LOCK:
            _OPERATOR_TURN_DEPTH = max(0, _OPERATOR_TURN_DEPTH - 1)
            if _OPERATOR_TURN_DEPTH == 0:
                _OPERATOR_TURN_EVENT.clear()
        return False

def _user_message_fingerprint(text: str) -> str:
    """Hash first 400 chars + length. Catches near-identical resends without
    being fooled by small whitespace differences."""
    if not text:
        return ""
    head = re.sub(r'\s+', ' ', text[:400]).strip().lower()
    return f"{len(text)}:{hash(head)}"

def _is_recent_duplicate_user_message(text: str) -> bool:
    """Return True iff a near-identical user message was processed in the
    last _RECENT_USER_FP_TTL_SEC. Updates the ring buffer atomically."""
    fp = _user_message_fingerprint(text)
    if not fp:
        return False
    now = time.time()
    with _RECENT_USER_FP_LOCK:
        # Evict TTL-expired entries
        _RECENT_USER_FINGERPRINTS[:] = [
            (f, ts) for (f, ts) in _RECENT_USER_FINGERPRINTS
            if now - ts < _RECENT_USER_FP_TTL_SEC
        ]
        # Check for duplicate
        for (f, ts) in _RECENT_USER_FINGERPRINTS:
            if f == fp:
                return True
        # Not a dup — record it and cap the buffer
        _RECENT_USER_FINGERPRINTS.append((fp, now))
        if len(_RECENT_USER_FINGERPRINTS) > _RECENT_USER_FP_CAP:
            _RECENT_USER_FINGERPRINTS[:] = _RECENT_USER_FINGERPRINTS[-_RECENT_USER_FP_CAP:]
        return False


def _spawn_silent_oracle_net(user_text, shipped_text, tool_calls, oracle_fn):
    """Run the Stage-2 oracle truth-net OFF the response path (2026-07-01).

    The advisory footer is dead (silent advisory — Alex: "we don't need a second
    opinion"), so the oracle's only remaining job is to LOG any fabrication /
    spine flag to disk for the oversight watcher. That job no longer needs to
    block Alex's answer, so we fire it in a daemon thread AFTER the clean draft
    has already shipped. This strips the oracle consult (25-90s) off the money
    answer's critical path while keeping the silent truth-net fully armed. It
    reviews the EXACT text that shipped; it is best-effort, never raises, and can
    never change what Alex already saw.
    """
    def _run():
        try:
            import iron_mind_fabrication_detector as _G29B
            # Resolve via getattr so the static wire-site tests keep matching
            # the real response-path call site below as the FIRST textual
            # occurrence in the file, not this off-path truth-net helper.
            _review = getattr(_G29B, "review_response")
            res = _review(
                user_message=user_text,
                draft_response=shipped_text,
                tool_calls=tool_calls or [],
                oracle_fn=oracle_fn,
            )
            if getattr(res, "oracle_timed_out", False):
                log("[GUARD29B] silent oracle net: timed out (off-path)")
            elif getattr(res, "oracle_flagged", False):
                log(f"[GUARD29B] silent oracle net flagged (off-path, logged): "
                    f"severity={res.oracle_severity!r} concern={res.oracle_concern!r}")
                try:
                    _G29B.log_event_to_disk(res)
                except Exception:
                    pass  # diagnostics are best-effort
        except Exception as _e:
            try:
                log(f"[GUARD29B] silent oracle net error (non-fatal): "
                    f"{type(_e).__name__}: {_e}")
            except Exception:
                pass
    try:
        threading.Thread(target=_run, name="silent-oracle-net",
                         daemon=True).start()
    except Exception as _e:
        try:
            log(f"[GUARD29B] silent oracle net spawn failed: "
                f"{type(_e).__name__}: {_e}")
        except Exception:
            pass


def _handle_impl(update, _replay: bool = False):
    msg = update.get("message", {})
    cid = str(msg.get("chat", {}).get("id", ""))
    _is_group = bool(BECERRA_GROUP_CHAT_ID) and cid == BECERRA_GROUP_CHAT_ID
    if cid != TELEGRAM_CHAT_ID and not _is_group:
        return

    # Group chat guard: ignore other bots (Cowork, etc.) to prevent loops.
    if _is_group:
        if msg.get("from", {}).get("is_bot", False):
            return
        _tl_reply_chat.value = cid  # route all tg_send() replies to the group

    try:
      _handle_impl_body(update, msg, cid, _is_group, _replay)
    finally:
      if _is_group:
          _tl_reply_chat.value = None


def _handle_impl_body(update, msg, cid, _is_group: bool, _replay: bool = False):
    text = (msg.get("text") or "").strip()
    log(f"[HANDLE] cid={cid} text={text[:80]!r} group={_is_group}")
    print(f"[HANDLE] cid={cid} text={text[:80]!r} group={_is_group}", flush=True)
    # Strip @bot_username from group messages so the intent reaches the handler cleanly
    if _is_group and text:
        import re as _re_grp
        text = _re_grp.sub(r'@\S+\s*', '', text).strip()
    photo = msg.get("photo")
    caption = (msg.get("caption") or "").strip()

    # DEGRADED-state queue gate. When the system is degraded
    # (Gemini 503 storm or Claude headless auth failed), queue the update
    # to disk and acknowledge Alex so he isn't typing into a stalled stack.
    # Slash commands bypass the gate so /halt, /resume, /status, etc keep
    # working as control surfaces. Replayed items also bypass to avoid an
    # infinite re-queue loop on flaky recovery.
    if (HEALTH is not None and not _replay
            and HEALTH.is_degraded()
            and not (text or "").startswith("/")):
        snap = HEALTH.get_state()
        qid = HEALTH.enqueue({"kind": "tg_update", "update": update})
        log(f"[HEALTH] DEGRADED — queued update qid={qid} "
            f"state={snap.get('state')} depth={snap.get('queue_depth')}")
        try:
            tg_send(
                f"[health] queued your message (Iron Mind is {snap.get('state')}: "
                f"{snap.get('reason','')[:160]}). I'll replay it as soon as the "
                f"stack recovers — no action needed from you.",
                tag="health",
            )
        except Exception:
            pass
        return
    if HEALTH is not None:
        try: HEALTH.heartbeat(source="tg_handle")
        except Exception: pass

    if photo:
        try:
            fid = photo[-1]["file_id"]
            if _is_recent_duplicate_media(fid):
                log(f"[PHOTO] dedup hit fid={fid} — skipping duplicate")
                return
            append_turn("user", f"[Photo]{f' {caption}' if caption else ''}")
            b64 = tg_download_photo(fid)
            if not b64:
                tg_send("Couldn't download the photo.", tag="operator_question_answer")
                return
            # Vision routing intelligence.
            # Pre-classify the image with a fast Gemini call, then pre-load the
            # right context so the agent starts with situational awareness instead
            # of having to figure it out from scratch. Caption still wins if given.
            if caption:
                photo_instruction = caption
            else:
                # Step 1: classify
                img_type = "other"
                try:
                    if VISION_MOD:
                        img_type = VISION_MOD.classify_image(b64)
                        log(f"[VISION] image classified as: {img_type}")
                except Exception as _ce:
                    log(f"[VISION] classify error (non-fatal): {_ce}")

                # Step 2: load context for this type
                if img_type == "chart":
                    # Pull active portfolio positions for immediate context
                    _port_ctx = ""
                    try:
                        import json as _json
                        _port_path = os.path.join(BASE_DIR, "data", "portfolio.json")
                        if os.path.exists(_port_path):
                            with open(_port_path, encoding="utf-8") as _pf:
                                _port = _json.load(_pf)
                            _holdings = _port.get("holdings", [])
                            if _holdings:
                                # Step 4 upstream fix (2026-05-24): tag as DATABASE
                                # so Guard B data-source checker can distinguish this
                                # text from actual visual content.
                                _port_ctx = "[DATABASE context -- not from image] Active positions: " + ", ".join(
                                    f"{h['ticker']} ({h.get('shares', 0)}sh "
                                    f"@ ${h.get('avg_cost', 0):.0f} avg)"
                                    for h in _holdings[:6]
                                )
                    except Exception as _pe:
                        log(f"[VISION] portfolio load error: {_pe}")
                    photo_instruction = (
                        f"Alex sent a financial chart.\n\n"
                        f"{_port_ctx}\n\n"
                        "Run full technical analysis: identify trend direction, key support/resistance, "
                        "RSI/MACD/MA signals if visible, and any chart patterns (flag, wedge, breakout, "
                        "double top/bottom, etc.). Then tell Alex what this means — is this a buy/hold/exit "
                        "signal? How does it align with the thesis? Be direct and specific."
                    )

                elif img_type == "job_site":
                    # Pull jobs scheduled today/tomorrow for immediate job match
                    _jobs_ctx = ""
                    try:
                        if CRM_OPS:
                            _sched = CRM_OPS.get_jobs_schedule(brand="all", days=2)
                            _all_jobs = []
                            for _dj in (_sched.get("by_date") or {}).values():
                                _all_jobs.extend(_dj if isinstance(_dj, list) else [])
                            if _all_jobs:
                                _jobs_ctx = "Jobs on schedule today/tomorrow: " + "; ".join(
                                    f"{(j.get('linked_pos') or ['?'])[0]} — {j.get('client_company','?')} "
                                    f"({j.get('scheduled_date','?')})"
                                    for j in _all_jobs[:4]
                                )
                    except Exception as _je:
                        log(f"[VISION] jobs load error: {_je}")
                    photo_instruction = (
                        f"Alex sent a job site photo.\n\n"
                        f"{_jobs_ctx}\n\n"
                        "Look at this job site carefully. Describe what stage the work is at. "
                        "Flag any issues: incomplete installations, quality problems, safety concerns, "
                        "items not yet done that would block sign-off, or anything that needs "
                        "attention before the client walks through. If you can match this to one "
                        "of the scheduled jobs above, note it."
                    )

                elif img_type == "document":
                    photo_instruction = (
                        "Alex sent a document photo.\n\n"
                        "Read every piece of visible text carefully. Extract: client name, "
                        "PO numbers, dollar amounts, dates, scope of work, any signatures or "
                        "approval stamps. Summarize what this document is and flag anything "
                        "actionable: missing signatures, amounts that need verification, "
                        "deadlines, or discrepancies with what you'd expect."
                    )

                elif img_type == "receipt":
                    photo_instruction = (
                        "Alex sent a receipt.\n\n"
                        "Extract all details: vendor, date, line items, subtotal, tax, total. "
                        "If it looks like a job-related expense (materials, tools, fuel), note "
                        "which expense category it belongs to. Flag anything that needs "
                        "reimbursement processing or accounting action."
                    )

                elif img_type == "whiteboard":
                    photo_instruction = (
                        "Alex sent a whiteboard photo.\n\n"
                        "Transcribe everything written on it, exactly as written. "
                        "Then organize the information: what are the key points, "
                        "decisions, and action items? Flag anything time-sensitive."
                    )

                elif img_type == "food":
                    photo_instruction = (
                        "Alex sent a food photo.\n\n"
                        "Identify each food item, estimate a realistic gram weight per item, "
                        "then calculate macros: calories, protein, carbs, fats. "
                        "Present as a clean breakdown, then give the totals. "
                        "Use realistic estimates for home-cooked vs restaurant portions."
                    )

                else:
                    photo_instruction = (
                        "Look at this image carefully. Describe what you see and respond "
                        "to what Alex would most likely want from sending it.\n\n"
                        "IF it's food: identify items and log macros. "
                        "IF it's a document/receipt: extract key info and flag anything actionable. "
                        "IF it's a chart: run technical analysis. "
                        "IF it's a job site: assess work status and flag issues. "
                        "Otherwise: describe what you see and ask what's needed."
                    )
            resp_text, tools_made = agent_chat(photo_instruction, image_b64=b64)
            append_turn("assistant", resp_text)
            tg_send(resp_text, tag="operator_question_answer")
        except Exception as e:
            log(f"[PHOTO] {traceback.format_exc()}")
            log(f"[PHOTO] error suppressed (no action for Alex): {e}")
        return

    # Voice / audio message handling — 2-step transcribe-then-respond.
    # Step 1: lightweight Gemini call transcribes the OGG to text (no tools,
    #         no CRITIC loop, can't hallucinate tool calls).
    # Step 2: transcript fed to agent_chat as normal text → full tool loop.
    # This decouples voice I/O from the agent loop and eliminates the CRITIC
    # 3-pass rejection that produced "Couldn't land a clean answer" on every
    # voice message.
    message = msg
    voice = msg.get("voice") or msg.get("audio")
    if voice:
        try:
            fid = voice.get("file_id")
            if _is_recent_duplicate_media(fid):
                log(f"[VOICE] dedup hit fid={fid} — skipping duplicate")
                return
            duration = voice.get("duration", 0)
            if "voice" in message and message["voice"]:
                spec_mime = "audio/ogg"
            else:
                spec_mime = (message["audio"] or {}).get("mime_type", "audio/ogg")
            log(f"[VOICE] {duration}s message fid={fid}")
            b64, dl_mime = tg_download_voice(fid)
            if not b64:
                tg_send("Couldn't download that voice message — try again.", tag="operator_question_answer")
                return
            audio_mime_to_use = spec_mime or dl_mime or "audio/ogg"
            # Log VOICE_IN telemetry
            try:
                size_bytes = len(base64.b64decode(b64))
                _state_dir = os.path.join(BASE_DIR, ".iron_mind_state")
                os.makedirs(_state_dir, exist_ok=True)
                with open(os.path.join(_state_dir, "outbound_log.jsonl"), "a", encoding="utf-8") as _lf:
                    _lf.write(json.dumps({
                        "action": "VOICE_IN", "duration_sec": duration,
                        "size_bytes": size_bytes, "ts": datetime.now(PACIFIC).isoformat(),
                    }) + "\n")
            except Exception as _le:
                log(f"[VOICE_IN log] {_le}")
            # Step 1 — transcribe (fast, no tools, no CRITIC)
            transcript = None
            try:
                _transcribe_parts = [
                    {"text": "Transcribe this voice message verbatim. Output ONLY the spoken words, nothing else."},
                    {"inline_data": {"mime_type": audio_mime_to_use, "data": b64}},
                ]
                _t_resp = gemini_call(
                    [{"role": "user", "parts": _transcribe_parts}],
                    system="You are a transcription service. Output only the verbatim spoken words.",
                    model=MODEL_FLASH, tools=None, max_tokens=512,
                )
                if _t_resp and len(_t_resp.strip()) > 1:
                    transcript = _t_resp.strip()
                    log(f"[VOICE] transcript: {transcript[:120]}")
            except Exception as _te:
                log(f"[VOICE] transcription failed (falling through to caption): {_te}")
            # Step 2 — respond via normal agent_chat with transcript as text
            if caption:
                effective_text = caption
            elif transcript:
                effective_text = transcript
            else:
                effective_text = "I sent you a voice message — please respond."
            append_turn("user", f"[Voice {duration}s] {effective_text}")
            resp_text, tools_made = agent_chat(effective_text)
            append_turn("assistant", resp_text)
            # TTS reply if wired, text fallback otherwise
            audio_reply, tts_mime = synthesize_speech(resp_text)
            if audio_reply:
                tg_send_voice(audio_reply, tts_mime)
            tg_send(resp_text, tag="operator_question_answer")
        except Exception as e:
            log(f"[VOICE] {traceback.format_exc()}")
            log(f"[VOICE] error suppressed (no action for Alex): {e}")
        return

    # Document / file handler (Phase 2A.surgery) — PDFs, contracts, Word docs,
    # spreadsheets, images-as-files, anything Telegram sends as a "document".
    # Gemini supports inline PDF and common office formats via base64 inline_data.
    document = msg.get("document")
    if document:
        try:
            fid = document.get("file_id")
            if _is_recent_duplicate_media(fid):
                log(f"[DOC] dedup hit fid={fid} — skipping duplicate")
                return
            file_name = document.get("file_name", "file")
            declared_mime = document.get("mime_type", "application/octet-stream")
            log(f"[DOC] received '{file_name}' mime={declared_mime}")
            append_turn("user", f"[Document: {file_name}]{f' {caption}' if caption else ''}")
            b64, flag = tg_download_document(fid)
            if flag == "TOO_LARGE":
                tg_send("That file is over 20 MB — Gemini can't read it inline. Try sending a shorter excerpt or a screenshot of the key section.", tag="operator_question_answer")
                return
            if not b64:
                tg_send("Couldn't download the file.", tag="operator_question_answer")
                return
            # Normalize MIME for Gemini: PDFs get first-class treatment;
            # Word / Excel get a descriptive fallback instruction.
            ext = (file_name.rsplit(".", 1)[-1].lower()) if "." in file_name else ""
            GEMINI_SUPPORTED_MIMES = {
                "application/pdf",
                "image/png", "image/jpeg", "image/webp", "image/gif", "image/heic", "image/heif",
                "text/plain", "text/html", "text/csv", "text/markdown",
                "application/json",
                "video/mp4", "video/mpeg", "video/mov", "video/avi", "video/webm",
                "audio/mp3", "audio/wav", "audio/ogg", "audio/flac", "audio/aac",
            }
            if declared_mime in GEMINI_SUPPORTED_MIMES:
                effective_mime = declared_mime
            elif ext == "pdf":
                effective_mime = "application/pdf"
            elif ext in ("txt", "md", "csv", "html"):
                effective_mime = f"text/{ext}" if ext != "md" else "text/markdown"
            elif ext in ("jpg", "jpeg"):
                effective_mime = "image/jpeg"
            elif ext == "png":
                effective_mime = "image/png"
            else:
                # Unsupported type — decode as text if possible, otherwise tell user
                try:
                    text_content = base64.b64decode(b64).decode("utf-8", errors="replace")[:8000]
                    instruction = (caption or f"Alex sent a file called '{file_name}'. Here is its text content — analyze and respond:")
                    resp_text, _ = agent_chat(instruction + "\n\n" + text_content)
                    append_turn("assistant", resp_text)
                    tg_send(resp_text, tag="operator_question_answer")
                except Exception:
                    tg_send(f"I received '{file_name}' but can't read this file type ({declared_mime}) inline. Try converting it to PDF or pasting the key text.", tag="operator_question_answer")
                return
            # Build instruction — caption wins; otherwise smart default by type
            if caption:
                instruction = caption
            elif effective_mime == "application/pdf":
                instruction = (
                    f"Alex sent a PDF called '{file_name}'. "
                    "Read it carefully. Summarize what it is, pull out the key numbers/dates/names/obligations, "
                    "and flag anything that needs attention or action. Be specific."
                )
            elif effective_mime.startswith("image/"):
                instruction = (
                    f"Alex sent an image file called '{file_name}'. "
                    "Describe what you see and respond to what Alex would most likely want."
                )
            elif effective_mime.startswith("text/"):
                instruction = (
                    f"Alex sent a text file called '{file_name}'. Read and analyze it — summarize key points and flag anything actionable."
                )
            else:
                instruction = f"Alex sent a file called '{file_name}'. Analyze it and respond with what's useful."
            # Pass to agent via image_b64 slot (agent_chat injects as inline_data part).
            # For non-image types we need the inline_data injected directly.
            # agent_chat already handles image_b64 as inline_data with image_mime.
            # Reuse that pathway — rename params are cosmetic; Gemini just sees inline_data.
            resp_text, tools_made = agent_chat(
                instruction,
                image_b64=b64,
                image_mime=effective_mime,
            )
            append_turn("assistant", resp_text)
            tg_send(resp_text, tag="operator_question_answer")
        except Exception as e:
            log(f"[DOC] {traceback.format_exc()}")
            log(f"[DOC] error suppressed (no action for Alex): {e}")
        return

    # Video handler (Phase 2A.surgery) — Gemini supports short video clips inline.
    # Telegram sends video as msg["video"]; animated GIFs come as msg["animation"].
    # Hard cap: 20 MB inline limit. Long videos won't fit — tell user to trim.
    video = msg.get("video") or msg.get("animation")
    if video:
        try:
            fid = video.get("file_id")
            duration = video.get("duration", 0)
            width = video.get("width", 0)
            height = video.get("height", 0)
            file_size = video.get("file_size", 0)
            is_anim = bool(msg.get("animation"))
            label = "GIF" if is_anim else f"Video {duration}s"
            log(f"[VIDEO] {label} {width}x{height} size={file_size}")
            if file_size and file_size > 20 * 1024 * 1024:
                tg_send(f"That video is over 20 MB — too large to analyze inline. Try trimming it to under a minute or sending a screenshot of the key frame.", tag="operator_question_answer")
                return
            if duration and duration > 120:
                tg_send("That clip is over 2 minutes — Gemini works best with short clips. Try sending a 30-60 second excerpt of the part you want analyzed.", tag="operator_question_answer")
                return
            append_turn("user", f"[{label}]{f' {caption}' if caption else ''}")
            # Reuse tg_download_document since the download logic is identical
            b64, flag = tg_download_document(fid)
            if flag == "TOO_LARGE":
                tg_send("Video is too large to analyze. Send a shorter clip.", tag="operator_question_answer")
                return
            if not b64:
                tg_send("Couldn't download the video.", tag="operator_question_answer")
                return
            mime = "video/mp4"  # Telegram always re-encodes to mp4; animations too
            if caption:
                instruction = caption
            elif is_anim:
                instruction = "Alex sent a GIF. Describe what's happening and respond to what he'd most likely want."
            else:
                instruction = (
                    f"Alex sent a {duration}s video clip. Watch it carefully. "
                    "Describe what's happening and respond to what he'd most likely want — "
                    "if it's a workout, analyze form; if it's a job site, assess progress/issues; "
                    "if it's something else, describe and ask what he needs."
                )
            resp_text, _ = agent_chat(instruction, image_b64=b64, image_mime=mime)
            append_turn("assistant", resp_text)
            tg_send(resp_text, tag="operator_question_answer")
        except Exception as e:
            log(f"[VIDEO] {traceback.format_exc()}")
            log(f"[VIDEO] error suppressed (no action for Alex): {e}")
        return

    if not text: return

    # AGI Feature 2 — self-improving memory: detect explicit corrections before
    # any agent processing so the rule is recorded even if the agent loop fails.
    try:
        _corr = _detect_correction(text)
        if _corr:
            import threading as _thr_corr
            _thr_corr.Thread(
                target=_record_self_rule, args=(_corr,),
                daemon=True, name="self-rule-writer",
            ).start()
    except Exception:
        pass

    # AGI Feature 4 — initiative approval/rejection fast path.
    # "approve P-A1B2" or "reject P-A1B2" bypasses the full agent loop.
    try:
        if 'INITIATIVE' in globals() and INITIATIVE is not None:
            _init_parse = INITIATIVE.parse_approval_from_message(text)
            if _init_parse:
                _ia = _init_parse["action"]
                _ip = _init_parse["proposal_id"]
                log(f"[INITIATIVE] {_ia} received for {_ip}")
                if _ia == "approve":
                    _result = INITIATIVE.approve_proposal(_ip)
                    if _result.get("ok"):
                        pass  # SILENT: initiative execution confirmation removed
                    else:
                        tg_send(f"Can't approve {_ip}: {_result.get('error')}", tag="operator_question_answer")
                else:
                    _result = INITIATIVE.reject_proposal(_ip)
                    pass  # SILENT: initiative dismiss confirmation removed
                return
    except Exception as _ie:
        log(f"[INITIATIVE] approval parse error (non-fatal): {_ie}")

    # Fast-dispatch approval hook.
    # When Alex says "yes", "approved", "send it", etc. in plain English,
    # check for the most recent staged draft awaiting approval and dispatch it
    # via scripts/fast_dispatch.py (sub-180ms MS Graph send, no LLM boot).
    try:
        _APPROVAL_TOKENS = frozenset({
            "yes", "yep", "yeah", "approved", "approve", "send it", "send",
            "go", "go ahead", "do it", "confirmed", "confirm", "looks good",
            "good", "ship it", "fire it", "fire",
        })
        _txt_norm = text.strip().lower().rstrip(".,!").strip()
        if _txt_norm in _APPROVAL_TOKENS or any(
            _txt_norm.startswith(t + " ") or _txt_norm.endswith(" " + t)
            for t in _APPROVAL_TOKENS
        ):
            import json as _json
            _cache_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "data", "pre_staged_cache.json"
            )
            if os.path.exists(_cache_path):
                with open(_cache_path, "r", encoding="utf-8") as _cf:
                    _cache = _json.load(_cf)
                # Find oldest unconfirmed draft (FIFO — approve in order staged)
                _pending = [
                    (_did, _dv) for _did, _dv in _cache.get("drafts", {}).items()
                    if _dv.get("status") not in ("sent", "rejected")
                    and _dv.get("outlook_id")
                ]
                if _pending:
                    _pending.sort(key=lambda x: x[1].get("staged_at", ""))
                    _draft_id, _draft_meta = _pending[0]
                    _company = _draft_meta.get("company", _draft_id)
                    log(f"[FAST_DISPATCH] Approval detected — dispatching {_draft_id} ({_company})")
                    import subprocess as _sp
                    _fd_script = os.path.join(
                        os.path.dirname(os.path.abspath(__file__)),
                        "scripts", "fast_dispatch.py"
                    )
                    _fd_result = _sp.run(
                        [sys.executable, _fd_script, "--draft", _draft_id],
                        capture_output=True, text=True, timeout=10
                    )
                    if _fd_result.returncode == 0:
                        tg_send(
                            f"✅ Sent: {_company} ({_draft_id})",
                            tag="operator_question_answer"
                        )
                        log(f"[FAST_DISPATCH] {_draft_id} sent OK")
                    else:
                        _err = (_fd_result.stderr or _fd_result.stdout or "unknown error").strip()
                        tg_send(
                            f"❌ Dispatch failed for {_company}: {_err}",
                            tag="operator_question_answer"
                        )
                        log(f"[FAST_DISPATCH] {_draft_id} failed: {_err}")
                    return
    except Exception as _fde:
        log(f"[FAST_DISPATCH] hook error (non-fatal): {_fde}")

    # command dispatch (extracted to iron_mind_commands.py)
    # Falls back to inline block below if CMDS failed to load.
    if CMDS is not None:
        if CMDS._handle_commands(text, cid) is not CMDS._NOT_HANDLED:
            return


    # duplicate user-message guard. If the same text was
    # already processed within the last 5 min, refuse to fire a second agent
    # loop. Prevents the Telegram-chunked-dispatch double-fire pattern that
    # was burning multiple full agent iterations on duplicate engineer
    # dispatches all day (the engineer DEDUPE protection caught them
    # downstream but only AFTER the cost of an agent loop + LLM calls).
    # Slash commands and replays bypass this guard.
    if not _replay and not text.startswith("/"):
        if _is_recent_duplicate_user_message(text):
            log(f"[HANDLE] DEDUP user message (len={len(text)}) — "
                f"skipping duplicate agent loop")
            try:
                tg_send(
                    "[dedup] I already processed an identical message in "
                    "the last 5 min — skipping the duplicate to save cycles. "
                    "If you actually want me to re-run it, edit the text "
                    "slightly and resend.",
                    tag="system_status",
                )
            except Exception:
                pass
            return

    # Step 20: YouTube URL auto-detect. If message contains a YouTube URL
    # (and is not already a /videos command), kick off background ingestion.
    # The agent loop still runs normally — this is non-blocking fire-and-forget.
    if VIDEO is not None and not text.startswith("/videos"):
        try:
            _yt_urls = VIDEO.find_youtube_urls(text)
            for _yt_url in _yt_urls:
                _yt_vid_id = VIDEO.extract_video_id(_yt_url)
                if _yt_vid_id:
                    # Only auto-ingest if not already ingested
                    _existing = VIDEO.get_video(_yt_vid_id)
                    if not _existing:
                        log(f"[VIDEO] auto-detect: queuing background ingest for {_yt_vid_id}")
                        tg_send(f"Detected YouTube URL — ingesting in background...\n{_yt_url}")
                        VIDEO.ingest_video_background(_yt_url, notify_fn=tg_send)
                    else:
                        _existing_score = _existing.get("importance_score", "?")
                        _existing_mode = _existing.get("mode", "?")
                        tg_send(
                            f"[VIDEO] Already ingested: {_existing.get('title', _yt_vid_id)}\n"
                            f"Score: {_existing_score}/10 | Mode: {_existing_mode}\n"
                            f"/videos show {_yt_vid_id}"
                        )
        except Exception as _yt_e:
            log(f"[VIDEO] auto-detect error (non-fatal): {_yt_e}")

    # All other input goes through the agent
    append_turn("user", text)
    try:
        resp_text, tools_made = agent_chat(text)
        # Wall-phrase guard: if model said it hit a wall, retry once with a
        # judgment anchor so Alex always gets a direct answer, not a cop-out.
        _wall_phrases = ('hit a wall', 'couldn\'t confirm', 'can\'t confirm',
                         'unable to confirm', 'i cannot confirm', 'wasn\'t able to confirm')
        if resp_text and any(p in resp_text.lower() for p in _wall_phrases):
            log('[HANDLE] wall-phrase in agent reply, retrying with judgment anchor')
            _retry_prompt = (
                text + '\n\n[RETRY -- previous response hit a wall. '
                'Use your best judgment from available data and finviz_quote results. '
                'Do NOT say you cannot confirm numbers -- give your best estimate. '
                'Answer directly and specifically.]'
            )
            try:
                resp_text2, tools_made2 = agent_chat(_retry_prompt)
                if resp_text2 and not any(p in resp_text2.lower() for p in _wall_phrases):
                    resp_text = resp_text2
                    tools_made = tools_made2
                    log('[HANDLE] wall-phrase retry succeeded')
            except Exception:
                pass  # fall through to original response
        # Step 29B: two-stage response guard live in production.
        #
        # Stage 1 (state-claim guard) catches the 9:18 PM "11 trades in
        # hold queue" incident class: specific portfolio/CRM/system/market
        # assertions without a backing tool call get suppressed with an
        # honest meta-message.
        #
        # Stage 2 (Claude oracle peer review) runs only when the draft
        # contains concrete recommendations (TICKER at X%, $X in TICKER,
        # verb+ticker+sizing, allocation prescriptions). Adds 25-70s
        # latency on those turns only; pure conversation has zero
        # latency cost. Oracle failures/timeouts degrade gracefully:
        # ship the draft with an unavailability footer rather than
        # blocking the conversation.
        #
        # Whole block wrapped in try/except -- a bug in the guard
        # cannot break the agent loop.
        try:
            import iron_mind_fabrication_detector as _GUARD29B

            # ORACLE_MOD is imported at module load in a try/except --
            # if Claude CLI isn't installed or boot failed, the name
            # won't exist at module scope. Fall back to None (Stage 1
            # only) rather than NameError'ing every turn.
            _oracle_fn = None
            try:
                _oracle_fn = ORACLE_MOD.claude_oracle
            except (NameError, AttributeError):
                _oracle_fn = None

            # 2026-07-01, Alex: "we don't need a second opinion" + "max
            # compounding." The footer is dead (silent advisory), so the oracle's
            # output no longer touches what Alex sees — it only feeds the disk
            # truth-net / oversight watcher. Running it IN the response path
            # therefore taxed every recommendation turn up to the oracle timeout
            # (25-90s) for zero user-visible benefit. So we now:
            #   1) decide + ship SYNCHRONOUSLY on the fast deterministic guards
            #      only — Stage-1 state-claim suppress + spine check, via
            #      oracle_fn=None (the documented zero-latency dormancy path);
            #   2) run the silent oracle truth-net OFF the response path, in a
            #      daemon thread, purely for its disk-logging side effect.
            # Shipped text is byte-identical to the old sync path (footer dead ⇒
            # payload == clean draft in every Stage-2 outcome); Alex just gets it
            # up to ~90s sooner. GUARD29B_ADVISORY_FOOTER=1 (debug) makes the
            # footer user-visible again, so that path stays synchronous.
            _footer_debug = os.environ.get(
                "GUARD29B_ADVISORY_FOOTER", "0").strip() == "1"
            _sync_oracle_fn = _oracle_fn if _footer_debug else None
            _result = _GUARD29B.review_response(
                user_message=text,
                draft_response=resp_text,
                tool_calls=tools_made or [],
                oracle_fn=_sync_oracle_fn,
            )

            if _result.action == "suppress":
                try:
                    _GUARD29B.log_event_to_disk(_result)
                except Exception:
                    pass
                log(f"[GUARD29B] state-claim suppress: "
                    f"flags={[f.get('pattern') for f in _result.state_flags]!r}")
                resp_text = _result.meta_message
            elif _result.action == "ship_with_flag":
                # In prod this is the deterministic spine-check footer (oracle is
                # off-path); in footer-debug mode it may carry the oracle flag.
                if _result.oracle_timed_out:
                    log("[GUARD29B] oracle review timed out; shipping clean")
                elif _result.oracle_flagged:
                    log(f"[GUARD29B] oracle flagged (silent, logged): "
                        f"severity={_result.oracle_severity!r} "
                        f"concern={_result.oracle_concern!r}")
                    try:
                        _GUARD29B.log_event_to_disk(_result)
                    except Exception:
                        pass  # diagnostics are best-effort
                else:
                    log("[GUARD29B] shipping with deterministic flag")
                resp_text = _result.payload
            # else: action == "ship", resp_text stays as-is (no change)

            # Silent oracle truth-net, OFF the response path (prod only). Fires
            # the real oracle review in the background so its flags still reach
            # the disk diagnostics / oversight watcher — without taxing latency.
            # Only when the answer actually shipped (Stage-1 already passed) and
            # a real oracle is available; footer-debug keeps it synchronous above.
            if (not _footer_debug and _oracle_fn is not None
                    and _result.action in ("ship", "ship_with_flag")):
                _spawn_silent_oracle_net(
                    text, resp_text, list(tools_made or []), _oracle_fn)
        except Exception as _g29b_e:
            log(f"[GUARD29B] guard error (non-fatal, shipping draft): "
                f"{type(_g29b_e).__name__}: {_g29b_e}")

        append_turn("assistant", resp_text)
        if tools_made:
            tool_names = ", ".join(set(t["name"] for t in tools_made))
            log(f"[AGENT] used: {tool_names}")
        # operator-initiated response: tag for CRITICAL bypass
        # so the blocklist / preamble strip / throttle never silently drop a
        # direct reply to Alex's text question. Conversational responses are
        # ALWAYS delivered, regardless of content. The blocklist still applies
        # to UNSOLICITED messages (proactive pings, cron, scheduled briefings,
        # etc.) — those use their own tags (ambient/briefing/cron_status) and
        # legitimately get filtered for fluff.
        tg_send(resp_text, tag="operator_question_answer")
    except Exception as e:
        log(f"[HANDLE] {traceback.format_exc()}")
        # Step 7: log full traceback + send English summary (never raw str(e))
        try:
            import iron_mind_error_handling as _EH
            _summary = _EH.tg_safe_err("agent", e)
        except Exception:
            _summary = "agent: Internal error. Logged for diagnosis."
        tg_send(_summary, tag="operator_question_answer")


def handle(update, _replay: bool = False):
    """Phase 2A.27 wrapper — every Alex-initiated message processed inside this
    function is marked operator-conversation-active on the thread. Any tg_send
    issued during the window (response to text/photo/voice, slash-command
    reply, error message, etc.) gets force-tagged operator_question_answer so
    surgeon's blocklist / preamble strip / throttle never silently drop a
    direct reply. Conversational responses to operator questions ALWAYS ship,
    regardless of content. Unsolicited paths (cron, briefings, watchers) do
    NOT enter this scope, so they remain filterable for noise/fluff.
    """
    cid = None
    if isinstance(update, dict):
        msg = update.get("message") or {}
        if isinstance(msg, dict):
            chat = msg.get("chat") or {}
            if isinstance(chat, dict):
                cid = str(chat.get("id") or "")
    with _OperatorConversationScope(cid):
        return _handle_impl(update, _replay=_replay)



# ── Wire Twilio agent_fn (crew inbox processor) ───────────────────────────────
# agent_chat is now defined — inject into TWILIO so poll_crew_inbox() can
# process crew messages through the full tool-calling loop.
try:
    if TWILIO is not None:
        def _twilio_agent(prompt: str) -> str:
            resp, _ = agent_chat(prompt, max_iters=4)
            if resp:
                # Strip any conversation-format echo the model may append
                # e.g. "Good. I'll check.\nUser: This is Alex are you working?"
                for _pfx in ("\nUser:", "\nCrew:", "\nAssistant:", "\nModel:"):
                    if _pfx in resp:
                        resp = resp[:resp.index(_pfx)].strip()
                        break
            return resp or "Got your message. Text Alex at (714) 631-7451 if urgent."
        TWILIO.configure(agent_fn=_twilio_agent)
        log("[TWILIO] agent_fn wired — crew inbox polling ACTIVE")
except Exception as _tw_wire_err:
    log(f"[TWILIO] agent_fn wire failed: {_tw_wire_err}")


# ════════════════════════════════════════════════════════════════
# SCHEDULER — cron-style automatic check-ins via the agent loop
# ════════════════════════════════════════════════════════════════
#
# All scheduled events go through agent_chat() so they share the same
# tool-calling discipline as user-initiated turns. The cron decides WHEN;
# the agent decides WHAT to say (after looking up real state).

def cron_weekly_summary():
    """Sunday 9 PM — honest assessment of the week."""
    log("[CRON] weekly summary")
    week = TOOLS.get_week_summary()
    profile = TOOLS.get_profile()
    g = profile.get("goals", {})
    ctx = (
        f"Sunday 9 PM weekly summary. Honest, no trophies. "
        f"Meals logged: {week['meals_count']}. "
        f"Avg calories: {week['avg_daily_calories']} (target {g.get('calories', 2000)}). "  # [T50] default avoids None
        f"Avg protein: {week['avg_daily_protein']}g (target {g.get('protein', 200)}g). "  # [T50] default avoids None
        f"Workouts: {week['workouts_count']}/{g.get('training_days', 5)}. "  # [T50] default avoids None
        f"Output: body assessment + mind assessment + ONE specific adjustment for next week. "
        f"No preamble, no trophies, no coaching tone. Speak as a peer."
    )
    # use call_lite_simple instead of full agent_chat loop.
    # All data is pre-computed; no tools needed for a weekly recap message.
    resp_text = call_lite_simple(
        ctx,
        system=(
            "You are Apollo. Give Alex a direct Sunday evening week review. "
            "Body facts + mind facts + one adjustment. Under 120 words. No bullets, "
            "no headers, no sign-off. Speak like a peer, not a coach."
        ),
        max_tokens=400,
    )
    if resp_text and len(resp_text) > 30:
        append_turn("assistant", resp_text, tag="cron:weekly")
        tg_send(resp_text, tag="WEEKLY")


def cron_thesis_trigger_sentinel():
    """6:30 AM PT daily -- proactive thesis-trigger surveillance of the MAIN
    portfolio. Runs `iron_mind_trader.py triggers` as a decoupled subprocess
    (read-only: research each position's logged exit triggers vs live data/news,
    Telegram-alert Alex on any fire). Never trades, never blocks the brain.

    2026-06-09 -- no longer fire-and-forget: we WAIT for the subprocess (we're
    already on a daemon thread), stamp sentinel_last_ok.txt on a clean exit, and
    Telegram Alex on a non-zero exit or hang. A silent sentinel death used to be
    invisible: the thing guarding the main book could not-run and nothing noticed."""
    log("[CRON] thesis-trigger sentinel")
    try:
        import subprocess as _sp, sys as _sys, os as _os
        _base = _os.path.dirname(_os.path.abspath(__file__))
        _script = _os.path.join(_base, "iron_mind_trader.py")
        _ok_stamp = _os.path.join(_base, "data", "sentinel_last_ok.txt")
        _proc = _sp.Popen([_sys.executable, _script, "triggers"],
                          creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
        try:
            _rc = _proc.wait(timeout=45 * 60)
        except _sp.TimeoutExpired:
            log("[CRON trigger_sentinel] TIMEOUT after 45 min -- killing")
            try:
                _proc.kill()
            except Exception:
                pass
            try:
                tg_send("⚠ Thesis-trigger sentinel HUNG (45 min timeout, killed). The main book "
                        "was NOT trigger-checked today -- run `python iron_mind_trader.py triggers` "
                        "manually or check the log.", tag="portfolio_alert")
            except Exception:
                pass
            return
        if _rc == 0:
            try:
                open(_ok_stamp, "w", encoding="utf-8").write(
                    datetime.now(PACIFIC).isoformat(timespec="seconds"))
            except Exception:
                pass
            log("[CRON trigger_sentinel] completed clean (exit 0)")
        else:
            log(f"[CRON trigger_sentinel] FAILED exit={_rc}")
            try:
                tg_send(f"⚠ Thesis-trigger sentinel FAILED (exit {_rc}). The main book was NOT "
                        "trigger-checked today -- check the log and rerun.", tag="portfolio_alert")
            except Exception:
                pass
    except Exception as e:
        log(f"[CRON trigger_sentinel] {e}")
        try:
            tg_send(f"⚠ Thesis-trigger sentinel could not launch: {e}", tag="portfolio_alert")
        except Exception:
            pass


# Sunday 18:00 PT weekly strategic brief.


# Sunday 18:00 PT L7+L8 strategic review. Reviews active
# experiments whose measurement_due has passed, runs OutcomeAnalyzer,
# adds winners to StrategyLibrary, refreshes calibration. Silent unless
# something completes — only logs.
# hourly evolution sweep, skipping the night quiet hours.




# ════════════════════════════════════════════════════════════════
# SELF-EVOLUTION ENGINE — 20-year growth architecture
# Iron Mind proposes, stages, and implements its own upgrades.
# New AI tech, new capabilities, new tools — all evaluated and
# integrated without waiting for Ismael to ask.
# ════════════════════════════════════════════════════════════════




# REAL-TIME LOG WATCHER — fires self-healing the moment errors appear
# ════════════════════════════════════════════════════════════════
_HEALED_FINGERPRINTS: set = set()   # prevent re-healing the same error burst


# Per-tier circuit breaker. After a tier hits its daily_cap
# PROACTIVE_BREAKER_TRIP_HITS times in one Pacific day, the tier is tripped
# and ALL further attempts (for that tier, that day) are short-circuited
# without a Gemini call. CRITICAL has no daily_cap so it never trips. The
# breaker state lives inside data/proactive.json under "breaker_hits" +
# "tripped_tiers" and naturally resets on a new day (by date key).
PROACTIVE_BREAKER_TRIP_HITS = 2




# ════════════════════════════════════════════════════════════════
# SENTINEL HEARTBEAT WATCHER — Phase 2A.88.1
# Sentinel writes data/sentinel_heartbeat.json every probe cycle.
# This thread detects a hung/dead sentinel and alerts via Telegram.
# ════════════════════════════════════════════════════════════════









# ════════════════════════════════════════════════════════════════
# MAIN
# ════════════════════════════════════════════════════════════════


# ============================================================================
# RETIRED EXECUTION LAYER (2026-06-09 decomposition, stage 1)
# ============================================================================
# This module is a LIBRARY now. Its standalone runtime -- main() with Telegram
# polling, the v6 scheduler_loop + daily-digest crons, the proactive/log-error/
# sentinel-heartbeat watcher daemons, and the watchdog.py supervisor chain --
# was retired when the bots moved to iron_mind_telegram (2026-06-02) and the
# dead remainder was removed 2026-06-09 (it ran NOWHERE: pm2 resurrect is the
# only boot path and it launches telegram/mcp/trader, never this file).
# Live replacements: iron_mind_telegram boots the brain + TASKS scheduler +
# ops sentinel + critical crons (02:00 backup, 06:30 thesis sentinel).
if __name__ == "__main__":
    raise SystemExit(
        "iron_mind_v6 is a library (imported by iron_mind_telegram / iron_mind_mcp). "
        "There is no standalone mode -- start the stack with: pm2 resurrect.")
