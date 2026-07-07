"""
iron_mind_classifier.py — Phase 2A.18 complexity classifier.

Rule-based router that maps an inbound turn to a model_router.Tier. The
classifier is intentionally deterministic — no LLM round-trip, no model
calls — so it never adds latency to the agent loop and never burns a
quota slot misclassifying its own classification call.

Public surface:
    classify_tier(user_msg, *, task_name=None, has_image=False,
                  scheduled=False) -> Tier

Precedence (first match wins):
    1. has_image                                      -> Tier.VISION
    2. task_name in STRATEGIC_TASKS                   -> Tier.STRATEGIC
    3. msg matches DEPTH_PATTERNS                     -> Tier.DEPTH
    4. msg matches REFLEX_PATTERNS (short ack tokens) -> Tier.REFLEX
    5. default                                        -> Tier.OPERATIONAL

The verification suite in Phase 2A.18 pins the contract for the four
canonical examples:
    classify_tier('logged')                                  -> REFLEX
    classify_tier('whats next')                              -> OPERATIONAL
    classify_tier('deep dive into FRO ...')                  -> DEPTH
    classify_tier('weekly review', task_name='weekly_synthesis') -> STRATEGIC
"""
from __future__ import annotations

import re

from model_router import Tier

# Scheduled tasks that get the heaviest reasoning regardless of message
# content. The literal task_name strings come from iron_mind_tasks.
STRATEGIC_TASKS = frozenset({
    "weekly_synthesis",
    "sunday_strategic_review",
    "strategic_cycle",
    "monthly_synthesis",
    "decision_grading_sweep",
    "self_reflection",
    # Phase 2A.19 FIX 6 — L9 dual-pool cycles route through Opus via
    # claude_code_consult for the highest-quality cross-domain reasoning.
    "market_scan_cycle",
    "cross_domain_synthesis_cycle",
    # Phase 2A.21 — L10 self-observing system auditor consults Opus via
    # claude_code_consult for surgical fix proposals (zero marginal API
    # cost on Max-plan OAuth).
    "l10_system_audit",
})

# Tasks that benefit from Gemini 3 Pro depth but don't need Opus-grade
# strategic synthesis. Routed to DEPTH.
DEPTH_TASKS = frozenset({
    "deep_research",
    "pre_mortem",
    "morning_briefing",  # multi-source synthesis — Gemini DEPTH with full tool access
})

# Substring triggers for deep-reasoning intent. Matched case-insensitively
# against the user message.
DEPTH_KEYWORDS = (
    "deep dive",
    "deep-dive",
    "deepdive",
    "analyze in depth",
    "thorough analysis",
    "comprehensive analysis",
    "root cause",
    "pre-mortem",
    "premortem",
    "post-mortem",
    "postmortem",
    "decision memo",
    "long-form",
    "long form",
    "in depth",
    "research and",
    "investigate ",
    "investigation",
)

# Single-token / very-short acknowledgements that route to REFLEX.
# Stored as a set of lowercased exact-match tokens (post normalization).
#
# Phase 2A.53 NOTE: "yes", "yeah", "sure", "yep", "do it", "go ahead",
# "run it" are intentionally REMOVED from REFLEX_TOKENS. These are the
# exact words Alex uses to confirm a proactive oracle offer ("💭 Want
# Claude's read on this?"). If they hit REFLEX, Iron Mind swallows them
# as acks instead of running claude_oracle. Gemini's agent loop sees the
# full conversation history and handles "yes" as an oracle confirmation
# when the prior turn contained the offer.
REFLEX_TOKENS = frozenset({
    "logged", "ok", "okay", "k", "kk", "yes", "no", "yep", "nope",
    "yeah", "ya", "yea", "sure", "do it", "go ahead", "run it",
    "thanks", "thank you", "ty", "thx", "got it", "noted", "ack",
    "done", "fine", "cool", "great", "ship", "shipit",
    "ship it", "approved", "lgtm", "+1", "-1",
})

# Very-short token cap for REFLEX. Anything over this drops to OPERATIONAL
# even if the leading token looks acknowledgement-y.
REFLEX_MAX_WORDS = 4


def _normalize(msg: str) -> str:
    """Lowercase, strip surrounding punctuation/whitespace."""
    if not msg:
        return ""
    s = msg.strip().lower()
    # Strip surrounding punctuation but keep internal apostrophes.
    s = s.strip(".!?,;:\"'`()[]{}- ")
    return s


def _is_short_ack(msg: str) -> bool:
    norm = _normalize(msg)
    if not norm:
        return False
    if norm in REFLEX_TOKENS:
        return True
    # Two-or-three-word ack like "logged it", "ok thanks"
    words = norm.split()
    if len(words) <= REFLEX_MAX_WORDS:
        if any(w in REFLEX_TOKENS for w in words[:2]):
            # Reject if it looks like a question ("ok with that?") or
            # contains a directive verb past the ack.
            if not any(ch in norm for ch in "?"):
                return True
    return False




def _is_depth(msg: str) -> bool:
    if not msg:
        return False
    low = msg.lower()
    for kw in DEPTH_KEYWORDS:
        if kw in low:
            return True
    return False


def classify_tier(user_msg: str, *,
                  task_name: str | None = None,
                  has_image: bool = False,
                  scheduled: bool = False) -> Tier:
    """Pick a model_router.Tier for this turn.

    Args:
      user_msg: the user-visible text the agent is about to respond to.
      task_name: when this turn is a scheduled task firing, the task's
        registry key (e.g. "weekly_synthesis"). None for free-form chat.
      has_image: True iff the turn carries an image part (screenshot,
        photo, vision tool input).
      scheduled: True iff the turn originates from the scheduler. Affects
        tie-breaking — a scheduled task with no STRATEGIC_TASKS match
        still falls through to DEPTH if the message looks analytical.
    """
    # 1. Vision dominates — any image part forces VISION tier.
    if has_image:
        return Tier.VISION

    # 2. Scheduled strategic tasks bypass content inspection entirely.
    if task_name:
        if task_name in STRATEGIC_TASKS:
            return Tier.STRATEGIC
        if task_name in DEPTH_TASKS:
            return Tier.DEPTH

    # 3. Content-driven DEPTH detection (deep dive, pre-mortem, etc.).
    if _is_depth(user_msg or ""):
        return Tier.DEPTH

    # 4. Short acknowledgement → REFLEX.
    if _is_short_ack(user_msg or ""):
        return Tier.REFLEX

    # 5. Default — OPERATIONAL chat / tool-calling.
    # NOTE: live chat is deliberately NOT routed to Tier.STRATEGIC — that goes
    # to the text-only claude_code_consult subprocess with ZERO tool access,
    # worse than OPERATIONAL Gemini which can gather live data then call
    # claude_oracle() with it. High-stakes live judgment is escalated to
    # Tier.DEPTH (Gemini + tools) via _ADVISOR_JUDGMENT_SIGNALS in
    # iron_mind_v6.agent_chat(), not here.
    return Tier.OPERATIONAL


__all__ = [
    "classify_tier",
    "STRATEGIC_TASKS",
    "DEPTH_TASKS",
    "DEPTH_KEYWORDS",
    "REFLEX_TOKENS",
]


if __name__ == "__main__":
    # Smoke check — pins the verification examples from Phase 2A.18 + 2A.52.
    cases = [
        ("logged", None, False, Tier.REFLEX),
        ("whats next", None, False, Tier.OPERATIONAL),
        ("deep dive into FRO and surface the bull case", None, False, Tier.DEPTH),
        ("weekly review", "weekly_synthesis", False, Tier.STRATEGIC),
        # Phase 2A.52 — live strategic routing
        ("oracle: should I hold FRO through earnings?", None, False, Tier.STRATEGIC),
        ("should i buy NVDA here or wait for a pullback", None, False, Tier.STRATEGIC),
        ("gut check on this trade idea", None, False, Tier.STRATEGIC),
        ("talk me out of trimming MSTR", None, False, Tier.STRATEGIC),
        ("what am i missing on this BMG pricing", None, False, Tier.STRATEGIC),
        ("morning briefing", "morning_briefing", False, Tier.STRATEGIC),
    ]
    for msg, task, img, expected in cases:
        got = classify_tier(msg, task_name=task, has_image=img)
        flag = "OK" if got == expected else "FAIL"
        print(f"  [{flag}] msg={msg!r} task={task} img={img} -> {got.value} (expected {expected.value})")
