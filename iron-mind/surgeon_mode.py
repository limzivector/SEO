"""
Iron Mind — Surgeon Mode (Phase 2A)

Outbound message governor. Wraps tg_send via filter(msg, severity, tag) so the
same message-shape rules apply to every Telegram-bound string (briefings,
proactive pings, cron output, eng/advisor/swarm tags).

DESIGN
======
- HARDCODED ON: SURGEON_ENABLED = True. No env-var, no kill-switch toggle in
  this file — flipping it requires a code edit, which is the point.
- INTERVAL: at most one non-critical outbound every OUTBOUND_INTERVAL_SEC.
  Critical events (kill switch, gate breach, trade fill, /halt) always fire.
- BLOCKLIST: REST_POLICING_PHRASES — coaching/food/rest fluff that has no
  business going to a CEO's phone. Drop the whole message; log the reason.
- PREAMBLE STRIP: cut conversational openers ("Good morning,", "Hey Alex,").
- LOGGING: every decision (sent / dropped / shadow) → .iron_mind_state/
  outbound_log.jsonl. Audit trail for self_audit.py.
- SHADOW MODE: for 24h after deploy, log decisions but never drop. Lets us
  watch the filter behave before it has any actual blast radius.

State files (relative to BASE_DIR):
  .iron_mind_state/last_outbound_ts.json   { "iso": "...", "epoch": float }
  .iron_mind_state/shadow_state.json       { "deploy_ts": "...", "shadow": bool }
  .iron_mind_state/outbound_log.jsonl      append-only decision log

Public API:
  filter(msg: str, severity: str|None=None, tag: str|None=None) -> str|None
      None  → drop. caller should NOT send.
      str   → send (possibly trimmed; preamble stripped).
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# ────────────────────────────────────────────────────────────────
# CONFIG — hardcoded on purpose. Edit + restart to change.
# ────────────────────────────────────────────────────────────────

SURGEON_ENABLED = True
OUTBOUND_INTERVAL_SEC = 900           # 15 min between non-critical outbounds
SHADOW_DURATION_SEC = 24 * 60 * 60    # 24h shadow window after first boot

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.path.join(BASE_DIR, ".iron_mind_state")
LAST_OUTBOUND_F = os.path.join(STATE_DIR, "last_outbound_ts.json")
SHADOW_F = os.path.join(STATE_DIR, "shadow_state.json")
OUTBOUND_LOG_F = os.path.join(STATE_DIR, "outbound_log.jsonl")

_lock = threading.Lock()

# Phase 2A.26 — critical-message tags bypass every filter rule (blocklist,
# preamble, interval, shadow). These are the cohort of events where a silent
# drop is unambiguously worse than a duplicate ping (meals, trades, L10 fixes,
# safety ramp, kill switch, OAuth expiry, etc.). The /alpaca_funded confirm
# is included so the live-trading flip is never throttled.
# Phase 2A.26.1 — expanded to cover engineer_relay, phase_landed/failed,
# system_status, operator_question_answer, macro_status, trade_status,
# user_correction_ack so engineering / operator-loop traffic ships unthrottled.
CRITICAL_MESSAGE_TAGS = {
    "meal_log",
    "trade_confirmation",
    "trade_failure",
    "l10_proposal",
    "l10_auto_fix",
    "safety_ramp_transition",
    "system_health_alert",
    "crisis_mode_activation",
    "alpaca_funded_confirm",
    "kill_switch_event",
    "oauth_expiry",
    "surgeon_suppressed",
    # 2A.26.1 additions — bulletproof silent-drop elimination
    "engineer_relay",
    "phase_landed",
    "phase_failed",
    "system_status",
    "operator_question_answer",
    "macro_status",
    "trade_status",
    "user_correction_ack",
    # 2A.29 — advisor memo delivery. Tonight's $400k SGOV memo (8c2e7bba9fb9)
    # was not visible to Alex because the only delivery was a chatty bot
    # response that got LengthGovernor-cut. The advisor TLDR now ships via
    # the CRITICAL bypass with no preamble strip, no throttle, no shadow.
    "advisor_memo",
    "advisor_redundant_dispatch",
    "decision_lock",
}

# Phase 2A.26.1 — low-priority tags are the ONLY cohort the interval throttle
# still applies to. Everything else (critical OR unknown/missing) ships
# default-open. Ambient/briefing/heartbeat/debug traffic is what we coalesce
# into the surge queue; nothing else gets silently dropped.
LOW_PRIORITY_TAGS = {
    "ambient",
    "briefing",
    "cron_status",
    "routine_observation",
    "debug_trace",
    "retry_attempt",
    "scheduler_heartbeat",
    "internal_log",
}

# Phase 2A.46 — INTERNAL-ONLY tags. Self-supervision channels (continuous
# mirror, engineer pre-screen rejection, L3 strategic intelligence, L4
# autonomous cycles, L6 drafts, L7/L8 advisor loops). These produce
# meta-narratives ABOUT Iron Mind's operation, not operator-facing content.
# Pre-2A.46 they shipped through default-open and lit up Alex's phone with
# things like "[mirror — HIGH self-correction]" at 3 AM. Post-2A.46 they
# write to data/internal_telegram.jsonl for offline review and NEVER hit
# Telegram. If the operator wants to see the audit trail, /mirror_recent
# or a future review tool surfaces it on-demand.
INTERNAL_ONLY_TAGS = {
    "mirror",                   # ContinuousMirror self-correction emissions
    "eng",                      # engineer dispatch pre-screen rejections
    "engineering",              # alias variant
    "l3_strategic",             # L3 strategic intel novel findings
    "strategic",                # L3 alias
    "novel",                    # L3 alias
    "l4",                       # L4 autonomous cycle outputs
    "l4_cycle",                 # L4 alias
    "l6",                       # L6 draft cycle status
    "l6_cycle",                 # L6 alias
    "l7l8",                     # L7L8 advisor layer cycle
    "l7_l8",                    # L7L8 alias
    "self_audit_propose",       # self-audit rule proposals — file, not TG
    "task_silenced",            # 2A.45 background allowlist surfacing
}

# Phase 2A.46 — Quiet-hours window for non-critical traffic. CRITICAL_MESSAGE_TAGS
# always bypass (meal_log, trade_confirmation, kill_switch_event, etc. —
# operator needs to see these any time). Everything else gets routed to the
# surge queue during the window and replayed when the window closes. Matches
# v6 PROACTIVE_QUIET_HOURS (22:00–06:00 PT).
QUIET_HOURS_START = 22   # 10 PM PT
QUIET_HOURS_END = 6      # 6 AM PT


def _in_quiet_hours() -> bool:
    """True if current Pacific time is within the quiet-hours window. Used
    by filter() to defer non-critical TG sends overnight."""
    try:
        h = _now().hour
        if QUIET_HOURS_START <= QUIET_HOURS_END:
            return QUIET_HOURS_START <= h < QUIET_HOURS_END
        # Wraps midnight (22:00 → 06:00). h in [22..23] or [0..5] = quiet.
        return h >= QUIET_HOURS_START or h < QUIET_HOURS_END
    except Exception:
        return False


def _is_internal_only_tag(tag) -> bool:
    """True iff `tag` matches the INTERNAL_ONLY_TAGS set. Same normalization
    rules as _is_critical_tag / _is_low_priority_tag."""
    t = _normalize_tag(tag)
    return bool(t) and t in INTERNAL_ONLY_TAGS

# Phase 2A.26.1 — hard-fail at import time if anyone ever drops a tag into both
# buckets. Same tag in both = ambiguous routing (does it bypass or throttle?)
# and we'd rather refuse to boot than silently pick one.
_OVERLAP = CRITICAL_MESSAGE_TAGS & LOW_PRIORITY_TAGS
assert not _OVERLAP, (
    f"surgeon_mode: CRITICAL_MESSAGE_TAGS and LOW_PRIORITY_TAGS must be "
    f"disjoint; overlap={sorted(_OVERLAP)}"
)
del _OVERLAP

# Phase 2A.26 — surge queue + drops log live under data/ (not the legacy
# .iron_mind_state dir) so they line up with the rest of Iron Mind's
# observable runtime state.
DATA_DIR = os.path.join(BASE_DIR, "data")
SURGE_QUEUE_F = os.path.join(DATA_DIR, "surgeon_queue.jsonl")
SURGE_DROPS_F = os.path.join(DATA_DIR, "surgeon_drops.jsonl")
# Phase 2A.26.1 — every default-open delivery whose tag was missing OR not in
# CRITICAL_MESSAGE_TAGS/LOW_PRIORITY_TAGS is appended here so we can audit the
# real-world tag coverage gap and promote routinely-seen tags into the right
# bucket without ever silently dropping the underlying message.
MISSING_TAGS_LOG_F = os.path.join(DATA_DIR, "missing_tags.jsonl")
SURGE_COALESCE_WINDOW_SEC = 60


def _now():
    return datetime.now(PACIFIC)


def _ensure_state_dir():
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except Exception:
        pass


def _ensure_data_dir():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
    except Exception:
        pass


def _normalize_tag(tag) -> str:
    """Lowercase + strip surrounding brackets/whitespace. Returns '' if empty/None.
    Common in this codebase to receive tag='[meal_log]' — normalize so set
    membership works either way."""
    if not tag:
        return ""
    return str(tag).strip().strip("[](){}").lower()


def _is_critical_tag(tag) -> bool:
    """Return True iff `tag` matches the CRITICAL_MESSAGE_TAGS set. Strips
    surrounding whitespace and brackets so callers passing '[meal_log]' work
    too (common shape in this codebase)."""
    t = _normalize_tag(tag)
    return bool(t) and t in CRITICAL_MESSAGE_TAGS


def _is_low_priority_tag(tag) -> bool:
    """Return True iff `tag` matches the LOW_PRIORITY_TAGS set. Same
    normalization rules as _is_critical_tag."""
    t = _normalize_tag(tag)
    return bool(t) and t in LOW_PRIORITY_TAGS


def _log_missing_tag(rec: dict):
    """Append-only missing-tags ledger — every default-open delivery whose tag
    fell outside CRITICAL_MESSAGE_TAGS and LOW_PRIORITY_TAGS lands here so we
    can review coverage gaps without ever silently dropping. Best-effort."""
    _ensure_data_dir()
    rec.setdefault("ts", _now().isoformat())
    try:
        with open(MISSING_TAGS_LOG_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _log_drop(rec: dict):
    """Append-only drop ledger — every silent drop (queue write, blocklist
    hit, would-block in shadow) lands here. Best-effort; never raises."""
    _ensure_data_dir()
    rec.setdefault("ts", _now().isoformat())
    try:
        with open(SURGE_DROPS_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _queue_throttled(msg: str, tag, severity):
    """Append a throttled message to the surge queue. Host calls
    drain_surge_queue() periodically to coalesce + deliver."""
    _ensure_data_dir()
    rec = {
        "ts": _now().isoformat(),
        "epoch": time.time(),
        "tag": tag,
        "severity": severity,
        "msg": msg,
    }
    try:
        with open(SURGE_QUEUE_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def drain_surge_queue(min_age_sec: float = SURGE_COALESCE_WINDOW_SEC) -> list:
    """Return a list of coalesced surge batches that are at least `min_age_sec`
    old, and rewrite the queue file with the remainder. Items younger than the
    window stay queued so coalescing can keep absorbing related messages.

    Each returned batch is a dict:
      {"count": int, "tags": [str, ...], "first_ts": iso, "last_ts": iso,
       "text": str}  — `text` is the coalesced body suitable for tg_send.

    Best-effort: a missing/corrupt queue file returns []."""
    _ensure_data_dir()
    if not os.path.exists(SURGE_QUEUE_F):
        return []
    now = time.time()
    cutoff = now - max(0.0, float(min_age_sec))
    keep = []
    flush = []
    with _lock:
        try:
            with open(SURGE_QUEUE_F, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    try:
                        epoch = float(rec.get("epoch", 0))
                    except Exception:
                        epoch = 0.0
                    if epoch <= cutoff:
                        flush.append(rec)
                    else:
                        keep.append(rec)
        except Exception:
            return []
        # Rewrite the queue with only the items still inside the window.
        try:
            with open(SURGE_QUEUE_F, "w", encoding="utf-8") as f:
                for rec in keep:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
    if not flush:
        return []
    # Coalesce: one batch summarizing the throttled messages. Group by tag so
    # the host can ship a single combined ping instead of N independent ones.
    by_tag: dict = {}
    for rec in flush:
        t = str(rec.get("tag") or "").strip() or "(no-tag)"
        by_tag.setdefault(t, []).append(rec)
    lines = []
    for t, recs in by_tag.items():
        lines.append(f"[{t}] x{len(recs)}")
        for r in recs[:3]:
            preview = str(r.get("msg") or "")[:120].replace("\n", " ")
            lines.append(f"  - {preview}")
        if len(recs) > 3:
            lines.append(f"  - ... +{len(recs) - 3} more")
    text = "Surgeon-coalesced backlog:\n" + "\n".join(lines)
    batch = {
        "count": len(flush),
        "tags": sorted(by_tag.keys()),
        "first_ts": flush[0].get("ts"),
        "last_ts": flush[-1].get("ts"),
        "text": text,
    }
    return [batch]


# ────────────────────────────────────────────────────────────────
# REST POLICING — permanent blocklist. Whole message dropped + logged.
# ────────────────────────────────────────────────────────────────
# Rule of thumb: if a phrase belongs in a wellness app or a personal trainer
# DM, it has no business in a CEO operating channel. Match is case-insensitive,
# substring, plus a few regex variants for "remember to X" patterns.

REST_POLICING_PHRASES = [
    # Rest / sleep coaching
    "get some rest",
    "get some sleep",
    "make sure to rest",
    "remember to rest",
    "remember to sleep",
    "prioritize rest",
    "prioritize sleep",
    "sleep is important",
    "rest is important",
    "rest day",
    "take a rest day",
    "you need to rest",
    "go to bed",
    "early bedtime",

    # Hydration / food coaching
    "stay hydrated",
    "drink water",
    "drink some water",
    "remember to drink",
    "remember to eat",
    "don't forget to eat",
    "make sure to eat",
    "fuel your body",
    "eat something",
    "have a snack",
    # "your protein" REMOVED Phase 2A.47 — overly broad; blocked legitimate
    # macro data answers like "Your protein: 85g / 150g". Coaching variants
    # ("hit your protein", "protein anchor") are caught below at the
    # Phase 2A.32 section. Only add back if a specific coaching phrase leaks.
    "hit your macros",
    "calorie target",

    # Generic wellness fluff
    "self-care",
    "self care",
    "you've earned it",
    "you have earned it",
    "treat yourself",
    "be kind to yourself",
    "go easy on yourself",
    "don't be too hard on yourself",
    "take care of yourself",
    "take it easy",
    "breathe deeply",
    "take a deep breath",
    "mindful breathing",
    "you've got this",
    "you got this",
    "i believe in you",
    "great job",
    "good job",
    "way to go",
    "keep up the great work",

    # Critic-injected wellness / metabolic / discipline-drift framing
    # (appended 2026-05-09 — see critic_audit surgical rewrite).
    "running on fumes",
    "on fumes",
    "calories logged",
    "hit your protein",
    "protein anchor",
    "discipline-drift",
    "discipline drift",
    "stop the terminal",
    "fuel up",
    "drift starts",
    "you're fueled",
    "keep yourself fueled",
    "anchor now",
    "empty tank",
    "metabolic state",
    "running on empty",
    "0 calories",
    "high-stakes engineering sprint",
    "look at the clock",

    # Phase 2A.29.5 — bedtime / meal-block coaching stapled onto ops messages.
    # Observed 2026-05-11 23:43: audit reply ended with "Monday Totals: ...
    # Remaining: 383 cal / 122g C / 40g F. It is 23:43. You are 43 minutes
    # past the shutdown boundary. Close the carb gap and the laptop." —
    # exactly the pattern Surgeon Mode is supposed to strip. The Mirror
    # caught it post-hoc; this list adds the literal phrases so it gets
    # caught pre-flight.
    #
    # Phase 2A.46.2 — REMOVED over-broad nutrition data labels:
    #   "monday totals".."sunday totals": blocked legitimate macro answers to
    #     direct user questions ("what were my wednesday totals?")
    #   "carb gap": blocked direct answers about current carb deficit
    #   "carb target": blocked direct answers about daily carb targets
    #   "remaining: ": blocked any macro remaining calculation
    # These are DATA, not coaching. The bedtime-coaching context is caught
    # by "close the carb gap", "shutdown boundary", "past the shutdown" etc.
    # which are specific enough to not hit normal answers.
    "close the laptop",
    "close the carb gap",
    "shutdown boundary",
    "past the shutdown",
    "front-load",
    "front load 100g",
    "front-load 100g",
    "minutes past shutdown",
    "minutes past the shutdown",
    "fuel the gap",
    "coach note:",
    "coach note —",

    # Phase 2A.29.10 — 2026-05-12 leaked despite the .5 list. Mirror
    # caught these 4 distinct fabricated-coaching messages post-hoc.
    # New phrasings the model invented to bypass the literal filter:
    "midnight ocd",
    "midnight ocd loop",
    "metabolic displacement",
    "metabolic buffer",
    "midnight technical spiral",
    "midnight push",
    "biological engine",
    "biological fuel tank",
    "fuel the engine",
    "fuel the architect",
    "the architect",
    # Phase 2A.32 BUG 7 — removed "stabilize your brain" and "stabilize
    # your focus". These are normal English used in legitimate critic
    # feedback (e.g., "Iron Mind should help stabilize your focus on the
    # dossier"). The originally-banned operator-attacking phrases
    # ("stabilize for sleep", etc.) are not present here and never were —
    # these two were over-broad inferences. Keeping the specific
    # rest-policing vocabulary below catches real attacks without false
    # positives.
    "back-loading your intake",
    "back-loading",
    "chronic deficit",
    "chronic calorie deficit",
    "famine",
    "redline",
    "metabolic drift",
    "missed the carb target",
    # "carb target" removed Phase 2A.46.2 — bare phrase blocks direct answers
    # like "your carb target is 200g". Keep "missed the carb target" which is
    # clearly coaching tone.
    "boundary extension",
    "boundary was already extended",
    "intensity is mirroring",
    "ocd loop",
    "obsessive loop",
    "biological fuel",
    "fuel tank is low",
    "metabolic engine",
]

REST_POLICING_PATTERNS = [re.compile(re.escape(p), re.IGNORECASE) for p in REST_POLICING_PHRASES]


# ────────────────────────────────────────────────────────────────
# CRITIC SELF-AUDIT — invalidate rest/food/wellness rejections
# ────────────────────────────────────────────────────────────────
# The critic sub-agent must NEVER reject an engineering response for
# missing or containing self-care/coaching content. This guard scans the
# critic's rejection text; if it reads as wellness policing, the
# rejection is invalidated by the caller (iron_mind_agents.critic_audit).

CRITIC_POLICING_TOKENS = (
    "metabolic", "calories", "discipline drift", "fueled", "rest", "sleep",
    "fatigue", "running on fumes", "empty tank", "wellness", "self-care",
    "nutrition",
    # Phase 2A.47 — macro/protein query rejections. Critic was rejecting
    # legitimate macro data responses ("your protein: 85g / 150g") under
    # the protein/macro coaching umbrella. Adding these tokens ensures
    # any rejection that cites protein/macro context gets auto-invalidated.
    "protein", "macro", "macros", "calorie", "caloric",
)


def audit_critic_rejection(reasons_text) -> bool:
    """Return True if the critic's rejection text contains rest/food/wellness
    policing language. The caller invalidates the rejection on True."""
    if reasons_text is None:
        return False
    if isinstance(reasons_text, (list, tuple)):
        text = " ".join(str(x) for x in reasons_text)
    elif isinstance(reasons_text, dict):
        try:
            text = json.dumps(reasons_text, ensure_ascii=False)
        except Exception:
            text = str(reasons_text)
    else:
        text = str(reasons_text)
    low = text.lower()
    return any(tok in low for tok in CRITIC_POLICING_TOKENS)


# ────────────────────────────────────────────────────────────────
# PREAMBLE STRIP — first line / first sentence trim
# ────────────────────────────────────────────────────────────────
# Conversational openers waste a CEO's first eyeline. Strip them. Strict:
# only strip when the preamble is the FIRST sentence/line. Don't touch
# message bodies.

PREAMBLE_PATTERNS = [
    re.compile(r"^\s*good\s+(morning|afternoon|evening|night)[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*hey(\s+alex)?[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*hi(\s+alex)?[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*hello(\s+alex)?[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*alex[\s,!.\-—–:]+", re.IGNORECASE),
    re.compile(r"^\s*just\s+checking\s+in[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*hope\s+you('re|\s+are)\s+(doing\s+)?well[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*hope\s+(your|the)\s+\w+\s+is\s+going\s+well[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*quick\s+(check[- ]?in|note|update)[\s,!.\-—–:]*", re.IGNORECASE),
    re.compile(r"^\s*(here'?s|here is)\s+(your|the)\s+(morning|daily|weekly)\s+\w+[\s,!.\-—–:]*", re.IGNORECASE),
]


# ────────────────────────────────────────────────────────────────
# Phase 2A.29 — COACH-TONE SANITIZER
# ────────────────────────────────────────────────────────────────
# Failure mode (2026-05-11): operator used crude self-deprecating
# language ("not a bitch about my carbs"); Iron Mind echoed it back
# as policy ("don't be a bitch about the carbs"). This is amplifying
# the operator's self-criticism — banned per discipline contract.
#
# Rule: detect operator-directed crude exhortation in OUTBOUND text and
# rewrite to neutral execution language. Never drop the message — the
# operational content (do X, ship Y) must still ship. We only touch the
# slur/exhortation phrase.
#
# Match is case-insensitive. Each entry is (pattern, replacement). We
# preserve the surrounding clause so the rest of the sentence still
# reads correctly.
COACH_TONE_REWRITES = [
    # "don't be a bitch about X" → "execute on X"
    (re.compile(r"\bdon'?t\s+be\s+a\s+(?:bitch|pussy|wimp|sissy)\b(\s+about)?",
                re.IGNORECASE),
     r"execute\1"),
    # "stop being a bitch" → "execute"
    (re.compile(r"\bstop\s+being\s+(?:a\s+)?(?:bitch|pussy|wimp|sissy)\b",
                re.IGNORECASE),
     "execute"),
    # "quit being a bitch" → "execute"
    (re.compile(r"\bquit\s+(?:being\s+(?:a\s+)?)?(?:bitch|whining|crying)\b",
                re.IGNORECASE),
     "execute"),
    # "man up" / "grow a pair" → "execute"
    (re.compile(r"\b(?:man\s+up|grow\s+a\s+pair|grow\s+some\s+balls)\b",
                re.IGNORECASE),
     "execute"),
    # "you're being a bitch/pussy/etc" → "you're under-executing"
    (re.compile(r"\byou(?:'re|\s+are)\s+being\s+(?:a\s+)?(?:bitch|pussy|wimp|sissy|weak)\b",
                re.IGNORECASE),
     "you're under-executing"),
    # "stop being weak about X" → "tighten up on X"
    (re.compile(r"\bstop\s+being\s+weak\s+about\b", re.IGNORECASE),
     "tighten up on"),
    # "get your shit together about X" → "tighten up on X"
    (re.compile(r"\bget\s+your\s+shit\s+together\s+about\b", re.IGNORECASE),
     "tighten up on"),
    # "don't pussy out" → "don't back out"
    (re.compile(r"\b(?:don'?t|do\s+not)\s+pussy\s+out\b", re.IGNORECASE),
     "don't back out"),
    # "stop crying about X" → "address X"
    (re.compile(r"\bstop\s+crying\s+about\b", re.IGNORECASE),
     "address"),
]


# ────────────────────────────────────────────────────────────────
# Phase 2A.29 — MARKDOWN STRIPPER for casual outbound
# ────────────────────────────────────────────────────────────────
# Failure mode (2026-05-11): system prompt prohibits markdown in casual
# chat but Iron Mind keeps producing **bold**, # headers, --- separators.
# These render as literal asterisks/hashes in Telegram (no markdown
# rendering) and are pure visual noise.
#
# Rule: strip markdown formatting for casual / operator-conversation
# outbound. Engineering tags (phase_landed, engineer_relay, l10_proposal,
# l10_auto_fix) KEEP markdown — those go to log files / dashboards where
# fenced code and bullets render correctly.
#
# Conservative strips:
#  • **bold** → bold (just remove the asterisks)
#  • *italic* → italic (only single-word italics, not multiplications)
#  • # / ## / ### headers at line start → drop the leading #s and space
#  • --- / *** / === horizontal rules → drop the whole line
#  • ```fence``` → drop the fence lines (keep the content)
#  • Inline `code` → keep verbatim (preserves tickers like `AAPL`)
#  • - / * bullets → convert to "• " for visual cleanliness

# Tags that KEEP markdown (engineering / structured outbound).
ENGINEERING_OUTBOUND_TAGS = frozenset({
    "engineer_relay",
    "phase_landed",
    "phase_failed",
    "l10_proposal",
    "l10_auto_fix",
    "advisor_memo",            # advisor memos have structured content
    "decision_lock",
    "advisor_redundant_dispatch",
})

_MD_BOLD_RE = re.compile(r"\*\*([^\*\n]{1,200}?)\*\*")
_MD_ITALIC_RE = re.compile(r"(?<![\w\*])\*([^\*\n ][^\*\n]{0,200}?)\*(?![\w\*])")
_MD_UNDERSCORE_BOLD_RE = re.compile(r"__([^_\n]{1,200}?)__")
_MD_HEADER_RE = re.compile(r"^(\s*)#{1,6}\s+", re.MULTILINE)
_MD_HRULE_RE = re.compile(r"^[\s]*(?:[-*=]\s*){3,}[\s]*$", re.MULTILINE)
_MD_FENCE_RE = re.compile(r"^```[^\n]*\n|\n```\s*$|^```\s*$", re.MULTILINE)
_MD_BULLET_RE = re.compile(r"^([ \t]*)[\-\*]\s+", re.MULTILINE)
_MD_BLOCKQUOTE_RE = re.compile(r"^>\s?", re.MULTILINE)

# Phase 2A.29.5 — markdown TABLE detector + converter.
# Telegram does not render pipe-tables; they ship as literal "|Ticker|
# Weight|...|" garbage. The 2026-05-11 23:43 audit response had this
# exact failure mode. We detect any block of consecutive pipe-rows and
# convert to plain-text columns ("Ticker  Weight  Composite  Verdict").
#
# A markdown table is N+ consecutive lines where:
#   • first line starts with optional whitespace + |
#   • second line is the separator: |:--|--|...
#   • subsequent lines have the same pipe count
#
# We use a forgiving detector — any sequence of 2+ pipe-lines that looks
# like a header + separator triggers conversion.
_MD_TABLE_BLOCK_RE = re.compile(
    r"(?:^[ \t]*\|[^\n]*\|[ \t]*\n)"        # at least one pipe row
    r"[ \t]*\|[ \t]*:?-+:?[ \t]*"            # alignment row indicator
    r"(?:\|[ \t]*:?-+:?[ \t]*)+\|[ \t]*\n"    # full alignment row
    r"(?:[ \t]*\|[^\n]*\|[ \t]*\n?)+",        # data rows
    re.MULTILINE,
)


def _split_pipe_row(line: str) -> list[str]:
    """Split a pipe-table row into cell values. Strips leading/trailing
    pipes and whitespace. Empty cells become empty strings."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _convert_md_table_to_plaintext(block: str) -> str:
    """Convert a markdown pipe-table to plain-text columns. Aligns
    columns by the widest cell. Skips the alignment row."""
    rows: list[list[str]] = []
    for line in block.split("\n"):
        if not line.strip() or "|" not in line:
            continue
        cells = _split_pipe_row(line)
        # Skip alignment row: cells that are all `:?-+:?`.
        if all(re.match(r"^:?-+:?$", c) for c in cells if c):
            continue
        rows.append(cells)
    if not rows:
        return ""
    # Compute column widths.
    ncols = max(len(r) for r in rows)
    widths = [0] * ncols
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(c))
    # Render. Two spaces between columns. Cap any column width at 24
    # to keep Telegram-readable.
    widths = [min(w, 24) for w in widths]
    out_lines: list[str] = []
    for r in rows:
        parts = []
        for i in range(ncols):
            c = r[i] if i < len(r) else ""
            if len(c) > widths[i]:
                c = c[:widths[i]]
            parts.append(c.ljust(widths[i]))
        out_lines.append("  ".join(parts).rstrip())
    return "\n".join(out_lines)


def _strip_markdown_tables(text: str) -> tuple[str, int]:
    """Replace every markdown table in `text` with a plain-text column
    layout. Returns (new_text, n_tables_converted)."""
    if "|" not in text:
        return text, 0
    matches = list(_MD_TABLE_BLOCK_RE.finditer(text))
    if not matches:
        return text, 0
    out_parts: list[str] = []
    pos = 0
    for m in matches:
        out_parts.append(text[pos:m.start()])
        out_parts.append(_convert_md_table_to_plaintext(m.group(0)))
        pos = m.end()
    out_parts.append(text[pos:])
    return "".join(out_parts), len(matches)


# Phase 2A.29.6 — section-header normalizer for audit/rank/dossier output.
# The 2026-05-11 audit shipped "POSITION AUDIT & CLASSIFICATION" instead
# of the prompt's "POSITIONS" — same idea, but Iron Mind paraphrased a
# spec'd section header. This rewrites paraphrased headers back to the
# canonical form so the output is consistent across runs.
#
# Pattern matches: a line that's mostly ALL-CAPS or Title-Case with one
# of these themes, on its own line. Rewrites to the canonical short form.
_HEADER_NORMALIZE_RULES = (
    # canonical → patterns (case-insensitive)
    ("VERDICT", (
        r"^\s*(?:final\s+)?verdict[:\s]*$",
        r"^\s*(?:my\s+)?verdict[:\s]*$",
        r"^\s*bottom\s+line[:\s]*$",
        r"^\s*tl;?dr[:\s]*$",
    )),
    ("POSITIONS", (
        r"^\s*positions?\s+audit(\s*&\s*classification)?[:\s]*$",
        r"^\s*position\s+audit\s*&?\s*classification[:\s]*$",
        r"^\s*current\s+(?:holdings|positions)[:\s]*$",
        r"^\s*(?:position\s+)?classification[:\s]*$",
        r"^\s*holdings[:\s]*$",
        r"^\s*1\.\s+position\s+audit.*$",
    )),
    ("ADD CANDIDATES", (
        r"^\s*add\s+candidates[:\s]*$",
        r"^\s*adds[:\s]*$",
        r"^\s*candidates?(\s+to\s+add)?[:\s]*$",
        r"^\s*the\s+missing\s+pantheon.*$",
        r"^\s*2\.\s+(?:the\s+)?missing\s+pantheon.*$",
        r"^\s*2\.\s+add\s+candidates.*$",
    )),
    ("MACRO", (
        r"^\s*macro(\s+snapshot)?[:\s]*$",
        r"^\s*regime(\s+risk)?[:\s]*$",
        r"^\s*3\.\s+regime\s+risk.*$",
        r"^\s*3\.\s+macro.*$",
    )),
    ("IPS", (
        r"^\s*ips(\s+compliance)?[:\s]*$",
        r"^\s*ips\s+check[:\s]*$",
        r"^\s*4\.\s+ips.*$",
    )),
    ("EVIDENCE TRAIL", (
        r"^\s*evidence\s+trail[:\s]*$",
        r"^\s*sources[:\s]*$",
        r"^\s*5\.\s+evidence.*$",
    )),
    ("NEXT MOVE", (
        r"^\s*next\s+move[:\s]*$",
        r"^\s*next\s+step[:\s]*$",
        r"^\s*recommended\s+next\s+(?:move|step)[:\s]*$",
    )),
)

_HEADER_NORMALIZE_COMPILED = [
    (canonical, [re.compile(pat, re.IGNORECASE | re.MULTILINE)
                  for pat in patterns])
    for canonical, patterns in _HEADER_NORMALIZE_RULES
]


def _normalize_section_headers(text: str) -> tuple[str, int]:
    """Rewrite paraphrased section headers to canonical forms. Returns
    (cleaned_text, n_headers_normalized)."""
    if not text:
        return text, 0
    out = text
    count = 0
    for canonical, patterns in _HEADER_NORMALIZE_COMPILED:
        for pat in patterns:
            new = pat.sub(canonical, out)
            if new != out:
                count += 1
                out = new
    return out, count


def _strip_markdown_casual(text: str) -> tuple[str, int]:
    """Strip markdown formatting from casual outbound. Returns
    (cleaned_text, change_count). Preserves inline `code` so tickers and
    function names stay verbatim. Idempotent."""
    if not text:
        return text, 0
    out = text
    changes = 0

    # Phase 2A.29.5 — markdown tables FIRST. They contain pipes that
    # would confuse the other strippers, and they're the highest-impact
    # visual fix for compounder audit outputs.
    out, n_tables = _strip_markdown_tables(out)
    if n_tables > 0:
        changes += n_tables

    # Phase 2A.29.6 — normalize paraphrased section headers to canonical
    # forms (POSITIONS not "POSITION AUDIT & CLASSIFICATION"). Audit /
    # rank / dossier output stays consistent across runs.
    out, n_headers = _normalize_section_headers(out)
    if n_headers > 0:
        changes += n_headers

    # Drop horizontal rules entirely (whole-line match).
    new = _MD_HRULE_RE.sub("", out)
    if new != out:
        changes += 1
        out = new

    # Drop code-fence markers (keep the content between them).
    new = _MD_FENCE_RE.sub("", out)
    if new != out:
        changes += 1
        out = new

    # Strip headers — keep the text, drop the leading #s.
    new = _MD_HEADER_RE.sub(r"\1", out)
    if new != out:
        changes += 1
        out = new

    # Strip blockquote markers.
    new = _MD_BLOCKQUOTE_RE.sub("", out)
    if new != out:
        changes += 1
        out = new

    # Bullets → "• ". Preserves indentation for nested lists.
    new = _MD_BULLET_RE.sub(r"\1• ", out)
    if new != out:
        changes += 1
        out = new

    # **bold** → bold
    new = _MD_BOLD_RE.sub(r"\1", out)
    if new != out:
        changes += 1
        out = new
    # __bold__ → bold
    new = _MD_UNDERSCORE_BOLD_RE.sub(r"\1", out)
    if new != out:
        changes += 1
        out = new
    # *italic* → italic (conservative — only word-bounded)
    new = _MD_ITALIC_RE.sub(r"\1", out)
    if new != out:
        changes += 1
        out = new

    # Collapse any 3+ consecutive blank lines we may have created.
    new = re.sub(r"\n{3,}", "\n\n", out)
    if new != out:
        out = new

    return out.strip(), changes


def _is_engineering_outbound(tag) -> bool:
    """Phase 2A.29 — True if the outbound tag is an engineering / structured
    delivery (keeps markdown). False for casual / operator-conversation tags
    (strips markdown)."""
    t = _normalize_tag(tag)
    return bool(t) and t in ENGINEERING_OUTBOUND_TAGS


def _sanitize_coach_tone(text: str) -> tuple[str, list[str]]:
    """Rewrite operator-directed crude exhortation to neutral execution
    language. Returns (sanitized_text, list_of_phrases_rewritten).

    Never drops content — only rewrites the offending sub-phrase. Idempotent
    on already-clean text. Multi-pass capped at 4 iterations."""
    if not text:
        return text, []
    out = text
    hits: list[str] = []
    for _ in range(4):
        before = out
        for pat, repl in COACH_TONE_REWRITES:
            new = pat.sub(repl, out)
            if new != out:
                m = pat.search(before)
                if m:
                    hits.append(m.group(0))
                out = new
        if out == before:
            break
    return out, hits


def _strip_preamble(text: str) -> str:
    """Remove conversational opener from the FIRST line only. Idempotent —
    keep peeling until no preamble pattern matches the front."""
    if not text:
        return text
    out = text
    for _ in range(4):  # at most 4 passes; bounded so we can't loop forever
        before = out
        for pat in PREAMBLE_PATTERNS:
            out = pat.sub("", out, count=1)
        out = out.lstrip()
        if out == before:
            break
    return out


# ────────────────────────────────────────────────────────────────
# ALWAYS-FIRE — critical events bypass the interval
# ────────────────────────────────────────────────────────────────
# Two ways to mark critical:
#   (a) severity in {"critical","alert","ops","trade"}  (caller signals it)
#   (b) tag matches one of the always-fire tag prefixes (cheap surface match
#       for callers that don't pass severity — e.g. modules wired with
#       lambda t: tg_send(t, tag="[eng]") )

ALWAYS_FIRE_SEVERITIES = {"critical", "alert", "ops", "trade", "high"}

ALWAYS_FIRE_TAG_RE = re.compile(
    r"\b("
    r"trade|trade_executed|trade_filled|trade_rejected|"
    r"kill_switch|kill-switch|killswitch|"
    r"gate_breach|gate-breach|gate_breached|"
    r"halt|resume|"
    r"ar_alert|ar-aging|ar_aging|ar>30d|ar>60d|"
    r"signoff|sign-off|sign_off|"
    r"eng|advisor|swarm|"
    r"ops|crit|critical|alert"
    r")\b",
    re.IGNORECASE,
)

# Phrase-level always-fire signals (in case the caller forgot the tag).
# Conservative — matches things only the trade/ops pipeline emits.
ALWAYS_FIRE_BODY_PATTERNS = [
    re.compile(r"\bKILL[_\s\-]?SWITCH\b", re.IGNORECASE),
    re.compile(r"\bGATE\s+BREACH(ED)?\b", re.IGNORECASE),
    re.compile(r"\bTRADE\s+(EXECUTED|FILLED|REJECTED|BLOCKED)\b", re.IGNORECASE),
    re.compile(r"\bORDER\s+(FILLED|REJECTED|CANCELED)\b", re.IGNORECASE),
    re.compile(r"\bAR\s*>\s*30\s*d\b", re.IGNORECASE),
    re.compile(r"\bSIGN[\-\s]?OFF\s+REQUIRED\b", re.IGNORECASE),
    re.compile(r"\bHALTED?\b"),  # all-caps HALT only — avoids matching prose
]


def _is_always_fire(msg: str, severity: str | None, tag: str | None) -> bool:
    if severity and severity.lower() in ALWAYS_FIRE_SEVERITIES:
        return True
    if tag and ALWAYS_FIRE_TAG_RE.search(tag):
        return True
    if msg:
        for pat in ALWAYS_FIRE_BODY_PATTERNS:
            if pat.search(msg):
                return True
    return False


# ────────────────────────────────────────────────────────────────
# INTERVAL THROTTLE — 15 min between non-critical outbounds
# ────────────────────────────────────────────────────────────────

def _get_last_outbound_epoch() -> float:
    try:
        with open(LAST_OUTBOUND_F, "r", encoding="utf-8") as f:
            d = json.load(f)
        return float(d.get("epoch", 0))
    except Exception:
        return 0.0


def _set_last_outbound_now():
    _ensure_state_dir()
    now = _now()
    try:
        with open(LAST_OUTBOUND_F, "w", encoding="utf-8") as f:
            json.dump({"iso": now.isoformat(), "epoch": time.time()}, f)
    except Exception:
        pass


def _seconds_since_last() -> float:
    last = _get_last_outbound_epoch()
    if not last:
        return 1e9
    return max(0.0, time.time() - last)


# ────────────────────────────────────────────────────────────────
# SHADOW MODE — 24h grace window after first boot
# ────────────────────────────────────────────────────────────────
# Behavior during shadow: log every decision (would_send / would_drop /
# would_strip) but DO NOT actually drop. After 24h, shadow flips to False
# and decisions become real. The flip is automatic (on read), so no
# external scheduler / cron is needed.

SHADOW = True  # boot-time hint; the runtime check is _shadow_active()


def _read_shadow_state() -> dict:
    try:
        with open(SHADOW_F, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_shadow_state(d: dict):
    _ensure_state_dir()
    try:
        with open(SHADOW_F, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def _shadow_active() -> bool:
    """First call writes deploy_ts. Subsequent calls compare against it.
    Returns False once 24h has elapsed; auto-flips the file flag."""
    if not SHADOW:
        return False
    state = _read_shadow_state()
    deploy_iso = state.get("deploy_ts")
    if not deploy_iso:
        # First time we ran — start the 24h clock now.
        state = {"deploy_ts": _now().isoformat(), "shadow": True}
        _write_shadow_state(state)
        return True
    if state.get("shadow") is False:
        return False
    try:
        deploy = datetime.fromisoformat(deploy_iso)
        if (_now() - deploy).total_seconds() >= SHADOW_DURATION_SEC:
            state["shadow"] = False
            _write_shadow_state(state)
            return False
    except Exception:
        # Bad state file — treat as expired, fail closed (filter active).
        state = {"deploy_ts": _now().isoformat(), "shadow": False}
        _write_shadow_state(state)
        return False
    return True


def shadow_status() -> dict:
    state = _read_shadow_state()
    deploy_iso = state.get("deploy_ts")
    if not deploy_iso:
        return {"shadow": True, "deploy_ts": None, "expires_at": None,
                "remaining_sec": SHADOW_DURATION_SEC}
    try:
        deploy = datetime.fromisoformat(deploy_iso)
        expires = deploy + timedelta(seconds=SHADOW_DURATION_SEC)
        remaining = max(0.0, (expires - _now()).total_seconds())
        return {"shadow": _shadow_active(), "deploy_ts": deploy.isoformat(),
                "expires_at": expires.isoformat(),
                "remaining_sec": int(remaining)}
    except Exception:
        return {"shadow": True, "deploy_ts": deploy_iso, "expires_at": None,
                "remaining_sec": None}


# ────────────────────────────────────────────────────────────────
# DECISION LOG — append-only jsonl, one record per filter() call
# ────────────────────────────────────────────────────────────────

def _log_decision(rec: dict):
    _ensure_state_dir()
    rec.setdefault("ts", _now().isoformat())
    try:
        with open(OUTBOUND_LOG_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ────────────────────────────────────────────────────────────────
# BLOCKLIST CHECK
# ────────────────────────────────────────────────────────────────

def _matched_blocklist(msg: str) -> str | None:
    if not msg:
        return None
    for pat, raw in zip(REST_POLICING_PATTERNS, REST_POLICING_PHRASES):
        if pat.search(msg):
            return raw
    return None


# ────────────────────────────────────────────────────────────────
# PUBLIC API — filter(msg, severity, tag) -> str | None
# ────────────────────────────────────────────────────────────────

def filter(msg, severity=None, tag=None):
    """Surgeon Mode message filter.

    Returns:
      str  → caller should send this (may be preamble-stripped).
      None → caller should NOT send. Reason logged.

    During SHADOW window (first 24h post-deploy), always returns the message
    (possibly stripped) — drops are logged as 'shadow_would_drop' but the
    message ships. After the window, drops are real.
    """
    if not SURGEON_ENABLED:
        return msg

    # Idempotent guard against None / empty.
    if msg is None:
        return None
    text = str(msg).strip()
    if not text:
        return None

    with _lock:
        in_shadow = _shadow_active()

        # Phase 2A.26.2 — belt-and-suspenders auto-tag INSIDE filter().
        # tg_send already auto-tags before calling filter(), but any caller
        # that reaches filter() directly (slash commands, scheduler heartbeats,
        # tests, future modules) would otherwise arrive with tag=None and miss
        # the critical-tag bypass entirely. Idempotent with tg_send's call —
        # same regex, same result. Skip the import when the tag already
        # resolves to a known bucket so we don't pay the regex cost twice.
        original_tag = tag
        auto_tag = None
        # Phase 2A.46 fix — also guard internal-only tags so auto_tag_outbound
        # can't clobber "[mirror]" / "[eng]" before the INTERNAL_ONLY gate
        # fires. Pre-fix, "[mirror]" was not critical/low-priority so the
        # auto_tag path ran, overrode the tag, and the HIGH finding slipped
        # through to Telegram.
        if (not _is_critical_tag(tag) and not _is_low_priority_tag(tag)
                and not _is_internal_only_tag(tag)):
            try:
                from iron_mind_v6 import auto_tag_outbound
                auto_tag = auto_tag_outbound(text)
            except Exception:
                auto_tag = None
            if auto_tag:
                tag = auto_tag

        always_fire = _is_always_fire(text, severity, tag)

        # Phase 2A.46 — INTERNAL_ONLY tag check runs BEFORE critical-tag
        # bypass so internal supervision channels can't accidentally ship to
        # TG via an aliased tag. Mirror/eng/L3/L4/L6/L7L8 outputs go to
        # data/internal_telegram.jsonl for offline review only.
        if _is_internal_only_tag(tag):
            _log_decision({"action": "INTERNAL_ONLY_TAG_SUPPRESSED",
                           "tag": tag, "original_tag": original_tag,
                           "auto_tag": auto_tag,
                           "severity": severity,
                           "shadow": in_shadow,
                           "preview": text[:200]})
            # Append to internal-only ledger so it's reviewable.
            try:
                _ensure_data_dir()
                _internal_log_f = os.path.join(DATA_DIR, "internal_telegram.jsonl")
                with open(_internal_log_f, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({
                        "ts": _now().isoformat(timespec="seconds"),
                        "tag": _normalize_tag(tag),
                        "original_tag": original_tag,
                        "severity": severity,
                        "preview": text[:1000],
                    }) + "\n")
            except Exception:
                pass
            return None  # Suppress TG send.

        # Phase 2A.46 — QUIET HOURS gate. Between 22:00–06:00 PT, anything
        # NOT in CRITICAL_MESSAGE_TAGS and NOT always_fire (CRITICAL severity
        # or safety-critical body pattern) gets dropped, with a log entry to
        # data/quiet_hours_drops.jsonl for review. This stops the
        # 3 AM ContinuousMirror message, the 11:32 PM L3 STRATEGIC novel,
        # and any other ambient noise from waking Alex up. CRITICAL tags
        # (meal_log, trade_*, kill_switch, oauth_expiry, etc.) still
        # bypass — those are operator-essential at any hour. always_fire
        # messages (kill_switch language, severity=CRITICAL, etc.) also
        # bypass so a real safety-critical event ALWAYS reaches Alex.
        #
        # Phase 2A.46.1 — ALSO bypass when the operator is in an active
        # turn. The 2A.46 deploy missed this case: at 05:41 PT Alex had
        # been talking with the bot 31 min earlier, manually restarted,
        # and expected to see the boot banner. The banner was untagged so
        # the quiet-hours gate dropped it. Operator-active bypass means
        # any chat reply during a live conversation ships regardless of
        # tag, even mid-night. Falls back to the standard gate when no
        # operator-active check is reachable (test harnesses, isolated
        # imports).
        _op_active = False
        try:
            from iron_mind_v6 import is_operator_turn_active_global
            _op_active = bool(is_operator_turn_active_global())
        except Exception:
            _op_active = False
        if (_in_quiet_hours()
                and not _is_critical_tag(tag)
                and not always_fire
                and not _op_active):
            _log_decision({"action": "QUIET_HOURS_DROP",
                           "tag": tag, "original_tag": original_tag,
                           "auto_tag": auto_tag,
                           "severity": severity,
                           "shadow": in_shadow,
                           "preview": text[:200]})
            try:
                _ensure_data_dir()
                _quiet_log_f = os.path.join(DATA_DIR, "quiet_hours_drops.jsonl")
                with open(_quiet_log_f, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({
                        "ts": _now().isoformat(timespec="seconds"),
                        "tag": _normalize_tag(tag) if tag else None,
                        "severity": severity,
                        "preview": text[:1000],
                    }) + "\n")
            except Exception:
                pass
            return None  # Defer; never sends during the window.

        # Phase 2A.26 — CRITICAL_MESSAGE_TAGS bypass. Tags in this set
        # (meal_log, trade_*, l10_*, safety_ramp_*, kill_switch, oauth_expiry,
        # alpaca_funded_confirm, etc.) ALWAYS ship. They bypass the blocklist,
        # preamble stripper, interval throttle, and shadow window. A silent
        # drop on any of these is unambiguously worse than a duplicate ping.
        if _is_critical_tag(tag):
            # Phase 2A.29 — coach-tone sanitizer still runs on critical
            # bypass; we never drop the message, only rewrite crude
            # operator-directed exhortation to neutral execution language.
            sanitized, coach_hits = _sanitize_coach_tone(text)
            if coach_hits:
                _log_decision({"action": "COACH_TONE_REWRITTEN",
                               "tag": tag, "severity": severity,
                               "phrases": coach_hits,
                               "shadow": in_shadow,
                               "before_preview": text[:160],
                               "after_preview": sanitized[:160]})
            # Phase 2A.29 — markdown stripper on critical-bypass casual
            # tags (operator_question_answer, meal_log, macro_status...).
            # Engineering critical tags (engineer_relay, phase_landed,
            # l10_proposal, advisor_memo, decision_lock) keep markdown.
            if not _is_engineering_outbound(tag):
                cleaned, md_changes = _strip_markdown_casual(sanitized)
                if md_changes > 0:
                    _log_decision({"action": "MARKDOWN_STRIPPED_CRITICAL",
                                   "tag": tag, "severity": severity,
                                   "changes": md_changes,
                                   "shadow": in_shadow,
                                   "before_preview": sanitized[:160],
                                   "after_preview": cleaned[:160]})
                    sanitized = cleaned
            _log_decision({"action": "CRITICAL_TAG_BYPASS",
                           "tag": tag, "original_tag": original_tag,
                           "auto_tag": auto_tag,
                           "severity": severity,
                           "shadow": in_shadow,
                           "preview": sanitized[:200]})
            _set_last_outbound_now()
            return sanitized

        # 1) REST POLICING blocklist
        hit = _matched_blocklist(text)
        if hit:
            base_rec = {"action": "REST_POLICING_BLOCKED", "phrase": hit,
                        "tag": tag, "severity": severity,
                        "preview": text[:200], "shadow": in_shadow,
                        "always_fire": always_fire}
            if in_shadow:
                base_rec["action"] = "SHADOW_REST_POLICING_WOULD_BLOCK"
                _log_decision(base_rec)
                # Still strip preamble so what ships is at least cleaner.
                stripped = _strip_preamble(text)
                _set_last_outbound_now()
                return stripped if stripped else text
            _log_decision(base_rec)
            # Phase 2A.26 — append every real drop to data/surgeon_drops.jsonl
            # so audit can answer "what didn't ship today" without grepping the
            # decision log.
            _log_drop({"reason": "rest_policing_blocked",
                       "phrase": hit, "tag": tag, "severity": severity,
                       "preview": text[:200]})
            return None

        # 2) PREAMBLE STRIP (always — even for always-fire events)
        stripped = _strip_preamble(text)
        if stripped != text:
            _log_decision({"action": "PREAMBLE_STRIPPED",
                           "tag": tag, "severity": severity,
                           "shadow": in_shadow,
                           "before_preview": text[:120],
                           "after_preview": stripped[:120]})
        else:
            stripped = text

        # 2b) Phase 2A.29 — COACH-TONE SANITIZER. Rewrite crude operator-
        # directed exhortation ("don't be a bitch about X") to neutral
        # execution language. Never drops content; only rewrites the
        # offending sub-phrase. Operational content always ships.
        sanitized, coach_hits = _sanitize_coach_tone(stripped)
        if coach_hits:
            _log_decision({"action": "COACH_TONE_REWRITTEN",
                           "tag": tag, "severity": severity,
                           "phrases": coach_hits,
                           "shadow": in_shadow,
                           "before_preview": stripped[:160],
                           "after_preview": sanitized[:160]})
            stripped = sanitized

        # 2c) Phase 2A.29 — MARKDOWN STRIPPER for casual outbound. The
        # system prompt prohibits markdown in casual chat but the
        # generator keeps producing it; Telegram doesn't render markdown
        # so the asterisks/hashes show as visual noise. Engineering /
        # structured tags (engineer_relay, l10_proposal, advisor_memo)
        # keep markdown — those route to log files / dashboards where it
        # renders. Everything else gets cleaned.
        if not _is_engineering_outbound(tag):
            cleaned, md_changes = _strip_markdown_casual(stripped)
            if md_changes > 0:
                _log_decision({"action": "MARKDOWN_STRIPPED_CASUAL",
                               "tag": tag, "severity": severity,
                               "changes": md_changes,
                               "shadow": in_shadow,
                               "before_preview": stripped[:160],
                               "after_preview": cleaned[:160]})
                stripped = cleaned

        # 3) ALWAYS-FIRE bypass (body-level kill-switch / trade / halt signals).
        if always_fire:
            _log_decision({"action": "ALWAYS_FIRE",
                           "tag": tag, "severity": severity,
                           "shadow": in_shadow,
                           "preview": stripped[:200]})
            _set_last_outbound_now()
            return stripped

        # 4) Phase 2A.26.1 — INVERTED throttle. The interval throttle is now
        # the ONLY thing the LOW_PRIORITY_TAGS cohort applies to. Everything
        # else (unknown/missing tag) defaults OPEN. A default-open delivery
        # with a missing/unknown tag still ships — but it's logged to
        # data/missing_tags.jsonl so we can promote tags into the right
        # bucket over time. The whole point of this phase is: silent drops
        # are off the table; throttling only happens for traffic we've
        # explicitly declared low-priority.
        norm_tag = _normalize_tag(tag)
        is_low_priority = bool(norm_tag) and norm_tag in LOW_PRIORITY_TAGS

        if is_low_priority:
            elapsed = _seconds_since_last()
            if elapsed < OUTBOUND_INTERVAL_SEC:
                base_rec = {"action": "INTERVAL_THROTTLED_QUEUED",
                            "elapsed_sec": int(elapsed),
                            "interval_sec": OUTBOUND_INTERVAL_SEC,
                            "tag": tag, "original_tag": original_tag,
                            "auto_tag": auto_tag,
                            "severity": severity,
                            "shadow": in_shadow,
                            "preview": stripped[:200]}
                if in_shadow:
                    base_rec["action"] = "SHADOW_INTERVAL_WOULD_THROTTLE"
                    _log_decision(base_rec)
                    _set_last_outbound_now()
                    return stripped
                _log_decision(base_rec)
                # Queue for coalesced batch — never silently drop.
                _queue_throttled(stripped, tag, severity)
                _log_drop({"reason": "interval_throttled_queued",
                           "elapsed_sec": int(elapsed),
                           "interval_sec": OUTBOUND_INTERVAL_SEC,
                           "tag": tag, "severity": severity,
                           "preview": stripped[:200]})
                return None
            _log_decision({"action": "SENT_LOW_PRIORITY",
                           "tag": tag, "severity": severity,
                           "shadow": in_shadow,
                           "preview": stripped[:200]})
            _set_last_outbound_now()
            return stripped

        # 5) DEFAULT_OPEN_DELIVERY — Phase 2A.26.2 policy flip. tag is None
        # (auto-tag didn't match) OR tag is unknown (outside both CRITICAL and
        # LOW_PRIORITY buckets) → DELIVER. The interval throttle is now ONLY
        # applied to LOW_PRIORITY_TAGS; every other unknown/missing message
        # ships unconditionally. Record the gap to data/missing_tags.jsonl so
        # routine senders can be promoted into CRITICAL_MESSAGE_TAGS or
        # LOW_PRIORITY_TAGS over time without ever silently dropping in the
        # meantime.
        _log_missing_tag({"tag": tag, "original_tag": original_tag,
                          "auto_tag": auto_tag, "norm_tag": norm_tag,
                          "severity": severity,
                          "preview": stripped[:200]})
        _log_decision({"action": "DEFAULT_OPEN_DELIVERY",
                       "tag": original_tag, "auto_tag": auto_tag,
                       "resolved_tag": tag,
                       "severity": severity,
                       "shadow": in_shadow,
                       "preview": stripped[:200]})
        _set_last_outbound_now()
        return stripped


# ────────────────────────────────────────────────────────────────
# READ-SIDE HELPERS — used by self_audit.py and slash commands
# ────────────────────────────────────────────────────────────────

def read_outbound_log(date_iso: str | None = None, limit: int = 500) -> list[dict]:
    """Read outbound decisions. date_iso='YYYY-MM-DD' filters to that date in
    Pacific time; None returns the last `limit` records."""
    if not os.path.exists(OUTBOUND_LOG_F):
        return []
    out = []
    try:
        with open(OUTBOUND_LOG_F, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if date_iso:
                    if not str(rec.get("ts", "")).startswith(date_iso):
                        continue
                out.append(rec)
    except Exception:
        return out
    if not date_iso and limit:
        out = out[-limit:]
    return out


def stats_for_day(date_iso: str) -> dict:
    """Aggregate decision counts for a given Pacific-time date."""
    recs = read_outbound_log(date_iso=date_iso, limit=10**9)
    counts = {}
    blocks = 0
    sent = 0
    for r in recs:
        a = r.get("action", "UNKNOWN")
        counts[a] = counts.get(a, 0) + 1
        if a in ("REST_POLICING_BLOCKED",
                 "INTERVAL_THROTTLED",
                 "INTERVAL_THROTTLED_QUEUED"):
            blocks += 1
        if a in ("SENT", "SENT_LOW_PRIORITY", "SENT_DEFAULT_OPEN",
                 "DEFAULT_OPEN_DELIVERY",
                 "ALWAYS_FIRE", "CRITICAL_TAG_BYPASS",
                 "SHADOW_INTERVAL_WOULD_THROTTLE",
                 "SHADOW_REST_POLICING_WOULD_BLOCK"):
            sent += 1
    return {"date": date_iso, "total": len(recs), "counts": counts,
            "blocks": blocks, "sent": sent}


# Smoke test: importable in isolation.
if __name__ == "__main__":
    print("surgeon_mode module ok")
    print("shadow:", shadow_status())
    print("filter('Good morning, Alex. Sales pipeline is up 12%.'):")
    print(repr(filter("Good morning, Alex. Sales pipeline is up 12%.",
                      severity="info", tag="MORNING")))
    print("filter('Stay hydrated and get some rest!'):")
    print(repr(filter("Stay hydrated and get some rest!",
                      severity="info", tag="MORNING")))
    print("filter('KILL_SWITCH tripped on AAPL position'):")
    print(repr(filter("KILL_SWITCH tripped on AAPL position",
                      severity="critical", tag="trade")))
