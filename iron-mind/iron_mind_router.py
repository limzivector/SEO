"""
iron_mind_router.py — LLM-powered intent router for Iron Mind

Replaces the 324-string _classify_turn_mode() classifier with a smarter
LLM-based router that handles natural language edge cases gracefully.

Architecture:
  1. Fast pre-checks (zero cost) — slash commands, scheduled tasks, action verbs
  2. Cache lookup (md5 hash, 5-min TTL, 500-entry LRU)
  3. LLM classification via call_lite_simple (Tier.REFLEX / gemini-3.1-flash-lite)
  4. Legacy fallback if LLM fails (mirrors key _classify_turn_mode logic)

Returns: dict with mode, domain, confidence, source
  mode     : "advisor" | "agent"
  domain   : "intellectual" | "financial" | "strategic" | "conversational" |
             "operational" | "health" | "research"
  confidence: 0.0–1.0
  source   : "fast" | "cache" | "llm" | "fallback"
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from workspace_state_hub import BlackboardLedger as _BlackboardLedger

_ledger = _BlackboardLedger()

# ── Cache ───────────────────────────────────────────────────────────────────
_CACHE: dict = {}          # hash -> (result_dict, timestamp)
_CACHE_TTL   = 300         # seconds (5 min)
_CACHE_MAX   = 500         # entries before LRU eviction

# ── Action verbs that always mean "agent" (requires tools) ──────────────────
_ACTION_VERBS = {
    "schedule", "send", "create", "update", "dispatch", "add", "remove",
    "pull", "get", "show", "log", "track", "find", "fetch", "book",
    "delete", "build", "deploy", "fix", "run", "check", "call", "text",
    "email", "invoice", "quote", "hire", "set", "list", "cancel", "move",
    "open", "close", "post", "reply", "forward", "remind", "ping", "launch",
    "install", "restart", "kill", "push", "commit", "sync", "start", "stop",
}

# ── Triad sub-agent intent matchers ─────────────────────────────────────────
_CLAUDE_CODE_MATCHERS = re.compile(
    r"\b(fix|patch|edit|write|update|refactor|debug|compile|pytest|test[\s\-_]run|syntax)\b",
    re.IGNORECASE
)
_ANTIGRAVITY_MATCHERS = re.compile(
    r"\b(architecture|dependency|structural|cross\-module|system\-audit|database|repository|schema|migration)\b",
    re.IGNORECASE
)

_PORTFOLIO_NL_PATTERNS = re.compile(
    r"\bcowboy\b|"
    r"\b(rebalance|rebalancing|optimize|optimizer|concentrate|allocation|screener|radar|hbm|hynix|sandisk|micron)\b|"
    r"\b(show|check|audit|view|get|pull|display|list|track|refresh|brief|sync|update)\s+(?:me\s+)?(?:my\s+)?(holdings|positions|portfolio|rh|robinhood|roth|ira|assets|balances|net\s*worth)\b|"
    r"\b(?:my\s+)?(holdings|portfolio|rh|robinhood|roth|ira|net\s*worth|asset\s+balances)\s+(status|summary|snapshot|check|audit|value|worth|balance|performance|perf|stream)\b|"
    r"\b(what\s+(do\s+)?i\s+(own|have)|how\s+much\s+(am\s+i\s+up|is\s+my\s+portfolio))\b|"
    r"^\s*(?:show\s+)?(?:my\s+)?(holdings|positions|portfolio)\s*$",
    re.IGNORECASE
)

_HEALTH_NL_PATTERNS = re.compile(
    r"\b(macros|calories|protein|carbs|fat|nutrition|diet|meal|meals|workout|workouts|gym|exercise|exercises|weight|bodyfat|sleep)\b",
    re.IGNORECASE
)

# ── LLM system prompt ───────────────────────────────────────────────────────
_ROUTER_SYSTEM = """You are Apollo's routing engine. Classify the user's message into the correct routing mode.

MODES:
- "advisor" — Pure judgment, intellectual, conversational, or opinion questions. No tools needed. Fast single-pass Claude Opus response.
- "agent"   — Requires tools, data fetches, CRM actions, scheduling, calculations, or any operational execution.

DOMAINS:
- "intellectual"   : Philosophy, history, concepts, literature, science, ideas, "tell me about X", "explain X", "who was X"
- "financial"      : Stocks, investments, portfolio, markets, valuations, trade analysis
- "strategic"      : Business decisions, hiring, deals, partnerships, "should I/we" questions
- "conversational" : Follow-ups, casual chat, opinions on prior response, single-word reactions
- "operational"    : Tasks, scheduling, calendar, CRM, dispatch, invoices, logistics
- "health"         : Nutrition, macros, workouts, sleep, body metrics, habits
- "research"       : Multi-step research, data pulls, competitive analysis, deep dives

ROUTING RULES (in strict priority order):
1. Slash commands (/...) → agent / operational
2. "[task scheduled]" or "[task forced]" prefix → agent / operational
3. Portfolio tracking, holdings requests, or "cowboy account" checks → agent / financial
4. Wellness queries, macros, sleep, diet, or workout tracking → agent / health
5. Action verb as FIRST WORD (schedule, send, create, get, show, fix, run, check, call, email, invoice, etc.) → agent
6. "tell me about", "explain", "who was", "who is", "what is", "what was", "why did", "how does" → advisor / intellectual
7. Philosophy, literature, psychology, history questions → advisor / intellectual
8. Stock opinion without data fetch ("is NVDA overvalued?", "bull case for X", "X vs Y") → advisor / financial
9. Business judgment ("should I hire", "is this a good deal", "honest opinion") → advisor / strategic
10. Pure follow-up ("interesting", "go on", "why that", "really?", "continue", "elaborate") → advisor / conversational
11. Short question with ? and no action verb → advisor
12. Default: agent

Respond with ONLY valid JSON on one line, no markdown, no explanation:
{"mode":"advisor","domain":"intellectual","confidence":0.92,"reason":"philosophy question"}"""


def classify_intent(user_msg: str, call_lite_fn, log_fn=None) -> dict:
    """
    Classify user message intent using LLM with cache and fallback.

    Args:
        user_msg     : The user's raw message text
        call_lite_fn : call_lite_simple(prompt, system, max_tokens) reference
        log_fn       : Optional logging function

    Returns dict:
        mode       : "advisor" | "agent"
        domain     : domain string
        confidence : 0.0–1.0
        source     : "fast" | "cache" | "llm" | "fallback"
        reason     : short explanation string
    """
    def _log(msg):
        if log_fn:
            try:
                log_fn(msg)
            except Exception:
                pass

    if not user_msg:
        return _make(mode="agent", domain="operational", conf=1.0, source="fast", reason="empty message")

    stripped = user_msg.strip()
    lower    = stripped.lower()

    # ── 1. Fast pre-checks (zero LLM cost) ──────────────────────────────────
    if stripped.startswith("/"):
        return _make("agent", "operational", 1.0, "fast", "slash command")

    if lower.startswith("[task scheduled]") or lower.startswith("[task forced]"):
        return _make("agent", "operational", 1.0, "fast", "scheduled task")

    if _PORTFOLIO_NL_PATTERNS.search(lower):
        return _make("agent", "financial", 1.0, "fast", "portfolio natural language pattern")

    if _HEALTH_NL_PATTERNS.search(lower):
        return _make("agent", "health", 1.0, "fast", "health/wellness natural language pattern")

    first_words = set(lower.split()[:4])
    if first_words & _ACTION_VERBS:
        return _make("agent", "operational", 0.97, "fast", f"action verb: {first_words & _ACTION_VERBS}")

    # ══════════════════════════════════════════════════════════════════════════
    # TRIAD SUB-AGENT INTENT ROUTING OVERRIDE
    # Runs after slash/task/action-verb fast checks, before cache lookup.
    # On match: appends event to ledger for out-of-process daemon pickup,
    # then returns immediately — no LLM cost incurred.
    # ══════════════════════════════════════════════════════════════════════════
    _tc_id = hashlib.md5(stripped.encode("utf-8", errors="replace")).hexdigest()
    if _ANTIGRAVITY_MATCHERS.search(lower):
        try:
            _ledger.append_event(
                task_context_id=_tc_id,
                origin_agent="ANTIGRAVITY",
                state="STRATEGY_SIGNAL_TRIGGERED",
                payload={"query": stripped[:600], "matched_by": "antigravity_regex"}
            )
        except Exception as _le:
            _log(f"[ROUTER] ledger append failed (antigravity): {_le}")
        return _make("agent", "research", 0.95, "fast", "antigravity engineering signal match")
    if _CLAUDE_CODE_MATCHERS.search(lower):
        try:
            _ledger.append_event(
                task_context_id=_tc_id,
                origin_agent="CLAUDE_CODE",
                state="TASK_DISPATCHED",
                payload={"query": stripped[:600], "matched_by": "claude_code_regex"}
            )
        except Exception as _le:
            _log(f"[ROUTER] ledger append failed (claude_code): {_le}")
        return _make("agent", "operational", 0.95, "fast", "claude code surgical edit match")
    # ══════════════════════════════════════════════════════════════════════════

    # ── 2. Cache lookup ──────────────────────────────────────════════════════
    msg_hash = hashlib.md5(stripped.encode("utf-8", errors="replace")).hexdigest()
    now = time.time()
    if msg_hash in _CACHE:
        cached_result, cached_ts = _CACHE[msg_hash]
        if now - cached_ts < _CACHE_TTL:
            out = dict(cached_result)
            out["source"] = "cache"
            return out

    # ── 3. LLM classification ────────────────────────────────────────────────
    prompt = f"Classify this message (respond with JSON only):\n\n{stripped[:600]}"
    try:
        raw = call_lite_fn(prompt, _ROUTER_SYSTEM, max_tokens=120)
        if raw:
            raw = raw.strip()
            # Strip markdown fences if model disobeys
            if "```" in raw:
                m = re.search(r'\{[^}]+\}', raw, re.DOTALL)
                raw = m.group(0) if m else raw
            # Attempt strict JSON parse first
            parsed = None
            try:
                parsed = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                # Truncated JSON (max_tokens cutoff) — extract fields via regex
                _log(f"[ROUTER] JSON parse failed, trying regex on: {raw[:80]!r}")
                m_mode   = re.search(r'"mode"\s*:\s*"(advisor|agent)"', raw)
                m_domain = re.search(r'"domain"\s*:\s*"([a-z]+)"', raw)
                m_conf   = re.search(r'"confidence"\s*:\s*([\d.]+)', raw)
                m_reason = re.search(r'"reason"\s*:\s*"([^"]*)"', raw)
                if m_mode:
                    parsed = {
                        "mode":       m_mode.group(1),
                        "domain":     m_domain.group(1) if m_domain else "operational",
                        "confidence": float(m_conf.group(1)) if m_conf else 0.75,
                        "reason":     m_reason.group(1) if m_reason else "regex-extracted",
                    }
            if parsed:
                mode   = parsed.get("mode", "agent")
                if mode not in ("advisor", "agent"):
                    mode = "agent"
                domain = parsed.get("domain", "operational")
                conf   = float(parsed.get("confidence", 0.8))
                reason = parsed.get("reason", "")
                result = _make(mode, domain, conf, "llm", reason)
                _log(f"[ROUTER] {mode} domain={domain} conf={conf:.2f} src=llm reason={reason!r}")
                _cache_set(msg_hash, result, now)
                return result
    except Exception as e:
        _log(f"[ROUTER] LLM classify failed ({e}) — using legacy fallback")

    # ── 4. Legacy string fallback ────────────────────────────────────────────
    mode = _legacy_classify(lower, first_words)
    _log(f"[ROUTER] {mode} src=fallback")
    return _make(mode, "unknown", 0.6, "fallback", "legacy classifier")


# ── Helpers ──────────────────────────────────────────────────────────────────

def _make(mode, domain, conf, source, reason=""):
    return {"mode": mode, "domain": domain, "confidence": conf,
            "source": source, "reason": reason}


def _cache_set(msg_hash, result, ts):
    global _CACHE
    if len(_CACHE) >= _CACHE_MAX:
        oldest = min(_CACHE, key=lambda k: _CACHE[k][1])
        del _CACHE[oldest]
    _CACHE[msg_hash] = (result, ts)


def _legacy_classify(lower: str, first_words: set) -> str:
    """
    Mirrors the most important logic from _classify_turn_mode() as a safety net.
    Operates on pre-lowercased message and pre-computed first_words set.
    """
    # Fast natural language overrides
    if _PORTFOLIO_NL_PATTERNS.search(lower) or _HEALTH_NL_PATTERNS.search(lower):
        return "agent"

    # Action verbs → agent
    if first_words & _ACTION_VERBS:
        return "agent"

    # Data-request phrases → agent
    _DATA_PATTERNS = (
        "show me", "pull up", "get me", "fetch", "what's my", "what are my",
        "how much", "how many", "current price", "live price", "run a report",
        "check the", "check my", "look up", "pull my",
    )
    if any(p in lower for p in _DATA_PATTERNS):
        return "agent"

    # Financial judgment (short) → advisor
    _FINANCIAL = (
        "is overvalued", "is undervalued", "should i buy", "should i sell",
        "should i hold", "worth buying", "worth selling", "bull case", "bear case",
        " vs ", " versus ", "deep dive", "compare ", "better investment",
        "what do you think of ", "thoughts on ", "opinion on ", "worth a buy",
        "analyze ", "analysis of", "break down ",
    )
    if any(s in lower for s in _FINANCIAL):
        return "advisor"

    # Strategic judgment → advisor
    _STRATEGIC = (
        "should we hire", "should i hire", "is this a good deal",
        "is this worth", "honest opinion", "honest take", "be real with me",
        "is this smart", "is this a bad idea", "is this a good idea",
        "red flag", "green flag", "is this legit", "out of 10",
    )
    if any(s in lower for s in _STRATEGIC):
        return "advisor"

    # Intellectual / conversational → advisor
    _ADVISOR = (
        "tell me about", "explain ", "who was ", "who is ", "what is ",
        "what was ", "why did ", "why does ", "why is ", "how does ", "how did ",
        "philosophy", "history of", "stoic", "dostoevsky", "nietzsche",
        "interesting", "go on", "why that", "elaborate", "say more",
        "is your favorite", "your favorite", "you'd go with", "you agree",
        "do you think", "really?", "seriously?", "for real?", "you said",
        "you mentioned", "so you're", "what about", "how so", "how come",
        "tell me more", "continue", "i like that", "disagree", "fair point",
        "you sure", "are you sure", "so why", "ok but",
    )
    if any(s in lower for s in _ADVISOR):
        return "advisor"

    # Short question with ? → advisor
    if len(lower) < 120 and "?" in lower and not (first_words & _ACTION_VERBS):
        return "advisor"

    # Default
    return "agent"
