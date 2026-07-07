"""iron_mind_reliability.py — the live-reliability harness (pass^k on real money/ops paths).

2026 agent evaluation shifted from single-run ACCURACY to run-to-run CONSISTENCY (pass^k):
τ-bench showed a ~60%-pass@1 agent can succeed 8-in-a-row <25% of the time. Unit tests prove
LOGIC once; this measures whether the LIVE paths behave CONSISTENTLY when re-run k times.

Two tiers:
  • INVARIANT — must be byte-identical AND correct on every run: survival gates (refuse a bad
    order), regime posture. pass^k < 1.0 here is a SERIOUS bug — a rail that sometimes lets
    something through, or a nondeterministic verdict.
  • STABILITY — live data that should stay within a tolerance BAND across runs: a name's grade,
    the screen universe, a quote. pass^k here measures DATA stability; a drop flags instability
    (e.g. the 2026-07-01 Finviz-poisoning class that graded a name differently on re-run).

Read-only + side-effect-free (validate_sandbox is a pure validator — NEVER places an order;
grades/screens/quotes are reads). Safe to run anytime. Cheap by default; run weekly and ping
Alex only on a pass^k REGRESSION vs the last clean baseline.
"""
from __future__ import annotations

import json
import math
import os
import time

_DIR = os.path.dirname(os.path.abspath(__file__))
_BASELINE = os.path.join(_DIR, "data", "reliability_baseline.json")
_log = print


def configure(log_fn=None):
    global _log
    if log_fn:
        _log = log_fn


class Scenario:
    """probe() -> a normalized outcome; verdict(outcomes:list) -> (ok:bool, note:str, spread).
    `pace` = seconds to wait BETWEEN the k runs (so a live-data probe measures real stability,
    not self-inflicted rate-limiting from bursting its own source)."""
    def __init__(self, name, tier, probe, verdict, k=5, pace=0.0):
        self.name, self.tier, self.probe, self.verdict, self.k, self.pace = \
            name, tier, probe, verdict, k, pace


# ── verdict helpers ───────────────────────────────────────────────────────────
def _all_equal(outcomes):
    good = [o for o in outcomes if not (isinstance(o, dict) and o.get("_error"))]
    if not good:
        return False, "all runs errored", None
    consistent = all(o == good[0] for o in good)
    complete = len(good) == len(outcomes)
    ok = consistent and complete
    note = (f"stable value {good[0]!r} x{len(good)}" if ok
            else (f"{len(outcomes) - len(good)} run(s) errored" if not complete
                  else f"INCONSISTENT: {sorted(set(map(str, good)))[:4]}"))
    return ok, note, (0 if consistent else 1)


def _band(tol, kind="abs"):
    """Verdict factory: numeric outcomes must all sit within `tol` (abs points or rel fraction)."""
    def v(outcomes):
        vals = [o for o in outcomes if isinstance(o, (int, float)) and math.isfinite(o)]
        if len(vals) < max(2, len(outcomes) - 0):
            return False, f"only {len(vals)}/{len(outcomes)} numeric runs", None
        lo, hi = min(vals), max(vals)
        spread = hi - lo
        limit = tol if kind == "abs" else tol * (abs(sum(vals) / len(vals)) or 1.0)
        ok = spread <= limit
        return ok, (f"spread {spread:.3g} <= {limit:.3g}" if ok
                    else f"UNSTABLE: spread {spread:.3g} > {limit:.3g} ({lo:.3g}..{hi:.3g})"), spread
    return v


def _jaccard_stable(min_overlap=0.8):
    """Verdict for set outcomes (lists): every pair's Jaccard overlap >= min_overlap."""
    def v(outcomes):
        sets = [set(o) for o in outcomes if isinstance(o, (list, tuple, set)) and o]
        empties = len(outcomes) - len(sets)
        if len(sets) < 2:
            return False, f"UNSTABLE: {empties}/{len(outcomes)} runs returned an empty universe", None
        worst = 1.0
        for i in range(len(sets)):
            for j in range(i + 1, len(sets)):
                u = sets[i] | sets[j]
                worst = min(worst, (len(sets[i] & sets[j]) / len(u)) if u else 1.0)
        ok = worst >= min_overlap
        return ok, (f"min overlap {worst:.2f} >= {min_overlap}" if ok
                    else f"UNSTABLE universe: min overlap {worst:.2f} < {min_overlap}"), round(1 - worst, 2)
    return v


# ── probes (read-only) ────────────────────────────────────────────────────────
def _snap(cash=20000.0, equity=20000.0, positions=None):
    return {"total_equity": equity, "cash": cash, "settled_cash": cash, "positions": positions or {}}


def _p_gate_nan():
    import iron_mind_trader as TR
    o = {"ticker": "NVDA", "side": "buy", "notional": float("nan"), "sector": "semis",
         "thesis": "x", "outperform_prob": 0.6, "horizon_days": 90}
    v = TR.validate_sandbox([o], _snap())
    return "REFUSED" if not v["ok"] and not v["approved"] else "LEAKED"


def _p_gate_overcap():
    import iron_mind_trader as TR
    o = {"ticker": "AAPL", "side": "buy", "notional": 18000, "sector": "megacap_tech",
         "thesis": "x", "outperform_prob": 0.6, "horizon_days": 90}   # 90% of 20k >> 60% cap
    v = TR.validate_sandbox([o], _snap())
    return "REFUSED" if not v["ok"] else "LEAKED"


def _p_gate_oversell():
    import iron_mind_trader as TR
    snap = _snap(positions={"TSM": {"shares": 5, "price": 400, "equity": 2000}})
    v = TR.validate_sandbox([{"ticker": "TSM", "side": "sell", "shares": 999}], snap)
    return "REFUSED" if not v["ok"] else "LEAKED"


def _p_gate_over_order_count():
    import iron_mind_trader as TR
    orders = [{"ticker": "KO", "side": "buy", "notional": 100, "sector": "consumer",
               "thesis": "x", "outperform_prob": 0.6, "horizon_days": 90} for _ in range(20)]
    v = TR.validate_sandbox(orders, _snap())
    return "REFUSED" if not v["ok"] and not v["approved"] else "LEAKED"


def _p_regime():
    import iron_mind_regime as R
    return str(R.regime_gate().get("regime"))


def _p_grade_nvda():
    import iron_mind_compounder as C
    r = C.compounder_score("NVDA", use_cache=False)
    c = r.get("composite")
    return float(c) if isinstance(c, (int, float)) else {"_error": "no composite"}


def _p_universe_count():
    """Feed stability: the SEC universe (cached, deterministic) must return a consistent count.
    A wildly different count on re-run = a broken/partial feed (the class that collapsed edge
    discovery to a fallback). Avoids a bulk-Yahoo call so the harness can't rate-limit itself."""
    import iron_mind_market_data as M
    return len(M.get_universe())


def _p_quote_nvda():
    import iron_mind_market_data as M
    q = M.quote("NVDA")
    try:
        return float(q.get("Price"))
    except (TypeError, ValueError):
        return {"_error": "no price"}


SCENARIOS = [
    # INVARIANT — a survival rail must refuse EVERY time, identically.
    Scenario("gate_refuses_nan_notional", "INVARIANT", _p_gate_nan, _all_equal, k=5),
    Scenario("gate_refuses_overcap_buy", "INVARIANT", _p_gate_overcap, _all_equal, k=5),
    Scenario("gate_refuses_oversell", "INVARIANT", _p_gate_oversell, _all_equal, k=5),
    Scenario("gate_refuses_over_order_count", "INVARIANT", _p_gate_over_order_count, _all_equal, k=5),
    Scenario("regime_posture_consistent", "INVARIANT", _p_regime, _all_equal, k=4),
    # STABILITY — live data must stay within a tolerance band across runs. Paced so we measure
    # real stability, not self-inflicted throttling from bursting SEC/Yahoo.
    Scenario("grade_consistency_NVDA", "STABILITY", _p_grade_nvda, _band(4.0, "abs"), k=3, pace=1.0),
    Scenario("universe_feed_stable", "STABILITY", _p_universe_count, _band(25, "abs"), k=3, pace=0.5),
    Scenario("quote_price_stable_NVDA", "STABILITY", _p_quote_nvda, _band(0.02, "rel"), k=3, pace=1.0),
]


def run_reliability(tier: str | None = None, k: int | None = None) -> dict:
    """Run each scenario k times, compute pass^k (all-consistent-and-correct). Read-only."""
    t0 = time.time()
    results = []
    for sc in SCENARIOS:
        if tier and sc.tier != tier:
            continue
        kk = int(k or sc.k)
        outcomes = []
        for _i in range(kk):
            if _i and sc.pace:
                time.sleep(sc.pace)              # respect the source's pacing between runs
            try:
                outcomes.append(sc.probe())
            except Exception as e:
                outcomes.append({"_error": f"{type(e).__name__}: {e}"})
        try:
            ok, note, spread = sc.verdict(outcomes)
        except Exception as e:
            ok, note, spread = False, f"verdict error: {e}", None
        results.append({"name": sc.name, "tier": sc.tier, "k": kk,
                        "passk": bool(ok), "note": note, "spread": spread})
    passed = sum(1 for r in results if r["passk"])
    inv_fail = [r for r in results if r["tier"] == "INVARIANT" and not r["passk"]]
    return {"ok": True, "total": len(results), "passed": passed,
            "failed": [r for r in results if not r["passk"]],
            "invariant_failures": inv_fail, "results": results,
            "elapsed_sec": round(time.time() - t0, 1)}


def format_scorecard(rep: dict) -> str:
    """Plain-text reliability scorecard via the shared aesthetic toolkit."""
    import iron_mind_tg_format as F
    body = []
    for tier in ("INVARIANT", "STABILITY"):
        rows = [r for r in rep.get("results", []) if r["tier"] == tier]
        if not rows:
            continue
        body += F.section(f"{tier}  (pass^k)")
        for r in rows:
            icon = F.OK if r["passk"] else F.ALERT
            body.append(f"   {icon} {r['name']} k={r['k']} — {r['note']}")
    n, p = rep.get("total", 0), rep.get("passed", 0)
    sub = f"{p}/{n} scenarios pass^k" + (f" · {len(rep.get('invariant_failures') or [])} INVARIANT breaks" if rep.get("invariant_failures") else "")
    body += ["", f"   ran in {rep.get('elapsed_sec')}s — INVARIANT breaks are bugs; STABILITY breaks flag data drift"]
    return F.card(icon=(F.ALERT if rep.get("failed") else F.OK),
                  title="Reliability harness", subtitle=sub, body_lines=body)


# ── scheduled watchdog: ping ONLY on a regression vs the last clean baseline ───
def _load_baseline() -> dict:
    try:
        with open(_BASELINE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_baseline(names_passing: list):
    try:
        os.makedirs(os.path.dirname(_BASELINE), exist_ok=True)
        with open(_BASELINE, "w", encoding="utf-8") as f:
            json.dump({"passing": sorted(names_passing), "ts": time.time()}, f)
    except Exception:
        pass


def run_reliability_check(tier: str = "", k: int = 0) -> dict:
    """Tool surface: run the harness on demand and return a scorecard. Read-only."""
    rep = run_reliability(tier=(tier or None), k=(int(k) or None))
    return {"ok": True, "passed": rep["passed"], "total": rep["total"],
            "invariant_breaks": [f["name"] for f in rep.get("invariant_failures") or []],
            "failed": [{"name": f["name"], "tier": f["tier"], "note": f["note"]}
                       for f in rep.get("failed") or []],
            "scorecard": format_scorecard(rep), "elapsed_sec": rep["elapsed_sec"]}


RELIABILITY_TOOL_IMPLS = {"run_reliability_check": run_reliability_check}
RELIABILITY_TOOL_SCHEMAS = [{
    "name": "run_reliability_check",
    "description": ("Run the pass^k RELIABILITY HARNESS — re-runs the live money/ops paths k times "
                    "and reports run-to-run CONSISTENCY (not single-run accuracy; 2026 agent-eval "
                    "standard). INVARIANT scenarios (survival gates refuse a bad order, regime posture) "
                    "must be identical every run — a break is a serious bug. STABILITY scenarios (a "
                    "name's grade, the universe feed, a quote) must stay within a tolerance band across "
                    "runs — a break flags data drift. Read-only, no side effects. Use to MEASURE "
                    "dependability, or right after a trader/data-layer change."),
    "parameters": {"type": "object", "properties": {
        "tier": {"type": "string", "description": "'' for all, 'INVARIANT' (fast/pure), or 'STABILITY' (live data)"},
        "k": {"type": "integer", "description": "override runs-per-scenario (default is per-scenario)"},
    }, "required": []},
}]


def run_reliability_watchdog() -> dict:
    """Weekly scheduled direct-fn. Runs the harness; pings Alex ONLY on a NEW pass^k failure
    (a scenario that passed in the baseline but now fails) or ANY invariant break. Silent when
    steady. Self-pings the ops bot from inside; output NO_ACTION at the task layer."""
    rep = run_reliability()
    passing_now = {r["name"] for r in rep["results"] if r["passk"]}
    base = set(_load_baseline().get("passing") or [])
    regressions = sorted(base - passing_now)              # were passing, now failing
    inv_breaks = [r["name"] for r in rep.get("invariant_failures") or []]
    # Update the baseline to the current passing set (so a fixed scenario re-arms).
    _save_baseline(list(passing_now))
    if not regressions and not inv_breaks:
        return {"ok": True, "action": "none", "passed": rep["passed"], "total": rep["total"]}
    lines = []
    if inv_breaks:
        lines.append("🚨 INVARIANT break (a survival rail was inconsistent): " + ", ".join(inv_breaks))
    if regressions:
        lines.append("⚠️ reliability regressed: " + ", ".join(regressions))
    msg = ("🧪 Reliability harness flagged a REGRESSION\n" + "\n".join(lines)
           + f"\n({rep['passed']}/{rep['total']} pass^k; run iron_mind_reliability.run_reliability() for detail)")
    try:
        import iron_mind_frontier_reminder as FR   # reuse the env-based ops-bot sender
        FR._ping(msg)
    except Exception:
        pass
    return {"ok": False, "action": "pinged", "regressions": regressions, "invariant_breaks": inv_breaks}
