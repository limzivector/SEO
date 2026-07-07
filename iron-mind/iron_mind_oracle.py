"""
iron_mind_oracle.py — Phase 2A.52: Direct Claude Max Plan Oracle

Three tools that give Iron Mind's Gemini layer direct access to Claude's
reasoning — at zero marginal Anthropic API cost via the Max plan OAuth session.

Tools:
    claude_oracle(question, context, timeout_sec)
        Direct Claude text answer to ANY question. No Gemini intermediary.
        Use when Alex explicitly wants Claude's take ("oracle:", "claude's take",
        "second opinion", "gut check"). Routes through claude_code_consult() with
        a sharp advisory prompt.

    claude_second_opinion(topic, first_analysis, follow_up)
        Gemini drafts an analysis; Claude reads it and surfaces what Gemini missed,
        underweighted, or got wrong. The "dual-model chain" for DEPTH queries.
        Returns Claude's critique + its own bottom line.

    claude_pre_trade(symbol, action, shares_or_pct, price, rationale,
                     portfolio_context, stop_loss, confidence_pct)
        Before executing any Alpaca paper trade, run it through Claude for a
        sanity check. Returns ok=True/False + a one-sentence verdict. Iron Mind
        surfaces this to Alex before placing the order — it does NOT block
        auto-trading, it adds a second layer of visibility.

Architecture:
    All three tools call claude_code_consult() from model_router, which runs
    `claude --print --dangerously-skip-permissions` as a subprocess. This is
    the SAME path used by Tier.STRATEGIC and the Adversarial Council Judge.
    ZERO marginal Anthropic API cost. Typical latency: 25-70 seconds.

Registration:
    ORACLE_TOOL_IMPLS  — dict[str, callable]
    ORACLE_TOOL_SCHEMAS — list[dict]  (Gemini function declarations)

    boot(log_fn, claude_consult_fn) wires the two callables at v6 startup.

Phase 2A.52 — 2026-05-18
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
ORACLE_LOG = DATA_DIR / "oracle_log.jsonl"

# ── module-level slots filled by boot() ─────────────────────────────────────
_LOG = print
_CLAUDE_CONSULT = None   # model_router.claude_code_consult

# ── system prompts ───────────────────────────────────────────────────────────

_ORACLE_SYSTEM = """You are Claude, the strategic oracle layer inside Iron Mind — Alex Becerra's AI agent.

Iron Mind context:
- Alex runs two businesses: Vector Installation Services (commercial furniture install), \
Business Moving Group (office relocations)
- He actively manages a personal investment portfolio via Alpaca (paper trading)
- Iron Mind handles 278 tools: Outlook email, Supabase CRM, Alpaca trading, financial data
- You are consulted because this question warrants depth beyond Iron Mind's Gemini layer

Your role as Oracle:
1. Give your honest, unfiltered analysis. Be direct and decisive.
2. Identify what most analysts or Gemini would miss or underweight.
3. Challenge the framing if the question itself has a hidden assumption.
4. When genuinely uncertain, say so and explain why — do not fake confidence.
5. End with a concrete recommendation or action, even under uncertainty.
6. Maximum 300 words. Alex is busy. No hedge-stacking, no bullet soup.

If the question touches a domain you can reason about well (markets, business ops,
negotiation, risk, strategy), go deep. If it's factual/real-time data you don't
have, say so clearly and give the reasoning framework instead."""

_SECOND_OPINION_SYSTEM = """You are Claude, the second-opinion intelligence layer inside Iron Mind.

Iron Mind's Gemini model has already analyzed a topic. Your job is adversarial review:
1. Read Gemini's analysis carefully.
2. In 1-2 sentences, note what it got right (briefly — this is not the point).
3. In 2-4 sentences, identify what it missed, underweighted, got wrong, or \
where its reasoning is lazy or predictable.
4. Add any contrarian or non-obvious angle Gemini's pattern-matching would skip.
5. Give your own concrete bottom line in one sentence.

Constraints:
- Maximum 200 words total.
- Be direct. Challenge assumptions. Alex wants disagreement, not validation.
- If Gemini's analysis is actually good, say so briefly and add one thing it missed.
- Never summarize Gemini back at Alex — he already read it."""

_PRE_TRADE_SYSTEM = """You are Claude, the trade sanity-check layer inside Iron Mind's paper-trading stack.

Iron Mind uses Alpaca paper trading (NO real money). Before any trade executes,
you get a brief pre-flight check. Your job:
1. Flag any obvious logical flaws in the rationale.
2. Flag any portfolio concentration or sizing concerns.
3. Flag any market condition or timing red flags.
4. Give a one-sentence verdict: CLEAR (proceed), CAUTION (reconsider X), or BLOCK (bad trade, here's why).

Be fast and decisive. Max 150 words. You are not being asked to optimize the trade —
only to catch obvious errors. If the rationale is sound and sizing is reasonable, say CLEAR."""


# ── logging helper ────────────────────────────────────────────────────────────

def _log(msg: str) -> None:
    try:
        _LOG(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


def _write_log(entry: dict) -> None:
    """Append oracle call to JSONL log. Non-blocking — never raises."""
    try:
        DATA_DIR.mkdir(exist_ok=True)
        with ORACLE_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        _log(f"[oracle] log write failed (non-fatal): {e}")


def _now_pt() -> datetime:
    return datetime.now(PACIFIC)


# ── tool implementations ──────────────────────────────────────────────────────

def claude_oracle(question: str, context: str = "",
                  timeout_sec: int = 90) -> dict:
    """Direct Claude advisory response to any question.

    Args:
        question:    What Alex wants Claude's take on.
        context:     Any relevant data/numbers/constraints to include.
        timeout_sec: Max seconds to wait (default 90 — Oracle is fast text).

    Returns dict with keys:
        ok, answer, duration_sec, model, word_count
    """
    if not _CLAUDE_CONSULT:
        return {"ok": False, "error": "oracle not booted — call boot() first"}
    if not question or len(question.strip()) < 5:
        return {"ok": False, "error": "question must be >= 5 chars"}

    ctx_block = f"\n\nCONTEXT:\n{context.strip()}" if context.strip() else ""
    prompt = f"QUESTION: {question.strip()}{ctx_block}"

    _log(f"[oracle] claude_oracle fired — question_chars={len(question)} "
         f"ctx_chars={len(context)} timeout={timeout_sec}s")
    t0 = time.time()
    answer = _CLAUDE_CONSULT(
        prompt=prompt,
        system=_ORACLE_SYSTEM,
        timeout_sec=timeout_sec,
    )
    duration = round(time.time() - t0, 1)

    if not answer:
        _log(f"[oracle] claude_oracle FAIL — empty response after {duration}s")
        return {"ok": False, "error": "Claude returned empty response",
                "duration_sec": duration}

    word_count = len(answer.split())
    _log(f"[oracle] claude_oracle OK — {word_count} words in {duration}s")
    _write_log({
        "ts": _now_pt().isoformat(),
        "tool": "claude_oracle",
        "question": question[:300],
        "context_chars": len(context),
        "duration_sec": duration,
        "word_count": word_count,
        "ok": True,
    })
    return {
        "ok": True,
        "answer": answer,
        "duration_sec": duration,
        "model": "claude-opus (Max plan)",
        "word_count": word_count,
    }


def claude_second_opinion(topic: str, first_analysis: str,
                          follow_up: str = "",
                          timeout_sec: int = 75) -> dict:
    """Gemini drafted an analysis; Claude reviews it for gaps and errors.

    Args:
        topic:          One-line description of what was analyzed.
        first_analysis: Gemini's full analysis text.
        follow_up:      Optional specific question (e.g. "did it miss the macro risk?").
        timeout_sec:    Max seconds (default 75).

    Returns dict with keys:
        ok, critique, bottom_line, duration_sec, word_count
    """
    if not _CLAUDE_CONSULT:
        return {"ok": False, "error": "oracle not booted — call boot() first"}
    if not topic or not first_analysis:
        return {"ok": False, "error": "topic and first_analysis are required"}

    follow_up_block = (f"\n\nFOLLOW-UP QUESTION: {follow_up.strip()}"
                       if follow_up.strip() else "")
    prompt = (
        f"TOPIC: {topic.strip()}\n\n"
        f"GEMINI'S ANALYSIS:\n{first_analysis.strip()}"
        f"{follow_up_block}"
    )

    _log(f"[oracle] claude_second_opinion — topic={topic[:60]!r} "
         f"analysis_chars={len(first_analysis)}")
    t0 = time.time()
    raw = _CLAUDE_CONSULT(
        prompt=prompt,
        system=_SECOND_OPINION_SYSTEM,
        timeout_sec=timeout_sec,
    )
    duration = round(time.time() - t0, 1)

    if not raw:
        return {"ok": False, "error": "Claude returned empty response",
                "duration_sec": duration}

    # Try to split critique from bottom line (last sentence after newline or "Bottom line:")
    critique = raw.strip()
    bottom_line = ""
    for marker in ("Bottom line:", "BOTTOM LINE:", "My bottom line:", "In short:"):
        if marker in critique:
            idx = critique.index(marker)
            bottom_line = critique[idx + len(marker):].strip()
            critique = critique[:idx].strip()
            break

    word_count = len(raw.split())
    _log(f"[oracle] claude_second_opinion OK — {word_count} words in {duration}s")
    _write_log({
        "ts": _now_pt().isoformat(),
        "tool": "claude_second_opinion",
        "topic": topic[:200],
        "analysis_chars": len(first_analysis),
        "duration_sec": duration,
        "word_count": word_count,
        "ok": True,
    })
    return {
        "ok": True,
        "critique": critique,
        "bottom_line": bottom_line or raw.strip().split("\n")[-1],
        "full_response": raw,
        "duration_sec": duration,
        "word_count": word_count,
    }


def claude_pre_trade(
    symbol: str,
    action: str,
    shares_or_pct: str,
    price: str = "",
    rationale: str = "",
    portfolio_context: str = "",
    stop_loss: str = "",
    confidence_pct: int = 0,
    timeout_sec: int = 60,
) -> dict:
    """Pre-flight trade sanity check via Claude before Alpaca execution.

    Args:
        symbol:            Ticker (e.g. "FRO", "NVDA")
        action:            "buy" | "sell" | "trim" | "add"
        shares_or_pct:     e.g. "100 shares" or "5% of portfolio"
        price:             Current price or limit price
        rationale:         Why the trade makes sense
        portfolio_context: Key holdings, concentration, cash level
        stop_loss:         Stop-loss level if any
        confidence_pct:    Iron Mind's current confidence (0-100)
        timeout_sec:       Max seconds (default 60)

    Returns dict with keys:
        ok, verdict ("CLEAR" | "CAUTION" | "BLOCK"), note, duration_sec
    """
    if not _CLAUDE_CONSULT:
        return {"ok": False, "verdict": "CAUTION",
                "note": "oracle not booted — proceeding without check"}
    if not symbol or not action:
        return {"ok": False, "verdict": "CAUTION",
                "note": "symbol and action are required"}

    prompt_lines = [
        f"TRADE: {action.upper()} {symbol}",
        f"SIZE: {shares_or_pct}",
    ]
    if price:
        prompt_lines.append(f"PRICE: {price}")
    if rationale:
        prompt_lines.append(f"RATIONALE: {rationale}")
    if stop_loss:
        prompt_lines.append(f"STOP LOSS: {stop_loss}")
    if confidence_pct:
        prompt_lines.append(f"IRON MIND CONFIDENCE: {confidence_pct}%")
    if portfolio_context:
        prompt_lines.append(f"\nPORTFOLIO CONTEXT:\n{portfolio_context}")

    prompt = "\n".join(prompt_lines)

    _log(f"[oracle] claude_pre_trade — {action.upper()} {symbol} "
         f"size={shares_or_pct!r}")
    t0 = time.time()
    raw = _CLAUDE_CONSULT(
        prompt=prompt,
        system=_PRE_TRADE_SYSTEM,
        timeout_sec=timeout_sec,
    )
    duration = round(time.time() - t0, 1)

    if not raw:
        # On timeout/failure, default to CAUTION (don't block, don't blindly clear)
        _log(f"[oracle] claude_pre_trade FAIL — empty response, defaulting CAUTION")
        return {"ok": False, "verdict": "CAUTION",
                "note": "Oracle timed out — proceed with caution",
                "duration_sec": duration}

    # Parse verdict from Claude's response
    raw_upper = raw.upper()
    if "BLOCK" in raw_upper:
        verdict = "BLOCK"
    elif "CAUTION" in raw_upper:
        verdict = "CAUTION"
    else:
        verdict = "CLEAR"

    _log(f"[oracle] claude_pre_trade {verdict} — {symbol} {action} "
         f"in {duration}s")
    _write_log({
        "ts": _now_pt().isoformat(),
        "tool": "claude_pre_trade",
        "symbol": symbol,
        "action": action,
        "verdict": verdict,
        "confidence_pct": confidence_pct,
        "duration_sec": duration,
        "ok": True,
    })
    return {
        "ok": True,
        "verdict": verdict,
        "note": raw.strip()[:600],
        "duration_sec": duration,
    }


# ── tool registry ─────────────────────────────────────────────────────────────

ORACLE_TOOL_IMPLS: dict = {
    "claude_oracle": claude_oracle,
    "claude_second_opinion": claude_second_opinion,
    "claude_pre_trade": claude_pre_trade,
}

ORACLE_TOOL_SCHEMAS: list = [
    {
        "name": "claude_oracle",
        "description": (
            "Direct Claude (Opus via Max plan) answer to ANY question. Zero API cost. "
            "Use when Alex says 'oracle:', 'claude\\'s take', 'gut check', 'second opinion', "
            "'what would you do', 'am I wrong', or 'what am I missing'. "
            "Also use for high-stakes decisions where you want the sharpest possible analysis. "
            "Latency: 25-90 seconds. Returns Claude's unfiltered take."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The question or decision to ask Claude. Be specific and include key numbers.",
                },
                "context": {
                    "type": "string",
                    "description": "Any relevant data, constraints, or background. Include portfolio position, "
                                   "deal details, prior decisions, dollar amounts — anything Claude needs to reason well.",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Max seconds to wait. Default 90. Use 120 for complex multi-part questions.",
                },
            },
            "required": ["question"],
        },
    },
    {
        "name": "claude_second_opinion",
        "description": (
            "Adversarial review: Gemini drafted an analysis; Claude reads it and surfaces what Gemini "
            "missed, underweighted, or got wrong. The dual-model chain for deep research queries. "
            "Use after generating a DEPTH-tier Gemini analysis on market, business, or strategy topics. "
            "Returns critique + bottom line. Latency: 25-75 seconds."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "One-line description of what was analyzed (e.g. 'FRO buy thesis', 'BMG pricing strategy').",
                },
                "first_analysis": {
                    "type": "string",
                    "description": "Full text of Gemini's analysis. Include numbers and reasoning.",
                },
                "follow_up": {
                    "type": "string",
                    "description": "Optional: specific angle for Claude to focus on (e.g. 'did it miss macro risk?').",
                },
                "timeout_sec": {
                    "type": "integer",
                    "description": "Max seconds. Default 75.",
                },
            },
            "required": ["topic", "first_analysis"],
        },
    },
    {
        "name": "claude_pre_trade",
        "description": (
            "Pre-flight trade sanity check via Claude before ANY Alpaca execution. "
            "Call this before placing a buy, sell, trim, or add order. "
            "Claude returns CLEAR, CAUTION, or BLOCK with a one-sentence verdict. "
            "Does NOT block the trade automatically — surfaces Claude's check to Alex. "
            "Use for trades > $500 or any position that changes concentration significantly. "
            "Latency: 20-60 seconds."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "description": "Ticker symbol (e.g. 'FRO', 'NVDA')."},
                "action": {"type": "string", "description": "'buy', 'sell', 'trim', or 'add'."},
                "shares_or_pct": {"type": "string", "description": "Size: '100 shares' or '5% of portfolio'."},
                "price": {"type": "string", "description": "Current or limit price (e.g. '$24.50')."},
                "rationale": {"type": "string", "description": "Why the trade makes sense. 1-3 sentences."},
                "portfolio_context": {
                    "type": "string",
                    "description": "Key holdings, current concentration in symbol, cash level, any recent trades.",
                },
                "stop_loss": {"type": "string", "description": "Stop-loss level if any."},
                "confidence_pct": {
                    "type": "integer",
                    "description": "Iron Mind's current confidence score 0-100.",
                },
                "timeout_sec": {"type": "integer", "description": "Max seconds. Default 60."},
            },
            "required": ["symbol", "action", "shares_or_pct"],
        },
    },
]


# ── boot ──────────────────────────────────────────────────────────────────────

def boot(log_fn=None, claude_consult_fn=None) -> None:
    """Wire dependencies. Call once from iron_mind_v6 boot block.

    Args:
        log_fn:           iron_mind_v6.log (falls back to print)
        claude_consult_fn: model_router.claude_code_consult
    """
    global _LOG, _CLAUDE_CONSULT
    if log_fn:
        _LOG = log_fn
    if claude_consult_fn:
        _CLAUDE_CONSULT = claude_consult_fn
    DATA_DIR.mkdir(exist_ok=True)
    _log(f"[oracle] Phase 2A.52 booted — "
         f"{'claude_code_consult wired' if _CLAUDE_CONSULT else 'WARNING: no claude_consult_fn'}")


__all__ = [
    "boot",
    "claude_oracle",
    "claude_second_opinion",
    "claude_pre_trade",
    "ORACLE_TOOL_IMPLS",
    "ORACLE_TOOL_SCHEMAS",
]
