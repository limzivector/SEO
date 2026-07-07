"""
iron_mind_ticker_validator_32.py -- Step 32 (2026-05-26)

Ticker parsing validation + debate-mode protection.

Iron Mind has a recurring misroute pattern: the dossier fast-path
regex at iron_mind_commands.py:1313 uses `[A-Z]{2,5}` which becomes
case-insensitive at the search call (re.IGNORECASE), so phrases like
"evaluate using a different lens" capture "using" as a ticker
candidate. _resolve_ticker then accepts it because:
  - "using" isn't in the existing _TICKER_STOPWORDS set
  - it's not in _COMPANY_NAME_TO_TICKER
  - "USING" matches the ^[A-Z]{1,5}$ format check

The fix is two-layer validation BEFORE routing to a ticker
specialist (dossier, quote, proof):

  Stage 1 -- ticker universe whitelist
    is_known_ticker(c): True only if c is in portfolio.json,
    a curated watchlist, the SEC ticker map, or a known index
    ETF set. False otherwise. Combined with a blocklist of
    English words that happen to fit ticker shape.

  Stage 2 -- conversational context detection
    is_debate_mode(msg): True when the message contains
    multiple debate-mode signals (defend, revise, philosophical,
    "your reasoning", etc).
    message_explicitly_blocks_routing(msg): True when the
    message contains anti-routing signals ("don't run", "no
    quantitative", etc).

A ticker candidate is treated as valid IF
is_likely_ticker_not_english(c) is True AND the message is NOT
in debate mode AND the message does not explicitly block
routing.

Public API
==========
  is_known_ticker(candidate)
  is_likely_ticker_not_english(candidate)
  is_debate_mode(message)
  message_explicitly_blocks_routing(message)
  log_misroute_prevented(message, rejected_candidate, decision)
"""

from __future__ import annotations

import json
import os
import re
import time


_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_PORTFOLIO_PATH = os.path.join(_BASE_DIR, "data", "portfolio.json")
_THESIS_PATH = os.path.join(_BASE_DIR, "data", "thesis.json")
_MISROUTE_LOG_DIR = os.path.join(
    _BASE_DIR, "data", "cowork_diagnostics", "ticker_misroutes_prevented"
)


# ─── Layer 1: portfolio + thesis universe (cached) ──────────────────────────

_PORTFOLIO_TICKERS_CACHE: set[str] = set()
_THESIS_TICKERS_CACHE: set[str] = set()
_TICKERS_CACHE_TS: float = 0.0
_TICKERS_CACHE_TTL_SECS: float = 60.0  # re-read at most once a minute


def _load_portfolio_tickers() -> set[str]:
    """Return the set of ticker symbols (uppercase) currently in
    data/portfolio.json. Cached for 60s; treats missing/malformed file
    as empty set."""
    global _PORTFOLIO_TICKERS_CACHE, _TICKERS_CACHE_TS
    now = time.time()
    if _PORTFOLIO_TICKERS_CACHE and (now - _TICKERS_CACHE_TS) < _TICKERS_CACHE_TTL_SECS:
        return _PORTFOLIO_TICKERS_CACHE
    out: set[str] = set()
    try:
        if os.path.exists(_PORTFOLIO_PATH):
            with open(_PORTFOLIO_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            for p in (data.get("positions") or []):
                tk = (p.get("ticker") or "").upper().strip()
                if tk:
                    out.add(tk)
    except Exception:
        pass
    _PORTFOLIO_TICKERS_CACHE = out
    _TICKERS_CACHE_TS = now
    return out


def _load_thesis_tickers() -> set[str]:
    """Return the set of ticker symbols (uppercase) that have a written
    thesis entry in data/thesis.json. Re-uses the same cache window."""
    global _THESIS_TICKERS_CACHE
    # _TICKERS_CACHE_TS is shared with portfolio; if portfolio is fresh,
    # thesis is fresh too (we reload them together).
    now = time.time()
    if _THESIS_TICKERS_CACHE and (now - _TICKERS_CACHE_TS) < _TICKERS_CACHE_TTL_SECS:
        return _THESIS_TICKERS_CACHE
    out: set[str] = set()
    try:
        if os.path.exists(_THESIS_PATH):
            with open(_THESIS_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                for k in data.keys():
                    if k and not k.startswith("_"):
                        out.add(k.upper().strip())
    except Exception:
        pass
    _THESIS_TICKERS_CACHE = out
    return out


# ─── Layer 2: curated watchlist + index ETFs ────────────────────────────────

WATCHLIST_TICKERS = {
    # S&P leaders + common deep-dive targets (mirrored from
    # iron_mind_commands.py:_COMPANY_NAME_TO_TICKER values + watchlist
    # from iron_mind_thesis_ledger.py)
    "AAPL", "TSLA", "NFLX", "SPOT", "UBER", "SHOP",
    "SPGI", "MSCI", "MCO", "V", "MA", "BRK.B", "COST",
    "WMT", "JPM", "GS", "XOM", "CVX", "LVMUY", "HESAY",
    "AMD", "INTC", "QCOM", "CRM", "SNOW", "NOW",
    "ADBE", "PANW", "ANET", "ISRG", "INTU", "NVO",
    "PINS", "RBLX", "SNAP",
}

INDEX_ETFS = {
    "SPY", "QQQ", "VTI", "VOO", "DIA", "IWM", "IBIT", "BITO",
    "GLD", "SLV", "TLT", "AGG", "VXUS", "VEA", "VWO",
    "AVUV",  # also in portfolio but listed here for redundancy
}


# ─── Layer 3: SEC ticker map (cached, ~10K entries) ─────────────────────────

_SEC_TICKERS_CACHE: set[str] | None = None


def _load_sec_tickers() -> set[str]:
    """Lazily load the SEC ticker map and return the set of symbols.
    Caches indefinitely (~10K entries; map only changes every few
    days, refreshed by iron_mind_sec on its own 7-day TTL). Returns
    empty set if SEC module unavailable."""
    global _SEC_TICKERS_CACHE
    if _SEC_TICKERS_CACHE is not None:
        return _SEC_TICKERS_CACHE
    try:
        import iron_mind_sec as _SEC
        tmap = _SEC._sec_load_ticker_map()
        if isinstance(tmap, dict):
            _SEC_TICKERS_CACHE = {k.upper() for k in tmap.keys() if k}
        else:
            _SEC_TICKERS_CACHE = set()
    except Exception:
        _SEC_TICKERS_CACHE = set()
    return _SEC_TICKERS_CACHE


# ─── English-word blocklist ─────────────────────────────────────────────────
#
# Words that look like tickers (2-5 uppercase letters) but are English.
# This is the additive blocklist; it complements the universe whitelist.
# A candidate fails validation if EITHER it's in this set OR not in the
# universe whitelist.
#
# Sourced from observed misroute patterns. Extend as new ones surface
# in the data/cowork_diagnostics/ticker_misroutes_prevented/ logs.

COMMON_ENGLISH_WORDS_IN_TICKER_SHAPE = frozenset({
    # The 2026-05-26 7:48 AM root cause
    "USING",
    # Words seen in audit / dossier / philosophical contexts
    "AUDIT", "PROOF", "TRUST", "MOATS", "TRADE", "TRADES",
    "ALPHA", "STAKE", "MERGE", "ASSET", "INDEX", "BLOCK",
    "BUILD", "BUY", "SELL", "HOLD", "FREE", "OPEN", "CLOSE",
    "POWER", "VALUE", "GROWTH", "YIELD", "MARGIN", "QUICK",
    "SLOW", "WORTH", "FOCUS", "SCALE", "PRINT", "STORE",
    "ROUND", "FIRST", "FINAL", "LARGE", "SMALL", "WIDE",
    "FIRM", "PROPS", "HEDGE", "RANGE", "RISK", "PEAK",
    "FLOAT", "PLAYS", "GAMES", "MAKE", "TAKE",
    "GIVE", "SEEK", "LOOK", "BURST", "CRASH",
    # Verbs and conjunctions commonly captured by [A-Z]{2,5} with IGNORECASE
    "EVAL", "EVALS", "TEST", "TESTS", "RUNS", "WORK",
    "WORKS", "WORKED", "FAILS",
    "DEFEND", "REVISE", "ARGUE",
    "ABOUT", "AFTER", "BEFORE", "INTO", "FROM", "WITH",
    "WHAT", "WHEN", "WHERE", "WHICH", "WHILE", "WHILE", "WHY",
    "AGAIN", "ALSO", "EVEN", "JUST", "ONLY",
    "LESS", "MORE", "MOST", "SOME", "MANY",
    "OVER", "UNDER", "ABOVE", "BELOW",
    "LIKE", "WANT", "NEED", "KNOW", "FEEL", "TELL",
    "READ", "WRITE", "ASK", "SAY", "SHOW",
    "LENS", "POINT", "ROUTE", "PATH", "PLAN",
    "VIEW", "VIEWS", "IDEA", "IDEAS",
    "NEXT", "LAST", "REAL", "TRUE",
    "BEST", "WORST", "TOP", "BOT",
    "EVERY", "ALWAYS", "NEVER", "OFTEN",
    "HUMAN", "ALONE", "TOGETHER",
    "QUERY", "QUOTE", "QUOTES",
    "INPUT", "REPLY", "REPLIES",
    "FLAG", "FLAGS", "RULE", "RULES",
    "DRAFT", "FINAL", "MAYBE",
})


# ─── Layer compose: is_known_ticker + is_likely_ticker_not_english ──────────

def is_known_ticker(candidate: str) -> bool:
    """True if `candidate` is found in any of the ticker universes:
    portfolio holdings, thesis ledger, curated watchlist, index ETFs,
    or the SEC ticker map. False otherwise.

    SEC map check is last because it's the broadest and may match
    obscure symbols whose disambiguation from English words is weaker
    than the portfolio/watchlist tiers."""
    if not candidate:
        return False
    c = candidate.upper().strip().lstrip("$")
    if len(c) < 1 or len(c) > 5:
        return False
    # Layer 1: portfolio (highest priority -- always a real ticker)
    if c in _load_portfolio_tickers():
        return True
    # Layer 1b: thesis-ledger entries (operator-curated)
    if c in _load_thesis_tickers():
        return True
    # Layer 2: curated watchlist + index ETFs
    if c in WATCHLIST_TICKERS or c in INDEX_ETFS:
        return True
    # Layer 3: SEC ticker map (broadest)
    if c in _load_sec_tickers():
        return True
    return False


def is_likely_ticker_not_english(candidate: str) -> bool:
    """Sharper check: candidate is in the known ticker universe AND
    not in the English-word blocklist. Returns False on either failure.
    """
    if not candidate:
        return False
    c = candidate.upper().strip().lstrip("$")
    if c in COMMON_ENGLISH_WORDS_IN_TICKER_SHAPE:
        return False
    return is_known_ticker(c)


# ─── Debate-mode signals (Stage 2) ──────────────────────────────────────────

_DEBATE_MODE_SIGNALS: tuple[re.Pattern, ...] = tuple(
    re.compile(p, re.IGNORECASE) for p in (
        r"\bdefend\b",
        r"\brevise\b",
        r"\bcritique\b",
        r"\bargue\b",
        r"\bphilosophical\b",
        r"\bthe\s+role\s+of\b",
        r"\bwhat\s+about\b",
        r"\bwhy\s+is\b",
        r"\byour\s+position\b",
        r"\byour\s+reasoning\b",
        r"\bdebate\b",
        r"\bspine\b",
        r"\bnarrative\b",
        r"\bframework\b",
        r"\bthesis\b",
        r"\bi\s+didn'?t\s+ask\b",
        r"\bno\s+quantitative\b",
        r"\bdo\s+not\b.*\b(?:scan|run|fetch|query)\b",
        r"\bdifferent\s+lens\b",
        r"\bphilosophy\b",
        r"\bopinion\b",
        r"\bdiscuss\b",
    )
)


def is_debate_mode(message: str) -> bool:
    """True when the message has 2+ debate-mode signals (defend,
    revise, critique, philosophical, "your reasoning", "different
    lens", etc). Two signals = clearly conversation, not a tool query.
    """
    if not message:
        return False
    msg = message.lower()
    hits = sum(1 for p in _DEBATE_MODE_SIGNALS if p.search(msg))
    return hits >= 2


# ─── Anti-routing signals (explicit user override) ──────────────────────────

_ANTI_ROUTING_SIGNALS: tuple[re.Pattern, ...] = tuple(
    re.compile(p, re.IGNORECASE) for p in (
        r"don'?t\s+(?:run|fetch|scan|use|query|call)\b",
        r"no\s+(?:quantitative|tool|scan|fetch|dossier|audit)\b",
        r"just\s+(?:your\s+reasoning|your\s+argument|your\s+position|"
        r"your\s+take)",
        r"philosophical\s+(?:question|debate|response)",
        r"\bno\s+/\w+\b",   # "No /dossier", "No /proof"
    )
)


def message_explicitly_blocks_routing(message: str) -> bool:
    """True when the message contains an explicit anti-routing signal
    ("don't run", "no quantitative", "just your reasoning", etc).
    Even one signal is enough -- this is an operator override."""
    if not message:
        return False
    msg = message.lower()
    return any(p.search(msg) for p in _ANTI_ROUTING_SIGNALS)


# ─── Diagnostic logging ─────────────────────────────────────────────────────

def log_misroute_prevented(message: str, rejected_candidate: str,
                            decision: str = "filtered") -> str:
    """Append a misroute-prevention event to
    data/cowork_diagnostics/ticker_misroutes_prevented/. Builds a
    corpus of English words that survived the regex but were caught
    by the validators -- extend COMMON_ENGLISH_WORDS_IN_TICKER_SHAPE
    over time from this log. Best-effort; returns path or empty string.
    """
    try:
        os.makedirs(_MISROUTE_LOG_DIR, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        fname = f"misroute_{ts}_{int(time.time() * 1000) % 1_000_000}.json"
        path = os.path.join(_MISROUTE_LOG_DIR, fname)
        payload = {
            "timestamp_unix": time.time(),
            "message": (message or "")[:500],
            "rejected_candidate": rejected_candidate,
            "decision": decision,
        }
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        return path
    except Exception:
        return ""


# ─── Test helpers ───────────────────────────────────────────────────────────

