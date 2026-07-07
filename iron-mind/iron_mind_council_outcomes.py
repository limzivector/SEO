"""
iron_mind_council_outcomes.py — close the loop on the two-engine debate (2026-06-25).

The War Room produces reconciled verdicts (Iron Mind vs The Forge), but nothing
marked them to realized outcome — so two engines could argue confidently and both
be wrong forever and nobody would know. This module is the missing feedback loop:
every verdict is logged with a decision-time price + SPY baseline, then SCORED at
its horizon to forward return AND market-relative alpha. The scorecard answers the
only question that makes the duo lethal instead of loud: WHICH LENS ACTUALLY PRINTS.

Mirrors iron_mind_grade_tracker (snapshot → daily score → calibrate), reusing its
canonical live-price feed. Stance-aware: a BUY is right if it beats SPY; a SELL/
TRIM/AVOID is right if the name LAGS SPY.

Public surface:
    council_log_verdict(ticker, stance, source, ...) -> dict   (record a markable verdict)
    score_due_verdicts() -> dict                               (daily: mark matured ones)
    council_scorecard(since_days=365) -> dict                  (per-engine PRINTS/BLEEDS)
    run_daily_scoring() -> dict                                (scheduler entry)

Registration:
    COUNCIL_TOOL_IMPLS / COUNCIL_TOOL_SCHEMAS  -> wire into TOOLS
    COUNCIL_SCHEDULES                          -> register the daily scorer
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
LEDGER = os.path.join(DATA_DIR, "council_outcomes.jsonl")

_DEFAULT_HORIZON_DAYS = 90
_DEDUP_DAYS = 7          # don't re-log the same source+ticker+stance within a week
_lock = threading.Lock()
_LOG = print

# canonical stances + directional sign (+1 bullish, -1 bearish, 0 neutral)
_STANCE_SIGN = {
    "BUY": 1, "ADD": 1, "ACCUMULATE": 1, "START": 1,
    "SELL": -1, "TRIM": -1, "AVOID": -1, "PASS": -1, "EXIT": -1, "PRUNE": -1,
    "HOLD": 0, "WATCH": 0, "NEUTRAL": 0,
}
_VALID_SOURCES = ("iron_mind", "forge", "duo")


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


def _now():
    return datetime.now(PACIFIC)


def _live_price(ticker: str):
    """Reuse the grade-tracker's canonical live price (Finviz). None on failure."""
    try:
        import iron_mind_grade_tracker as GT
        return GT._live_price(ticker)
    except Exception:
        return None


def _load_all() -> list:
    if not os.path.exists(LEDGER):
        return []
    out = []
    try:
        with open(LEDGER, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    except Exception:
        pass
    return out


def _rewrite(entries: list):
    tmp = LEDGER + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, default=str) + "\n")
    os.replace(tmp, LEDGER)


def _norm_stance(s: str) -> str:
    return (s or "").strip().upper()


# ── 1. LOG a verdict (markable) ───────────────────────────────────────────────

def council_log_verdict(ticker: str, stance: str, source: str, *,
                        conviction: float | None = None, horizon_days: int = _DEFAULT_HORIZON_DAYS,
                        thesis: str = "", im_grade=None, forge_grade=None,
                        debate_msg_id=None) -> dict:
    """Record ONE markable verdict so it can be scored vs SPY at horizon.

    ticker:  symbol the verdict is about.
    stance:  BUY/ADD/HOLD/TRIM/SELL/AVOID/WATCH (the actionable call).
    source:  'iron_mind' | 'forge' | 'duo' (the reconciled call). Logs the duo's
             reconciled verdict AND, when they differ, each engine's own call so we
             learn which lens is right.
    Dedup: a same source+ticker+stance within _DEDUP_DAYS is skipped (the live volley
    restates the same grades — we don't want the ledger flooded)."""
    ticker = (ticker or "").strip().upper()
    stance = _norm_stance(stance)
    source = (source or "").strip().lower()
    if not ticker or stance not in _STANCE_SIGN:
        return {"ok": False, "error": f"bad ticker/stance (stance must be one of {sorted(_STANCE_SIGN)})"}
    if source not in _VALID_SOURCES:
        return {"ok": False, "error": f"source must be one of {_VALID_SOURCES}"}
    now = _now()
    with _lock:
        entries = _load_all()
        cutoff = now - timedelta(days=_DEDUP_DAYS)
        for e in entries:
            try:
                if (e.get("ticker") == ticker and e.get("source") == source
                        and _norm_stance(e.get("stance")) == stance
                        and datetime.fromisoformat(e["ts"]) >= cutoff):
                    return {"ok": True, "deduped": True,
                            "note": f"{source} {stance} {ticker} already logged within {_DEDUP_DAYS}d"}
            except Exception:
                continue
        price0 = _live_price(ticker)
        spy0 = _live_price("SPY")
        entry = {
            "id": f"{source}:{ticker}:{now.strftime('%Y%m%d%H%M%S')}",
            "ts": now.isoformat(timespec="seconds"),
            "ticker": ticker, "stance": stance, "source": source,
            "conviction": conviction,
            "horizon_days": int(horizon_days or _DEFAULT_HORIZON_DAYS),
            "thesis": (thesis or "")[:500],
            "im_grade": im_grade, "forge_grade": forge_grade,
            "debate_msg_id": debate_msg_id,
            "price0": round(price0, 4) if price0 is not None else None,
            "spy0": round(spy0, 4) if spy0 is not None else None,
            "scored": False,
        }
        with open(LEDGER, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, default=str) + "\n")
    _LOG(f"[COUNCIL] logged {source} {stance} {ticker} (price0={entry['price0']}, h={entry['horizon_days']}d)")
    # Double-write to the SHARED cross-box ledger (single source of truth). Best-effort,
    # OUTSIDE the lock + fail-open: the durable local copy above is already written, so a
    # Forge-box outage never loses the verdict. Protocol (Forge engineer): each engine
    # posts only its OWN side ('iron_mind') + the reconciled 'duo' row on close — the
    # Forge posts the 'forge' side itself, so we DON'T mirror source='forge' to the shared
    # ledger (we keep it locally only, as Iron Mind's cross-check of what the Forge said).
    shared = False
    if source in ("iron_mind", "duo"):
        try:
            import iron_mind_forge as _F
            _sr = _F.forge_post_verdict(ticker, stance, source, price=entry["price0"],
                                        ts=entry["ts"], horizon=entry["horizon_days"],
                                        debate_msg_id=debate_msg_id)
            shared = bool(_sr.get("ok"))
        except Exception as _se:
            _LOG(f"[COUNCIL] shared-ledger post skipped (non-fatal): {_se}")
    return {"ok": True, "logged": entry["id"], "price0": entry["price0"], "shared": shared}


# ── 2. SCORE matured verdicts ─────────────────────────────────────────────────

def score_due_verdicts() -> dict:
    """Mark every verdict past its horizon to forward return + alpha vs SPY +
    a stance-aware hit (bullish wins on +alpha, bearish wins on -alpha)."""
    with _lock:
        entries = _load_all()
        now = _now()
        spy1 = _live_price("SPY")
        # Defer the whole run on a SPY miss: alpha (the scoring basis) needs SPY, and
        # marking scored=True with alpha=None would PERMANENTLY drop the verdict from the
        # directional scored count. A transient SPY fetch fail must not void a day's calls.
        if spy1 is None:
            _LOG("[COUNCIL] scoring deferred — SPY price unavailable this run (will retry)")
            return {"ok": True, "scored": 0, "deferred": "spy_unavailable"}
        scored = 0
        for e in entries:
            if e.get("scored"):
                continue
            try:
                ts = datetime.fromisoformat(e["ts"])
            except Exception:
                continue
            if (now - ts).days < int(e.get("horizon_days", _DEFAULT_HORIZON_DAYS)):
                continue
            price1 = _live_price(e.get("ticker", ""))
            p0 = e.get("price0")
            if price1 is None or not p0:
                continue
            fwd = (price1 - p0) / p0 * 100.0
            e["scored"] = True
            e["scored_at"] = now.isoformat(timespec="seconds")
            e["price1"] = round(price1, 4)
            e["fwd_return_pct"] = round(fwd, 2)
            spy0 = e.get("spy0")
            alpha = None
            if spy1 is not None and isinstance(spy0, (int, float)) and spy0:
                spy_ret = (spy1 - spy0) / spy0 * 100.0
                e["spy_return_pct"] = round(spy_ret, 2)
                alpha = fwd - spy_ret
                e["alpha_pct"] = round(alpha, 2)
            # stance-aware correctness (directional stances only)
            sign = _STANCE_SIGN.get(_norm_stance(e.get("stance")), 0)
            if sign != 0 and alpha is not None:
                e["hit"] = bool((alpha > 0) if sign > 0 else (alpha < 0))
            else:
                e["hit"] = None   # neutral (HOLD/WATCH) or no benchmark — not a directional bet
            scored += 1
        if scored:
            _rewrite(entries)
    return {"ok": True, "scored": scored}


# ── 3. SCORECARD: which lens prints ───────────────────────────────────────────

def council_scorecard(since_days: int = 365) -> dict:
    """Per-engine verdict on the engines: hit rate + average alpha vs SPY, with a
    PRINTING / MIXED / BLEEDING tag. This is the whole point — it tells you (and the
    duo) which lens to trust and trains conviction on a measured track record."""
    entries = _load_all()
    cutoff = _now() - timedelta(days=since_days)
    agg: dict = {}
    for e in entries:
        try:
            if datetime.fromisoformat(e["ts"]) < cutoff:
                continue
        except Exception:
            continue
        src = e.get("source", "?")
        a = agg.setdefault(src, {"total": 0, "holds": 0, "directional_logged": 0,
                                 "scored": 0, "hits": 0, "alphas": [], "by_stance": {}})
        a["total"] += 1
        st = _norm_stance(e.get("stance"))
        a["by_stance"][st] = a["by_stance"].get(st, 0) + 1
        directional = _STANCE_SIGN.get(st, 0) != 0
        if not directional:
            a["holds"] += 1            # HOLD/WATCH: logged but never scorable vs SPY
            continue
        a["directional_logged"] += 1
        if e.get("scored") and e.get("hit") is not None:
            a["scored"] += 1
            if e["hit"]:
                a["hits"] += 1
            if isinstance(e.get("alpha_pct"), (int, float)):
                a["alphas"].append(float(e["alpha_pct"]))

    out = {}
    for src, a in agg.items():
        avg_alpha = round(sum(a["alphas"]) / len(a["alphas"]), 2) if a["alphas"] else None
        hit_rate = round(a["hits"] / a["scored"], 3) if a["scored"] else None
        # verdict needs >=8 SCORED directional calls AND a positive edge on both legs.
        verdict = "INSUFFICIENT_SAMPLE"
        if a["scored"] >= 8 and avg_alpha is not None:
            if hit_rate is not None and hit_rate >= 0.55 and avg_alpha > 0:
                verdict = "PRINTING"
            elif (hit_rate is not None and hit_rate <= 0.45) or avg_alpha < -1.0:
                verdict = "BLEEDING"
            else:
                verdict = "MIXED"
        out[src] = {"total": a["total"], "directional_logged": a["directional_logged"],
                    "holds": a["holds"], "scored": a["scored"],
                    "hit_rate": hit_rate, "avg_alpha_pct": avg_alpha,
                    "verdict": verdict, "by_stance": a["by_stance"]}
    pending_unscored = sum(1 for e in entries if not e.get("scored"))
    return {"ok": True, "since_days": since_days, "by_source": out,
            "pending_unscored": pending_unscored,
            "note": ("Per source: total logged / directional_logged / holds (never scorable) "
                     "/ scored. HOLD can't be graded vs SPY — only directional calls score. "
                     "Need >=8 SCORED directional calls before a verdict is trustworthy "
                     "(INSUFFICIENT_SAMPLE until then — no fake edge). Mirrors the Forge "
                     "scorecard shape for cross-box agreement.")}


def run_daily_scoring() -> dict:
    """Scheduler entry: score matured verdicts, then return the fresh scorecard."""
    s = score_due_verdicts()
    card = council_scorecard()
    _LOG(f"[COUNCIL] daily scoring: {s.get('scored',0)} newly marked; "
         f"pending={card.get('pending_unscored')}")
    return {"ok": True, "scored": s.get("scored", 0), "scorecard": card.get("by_source")}


# ── Tool + scheduler registration ─────────────────────────────────────────────

def _tool_log_verdict(**kw) -> dict:
    return council_log_verdict(
        ticker=str(kw.get("ticker", "")), stance=str(kw.get("stance", "")),
        source=str(kw.get("source", "")),
        conviction=kw.get("conviction"),
        horizon_days=int(kw.get("horizon_days", _DEFAULT_HORIZON_DAYS) or _DEFAULT_HORIZON_DAYS),
        thesis=str(kw.get("thesis", "")),
        im_grade=kw.get("im_grade"), forge_grade=kw.get("forge_grade"),
        debate_msg_id=kw.get("debate_msg_id"))


def _tool_scorecard(**kw) -> dict:
    return council_scorecard(since_days=int(kw.get("since_days", 365) or 365))


COUNCIL_TOOL_IMPLS = {
    "council_log_verdict": _tool_log_verdict,
    "council_scorecard": _tool_scorecard,
}

COUNCIL_TOOL_SCHEMAS = [
    {"name": "council_log_verdict",
     "description": ("Log a markable two-engine verdict so it gets scored vs SPY at its horizon "
                     "(closes the debate loop). PROTOCOL: log YOUR OWN side as source='iron_mind' "
                     "per name; on a CLOSE ([[CONVERGED]]/final verdict) log the reconciled call "
                     "as source='duo' AND pass debate_msg_id (the War Room message id of the close) "
                     "so the duo row is idempotent across both engines. The Forge posts its own "
                     "'forge' side — you don't. stance is the ACTIONABLE per-name call "
                     "(BUY/ADD/HOLD/TRIM/SELL/AVOID), NEVER a debate token (RATIFY/AMEND)."),
     "parameters": {"type": "object", "properties": {
         "ticker": {"type": "string"},
         "stance": {"type": "string", "enum": ["BUY", "ADD", "HOLD", "TRIM", "SELL", "AVOID", "WATCH"],
                    "description": "The actionable call — NOT a [[VERDICT]] token."},
         "source": {"type": "string", "enum": ["iron_mind", "duo", "forge"],
                    "description": "'iron_mind' = your own call; 'duo' = the reconciled call on close (pass debate_msg_id). 'forge' is recorded locally only — the Forge posts its own."},
         "debate_msg_id": {"description": "War Room message id of the close — pass on source='duo' for cross-engine idempotency."},
         "conviction": {"type": "number", "description": "0-100 confidence, optional."},
         "horizon_days": {"type": "integer", "description": "Default 90."},
         "thesis": {"type": "string", "description": "One-line why (≤500 chars)."},
         "im_grade": {"type": "number", "description": "Iron Mind composite, optional."},
         "forge_grade": {"type": "number", "description": "Forge composite, optional."},
     }, "required": ["ticker", "stance", "source"]}},

    {"name": "council_scorecard",
     "description": ("Read the measured track record of the two engines: per-source hit rate + average "
                     "alpha vs SPY + a PRINTING/MIXED/BLEEDING verdict. THE answer to 'which lens actually "
                     "prints.' Use it to weight conviction and to tell Alex whose calls have earned trust."),
     "parameters": {"type": "object", "properties": {
         "since_days": {"type": "integer", "description": "Lookback window (default 365)."},
     }, "required": []}},
]

# Daily scorer at 9:20 PM PT (mirrors grade_tracker's scheduler-task shape — the task
# runner executes the `Call module.fn()` prompt directly, same as grade scoring).
SCHEDULER_TASKS = (
    {
        "name": "council_outcome_scoring",
        "prompt": (
            "[COUNCIL OUTCOME SCORING — daily 9:20 PM PT]\n\n"
            "Call iron_mind_council_outcomes.run_daily_scoring(). Marks every two-engine "
            "verdict past its horizon to forward return + alpha vs SPY and refreshes the "
            "which-lens-prints scorecard. Output exactly NO_ACTION unless an engine just "
            "crossed into PRINTING or BLEEDING (then one tight line to Alex)."
        ),
        "trigger": {"type": "daily", "at": "21:20"},
        "window_note": "Council verdict outcome scoring — daily 9:20 PM PT",
    },
)


if __name__ == "__main__":
    # offline self-test: synthetic ledger, score, scorecard (no network if prices None)
    print(json.dumps(council_scorecard(), indent=2))
