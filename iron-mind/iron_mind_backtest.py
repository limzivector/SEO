"""
Iron Mind — point-in-time BLIND BACKTEST harness (the Law-15 edge proof).

The honest question: does the elite-quality screen actually beat the index, or does
it just ride beta? You can only answer it with NO LOOKAHEAD. This harness:

  1. Grades each name AS-OF a past date using ONLY the fundamentals SEC-filed on or
     before that date (iron_mind_sec.xbrl_capital_allocation(as_of_filed=...)). Zero
     future knowledge in the grade.
  2. Picks the elite band (the doctrine pick, not a hand-pick).
  3. Buys at the as-of price, holds to today (or hold_to), and measures total
     price return vs SPY AND QQQM over the same window.

WHAT THIS TESTS — and its honest limits (truth is the product):
  - It scores the FUNDAMENTAL-QUALITY CORE of the composite (ROIC, FCF margin +
    stability, per-share growth, reinvestment, balance sheet) from the as-of XBRL.
    It deliberately EXCLUDES the production composite's live-overlay dimensions
    (live valuation multiples, forward EPS) — those can't be point-in-time
    reconstructed without contamination, so a clean backtest must drop them.
  - SURVIVORSHIP: the universe is supplied by the caller (names that exist today),
    so a name that was elite in 2018 but later died/delisted is never offered ->
    a modest upward tilt on the strategy. Mitigate by including known strugglers.
  - Price return only (no dividends); SPY/QQQM compared on the same price basis.
  - USD filers only (non-USD 20-F currency would distort per-share math).

No LLM, no orders, no money. Pure measurement.
"""

from __future__ import annotations

import json as _json
import os as _os
import time as _time
import statistics as _stats

_BARS_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "data", "backtest_bars")

try:
    import iron_mind_sec as SEC
except Exception:
    SEC = None
try:
    import iron_mind_finance as FIN
except Exception:
    FIN = None


# ── as-of fundamental quality score (doctrine core, no live overlays) ─────────
# Weights sum to 1.0. ROIC is the heaviest (the compounding engine); FCF margin
# level+stability second (a real moat is steady, a cyclical roller-coasters);
# per-share growth third (the owner's slice must grow); reinvestment + balance
# sheet round it out. Bands mirror the playbook's elite thresholds.
_W = {"roic": 0.30, "fcf": 0.25, "growth": 0.20, "reinvest": 0.10, "balance": 0.15}


def _band(x, pts):
    """pts = sorted desc list of (threshold, score). First threshold met wins."""
    if x is None:
        return None
    for thr, sc in pts:
        if x >= thr:
            return sc
    return 5.0


def _nums(years, key):
    out = []
    for y in years:
        v = y.get(key)
        if isinstance(v, (int, float)):
            out.append(float(v))
    return out


def asof_quality_score(years: list) -> dict:
    """Fundamental-quality composite (0-100) + grade from as-of XBRL year-dicts.
    years are newest-first. Returns {composite, grade, dims, n} or {_error}."""
    years = [y for y in (years or []) if isinstance(y, dict)]
    if len(years) < 3:
        return {"_error": f"insufficient history ({len(years)} yrs)"}
    win = years[:5]

    roic = _nums(win, "roic")
    # roic field may be a fraction (0.22) or pct (22.0) depending on source — normalize to pct
    roic = [(r * 100.0 if abs(r) <= 1.5 else r) for r in roic]
    roic_avg = (sum(roic) / len(roic)) if roic else None
    s_roic = _band(roic_avg, [(25, 100), (20, 88), (15, 72), (10, 52), (5, 32)])

    fcfm = _nums(win, "fcf_margin_pct")
    fcfm_avg = (sum(fcfm) / len(fcfm)) if fcfm else None
    s_fcf_level = _band(fcfm_avg, [(25, 100), (18, 85), (12, 68), (7, 48), (3, 30)])
    # stability: low coefficient of variation = a moat, not a cyclical
    if len(fcfm) >= 3 and fcfm_avg and fcfm_avg > 0:
        cv = (_stats.pstdev(fcfm) / fcfm_avg)
        s_stab = _band(-cv, [(-0.15, 100), (-0.30, 80), (-0.50, 55), (-0.80, 30)])
    else:
        s_stab = 40.0
    s_fcf = None if s_fcf_level is None else (0.7 * s_fcf_level + 0.3 * (s_stab or 40))

    # per-share revenue CAGR (revenue / diluted_shares), oldest->newest in window
    rps = []
    for y in win:
        rev, sh = y.get("revenue"), y.get("diluted_shares")
        if isinstance(rev, (int, float)) and isinstance(sh, (int, float)) and sh > 0:
            rps.append(rev / sh)
    s_growth = None
    growth_cagr = None
    if len(rps) >= 3:
        new, old = rps[0], rps[-1]   # newest first
        n = len(rps) - 1
        if old > 0 and new > 0:
            growth_cagr = ((new / old) ** (1.0 / n) - 1.0) * 100.0
            s_growth = _band(growth_cagr, [(15, 100), (10, 82), (6, 62), (3, 45), (0, 30)])

    # reinvestment runway: R&D intensity as a proxy (a compounder reinvests behind the moat)
    rd = _nums(win, "rd_to_revenue_pct")
    rd_avg = (sum(rd) / len(rd)) if rd else None
    s_reinvest = _band(rd_avg, [(15, 100), (8, 82), (4, 64), (1, 48)]) if rd_avg is not None else 55.0

    # balance sheet: net cash vs debt relative to FCF (low leverage = survives, can press)
    s_balance = 55.0
    try:
        debt = (_nums(win[:1], "total_debt") or [None])[0]
        cash = (_nums(win[:1], "cash_and_st") or [None])[0]
        fcf = (_nums(win[:1], "fcf") or [None])[0]
        if debt is not None and fcf and fcf > 0:
            net_debt = debt - (cash or 0)
            ratio = net_debt / fcf   # <0 = net cash; lower = stronger
            s_balance = _band(-ratio, [(0.0, 100), (-1.0, 85), (-2.5, 65), (-4.0, 45)]) or 25.0
    except Exception:
        pass

    dims = {"roic": s_roic, "fcf": s_fcf, "growth": s_growth,
            "reinvest": s_reinvest, "balance": s_balance}
    # weighted composite over AVAILABLE dims (renormalize weights to what's present)
    num = den = 0.0
    for k, w in _W.items():
        v = dims.get(k)
        if isinstance(v, (int, float)):
            num += w * v
            den += w
    if den < 0.5:   # need the heavy dims present
        return {"_error": "too few scoreable dimensions"}
    composite = round(num / den, 1)
    grade = ("A+" if composite >= 85 else "A" if composite >= 80 else
             "B+" if composite >= 72 else "B" if composite >= 62 else
             "C" if composite >= 52 else "D" if composite >= 42 else "F")
    return {"composite": composite, "grade": grade, "n": len(win),
            "roic_avg_pct": round(roic_avg, 1) if roic_avg is not None else None,
            "fcf_margin_avg_pct": round(fcfm_avg, 1) if fcfm_avg is not None else None,
            "rev_per_share_cagr_pct": round(growth_cagr, 1) if growth_cagr is not None else None,
            "dims": {k: (round(v, 1) if isinstance(v, (int, float)) else None) for k, v in dims.items()}}


def grade_asof(ticker: str, as_of: str) -> dict:
    """Point-in-time fundamental grade for `ticker` as known on `as_of` (YYYY-MM-DD).
    USD filers only. Returns {ticker, as_of, composite, grade, ...} or {_error}."""
    if SEC is None:
        return {"_error": "SEC layer unavailable"}
    try:
        cap = SEC.xbrl_capital_allocation(ticker.upper().strip(), years=6, as_of_filed=as_of)
    except Exception as e:
        return {"_error": f"xbrl fetch failed: {e}"}
    if not isinstance(cap, dict) or cap.get("_error"):
        return {"_error": cap.get("_error", "no cap data") if isinstance(cap, dict) else "no cap data"}
    cur = (cap.get("reporting_currency") or "USD").upper()
    if cur != "USD":
        return {"_error": f"non-USD filer ({cur}) — excluded from backtest"}
    sc = asof_quality_score(cap.get("years") or [])
    if sc.get("_error"):
        return {"_error": sc["_error"]}
    sc.update({"ticker": ticker.upper().strip(), "as_of": as_of})
    return sc


# ── prices ───────────────────────────────────────────────────────────────────
_PRICE_CACHE: dict = {}


def _bars(ticker: str):
    tk = ticker.upper().strip()
    if tk in _PRICE_CACHE:
        return _PRICE_CACHE[tk]
    # DISK CACHE: price history is immutable; persist it so a re-run is instant and a
    # rate-limited run resumes instead of re-hammering the feed.
    path = _os.path.join(_BARS_DIR, f"{tk}.json")
    try:
        if _os.path.isfile(path):
            d = _json.load(open(path, encoding="utf-8"))
            if d.get("bars"):
                _PRICE_CACHE[tk] = d["bars"]
                return d["bars"]
    except Exception:
        pass
    # Retry-with-backoff on EMPTY (a 429 returns empty). NEVER cache empty -> a
    # transient rate-limit can't poison this ticker for the rest of the run (the bug
    # that nulled SPY + half the basket the first time).
    bars = []
    for attempt in range(3):
        try:
            hp = FIN.fmp_historical_prices(tk, days=4000)
            bars = (hp.get("bars") or []) if isinstance(hp, dict) else []
        except Exception:
            bars = []
        if bars:
            break
        _time.sleep(2.5 * (attempt + 1))
    if bars:
        _PRICE_CACHE[tk] = bars
        try:
            _os.makedirs(_BARS_DIR, exist_ok=True)
            _json.dump({"bars": bars}, open(path, "w", encoding="utf-8"))
        except Exception:
            pass
    return bars


def _close(bar):
    for k in ("adj_close", "close", "c", "adjClose", "price"):
        v = bar.get(k) if isinstance(bar, dict) else None
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def price_on(ticker: str, date: str):
    """Closest close ON OR BEFORE `date` (entry). date=None -> latest (exit)."""
    bars = _bars(ticker)
    if not bars:
        return None
    # bars are newest-first; each has a 'date' YYYY-MM-DD
    if date is None:
        return _close(bars[0])
    best = None
    for b in bars:
        d = b.get("date") if isinstance(b, dict) else None
        if d and d[:10] <= date:
            c = _close(b)
            if c:
                return c
        # bars descending; once we pass below the date we keep scanning for first<=date
    # date predates our EARLIEST bar -> we have NO data that far back. Return None.
    # (The old "fall back to oldest bar" path silently used a ticker's inception price
    #  as the entry for any pre-history date -- e.g. QQQM, born ~2020, returned the SAME
    #  inception price for 2018/2019/2020 as-of dates, manufacturing identical 146/146/146
    #  benchmark returns. The Forge caught this. Never fabricate an entry from data that
    #  did not exist on the as-of date.)
    return None


# ── window + multi-window ─────────────────────────────────────────────────────
def backtest_window(as_of: str, universe: list, *, min_composite: float = 80.0,
                    top_n: int | None = None, hold_to: str | None = None) -> dict:
    """Grade `universe` as-of, pick the elite band (>=min_composite, or top_n),
    equal-weight, hold to `hold_to`/today, return basket vs SPY + QQQM."""
    graded, errors = [], 0
    for tk in universe:
        g = grade_asof(tk, as_of)
        if g.get("_error"):
            errors += 1
            continue
        graded.append(g)
    graded.sort(key=lambda g: g["composite"], reverse=True)
    if top_n:
        picks = graded[:top_n]
    else:
        picks = [g for g in graded if g["composite"] >= min_composite]
    if not picks:
        return {"ok": False, "as_of": as_of, "error": "no names cleared the band",
                "graded": len(graded), "errors": errors}

    def _ret(tk):
        p0, p1 = price_on(tk, as_of), price_on(tk, hold_to)
        if p0 and p1:
            return (p1 / p0 - 1.0) * 100.0
        return None

    rows = []
    for g in picks:
        r = _ret(g["ticker"])
        rows.append({"ticker": g["ticker"], "composite": g["composite"],
                     "grade": g["grade"], "return_pct": (round(r, 1) if r is not None else None)})
    rets = [r["return_pct"] for r in rows if r["return_pct"] is not None]
    basket = round(sum(rets) / len(rets), 1) if rets else None     # equal-weight elite picks

    # ── THE survivorship control (the Forge's challenge): equal-weight return of the
    #    ENTIRE graded universe — the SAME survivor names, ungraded. vs-SPY conflates
    #    grade-skill with the survivorship tilt; basket-minus-universe isolates SKILL,
    #    because both legs share the identical survivor set. If the elite band can't
    #    beat the equal-weighted same universe, the grading adds nothing.
    uni_rets = [v for v in (_ret(g["ticker"]) for g in graded) if v is not None]
    universe_ew = round(sum(uni_rets) / len(uni_rets), 1) if uni_rets else None

    spy = _ret("SPY")
    qqq = _ret("QQQ")   # long-history Nasdaq proxy; QQQM (born ~2020) can't cover pre-2020
    return {"ok": True, "as_of": as_of, "hold_to": hold_to or "today",
            "graded": len(graded), "errors": errors,
            "n_picks": len(picks), "picks": rows,
            "basket_return_pct": basket,
            "universe_ew_return_pct": universe_ew,
            "spy_return_pct": round(spy, 1) if spy is not None else None,
            "qqq_return_pct": round(qqq, 1) if qqq is not None else None,
            "alpha_vs_universe_pp": (round(basket - universe_ew, 1) if (basket is not None and universe_ew is not None) else None),
            "alpha_vs_spy_pp": (round(basket - spy, 1) if (basket is not None and spy is not None) else None),
            "alpha_vs_qqq_pp": (round(basket - qqq, 1) if (basket is not None and qqq is not None) else None)}


def run_multi_window(windows: list, universe: list, *, min_composite: float = 80.0,
                     top_n: int | None = None) -> dict:
    """Run each as-of window, aggregate the alpha distribution. Returns a structured
    report + a human verdict on whether the edge is real, beta, or one-stock luck."""
    results = [backtest_window(w, universe, min_composite=min_composite, top_n=top_n)
               for w in windows]
    ok = [r for r in results if r.get("ok") and r.get("alpha_vs_spy_pp") is not None]
    spy_alphas = [r["alpha_vs_spy_pp"] for r in ok]
    qqq_alphas = [r["alpha_vs_qqq_pp"] for r in ok if r.get("alpha_vs_qqq_pp") is not None]
    uni_alphas = [r["alpha_vs_universe_pp"] for r in ok if r.get("alpha_vs_universe_pp") is not None]
    beat_spy = sum(1 for a in spy_alphas if a > 0)
    beat_qqq = sum(1 for a in qqq_alphas if a > 0)
    beat_uni = sum(1 for a in uni_alphas if a > 0)
    # Skill spread (survivorship-neutral): mean + a crude t-stat so we never again call
    # a thin, two-year-carried edge "significant." N is tiny — t<~2 means NOT proven.
    mean_uni = (sum(uni_alphas) / len(uni_alphas)) if uni_alphas else None
    t_uni = None
    if uni_alphas and len(uni_alphas) > 1:
        m = mean_uni
        sd = (sum((a - m) ** 2 for a in uni_alphas) / (len(uni_alphas) - 1)) ** 0.5
        t_uni = round(m / (sd / len(uni_alphas) ** 0.5), 2) if sd > 0 else None
    agg = {
        "windows_run": len(ok),
        # PRIMARY skill measure (survivorship-neutral): elite picks vs equal-weight SAME universe
        "median_alpha_vs_universe_pp": round(_stats.median(uni_alphas), 1) if uni_alphas else None,
        "mean_alpha_vs_universe_pp": round(mean_uni, 1) if mean_uni is not None else None,
        "t_stat_vs_universe": t_uni,
        "beat_universe": f"{beat_uni}/{len(uni_alphas)}" if uni_alphas else "n/a",
        # SECONDARY (survivorship-INFLATED — keep visible but never headline):
        "median_alpha_vs_spy_pp": round(_stats.median(spy_alphas), 1) if spy_alphas else None,
        "median_alpha_vs_qqq_pp": round(_stats.median(qqq_alphas), 1) if qqq_alphas else None,
        "beat_spy": f"{beat_spy}/{len(spy_alphas)}" if spy_alphas else "n/a",
        "beat_qqq": f"{beat_qqq}/{len(qqq_alphas)}" if qqq_alphas else "n/a",
    }
    return {"ok": bool(ok), "aggregate": agg, "windows": results,
            "caveats": ["vs-SPY/QQQ is survivorship-INFLATED — read alpha_vs_universe "
                        "(elite vs equal-weight SAME survivor set) as the real skill",
                        "fundamental-core score (no live-overlay dims)",
                        "price return only (no dividends)",
                        "N is tiny (<=5 windows) — t<~2 means edge is NOT statistically proven"]}


# ── scheduled monthly edge-proof refresh (DETERMINISTIC — runs off the scheduler
#    direct-fn path, NEVER the brain; hang-proof per-ticker timeout; disk-cached so
#    re-runs are fast) ───────────────────────────────────────────────────────────
import threading as _threading

# Fixed universe (winners AND strugglers, to fight survivorship) + the 5 blind
# windows. Same set as the proving run so monthly numbers stay comparable.
STD_UNIVERSE = [
    "AAPL", "MSFT", "GOOGL", "META", "NVDA", "AVGO", "V", "MA", "COST", "UNH", "LLY",
    "HD", "ADBE", "CRM", "ISRG", "INTU", "TXN", "QCOM", "AMAT", "LRCX", "BKNG", "NOW",
    "ACN", "TMO", "DHR", "MCD", "PEP", "KO", "PG", "NKE", "SBUX", "AMD", "AMZN", "ABBV",
    "ORCL", "INTC", "DIS", "PYPL", "CVS", "BA", "GE", "T", "VZ", "WBA", "MMM", "PFE",
    "CSCO", "IBM", "DG",
]
STD_WINDOWS = ["2018-07-01", "2019-07-01", "2020-07-01", "2021-07-01", "2022-07-01"]
_LATEST_F = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                          "data", "backtest_latest.json")


def _warm(tk: str, timeout: float = 30.0):
    """Warm SEC facts + price bars for tk in a daemon thread with a hard cap, so a
    no-timeout network call can NEVER hang the unattended run (the 37-min stall)."""
    done = {}

    def _go():
        try:
            grade_asof(tk, "2021-07-01")   # forces SEC companyfacts fetch+cache
            _bars(tk)                       # forces price-bar fetch+cache
            done["ok"] = True
        except Exception as e:
            done["err"] = str(e)[:80]
    th = _threading.Thread(target=_go, daemon=True)
    th.start()
    th.join(timeout)
    return None if th.is_alive() else done


def run_scheduled_backtest() -> dict:
    """Monthly edge-proof refresh. Deterministic, hang-proof, disk-cached. Persists
    the report to data/backtest_latest.json. Returns ok:True (silent NO_ACTION via the
    scheduler) when the edge holds, or ok:False with an EDGE-DEGRADE alert if the
    screen stops beating SPY -> that's the only thing worth pinging on (signal, not
    noise)."""
    if SEC is None or FIN is None:
        return {"ok": False, "error": "SEC/finance layer unavailable"}
    for b in ("SPY", "QQQ", "QQQM"):
        _warm(b, 40.0)
    warmed = [tk for tk in STD_UNIVERSE if ((_warm(tk) or {}).get("ok"))]
    if len(warmed) < 10:
        return {"ok": False, "error": f"feed degraded — only {len(warmed)} tickers warmed; skipped"}
    rep = run_multi_window(STD_WINDOWS, warmed, min_composite=80.0)
    agg = rep.get("aggregate", {})
    med_uni = agg.get("median_alpha_vs_universe_pp")   # the survivorship-neutral skill measure
    out = {
        "ok": True,
        "universe_n": len(warmed),
        "median_alpha_vs_universe_pp": med_uni,        # PRIMARY (skill)
        "mean_alpha_vs_universe_pp": agg.get("mean_alpha_vs_universe_pp"),
        "t_stat_vs_universe": agg.get("t_stat_vs_universe"),
        "beat_universe": agg.get("beat_universe"),
        "median_alpha_vs_spy_pp": agg.get("median_alpha_vs_spy_pp"),   # SECONDARY (inflated)
        "median_alpha_vs_qqq_pp": agg.get("median_alpha_vs_qqq_pp"),
        "beat_spy": agg.get("beat_spy"),
        "beat_qqq": agg.get("beat_qqq"),
        "windows": [{k: w.get(k) for k in ("as_of", "n_picks", "basket_return_pct",
                                           "universe_ew_return_pct", "spy_return_pct",
                                           "qqq_return_pct", "alpha_vs_universe_pp", "alpha_vs_spy_pp")}
                    for w in rep.get("windows", []) if w.get("ok")],
        "caveats": rep.get("caveats", []),
    }
    try:
        import datetime as _dt
        out["ran_at"] = _dt.datetime.now().astimezone().isoformat(timespec="seconds")
        _os.makedirs(_os.path.dirname(_LATEST_F), exist_ok=True)
        _json.dump(out, open(_LATEST_F, "w", encoding="utf-8"), indent=2)
    except Exception:
        pass
    # DEGRADE = the only ping: the grade lost its survivorship-neutral skill spread.
    # Gate on alpha-vs-universe (real skill), NOT vs-SPY (survivorship-inflated).
    if isinstance(med_uni, (int, float)) and med_uni <= 0:
        return {"ok": False, "error": (f"EDGE DEGRADE: monthly backtest median SKILL spread "
                                       f"(elite vs equal-weight same universe) is {med_uni}pp (<=0). "
                                       f"The grade no longer separates winners from the survivor set — "
                                       f"investigate the grader before pressing size.")}
    return out


SCHEDULER_TASKS = (
    {
        "name": "edge_backtest_monthly",
        "prompt": ("[EDGE BACKTEST — monthly] Call iron_mind_backtest.run_scheduled_backtest(). "
                   "Deterministic point-in-time edge proof; persists data/backtest_latest.json; "
                   "silent unless the edge degrades. Output exactly NO_ACTION."),
        "trigger": {"type": "interval", "minutes": 43200},   # ~30 days
        "window_note": "Monthly edge-proof refresh (deterministic direct-fn task)",
    },
)

