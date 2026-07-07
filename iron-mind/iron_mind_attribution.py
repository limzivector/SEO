"""
iron_mind_attribution.py — SIGNAL ATTRIBUTION & DECISION INTELLIGENCE

The blind spot that's unacceptable for a LIVE fund: eleven engines fire signals, and
not one was measured against realized dollars. This closes it. Every recommendation
from every live module is tagged with a decision ID, marked to the forward P&L of the
actual book (alpha vs SPY), and attributed by SOURCE so we finally see which engines
print and which bleed.

THE STANCE TRICK (what makes cross-module attribution correct):
Every signal has a stance — we wanted the name UP (long: edge pick, quality add) or
DOWN (avoid: a falling knife we passed, a dip Bunker Mode throttled). Edge-contribution
= alpha if long, −alpha if avoid. So a correctly-avoided name that craters scores
POSITIVE, exactly like a long that rips. One comparable axis: positive edge-contribution
always means the signal was RIGHT, in basis points, net of the market.

CONSOLIDATION:
The five legacy learning logs (decisions, episodes, calibration, performance,
grade_outcomes) are unified into one normalized read via consolidated_view(). The
P&L-bearing scorecard draws from the new attribution ledger + grade_outcomes (the two
logs with realized alpha); the process logs are surfaced for completeness but flagged
non-P&L.

ADVISORY / read-only: it records and measures. It places no orders and changes no
trade authority.

Public API
==========
  configure(finance_module, log_fn)
  record(source, ticker, stance, ...) -> id          # tag a decision
  record_override(ticker, im_reco, alex_action, ...) -> id
  score_due() -> dict                                 # mark to forward P&L
  signal_scorecard(since_days=365) -> dict            # the P&L breakdown by source
  consolidated_view(...) -> dict                      # unified read of all 6 logs
  run_daily_scoring() -> dict                         # SCHEDULER entry
  ATTRIBUTION_TOOL_IMPLS / ATTRIBUTION_TOOL_SCHEMAS / SCHEDULER_TASK
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
ATTR_LOG = os.path.join(DATA_DIR, "attribution.jsonl")
_BEARISH_COMPOSITE = 50.0   # grade composite below this = an "avoid" stance (D/F family)

# Legacy logs to consolidate (single source of truth = the union view).
_LEGACY_LOGS = {
    "decisions":      "decisions.jsonl",
    "episodes":       "episodes.jsonl",
    "calibration":    "calibration.jsonl",
    "performance":    "performance.jsonl",
    "grade_outcomes": "grade_outcomes.jsonl",
}

_DEFAULT_HORIZON = 90
_LONG_STANCES = {"long", "add", "buy", "hold", "accumulate", "start"}
# Bearish synonyms MUST be complete: an unlisted bearish call falls through to the
# "long" default and gets +alpha for a name it correctly avoided (scoring a right call
# as BLEEDING). Cover the full set.
_AVOID_STANCES = {"avoid", "throttle", "suppress", "trim", "sell", "hedge",
                  "exit", "prune", "reduce", "short", "pass", "bearish", "underweight"}

FIN = None
_LOG: Callable = lambda *_a, **_kw: None


def configure(*, finance_module=None, log_fn=None):
    global FIN, _LOG
    if finance_module is not None:
        FIN = finance_module
    if log_fn is not None:
        _LOG = log_fn


# ── log io ────────────────────────────────────────────────────────────────────
def _now() -> datetime:
    return datetime.now(PACIFIC)


def _read_jsonl(path: str) -> list[dict]:
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
    except FileNotFoundError:
        pass
    return out


def _append(entry: dict) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(ATTR_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        _LOG(f"[ATTRIB] append failed: {e}")


def _rewrite(entries: list[dict]) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = ATTR_LOG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp, ATTR_LOG)
    except Exception as e:
        _LOG(f"[ATTRIB] rewrite failed: {e}")


def _live_price(ticker: str) -> float | None:
    if not ticker:
        return None
    # Prefer the injected finance module; fall back to a lazy import so the deterministic
    # scorer works from ANY process (e.g. the trader cycle) whether or not configure() ran.
    fin = FIN
    if fin is None:
        try:
            import iron_mind_finance as fin   # type: ignore
        except Exception:
            return None
    try:
        q = fin.finviz_quote(ticker) or {}
        p = q.get("Price")
        if p in (None, "", "-"):
            return None
        return float(str(p).replace(",", "").replace("$", ""))
    except Exception:
        return None


def _norm_stance(stance: str) -> str:
    s = (stance or "").lower().strip()
    if s in _LONG_STANCES:
        return "long"
    if s in _AVOID_STANCES:
        return "avoid"
    return "long"  # default: we wanted it to work out


# ── 1. record a tagged decision ───────────────────────────────────────────────
def record(source: str, ticker: str, stance: str = "long", *,
           horizon_days: int = _DEFAULT_HORIZON, rationale: str = "",
           price0: float | None = None, meta: dict | None = None,
           dedup_days: int = 5) -> str | None:
    """Tag a module recommendation as an attributed decision. Auto-captures live
    price0 + SPY ref if not given. Deduped per (source,ticker) within dedup_days so a
    daily scan doesn't log the same standing signal repeatedly. Returns the id (or
    None if deduped/incomplete)."""
    ticker = (ticker or "").upper().strip()
    if not source or not ticker:
        return None
    now = _now()
    # dedup
    cutoff = now - timedelta(days=dedup_days)
    for e in _read_jsonl(ATTR_LOG):
        if e.get("source") == source and e.get("ticker") == ticker:
            try:
                if datetime.fromisoformat(e["ts"]) >= cutoff:
                    return None
            except Exception:
                continue
    if price0 is None:
        price0 = _live_price(ticker)
    if price0 is None:
        return None
    spy0 = _live_price("SPY")
    eid = f"{source}-{ticker}-{now.strftime('%Y%m%d%H%M%S')}"
    _append({
        "id": eid, "ts": now.isoformat(timespec="seconds"),
        "source": source, "ticker": ticker, "stance": _norm_stance(stance),
        "horizon_days": int(horizon_days), "rationale": rationale[:300],
        "price0": round(float(price0), 4),
        "spy0": round(spy0, 4) if spy0 is not None else None,
        "meta": meta or {}, "scored": False,
    })
    return eid


def record_override(ticker: str, im_reco: str, alex_action: str, *,
                    horizon_days: int = _DEFAULT_HORIZON, rationale: str = "") -> str | None:
    """Log when Alex's action DIVERGES from Iron Mind's recommendation. Stance is set
    so positive edge-contribution = the override HELPED: if Alex was more bullish than
    IM (override='long') we want the name up; if he overrode a buy into a pass
    (override='avoid') we want it down."""
    bull = any(w in (alex_action or "").lower() for w in ("buy", "add", "hold", "more", "keep"))
    stance = "long" if bull else "avoid"
    return record("manual_override", ticker, stance, horizon_days=horizon_days,
                  rationale=(rationale or f"IM:{im_reco} -> Alex:{alex_action}")[:300],
                  meta={"im_reco": im_reco, "alex_action": alex_action}, dedup_days=0)


# ── 2. mark to forward P&L ──────────────────────────────────────────────────────
def score_due() -> dict:
    entries = _read_jsonl(ATTR_LOG)
    now = _now()
    spy1 = _live_price("SPY")
    scored = 0
    for e in entries:
        if e.get("scored"):
            continue
        try:
            ts = datetime.fromisoformat(e["ts"])
        except Exception:
            continue
        if (now - ts).days < int(e.get("horizon_days", _DEFAULT_HORIZON)):
            continue
        p1 = _live_price(e.get("ticker", ""))
        if p1 is None or not e.get("price0"):
            continue
        fwd = (p1 - e["price0"]) / e["price0"] * 100.0
        e["scored"] = True
        e["scored_at"] = now.isoformat(timespec="seconds")
        e["price1"] = round(p1, 4)
        e["fwd_return_pct"] = round(fwd, 2)
        spy0 = e.get("spy0")
        if spy1 is not None and isinstance(spy0, (int, float)) and spy0:
            spy_ret = (spy1 - spy0) / spy0 * 100.0
            e["spy_return_pct"] = round(spy_ret, 2)
            e["alpha_pct"] = round(fwd - spy_ret, 2)
        # edge-contribution: positive = the signal was RIGHT (stance-aware)
        base = e.get("alpha_pct", e["fwd_return_pct"])
        e["edge_contribution_pct"] = round(base if e.get("stance") == "long" else -base, 2)
        scored += 1
    if scored:
        _rewrite(entries)
    return {"ok": True, "scored": scored}


# ── 3. the scorecard ────────────────────────────────────────────────────────────
def _grade_outcome_rows(since_cutoff) -> list[dict]:
    """Pull scored grade_outcomes as attribution rows (source split by grade_basis so
    the Cyclical Override is measurable as its own lane)."""
    rows = []
    for e in _read_jsonl(os.path.join(DATA_DIR, _LEGACY_LOGS["grade_outcomes"])):
        if not e.get("scored") or "fwd_return_pct" not in e:
            continue
        try:
            if datetime.fromisoformat(e["ts"]) < since_cutoff:
                continue
        except Exception:
            continue
        basis = e.get("grade_basis")
        src = "cyclical_override" if basis == "cyclical_forward" else "compounder_grade"
        alpha = e.get("alpha_pct")
        contrib = alpha if alpha is not None else e["fwd_return_pct"]
        # Stance from the grade: a low/bearish grade (composite < 50, i.e. D/F) is an
        # "avoid" call -- if that name then craters, the grade was RIGHT, so its edge is
        # POSITIVE. Hardcoding stance="long" penalized the grade engine for its correct
        # bearish calls and made the scorecard read it as bleeding when it was printing.
        comp = e.get("composite")
        stance = "avoid" if (isinstance(comp, (int, float)) and comp < _BEARISH_COMPOSITE) else "long"
        signed = contrib if stance == "long" else (-contrib if contrib is not None else None)
        rows.append({"source": src, "ticker": e.get("ticker"), "stance": stance,
                     "edge_contribution_pct": signed, "horizon_days": e.get("horizon_days", 90),
                     "alpha_pct": alpha, "fwd_return_pct": e["fwd_return_pct"]})
    return rows


def signal_scorecard(since_days: int = 365) -> dict:
    """Realized P&L breakdown by SOURCE. Each source: n scored, avg edge-contribution
    (stance-aware alpha), hit rate, total. Verdict per source: PRINTING / building /
    BLEEDING. This is the answer to 'which engines make money'."""
    cutoff = _now() - timedelta(days=since_days)
    rows: list[dict] = []
    for e in _read_jsonl(ATTR_LOG):
        if not e.get("scored") or "edge_contribution_pct" not in e:
            continue
        try:
            if datetime.fromisoformat(e["ts"]) < cutoff:
                continue
        except Exception:
            continue
        rows.append(e)
    rows += _grade_outcome_rows(cutoff)

    by_source: dict[str, list[dict]] = {}
    for r in rows:
        by_source.setdefault(r["source"], []).append(r)

    scorecard = []
    for src, rs in sorted(by_source.items(), key=lambda kv: -len(kv[1])):
        contribs = [float(r["edge_contribution_pct"]) for r in rs
                    if isinstance(r.get("edge_contribution_pct"), (int, float))]
        if not contribs:
            continue
        n = len(contribs)
        avg = sum(contribs) / n
        wins = sum(1 for c in contribs if c > 0)
        if n >= 8 and avg >= 2.0:
            verdict = "PRINTING"
        elif n >= 8 and avg <= -2.0:
            verdict = "BLEEDING"
        elif n < 8:
            verdict = "building (thin sample)"
        else:
            verdict = "neutral"
        # typical horizon for this source (tactical 30d vs core 90d lane)
        horizons = [int(r.get("horizon_days", 90)) for r in rs if r.get("horizon_days")]
        horizon = max(set(horizons), key=horizons.count) if horizons else 90
        scorecard.append({
            "source": src, "n": n, "horizon_days": horizon,
            "avg_edge_contribution_pct": round(avg, 2),
            "total_edge_contribution_pct": round(sum(contribs), 1),
            "hit_rate_pct": round(wins / n * 100, 1),
            "verdict": verdict,
        })

    scorecard.sort(key=lambda s: -s["avg_edge_contribution_pct"])
    total_scored = sum(s["n"] for s in scorecard)
    return {"ok": True, "since_days": since_days, "total_scored": total_scored,
            "by_source": scorecard,
            "pending": sum(1 for e in _read_jsonl(ATTR_LOG) if not e.get("scored"))}


def signal_scorecard_report() -> dict:
    sc = signal_scorecard()
    lines = [f"Signal scorecard ({sc['total_scored']} scored decisions, "
             f"{sc['pending']} pending): which engines print."]
    if not sc["by_source"]:
        lines.append("  No scored decisions yet — engines are recording live; alpha "
                     "marks in once the first horizons (90d) mature.")
    for s in sc["by_source"]:
        lines.append(f"  {s['source']}: {s['avg_edge_contribution_pct']:+.1f}% avg edge "
                     f"(n={s['n']}, win {s['hit_rate_pct']:.0f}%) — {s['verdict']}")
    sc["summary"] = "\n".join(lines)
    return sc


# ── 4. consolidated view (unify the 5 legacy logs + the ledger) ──────────────────
def consolidated_view(since_days: int = 365, limit: int = 500) -> dict:
    """One normalized read across all six learning logs — the single source of truth.
    Flags which rows carry realized P&L (attribution + grade_outcomes) vs which are
    process logs (decisions/episodes/calibration/performance)."""
    cutoff = _now() - timedelta(days=since_days)
    norm: list[dict] = []

    def _ts_ok(ts):
        try:
            return datetime.fromisoformat(ts) >= cutoff
        except Exception:
            return True

    for e in _read_jsonl(ATTR_LOG):
        if _ts_ok(e.get("ts", "")):
            norm.append({"log": "attribution", "source": e.get("source"),
                         "ts": e.get("ts"), "ref": e.get("ticker"),
                         "has_pnl": e.get("scored", False),
                         "alpha_pct": e.get("alpha_pct"),
                         "edge_contribution_pct": e.get("edge_contribution_pct")})
    for e in _read_jsonl(os.path.join(DATA_DIR, _LEGACY_LOGS["grade_outcomes"])):
        if _ts_ok(e.get("ts", "")):
            norm.append({"log": "grade_outcomes", "source": "compounder_grade",
                         "ts": e.get("ts"), "ref": e.get("ticker"),
                         "has_pnl": e.get("scored", False), "alpha_pct": e.get("alpha_pct")})
    for log_key in ("decisions", "episodes", "calibration", "performance"):
        for e in _read_jsonl(os.path.join(DATA_DIR, _LEGACY_LOGS[log_key])):
            ts = e.get("ts") or e.get("logged_at") or e.get("created") or ""
            if _ts_ok(ts):
                norm.append({"log": log_key, "source": log_key, "ts": ts,
                             "ref": (e.get("ticker") or e.get("question")
                                     or e.get("claim") or e.get("context") or "")[:80]
                             if isinstance(e.get("ticker") or e.get("question")
                                           or e.get("claim") or e.get("context"), str) else "",
                             "has_pnl": False})
    norm.sort(key=lambda r: r.get("ts", ""), reverse=True)
    counts: dict[str, int] = {}
    for r in norm:
        counts[r["log"]] = counts.get(r["log"], 0) + 1
    return {"ok": True, "total": len(norm), "by_log": counts,
            "pnl_bearing": sum(1 for r in norm if r["has_pnl"]),
            "rows": norm[:limit]}


# ── scheduler ─────────────────────────────────────────────────────────────────
def run_daily_scoring() -> dict:
    r = score_due()
    _LOG(f"[ATTRIB] daily scoring: {r.get('scored')} decisions marked to P&L")
    return r


SCHEDULER_TASK = {
    "name": "attribution_daily_scoring",
    "prompt": (
        "[ATTRIBUTION SCORING — daily 9:15 PM PT]\n\n"
        "Call iron_mind_attribution.run_daily_scoring(). Marks any tagged module "
        "decision past its horizon to the realized forward P&L (alpha vs SPY) so the "
        "signal scorecard stays current. Output exactly NO_ACTION if nothing matured."
    ),
    "trigger": {"type": "daily", "at": "21:15"},
    "window_note": "Attribution P&L scoring — daily 9:15 PM PT",
}


ATTRIBUTION_TOOL_IMPLS: dict[str, Callable] = {
    "signal_scorecard": signal_scorecard_report,
    "consolidated_view": consolidated_view,
}

ATTRIBUTION_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "signal_scorecard",
        "description": ("The SIGNAL SCORECARD — realized P&L breakdown by source "
                         "showing which live engines print alpha and which bleed "
                         "(edge engine, add-on-quality, cyclical override, bunker mode, "
                         "compounder grades, manual overrides). Stance-aware edge "
                         "contribution vs SPY. Use to see where the alpha actually "
                         "comes from before sizing up any engine's signal."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "consolidated_view",
        "description": ("Unified read across all six learning logs (attribution + the "
                         "five legacy logs) — the single source of truth for every "
                         "decision Iron Mind has logged, flagged by whether it carries "
                         "realized P&L."),
        "parameters": {"type": "object", "properties": {
            "since_days": {"type": "integer"}}, "required": []},
    },
]
