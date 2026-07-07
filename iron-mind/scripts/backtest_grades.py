"""Point-in-time backtest of the compounder grade engine (2026-06-09).

QUESTION: do the 8-dimension composite grades actually PREDICT forward
compounding, or just describe quality? Everything downstream (quality gate,
deploy sizing, weekly rank) trusts them on faith.

METHOD
  * Universe: current S&P 500 constituents (Finviz Elite export).
  * For each cutoff date, rebuild each name's fundamentals EXACTLY as they
    were knowable then: SEC XBRL facts filtered to filed <= cutoff
    (xbrl_capital_allocation(as_of_filed=...)), scored with the LIVE
    compounder scorers, composited with the LIVE reweighting + grade bands.
  * Forward price returns from Stooq daily closes, vs SPY.
  * Windows: 2021-07-01 -> 2024-07-01 (3y) and 2023-07-03 -> latest (~2y).

HONEST LIMITS (also stamped into the report):
  * Survivorship bias: today's constituents all survived, so the weakest
    names of 2021 are missing -> the measured top-vs-bottom spread is a
    LOWER bound on the true spread.
  * Price-only returns (no dividends) -- slightly understates low-growth
    bucket returns.
  * XBRL-only composite: the live-Finviz parts of pricing_power /
    management / balance_sheet and all of valuation (weight 0.02) are
    INSUFFICIENT in point-in-time mode; the engine's own weight rescaling
    redistributes, same as it does live for missing data.
  * Pre-2019 fiscal years (needed for trend windows behind a 2021 cutoff)
    carry some ASC-606 revenue comparability noise.

Run:  python scripts/backtest_grades.py            (full run, ~30-90 min cold)
      python scripts/backtest_grades.py --limit 25 (smoke test)
"""
from __future__ import annotations
import argparse
import csv
import io
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def _load_env(path):
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


_load_env(os.path.join(BASE, ".env"))

import iron_mind_sec as SEC          # noqa: E402
import iron_mind_compounder as CP    # noqa: E402

WINDOWS = [
    {"name": "2021_3y", "as_of": "2021-07-01", "start": "2021-07-01", "end": "2024-07-01"},
    {"name": "2023_2y", "as_of": "2023-07-03", "start": "2023-07-03", "end": "2026-06-08"},
]
OUT_DIR = os.path.join(BASE, "data", "backtests")
STOOQ_SLEEP = 0.15


def sp500_tickers() -> list[str]:
    auth = os.environ.get("FINVIZ_AUTH_TOKEN", "").strip()
    if not auth:
        raise SystemExit("FINVIZ_AUTH_TOKEN missing -- cannot pull S&P 500 universe")
    url = (f"https://elite.finviz.com/export.ashx?v=111&f=idx_sp500"
           f"&auth={urllib.parse.quote(auth)}")
    req = urllib.request.Request(url, headers={"Cookie": f"finvizauth={auth}",
                                               "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        text = r.read().decode("utf-8", "replace")
    rows = list(csv.DictReader(io.StringIO(text)))
    tks = sorted({(row.get("Ticker") or "").strip().upper() for row in rows} - {""})
    if len(tks) < 400:
        raise SystemExit(f"universe looks wrong ({len(tks)} tickers) -- aborting")
    return tks


_price_cache: dict[str, dict[str, float]] = {}


def stooq_closes(ticker: str) -> dict[str, float]:
    """date(YYYY-MM-DD) -> ADJUSTED close (Yahoo chart API: dividends + splits
    baked in -> true total-return windows). Stooq is behind a JS wall (2026-06);
    FMP historical is plan-blocked (403). Keyless Yahoo v8 works with a UA."""
    if ticker in _price_cache:
        return _price_cache[ticker]
    sym = ticker.upper().replace(".", "-")
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           f"?period1=1622505600&period2=9999999999&interval=1d")
    out: dict[str, float] = {}
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            res = (d.get("chart", {}).get("result") or [None])[0] or {}
            ts = res.get("timestamp") or []
            quote = (res.get("indicators", {}).get("quote") or [{}])[0]
            adj = (res.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose")
            closes = adj if adj else quote.get("close")
            for t, c in zip(ts, closes or []):
                if c is not None:
                    out[datetime.fromtimestamp(t).strftime("%Y-%m-%d")] = float(c)
            break
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(5.0 * (attempt + 1))
                continue
            break
        except Exception:
            break
    time.sleep(STOOQ_SLEEP)
    _price_cache[ticker] = out
    return out


def window_return(closes: dict[str, float], start: str, end: str) -> float | None:
    if not closes:
        return None
    dates = sorted(closes)
    s = next((d for d in dates if d >= start), None)
    e = next((d for d in reversed(dates) if d <= end), None)
    # Demand a real entry near the start (within 10 trading days) so late
    # IPOs / data gaps don't fake a window.
    if not s or not e or s > end or e < start or s > f"{start[:8]}{min(int(start[8:])+14, 28):02d}":
        return None
    if closes[s] <= 0:
        return None
    return closes[e] / closes[s] - 1.0


def grade_point_in_time(ticker: str, as_of: str) -> dict | None:
    cap = SEC.xbrl_capital_allocation(ticker, years=6, as_of_filed=as_of)
    if not isinstance(cap, dict) or "_error" in cap:
        return None
    years = cap.get("years") or []
    totals = cap.get("totals") or {}
    if not years:
        return None

    def _try(fn, *a):
        try:
            r = fn(*a)
            return r if isinstance(r, dict) else CP._insufficient("bad scorer output")
        except Exception as e:
            return CP._insufficient(f"backtest scorer error: {type(e).__name__}")

    scores = {
        "roic":              _try(CP._score_roic, years),
        "reinvestment":      _try(CP._score_reinvestment, years),
        "cash_conversion":   _try(CP._score_cash_conversion, years),
        "capital_intensity": _try(CP._score_capital_intensity, years),
        "pricing_power":     _try(CP._score_pricing_power, years, {}),
        "management":        _try(CP._score_management, years, totals, {}),
        "balance_sheet":     _try(CP._score_balance_sheet, {}, years),
        "valuation":         CP._insufficient("no historical market data in backtest"),
    }
    composite, integrity = CP._composite(scores)
    return {
        "ticker": ticker,
        "composite": composite,
        "grade": CP._grade(composite),
        "n_available": integrity.get("n_available"),
        "capex_missing": bool(cap.get("capex_missing")),
    }


def spearman(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 10:
        return None

    def _ranks(v):
        order = sorted(range(n), key=lambda i: v[i])
        r = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and v[order[j + 1]] == v[order[i]]:
                j += 1
            avg = (i + j) / 2 + 1
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r

    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / n, sum(ry) / n
    num = sum((rx[i] - mx) * (ry[i] - my) for i in range(n))
    dx = sum((rx[i] - mx) ** 2 for i in range(n)) ** 0.5
    dy = sum((ry[i] - my) ** 2 for i in range(n)) ** 0.5
    return num / (dx * dy) if dx and dy else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="cap universe for smoke tests")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    tickers = sp500_tickers()
    if args.limit:
        tickers = tickers[: args.limit]
    print(f"[BT] universe: {len(tickers)} tickers; windows: "
          f"{[w['name'] for w in WINDOWS]}", flush=True)

    spy = stooq_closes("SPY")
    results = {w["name"]: [] for w in WINDOWS}
    skipped = {w["name"]: {"no_grade": 0, "unscoreable": 0, "no_price": 0} for w in WINDOWS}

    for i, tk in enumerate(tickers, 1):
        closes = None
        for w in WINDOWS:
            g = grade_point_in_time(tk, w["as_of"])
            if g is None:
                skipped[w["name"]]["no_grade"] += 1
                continue
            if g["composite"] is None:
                skipped[w["name"]]["unscoreable"] += 1
                continue
            if closes is None:
                closes = stooq_closes(tk)
            r = window_return(closes, w["start"], w["end"])
            if r is None:
                skipped[w["name"]]["no_price"] += 1
                continue
            g["fwd_return"] = round(r, 4)
            results[w["name"]].append(g)
        if i % 25 == 0:
            print(f"[BT] {i}/{len(tickers)} done "
                  f"({ {k: len(v) for k, v in results.items()} })", flush=True)

    report = {"ran_at": datetime.now().isoformat(timespec="seconds"),
              "universe_n": len(tickers), "windows": {}, "skipped": skipped,
              "caveats": ["current-constituent survivorship (spread is a LOWER bound)",
                           "Yahoo ADJUSTED closes (dividends+splits included)",
                           "XBRL-only composite (live-Finviz dims insufficient, engine reweights)",
                           "pre-2019 FYs carry ASC-606 revenue comparability noise"]}

    for w in WINDOWS:
        rows = results[w["name"]]
        spy_r = window_return(spy, w["start"], w["end"])
        buckets: dict[str, list[float]] = {}
        for g in rows:
            buckets.setdefault(g["grade"], []).append(g["fwd_return"])
        bucket_stats = {
            gr: {"n": len(v), "mean": round(sum(v) / len(v), 4),
                 "median": round(statistics.median(v), 4)}
            for gr, v in sorted(buckets.items())}
        comps = [g["composite"] for g in rows]
        rets = [g["fwd_return"] for g in rows]
        rho = spearman(comps, rets)
        ranked = sorted(rows, key=lambda g: g["composite"], reverse=True)
        q = max(1, len(ranked) // 5)
        top_q = [g["fwd_return"] for g in ranked[:q]]
        bot_q = [g["fwd_return"] for g in ranked[-q:]]
        report["windows"][w["name"]] = {
            "as_of": w["as_of"], "start": w["start"], "end": w["end"],
            "n_graded_with_price": len(rows),
            "spy_return": round(spy_r, 4) if spy_r is not None else None,
            "spearman_composite_vs_return": round(rho, 3) if rho is not None else None,
            "bucket_stats": bucket_stats,
            "top_quintile": {"n": len(top_q), "mean": round(sum(top_q) / len(top_q), 4),
                              "median": round(statistics.median(top_q), 4)},
            "bottom_quintile": {"n": len(bot_q), "mean": round(sum(bot_q) / len(bot_q), 4),
                                 "median": round(statistics.median(bot_q), 4)},
            "rows": sorted(rows, key=lambda g: -(g["composite"] or 0)),
        }
        print(f"[BT] {w['name']}: n={len(rows)} spy={spy_r} rho={rho} "
              f"top_q_med={report['windows'][w['name']]['top_quintile']['median']} "
              f"bot_q_med={report['windows'][w['name']]['bottom_quintile']['median']}", flush=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = os.path.join(OUT_DIR, f"grade_backtest_{stamp}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    print(f"[BT] wrote {out_path}", flush=True)


if __name__ == "__main__":
    main()
