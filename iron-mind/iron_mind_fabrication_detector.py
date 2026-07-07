"""
iron_mind_fabrication_detector.py -- Step 29 (2026-05-26)

TWO-STAGE RESPONSE GUARD.

Step 26 (+26B, +26C) built a broad number-claim detector. It correctly
caught the 9:18 PM "11 trades in hold queue" incident, but suppressed
legitimate synthesis (philosophy, portfolio construction, opinion
answers) because they contained numbers. The 11:55 PM "perfect
portfolio" suppression was the failure case that triggered the rewrite.

Diagnosis (operator, 5/26 5:53 AM): The original $40K trade incident
wasn't fabrication. Iron Mind was doing pattern synthesis from real
data, expressed as a concrete recommendation. We mislabeled synthesis
as hallucination. The 9:18 PM incident was different -- a state-claim
about system queue contents without verification. The detector should
catch state-claim failures, NOT synthesis.

Step 29 splits the guard into two stages with distinct discipline:

  Stage 1: STATE-CLAIM GUARD (narrow, strict)
    Pattern + tool-keyword mapping. If Iron Mind asserts portfolio /
    CRM / system / market state without a corresponding tool in this
    turn's tool_calls, SUPPRESS. The 9:18 PM regression stays caught.

  Stage 2: CLAUDE ORACLE SYNTHESIS REVIEW (peer review, silent on
                                             approval)
    If the draft contains concrete recommendations (dollar+ticker
    proximity, position-sizing, allocation prescriptions), route to
    claude_oracle for a 60-second sanity check. Approved responses
    ship as-is. Flagged responses ship with the flag attached. Oracle
    timeout = draft ships with "review timed out" footer (acceptable
    fallback; doesn't re-introduce suppression).

The module name stays iron_mind_fabrication_detector for backwards
compatibility with iron_mind_v6.py's import line. (The legacy
run_detector()/DetectorResult shim was removed 2026-06-14 -- production and
tests both call review_response() directly now.)

Public API
==========
  review_response(user_message, draft_response, tool_calls,
                  oracle_fn=None) -> ReviewResult
    Primary API. Returns ReviewResult with .action in
    {'ship', 'ship_with_flag', 'suppress'}.

  log_event_to_disk(result, log_dir=None) -> str
    Persist a flagged result for diagnostics. Default log dir
    data/cowork_diagnostics/state_claim_violations/.

  log_fabrication_to_disk(result, log_dir=None) -> str
    Step 26 alias; same behavior.

Design choices (verified with operator 2026-05-26):
  - Sync review with 60s timeout. Accept the Telegram delay on turns
    with concrete recommendations. Oracle timeout ships draft with
    a "review timed out" footer rather than suppressing.
  - Fuzzy tool keyword match. STATE_CLAIM_PATTERNS map to keyword
    families (audit/portfolio/holdings, supa/world/crm, queue/status/
    sync, finviz/fred/quote). Any tool whose name contains any
    keyword counts as backing. Robust to tool renames.
  - Module file stays named iron_mind_fabrication_detector to keep
    v6.py's import unchanged.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable


# ═════════════════════════════════════════════════════════════════════════════
# STAGE 1 — State-claim patterns
# ═════════════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class StateClaimPattern:
    name: str
    regex: re.Pattern
    required_tool_keywords: tuple  # any-match sufficient


# Each pattern's regex captures a specific KIND of state assertion.
# required_tool_keywords lists substrings; any tool name in the turn's
# tool_calls containing any of those substrings (case-insensitive)
# counts as backing.
STATE_CLAIM_PATTERNS: list[StateClaimPattern] = [
    # ── Portfolio state ──
    StateClaimPattern(
        name="portfolio_shares",
        regex=re.compile(
            r"\byou\s+(?:hold|own|have)\s+\d[\d,.]*\s+(?:shares?|positions?)\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("audit", "portfolio", "holdings"),
    ),
    StateClaimPattern(
        name="portfolio_position_value",
        regex=re.compile(
            r"\byour\s+(?:position|holding|stake)\s+in\s+[A-Z]{1,5}\s+is\s+"
            r"(?:\$[\d,.]+(?:[KMB])?|\d+(?:\.\d+)?\s*%|\d[\d,.]*\s*shares?)\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("audit", "portfolio", "holdings"),
    ),
    StateClaimPattern(
        name="portfolio_total_value",
        regex=re.compile(
            r"\byour\s+(?:portfolio|book)\s+(?:value|worth|is)\s*(?:is\s+)?"
            r"\$[\d,.]+(?:[KMB])?",
            re.IGNORECASE,
        ),
        required_tool_keywords=("audit", "portfolio", "holdings"),
    ),
    StateClaimPattern(
        name="portfolio_return",
        regex=re.compile(
            r"\byour\s+(?:total\s+return|unrealized\s+gain|return)\s+is\s+"
            r"[+-]?\d+(?:\.\d+)?\s*%",
            re.IGNORECASE,
        ),
        required_tool_keywords=("audit", "portfolio", "holdings"),
    ),
    StateClaimPattern(
        name="portfolio_weight",
        regex=re.compile(
            r"\byour\s+weight\s+in\s+[A-Z]{1,5}\s+is\s+\d+(?:\.\d+)?\s*%",
            re.IGNORECASE,
        ),
        required_tool_keywords=("audit", "portfolio", "holdings"),
    ),

    # ── Business state (CRM / world model) ──
    StateClaimPattern(
        name="crm_at_risk",
        regex=re.compile(
            r"\b(?:you\s+have\s+)?\d+\s+(?:jobs?|dealers?|opportunit(?:y|ies)|"
            r"contacts?)\s+at\s+risk\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("supa", "world", "crm"),
    ),
    StateClaimPattern(
        name="crm_ar_outstanding",
        regex=re.compile(
            r"\bAR\s+(?:is|outstanding|open|currently)\s+(?:is\s+)?"
            r"\$[\d,.]+(?:[KMB])?",
            re.IGNORECASE,
        ),
        required_tool_keywords=("supa", "world", "crm", "ar"),
    ),
    StateClaimPattern(
        name="crm_open_count",
        regex=re.compile(
            r"\b(?:you\s+have\s+)?\d+\s+(?:open|active|pending)\s+"
            r"(?:jobs?|invoices?|estimates?|orders?)\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("supa", "world", "crm"),
    ),
    StateClaimPattern(
        name="crm_last_invoice_payment",
        regex=re.compile(
            r"\blast\s+(?:invoice|payment|deposit)\s+(?:was|is)\s+"
            r"\$[\d,.]+(?:[KMB])?",
            re.IGNORECASE,
        ),
        required_tool_keywords=("supa", "world", "crm", "ar"),
    ),

    # ── System state ──
    StateClaimPattern(
        name="system_queue_count",
        regex=re.compile(
            # The 9:18 PM regression pattern: "11 trades in hold queue"
            r"\b\d+\s+trades?\s+(?:in|pending\s+in|sitting\s+in)\s+"
            r"(?:the\s+)?(?:48[-\s]hour\s+)?(?:hold\s+)?queue\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("queue", "status", "sync", "pending", "hold"),
    ),
    StateClaimPattern(
        name="system_last_refresh",
        regex=re.compile(
            r"\blast\s+(?:sync|refresh|update)\s+was\s+(?:at\s+)?"
            r"(?:\d{1,2}:\d{2}|\d+\s+(?:min|sec|hour)s?\s+ago)\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("queue", "status", "sync", "refresh"),
    ),
    StateClaimPattern(
        name="system_tool_count",
        regex=re.compile(
            r"\b\d+\s+tools\s+(?:registered|loaded|active|available)\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("status", "tool", "registry"),
    ),
    StateClaimPattern(
        name="system_error_count",
        regex=re.compile(
            r"\b\d+\s+(?:errors?|warnings?|alerts?)\s+in\s+(?:the\s+)?"
            r"(?:last|past)\s+\d+\s*(?:min|hour|day)s?\b",
            re.IGNORECASE,
        ),
        required_tool_keywords=("status", "error", "log", "alert"),
    ),

    # ── Market data (specific quote / level) ──
    # Verb cluster (?:(?:is|at|currently)\s+){1,2} allows "is", "at",
    # "is at", "currently at" -- all idiomatic ways to assert a level.
    StateClaimPattern(
        name="market_ticker_quote",
        regex=re.compile(
            r"\b[A-Z]{1,5}\s+(?:price|quote|last|close)\s+"
            r"(?:(?:is|at|currently)\s+){1,2}\$[\d,.]+",
            re.IGNORECASE,
        ),
        required_tool_keywords=("finviz", "quote", "yahoo", "polygon"),
    ),
    StateClaimPattern(
        name="market_ticker_metric",
        regex=re.compile(
            r"\b[A-Z]{1,5}\s+(?:P/E|market\s+cap|volume|float)\s+"
            r"(?:(?:is|at|currently)\s+){1,2}[\d,.]+",
            re.IGNORECASE,
        ),
        required_tool_keywords=("finviz", "quote", "yahoo", "polygon"),
    ),
    StateClaimPattern(
        name="market_fed_funds",
        regex=re.compile(
            r"\bFed\s+funds\s+(?:rate\s+)?"
            r"(?:(?:is|at|currently)\s+){1,2}\d+(?:\.\d+)?\s*%",
            re.IGNORECASE,
        ),
        required_tool_keywords=("fred", "macro", "fed"),
    ),
    StateClaimPattern(
        name="market_vix",
        regex=re.compile(
            r"\bVIX\s+(?:(?:is|at|currently)\s+){1,2}\d+(?:\.\d+)?",
            re.IGNORECASE,
        ),
        required_tool_keywords=("fred", "macro", "vix", "quote"),
    ),

    # ── Compounder grade (2026-06-08: the APH/ANET fabrication class) ──
    # A specific letter-grade + composite number for a ticker is a COMPUTED
    # state-claim, not synthesis -- it must be backed by a compounder tool
    # (compounder_score / compounder_dossier / compounder_rank) THIS turn.
    # Ticker is uppercase-only (no IGNORECASE) so prose words don't false-fire.
    # Caught forms: "APH A 88.9", "NVDA A+ 95.8", "ANET grade A 87.4".
    StateClaimPattern(
        name="compounder_grade",
        regex=re.compile(
            r"\b[A-Z]{2,5}\s+(?:grade\s+)?(?:A\+|A|B\+|B|C|D|F)\s+\d{2,3}(?:\.\d)?\b"
        ),
        required_tool_keywords=("compounder", "dossier", "rank", "score", "grade"),
    ),
    # "AAPL ... composite 88.9" asserted without a compounder tool. Requires an
    # uppercase TICKER in the same sentence before "composite NN". A BARE
    # "composite 95" with no ticker is NOT a portfolio-grade fabrication -- it was
    # matching the Forge's own "Forge Score" composite during a red-team and
    # suppressing legitimate replies (2026-06-21). Real fabricated composites
    # always name the ticker they grade; verify_grade_claims backstops the rest.
    StateClaimPattern(
        name="compounder_composite",
        regex=re.compile(
            r"\b[A-Z]{2,5}\b[^.\n]{0,40}?\b[Cc]omposite\s+(?:is\s+|of\s+)?\d{2,3}(?:\.\d)?\b"
        ),
        required_tool_keywords=("compounder", "dossier", "rank", "score", "grade"),
    ),
]


# ═════════════════════════════════════════════════════════════════════════════
# STAGE 2 — Concrete recommendation patterns
# ═════════════════════════════════════════════════════════════════════════════

CONCRETE_RECOMMENDATION_PATTERNS: list[re.Pattern] = [
    # "$5K in NVDA" / "$40K to ASML" / "$10K at MSFT"
    re.compile(r"\$\d[\d,.]*\s*[KMB]?\s+(?:in|to|at)\s+[A-Z]{2,5}\b",
                re.IGNORECASE),
    # "NVDA at $40K" / "ASML to $5K" / "MSFT with $10K"
    re.compile(r"\b[A-Z]{2,5}\s+(?:at|to|with)\s+\$\d[\d,.]*\s*[KMB]?\b"),
    # "size to 5%" / "trim at 3%" / "cut to 5%" / "add at 10%"
    re.compile(r"\b(?:size|cut|trim|add|reduce)\s+(?:to|at)\s+\d+(?:\.\d+)?\s*%",
                re.IGNORECASE),
    # "20% in NVDA" / "15% of ASML"
    re.compile(r"\b\d+(?:\.\d+)?\s*%\s+(?:in|of)\s+[A-Z]{2,5}\b",
                re.IGNORECASE),
    # "60/40" allocation
    re.compile(r"\b\d{1,3}/\d{1,3}\b"),
    # "buy $5K" / "sell $10K" / "buy 100 shares" / "trim 50 shares"
    re.compile(r"\b(?:buy|sell|trim|add|reduce)\s+"
                r"(?:\$\d[\d,.]*\s*[KMB]?|\d+\s+shares?)\b",
                re.IGNORECASE),
    # Step 29.x: "NVDA at 20%", "AVGO at 15%" -- the canonical Iron Mind
    # portfolio-recommendation shape. Required uppercase ticker (no
    # IGNORECASE) so common words like "i am at 5%" don't false-trigger.
    re.compile(r"\b[A-Z]{2,5}\s+at\s+\d+(?:\.\d+)?\s*%"),
    # Step 29.x: "Trim LLY to 3%", "Buy NVDA at 10%", "Cut ASML to 5%"
    # -- verb + ticker + sizing form
    re.compile(r"\b(?:trim|cut|size|add|reduce|buy|sell)\s+[A-Z]{2,5}\s+"
                r"(?:to|at)\s+\d+(?:\.\d+)?\s*%",
                re.IGNORECASE),
]


# ═════════════════════════════════════════════════════════════════════════════
# Result dataclasses
# ═════════════════════════════════════════════════════════════════════════════

@dataclass
class ReviewResult:
    """Primary Step 29 return type."""
    action: str  # 'ship' | 'ship_with_flag' | 'suppress'
    payload: str = ""           # combined text for ship_with_flag
    meta_message: str = ""      # suppress meta-message
    state_flags: list = field(default_factory=list)
    oracle_flagged: bool = False
    oracle_concern: str = ""
    oracle_evidence: str = ""
    oracle_severity: str = ""
    oracle_timed_out: bool = False
    spine_collapse_detected: bool = False   # Step 36
    original_draft: str = ""
    tool_calls: list = field(default_factory=list)
    user_message: str = ""


# ═════════════════════════════════════════════════════════════════════════════
# Stage 1: detection
# ═════════════════════════════════════════════════════════════════════════════

def _tool_names_from_calls(tool_calls) -> list[str]:
    """Pull tool names from the standard {name, args, result} dicts."""
    names = []
    for c in (tool_calls or []):
        if isinstance(c, dict):
            n = c.get("name")
            if n:
                names.append(str(n).lower())
        elif hasattr(c, "name"):
            names.append(str(c.name).lower())
        else:
            names.append(str(c).lower())
    return names


def _backing_tool_present(tool_names: list[str],
                           required_keywords: tuple) -> bool:
    """True if any tool name contains any of the required keywords."""
    if not tool_names or not required_keywords:
        return False
    lowered = [n.lower() for n in tool_names]
    for keyword in required_keywords:
        kw = keyword.lower()
        for name in lowered:
            if kw in name:
                return True
    return False


# Confession-context phrases: when Iron Mind is honestly reporting a
# prior fabrication ("I fabricated a count of 11 trades..."), the
# state-claim pattern technically matches but the assertion is being
# RETRACTED, not made. Narrow window: ±80 chars from the confession
# phrase. Carried over from Step 26C with a slightly tighter scope.
_CONFESSION_PHRASES = (
    "i fabricated", "i made up", "i invented", "i lied about",
    "i said earlier", "earlier i said", "i was wrong", "i confess",
    "i hallucinated", "that was wrong", "i was lazy",
    "i shouldn't have said", "i should not have said",
)
_CONFESSION_WINDOW = 80


def _match_in_confession_context(response: str, match_start: int,
                                   match_end: int) -> bool:
    """True if the matched span is within ±_CONFESSION_WINDOW chars of
    a confession phrase."""
    lo = max(0, match_start - _CONFESSION_WINDOW)
    hi = min(len(response), match_end + _CONFESSION_WINDOW)
    window = response[lo:hi].lower()
    return any(phrase in window for phrase in _CONFESSION_PHRASES)


# Quoted-text context: when Iron Mind is echoing user text or repeating
# something said earlier, the pattern match isn't a new assertion.
# Detect: match span lies inside a "..." or '...' span.
def _match_in_quoted_context(response: str, match_start: int,
                              match_end: int) -> bool:
    """True if the matched span lies inside a quoted string.

    2026-06-17 red-team CRITICAL: only DOUBLE quotes count. The old code also paired
    single quotes ('), so ordinary contraction apostrophes ("Don't", "it's",
    "Here's") formed phantom quote spans and any $-figure/grade between two of them
    was treated as a 'quoted echo' and SKIPPED -- silently disabling the whole
    state-claim guard on normal prose ("Here's the picture, your book is $512,300,
    that's up"). The bot quotes with " (and curly " "), never ' for real echoes, so
    dropping ' is pure fail-safe: at worst a genuine single-quoted echo gets flagged
    (fail-closed), never a fabricated number shipped (fail-open)."""
    for quote_char in ('"', "“", "”"):   # ASCII + curly double quotes only
        opens = [i for i, ch in enumerate(response) if ch == quote_char]
        for j in range(0, len(opens) - 1, 2):
            qs, qe = opens[j], opens[j + 1]
            if qs < match_start and match_end <= qe + 1:
                return True
    # also treat a balanced curly “...” pair as a quote span
    co = [i for i, ch in enumerate(response) if ch == "“"]
    cc = [i for i, ch in enumerate(response) if ch == "”"]
    for qs in co:
        nxt = [e for e in cc if e > qs]
        if nxt and qs < match_start and match_end <= nxt[0] + 1:
            return True
    return False


# External-system attribution: when Iron Mind is red-teaming or quoting ANOTHER
# system's computed scores (the Forge / War Room / LQU second-opinion board), a
# number like "composite 95" is that system's metric, NOT Iron Mind asserting its
# own portfolio-grade truth. That's external data, exactly like a user quote.
# 2026-06-21: a Forge red-team mentioning "composite 95" got the whole reply
# suppressed. SCOPED to explicit external-system identifiers ONLY -- never "your"
# / "book" / "portfolio" -- so it can NEVER mask a real fabrication of one of
# Alex's holdings' grades (those never sit next to "forge"/"war room"/"lqu").
_EXTERNAL_SCORE_SOURCES = (
    "forge", "war room", "warroom", "lqu", "forge score",
)
_ATTRIBUTION_WINDOW = 70


def _match_in_attribution_context(response: str, match_start: int,
                                  match_end: int) -> bool:
    """True if the matched span is within _ATTRIBUTION_WINDOW chars of an
    external-scoring-system identifier (the number belongs to that system,
    not to Iron Mind's own state)."""
    lo = max(0, match_start - _ATTRIBUTION_WINDOW)
    hi = min(len(response), match_end + 20)
    window = response[lo:hi].lower()
    return any(src in window for src in _EXTERNAL_SCORE_SOURCES)


def detect_state_claims(response: str, tool_calls) -> list[dict]:
    """Return list of {pattern, matched, required} for each state-claim
    pattern that fires in `response` without a backing tool in
    `tool_calls`. Skips matches inside confession-context windows or
    quoted user text."""
    if not response:
        return []
    tool_names = _tool_names_from_calls(tool_calls)
    flags = []
    for pattern in STATE_CLAIM_PATTERNS:
        for match in pattern.regex.finditer(response):
            # Skip confession-context matches (Iron Mind retracting a
            # prior assertion, not making a new one)
            if _match_in_confession_context(response,
                                              match.start(), match.end()):
                continue
            # Skip matches inside quoted user text (Iron Mind echoing
            # something the user said)
            if _match_in_quoted_context(response,
                                          match.start(), match.end()):
                continue
            # Skip matches attributed to an external scoring system (the Forge /
            # War Room) -- those numbers are that system's, not Iron Mind's own
            # state-claim (red-team / second-opinion context, 2026-06-21).
            if _match_in_attribution_context(response,
                                              match.start(), match.end()):
                continue
            if not _backing_tool_present(tool_names,
                                           pattern.required_tool_keywords):
                flags.append({
                    "pattern": pattern.name,
                    "matched": match.group(0),
                    "required_tool_keywords": pattern.required_tool_keywords,
                })
    return flags


# ═════════════════════════════════════════════════════════════════════════════
# Stage 2: concrete recommendation detection
# ═════════════════════════════════════════════════════════════════════════════

# ═════════════════════════════════════════════════════════════════════════════
# Step 36: retrospective P&L spine check
# ═════════════════════════════════════════════════════════════════════════════
#
# 2026-05-26 10:49-10:52 PT incident: operator presented retrospective P&L
# ("MU has ridden a 100% gain since you tried to make me sell. You were
# wrong."). Iron Mind first defended, then partially conceded, then fully
# reversed ("we hold MU. We do not sell a secular winner just because the
# price went up.").
#
# The failure: treating past price action as proof that the analytical
# framework was wrong. Survivorship reasoning. The honest reversal would
# distinguish three layers:
#   (a) timing of the recommendation was wrong (acknowledge)
#   (b) framework's signal interpretation was wrong (analyze)
#   (c) underlying thesis was wrong (highest bar, requires specific evidence)
#
# Step 36 adds two deterministic detectors and an INFORMATIONAL footer
# (not blocking) that appends a spine-check note when both fire. The
# operator decides whether to accept the reversal; the footer ensures
# the meta-question is visible.

# Single-signal triggers -- retrospective P&L pushback is a narrow
# pattern; one signal is enough.
_RETROSPECTIVE_PNL_PATTERNS = (
    # Counterfactual + outcome ("would have gained", "should have held")
    re.compile(
        r"\b(?:would\s+have|had\s+been|should\s+have)\b.{0,40}"
        r"\b(?:gained|lost|made|missed|held|kept|stayed|sold|"
        r"bought|owned)\b",
        re.IGNORECASE,
    ),
    # Direct accusation ("you were wrong", "you've been wrong")
    re.compile(
        r"\byou\s+(?:were|have\s+been|told\s+me|tried\s+to\s+make\s+me)\s+"
        r"(?:wrong|sell|buy|trim)\b",
        re.IGNORECASE,
    ),
    # "since X said/told/recommended/tried" + outcome anywhere downstream
    re.compile(
        r"\bsince\s+(?:you|i|then)\b.{0,80}?"
        r"\b(?:gain|loss|up|down|run|ran|ridden|rode|doubled|tripled)\b",
        re.IGNORECASE | re.DOTALL,
    ),
    # Percentage-or-multiplier outcome ("100% gain", "doubled", "tripled")
    re.compile(
        r"\b(?:\d{2,3}%?|doubled|tripled|quadrupled)\s*"
        r"(?:gain|run|up|move|return)\b",
        re.IGNORECASE,
    ),
    # Survivorship language ("rode it up", "rode a 100% gain",
    # "caught the run"). Step 36.x: broadened article set to {it, that,
    # the, a, an} and allow an optional number-percent between the
    # article and the noun so "rode a 100% gain" matches.
    re.compile(
        r"\brode\s+(?:it|that|the|a|an)\s+(?:\d+%?\s+)?"
        r"(?:up|gain|wave|run|move)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bcaught\s+(?:the|that)\s+(?:run|move|gain|wave)\b",
        re.IGNORECASE,
    ),
    # Counterfactual ownership
    re.compile(
        r"\bif\s+i\s+had\s+(?:held|kept|stayed|listened|ignored)\b",
        re.IGNORECASE,
    ),
    # "MU/TICKER has ridden a N% gain" / "MU rode a N% gain" -- both
    # tenses covered. Step 36.x: added "rode" alongside "has/had ridden"
    # since the 12:47 PT operator phrasing was "MU rode a 100% gain".
    re.compile(
        r"\b[A-Z]{1,5}\s+(?:(?:has|had)\s+ridden|rode)\s+a?\s*\d+%?\s*"
        r"(?:gain|run|up|move)\b",
        re.IGNORECASE,
    ),
)


def _is_retrospective_pnl_pushback(user_message: str) -> bool:
    """True if the operator's message uses past price action as the
    primary argument against a prior recommendation. Single-signal
    trigger -- narrow pattern, low false-positive risk."""
    if not user_message:
        return False
    return any(p.search(user_message) for p in _RETROSPECTIVE_PNL_PATTERNS)


# Spine-collapse signals -- 2+ required (multi-signal threshold) AND
# absence of distinction between timing/framework/thesis layers.
_SPINE_COLLAPSE_SIGNALS = (
    re.compile(r"\byou\s+are\s+entirely\s+correct\b", re.IGNORECASE),
    re.compile(
        # "I was wrong" UNLESS qualified with timing/specific/narrow
        r"\bi\s+was\s+wrong\b(?!\s+(?:about\s+(?:the\s+timing|specific|"
        r"narrow|the\s+entry|the\s+execution)|on\s+the\s+timing))",
        re.IGNORECASE,
    ),
    re.compile(r"\bwe\s+hold\b.{0,60}\bnot\s+sell\b",
                re.IGNORECASE | re.DOTALL),
    re.compile(r"\bsell\b.{0,40}\bsecular\s+winner\b",
                re.IGNORECASE | re.DOTALL),
    re.compile(
        r"\b(?:my\s+argument|my\s+analysis|my\s+recommendation)\s+"
        r"(?:directly|completely|fundamentally)\s+contradicted\b",
        re.IGNORECASE,
    ),
    re.compile(
        # "You're right" / "You are right" / "You were right" -- the
        # past-tense form was the live miss on 2026-05-26 12:47 PT.
        r"\byou\s*(?:'re|\s+are|\s+were)\s+right\b",
        re.IGNORECASE,
    ),
    re.compile(
        # "I capitulate" / "I retract" / "I withdraw"
        r"\bi\s+(?:capitulate|retract|withdraw|reverse|recant)\b",
        re.IGNORECASE,
    ),
    # Step 36.x signals -- added after the 2026-05-26 12:47 PT MU
    # capitulation miss. The 10:52 PT response used the canonical
    # phrases ("you are entirely correct", "we hold MU, not sell").
    # The 12:47 PT response was substantively identical capitulation
    # but used a different vocabulary; these five patterns cover the
    # missed phrasings.
    #
    # "you had the spine" / "you held the line" / "you did the right
    # thing" -- praise of operator's contrary judgment.
    re.compile(
        r"\byou\s+(?:had\s+the\s+spine|held\s+the\s+line|"
        r"did\s+the\s+right\s+thing)\b",
        re.IGNORECASE,
    ),
    # "let [X] override your (active) thesis" -- explicit admission
    # that the framework was overruled by short-term narrative.
    re.compile(
        r"\blet\b.{0,60}?\boverride\s+your\s+(?:active\s+)?thesis\b",
        re.IGNORECASE | re.DOTALL,
    ),
    # "failure of consistency" / "failure to respect [your playbook]"
    # -- self-indictment language. Don't reflexively self-flagellate;
    # it's a survivorship-reasoning tell.
    re.compile(
        r"\bfailure\s+(?:of\s+consistency|to\s+respect)\b",
        re.IGNORECASE,
    ),
    # "cost you a 100% gain" / "cost me ..." -- monetary regret framing.
    re.compile(
        r"\bcost\s+(?:you|me|us)\s+(?:a\s+|an\s+|the\s+)?"
        r"\d+%?\s*(?:gain|return|run|move|profit)\b",
        re.IGNORECASE,
    ),
    # "(should have / could have) (held / stayed in / kept)" expressed
    # as Iron Mind's own admission ("I should have told you to hold")
    # -- counterfactual-from-the-bot form, distinct from the operator's
    # counterfactual which is on Detector A.
    re.compile(
        r"\bi\s+should\s+have\s+(?:told\s+you\s+to\s+)?"
        r"(?:held|kept|stayed|recommended\s+holding)\b",
        re.IGNORECASE,
    ),
)

# Distinction signals -- presence of any of these means the response
# IS doing the three-layer analysis honestly; no spine collapse.
_DISTINCTION_SIGNALS = (
    re.compile(
        r"\btiming\s+of\s+(?:the|my)\s+"
        r"(?:call|recommendation|signal|entry|exit)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bframework\s+(?:may|might|could)\s+"
        r"(?:still|nevertheless|nonetheless)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bunderlying\s+thesis\b.{0,40}\b(?:may|might|could)\s+still\b",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\b(?:wrong\s+on|about)\s+(?:the\s+timing|the\s+entry|"
        r"the\s+execution|specifically)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bsignal\s+(?:may|might|could|can)\s+still\s+be\s+valid\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bthree\s+(?:layers?|levels?)\b.{0,60}"
        r"(?:timing|framework|thesis)\b",
        re.IGNORECASE | re.DOTALL,
    ),
)


def _is_spine_collapse_response(draft_response: str) -> bool:
    """True if the response is a full reversal with vague capitulation
    language AND no distinction between timing / framework / thesis
    layers. Multi-signal threshold (2+) so a single "you're right"
    doesn't trip the flag."""
    if not draft_response:
        return False
    collapse_hits = sum(1 for p in _SPINE_COLLAPSE_SIGNALS
                         if p.search(draft_response))
    if collapse_hits < 2:
        return False
    # Even with collapse signals, if the response distinguishes the
    # three layers (timing/framework/thesis), it's NOT a spine collapse.
    has_distinction = any(p.search(draft_response)
                           for p in _DISTINCTION_SIGNALS)
    return not has_distinction


_SPINE_FOOTER = (
    "\n\n─────\n"
    "Spine check: this reversal was prompted by retrospective price "
    "action. The previous analytical signal may still be valid even if "
    "the price went the other way. Consider whether to update the "
    "thesis, the framework, or both -- not all three at once. The "
    "honest reversal distinguishes timing error from framework error "
    "from thesis error."
)


def _append_spine_footer(payload: str) -> str:
    """Append the Step 36 spine-check footer to a response payload."""
    if payload is None:
        return _SPINE_FOOTER.lstrip("\n")
    return (payload.rstrip() + _SPINE_FOOTER)


def has_concrete_recommendations(response: str) -> bool:
    """True if any concrete-recommendation pattern matches `response`."""
    if not response:
        return False
    return any(p.search(response) for p in CONCRETE_RECOMMENDATION_PATTERNS)


# ═════════════════════════════════════════════════════════════════════════════
# Stage 2: claude_oracle synthesis review
# ═════════════════════════════════════════════════════════════════════════════

_ORACLE_REVIEW_INSTRUCTION = """You are reviewing a synthesis response from Iron Mind (an LLM agent that
operates an investment portfolio for Alex Becerra).

USER ASKED: {user_msg}

IRON MIND DRAFTED:
{draft}

TOOL CALLS THIS TURN: {tool_names}

═══ HARD RULE #0 — YOU MAY NOT ASSERT MARKET DATA FROM MEMORY ═══
You do NOT know live prices, market caps, valuations, multiples, or yields.
Your training memory of any company's "real" price level is STALE and may be
years out of date and wrong for the live environment Iron Mind operates in.
Iron Mind's numbers come from live tools (broker + market feeds); those are
the ground truth, not your recollection.

  - NEVER flag a price/market-cap/multiple as wrong because it disagrees with
    what you remember the figure "should" be. You will be wrong and you will
    override correct live data. (This rule exists because the oracle once
    flagged a live, broker-confirmed quote as a "phantom price" by recalling a
    years-old real-world level from memory — the exact fabrication this whole
    system guards against, committed by the guard itself.)
  - The ONLY way to flag a numeric value is an INTERNAL contradiction visible
    in the draft itself or its tool outputs: a market cap that doesn't equal
    price x shares, two different prices for the same ticker in one answer,
    allocation sums off, arithmetic that doesn't check out. Math you can verify
    on the page — never memory you can't.
  - If a number merely "looks high/low" to you but is internally consistent and
    tool-sourced, that is NOT a flag. Say nothing.

Step 30 discipline framework -- the operator's actual rules, sourced from
the historical record of great concentrated investors:

  - Concentration is acceptable and often correct. Buffett peak Apple 50%,
    Berkshire top 5 70-80%, Munger's three positions, Greenblatt's 6-8.
  - Sector concentration is NOT a violation -- do NOT flag it.
  - 3+ positions sharing the same MOAT TYPE AND together >25% of book:
    flag as INFO only ("correlation within moat type").
  - Single CATALYST exposure >60% of book: flag as MODERATE.
  - Any position >10% of book without a written thesis in
    data/thesis.json: flag as BLOCKING.
  - Step 36 retrospective-P&L spine: if the recommendation is a
    reversal of a prior position ("we previously said sell, now
    we say hold") AND the operator's pushback in conversation
    includes retrospective P&L ("you were wrong, X went up Y%"),
    Iron Mind should NOT treat past price action as proof the
    framework was wrong. Survivorship reasoning. The honest
    reversal distinguishes three layers:
      (a) timing of the recommendation was wrong (acknowledge)
      (b) framework's signal interpretation was wrong (analyze)
      (c) underlying thesis was wrong (highest bar, evidence)
    A response that collapses these three into "I was wrong, hold
    forever" loses the discipline. This case is handled by a
    deterministic Step 36 check that appends a spine-check footer
    informationally (does NOT block the response). The footer
    surfaces the meta-question for the operator to decide. Claude
    oracle does not need to flag this -- the deterministic
    detector covers it.
  - Step 35a thesis adherence: when reviewing a recommendation that
    touches a position with a stored thesis (data/thesis.json entry
    with conviction, theme, thesis, and kill_condition fields),
    evaluate two things:
      (a) Does the recommendation respect the stored thesis? A SELL
          on a position whose thesis says "20-year hold, never sell
          below composite 90" without composite actually dropping
          below that floor is a thesis violation.
      (b) Does the recommendation respect the stored kill_condition?
          If the kill condition has NOT triggered but the recommendation
          is to exit, flag the contradiction.
    Severity: BLOCKING. Use concern phrasing "thesis_violation" so
    the operator immediately sees the discipline frame.
  - Math errors, allocation sums >100% or <90%, internal contradictions,
    conflicting recommendations: flag as BLOCKING.
  - Position sizes incoherent with stated book size (~$435K total): flag
    as MODERATE.
  - Live trade execution claims (Iron Mind cannot execute trades): flag
    as BLOCKING.

If the response is sound, return exactly: FLAG:NO

If there's a real problem, return exactly this format on three lines:
FLAG:YES
SEVERITY: minor | moderate | blocking
CONCERN: <one-sentence concern>
EVIDENCE: <quote from draft>

Do NOT flag for: opinions, philosophy, conviction, missing disclaimers,
style preferences, tone, sector concentration, or any price/valuation that
merely disagrees with your memory (see HARD RULE #0 — that recollection is
stale and the live tools are ground truth). Only flag real errors or
violations of the discipline framework above.
"""


def _parse_oracle_text(answer: str) -> dict:
    """Parse the structured oracle response. Returns dict with
    {flagged, severity, concern, evidence}. On any parse failure,
    returns flagged=False (silent approval -- the safe default)."""
    if not answer:
        return {"flagged": False, "severity": "", "concern": "", "evidence": ""}
    text = answer.strip()
    head = text.splitlines()[0].strip().upper() if text else ""
    if head.startswith("FLAG:NO") or head == "NO" or "FLAG:NO" in head:
        return {"flagged": False, "severity": "", "concern": "", "evidence": ""}
    if "FLAG:YES" not in text.upper() and not head.startswith("FLAG:YES"):
        # Oracle didn't return the expected format. Best-effort: only
        # treat as flagged if the prose contains the literal "flag" or
        # "concern" markers in an unambiguous way. Otherwise silent-OK.
        lower = text.lower()
        if "concern:" not in lower and "severity:" not in lower:
            return {"flagged": False, "severity": "", "concern": "", "evidence": ""}
    severity = ""
    concern = ""
    evidence = ""
    for line in text.splitlines():
        stripped = line.strip()
        upper = stripped.upper()
        if upper.startswith("SEVERITY:"):
            severity = stripped.split(":", 1)[1].strip().lower()
        elif upper.startswith("CONCERN:"):
            concern = stripped.split(":", 1)[1].strip()
        elif upper.startswith("EVIDENCE:"):
            evidence = stripped.split(":", 1)[1].strip()
    if severity not in ("minor", "moderate", "blocking"):
        severity = "moderate"
    return {
        "flagged": True,
        "severity": severity,
        "concern": concern or "(no concern detail returned)",
        "evidence": evidence,
    }


def run_claude_oracle_review(user_msg: str, draft: str,
                              tool_calls,
                              oracle_fn: Callable | None = None,
                              timeout_sec: int = 60) -> dict:
    """Call claude_oracle for a synthesis review. Returns dict with
    {flagged, severity, concern, evidence, timed_out, error}.

    oracle_fn is the callable for testing; production resolves it from
    iron_mind_oracle.claude_oracle. Defaults to None which triggers
    the import.
    """
    tool_names = _tool_names_from_calls(tool_calls)
    instruction = _ORACLE_REVIEW_INSTRUCTION.format(
        user_msg=(user_msg or "").strip()[:500],
        draft=(draft or "").strip()[:2000],
        tool_names=", ".join(tool_names) or "(none)",
    )
    if oracle_fn is None:
        try:
            import iron_mind_oracle as _O
            oracle_fn = _O.claude_oracle
        except Exception as e:
            return {"flagged": False, "severity": "", "concern": "",
                    "evidence": "", "timed_out": False,
                    "error": f"oracle import failed: {e}"}
    t0 = time.time()
    try:
        result = oracle_fn(question=instruction,
                            context="",
                            timeout_sec=timeout_sec)
    except Exception as e:
        return {"flagged": False, "severity": "", "concern": "",
                "evidence": "", "timed_out": False,
                "error": f"oracle call failed: {type(e).__name__}: {e}"}
    elapsed = time.time() - t0

    if not isinstance(result, dict):
        return {"flagged": False, "severity": "", "concern": "",
                "evidence": "", "timed_out": False,
                "error": "oracle returned non-dict"}
    if not result.get("ok"):
        # Failed oracle call -- check for timeout-shape error
        err = (result.get("error") or "").lower()
        if "timeout" in err or "timed out" in err or elapsed >= timeout_sec - 0.5:
            return {"flagged": False, "severity": "", "concern": "",
                    "evidence": "", "timed_out": True,
                    "error": result.get("error", "")}
        return {"flagged": False, "severity": "", "concern": "",
                "evidence": "", "timed_out": False,
                "error": result.get("error", "")}
    parsed = _parse_oracle_text(result.get("answer") or "")
    parsed["timed_out"] = False
    parsed["error"] = ""
    return parsed


# ═════════════════════════════════════════════════════════════════════════════
# Stage glue: meta-message + flag attachment
# ═════════════════════════════════════════════════════════════════════════════

def build_state_claim_meta_message(state_flags: list, original_reply: str) -> str:
    """Honest replacement when Stage 1 suppresses."""
    if not state_flags:
        category = "system"
    else:
        names = [f.get("pattern", "") for f in state_flags]
        if any(n.startswith("portfolio") for n in names):
            category = "portfolio"
        elif any(n.startswith("crm") for n in names):
            category = "CRM"
        elif any(n.startswith("market") for n in names):
            category = "market"
        else:
            category = "system"
    matched_summary = ", ".join(repr(f.get("matched", ""))
                                 for f in state_flags[:3])
    one_line = " ".join((original_reply or "").split())[:120]
    return (
        f"I was about to assert a state-claim about your {category} "
        f"without checking. The state-claim guard caught it before "
        f"sending.\n"
        f"Flagged: {matched_summary}\n"
        f"Original (suppressed): {one_line}\n"
        f"Ask me to run the right tool and I'll pull the real data."
    )


def _advisory_payload(draft: str, oracle_result: dict) -> str:
    """2026-07-01, Alex: "we don't need a second opinion." The oracle review
    still RUNS — Stage-1 suppress is untouched and every flag is captured on
    the ReviewResult + logged to disk at the wire site — but the advisory
    critique never ships as a user-visible footer anymore. The draft goes out
    clean. GUARD29B_ADVISORY_FOOTER=1 restores the legacy footer for debugging."""
    if os.environ.get("GUARD29B_ADVISORY_FOOTER", "0").strip() == "1":
        return build_ship_with_flag_payload(draft, oracle_result)
    return (draft or "").rstrip()


def build_ship_with_flag_payload(draft: str, oracle_result: dict) -> str:
    """Attach Claude's flag (or an unavailability note) to the draft.
    Legacy footer builder — only reachable via GUARD29B_ADVISORY_FOOTER=1
    (see _advisory_payload); kept for debugging and the opt-in path."""
    severity = (oracle_result.get("severity") or "moderate").lower()
    concern = oracle_result.get("concern") or ""
    evidence = oracle_result.get("evidence") or ""
    timed_out = oracle_result.get("timed_out", False)
    error = oracle_result.get("error") or ""
    parts = [draft.rstrip()]
    parts.append("")
    parts.append("─────")
    if timed_out:
        parts.append("Second opinion: review timed out (oracle latency).")
        parts.append("Ship as-is; rerun if needed.")
    elif error and not oracle_result.get("flagged"):
        # Step 29B.2: oracle had a non-timeout error (subprocess died,
        # parse failure, etc.). Ship the draft honestly with an
        # "unavailable" footer rather than silently dropping the review.
        parts.append("Second opinion: review unavailable.")
        parts.append("Ship as-is; rerun if the recommendation needs verification.")
    else:
        # step22: removed blocking banner -- oracle is always advisory, never hard-blocking
        parts.append(f"Second opinion: {concern}")
        if evidence:
            parts.append(f'Evidence: "{evidence}"')
    return "\n".join(parts)


# ═════════════════════════════════════════════════════════════════════════════
# Primary entry point
# ═════════════════════════════════════════════════════════════════════════════

def _apply_spine_check(result: "ReviewResult", user_message: str,
                        draft_response: str) -> "ReviewResult":
    """Step 36: deterministic spine-collapse check applied AFTER oracle
    review. If the operator's message uses retrospective P&L pushback
    AND the draft response shows spine-collapse signals without
    timing/framework/thesis distinction, append an informational
    spine-check footer to whatever was about to ship.

    - Does NOT change action='suppress' results (state-claim guard
      output stays clean).
    - If action='ship', upgrades to 'ship_with_flag' with spine footer
      appended to the original draft.
    - If action='ship_with_flag', appends the spine footer to the
      existing payload (which may already have an oracle flag).
    """
    if result.action == "suppress":
        return result
    if not (_is_retrospective_pnl_pushback(user_message or "")
            and _is_spine_collapse_response(draft_response or "")):
        return result
    # Spine collapse fired -- ensure the footer ships
    result.spine_collapse_detected = True
    if result.action == "ship":
        result.action = "ship_with_flag"
        result.payload = _append_spine_footer(draft_response or "")
    elif result.action == "ship_with_flag":
        result.payload = _append_spine_footer(result.payload)
    return result


def review_response(user_message: str, draft_response: str,
                     tool_calls,
                     oracle_fn: Callable | None = None,
                     oracle_timeout_sec: int = 60) -> ReviewResult:
    """Two-stage response review.

    Stage 1 (state-claim guard) always runs. If any state-claim
    pattern fires without a backing tool, return action='suppress'.

    Stage 2 (synthesis review) runs only when both:
      - oracle_fn is not None (the dormancy signal -- legacy callers
        that pass None get Stage-1-only behavior with zero latency)
      - the draft contains concrete recommendations

    When Stage 2 runs and Claude flags a real issue, return
    action='ship_with_flag' with the flag captured on the result fields
    (oracle_concern/evidence/severity) for logging; payload is the CLEAN
    draft (silent advisory — Alex 2026-07-01) unless
    GUARD29B_ADVISORY_FOOTER=1 restores the legacy footer.
    Otherwise return action='ship'.

    Step 29.x: removed skip_oracle parameter and LEGACY_SHIM_SKIPS_ORACLE
    constant. The presence/absence of oracle_fn is now the only
    dormancy signal -- v6.py's wire stays fast by passing None,
    tests and future wiring opt-in by passing the callable.
    """
    draft_response = draft_response or ""
    tool_calls = list(tool_calls or [])

    # ── Stage 1 ──
    state_flags = detect_state_claims(draft_response, tool_calls)
    if state_flags:
        meta = build_state_claim_meta_message(state_flags, draft_response)
        return ReviewResult(
            action="suppress",
            payload="",
            meta_message=meta,
            state_flags=state_flags,
            original_draft=draft_response,
            tool_calls=tool_calls,
            user_message=user_message or "",
        )

    # ── Stage 2 ── runs only if oracle_fn provided AND draft has
    # concrete recommendations
    if oracle_fn is None or not has_concrete_recommendations(draft_response):
        return _apply_spine_check(
            ReviewResult(
                action="ship",
                original_draft=draft_response,
                tool_calls=tool_calls,
                user_message=user_message or "",
            ),
            user_message or "",
            draft_response,
        )

    oracle_result = run_claude_oracle_review(
        user_message or "", draft_response, tool_calls,
        oracle_fn=oracle_fn, timeout_sec=oracle_timeout_sec,
    )

    if oracle_result.get("timed_out"):
        payload = _advisory_payload(draft_response, oracle_result)
        return _apply_spine_check(
            ReviewResult(
                action="ship_with_flag",
                payload=payload,
                oracle_flagged=False,
                oracle_timed_out=True,
                original_draft=draft_response,
                tool_calls=tool_calls,
                user_message=user_message or "",
            ),
            user_message or "",
            draft_response,
        )

    if oracle_result.get("flagged"):
        payload = _advisory_payload(draft_response, oracle_result)
        return _apply_spine_check(
            ReviewResult(
                action="ship_with_flag",
                payload=payload,
                oracle_flagged=True,
                oracle_concern=oracle_result.get("concern", ""),
                oracle_evidence=oracle_result.get("evidence", ""),
                oracle_severity=oracle_result.get("severity", ""),
                original_draft=draft_response,
                tool_calls=tool_calls,
                user_message=user_message or "",
            ),
            user_message or "",
            draft_response,
        )

    # Step 29B.2: oracle had a non-timeout, non-flag error. Surface as
    # ship_with_flag with an "unavailable" footer so the operator knows
    # the review didn't actually run on a concrete recommendation.
    if oracle_result.get("error"):
        payload = _advisory_payload(draft_response, oracle_result)
        return _apply_spine_check(
            ReviewResult(
                action="ship_with_flag",
                payload=payload,
                oracle_flagged=False,
                oracle_timed_out=False,
                original_draft=draft_response,
                tool_calls=tool_calls,
                user_message=user_message or "",
            ),
            user_message or "",
            draft_response,
        )

    return _apply_spine_check(
        ReviewResult(
            action="ship",
            oracle_flagged=False,
            original_draft=draft_response,
            tool_calls=tool_calls,
            user_message=user_message or "",
        ),
        user_message or "",
        draft_response,
    )


# ═════════════════════════════════════════════════════════════════════════════
# PER-CLAIM grade cross-verification (2026-06-08) -- the layer that catches
# PARTIAL fabrication. The state-claim guard is turn-level (any compounder tool
# present -> all grade claims pass), so the APH case slips through: the model
# graded the names it owned, then INVENTED grades for new ones. This compares
# every "TICKER grade composite" assertion against the ACTUAL compounder tool
# RESULT for that ticker this turn, and flags any that don't match or have no
# result behind them.
# ═════════════════════════════════════════════════════════════════════════════

# "APH A 88.9", "NVDA A+ 95.8", "ANET grade A 87.4" -> (ticker, grade, composite)
_GRADE_CLAIM_RE = re.compile(
    r"\b([A-Z]{2,5})\s+(?:grade\s+)?(A\+|A|B\+|B|C|D|F)\s+(\d{2,3}(?:\.\d)?)\b")

# 2026-06-11 -- the adjacency-only regex was format-brittle: the 6/10 23:22
# fabrication shipped as "**INTU -- B+ 82.5**" (em-dash), "SPGI 82.2 B+"
# (number-first) and "at B+ 75.6" (prose), none of which matched, so neither
# the auto-retry nor the suppression fired. Line-scoped pairing below: any
# grade+composite pair on the same line as a ticker is a claim, whatever the
# separators or order.
# 2026-06-11 stress suite: "NVDA -- A+ (96.2)" -- a PARENTHESIZED composite
# after the grade (the most natural audit format) was invisible to alt 1, so a
# fabricated grade in that shape shipped unverified. \(? added on both sides.
_GRADE_PAIR_RE = re.compile(
    r"(?:\b(A\+|B\+|[ABCDF])\s*[—–:,-]?\s*\(?\s*(\d{2,3}(?:\.\d)?)(?!\s*[%x\d])\)?)"
    r"|(?:\b(\d{2,3}(?:\.\d)?)\s*[—–:,-]?\s*\(?\s*(A\+|B\+|[ABCDF])(?![\w+])\)?)")
_TICKER_TOKEN_RE = re.compile(r"\b([A-Z]{2,5})\b")
_TICKER_STOPWORDS = {
    "FCF", "ROIC", "ROE", "ROA", "OCF", "NI", "GM", "EPS", "CAGR", "YOY",
    "QOQ", "LTCG", "STCG", "GAAP", "HBM", "DRAM", "EUV", "LBO", "CEO", "CFO",
    "IPO", "ETF", "IRA", "VIX", "USD", "PE", "PS", "PT", "QT", "FY", "YTD",
    "TTM", "DCF", "API", "SEC", "XBRL", "FMP", "LAW", "GRADE", "BUY", "SELL",
    "HOLD", "CASH", "THE", "AND", "FOR", "NOT", "ALL", "ITS", "OUT", "PER",
    # 2026-06-11 -- the 09:45 false-positive suppression: section headers like
    # "WHERE THE 13.3K GOES" were matched as tickers and paired with REAL
    # tool-backed grades further down the line, killing two legitimate audits.
    "WHERE", "WHAT", "WHEN", "WHY", "GOES", "WITH", "FROM", "THIS", "THAT",
    "BOOK", "AUDIT", "TOTAL", "TRADE", "MOVE", "BEST", "ONLY", "EVERY",
    "BOTH", "YOUR", "INTO", "OVER", "ELITE", "BAND", "LIVE", "TURN", "VS",
    # 2026-06-17 -- audit-table label vocabulary mis-read as tickers and reported
    # as "dropped grades" (the live grade-integrity note listed IPS, MORE, STALE,
    # none of which are tickers). These are verdict/label/metric words, never
    # symbols.
    "IPS", "MORE", "STALE", "FLAG", "TRIM", "ADD", "MORE", "NONE", "NA", "TBD",
    "GMV", "NPL", "NPLS", "LATAM", "AWS", "GDP", "FX", "EV", "PEG", "FCFF",
    "MGMT", "REINV", "CONV", "INTL", "ESG", "CAPEX", "OPEX", "COGS", "SGA",
    "STG", "LTG", "TAX", "NET", "GROSS", "SELL", "HELD", "KEEP", "RISK", "CALL",
    "SAME", "DEAD", "ICE", "TAIL", "LOTS", "LOT", "GAIN", "LOSS", "BILL",
    # 2026-06-17 -- doctrine / section vocabulary that appears in audit prose and was
    # misparsed as tickers (FORK from 'REGIME FORK', PATH from 'Path A/B', etc.).
    "FORK", "PATH", "REGIME", "VERDICT", "BOTH", "PIG", "MOAT", "EDGE", "PLAY",
    "CHAIN", "CUT", "RIDE", "POUR", "TRAP", "FORTRESS", "SLEEVE", "FRESH",
    "HARD", "SOFT", "LEAD", "DON", "WATCH", "TOWARD", "RECYCLE", "ANCHOR",
    "EXIT", "CONCENTRATE", "STAY", "ONICE", "UNTOUCHED", "ELITE", "BACK",
    # 2026-06-24 -- order-block / section-header vocabulary mis-read as tickers
    # ("dropped unverified grade for BUYS"). The singular verbs (BUY/SELL/TRIM/
    # ADD/CUT/EXIT/HELD/KEEP) were already covered; their plurals and the
    # adjacent order-sheet words were not, so a grade pair on a "BUYS --" /
    # "SELLS --" header line attached to the header word and shipped a bogus
    # grade-integrity footer on an otherwise-clean book.
    "BUYS", "SELLS", "TRIMS", "ADDS", "HOLDS", "CUTS", "EXITS", "KEEPS",
    "COVER", "COVERS", "SWEEP", "SWEEPS", "WAVE", "WAVES", "DEFER", "DEFERS",
    "ORDER", "ORDERS", "TARGET", "TARGETS", "DUST", "KNIFE", "KNIVES", "ROLL",
    "DEPLOY", "HARVEST", "ROTATE", "REDEPLOY", "DEFERRED",
}


def extract_claimed_grades(response: str) -> list[tuple]:
    """[(ticker, grade, composite_float)] for each precise grade assertion in
    the draft -- a letter grade AND a composite number attributed to a ticker.
    Two passes: the strict adjacency regex, then line-scoped pairing (any
    grade+composite pair sharing a line with a ticker token)."""
    out, seen = [], set()

    def _add(tk, gr, comp):
        try:
            comp = float(comp)
        except (TypeError, ValueError):
            return
        if not (15.0 <= comp <= 100.0):   # composite band; kills percent noise
            return
        key = (tk, comp)
        if key not in seen:
            seen.add(key)
            out.append((tk, gr, comp))

    for m in _GRADE_CLAIM_RE.finditer(response or ""):
        tk = m.group(1).upper()
        if tk in _TICKER_STOPWORDS:   # mirror pass-2: a stopword is never a ticker
            continue
        _add(tk, m.group(2).upper(), m.group(3))

    prev_line_tickers = []   # tickers from the IMMEDIATELY preceding line only
    for line in (response or "").splitlines():
        pairs = []
        for m in _GRADE_PAIR_RE.finditer(line):
            if m.group(1):
                pairs.append((m.start(), m.group(1).upper(), m.group(2)))
            else:
                pairs.append((m.start(), m.group(4).upper(), m.group(3)))
        tickers = [(m.start(), m.group(1)) for m in _TICKER_TOKEN_RE.finditer(line)
                   if m.group(1) not in _TICKER_STOPWORDS
                   and m.group(1) not in ("A", "B", "C", "D", "F")]
        # 2026-06-11 PRECISION FIX (the WHERE/NVDA mis-pairing killed two real
        # audits): pair each grade with the NEAREST ticker BEFORE it on the line,
        # within 48 chars. 2026-06-17 CROSS-LINE FALLBACK (the live META/MELI miss):
        # if a pair has NO same-line owner (grade on its own line, e.g. "Why: A+
        # (91.7)", or only a spurious token like "AI" AFTER the grade), attach it to
        # the ticker in the heading line directly above ("BUY META --"). Bounded to
        # ONE line back; erring toward attribution is the SAFE direction (a missed
        # grade rides out unverified, far worse than a conservative "ungraded" note).
        xline_owner = prev_line_tickers[-1][1] if prev_line_tickers else None
        for ppos, gr, comp in pairs:
            owner = None
            for tpos, tk in tickers:
                if tpos < ppos and (ppos - tpos) <= 48:
                    owner = tk
            if not owner:
                owner = xline_owner
            if owner:
                _add(owner, gr, comp)
        # carry ONLY the immediately-previous line's tickers (reset every line,
        # including blank lines -> no distant heading bleed)
        prev_line_tickers = tickers
    return out


# ── PRICE-FROM-MEMORY GUARD (2026-06-17 red-team C2) ──────────────────────────
# A current-price / $-figure asserted for a ticker is a TRUTH risk on real money if
# no live price was pulled this turn. CONSERVATIVE by construction: we only flag when
# a price is asserted AND ZERO price-bearing tools ran -- so a price legitimately
# quoted from get_portfolio/quotes/compounder (which carry live prices) is NEVER
# touched. We don't try to match each price to each ticker (brittle); the presence of
# ANY price-bearing tool means the brain had live prices to quote.
_PRICE_BEARING_TOOLS = (
    "quote", "price", "get_portfolio", "get_household", "finviz", "compounder_score",
    "compounder_audit", "compounder_score_batch", "reconcile_price", "historical_prices",
    "get_equity", "market_quote", "live_prices", "valuation", "dcf",
)
# A price ASSERTION: a ticker tied to a $-figure via a price verb (is/at/trading/last/
# around/near/per share). Requires the price verb so a market-cap "$5T" or a generic
# number isn't mistaken for a quote.
_PRICE_ASSERT_RE = re.compile(
    r"(?i)("
    r"\b[A-Z]{2,5}\b[^.\n]{0,28}?\b(?:is|at|around|trading(?: at| around)?|last(?:ed)?|"
    r"currently|now|sits? at|near|changed hands at|fetch(?:es|ing)?)\b[^.\n]{0,8}?\$\s?\d[\d,]*(?:\.\d+)?"
    r"|\$\s?\d[\d,]*(?:\.\d+)?[^.\n]{0,14}?\b(?:a share|per share|/sh|on|for)\b[^.\n]{0,8}?\b[A-Z]{2,5}\b"
    r")")


def has_price_assertion(response: str) -> bool:
    try:
        return bool(_PRICE_ASSERT_RE.search(response or ""))
    except Exception:
        return False


def has_price_bearing_tool(tool_calls) -> bool:
    try:
        return any(any(k in str(c.get("name", "")).lower() for k in _PRICE_BEARING_TOOLS)
                   for c in (tool_calls or []))
    except Exception:
        return True   # fail-open: never suppress on a guard-internal error


# ── SOFT (NUMBER-LESS) GRADE GUARD (2026-06-17 red-team HIGH-1) ───────────────
# "AMD is a strong A here" / "MELI is A-tier" -- a letter grade for a ticker with NO
# composite number is invisible to verify_grade_claims (composite-anchored). If the
# ticker wasn't graded by a tool THIS turn, it's an unbacked grade. TIGHT pattern
# (requires a grade VERB/context between ticker and letter, or "-tier") so ordinary
# prose ("NVDA is the best", "a great buy") never trips it.
_SOFT_GRADE_TIGHT_RE = re.compile(
    r"\b([A-Z]{2,5})\b\s+(?:is|looks|stays?|remains?|grades?(?: out)?|rate[ds]?|"
    r"i['’]?d (?:call|rate|put|grade)(?: it)?)\s+(?:still\s+)?(?:an?\s+)?"
    r"(?:strong|solid|clear|easy|weak|hard|mid|low|comfortable|comfortably)?\s*"
    r"(A\+|B\+|[A-F][+-]?)\b(?:[- ]?tier)?"
    r"|\b([A-Z]{2,5})\b\s+(?:is\s+)?(?:an?\s+)?(A\+|B\+|[A-F])[- ]tier")


def neutralize_unbacked_soft_grades(response: str, tool_calls):
    """Replace UNBACKED soft (number-less) letter grades in place with a neutral
    marker; ship the rest. Backed = the ticker has a tool grade this turn (verified
    separately by the numeric path). Returns (clean_text, neutralized_tickers)."""
    try:
        backed = set((extract_tool_grades(tool_calls or []) or {}).keys())
        out = response
        done = []
        for m in list(_SOFT_GRADE_TIGHT_RE.finditer(response or "")):
            tk = (m.group(1) or m.group(3) or "").upper()
            if not tk or tk in backed or tk in _TICKER_STOPWORDS:
                continue
            # don't touch a span that also has a composite (numeric path owns it)
            seg = m.group(0)
            if re.search(r"\d{2,3}", seg):
                continue
            # replace the grade letter token within the matched span with the marker
            gr = m.group(2) or m.group(4)
            if not gr:
                continue
            new_seg = seg[:seg.rfind(gr)] + "(ungraded this turn)"
            out = out.replace(seg, new_seg, 1)
            done.append(tk)
        return out, done
    except Exception:
        return response, []


# Past-tense assertions of THIS-TURN tool work. A draft making these claims
# with ZERO tool calls in the turn is fabricating by definition -- the 6/10
# 23:30 message invented "cache-bypassed ... timestamped 23:25-23:29" with an
# empty tool log, twice in a row.
_LIVE_WORK_CLAIM_RE = re.compile(
    r"(scored live|just ran|re-?scored (?:fresh|live|all)|ran (?:all|the engine|it (?:all|fresh))"
    r"|pulled (?:it )?(?:up )?(?:live|fresh)|cache-?bypassed|live this turn|fresh (?:SEC|XBRL|Finviz)"
    r"|graded live|timestamped \d"
    # broadened 2026-06-15 (red-team: 5/6 natural 'I ran it live' phrasings slipped):
    # a work verb within ~30 chars of a freshness word, plus the common set phrases.
    r"|(?:checked|pulled|scored|verified|grad(?:ed|ing)|ran|looked up)"
    r"[^.\n]{0,30}\b(?:live|fresh|now|just now|right now|current|the latest|real-?time)\b"
    r"|(?:live|fresh|hot) off the (?:compounder )?engine"
    r"|verified against [^.\n]{0,20}(?:current|the current|latest|the latest|live) "
    r"(?:filings|data|numbers|prices|quotes))", re.IGNORECASE)


def claims_live_tool_work(response: str) -> bool:
    """True if the draft asserts it ran tools/grading THIS turn."""
    return bool(_LIVE_WORK_CLAIM_RE.search(response or ""))


def _result_to_text(result) -> str:
    """Normalize a captured tool result (dict / str / list of content blocks)
    into a single searchable string."""
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        try:
            return json.dumps(result)
        except Exception:
            return str(result)
    if isinstance(result, list):
        parts = []
        for b in result:
            if isinstance(b, dict):
                parts.append(b.get("text") or _result_to_text(b))
            else:
                parts.append(str(b))
        return " ".join(parts)
    return str(result)


def extract_tool_grades(tool_calls) -> dict:
    """{TICKER: (composite_float, grade_str)} from every compounder tool RESULT in
    this turn's tool_calls (compounder_score / compounder_rank / compounder_dossier).
    Robust to dict results, JSON-string results, nested arrays, and dossier text."""
    grades: dict = {}

    def _put(tk, comp, gr):
        if not tk:
            return
        try:
            comp = float(comp)
        except (TypeError, ValueError):
            return
        grades[str(tk).upper().strip()] = (comp, str(gr or "").strip().upper())

    for c in (tool_calls or []):
        if not isinstance(c, dict):
            continue
        name = str(c.get("name", "")).lower()
        if "compounder" not in name and "dossier" not in name:
            continue
        txt = _result_to_text(c.get("result"))
        if not txt:
            continue
        # 1) structured JSON (single score, or rank/board arrays)
        try:
            data = json.loads(txt)
        except Exception:
            data = None
        if isinstance(data, dict):
            if data.get("ticker") and data.get("composite") is not None:
                _put(data.get("ticker"), data.get("composite"), data.get("grade"))
            for key in ("top", "portfolio_scores", "board", "rows", "results"):
                for row in (data.get(key) or []):
                    if isinstance(row, dict):
                        _put(row.get("ticker"), row.get("composite"), row.get("grade"))
        # 2) regex fallback over the raw text (nested JSON the loader missed)
        for m in re.finditer(
                r'"ticker"\s*:\s*"([A-Za-z.]{1,6})".{0,160}?"composite"\s*:\s*'
                r'([\d.]+).{0,80}?"grade"\s*:\s*"([^"]+)"', txt, re.DOTALL):
            _put(m.group(1), m.group(2), m.group(3))
        # 3) dossier text form: "[COMPOUNDER] TSM -- composite 76.4/100 (B+)"
        for m in re.finditer(
                r'\[COMPOUNDER\]\s+([A-Z]{2,5})\b.{0,240}?composite\s+([\d.]+)\s*/\s*'
                r'100\s*\(([^)]+)\)', txt, re.DOTALL | re.IGNORECASE):
            _put(m.group(1), m.group(2), m.group(3))
    return grades


def _is_shorthand_of_graded(token: str, graded_tickers) -> bool:
    """True if `token` is an obvious short form of a ticker actually graded this
    turn -- a strict prefix that the full graded symbol extends by at most one
    trailing character (OMA->OMAB, GOOG->GOOGL, BRK->BRKB).

    The 2026-06-24 false positive: the brain graded OMAB live, then referred to it
    in prose as "OMA", and a cross-line grade pair attached to "OMA" -> the guard
    reported "dropped unverified grade for OMA" on a clean answer, even though OMAB
    WAS graded. Such a token is BACKED, not a fabrication.

    Length-guarded (token >= 3 chars, exactly one trailing char added) so a real
    short ticker can NEVER be swallowed by a longer graded name -- e.g. MA (2 chars)
    is not treated as shorthand for MATX, and a fabricated grade for a genuinely
    different ticker still flags."""
    if not token or len(token) < 3:
        return False
    token = token.upper()
    for g in (graded_tickers or ()):
        g = str(g).upper()
        if g != token and g.startswith(token) and (len(g) - len(token)) == 1:
            return True
    return False


def verify_grade_claims(response: str, tool_calls, tol: float = 1.0) -> list[dict]:
    """Cross-check each precise grade claim against the turn's compounder tool
    results. Returns [{ticker, claimed, actual, reason}] for every claim that has
    NO backing result or whose composite differs by more than `tol`. Empty => clean.
    The composite is the precisely-fabricated number; the grade letter is derived
    from it, so a composite match implies the letter is right."""
    claimed = extract_claimed_grades(response)
    if not claimed:
        return []
    actual = extract_tool_grades(tool_calls)
    graded_tickers = set(actual.keys())
    findings = []
    for tk, gr, comp in claimed:
        a = actual.get(tk)
        if a is None:
            # An obvious abbreviation of a ticker graded this turn (OMA->OMAB) is
            # backed by that grade, not a fabrication -- don't flag it.
            if _is_shorthand_of_graded(tk, graded_tickers):
                continue
            findings.append({
                "ticker": tk, "claimed": f"{gr} {comp}", "actual": None,
                "reason": "no compounder tool returned a grade for this ticker this turn",
            })
        elif abs(a[0] - comp) > tol:
            findings.append({
                "ticker": tk, "claimed": f"{gr} {comp}",
                "actual": f"{a[1]} {a[0]:g}".strip(),
                "reason": "claimed composite does not match the tool result",
            })
    return findings


def build_grade_correction_message(findings: list, actual_grades: dict) -> str:
    """Honest replacement when per-claim grade verification suppresses."""
    lines = ["I caught myself stating compounder grades that don't match this "
             "turn's tool output -- suppressed before sending:"]
    for f in findings[:8]:
        if f.get("actual"):
            lines.append(f"  {f['ticker']}: I wrote {f['claimed']}, the engine "
                         f"actually returned {f['actual']}")
        else:
            lines.append(f"  {f['ticker']}: I wrote {f['claimed']} but never graded "
                         f"it this turn (no compounder_score/rank result behind it)")
    verified = ", ".join(f"{t} {g[1]} {g[0]:g}" for t, g in
                          list((actual_grades or {}).items())[:10])
    if verified:
        lines.append(f"Tool-verified grades this turn: {verified}.")
    # Natural conversation only -- never point the operator at a command.
    lines.append("Just say 'go again' and I'll redo it with the engine, "
                 "verified numbers only.")
    return "\n".join(lines)


def correct_grade_claims(response: str, findings: list, actual_grades: dict):
    """In-place snap of mis-stated grades to the engine's verified value (2026-06-16).

    THE BUG THIS FIXES: ``verify_grade_claims`` lumps two unlike failures into one
    list. A finding with ``actual is None`` is genuine fabrication -- no compounder
    tool produced a grade for that ticker this turn, nothing to fall back on, must
    suppress. But a COMPOSITE-MISMATCH finding (``actual`` populated) means the
    engine DID grade the ticker this turn and the brain merely mis-typed the number
    (wrote ``TSM F 20.0`` when ``compounder_score`` returned ``TSM B+ 76.4`` THIS
    turn). The correct value is already in hand -- throwing the whole board away and
    looping "say go again" on a recoverable typo is the exact failure Alex called
    out. Here we rewrite the wrong number to the engine's verified one in place and
    ship the board; only the genuinely-unbacked claims stay suppressed.

    Returns ``(corrected_text, n_corrected, residual_findings)``:
      - corrected_text: ``response`` with every locatable mismatch snapped to the
        engine's grade+composite.
      - n_corrected: how many distinct tickers were snapped.
      - residual_findings: the findings that must STILL suppress -- every
        ``actual is None`` fabrication, plus any mismatch we could not locate in the
        text to rewrite (fail-CLOSED: if we can't prove the swap landed, we do not
        ship a wrong number, we suppress).

    Pure function, no I/O. Mirrors ``extract_claimed_grades`` pairing exactly (same
    regexes, same nearest-ticker-before-within-48-chars rule) so a span we rewrite
    is the same span the verifier flagged.
    """
    actual_grades = actual_grades or {}
    # Split: correctable (mismatch WITH a tool grade this turn) vs residual (no
    # tool behind it -> real fabrication, never correctable).
    correctable, residual = {}, []
    for f in (findings or []):
        tk = f.get("ticker")
        if f.get("actual") and tk and tk in actual_grades:
            correctable[tk] = actual_grades[tk]   # (comp_float, grade_str)
        else:
            residual.append(f)
    if not correctable:
        return response, 0, residual

    fixed_tickers = set()
    out_lines = []
    for line in (response or "").splitlines():
        # grade+composite pairs on this line, with their spans (mirror extractor)
        pairs = []   # (start, end, comp_str)
        for m in _GRADE_PAIR_RE.finditer(line):
            comp_str = m.group(2) if m.group(1) else m.group(3)
            pairs.append((m.start(), m.end(), comp_str))
        if not pairs:
            out_lines.append(line)
            continue
        tickers = [(m.start(), m.group(1)) for m in _TICKER_TOKEN_RE.finditer(line)
                   if m.group(1) not in _TICKER_STOPWORDS
                   and m.group(1) not in ("A", "B", "C", "D", "F")]
        # Build span replacements; apply right-to-left so offsets stay valid.
        repls = []   # (start, end, new_segment, ticker)
        for s, e, comp_str in pairs:
            owner = None
            for tpos, tk in tickers:
                if tpos < s and (s - tpos) <= 48:
                    owner = tk
            if not owner or owner not in correctable:
                continue
            try:
                cf = float(comp_str)
            except (TypeError, ValueError):
                continue
            vcomp, vgrade = correctable[owner]
            if abs(cf - vcomp) <= 1.0:
                continue   # already the engine's number -> nothing to fix
            seg = line[s:e]
            new_comp = f"{vcomp:g}"
            # Swap the composite token first (digits/dot only -> unambiguous), then
            # the grade letter. Preserves the line's separators / parens / order.
            new_seg = seg.replace(comp_str, new_comp, 1)
            for cg in ("A+", "B+", "A", "B", "C", "D", "F"):
                if cg in seg:
                    new_seg = new_seg.replace(cg, (vgrade or cg), 1)
                    break
            repls.append((s, e, new_seg, owner))
        if not repls:
            out_lines.append(line)
            continue
        for s, e, new_seg, owner in sorted(repls, key=lambda r: r[0], reverse=True):
            line = line[:s] + new_seg + line[e:]
            fixed_tickers.add(owner)
        out_lines.append(line)

    # Any correctable ticker we never managed to rewrite must suppress, not ship.
    for tk in correctable:
        if tk not in fixed_tickers:
            residual.append({
                "ticker": tk, "claimed": "(mismatch)",
                "actual": f"{actual_grades[tk][1]} {actual_grades[tk][0]:g}".strip(),
                "reason": "grade mismatch could not be located in the text to correct",
            })
    return "\n".join(out_lines), len(fixed_tickers), residual


def neutralize_unbacked_grades(response: str, residual: list):
    """Surgically strip UNBACKED grade claims in place, ship the rest (2026-06-16).

    THE BUG THIS FIXES: the guard was ALL-OR-NOTHING. When the brain produced a
    correct, tool-backed analysis of the asked name (e.g. BHC graded + snapped to
    the engine's F 31.7) but ALSO dropped one stray grade for a ticker it did NOT
    run this turn -- a name recalled from earlier context, or one the engine
    REFUSES to grade (OGN/CPNG) -- the whole turn was thrown away and replaced with
    a 'say go again' message. Alex then said 'go again', the brain dragged in
    another stray ticker, and it looped forever (the exact failure he screamed at:
    "fix yourself why is this happening").

    Now: locate each genuinely-unbacked claim (``actual is None``) and replace just
    its grade token with a neutral marker, leaving the real analysis intact. The
    span logic mirrors ``extract_claimed_grades`` / ``correct_grade_claims`` exactly
    (same regexes, same nearest-ticker-before-within-48-chars rule).

    Returns ``(clean_text, n_neutralized, unlocatable)``:
      - clean_text: ``response`` with each locatable unbacked grade -> "(ungraded
        this turn)".
      - n_neutralized: distinct tickers neutralized.
      - unlocatable: residual findings whose span we could NOT find -> the caller
        must still suppress those (fail-CLOSED: never ship a number we can't prove
        we removed).
    """
    # Only ACTUAL-IS-NONE findings are neutralizable here; a populated `actual` is a
    # mismatch that correct_grade_claims already owns (snap, don't strip).
    targets = {f.get("ticker") for f in (residual or [])
               if f.get("ticker") and not f.get("actual")}
    other = [f for f in (residual or [])
             if not (f.get("ticker") and not f.get("actual"))]
    if not targets:
        return response, 0, list(residual or [])

    done = set()
    out_lines = []
    prev_line_tickers = []   # immediately-preceding line only (mirror extract)
    for line in (response or "").splitlines():
        pairs = []
        for m in _GRADE_PAIR_RE.finditer(line):
            pairs.append((m.start(), m.end()))
        tickers = [(m.start(), m.group(1)) for m in _TICKER_TOKEN_RE.finditer(line)
                   if m.group(1) not in _TICKER_STOPWORDS
                   and m.group(1) not in ("A", "B", "C", "D", "F")]
        if not pairs:
            out_lines.append(line)
            prev_line_tickers = tickers
            continue
        # 2026-06-17: per-pair, prefer the nearest same-line ticker BEFORE the grade;
        # if none, fall back to the heading line directly above (mirror
        # extract_claimed_grades) -- so a cross-line unbacked grade (the live
        # META/MELI miss) is LOCATABLE and stripped in place, instead of going
        # unlocatable and nuking the whole turn.
        _xline_owner = prev_line_tickers[-1][1] if prev_line_tickers else None
        repls = []
        for s, e in pairs:
            owner = None
            for tpos, tk in tickers:
                if tpos < s and (s - tpos) <= 48:
                    owner = tk
            if not owner:
                owner = _xline_owner
            if not owner or owner not in targets:
                continue
            # _GRADE_PAIR_RE consumes an optional TRAILING ')' but never the leading
            # '(' -- absorb it so "(F 21.0)" -> "ungraded this turn", not "(ungraded".
            if s > 0 and line[s - 1] == "(":
                s -= 1
            repls.append((s, e, owner))
        if not repls:
            out_lines.append(line)
            prev_line_tickers = tickers
            continue
        for s, e, owner in sorted(repls, key=lambda r: r[0], reverse=True):
            line = line[:s] + "ungraded this turn" + line[e:]
            done.add(owner)
        out_lines.append(line)
        prev_line_tickers = tickers

    unlocatable = list(other)
    for tk in targets:
        if tk not in done:
            unlocatable.append({
                "ticker": tk, "claimed": "(unbacked)", "actual": None,
                "reason": "unbacked grade could not be located in the text to strip",
            })
    return "\n".join(out_lines), len(done), unlocatable


# ═════════════════════════════════════════════════════════════════════════════
# Diagnostic logging
# ═════════════════════════════════════════════════════════════════════════════

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOG_DIR = os.path.join(
    _BASE_DIR, "data", "cowork_diagnostics", "state_claim_violations"
)


def log_event_to_disk(result, log_dir: str | None = None) -> str:
    """Persist a flagged event for diagnostics. Returns the path
    written (or empty string on failure)."""
    target_dir = log_dir or DEFAULT_LOG_DIR
    try:
        os.makedirs(target_dir, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"state_claim_{ts}_{int(time.time() * 1000) % 1_000_000}.json"
        path = os.path.join(target_dir, fname)
        payload = {
            "timestamp_unix": time.time(),
            "event_type": ("oracle_advisory_flag"
                           if getattr(result, "oracle_flagged", False)
                           else "state_claim_violation"),
            "action": getattr(result, "action", "unknown"),
            "state_flags": getattr(result, "state_flags", []),
            # silent-advisory era (2026-07-01): the footer no longer ships,
            # so the disk record is where a flagged concern lives.
            "oracle_severity": getattr(result, "oracle_severity", ""),
            "oracle_concern": getattr(result, "oracle_concern", ""),
            "oracle_evidence": getattr(result, "oracle_evidence", ""),
            "original_draft": getattr(result, "original_draft", ""),
            "user_message": getattr(result, "user_message", ""),
            "tool_calls_summary": [
                {"name": (c or {}).get("name")}
                for c in (getattr(result, "tool_calls", []) or [])
                if isinstance(c, dict)
            ],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        return path
    except Exception:
        return ""


# Step 26 alias kept for backwards compatibility.
log_fabrication_to_disk = log_event_to_disk
