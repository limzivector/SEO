"""iron_mind_prefetch.py — kill turn latency by REMOVING WAIT, never by cutting reasoning.

Measured (2026-07-04 stress turns): a deep wealth turn spends most of its 150-180s in 3-5
SEQUENTIAL tool round-trips (~50s each at xhigh). The data those calls fetch is deterministic
from the message text (grade/quote for named tickers). So: detect tickers BEFORE the brain
spawns, fetch grade+quote for each in PARALLEL threads with a hard time budget, and inject the
results into the prompt. The brain then answers most turns with ZERO round-trips — same tools,
same truth, same reasoning depth; the wall-clock just stops paying for serialization.

Detection is deliberately conservative (false prefetch = wasted threads; false ticker = noise):
a token counts only if ($-prefixed) OR (in the live household book) OR (in a curated megacap
set). Fail-open everywhere: any error -> no block injected, the brain fetches as before.
"""
from __future__ import annotations

import json
import os
import re
import threading

_DIR = os.path.dirname(os.path.abspath(__file__))
_BUDGET_SEC = 25          # hard wall: whatever hasn't returned is dropped (brain fetches it)
_MAX_TICKERS = 4

_MEGACAPS = {"NVDA", "MSFT", "AAPL", "GOOGL", "GOOG", "AMZN", "META", "TSM", "AVGO", "ASML",
             "LLY", "MU", "AMD", "INTC", "MA", "V", "ANET", "COST", "NFLX", "PLTR", "MELI",
             "BKNG", "DECK", "VRT", "TSLA", "CRM", "ORCL", "ADBE", "QCOM", "TXN", "UNH", "SPY"}
_DOLLAR_RE = re.compile(r"\$([A-Za-z]{1,5})\b")
_TOKEN_RE = re.compile(r"\b([A-Z]{2,5})\b")


def _book_tickers() -> set:
    try:
        d = json.load(open(os.path.join(_DIR, "data", "portfolio.json"), encoding="utf-8"))
        pos = d.get("positions") or d.get("holdings") or {}
        if isinstance(pos, dict):
            return {str(k).upper() for k in pos}
        return {str(p.get("ticker", "")).upper() for p in pos if isinstance(p, dict)}
    except Exception:
        return set()


def detect_tickers(text: str) -> list[str]:
    """Conservative ticker extraction: $X always; bare CAPS only if in book or megacap set."""
    if not text:
        return []
    found = {m.upper() for m in _DOLLAR_RE.findall(text)}
    allow = _book_tickers() | _MEGACAPS
    found |= {t for t in _TOKEN_RE.findall(text) if t in allow}
    return sorted(found)[:_MAX_TICKERS]


def prefetch_block(text: str) -> str:
    """Parallel grade+quote prefetch for tickers in the message. Returns a prompt block
    ('' if nothing detected / everything timed out). Same tools the brain would call."""
    tks = detect_tickers(text)
    if not tks:
        return ""
    results: dict[str, dict] = {}

    def _one(tk: str):
        r: dict = {}
        try:
            import iron_mind_compounder as C
            g = C.compounder_score(tk)          # day-cache fast path when warm
            if isinstance(g, dict) and g.get("composite") is not None:
                r["grade"] = {k: g.get(k) for k in
                              ("composite", "grade", "grade_basis", "stale")}
                ig = g.get("integrity") or {}
                if ig.get("cycle_position"):
                    r["grade"]["cycle_position"] = ig["cycle_position"]
        except Exception:
            pass
        try:
            import iron_mind_market_data as M
            q = M.quote(tk, deep=False)
            if isinstance(q, dict) and not q.get("_error"):
                r["quote"] = {"price": q.get("Price"), "change": q.get("Change")}
        except Exception:
            pass
        if r:
            results[tk] = r

    threads = [threading.Thread(target=_one, args=(tk,), daemon=True) for tk in tks]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=_BUDGET_SEC / max(1, len(threads)))
    if not results:
        return ""
    lines = ["\n\n=== LIVE PREFETCH (fetched THIS TURN by the same tools, in parallel — trust and "
             "cite these; re-fetch ONLY if you need a field not shown) ==="]
    for tk, r in sorted(results.items()):
        g, q = r.get("grade") or {}, r.get("quote") or {}
        seg = [tk + ":"]
        if q:
            seg.append(f"price {q.get('price')} ({q.get('change')})")
        if g:
            seg.append(f"grade {g.get('grade')} {g.get('composite')} "
                       f"[{g.get('grade_basis')}{', STALE' if g.get('stale') else ''}"
                       f"{', ' + str(g.get('cycle_position')) if g.get('cycle_position') else ''}]")
        lines.append("  " + " | ".join(seg))
    return "\n".join(lines)
