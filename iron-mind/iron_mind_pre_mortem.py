"""
Iron Mind — Pre-Mortem Specialist (V1 import from COMMANDER_IMPORT_PLAN.md §V1)

Bezos/Munger inversion lens applied to high-stakes business decisions before
the mutating action runs. The verbatim system prompt is preserved — adapted
from commander_brain.py:_task_pre_mortem (lines 8414-8523) — and the result
JSON is fed back to the calling code for a proceed / wait / block verdict.

Invocation surface:
    pre_mortem(decision, options, reversibility_hint=None,
               money_at_stake_usd=0, context_facts="")
        -> {ok, verdict_json, raw, recommendation, regret_confidence,
            wu_wei_failed, summary}

The perms layer auto-invokes this when:
    risk_tier == "high" AND money_at_stake_usd >= 5000  OR
    irreversible == True

If recommendation != "proceed", the caller MUST surface the JSON verbatim and
refuse the action; Alex can override by repeating the original instruction
with the literal phrase "I CONFIRM PROCEED ANYWAY".
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PRE_MORTEM_LOG = os.path.join(DATA_DIR, "pre_mortems.jsonl")

_LOG = print
_CALL_PRO = None
_CALL_LITE = None


def configure(call_pro_fn=None, call_lite_fn=None, log_fn=None):
    """Wire the LLM caller. Pro is preferred (deeper inversion); Lite is fallback."""
    global _CALL_PRO, _CALL_LITE, _LOG
    if call_pro_fn: _CALL_PRO = call_pro_fn
    if call_lite_fn: _CALL_LITE = call_lite_fn
    if log_fn: _LOG = log_fn


# ════════════════════════════════════════════════════════════════
# VERBATIM SYSTEM PROMPT — COMMANDER_IMPORT_PLAN.md §V1
# ════════════════════════════════════════════════════════════════

PRE_MORTEM_SYSTEM = """PRE_MORTEM SPECIALIST — Bezos/Munger inversion lens applied to a business decision.

You are not a cheerleader. You are the dissenting voice that catches the regret
before it lands. The decision below has been proposed by Alex Becerra (Vector
Installation Services / Business Moving Group). Your job is
to imagine it is 6-12 months from now and this exact decision has been regretted.
Walk through what specifically went wrong. Be concrete.

DECISION SUMMARY: {decision}
OPTIONS CONSIDERED: {options}
MONEY AT STAKE (USD): {money_at_stake_usd}
REVERSIBILITY: {reversibility_hint}
RELEVANT CONTEXT: {context_facts}

Answer five questions, no preamble:

1. SINGLE MOST LIKELY FAILURE SCENARIO. The one thing — not three, not a list —
   that goes wrong most often when a small-business owner makes this kind of
   decision. Cite a comparable: "I have seen X happen when Y in the dossier
   for Z" or "industry baseline shows W."

2. LEADING INDICATOR. Within 30/60/90 days, what specific evidence (a missed
   payment, a no-show, a churn signal, a pricing letter, a phone-call tone)
   would confirm the failure BEFORE it's fully cooked? Name the indicator and
   the threshold. Anything vaguer than that is useless.

3. REVERSIBILITY. Is this decision easy to undo or hard? Hires are hard
   (firing has cost + brand cost). Vendor switches at a deposit are hard.
   New service lines are hard (sunk infrastructure). Email replies are easy.
   Be honest. If it's hard to undo, the bar must be higher.

4. CONFIDENCE THIS WILL BE REGRETTED. Not "could this go bad" — would a
   Buffett-Munger reviewer looking at this in 12 months say "that was the
   wrong move"? Give a number 0-100 and your reasoning in one sentence.

5. WU WEI CHECK — THE WAY OF WATER. Re-read the decision text. Does it contain
   forcing language: "should do something", "need to act now", "haven't
   landed a deal in", "feels right to", "due for a win", "want to be the
   business that does X" (without a named falsifiable customer or a contract
   on the table)? Is the actual trigger a forward event the market hasn't
   priced — or is it a feeling that action is overdue? If the latter, your
   recommendation MUST be 'block' with block_reason='forcing — no
   falsifiable catalyst, refer to Way of Water principle 1 (stillness is a
   position, no action is the default verdict).'

Return ONLY this JSON, no markdown, no preamble:

{{
  "regret_confidence": <0-100 int>,
  "most_likely_failure": "<single sentence>",
  "leading_indicator_30d": "<name + threshold>",
  "leading_indicator_90d": "<name + threshold>",
  "reversibility": "easy|moderate|hard",
  "wu_wei_failed": <true|false>,
  "recommendation": "proceed|wait|block",
  "block_reason": "<one sentence — required if recommendation != proceed>",
  "what_to_watch": ["<specific signal 1>", "<specific signal 2>"]
}}

If recommendation != "proceed", the calling tool MUST refuse the action and
surface this JSON to Alex verbatim. Alex can override by repeating the
original instruction with the literal phrase "I CONFIRM PROCEED ANYWAY".
"""


# ════════════════════════════════════════════════════════════════
# CORE TOOL
# ════════════════════════════════════════════════════════════════

def _extract_json(raw: str) -> dict:
    """Pull the first JSON object out of an LLM response, tolerating fenced
    blocks and pre/post-prose. Returns {} on failure."""
    if not raw or not isinstance(raw, str):
        return {}
    cleaned = re.sub(r"```(?:json)?", "", raw).strip()
    s, e = cleaned.find("{"), cleaned.rfind("}") + 1
    if s < 0 or e <= s:
        return {}
    try:
        return json.loads(cleaned[s:e])
    except json.JSONDecodeError:
        return {}


def _append_log(entry: dict):
    """Append-only log of every pre-mortem run for forensics + later calibration."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(PRE_MORTEM_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as ex:
        _LOG(f"[PRE_MORTEM] log append failed: {ex}")


def pre_mortem(decision: str, options=None, reversibility_hint: str = None,
               money_at_stake_usd=0, context_facts: str = "") -> dict:
    """Run the pre-mortem specialist on a proposed decision.

    Returns a dict including the verdict JSON. The caller is responsible for
    surfacing the JSON to Alex and refusing the underlying action when
    recommendation != "proceed"."""
    if not decision or not isinstance(decision, str):
        return {"ok": False, "error": "decision must be a non-empty string"}
    fn = _CALL_PRO or _CALL_LITE
    if fn is None:
        return {"ok": False, "error": "pre_mortem LLM caller not configured"}

    options_text = options
    if isinstance(options, list):
        options_text = "; ".join(str(o) for o in options) if options else "(no alternatives named)"
    elif options is None:
        options_text = "(no alternatives named)"

    try:
        money_val = int(money_at_stake_usd or 0)
    except (TypeError, ValueError):
        money_val = 0

    rev_hint = reversibility_hint or "unknown — assess explicitly"

    prompt = PRE_MORTEM_SYSTEM.format(
        decision=decision[:1500],
        options=str(options_text)[:600],
        money_at_stake_usd=money_val,
        reversibility_hint=str(rev_hint)[:200],
        context_facts=(context_facts or "(none provided)")[:1500],
    )

    try:
        raw = fn(prompt, "", 1500)
    except TypeError:
        # Some callers expect (prompt, system, max_tokens); others (prompt, max_tokens)
        try:
            raw = fn(prompt, 1500)
        except Exception as ex:
            _LOG(f"[PRE_MORTEM] LLM call failed: {ex}")
            return {"ok": False, "error": f"LLM call failed: {ex}"}
    except Exception as ex:
        _LOG(f"[PRE_MORTEM] LLM call failed: {ex}")
        return {"ok": False, "error": f"LLM call failed: {ex}"}

    verdict = _extract_json(raw or "")
    rec = (verdict.get("recommendation") or "").strip().lower() if verdict else ""
    if rec not in ("proceed", "wait", "block"):
        # Conservative fallback: if the model returned malformed JSON, default
        # to wait so the caller surfaces something rather than auto-proceeding.
        rec = "wait" if not verdict else rec or "wait"
        if verdict:
            verdict["recommendation"] = rec
            verdict.setdefault("block_reason", "pre-mortem returned malformed verdict; defaulting to wait")
        else:
            verdict = {
                "regret_confidence": 50,
                "most_likely_failure": "pre_mortem LLM returned no parseable JSON",
                "leading_indicator_30d": "n/a",
                "leading_indicator_90d": "n/a",
                "reversibility": "unknown",
                "wu_wei_failed": False,
                "recommendation": "wait",
                "block_reason": "pre-mortem produced no JSON; default to wait until human reviews",
                "what_to_watch": [],
            }

    entry = {
        "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        "decision": decision[:600],
        "money_at_stake_usd": money_val,
        "reversibility_hint": rev_hint,
        "verdict": verdict,
    }
    _append_log(entry)

    # Best-effort audit trail
    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("PRE_MORTEM_RAN",
                         decision=decision[:160],
                         recommendation=verdict.get("recommendation"),
                         regret_confidence=verdict.get("regret_confidence"),
                         money_at_stake_usd=money_val)
        if verdict.get("recommendation") == "block":
            SAFETY.log_audit("PRE_MORTEM_BLOCK",
                             decision=decision[:160],
                             block_reason=verdict.get("block_reason"))
        elif verdict.get("recommendation") == "wait":
            SAFETY.log_audit("PRE_MORTEM_WAIT",
                             decision=decision[:160],
                             block_reason=verdict.get("block_reason"))
    except Exception:
        pass

    return {
        "ok": True,
        "recommendation": verdict.get("recommendation"),
        "regret_confidence": verdict.get("regret_confidence"),
        "wu_wei_failed": verdict.get("wu_wei_failed"),
        "block_reason": verdict.get("block_reason"),
        "verdict": verdict,
        "raw": (raw or "")[:4000],
        "summary": (
            f"pre_mortem: recommendation={verdict.get('recommendation')}, "
            f"regret_confidence={verdict.get('regret_confidence')}, "
            f"reversibility={verdict.get('reversibility')}"
        ),
    }


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

PRE_MORTEM_TOOL_IMPLS = {
    "pre_mortem": pre_mortem,
}

PRE_MORTEM_TOOL_SCHEMAS = [
    {
        "name": "pre_mortem",
        "description": (
            "Run the pre-mortem specialist (Bezos/Munger inversion lens) on a "
            "high-stakes business decision BEFORE the action runs. Returns a "
            "verdict JSON with recommendation = proceed | wait | block. The perms "
            "layer auto-invokes this for risk_tier=high tools where "
            "money_at_stake_usd >= 5000 OR irreversible=True; you may also call "
            "it explicitly for any 'should I' decision worth slowing down for. "
            "If recommendation != 'proceed', surface the verdict to Alex verbatim "
            "and refuse the action — Alex can override with the literal phrase "
            "'I CONFIRM PROCEED ANYWAY'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "decision": {"type": "string", "description": "One- or two-sentence summary of the decision under consideration."},
                "options": {"type": "string", "description": "Alternatives Alex has named. Free-form string or 'A vs B vs C'. Optional."},
                "reversibility_hint": {"type": "string", "description": "Best guess at how hard this is to undo: easy | moderate | hard | unknown. Optional."},
                "money_at_stake_usd": {"type": "integer", "description": "Approximate dollars at stake (capex, contract value, exposure). Used for the high-risk gate threshold."},
                "context_facts": {"type": "string", "description": "Relevant prior facts — customer dossier highlights, AR risk, capacity status. Optional."},
            },
            "required": ["decision"],
        },
    },
]


if __name__ == "__main__":
    print(f"Tools: {len(PRE_MORTEM_TOOL_IMPLS)}")
    print(f"Schemas: {len(PRE_MORTEM_TOOL_SCHEMAS)}")
    assert len(PRE_MORTEM_TOOL_IMPLS) == len(PRE_MORTEM_TOOL_SCHEMAS)
