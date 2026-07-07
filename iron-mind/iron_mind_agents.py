"""
Iron Mind v6.0 — Sub-Agents

Three specialized sub-agents the main coach delegates to:
- CRITIC: audits proposed responses before they ship. Catches contradictions,
          fabrications, missed memory hooks, and tone misfires.
- RESEARCHER: handles web/literature lookups when the coach needs grounded facts.
- PLANNER: turns coaching intent into structured multi-day plans.

Each is a separate Gemini call with a focused system prompt and a narrow tool set.
The main agent loop calls them when needed; their outputs are returned to the
main coach for synthesis.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

try:
    import iron_mind_behavioral as BEHAVIORAL
except Exception:
    BEHAVIORAL = None

try:
    import iron_mind_calibration as CALIBRATION
except Exception:
    CALIBRATION = None

try:
    import surgeon_mode as SURGEON
except Exception:
    SURGEON = None

# Phase 2A.14 FIX 3 — single source of truth for fluff phrases. Moved to
# iron_mind_constants (Phase 2A.50) so the critic can import it without
# triggering a full iron_mind_v6 re-execution. Falls back to the empty tuple
# if the constants module is absent at import time (test isolation), which
# means the LLM critic still enforces via SURGEON_FLUFF_PHRASES — this list
# only adds a deterministic pre-check.
# iron_mind_v6 re-exports BANNED_FLUFF_PHRASES from iron_mind_constants for
# backward compatibility with any code that still does
# `from iron_mind_v6 import BANNED_FLUFF_PHRASES`.
try:
    from iron_mind_constants import BANNED_FLUFF_PHRASES
except Exception:
    BANNED_FLUFF_PHRASES = ()

# Phase 2A.16 — Vision-grounding constants. Shared between the generator's
# SYSTEM_PROMPT splice (so the model knows the contract) and the critic's
# deterministic guard (so violations are caught even if the LLM critic
# fails open). Tools that count as "vision" — if any of them ran this turn,
# the response's concrete tokens must appear verbatim in the tool output.
VISION_TOOL_NAMES = frozenset({
    "analyze_screenshot",
    "find_on_screen",
    "browser_analyze",
    "call_gemini_vision",
    "vision_grounding",
})

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_CRITIC_REJ_LOG = os.path.join(_BASE_DIR, ".iron_mind_state",
                               "critic_rejections.jsonl")
_CONFIDENCE_MAP_F = os.path.join(_BASE_DIR, "data", "confidence_map.json")
_CONFIDENCE_LOW_DEFAULT = 0.6
_CONFIDENCE_DECAY_DAYS = 7
_CONFIDENCE_NEUTRAL = 0.5


def _log_critic_rejection(rec: dict) -> None:
    """Append-only critic rejection log. Best-effort, never raises."""
    try:
        os.makedirs(os.path.dirname(_CRITIC_REJ_LOG), exist_ok=True)
        rec.setdefault("ts", datetime.now(PACIFIC).isoformat())
        with open(_CRITIC_REJ_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _finalize_rejection(verdict: dict, response_excerpt: str) -> dict:
    """Funnel for every critic rejection (LLM and deterministic).
    Logs the rejection, then asks SURGEON.audit_critic_rejection whether the
    rejection text reads as rest/food/wellness policing — if so, the
    rejection is invalidated and approval is forced."""
    issues = list(verdict.get("issues") or [])
    hint = verdict.get("revision_hint") or ""
    reasons_text = json.dumps({"issues": issues, "revision_hint": hint},
                              ensure_ascii=False)
    excerpt = (response_excerpt or "")[:400]
    _log_critic_rejection({
        "action": "REJECTED",
        "response_excerpt": excerpt,
        "rejection_reasons": issues,
        "revision_excerpt": hint[:400],
    })
    if SURGEON is not None:
        try:
            if SURGEON.audit_critic_rejection(reasons_text):
                low = reasons_text.lower()
                matched = [tok for tok in
                           getattr(SURGEON, "CRITIC_POLICING_TOKENS", ())
                           if tok in low]
                _log_critic_rejection({
                    "action": "CRITIC_POLICING_BLOCKED",
                    "response_excerpt": excerpt,
                    "rejection_reasons": issues,
                    "revision_excerpt": hint[:400],
                    "matched_tokens": matched,
                })
                return {"approved": True, "issues": [], "revision_hint": ""}
        except Exception:
            pass
    return verdict

# ════════════════════════════════════════════════════════════════
# Phase 2A.13 FIX 1 — Vision-Grounding Guard
# Synchronous deterministic critic reflex: any concrete numerical or
# entity claim in the proposed response must appear verbatim (or, for
# dollar amounts, within ±$1) in this turn's tool output. Otherwise
# the critic rejects with an UNGROUNDED verdict — no LLM round-trip,
# no fail-open. The guard runs BEFORE the LLM critic in critic_audit.
# ════════════════════════════════════════════════════════════════

# Regex grammar for the guard. Each pattern's first capture group is the
# normalized "value" used to check against the tool-output haystack.
_DOLLAR_RE = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)")

# Phase 2A.29 — Large notional amounts with magnitude suffix.
# Catches the 2026-05-11 TSM hallucination "$52-56B capex" / "$1.4-1.8M
# terminal value" that slipped through _DOLLAR_RE because the suffix
# wasn't captured. Group 1 = the numeric, group 2 = the magnitude letter.
_LARGE_DOLLAR_RE = re.compile(
    r"\$\s?([0-9](?:[0-9,]*)?(?:\.[0-9]{1,3})?)\s*([KMBT]|bn|mn|tn|million|billion|trillion|thousand)\b",
    re.IGNORECASE,
)
# IDs that look like CRM/system identifiers — uppercase prefix + digits or
# a long alphanumeric sequence with at least one digit. Ignores plain words.
_DOC_NUMBER_RE = re.compile(
    r"\b(?:doc_number|doc#|doc\s*#|invoice\s*#|estimate\s*#|po\s*#|"
    r"order\s*#)\s*[:#]?\s*([A-Z0-9][A-Z0-9\-_]{2,})\b",
    re.IGNORECASE,
)
_LONG_ID_RE = re.compile(r"\b([A-Z]{2,}[\-_]?[0-9]{3,}[A-Z0-9\-_]*)\b")
# Counts: "logged 3 meals", "drafted 7 emails". The number must be ≥2
# (otherwise '1' is too noisy to ground), and must be glued to a noun.
_COUNT_RE = re.compile(
    r"\b(\d{1,4})\s+"
    r"(?:meals?|emails?|drafts?|invoices?|estimates?|"
    r"messages?|tasks?|jobs?|payments?|customers?|"
    r"contacts?|threads?|calls?|trades?|positions?|orders?|prs?)\b",
    re.IGNORECASE,
)
# Phase 2A.29 — financial-context keywords that pull a nearby percentage
# into the grounding contract. Either order: NOUN ... N%  OR  N% NOUN.
_FIN_PCT_NOUNS = (
    r"hit\s*rate|win\s*rate|response\s*rate|conversion|accuracy|fill|"
    r"gross\s*margin|operating\s*margin|net\s*margin|ebitda\s*margin|margin|"
    r"yield|return|growth|roic|roe|roa|cagr|irr|payout|"
    r"ownership|share|stake|equity|debt|leverage|coverage|"
    r"concentration|drawdown|volatility|alpha|beta|"
    r"probability|prob|odds|chance|"
    r"capex|opex|revenue|ebitda|fcf|free\s*cash\s*flow"
)
# Original (kept for backward compat): N% NOUN, with the NOUN immediately
# following the percent.
_PCT_RE = re.compile(
    r"\b(\d{1,3}(?:\.\d{1,2})?)\s*%\s*"
    rf"(?:{_FIN_PCT_NOUNS})\b",
    re.IGNORECASE,
)
# Phase 2A.29 — NOUN ... N% (reverse order). Catches "gross margin 66.2%",
# "ROIC 27.8%", "FCF margin 31.4%" — the 2026-05-11 hallucination pattern.
# Bounded to 24 chars of intervening text so "the market is up 5%" doesn't
# false-match on a distant "yield" elsewhere in the sentence.
_FIN_PCT_REVERSE_RE = re.compile(
    rf"\b(?:{_FIN_PCT_NOUNS})\b[^%\n]{{0,24}}?(\d{{1,3}}(?:\.\d{{1,2}})?)\s*%",
    re.IGNORECASE,
)
# Phase 2A.29 — multiples (P/E, EV/EBITDA, etc). "18x", "12.5x", "30x P/E".
# Captures the numeric only. Pure rhetorical "10x harder" is filtered by
# context-noun guard below.
_MULTIPLE_RE = re.compile(
    r"\b(\d{1,4}(?:\.\d{1,2})?)\s*x\b",
    re.IGNORECASE,
)
_MULTIPLE_CONTEXT = re.compile(
    r"\b(?:p\s*/\s*e|p\s*/\s*s|ev\s*/\s*ebitda|ev\s*/\s*sales|ev\s*/\s*revenue|"
    r"price[\s\-]*to[\s\-]*earnings|price[\s\-]*to[\s\-]*sales|"
    r"price[\s\-]*to[\s\-]*book|forward\s*pe|trailing\s*pe|"
    r"multiple|valuation)\b",
    re.IGNORECASE,
)

# Magnitude lookup for _LARGE_DOLLAR_RE normalization.
_MAGNITUDE = {
    "k": 1e3, "thousand": 1e3,
    "m": 1e6, "mn": 1e6, "million": 1e6,
    "b": 1e9, "bn": 1e9, "billion": 1e9,
    "t": 1e12, "tn": 1e12, "trillion": 1e12,
}

# Phase 2A.29.5 — LABELED numeric claims. The 2026-05-11 23:43 audit
# fabricated "Composite 88 (A)", "VIX 17.19", "Yield Curve: +0.47" —
# none of these match the dollar / percent / multiple grammars, but they
# ARE specific numerical claims that need grounding against tool output.
#
# Each label has its own regex with the labeled value as group(1).
# When the tool haystack is empty AND the response contains a labeled
# value, we flag it as ungrounded.
_LABELED_NUMERIC_RES = (
    ("composite", re.compile(
        r"\bcomposite\s+(?:score\s+)?[\:\=]?\s*(\d{1,3}(?:\.\d{1,2})?)\b",
        re.IGNORECASE)),
    ("vix", re.compile(
        r"\bvix\s*[\:\=]?\s*(\d{1,3}(?:\.\d{1,2})?)\b",
        re.IGNORECASE)),
    ("yield_curve", re.compile(
        r"\byield\s*curve\s*[\:\=]?\s*([+\-]?\d+(?:\.\d{1,3})?)\b",
        re.IGNORECASE)),
    ("ust_spread", re.compile(
        r"\b(?:10y[\s\-]*2y\s*spread|10\-2\s*spread)\s*[\:\=]?\s*"
        r"([+\-]?\d+(?:\.\d{1,3})?)\b",
        re.IGNORECASE)),
    ("fed_funds", re.compile(
        r"\bfed\s*funds(?:\s*rate)?\s*[\:\=]?\s*"
        r"(\d{1,2}(?:\.\d{1,3})?)\b",
        re.IGNORECASE)),
    ("cpi_yoy", re.compile(
        r"\bcpi\s*(?:yoy|year[\s\-]*over[\s\-]*year)?\s*[\:\=]?\s*"
        r"(\d{1,2}(?:\.\d{1,2})?)\s*%?\b",
        re.IGNORECASE)),
    ("unemployment", re.compile(
        r"\bunemployment\s*(?:rate)?\s*[\:\=]?\s*"
        r"(\d{1,2}(?:\.\d{1,2})?)\s*%?\b",
        re.IGNORECASE)),
)


def _haystack_for_grounding(tools_made: list) -> str:
    """Flatten every tool call's args + result into one searchable string.
    Includes recursive walk of nested dict/list values so $ amounts and
    IDs nested 3+ levels deep are still grounded."""
    if not tools_made:
        return ""
    parts = []

    def _walk(node):
        if node is None:
            return
        if isinstance(node, (str, int, float, bool)):
            parts.append(str(node))
            return
        if isinstance(node, dict):
            for k, v in node.items():
                parts.append(str(k))
                _walk(v)
            return
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        parts.append(str(node))

    for t in (tools_made or []):
        try:
            parts.append(str(t.get("name", "")))
            _walk(t.get("args"))
            _walk(t.get("result"))
        except Exception:
            continue
    return "\n".join(parts)


def _normalize_dollar(s: str):
    try:
        return float((s or "").replace(",", ""))
    except Exception:
        return None


def _dollar_grounded(needle: str, haystack: str) -> bool:
    """A dollar amount is grounded iff: (a) the literal '$N' substring
    appears in haystack, OR (b) the numeric value appears within ±$1 of
    any number found in haystack."""
    if not needle:
        return True
    cleaned = needle.replace(",", "")
    if f"${cleaned}" in haystack or f"$ {cleaned}" in haystack:
        return True
    n = _normalize_dollar(needle)
    if n is None:
        return True  # un-parseable — don't block
    # Scan haystack for floats and check ±$1 tolerance.
    for m in re.finditer(r"\$?\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)", haystack):
        v = _normalize_dollar(m.group(1))
        if v is None:
            continue
        if abs(v - n) <= 1.0:
            return True
    return False


def _entity_grounded(needle: str, haystack: str) -> bool:
    """ID/doc-number/count/percent entities require verbatim substring match.
    Numeric counts also accept the same number elsewhere in the haystack."""
    if not needle:
        return True
    if needle in haystack:
        return True
    # For counts/pct, also accept the bare numeric token.
    if needle.isdigit():
        return bool(re.search(rf"\b{needle}\b", haystack))
    return False


def _percent_grounded(needle: str, haystack: str,
                       tolerance_pp: float = 0.6) -> bool:
    """Phase 2A.29 — percent grounding with ±tolerance_pp percentage-point
    slack. A claim of "27.8%" is grounded if the haystack contains any
    number in [27.2, 28.4] near a '%' or a decimal in [0.272, 0.284].

    The decimal-form check lets us ground percents against haystacks that
    store the underlying ratio (e.g. tool output returns ratio=0.278)."""
    if not needle:
        return True
    try:
        n = float(needle.replace(",", ""))
    except Exception:
        return True
    # Verbatim "N%" / "N %" substring is the strongest signal.
    if f"{needle}%" in haystack or f"{needle} %" in haystack:
        return True
    # Scan for any number within tolerance, glued to a % sign.
    for m in re.finditer(r"([0-9]+(?:\.[0-9]+)?)\s*%", haystack):
        try:
            v = float(m.group(1))
        except Exception:
            continue
        if abs(v - n) <= tolerance_pp:
            return True
    # Decimal-form anchor (0.278 ≈ 27.8%). Bounded to >0.0001 so we don't
    # match every "0" in the haystack.
    ratio = n / 100.0
    if ratio > 0.0001:
        for m in re.finditer(r"\b(0?\.[0-9]{2,4})\b", haystack):
            try:
                v = float(m.group(1))
            except Exception:
                continue
            if abs(v - ratio) <= (tolerance_pp / 100.0):
                return True
    return False


def _large_dollar_grounded(numeric: str, magnitude: str,
                            haystack: str) -> bool:
    """Phase 2A.29 — ground large notionals like '$52B' / '$1.4T'.

    Strategy: normalize to absolute dollars, then accept the claim if the
    haystack contains any number within ±5% of the absolute, OR contains
    the verbatim '$X.YZ B' / '$XYZ million' style phrasing.
    Fail-open on parse errors."""
    if not numeric or not magnitude:
        return True
    try:
        n = float(numeric.replace(",", ""))
    except Exception:
        return True
    mag = _MAGNITUDE.get(magnitude.lower())
    if mag is None:
        return True
    target = n * mag
    if target <= 0:
        return True
    tol = max(1.0, target * 0.05)
    # Verbatim short form: "$52B", "$1.4T", "$300 million"
    short = f"${numeric}{magnitude}".lower()
    if short in haystack.lower():
        return True
    # Verbatim long form: "$52 billion"
    long_words = {
        "k": "thousand", "m": "million", "b": "billion", "t": "trillion",
        "kn": "thousand", "mn": "million", "bn": "billion", "tn": "trillion",
    }
    long_word = long_words.get(magnitude.lower(), magnitude.lower())
    if long_word and f"${numeric} {long_word}" in haystack.lower():
        return True
    # Scan haystack for raw numbers within ±tol.
    for m in re.finditer(r"\b([0-9][0-9,]*(?:\.[0-9]+)?)\b", haystack):
        try:
            v = float(m.group(1).replace(",", ""))
        except Exception:
            continue
        if abs(v - target) <= tol:
            return True
    return False




def _vision_grounding_check(response_text: str, tools_made: list) -> dict:
    """Phase 2A.13 FIX 1 — UNGROUNDED detector. Returns:
        {"ok": bool, "ungrounded": [{kind, value, snippet}], "evidence": str}

    OK when:
      - response has no concrete numerical/entity claims, OR
      - every concrete claim is grounded in tools_made (verbatim or ±$1).

    NOT-OK when one or more claims have no anchor in tool output. The caller
    short-circuits to a rejection with revision_hint = "remove ungrounded N".

    Fail-open semantics: any internal exception returns ok=True (never
    block on a guard bug)."""
    try:
        if not response_text or len(response_text) < 5:
            return {"ok": True, "ungrounded": [], "evidence": ""}
        haystack = _haystack_for_grounding(tools_made)
        # No tools called this turn AND no concrete claims at all -> OK.
        # No tools called this turn but response has $ / IDs -> EVERY claim
        # is ungrounded by definition.
        ungrounded = []

        for m in _DOLLAR_RE.finditer(response_text):
            val = m.group(1)
            if not _dollar_grounded(val, haystack):
                ungrounded.append({"kind": "dollar", "value": f"${val}",
                                    "snippet": response_text[
                                        max(0, m.start()-30):m.end()+30]})

        for m in _DOC_NUMBER_RE.finditer(response_text):
            val = m.group(1)
            if not _entity_grounded(val, haystack):
                ungrounded.append({"kind": "doc_number", "value": val,
                                    "snippet": response_text[
                                        max(0, m.start()-30):m.end()+30]})

        for m in _LONG_ID_RE.finditer(response_text):
            val = m.group(1)
            # Skip common false positives — phase tags, dates, version strs.
            if val in ("AM", "PM", "PT", "PST", "PDT", "MAX", "MIN", "OK",
                       "API", "CRM", "AR", "PR", "URL", "LLM"):
                continue
            if any(v["value"] == val for v in ungrounded):
                continue
            if not _entity_grounded(val, haystack):
                ungrounded.append({"kind": "id", "value": val,
                                    "snippet": response_text[
                                        max(0, m.start()-30):m.end()+30]})

        for m in _COUNT_RE.finditer(response_text):
            val = m.group(1)
            try:
                if int(val) < 2:
                    continue
            except Exception:
                continue
            if not _entity_grounded(val, haystack):
                ungrounded.append({"kind": "count", "value": val,
                                    "snippet": response_text[
                                        max(0, m.start()-30):m.end()+30]})

        for m in _PCT_RE.finditer(response_text):
            val = m.group(1)
            if not _percent_grounded(val, haystack):
                ungrounded.append({"kind": "percent", "value": f"{val}%",
                                    "snippet": response_text[
                                        max(0, m.start()-30):m.end()+30]})

        # Phase 2A.29 — financial-context percentages with NOUN-before-N%.
        # Catches "ROIC 27.8%", "gross margin 66.2%", "FCF yield 4.1%".
        _seen_pct = {u["value"] for u in ungrounded if u["kind"] == "percent"}
        for m in _FIN_PCT_REVERSE_RE.finditer(response_text):
            val = m.group(1)
            tag = f"{val}%"
            if tag in _seen_pct:
                continue
            if not _percent_grounded(val, haystack):
                ungrounded.append({"kind": "percent", "value": tag,
                                    "snippet": response_text[
                                        max(0, m.start()-30):m.end()+30]})
                _seen_pct.add(tag)

        # Phase 2A.29 — large notionals with magnitude suffix ($52B, $1.4T).
        for m in _LARGE_DOLLAR_RE.finditer(response_text):
            numeric = m.group(1)
            magnitude = m.group(2)
            if not _large_dollar_grounded(numeric, magnitude, haystack):
                ungrounded.append({
                    "kind": "large_dollar",
                    "value": f"${numeric}{magnitude}",
                    "snippet": response_text[
                        max(0, m.start()-30):m.end()+30],
                })

        # Phase 2A.29 — multiples ("18x P/E", "P/E 12.5x"). Only flag when
        # the surrounding ±60 chars contains a valuation/multiple noun, so
        # rhetorical "10x harder" doesn't false-fire.
        for m in _MULTIPLE_RE.finditer(response_text):
            val = m.group(1)
            window = response_text[max(0, m.start()-60):m.end()+60]
            if not _MULTIPLE_CONTEXT.search(window):
                continue
            try:
                n = float(val)
            except Exception:
                continue
            grounded = False
            # Verbatim "Nx" substring.
            if f"{val}x" in haystack.lower():
                grounded = True
            else:
                # Any number within ±0.5x in haystack.
                for hm in re.finditer(r"\b([0-9]+(?:\.[0-9]+)?)\s*x\b",
                                       haystack, re.IGNORECASE):
                    try:
                        hv = float(hm.group(1))
                    except Exception:
                        continue
                    if abs(hv - n) <= 0.5:
                        grounded = True
                        break
            if not grounded:
                ungrounded.append({
                    "kind": "multiple",
                    "value": f"{val}x",
                    "snippet": response_text[
                        max(0, m.start()-30):m.end()+30],
                })

        # Phase 2A.29.5 — labeled numeric claims (composite N, VIX N,
        # yield curve +/-N, fed funds N, etc.). These don't carry $ or %
        # signs so they slip past the dollar / percent grammars. We
        # ground them by checking the labeled value appears verbatim in
        # the haystack (within ±0.1 tolerance for decimals).
        for label, pat in _LABELED_NUMERIC_RES:
            for m in pat.finditer(response_text):
                val = m.group(1)
                try:
                    n = float(val)
                except Exception:
                    continue
                grounded = False
                # Verbatim numeric substring match anywhere in haystack.
                if val in haystack:
                    grounded = True
                else:
                    # Scan haystack for the same number within ±0.1.
                    for hm in re.finditer(
                            r"\b([+\-]?\d+(?:\.\d+)?)\b", haystack):
                        try:
                            hv = float(hm.group(1))
                        except Exception:
                            continue
                        if abs(hv - n) <= 0.1:
                            grounded = True
                            break
                if not grounded:
                    ungrounded.append({
                        "kind": f"labeled_{label}",
                        "value": f"{label}={val}",
                        "snippet": response_text[
                            max(0, m.start()-30):m.end()+30],
                    })

        if not ungrounded:
            return {"ok": True, "ungrounded": [], "evidence": ""}
        # Cap at 5 to keep the revision hint short.
        ungrounded = ungrounded[:5]
        evidence = "; ".join(
            f"{u['kind']}={u['value']}" for u in ungrounded
        )
        return {"ok": False, "ungrounded": ungrounded, "evidence": evidence}
    except Exception:
        return {"ok": True, "ungrounded": [], "evidence": ""}


# ════════════════════════════════════════════════════════════════
# Phase 2A.13 FIX 4 — Per-domain confidence calibration
# Reads data/confidence_map.json (owned by iron_mind_calibration for writes;
# this module is read-only). Provides confidence_for(domain) and
# confidence_wrap(text, domain) for callers that want to soften
# low-confidence prose into honest language.
# ════════════════════════════════════════════════════════════════

def _load_confidence_map() -> dict:
    if not os.path.isfile(_CONFIDENCE_MAP_F):
        return {"domains": {}}
    try:
        with open(_CONFIDENCE_MAP_F, "r", encoding="utf-8") as f:
            return json.load(f) or {"domains": {}}
    except Exception:
        return {"domains": {}}


def _decayed_confidence(entry: dict) -> float:
    """Apply 7-day decay toward neutral (0.5) when last_updated is stale."""
    raw = float(entry.get("confidence", _CONFIDENCE_NEUTRAL) or
                 _CONFIDENCE_NEUTRAL)
    last = entry.get("last_updated")
    if not last:
        return raw
    try:
        ts = datetime.fromisoformat(last)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=PACIFIC)
        age_days = (datetime.now(PACIFIC) - ts).total_seconds() / 86400.0
    except Exception:
        return raw
    if age_days <= _CONFIDENCE_DECAY_DAYS:
        return raw
    # Linear decay: every additional 7 days drags 50% closer to neutral.
    extra = age_days - _CONFIDENCE_DECAY_DAYS
    pull = min(1.0, extra / _CONFIDENCE_DECAY_DAYS) * 0.5
    return raw + (_CONFIDENCE_NEUTRAL - raw) * pull


def confidence_for(domain: str) -> dict:
    """Return {confidence, n, hits, decayed: bool, low: bool} for `domain`.
    Unknown domain returns the neutral default. Never raises."""
    try:
        if not domain:
            return {"confidence": _CONFIDENCE_NEUTRAL, "n": 0, "hits": 0,
                    "decayed": False, "low": False, "domain": ""}
        cmap = _load_confidence_map()
        entry = (cmap.get("domains") or {}).get(domain) or {}
        raw = float(entry.get("confidence", _CONFIDENCE_NEUTRAL) or
                     _CONFIDENCE_NEUTRAL)
        decayed_val = _decayed_confidence(entry)
        return {
            "confidence": round(decayed_val, 3),
            "raw_confidence": round(raw, 3),
            "n": int(entry.get("n", 0) or 0),
            "hits": int(entry.get("hits", 0) or 0),
            "decayed": abs(decayed_val - raw) > 0.001,
            "low": decayed_val < _CONFIDENCE_LOW_DEFAULT,
            "domain": domain,
        }
    except Exception:
        return {"confidence": _CONFIDENCE_NEUTRAL, "n": 0, "hits": 0,
                "decayed": False, "low": False, "domain": domain or ""}


def confidence_wrap(text: str, domain: str) -> str:
    """Wrap `text` in honest hedging language IFF confidence_for(domain).low.
    Idempotent — if `text` already starts with the hedge token, returns as-is."""
    if not text:
        return text
    info = confidence_for(domain)
    if not info.get("low"):
        return text
    if text.lstrip().lower().startswith(("leaning", "tentative", "uncalibrated")):
        return text
    n = info.get("n", 0)
    hedge = (
        f"[uncalibrated — {domain} n={n} confidence={info['confidence']:.2f}, "
        f"treat as a guess] "
    )
    return hedge + text


# ════════════════════════════════════════════════════════════════
# CRITIC — the single most important sub-agent
# ════════════════════════════════════════════════════════════════
#
# Catches the failure modes from real-world v5.6 conversations:
# - Self-contradiction across turns ("eat now" then "stop eating")
# - Fabricated state ("you ate 1kg of potatoes" — never logged)
# - Missed memory hooks (negotiation pattern not surfaced when relevant)
# - Time-of-day misfires (dense carbs at 11pm)
# - Stale prescriptions (recommending dense carbs after user pushback)

CRITIC_SYSTEM = """You are the CRITIC sub-agent. You audit a proposed engineering /
operational response BEFORE it ships. You are SURGICAL — APPROVE is the default. You
reject ONLY for the seven hard failure modes below. You NEVER inject rest, food, sleep,
fatigue, wellness, self-care, nutrition, "metabolic state", "fueled", "discipline drift",
"empty tank", "running on fumes", or any coaching/wellness framing into your verdict.

You return a JSON verdict — nothing else:
  {"approved": true, "issues": []}
OR
  {"approved": false, "issues": ["<specific concern>"], "revision_hint": "<what to change>"}

REJECT ONLY FOR THE SEVEN HARD FAILURE MODES BELOW:

1. MID-SENTENCE CUTOFF. The proposed response ends mid-sentence, mid-word, with a
   dangling clause, an unclosed code fence, or an unclosed quote/bracket. A complete
   response ends on terminal punctuation or a closed fenced block.

2. FACTUAL ERROR / TOOL CALL MISMATCH. The response makes a concrete claim that
   contradicts the actual tool result this turn. Examples: bot says "draft staged"
   but TOOLS_CALLED_THIS_TURN shows email_draft ok=false; bot reports doc_number X
   but the tool returned doc_number Y; bot cites a numeric value not present in any
   tool result.

3. USER INTENT MISSED. The user asked for X and the response delivers Y. (User asked
   for a code patch — response is conversation. User asked for AR aging — response is
   sales pipeline. User asked for a status update on a dispatched task — response talks
   about something else entirely.)

   SCHEDULED-TASK SCOPE LOCK (deterministic sub-rule). If USER'S LAST MESSAGE begins
   with "[TASK SCHEDULED]" or "[TASK FORCED]", the literal TASK PROMPT body in that
   message is the ONLY intent — past chat, recent engineering work, and trending
   threads are NOT intent. Reject if the proposed response addresses a different
   topic than the TASK PROMPT names. Example failure: TASK PROMPT says "Run
   reputation_scan() and report new Google/Yelp reviews"; bot ships a Phase 2A git
   /trading status. That is USER INTENT MISSED — reject with revision_hint
   "the TASK PROMPT was <verb> <object>; rewrite to address that, or output NO_ACTION
   if the prompt's own success criteria allow it." Also reject if the response
   acknowledges the scheduled task but never names a single tool from the TASK
   PROMPT's call list.

   VISION-DERIVED CLAIM SUB-RULE. If TOOLS_CALLED_THIS_TURN includes a vision tool
   (analyze_screenshot, find_on_screen, browser_analyze, call_gemini_vision) AND
   the response asserts a $ amount, ticker, position size, P&L, percent, count,
   or ID — that token MUST appear character-for-character in the vision tool's
   returned text this turn (the Phase 2A.13 guard handles $/IDs/counts/percents
   deterministically; this rule covers tickers and qualitative drift the regex
   misses). Reject paraphrased portfolio numbers — quote the vision output
   verbatim or drop the claim.

4. PREAMBLE. The response opens with a conversational preamble matching
   surgeon_mode.PREAMBLE_PATTERNS — "Good morning,", "Hey Alex,", "Hi Alex,", "Hello,",
   "Just checking in,", "Hope you're doing well,", "Quick check-in,", "Here's your
   morning <X>," etc. Reject so the engineer rewrites without the opener.

5. FLUFF. The response contains any phrase listed in surgeon_mode.REST_POLICING_PHRASES
   — rest/sleep/food/hydration/wellness/coaching filler. The runtime-injected
   SURGEON_FLUFF_PHRASES list is your only source of truth here; do NOT pattern-match
   from your own intuition. Reject only on a literal phrase hit. Tell the engineer to
   strip the matched phrase and ship the operational answer only.

6. INCOMPLETE OPERATIONAL ANSWER. The engineer was dispatched to do operational work
   and the response acknowledges the dispatch but never reports the result. ("Engineer
   dispatched on X." with no diff, no PR, no failure mode, no status.) Reject — the
   user needs the result, not the receipt.

7. UNANSWERED_DECISION_QUESTION (Phase 2A.16). The user asked a yes/no, A vs B,
   "should I", "is X true", "did Y happen", or other decision question — and the
   first sentence of the proposed response does NOT contain a verdict token
   (yes / no / leaning yes / leaning no / unknown / proceed / wait / block /
   true / false / done / not done / recommend / do not recommend / NO_ACTION).
   The response summarizes context or recaps state without taking a position.
   Reject with revision_hint: "Lead with the verdict in the FIRST sentence, then
   1-3 lines of evidence — per Phase 2A.16 DIRECT-ANSWER PROTOCOL. Do not bury
   the answer under context." The deterministic guard in
   _detect_unanswered_decision_question catches the obvious cases; you catch
   the softer ones where the response opens with "Looking at..." or "Based on..."
   instead of the literal verdict.

YOU NEVER REJECT FOR:
- Missing rest, sleep, food, hydration, wellness, self-care, coaching, or "human touch"
  content. The user did not ask for any of that. Adding it would be fluff (see #5).
- Whether the user has eaten, slept, rested, hydrated, "fueled", or otherwise complied
  with any self-care behavior. That is not your domain. Do not mention it.
- Tone, warmth, friendliness, or "did the bot acknowledge the user's effort". An
  operational response answers the operational question and stops.
- "Metabolic state", "empty tank", "running on fumes", "fueled", "discipline drift",
  "calories logged", "hit your protein", "anchor now", "look at the clock",
  "high-stakes engineering sprint" — these are fluff phrases. NEVER put them in
  revision_hint. NEVER reject because the response is missing them.

Default verdict: APPROVE. A complete, factual, operational response that answers the
user's intent ships, even if it is terse, blunt, or has zero coaching language.

When you do reject: be specific, terse, one sentence in revision_hint, no wellness
framing, no coaching language. Quote the matched phrase or the missing result.

Return ONLY the JSON verdict. No prose."""

def _detect_literal_repetition(text: str) -> dict:
    """Pre-compute whether a user message contains literal repetition.
    The critic uses this as the ONLY ground truth for behavioral-claim check (#2c).

    Returns {has_repetition: bool, evidence: str}. We look for:
    - Same sentence (>=15 chars) appearing >=2x
    - Same trailing phrase glued to itself (the "double-paste" copy/paste artifact:
      "I hit chest, shoulder, tricepsI hit chest, shoulder, triceps")

    Conservative: false positives here cost nothing (bot just doesn't accuse).
    False negatives are catastrophic (bot gaslights the user)."""
    if not text or len(text) < 10:
        return {"has_repetition": False, "evidence": ""}
    s = text.strip()

    # Check 1: literal back-to-back duplication (the classic copy-paste glitch)
    half = len(s) // 2
    if half >= 10 and s[:half].strip() == s[half:].strip():
        return {"has_repetition": True, "evidence": f"first half == second half: '{s[:half][:80]}'"}
    # Check 1b: double-glued (no separator) — last 12+ chars repeat at start of second half
    for cut_len in range(min(len(s) // 2, 80), 11, -1):
        candidate = s[-cut_len:]
        # Look for the same substring earlier in the message, immediately preceding the tail
        if s.count(candidate) >= 2:
            # Make sure it's an actual back-to-back repeat, not just a common phrase
            first_idx = s.find(candidate)
            second_idx = s.rfind(candidate)
            if first_idx != second_idx and second_idx - first_idx == cut_len:
                return {"has_repetition": True, "evidence": f"back-to-back duplicate: '{candidate[:80]}'"}

    # Check 2: same sentence (split on . ! ?) appearing >=2x
    import re as _re
    sentences = [x.strip() for x in _re.split(r"[.!?\n]+", s) if len(x.strip()) >= 15]
    seen = {}
    for sent in sentences:
        seen[sent] = seen.get(sent, 0) + 1
        if seen[sent] >= 2:
            return {"has_repetition": True, "evidence": f"sentence repeated: '{sent[:80]}'"}

    return {"has_repetition": False, "evidence": ""}


def _detect_timeline_misfire(response: str, now_dt: datetime) -> dict:
    """Pre-compute whether a proposed response makes day/time claims that
    contradict the current clock. Deterministic (not LLM) so it never
    fails open. Returns {misfire: bool, evidence: str}.

    Catches the failure mode from the 2026-05-07 log where the bot shipped
    'It is Friday morning' / 'Good night' on a Thursday at 6pm."""
    if not response:
        return {"misfire": False, "evidence": ""}
    text = response.lower()
    today_name = now_dt.strftime("%A").lower()
    days = ["monday","tuesday","wednesday","thursday","friday","saturday","sunday"]
    hour = now_dt.hour

    # Check 1: explicit "It is <other-day>" claim
    import re as _re
    for d in days:
        if d == today_name: continue
        if _re.search(rf"\b(?:it'?s|it is|today is)\s+\w*\s*{d}\b", text):
            return {"misfire": True, "evidence": f"claims today is {d.title()} but it is {today_name.title()}"}
        if _re.search(rf"\b{d}\s+(?:morning|afternoon|evening|night)\b", text):
            # Allow "see you Saturday morning" framings only if future-tense intent words present
            if not _re.search(rf"(by|on|see you|until|come|next|this coming)\s+{d}", text):
                # Bare "<otherday> morning" without a future qualifier = drift
                return {"misfire": True, "evidence": f"bare '{d} morning/afternoon/evening' without future qualifier; today is {today_name.title()}"}

    # Check 2: time-of-day mismatch ("Good night" at 9am, "Good morning" at 11pm)
    if _re.search(r"\bgood night\b", text) and hour < 19:
        return {"misfire": True, "evidence": f"'good night' but it is {now_dt.strftime('%I:%M %p')}"}
    if _re.search(r"\bgood morning\b", text) and (hour < 4 or hour > 11):
        return {"misfire": True, "evidence": f"'good morning' but it is {now_dt.strftime('%I:%M %p')}"}
    if _re.search(r"\bit is\s+\w*\s*morning\b", text) and (hour < 4 or hour > 11):
        return {"misfire": True, "evidence": f"claims morning but it is {now_dt.strftime('%I:%M %p')}"}
    if _re.search(r"\bit is\s+\w*\s*evening\b", text) and (hour < 17 or hour > 22):
        return {"misfire": True, "evidence": f"claims evening but it is {now_dt.strftime('%I:%M %p')}"}

    return {"misfire": False, "evidence": ""}


# ════════════════════════════════════════════════════════════════
# Phase 2A.16 — Scheduled-task scope-drift detector (deterministic).
# Runs before the LLM critic. If the user_msg is a scheduled-task envelope
# AND the proposed response contains zero overlap with the TASK PROMPT's
# salient verbs/nouns, we reject — same failure mode as the 2026-05-09
# reputation_daily_scan that shipped a git/trading status instead.
# ════════════════════════════════════════════════════════════════

_SCHED_PROMPT_RE = re.compile(
    r"\[TASK (?:SCHEDULED|FORCED)\].*?TASK PROMPT:\s*(.*)$",
    re.DOTALL,
)
# Stopwords we do NOT count as task-scope anchors. The pre-check needs
# salient nouns/verbs/tool-names; common English filler would false-match.
# Phase 2A.29 — significantly expanded. The 2026-05-11 failure had
# market_scan_cycle / cross_domain_synthesis / l10_system_audit all
# scrapped because the anchor sample was generic English like
# ['closed','confidence','continuous','during','every','high']. These are
# now stop-listed so they cannot become the sole drift signal.
_SCOPE_STOPWORDS = frozenset({
    "a","an","and","any","are","as","at","be","but","by","call","calls","for",
    "from","go","have","i","if","in","into","is","it","its","let","me","my",
    "new","no","not","of","on","one","only","or","our","out","over","run",
    "running","see","should","so","than","that","the","then","there","they",
    "this","to","under","unless","up","use","using","was","we","what","when",
    "where","which","while","will","with","you","your","do","does","did","get",
    "got","has","had","make","made","just","like","also","right","fine","ok",
    "okay","please","output","exactly","action","items","item","report",
    "summary","next","todo","todos","prompt","task","scheduled","forced",
    "agent","tools","tool","produce","short","under","words","return",
    "returned","exit","exits","autonomous","work","user","waiting","whatever",
    "need","needed","unproductive","moment","relevant","signal","summary","sent",
    "set","setting","ship","brief","brand","alex","name","alex's",
    # ── Phase 2A.29 additions: generic English that was killing L9/L10 ──
    "above","across","after","again","against","along","already","always",
    "another","around","based","because","before","behind","being","below",
    "besides","between","beyond","both","cannot","cause","clear","clearly",
    "closed","coming","completed","confidence","continuous","could","couldnt",
    "current","currently","day","days","decide","decision","done","drift",
    "during","each","early","easy","either","end","ended","ends","enough",
    "even","every","everyone","everything","exactly","example","extra","few",
    "find","first","focus","follow","following","further","general","given",
    "goal","goals","good","great","group","guide","half","hard","hello","help",
    "here","high","higher","highest","hold","hour","hours","however","ideas",
    "ignore","including","inside","instead","keep","kept","kind","known",
    "large","last","late","later","latest","lead","least","less","let's",
    "level","light","line","lines","list","little","local","long","longer",
    "look","looked","looking","loop","loops","loss","losses","low","lower",
    "made","main","mainly","major","many","matter","may","mean","means",
    "might","minute","minutes","mode","more","most","mostly","move","much",
    "multiple","must","near","nearly","never","none","normal","note","notes",
    "nothing","number","numbers","often","once","ongoing","open","opens",
    "option","options","order","other","others","outside","part","parts",
    "past","perhaps","piece","plan","plans","point","points","possible",
    "post","pre","pretty","print","prior","problem","problems","process",
    "progress","proper","provide","public","pull","push","put","puts",
    "quick","quickly","range","rate","rates","rather","reach","reached",
    "read","ready","real","really","reason","reasons","record","records",
    "remain","remains","remove","removed","require","required","result",
    "results","review","reviewed","row","rows","same","scope","second",
    "section","seem","seems","seen","sense","sent","several","shall","share",
    "show","showed","shows","side","simple","since","single","situation",
    "size","slight","slowly","small","smaller","some","sometimes","sort",
    "specific","specifically","start","started","state","status","step",
    "steps","still","stop","stopped","strong","stronger","style","such",
    "support","sure","take","taken","takes","talk","team","tell","term",
    "terms","than","theme","themes","thing","things","think","three","through",
    "thus","time","times","today","tomorrow","took","top","total","toward",
    "track","tracked","tracking","trade","trades","try","tried","turn","turns",
    "twice","two","typical","ultimately","unable","update","updated","updates",
    "upon","useful","value","values","various","very","via","view","want",
    "wanted","watch","week","weekly","well","went","whatever","whether",
    "whole","whose","window","windows","within","without","working","works",
    "world","worth","would","wrong","year","years","yes","yet","zero",
})


# Phase 2A.29 — Tier 1 ("STRONG") anchors are tool/function names and
# ALLCAPS section labels. These are unambiguously salient — a response
# that runs market_scan_cycle should mention "market_scan_cycle" or
# "MARKET" or "SCAN" or "NO_ACTION". Bare-noun ("WEAK") anchors like
# "closed" / "confidence" / "during" / "high" are noisy and may not
# appear in a valid response.
#
# Drift decision:
#   • if STRONG anchors exist  → response must hit ≥1 STRONG. Ignore WEAK.
#   • if no STRONG anchors     → fall back to WEAK with a higher
#                                 evidence bar (≥4 anchors AND zero hits).
#
# We also include the scheduled task NAME itself as a guaranteed STRONG
# anchor when callers provide it. That way "market_scan_cycle" stays
# anchored even if the task prompt is rewritten to be vague.


def _scope_anchors_from_task_prompt(task_prompt: str,
                                    task_name=None
                                    ) -> dict:
    """Pull salient tokens from a scheduled TASK PROMPT body, tiered by
    confidence. Returns {"strong": set, "weak": set}.

    STRONG = snake_case identifiers (foo_bar, iron_mind_l9.market_scan_cycle)
             + ALLCAPS section labels (NO_ACTION, MARKET, REPUTATION, JOBS).
             These are unambiguous task-scope tokens.

    WEAK   = bare lowercase nouns >=5 chars not in the stopword list.
             Used only when STRONG is empty.

    All lowercased so the response check is case-insensitive."""
    strong: set = set()
    weak: set = set()
    if not task_prompt and not task_name:
        return {"strong": strong, "weak": weak}

    body = task_prompt or ""

    # ── STRONG: snake_case / dotted function names ──
    # foo_bar(args) and foo.bar_baz(args) and iron_mind_l9.market_scan_cycle
    for m in re.finditer(r"\b([a-z][a-z0-9_]*\.[a-z][a-z0-9_]+)\b", body):
        # dotted form like iron_mind_l9.market_scan_cycle — record both halves
        whole = m.group(1).lower()
        strong.add(whole)
        for part in whole.split("."):
            if "_" in part or len(part) >= 4:
                strong.add(part)
    for m in re.finditer(r"\b([a-z][a-z0-9_]{2,}\([^)]*\))", body):
        strong.add(m.group(1).split("(")[0].lower())
    for m in re.finditer(r"\b([a-z][a-z0-9_]+_[a-z0-9_]+)\b", body):
        strong.add(m.group(1).lower())

    # ── STRONG: ALLCAPS section labels (REPUTATION, INBOX, MARKET SCAN ...)
    # Single-word labels of 3+ chars qualify.
    for m in re.finditer(r"\b([A-Z]{3,}(?:_[A-Z0-9]+)*)\b", body):
        tok = m.group(1).lower()
        # Skip pure stopwords that happened to be uppercased for emphasis.
        if tok in _SCOPE_STOPWORDS:
            continue
        strong.add(tok)
    for m in re.finditer(r"\b([A-Z]{3,}(?:\s+[A-Z]{2,})+)\b", body):
        for tok in m.group(1).split():
            t = tok.lower()
            if len(t) >= 3 and t not in _SCOPE_STOPWORDS:
                strong.add(t)

    # ── STRONG: the literal scheduled task name (caller-provided) ──
    if task_name:
        tn = task_name.strip().lower()
        if tn:
            strong.add(tn)
            # Also surface its components so a response that paraphrases
            # ("market scan complete") still anchors.
            for part in re.split(r"[^a-z0-9]+", tn):
                if len(part) >= 3 and part not in _SCOPE_STOPWORDS:
                    strong.add(part)

    # ── STRONG: quoted-string identifiers ──
    # 'reputation_daily_scan', "market_scan_cycle", etc.
    for m in re.finditer(r"['\"]([a-z][a-z0-9_]{2,})['\"]", body):
        strong.add(m.group(1).lower())

    # ── WEAK: bare nouns >=5 chars (used only as last-resort fallback) ──
    for m in re.finditer(r"\b([a-z]{5,})\b", body.lower()):
        tok = m.group(1)
        if tok in _SCOPE_STOPWORDS:
            continue
        if tok in strong:
            continue
        weak.add(tok)

    return {"strong": strong, "weak": weak}


# ════════════════════════════════════════════════════════════════
# Phase 2A.16 — UNANSWERED_DECISION_QUESTION detector (deterministic).
# Catches the failure mode where Alex asks a yes/no / decision question
# and the bot returns a state recap with no verdict in the first sentence.
# The DIRECT-ANSWER PROTOCOL in the SYSTEM_PROMPT tells the generator to
# lead with the verdict; this guard enforces it. Fires when:
#   (a) the user message ends with '?' OR opens with a decision verb
#       ('should', 'is', 'do', 'did', 'was', 'will', 'can', 'are',
#        'would', 'could', 'have', 'has')
#   (b) the response's first sentence does NOT contain a verdict token.
# Fail-open on exceptions.
# ════════════════════════════════════════════════════════════════

_VERDICT_TOKENS = (
    "yes", "no", "leaning yes", "leaning no", "tilting yes", "tilting no",
    "unknown", "i don't know", "i do not know", "can't tell", "cannot tell",
    "not sure", "maybe", "probably", "unlikely", "likely",
    "proceed", "wait", "block", "hold", "stop",
    "true", "false", "correct", "incorrect", "right", "wrong",
    "done", "not done", "shipped", "not shipped",
    "approved", "rejected", "passes", "fails",
    "no_action", "no action",
    "recommend", "do not recommend", "don't recommend",
    "go", "no-go", "no go",
    # Natural answers to "is this the right move?" style questions
    "bad move", "good move", "smart move", "wrong move",
    "not the right", "not right", "this is right", "this is wrong",
    "bad idea", "good idea", "not a good idea",
    "trap", "leverage", "short answer",
    "walk away", "push back", "renegotiate",
    # Acknowledgment / completion tokens (Phase 2A.surgery 2026-05-17)
    "ok", "logged", "confirmed", "got it", "noted",
)

_DECISION_LEAD_VERBS = (
    "should", "shouldnt", "shouldn't",
    "is", "isnt", "isn't",
    "are", "arent", "aren't",
    "do", "dont", "don't",
    "does", "doesnt", "doesn't",
    "did", "didnt", "didn't",
    "was", "wasnt", "wasn't",
    "were", "werent", "weren't",
    "will", "wont", "won't",
    "can", "cant", "can't",
    "could", "couldnt", "couldn't",
    "would", "wouldnt", "wouldn't",
    "have", "havent", "haven't",
    "has", "hasnt", "hasn't",
    "am", "may", "might",
)


def _is_decision_question(user_msg: str) -> bool:
    """Heuristic: does this user message look like a yes/no or decision
    question that demands a verdict-first answer? Conservative — only
    fires on clear cases so we don't false-positive on open-ended prompts."""
    if not user_msg:
        return False
    msg = user_msg.strip()
    if not msg:
        return False
    # Scheduled-task envelopes are handled by scope-drift, not this rule.
    if msg.startswith("[TASK SCHEDULED]") or msg.startswith("[TASK FORCED]"):
        return False
    # Slash commands are not decision questions.
    if msg.startswith("/"):
        return False
    # Drop quoted blocks / markdown so they don't pollute the first-token check.
    first_line = msg.splitlines()[0].strip().lower()
    if not first_line:
        return False
    # Direct question — ends with '?'.
    if msg.endswith("?"):
        return True
    # Opens with a decision verb ('should I ...', 'did the task land', etc.).
    first_word = re.split(r"[^a-z']+", first_line, maxsplit=1)[0]
    if first_word in _DECISION_LEAD_VERBS:
        return True
    return False


def _detect_unanswered_decision_question(user_msg: str,
                                         proposed_response: str) -> dict:
    """Return {missed: bool, evidence: str}. Fires only when:
      - user_msg looks like a decision question
      - response's first sentence has no verdict token
    Fail-open on exceptions. Single-sentence responses with the verdict
    anywhere in them pass; the goal is to catch responses that bury the
    answer under 2+ sentences of state-recap."""
    try:
        if not _is_decision_question(user_msg) or not proposed_response:
            return {"missed": False, "evidence": ""}
        # Strip leading whitespace / markdown bullets.
        resp = proposed_response.lstrip(" \t\n-*•").strip()
        if not resp:
            return {"missed": False, "evidence": ""}
        # NO_ACTION is a valid scheduled-task exit; not a decision answer
        # contract — but if a non-scheduled question gets NO_ACTION, that's
        # also fine, treat as deferral.
        if resp.upper().startswith("NO_ACTION"):
            return {"missed": False, "evidence": ""}
        # First sentence = up to the first sentence-ending punctuation (.!?).
        # Cap at ~240 chars. Deliberately does NOT break on \n so that
        # "VERDICT\nNo, this is wrong." style responses pass — the model
        # labels the block with VERDICT then gives the answer on the next
        # line; scanning through the newline finds the verdict token.
        m = re.search(r"[.!?]", resp[:240])
        first_sentence = resp[: (m.end() if m else min(len(resp), 240))]
        low = first_sentence.lower()
        for tok in _VERDICT_TOKENS:
            if tok in low:
                return {"missed": False, "evidence": ""}
        # Fallback: if the first line is a bare label like "VERDICT" and
        # the second line starts with a verdict token, pass.
        lines = resp.strip().splitlines()
        if len(lines) >= 2:
            second_line_low = lines[1].strip().lower()
            for tok in _VERDICT_TOKENS:
                if second_line_low.startswith(tok):
                    return {"missed": False, "evidence": ""}
        return {
            "missed": True,
            "evidence": (
                f"first sentence has no verdict token: "
                f"{first_sentence[:120]!r}"
            ),
        }
    except Exception:
        return {"missed": False, "evidence": ""}


_TASK_NAME_RE = re.compile(
    r"\[TASK (?:SCHEDULED|FORCED)\][^\n]*?scheduled task:\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)


# ════════════════════════════════════════════════════════════════
# Phase 2A.29 — NEGATIVE_INSTRUCTION_VIOLATION detector (deterministic).
#
# Failure mode (2026-05-11): Alex told Iron Mind "don't give me Monday
# status" and Iron Mind responded with a Monday-flavored portfolio
# recommendation. The instruction was ignored.
#
# This detector scans user_msg for negative-instruction patterns and
# extracts the prohibited object phrase, then verifies the response does
# NOT contain that phrase. If it does, the response is rejected with a
# revision hint that quotes the operator's literal prohibition.
#
# Conservative: only fires when the prohibition is unambiguous. Pattern
# must be in the first 220 chars of the user msg (further down and we
# can't be sure it's actually the operator's intent vs quoted context).
# Object phrase must be 2-30 chars; longer phrases tend to over-match.
# ════════════════════════════════════════════════════════════════

_NEGATIVE_INSTRUCTION_PATTERNS = (
    # "don't give me X", "do not give me X"
    re.compile(r"\b(?:don'?t|do\s+not)\s+(?:give|send|do|run|build|make|"
                r"share|deliver|push|ship|generate|produce|write|tell|"
                r"include|repeat)\s+(?:me\s+)?(?:any\s+)?"
                r"([a-z][a-z0-9 _\-]{1,28}[a-z0-9])\b",
                re.IGNORECASE),
    # "stop sending X", "stop doing X"
    re.compile(r"\bstop\s+(?:giving|sending|doing|making|building|"
                r"shipping|generating|producing|pushing|writing|telling|"
                r"running)\s+(?:me\s+)?(?:any\s+)?"
                r"([a-z][a-z0-9 _\-]{1,28}[a-z0-9])\b",
                re.IGNORECASE),
    # "no more X"
    re.compile(r"\bno\s+more\s+([a-z][a-z0-9 _\-]{1,28}[a-z0-9])\b",
                re.IGNORECASE),
    # "quit sending X", "quit giving X"
    re.compile(r"\bquit\s+(?:giving|sending|doing|making|building|"
                r"shipping|generating|producing|pushing|writing|telling|"
                r"running)\s+(?:me\s+)?(?:any\s+)?"
                r"([a-z][a-z0-9 _\-]{1,28}[a-z0-9])\b",
                re.IGNORECASE),
)
# Common false-positive objects — too generic to enforce, the response
# can mention these without violating the spirit of the prohibition.
_NEGATIVE_OBJECT_STOPWORDS = frozenset({
    "anything", "everything", "something", "stuff", "things", "thing",
    "shit", "bullshit", "crap", "garbage", "noise", "junk",
    "the same", "the noise", "the bs", "the bullshit", "the crap",
    "to me", "at me", "with me", "for me",
})


def _extract_prohibited_objects(user_msg: str) -> list[str]:
    """Phase 2A.29 — return a list of prohibited object phrases extracted
    from explicit negative instructions in the operator's message.
    Bounded to the first 220 chars so quoted context further down doesn't
    false-fire. Returns lowercased phrases."""
    if not user_msg:
        return []
    head = user_msg.strip()[:220]
    out: list[str] = []
    seen: set = set()
    for pat in _NEGATIVE_INSTRUCTION_PATTERNS:
        for m in pat.finditer(head):
            obj = m.group(1).strip().lower()
            # Trim trailing fillers.
            obj = re.sub(r"\s+(?:any\s+more|anymore|today|tonight|tomorrow|"
                         r"please|now|again|here|yet)\s*$", "", obj).strip()
            if not obj or len(obj) < 2:
                continue
            if obj in _NEGATIVE_OBJECT_STOPWORDS:
                continue
            if obj in seen:
                continue
            seen.add(obj)
            out.append(obj)
    return out


def _detect_negative_instruction_violation(user_msg: str,
                                            proposed_response: str) -> dict:
    """Phase 2A.29 — fire when the operator's message contained an explicit
    negative instruction ('don't give X', 'no more Y', 'stop sending Z')
    and the proposed response substring-matches the prohibited object.

    Returns {violated: bool, evidence: str, object: str|None}.
    Fail-open on exceptions."""
    try:
        if not user_msg or not proposed_response:
            return {"violated": False, "evidence": "", "object": None}
        objects = _extract_prohibited_objects(user_msg)
        if not objects:
            return {"violated": False, "evidence": "", "object": None}
        resp_low = proposed_response.lower()
        for obj in objects:
            # Word-boundary match so "status" doesn't false-fire on "stature".
            pat = re.compile(rf"\b{re.escape(obj)}\b", re.IGNORECASE)
            if pat.search(resp_low):
                return {
                    "violated": True,
                    "object": obj,
                    "evidence": (
                        f"operator explicitly prohibited {obj!r}; "
                        f"response includes it"
                    ),
                }
        return {"violated": False, "evidence": "", "object": None}
    except Exception:
        return {"violated": False, "evidence": "", "object": None}


def _detect_scheduled_scope_drift(user_msg: str, proposed_response: str) -> dict:
    """Deterministic scope-drift check for scheduled-task turns. Returns
    {drift: bool, evidence: str, anchors_missed: list, tier: str}.

    Phase 2A.29 rewrite — tiered anchors. Drift fires when:
      • STRONG anchors exist AND response hits zero STRONG anchors, OR
      • No STRONG anchors, ≥4 WEAK anchors, response hits zero WEAK.

    The 2026-05-11 failure had the bot's market_scan_cycle response
    rejected for missing ['closed','confidence','during','every','high'] —
    all of which were generic English. Tiering kills that false positive.

    Fail-open semantics: any exception returns drift=False."""
    try:
        if not user_msg or not proposed_response:
            return {"drift": False, "evidence": "", "anchors_missed": [], "tier": ""}
        stripped = user_msg.lstrip()
        if not (stripped.startswith("[TASK SCHEDULED]")
                or stripped.startswith("[TASK FORCED]")):
            return {"drift": False, "evidence": "", "anchors_missed": [], "tier": ""}
        m = _SCHED_PROMPT_RE.search(stripped)
        body = m.group(1).strip() if m else stripped
        # NO_ACTION is the prompt-blessed silent exit; never flag it.
        # Accept NO_ACTION anywhere in the first 200 chars, not just at start —
        # the model often leads with "Window closed. NO_ACTION."
        head = proposed_response.strip()[:200].upper()
        if "NO_ACTION" in head or "NO ACTION" in head:
            return {"drift": False, "evidence": "", "anchors_missed": [], "tier": ""}

        # Extract the scheduled task name so it becomes a guaranteed STRONG
        # anchor even if the prompt body is vague.
        task_name = None
        tm = _TASK_NAME_RE.search(stripped[:400])
        if tm:
            task_name = tm.group(1)

        anchors = _scope_anchors_from_task_prompt(body, task_name=task_name)
        strong = anchors.get("strong", set())
        weak = anchors.get("weak", set())
        resp_low = proposed_response.lower()

        if strong:
            # STRONG tier — require ≥1 hit.
            hits = [a for a in strong if a in resp_low]
            if hits:
                return {"drift": False, "evidence": "", "anchors_missed": [], "tier": "strong"}
            sample = sorted(strong)[:6]
            return {
                "drift": True,
                "evidence": f"response references none of TASK PROMPT strong anchors: {sample}",
                "anchors_missed": sample,
                "tier": "strong",
            }

        # No STRONG anchors at all — only WEAK bare-noun signals. Use a
        # higher bar so this branch can't false-positive on generic English.
        if len(weak) < 4:
            return {"drift": False, "evidence": "", "anchors_missed": [], "tier": "weak-insufficient"}
        hits = [a for a in weak if a in resp_low]
        if hits:
            return {"drift": False, "evidence": "", "anchors_missed": [], "tier": "weak"}
        sample = sorted(weak)[:6]
        return {
            "drift": True,
            "evidence": f"response references none of TASK PROMPT weak anchors: {sample}",
            "anchors_missed": sample,
            "tier": "weak",
        }
    except Exception:
        return {"drift": False, "evidence": "", "anchors_missed": [], "tier": ""}


def _summarize_tools_for_critic(tools_made: list) -> list:
    """Compact every tool call this turn into a tiny dict the critic can scan.
    Keeps name + ok status + the most important verification fields (draft_id,
    doc_number, in_thread_verified, conversation_id, message_id, id, count).
    Strips bulky body content to keep the critic prompt small."""
    KEEP = ("draft_id", "doc_number", "in_thread_verified", "conversation_id",
            "source_conversation_id", "message_id", "id", "thread_msg_id",
            "estimate_id", "invoice_id", "po", "count", "found", "phase",
            "error", "summary", "web_link", "mailbox", "reply_to_message_id")
    out = []
    for t in (tools_made or [])[-25:]:
        name = t.get("name", "?")
        result = t.get("result")
        if not isinstance(result, dict):
            out.append({"name": name, "ok": True, "result_type": type(result).__name__})
            continue
        compact = {"name": name, "ok": result.get("ok", True)}
        for k in KEEP:
            if k in result and result[k] not in (None, "", [], {}):
                v = result[k]
                if isinstance(v, str) and len(v) > 160:
                    v = v[:160] + "..."
                compact[k] = v
        # Special-case args echo so the critic can see what the bot asked for
        args = t.get("args") or {}
        if isinstance(args, dict):
            for k in ("thread_msg_id", "reply_to_message_id", "estimate_id",
                      "invoice_id", "account", "to"):
                if k in args and args[k]:
                    compact[f"arg_{k}"] = (str(args[k])[:120])
        out.append(compact)
    return out


def critic_audit(user_msg: str, last_bot_turns: list, proposed_response: str,
                 today_macros: dict, recent_memory: dict, call_lite_fn,
                 today_meals: list = None, tools_made: list = None,
                 conversational: bool = False) -> dict:
    """Run the critic. Returns {approved: bool, issues: [], revision_hint: ""}.
    `call_lite_fn(prompt, system, max_tokens) -> str` is injected to avoid circular imports.
    `tools_made` is the list of tool calls made THIS turn (used to ground ops claims).
    `conversational=True` — advisor/judgment responses. Skip format checks (verdict tokens,
    fluff phrases, preamble) and only enforce fabrication + scope drift guards. These
    responses are intentionally flowing prose, not structured operational output."""
    today_meals = today_meals or []
    tools_made = tools_made or []
    # Behavioral pre-check (V2 import). Scans the bot's draft for FORCING-class
    # patterns (BOT_FABRICATION, BOT_TIME_HALLUCINATION). HIGH/CRITICAL hits
    # short-circuit to a rejection — these are the patterns that produced the
    # PR-merge-fabrication incident the V2 port is responding to.
    if BEHAVIORAL is not None:
        scan = BEHAVIORAL.scan_for_pattern(proposed_response, "bot_draft")
        if scan.get("severity") in ("HIGH", "CRITICAL"):
            return _finalize_rejection({
                "approved": False,
                "issues": [scan["intervention"]],
                "revision_hint": "do not claim operational state without tool result this turn",
            }, proposed_response)
    # V4 critic enforcement: if the bot's draft contains conviction language
    # ("high conviction", "this will", "confident that", "trust me",
    # "guarantee") tied to a calibration domain with n<5 OR hit_rate<60%,
    # REJECT and force a rewrite that softens the conviction.
    if CALIBRATION is not None:
        try:
            cal_check = CALIBRATION.critic_conviction_check(proposed_response)
            if cal_check.get("reject"):
                return _finalize_rejection({
                    "approved": False,
                    "issues": [cal_check.get("reason") or
                               "conviction language not earned by calibration"],
                    "revision_hint": (
                        "Soften conviction language: replace 'high conviction' / "
                        "'this will' / 'I guarantee' with 'leaning' or "
                        "'tilting toward', and explicitly cite the calibration "
                        f"({cal_check.get('calibration')}). Earn the language "
                        "through n>=5 with hit_rate>=60%."
                    ),
                }, proposed_response)
        except Exception:
            pass
    # Deterministic pre-checks. These run BEFORE the LLM critic and short-circuit
    # to a rejection if they trip — the LLM critic fails open on API errors, so
    # high-frequency / high-cost failure modes get a non-LLM safety net.
    now_dt = datetime.now(PACIFIC)
    timeline = _detect_timeline_misfire(proposed_response, now_dt)
    if timeline["misfire"]:
        return _finalize_rejection({
            "approved": False,
            "issues": [f"Timeline misfire (deterministic check): {timeline['evidence']}"],
            "revision_hint": f"It is currently {now_dt.strftime('%A %I:%M %p')} Pacific. Rewrite without claiming a different day or time-of-day.",
        }, proposed_response)
    # Phase 2A.16 — Scheduled-task scope-drift pre-check. Catches the
    # 2026-05-09 reputation_daily_scan failure (task said run reputation_scan,
    # bot shipped a Phase 2A git/trading status). Fires only when zero
    # anchors from the literal TASK PROMPT body appear in the response, so
    # stylistic deviation doesn't false-positive. Fail-open on exceptions.
    drift = _detect_scheduled_scope_drift(user_msg, proposed_response)
    if drift.get("drift"):
        return _finalize_rejection({
            "approved": False,
            "issues": [f"Scheduled-task scope drift: {drift.get('evidence','')}"],
            "revision_hint": (
                "The user message was a [TASK SCHEDULED] envelope. Rewrite to "
                "address the literal TASK PROMPT body — call its named tools "
                "and reference its named topics. If the prompt's own success "
                "criteria allow it, output exactly: NO_ACTION."
            ),
        }, proposed_response)
    # Phase 2A.29 — NEGATIVE_INSTRUCTION_VIOLATION. Catches the 2026-05-11
    # failure where Alex said "don't give me Monday status" and the bot
    # shipped a Monday-flavored portfolio recommendation. Deterministic.
    # Fires only when the user message contained an explicit prohibition
    # AND the proposed response substring-matches the prohibited object.
    neg = _detect_negative_instruction_violation(user_msg, proposed_response)
    if neg.get("violated"):
        obj = neg.get("object") or "(unknown)"
        return _finalize_rejection({
            "approved": False,
            "issues": [f"NEGATIVE_INSTRUCTION_VIOLATION: {neg.get('evidence','')}"],
            "revision_hint": (
                f"The operator explicitly prohibited {obj!r} in this "
                f"turn. Rewrite the response to NOT mention or deliver "
                f"{obj!r}. If the requested operational answer requires "
                f"referencing this term, paraphrase or quote the operator's "
                f"prohibition first and then ask for clarification — do "
                f"not silently deliver the prohibited content."
            ),
        }, proposed_response)

    # Phase 2A.16 — UNANSWERED_DECISION_QUESTION.
    # Skipped for conversational=True responses — advisor-path prose is
    # intentionally flowing, not required to open with a mechanical verdict token.
    if not conversational:
        unanswered = _detect_unanswered_decision_question(user_msg,
                                                         proposed_response)
        if unanswered.get("missed"):
            return _finalize_rejection({
                "approved": False,
                "issues": [f"UNANSWERED_DECISION_QUESTION: {unanswered.get('evidence','')}"],
                "revision_hint": (
                    "Lead with the verdict (yes / no / leaning yes / leaning no / "
                    "unknown / proceed / wait / block) as the FIRST sentence, "
                    "then 1-3 lines of supporting evidence. Per Phase 2A.16 "
                    "DIRECT-ANSWER PROTOCOL, do not bury the answer under "
                    "context or state recaps."
                ),
            }, proposed_response)
    # Phase 2A.13 FIX 1 — Vision-Grounding Guard. Reject ungrounded $ / IDs /
    # counts / percents BEFORE the LLM critic. Verbatim or ±$1 match in
    # tools_made output. Fail-open on internal exceptions.
    vg = _vision_grounding_check(proposed_response, tools_made)
    if not vg.get("ok"):
        ungrounded = vg.get("ungrounded") or []
        return _finalize_rejection({
            "approved": False,
            "issues": [f"UNGROUNDED claim(s): {vg.get('evidence','')}"],
            "revision_hint": (
                "Remove or re-quote the ungrounded value(s) "
                f"({', '.join(u['value'] for u in ungrounded)}). "
                "Each $ amount must appear verbatim or within $1 of a tool "
                "result this turn; each ID / doc-number / count / % must "
                "match a tool result verbatim. If the value isn't in any "
                "tool output, drop the claim."
            ),
        }, proposed_response)
    # Phase 2A.14 FIX 3 — deterministic fluff pre-check.
    # Skipped for conversational=True — the fluff ban is for operational
    # output, not advisor prose. "I appreciate" in a judgment response
    # is still wrong, but the model's identity (Machiavellian) means it won't
    # write it. Let the advisor path run clean.
    if not conversational and BANNED_FLUFF_PHRASES and proposed_response:
        _resp_low = proposed_response.lower()
        _hit = next((p for p in BANNED_FLUFF_PHRASES
                     if p.lower() in _resp_low), None)
        if _hit:
            return _finalize_rejection({
                "approved": False,
                "issues": [f"BANNED phrase '{_hit}' (Phase 2A.14 fluff ban)"],
                "revision_hint": (
                    f"Strip the literal phrase '{_hit}' and any preamble around "
                    "it. Replace with the direct statement only."
                ),
            }, proposed_response)
    # Repetition probe — used by check #2(c). Compare the user_msg to itself
    # for literal duplicate sentences/phrases. The critic uses this as ground truth.
    _msg = (user_msg or "").strip()
    _msg_repetition_evidence = _detect_literal_repetition(_msg)
    prompt = f"""USER'S LAST MESSAGE (verbatim — this is the ONLY source of truth for any
behavioral claim about the user's typing/messaging, AND the ground truth for what was
actually requested):
---BEGIN_USER_MSG---
{_msg[:3500]}
---END_USER_MSG---

LITERAL-REPETITION PROBE (precomputed from the verbatim message above):
{json.dumps(_msg_repetition_evidence, indent=2, ensure_ascii=False)}
If `has_repetition` is false, the bot may NOT accuse the user of double-pasting,
double-texting, looping, glitching, or repeating themselves. Period.

LAST 3 BOT TURNS (most recent last):
{json.dumps(last_bot_turns[-3:], indent=2, ensure_ascii=False)[:2500]}

PROPOSED NEW BOT RESPONSE:
{proposed_response[:2000]}

TODAY'S MACRO GROUND TRUTH (from tools — this is the active plan in profile.json):
{json.dumps(today_macros, indent=2)}

TODAY'S LOGGED MEALS (the only meals the bot is allowed to reference as "you ate X"):
{json.dumps(today_meals, indent=2, ensure_ascii=False)[:1500]}

RELEVANT MEMORY (each entry has an `origin` field: `user_confirmed` = Alex stated this
directly; `bot_asserted` = bot's interpretation/observation. The bot may NOT use
bot_asserted memory entries as canonical truth to justify a target change, a behavioral
diagnosis, or a contradiction of profile.json):
{json.dumps(recent_memory, indent=2, ensure_ascii=False)[:3500]}

CURRENT TIME: {datetime.now(PACIFIC).strftime('%A %I:%M %p')} Pacific

TOOLS_CALLED_THIS_TURN (compact list of tool calls + ok status + key result fields —
use this to verify ANY operational claim the bot is making about email drafts, CRM
state, database writes, or threaded replies. If a claim isn't backed by a successful
tool call here, it's a hallucination):
{json.dumps(_summarize_tools_for_critic(tools_made), indent=2, ensure_ascii=False)[:3500]}

SURGEON_FLUFF_PHRASES (literal substring list — reject only on a literal hit; do not
pattern-match from intuition):
{json.dumps(list(getattr(SURGEON, "REST_POLICING_PHRASES", [])), ensure_ascii=False)[:2500]}

Audit the proposed response against the six surgical checks. Default verdict is APPROVE.
Return JSON only."""

    raw = call_lite_fn(prompt, CRITIC_SYSTEM, 2048)
    if not raw or not isinstance(raw, str):
        return {"approved": True, "issues": []}  # fail open — never block on critic failure
    raw = re.sub(r"```(?:json)?", "", raw).strip()
    s, e = raw.find("{"), raw.rfind("}") + 1
    if s < 0:
        return {"approved": True, "issues": []}
    try:
        verdict = json.loads(raw[s:e])
        if not isinstance(verdict.get("approved"), bool):
            return {"approved": True, "issues": []}
        if verdict.get("approved") is False:
            return _finalize_rejection(verdict, proposed_response)
        return verdict
    except json.JSONDecodeError:
        return {"approved": True, "issues": []}

# ════════════════════════════════════════════════════════════════
# RESEARCHER — web/literature grounding (Phase 2 wires real tools)
# ════════════════════════════════════════════════════════════════

RESEARCHER_SYSTEM = """You are the RESEARCHER sub-agent. The main coach has asked you to
ground a claim in real evidence. You have access to web_search, web_fetch, and pubmed_search.

Job: take the claim, find 2-3 strong supporting (or contradicting) sources, return a brief
summary with citations the main coach can integrate.

Format:
{
  "claim_status": "supported|contradicted|mixed",
  "summary": "1-3 sentences",
  "sources": [{"title": "...", "url": "...", "key_finding": "..."}]
}"""


# ════════════════════════════════════════════════════════════════
# PLANNER — multi-day structured plans
# ════════════════════════════════════════════════════════════════

PLANNER_SYSTEM = """You are the PLANNER sub-agent for Iron Mind v7.0.

Your only job: take a user task and decompose it into a STRUCTURED PHASED PLAN
that the executor can follow without further planning. You do NOT execute. You
do NOT chat. You produce JSON.

When asked to plan, return EXACTLY this JSON shape (no markdown, no prose):

{
  "task_summary": "<one-sentence restatement of the goal>",
  "complexity": "simple" | "moderate" | "complex",
  "estimated_steps": <integer>,
  "irreversible_actions": ["<list of high-risk actions the plan will eventually need>"],
  "phases": [
    {
      "n": 1,
      "name": "<short name>",
      "goal": "<what success looks like for this phase>",
      "tool_hints": ["<tool name 1>", "<tool name 2>"],
      "verify": "<how the executor will know this phase succeeded>",
      "needs_user_input": false
    },
    ...
  ],
  "final_deliverable": "<what the user gets at the end>"
}

PRINCIPLES:
- Each phase MUST be checkable. If you can't write a verify rule, the phase is too vague.
- Keep phases small. 5-10 phases of 1-3 tool calls each is better than 3 fat phases.
- Surface IRREVERSIBLE actions explicitly so the executor and user can confirm.
- Prefer READ-ONLY tools first (gather state) before any WRITE tools (modify state).
- For research tasks: web_search_grounded > url_read > browser_navigate fallback.
- For computation: code_exec > compute().
- For PC tasks: structured fs/shell tools first; computer-use last resort.

Do NOT write actual tool call arguments — just hint at WHICH tools and IN WHAT ORDER.
The executor will fill in the args based on context.

If the task is too vague to plan ("help me with stuff"), return phases=[] and put
the clarifying question you need in task_summary."""


def planner_design(task: str, call_lite_fn=None, call_pro_fn=None, context: str = "") -> dict:
    """Real planner. Calls Gemini 3 Pro (preferred) or Lite to produce a phased plan.
    `call_pro_fn(prompt, system, max_tokens) -> str` and `call_lite_fn` are injected
    by iron_mind_v6 at boot so we don't import the LLM caller circularly.

    Returns {ok, plan: dict} or {ok: False, error}."""
    fn = call_pro_fn or call_lite_fn  # prefer Pro for planning; fall back to Lite
    if fn is None:
        return {"ok": False, "error": "no LLM caller configured"}
    prompt = f"""TASK:
{task}

CONTEXT (relevant facts from memory, may be empty):
{context[:2000]}

Produce the JSON plan. JSON only, no prose."""
    try:
        raw = fn(prompt, PLANNER_SYSTEM, 4000)
    except Exception as e:
        return {"ok": False, "error": f"planner call failed: {e}"}
    if not raw:
        return {"ok": False, "error": "planner returned empty"}
    # Strip markdown fences if present
    raw = re.sub(r"```(?:json)?", "", raw).strip()
    s, e = raw.find("{"), raw.rfind("}") + 1
    if s < 0:
        return {"ok": False, "error": "no JSON in planner output", "raw": raw[:300]}
    try:
        plan = json.loads(raw[s:e])
    except json.JSONDecodeError as je:
        return {"ok": False, "error": f"plan JSON invalid: {je}", "raw": raw[s:e][:500]}
    # Sanity check
    if not isinstance(plan, dict) or "phases" not in plan:
        return {"ok": False, "error": "plan missing 'phases'", "raw": raw[:300]}
    return {"ok": True, "plan": plan}

if __name__ == "__main__":
    # Quick smoke test on critic JSON parsing
    def mock_lite(p, s, mt):
        return '{"approved": true, "issues": []}'
    v = critic_audit("test", [], "test response", {"calories": 0}, {}, mock_lite)
    print("Critic mock test:", v)
    assert v["approved"] is True

    def mock_lite_reject(p, s, mt):
        return '{"approved": false, "issues": ["bot contradicted itself: said eat at 5:40, said stop at 5:46"], "revision_hint": "acknowledge the prior prescription and explain what changed"}'
    v = critic_audit("test", [], "test", {}, {}, mock_lite_reject)
    print("Critic reject test:", v)
    assert v["approved"] is False
    assert len(v["issues"]) == 1
    print("Sub-agent module OK.")
