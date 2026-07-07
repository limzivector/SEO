"""
iron_mind_grade_tracker.py — the LEARNING LOOP (feature #3 of the big build)

Closes the loop on the compounder grader itself: does an A-grade actually beat a
C-grade? Without this, the 8-dimension composite is an unfalsifiable opinion. With
it, the engine learns whether its own letter has predictive power — and the brain is
told, so it knows how much to trust the grade.

HOW IT WORKS
============
  1. SNAPSHOT (weekly): record the current grade + live price for the holdings,
     the edge candidates, and the universe leaders -> data/grade_outcomes.jsonl.
  2. SCORE (daily): any snapshot past its horizon (default 90d) gets its forward
     return computed from the live price and locked in.
  3. CALIBRATE (on demand / digest): aggregate scored outcomes by grade family
     (A/B/C/D/F) -> n, avg forward return, win-rate, and the A−C SPREAD. The
     spread is the edge measure: positive + monotonic = the grade works; flat or
     inverted = the letter is noise and the brain should lean on live judgment.

Honest by construction: stale grades are never snapshotted (the MU failure class),
unresolvable prices are skipped, and a thin sample reports "insufficient data"
rather than a false signal.

Public API
==========
  configure(finance_module, compounder_module, tg_fn, log_fn)
  record_grades(tickers=None, horizon_days=90) -> dict
  score_due_outcomes() -> dict
  grade_calibration(since_days=365) -> dict
  grade_calibration_report() -> dict          # tool surface
  calibration_prompt_line() -> str            # one-liner for decision context
  run_weekly_snapshot() / run_daily_scoring() # SCHEDULER entries
  SCHEDULER_TASKS, GRADE_TRACKER_TOOL_IMPLS, GRADE_TRACKER_TOOL_SCHEMAS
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
OUTCOMES_LOG = os.path.join(DATA_DIR, "grade_outcomes.jsonl")

# Don't re-snapshot the same name more than once per this window (a snapshot is a
# point-in-time grade; weekly cadence is plenty and avoids log bloat).
_SNAPSHOT_DEDUP_DAYS = 6
_DEFAULT_HORIZON_DAYS = 90

FIN = None          # iron_mind_finance
COMPOUNDER = None   # iron_mind_compounder
_TG: Callable = lambda *_a, **_kw: None
_LOG: Callable = lambda *_a, **_kw: None


def configure(*, finance_module=None, compounder_module=None, tg_fn=None, log_fn=None):
    global FIN, COMPOUNDER, _TG, _LOG
    if finance_module is not None:
        FIN = finance_module
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if tg_fn is not None:
        _TG = tg_fn
    if log_fn is not None:
        _LOG = log_fn


# ── log io ────────────────────────────────────────────────────────────────────
def _now() -> datetime:
    return datetime.now(PACIFIC)


def _load_all() -> list[dict]:
    out: list[dict] = []
    try:
        with open(OUTCOMES_LOG, encoding="utf-8") as f:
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
        with open(OUTCOMES_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        _LOG(f"[GRADE-TRACK] append failed: {e}")


def _rewrite(entries: list[dict]) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = OUTCOMES_LOG + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False) + "\n")
        os.replace(tmp, OUTCOMES_LOG)
    except Exception as e:
        _LOG(f"[GRADE-TRACK] rewrite failed: {e}")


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


def _price_pctile_52w(ticker: str, price0: float | None) -> float | None:
    """Where does price0 sit inside the trailing ~52-week range? 0 = at the low,
    100 = at the high. The instrument for the Forge's pro-cyclicality test (6/27):
    if grade UPGRADES cluster near 100 (highs), the grader is buying strength —
    a defense lens with an offense leak. Read-only; fail-open None on any miss."""
    if price0 is None:
        return None
    fin = FIN
    if fin is None:
        try:
            import iron_mind_finance as fin   # type: ignore
        except Exception:
            return None
    try:
        if not hasattr(fin, "fmp_historical_prices"):
            return None
        r = fin.fmp_historical_prices(ticker, days=370)
        bars = (r or {}).get("bars") or []
        closes = []
        for b in bars:
            for k in ("adj_close", "close", "c", "price"):
                v = b.get(k) if isinstance(b, dict) else None
                if isinstance(v, (int, float)) and v > 0:
                    closes.append(float(v)); break
        if len(closes) < 20:
            return None
        lo, hi = min(closes), max(closes)
        if hi <= lo:
            return None
        return round(max(0.0, min(100.0, (float(price0) - lo) / (hi - lo) * 100.0)), 1)
    except Exception:
        return None


def _grade_family(grade: str) -> str:
    """A+/A/A- -> 'A'. Bucket by letter so sample sizes are usable."""
    g = (grade or "").strip().upper()
    return g[0] if g and g[0] in ("A", "B", "C", "D", "F") else "?"


# ── 1. snapshot ───────────────────────────────────────────────────────────────
def record_grades(tickers: list[str] | None = None,
                  horizon_days: int = _DEFAULT_HORIZON_DAYS) -> dict:
    """Snapshot the current grade + live price for each ticker. Skips stale grades
    (never measure the grader off old fundamentals) and recent duplicates."""
    if COMPOUNDER is None:
        return {"ok": False, "error": "compounder not configured"}
    tickers = [t.upper().strip() for t in (tickers or _default_universe()) if t]
    tickers = list(dict.fromkeys(tickers))
    # Market benchmark at snapshot time -> later lets us measure ALPHA (excess vs
    # market), not just absolute return. In a bull tape every grade shows a gain;
    # only the spread vs SPY says whether the LETTER actually picked winners.
    spy0 = _live_price("SPY")
    existing = _load_all()
    now = _now()
    cutoff = now - timedelta(days=_SNAPSHOT_DEDUP_DAYS)
    recent = set()
    for e in existing:
        try:
            if datetime.fromisoformat(e["ts"]) >= cutoff:
                recent.add(e["ticker"])
        except Exception:
            continue

    recorded, skipped = [], []
    # PARALLEL batch-grade the names due for a snapshot (2026-06-27). Grading 30-50
    # names SERIALLY is what made the weekly snapshot slow enough to blow the old
    # brain-task deadline (the 6/27 "did not run"). One concurrent call; per-name
    # serial fallback keeps it correct if the batch is unavailable or caps out (40).
    to_grade = [t for t in tickers if t not in recent]
    _batch: dict = {}
    if to_grade and hasattr(COMPOUNDER, "compounder_score_batch"):
        try:
            _b = COMPOUNDER.compounder_score_batch(to_grade, fresh=True)
            for _g in (_b.get("grades") or []):
                _gt = str(_g.get("ticker") or "").upper()
                if _gt:
                    _batch[_gt] = _g
        except Exception:
            _batch = {}   # batch unavailable -> per-name serial fallback below
    for t in tickers:
        if t in recent:
            skipped.append((t, "recent"))
            continue
        s = _batch.get(t)
        if s is None:
            try:
                s = COMPOUNDER.compounder_score(t)
            except Exception as e:
                skipped.append((t, f"score error: {e}"))
                continue
        if not isinstance(s, dict) or s.get("_error") or s.get("error") or not s.get("grade"):
            skipped.append((t, "no score"))
            continue
        # Never snapshot a stale grade -- it would teach the loop a lie (MU class).
        if s.get("stale") and s.get("grade_basis") != "hybrid_live":
            skipped.append((t, "stale"))
            continue
        composite = s.get("composite")
        grade = s.get("grade")
        price0 = _live_price(t)
        if not isinstance(composite, (int, float)) or not grade or price0 is None:
            skipped.append((t, "incomplete"))
            continue
        entry = {
            "id": f"{t}-{now.strftime('%Y%m%d%H%M%S')}",
            "ticker": t,
            "ts": now.isoformat(timespec="seconds"),
            "composite": round(float(composite), 1),
            "grade": grade,
            "grade_family": _grade_family(grade),
            "grade_basis": s.get("grade_basis"),
            "price0": round(price0, 4),
            # Pro-cyclicality instrument (the Forge's knife 6/27): where price0 sits
            # in its trailing 52w range at grade time. Lets pro_cyclicality_report()
            # later test whether UPGRADES cluster near highs. Fail-open None.
            "px_pctile_52w": _price_pctile_52w(t, price0),
            "spy0": round(spy0, 4) if spy0 is not None else None,
            "horizon_days": horizon_days,
            "scored": False,
        }
        _append(entry)
        recorded.append(t)
        try:
            import iron_mind_memory_graph as GRAPH
            GRAPH.mirror_grade(
                t, f"{t} graded {grade} (composite {entry['composite']}) "
                   f"basis={entry['grade_basis']} horizon={horizon_days}d",
                importance=max(0.3, min(0.9, float(composite) / 100.0)),
                ts=entry["ts"],
                metadata={k: entry[k] for k in
                          ("composite", "grade", "grade_family", "grade_basis", "price0")})
        except Exception:
            pass

    return {"ok": True, "recorded": len(recorded), "recorded_tickers": recorded,
            "skipped": len(skipped), "ts": now.isoformat(timespec="seconds")}


def _default_universe() -> list[str]:
    """Holdings + edge candidates + universe leaders — the names worth tracking."""
    names: list[str] = []
    try:
        import iron_mind_thesis as TH
        names += [h.get("ticker") for h in TH.list_holdings() if h.get("ticker")]
    except Exception:
        pass
    try:
        import iron_mind_edge_engine as EE
        cache = EE.load_edge_candidates(max_age_hours=24 * 14)
        names += [c.get("ticker") for c in (cache.get("candidates") or [])[:15]
                  if c.get("ticker")]
    except Exception:
        pass
    try:
        import iron_mind_universe_scanner as US
        names += [t for t in getattr(US, "UNIVERSE", [])[:40]]
    except Exception:
        pass
    # drop non-equity sleeve symbols that don't grade
    bad = {"BTC", "IBIT", "ETH"}
    return [n for n in dict.fromkeys(names) if n and n not in bad]


# ── 2. score outcomes ───────────────────────────────────────────────────────────
def score_due_outcomes() -> dict:
    """Lock in forward returns (and market-relative ALPHA) for any snapshot past
    its horizon."""
    entries = _load_all()
    now = _now()
    spy1 = _live_price("SPY")   # market end-price, fetched once
    scored = 0
    for e in entries:
        if e.get("scored"):
            continue
        try:
            ts = datetime.fromisoformat(e["ts"])
        except Exception:
            continue
        horizon = int(e.get("horizon_days", _DEFAULT_HORIZON_DAYS))
        if (now - ts).days < horizon:
            continue
        price1 = _live_price(e["ticker"])
        if price1 is None or not e.get("price0"):
            continue
        try:
            fwd = (price1 - e["price0"]) / e["price0"] * 100.0
        except Exception:
            continue
        # SPLIT GUARD: raw prices aren't split-adjusted, so a 10:1 split reads as a
        # ~-90% "return" and would poison the A-C calibration spread (an A-grade name
        # logged as a catastrophic miss). A real 90d single-name move past ~80% is rare;
        # an exact split artifact is common. Mark such rows scored (so they don't retry
        # forever) but flag suspected_split and DON'T write fwd_return_pct/alpha, so the
        # calibration aggregation (which requires fwd_return_pct) excludes them. The raw
        # number is kept for visibility / manual split-adjusted backfill.
        if abs(fwd) >= 80.0:
            e["scored"] = True
            e["scored_at"] = now.isoformat(timespec="seconds")
            e["price1"] = round(price1, 4)
            e["suspected_split"] = True
            e["raw_fwd_pct"] = round(fwd, 2)
            _LOG(f"[GRADE_TRACKER] {e['ticker']}: |fwd|={abs(fwd):.0f}% >=80% — suspected "
                 f"split, excluded from calibration (raw kept)")
            scored += 1
            continue
        e["scored"] = True
        e["scored_at"] = now.isoformat(timespec="seconds")
        e["price1"] = round(price1, 4)
        e["fwd_return_pct"] = round(fwd, 2)
        # Market-relative alpha when we have both SPY legs (older entries that
        # predate the benchmark leg simply carry no alpha — handled downstream).
        spy0 = e.get("spy0")
        if spy1 is not None and isinstance(spy0, (int, float)) and spy0:
            spy_ret = (spy1 - spy0) / spy0 * 100.0
            e["spy1"] = round(spy1, 4)
            e["spy_return_pct"] = round(spy_ret, 2)
            e["alpha_pct"] = round(fwd - spy_ret, 2)
        scored += 1
    if scored:
        _rewrite(entries)
    return {"ok": True, "scored": scored}


# ── 3. calibrate ─────────────────────────────────────────────────────────────────
def grade_calibration(since_days: int = 365) -> dict:
    """Aggregate scored outcomes by grade family. The A−C spread is the edge.

    Reports BOTH absolute forward return and market-relative ALPHA (vs SPY). The
    verdict is driven by ALPHA when enough benchmarked outcomes exist — beating the
    market is the real test; absolute return in a bull tape is mostly beta. Falls
    back to the absolute spread only until the benchmark sample matures.
    """
    entries = _load_all()
    cutoff = _now() - timedelta(days=since_days)
    ret_buckets: dict[str, list[float]] = {}
    alpha_buckets: dict[str, list[float]] = {}
    for e in entries:
        if not e.get("scored") or "fwd_return_pct" not in e:
            continue
        try:
            if datetime.fromisoformat(e["ts"]) < cutoff:
                continue
        except Exception:
            continue
        fam = e.get("grade_family") or _grade_family(e.get("grade", ""))
        if fam == "?":
            continue
        ret_buckets.setdefault(fam, []).append(float(e["fwd_return_pct"]))
        if isinstance(e.get("alpha_pct"), (int, float)):
            alpha_buckets.setdefault(fam, []).append(float(e["alpha_pct"]))

    table = []
    for fam in ("A", "B", "C", "D", "F"):
        rets = ret_buckets.get(fam, [])
        if not rets:
            continue
        n = len(rets)
        alphas = alpha_buckets.get(fam, [])
        row = {
            "grade": fam, "n": n,
            "avg_return_pct": round(sum(rets) / n, 2),
            "win_rate_pct": round(sum(1 for r in rets if r > 0) / n * 100, 1),
        }
        if alphas:
            row["n_alpha"] = len(alphas)
            row["avg_alpha_pct"] = round(sum(alphas) / len(alphas), 2)
            row["beat_market_pct"] = round(sum(1 for x in alphas if x > 0) / len(alphas) * 100, 1)
        table.append(row)

    total_n = sum(r["n"] for r in table)
    total_alpha_n = sum(len(alpha_buckets.get(r["grade"], [])) for r in table)

    def _spread(field: str):
        a = next((r[field] for r in table if r["grade"] == "A" and field in r), None)
        c = next((r[field] for r in table if r["grade"] == "C" and field in r), None)
        return round(a - c, 2) if a is not None and c is not None else None

    ret_spread = _spread("avg_return_pct")
    alpha_spread = _spread("avg_alpha_pct")

    # Prefer the ALPHA spread once there's a real benchmarked sample; otherwise the
    # absolute spread is the interim signal.
    use_alpha = total_alpha_n >= 12 and alpha_spread is not None
    basis = "alpha" if use_alpha else "absolute"
    spread = alpha_spread if use_alpha else ret_spread
    sample = total_alpha_n if use_alpha else total_n

    if sample < 12:
        verdict = "insufficient_data"
    elif spread is None:
        verdict = "insufficient_grade_coverage"
    elif spread >= 5:
        verdict = "grade_has_edge"
    elif spread <= -2:
        verdict = "grade_inverted"  # high grades underperformed — distrust the letter
    else:
        verdict = "weak_signal"

    return {"ok": True, "since_days": since_days, "total_scored": total_n,
            "total_alpha_scored": total_alpha_n, "table": table,
            "a_minus_c_spread_pct": ret_spread,
            "a_minus_c_alpha_spread_pct": alpha_spread,
            "verdict_basis": basis, "verdict": verdict}


def grade_calibration_report() -> dict:
    """Tool surface — calibration + a human summary."""
    cal = grade_calibration()
    lines = [f"Grade calibration (last {cal['since_days']}d, "
             f"{cal['total_scored']} scored / {cal['total_alpha_scored']} vs-market) "
             f"— verdict: {cal['verdict']} (basis: {cal['verdict_basis']})"]
    for r in cal["table"]:
        line = f"  {r['grade']}: n={r['n']}, avg fwd {r['avg_return_pct']:+.1f}%, win {r['win_rate_pct']:.0f}%"
        if "avg_alpha_pct" in r:
            line += f" | alpha {r['avg_alpha_pct']:+.1f}% (beat mkt {r['beat_market_pct']:.0f}%)"
        lines.append(line)
    if cal["a_minus_c_alpha_spread_pct"] is not None:
        lines.append(f"  A−C ALPHA spread: {cal['a_minus_c_alpha_spread_pct']:+.1f}pp")
    elif cal["a_minus_c_spread_pct"] is not None:
        lines.append(f"  A−C spread: {cal['a_minus_c_spread_pct']:+.1f}pp")
    cal["summary"] = "\n".join(lines)
    return cal


def calibration_prompt_line() -> str:
    """One-liner for decision-context injection — tells the brain how much the
    letter has actually been worth. Empty string until there's a real signal."""
    cal = grade_calibration()
    v = cal["verdict"]
    alpha = cal["verdict_basis"] == "alpha"
    spread = (cal["a_minus_c_alpha_spread_pct"] if alpha
              else cal["a_minus_c_spread_pct"])
    metric = "in market-beating ALPHA" if alpha else "in forward return"
    n = cal["total_alpha_scored"] if alpha else cal["total_scored"]
    if spread is None:
        return ""
    if v == "grade_has_edge":
        return (f"GRADE CALIBRATION: your A-grades have beaten C-grades by "
                f"{spread:+.1f}pp {metric} over {n} scored outcomes — the letter has "
                f"predictive power; weight it.")
    if v == "grade_inverted":
        return (f"GRADE CALIBRATION: high grades have UNDERPERFORMED ({spread:+.1f}pp "
                f"A−C {metric}) — distrust the letter this regime; lean on live "
                f"judgment + the bear case.")
    if v == "weak_signal":
        return (f"GRADE CALIBRATION: the grade has shown only a weak spread {metric} "
                f"so far — treat the letter as one input, not the verdict.")
    return ""  # insufficient data -> say nothing


def pro_cyclicality_report(min_move: float = 3.0) -> dict:
    """The Forge's pro-cyclicality test (6/27): does the grader BUY STRENGTH? For
    every consecutive grade change per ticker, take the 52w price percentile AT the new
    grade and split by direction. If UPGRADES cluster near the high (median pctile
    high, and above downgrades), the grade rises after a name has run — a survival lens
    with an offense leak. Pure read over the snapshot log; changes nothing.

    Verdict: PRO_CYCLICAL_LEAK (upgrades median >=60 AND >= downgrades+15) /
    ANTI_CYCLICAL (upgrades median <=40) / NEUTRAL / INSUFFICIENT_DATA (<6 changes
    with a percentile). `min_move` = composite points that count as a real change."""
    import statistics as _st
    rows = [e for e in _load_all() if isinstance(e.get("composite"), (int, float))]
    by_tk: dict[str, list] = {}
    for e in rows:
        by_tk.setdefault(e["ticker"], []).append(e)
    ups, downs = [], []   # 52w percentile at the NEW grade
    n_changes = 0
    for tk, es in by_tk.items():
        try:
            es = sorted(es, key=lambda x: x["ts"])
        except Exception:
            continue
        for prev, cur in zip(es, es[1:]):
            d = float(cur["composite"]) - float(prev["composite"])
            if abs(d) < min_move:
                continue
            n_changes += 1
            pct = cur.get("px_pctile_52w")
            if not isinstance(pct, (int, float)):
                continue
            (ups if d > 0 else downs).append(float(pct))
    def _med(xs):
        return round(_st.median(xs), 1) if xs else None
    up_med, dn_med = _med(ups), _med(downs)
    verdict = "insufficient_data"
    if len(ups) + len(downs) >= 6 and up_med is not None:
        if up_med >= 60 and (dn_med is None or up_med >= dn_med + 15):
            verdict = "pro_cyclical_leak"
        elif up_med <= 40:
            verdict = "anti_cyclical"
        else:
            verdict = "neutral"
    return {
        "ok": True,
        "n_changes": n_changes,
        "n_upgrades_with_pctile": len(ups),
        "n_downgrades_with_pctile": len(downs),
        "upgrade_median_52w_pctile": up_med,
        "downgrade_median_52w_pctile": dn_med,
        "verdict": verdict,
        "note": ("Pro-cyclicality instrument (Forge 6/27). 0=at 52w low, 100=at high. "
                 "Upgrades clustering near 100 = the grader buys strength (a defense "
                 "lens leaking offense). INSUFFICIENT until >=6 graded changes carry a "
                 "percentile — accrues as the weekly snapshot runs forward."),
    }


# ── scheduler entries ────────────────────────────────────────────────────────────
def run_weekly_snapshot() -> dict:
    _LOG("[GRADE-TRACK] weekly grade snapshot…")
    r = record_grades()
    _LOG(f"[GRADE-TRACK] snapshot: {r.get('recorded')} recorded, {r.get('skipped')} skipped")
    return r


def run_daily_scoring() -> dict:
    """Score due outcomes; ping a calibration digest only when the verdict flips to
    a real signal (edge or inverted) — otherwise silent."""
    r = score_due_outcomes()
    if r.get("scored"):
        cal = grade_calibration()
        if cal["verdict"] in ("grade_has_edge", "grade_inverted"):
            try:
                _TG("📐 *Grade calibration update*\n" + grade_calibration_report()["summary"],
                    tag="operator_question_answer")
            except Exception:
                pass
    return r


SCHEDULER_TASKS = (
    {
        "name": "grade_snapshot_weekly",
        "prompt": (
            "[GRADE SNAPSHOT — Saturday 8:00 AM PT]\n\n"
            "Call iron_mind_grade_tracker.run_weekly_snapshot(). Records the current "
            "grade + live price for holdings, edge candidates and universe leaders so "
            "the learning loop can later measure forward returns by grade. Output "
            "exactly NO_ACTION (silent bookkeeping)."
        ),
        "trigger": {"type": "weekly", "day": "saturday", "at": "08:00"},
        "window_note": "Weekly grade snapshot — Saturday 8:00 AM PT",
    },
    {
        "name": "grade_outcome_scoring",
        "prompt": (
            "[GRADE OUTCOME SCORING — daily 9:00 PM PT]\n\n"
            "Call iron_mind_grade_tracker.run_daily_scoring(). Locks in forward returns "
            "for grade snapshots past their horizon and pings only if the grade's "
            "predictive verdict flips to a real signal. Output exactly NO_ACTION if "
            "nothing was scored."
        ),
        "trigger": {"type": "daily", "at": "21:00"},
        "window_note": "Daily grade-outcome scoring — 9:00 PM PT",
    },
)


GRADE_TRACKER_TOOL_IMPLS: dict[str, Callable] = {
    "grade_calibration_report": grade_calibration_report,
    "pro_cyclicality_report": pro_cyclicality_report,
}

GRADE_TRACKER_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "grade_calibration_report",
        "description": ("Report how well the compounder's letter grade has predicted "
                         "forward returns: per-grade avg return + win-rate, the A−C "
                         "spread, and a verdict (grade_has_edge / weak_signal / "
                         "grade_inverted / insufficient_data). Use to calibrate how "
                         "much to trust a grade when sizing a position."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "pro_cyclicality_report",
        "description": ("Pro-cyclicality self-audit (the Forge's challenge): does the "
                         "compounder grade BUY STRENGTH? Reports the median 52-week price "
                         "percentile at grade UPGRADES vs DOWNGRADES and a verdict "
                         "(pro_cyclical_leak / anti_cyclical / neutral / insufficient_data). "
                         "If upgrades cluster near 52w highs, the grade rises after a name "
                         "has run — a survival lens leaking offense. Accrues as the weekly "
                         "snapshot records the percentile forward."),
        "parameters": {"type": "object", "properties": {
            "min_move": {"type": "number", "description": "composite points that count as a real grade change (default 3)"}
        }, "required": []},
    },
]
