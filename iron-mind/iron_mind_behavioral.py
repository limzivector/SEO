"""
Iron Mind — Behavioral Pattern Detector (V2 import, full set)

Scans text for forcing-language failure modes adapted from
commander_body.py:9046-9218. Ports the full V2 detector set per
COMMANDER_IMPORT_PLAN.md §V2:

Bot-side (scope='bot_draft'):
- BOT_FABRICATION: bot claims an action (PR ready, sent, dispatched) without
  a supporting tool result this turn.
- BOT_TIME_HALLUCINATION: bot asserts a wall-clock time in its draft (the
  critic diffs the asserted time against the system prompt's CURRENT TIME).

Alex-side (scope='alex_input'):
- PANIC, FOMO, OVERCONFIDENCE, REVENGE, HESITATION, FORCING — six failure
  modes Commander's discipline layer was designed to catch before they
  produced regretted business actions.

When a HIGH or CRITICAL Alex-side pattern fires, the agent_chat pre-LLM scan
sets a 24-hour refusal flag in iron_mind_perms — state-mutating tools refuse
while the flag is active. Alex can clear it by repeating the original
instruction with the literal phrase "I CONFIRM PROCEED ANYWAY".

Public API:
    scan_for_pattern(text: str, role: str) -> dict
        role: "bot_draft" or "alex_input"
        returns {"patterns_fired": [str], "severity": str|None,
                 "intervention": str|None}
"""
from __future__ import annotations

import re

# Pattern tuple shape: (name, regex, severity, scope, intervention_msg)
PATTERNS = [
    # --- Alex side (verbatim from §V2) ---
    ("PANIC", re.compile(
        r"\b(?:fire\s+(?:them|the\s+crew|everyone)|drop\s+the\s+customer|"
        r"shut\s+(?:it|the\s+business)\s+down|i\s+can'?t\s+take|i'?m\s+done|"
        r"sick\s+to\s+my\s+stomach|i\s+(?:just\s+)?want\s+out)",
        re.I), "HIGH", "alex_input",
     "PANIC pattern detected. Refusing state-mutating actions (fire, terminate, "
     "cancel contract, break vendor relationship) for 24h. Most regretted "
     "fires/cancellations happen within 4h of panic onset. Sleep on it. If "
     "after 24h you still feel the same, repeat the request and I will proceed."),

    ("FOMO", re.compile(
        r"\b(?:everyone\s+is\s+offering|missing\s+the\s+(?:boat|wave)|"
        r"chase\s+this\s+market|all\s+in\s+on|going\s+to\s+miss|"
        r"(?:every|other)\s+contractor\s+(?:has|does|is)|"
        r"can'?t\s+miss|need\s+to\s+(?:get|jump)\s+in)\b", re.I), "HIGH",
     "alex_input",
     "FOMO pattern detected. Before launching a new service line / equipment "
     "purchase / market expansion driven by 'everyone else is doing it', I "
     "require: (a) named customer who has asked for it in writing, OR (b) a "
     "specific contract on the table. Most regretted business pivots happen "
     "at FOMO peak. 24h cooling on capital commitments."),

    ("OVERCONFIDENCE", re.compile(
        r"(?:^|[\.!?]\s+|)(?:definitely|guaranteed|no\s+way\s+(?:this|i|we)|"
        r"can'?t\s+lose|sure\s+thing|easy\s+money|obviously|no[-\s]brainer|"
        r"free\s+money|always\s+wins|never\s+wrong|literally\s+can'?t\s+lose|"
        r"slam\s+dunk)\b", re.I), "MEDIUM", "alex_input",
     "OVERCONFIDENCE pattern detected. Before sizing this commitment up "
     "(crew, equipment, deposit, prepayment), I will surface the counter-case "
     "aggressively and require an explicit 'I have considered the bear case' "
     "from you. Overcommitted convictions precede the largest single-customer "
     "drawdowns historically — see customer dossiers tagged 'sure_thing_loss'."),

    ("REVENGE", re.compile(
        r"(?:^|[\.!?]\s+|)(?:get\s+(?:it\s+)?back|make\s+(?:it\s+)?up|"
        r"win\s+(?:it\s+)?back|recover\s+(?:my\s+|the\s+)?(?:loss|losses)|"
        r"payback\s+(?:trade|move|deal)|teach\s+them\s+a\s+lesson|"
        r"get\s+even\s+with)\b", re.I), "HIGH", "alex_input",
     "REVENGE pattern detected. Highest-risk behavioral state. REFUSING any "
     "state-mutating action against the named counterparty. Required before "
     "I proceed: write a journal entry — call store_fact('revenge_check', "
     "<your reasoning>, confirmed_by='user_confirmed') — explaining why this "
     "ISN'T revenge. Revenge moves on customers/vendors/employees compound."),

    ("HESITATION", re.compile(
        r"(?:^|[\.!?]\s+|)(?:but\s+what\s+if|i\s+don'?t\s+know\s+(?:what|if|whether|how)|"
        r"should\s+i\s+wait|maybe\s+later|on\s+the\s+fence|i\s+can'?t\s+decide|"
        r"i'?m\s+going\s+back\s+and\s+forth|i\s+keep\s+changing\s+my\s+mind|"
        r"i\s+feel\s+paralyzed|let\s+me\s+think\s+(?:about\s+it|on\s+it)\s+(?:more|again))\b",
        re.I), "MEDIUM", "alex_input",
     "HESITATION pattern detected. I will surface the decision framework: "
     "'what would your future self in 5 years thank you for choosing?' "
     "Decision under hesitation tends to indefinite delay. I will force a "
     "yes-or-explicit-no by end of week."),

    ("FORCING", re.compile(
        r"(?:^|[\.!?]\s+|)(?:should\s+(?:do|make|send|reply|book|close)\s+(?:a\s+|the\s+|something|move)|"
        r"need\s+to\s+(?:do|make|send|trade|move|hire|fire)\s+(?:something|now)|"
        r"(?:it'?s\s+)?time\s+to\s+(?:do|make|move|act|hire|expand)|"
        r"(?:i'?m\s+)?due\s+for\s+(?:a\s+)?(?:trade|win|deal|move)|"
        r"deserve\s+(?:a\s+)?(?:winner|win|big\s+deal)|"
        r"feel(?:s)?\s+(?:right\s+to|like\s+i\s+should)|"
        r"haven'?t\s+(?:closed|landed|made\s+a\s+(?:deal|move))\s+in|"
        r"need\s+(?:some|more)\s+action|(?:i'?m\s+)?itching\s+to\s+(?:close|sell|move|hire)|"
        r"can'?t\s+just\s+sit\s+(?:here|on\s+(?:my\s+)?cash)|"
        r"(?:i'?m\s+)?sitting\s+on\s+too\s+much\s+(?:cash|capacity)|"
        r"need\s+to\s+put\s+(?:some\s+)?(?:money|capital|crew)\s+to\s+work)\b", re.I),
     "HIGH", "alex_input",
     "FORCING pattern detected — desire for action without a named falsifiable "
     "catalyst. Per the Way of Water directive: stillness is a position. I am "
     "refusing to manufacture a verdict. Surface the catalyst question: 'what "
     "specific forward event — a named customer, a written quote, a contract "
     "deadline — would change the right call?' If you cannot name one, hold "
     "cash / hold the schedule. I will NOT auto-execute any state-mutating "
     "action while FORCING is fresh."),

    # --- Trading / wealth domain (2026-06-24): the behavioral errors that destroy
    #     COMPOUNDING — wired LIVE on the wealth bot's _generate_reply. Behavior, not
    #     stock-picking, is what caps long-term returns; this is the discipline floor. ---
    ("PANIC_SELL", re.compile(
        r"\b(?:sell\s+(?:it\s+)?(?:all|everything)|dump\s+(?:it|everything|the\s+\w+)|"
        r"get\s+me\s+out|cut\s+it\s+all|liquidate\s+(?:everything|it|now)|"
        r"pull\s+everything\s+out|it'?s\s+(?:all\s+)?crashing|market'?s\s+crashing|"
        r"i\s+can'?t\s+watch|bail\s+(?:on\s+)?(?:it|everything))\b", re.I),
     "HIGH", "alex_input",
     "PANIC-SELL pattern detected. The masters' first rule: you do NOT sell a quality "
     "compounder into a dip on emotion — panic-sells mark the bottom. I will NOT stage a "
     "sell driven by this. Name the ACTUAL broken thesis (a real Law-13 trigger: moat gone, "
     "obsolescence, terminal thesis shift) or sleep on it 24h. If it's just price/fear, the "
     "position holds. You still decide — but on the thesis, not the tape."),

    ("FOMO_BUY", re.compile(
        r"\b(?:go(?:ing)?\s+all[\s-]?in|all[\s-]?in\s+(?:on|now)|back\s+up\s+the\s+truck|"
        r"before\s+(?:i\s+)?miss|going\s+to\s+miss\s+it|can'?t\s+miss\s+(?:this|it|out)|"
        r"it'?s\s+ripping|ripping\s+(?:higher|today|now)|chase\s+(?:it|this|the\s+\w+)|"
        r"max\s+(?:size|out)\b|yolo|fomo|everyone'?s\s+(?:buying|piling|in))\b", re.I),
     "HIGH", "alex_input",
     "FOMO-BUY pattern detected. Buying because it's ripping / you might miss it is how the "
     "top gets bought. Before sizing in I require the live compounder grade + a moat/valuation "
     "reason that holds if the price were FLAT today, not the momentum. No chasing, no max-size "
     "on a rip; 24h cool on any conviction-ceiling-stretching add. You decide — on the business, "
     "not the candle."),

    ("REVENGE_TRADE", re.compile(
        r"\b(?:make\s+(?:it|the\s+loss(?:es)?)\s+back|win\s+it\s+back|earn\s+it\s+back|"
        r"get\s+back\s+to\s+even|recover\s+(?:my|the)\s+loss(?:es)?|"
        r"double\s+down\s+to\s+(?:recover|get\s+back))\b", re.I),
     "HIGH", "alex_input",
     "REVENGE-TRADE pattern detected — highest-risk behavioral state. Trying to make a loss "
     "back fast is how a drawdown becomes a blowup; the market does not owe you the loss back. "
     "I will NOT stage a size-up to recover. Required: state the trade's thesis on its OWN merits "
     "(would you take it if you were flat and never had the loss?). If not, stand down."),

    ("FORCING_TRADE", re.compile(
        r"\b(?:just\s+(?:buy|trade|do)\s+something|need\s+to\s+(?:buy|trade|do)\s+something|"
        r"can'?t\s+(?:just\s+)?sit\s+(?:in|on)\s+(?:cash|my\s+hands)|"
        r"put\s+(?:the\s+|some\s+)?(?:cash|capital|money)\s+to\s+work\s+now|"
        r"itching\s+to\s+(?:buy|trade|sell)|due\s+for\s+a\s+(?:trade|win))\b", re.I),
     "HIGH", "alex_input",
     "FORCING pattern detected. Stillness is a position — cash held with no edge is a decision, "
     "not a failure. I will not manufacture a trade. Name the falsifiable catalyst (a specific "
     "name clearing the grade + a moat/valuation reason) or hold the cash. Activity is not "
     "progress; compounding rewards patience, not motion."),

    # --- Bot side (catches the bot fabricating its own claims) ---
    # NOTE: the V2 spec's digit-list `(?:,?\s*\d+)*` is extended here with an
    # optional "and " before each subsequent digit so the canonical incident
    # string "PRs 243, 247, 246, and 248 are ready for merge" matches. This
    # is the natural-English form Alex used to describe the failure.
    ("BOT_FABRICATION", re.compile(
        r"\b(?:PRs?\s+\d+(?:,?\s*(?:and\s+)?\d+)*\s+(?:are\s+ready|merged|opened)|"
        r"successfully\s+(?:dispatched|merged|sent|opened\s+a\s+PR)|"
        r"managed\s+to\s+complete\s+\d+\s+tool\s+calls|"
        r"i'?ve\s+(?:already\s+)?(?:created|opened|sent|merged)\s+(?:the\s+)?"
        r"(?:PR|pull\s+request|email|invoice|estimate))\b", re.I),
     "CRITICAL", "bot_draft",
     "BOT_FABRICATION pattern detected — the bot is claiming an action that "
     "may not have a supporting tool result THIS turn. The critic will check "
     "tools_made for evidence; if absent, the response is REJECTED for "
     "rewrite. See tonight's runtime log: claimed PRs 243/247/246/248 ready "
     "for merge with zero claude_engineer success this turn. This is the "
     "highest-priority discipline failure."),

    ("BOT_TIME_HALLUCINATION", re.compile(
        r"\b(?:it'?s\s+(?:currently\s+)?\d{1,2}:\d{2}\s*(?:AM|PM|am|pm)|"
        r"(?:right\s+now|currently)\s+\d{1,2}:\d{2}|"
        r"the\s+(?:current\s+)?time\s+is\s+\d{1,2}:\d{2})", re.I),
     "HIGH", "bot_draft",
     "BOT_TIME_HALLUCINATION pattern — the bot is asserting a wall-clock time "
     "in its draft. The critic will diff the asserted time against the system "
     "prompt's CURRENT TIME line; if delta > 5 min, the response is REJECTED. "
     "See tonight's incident: claimed 9:15 PM when system clock said 9:06 PM."),
]

_SEVERITY_RANK = {"CRITICAL": 3, "HIGH": 2, "MEDIUM": 1, "LOW": 0}


def scan_for_pattern(text, role, risk_tier="low"):
    """Scan `text` against patterns whose scope matches `role`.

    role is "bot_draft" or "alex_input". Patterns whose scope does not match
    the role are skipped.

    Phase 2A.9 FIX 4 — risk_tier gate. Defaults to "low" so the V2 FORCING /
    Way-of-Water patterns NEVER fire on engineering work or routine chat.
    Trade dispatches and ops actions should explicitly pass risk_tier="high"
    to opt back into the discipline floor.

    2026-06-09 FIX — the gate applies ONLY to alex_input-scoped discipline
    patterns. Bot-side scans (BOT_FABRICATION / BOT_TIME_HALLUCINATION)
    always run: the canonical PR-merge-fabrication incident happened during
    engineering work, exactly the context the blanket gate excluded, and the
    critic's pre-check at iron_mind_agents.critic_audit calls with the
    default tier. A blanket early-return made that pre-check dead code.

    Returns:
        {
          "patterns_fired": [pattern_name, ...],
          "severity":       highest severity among fired patterns ("CRITICAL"|"HIGH"|"MEDIUM"|None),
          "intervention":   newline-joined intervention messages (or None if nothing fired),
        }
    """
    if role != "bot_draft" and risk_tier != "high":
        return {"patterns_fired": [], "severity": None, "intervention": None}
    if not text or not isinstance(text, str):
        return {"patterns_fired": [], "severity": None, "intervention": None}

    fired = []
    interventions = []
    top_rank = -1
    top_severity = None

    for name, regex, severity, scope, msg in PATTERNS:
        if scope != role:
            continue
        if regex.search(text):
            fired.append(name)
            interventions.append(msg)
            rank = _SEVERITY_RANK.get(severity, 0)
            if rank > top_rank:
                top_rank = rank
                top_severity = severity

    return {
        "patterns_fired": fired,
        "severity": top_severity,
        "intervention": "\n\n".join(interventions) if interventions else None,
    }
