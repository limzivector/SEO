"""iron_mind_market_data.py — FREE, robust, multi-source market data (replaces dead Finviz Elite).

Finviz Elite died (401 token + 429 storms) 2026-07-04. This replaces it with a layered stack of
FREE, no-token, no-subscription sources that is genuinely MORE robust than a single paid vendor:

  • Universe      : SEC company_tickers.json — the official ~10.4k US-listed universe (cached 24h).
  • Fundamentals  : SEC EDGAR XBRL *frames* API — ONE call returns a concept (revenue, net income,
                    equity, liabilities, shares) for EVERY filer, so the whole-market quality screen
                    (ROIC / margin / growth / debt) runs off the SOURCE OF TRUTH, not a scraper.
  • Quotes/mcap/PE: Yahoo v7 batch (cookie+crumb) → Yahoo v8 chart (per-symbol, no crumb) → broker.

No single point of failure: any source can be down and the others carry it; nothing needs a key.
Everything is cached + paced. Prices here are for SCREENING and convenience dims — anything that
moves money still goes through the broker/reconcile_price oracle (HARD RULE #0), so a stray vendor
price can never execute a trade.

Drop-in: `quote()` and `screen_universe()` return Finviz-compatible shapes so callers don't change;
iron_mind_finance delegates to these when no live Finviz token is present (the normal state now).
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

_DIR = os.path.dirname(os.path.abspath(__file__))
_CACHE = os.path.join(_DIR, "data", "cache")
os.makedirs(_CACHE, exist_ok=True)

# SEC fair-access requires a descriptive UA with contact. Yahoo wants a browser UA.
_SEC_UA = "IronMind/1.0 (contact: ismael@vectorinstallations.com)"
_BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

_log = print
_lock = threading.Lock()

# US common-stock ticker shape: 1-5 capitals, no dash/dot/digit (excludes preferreds,
# warrants, units, class/dot tickers — a CIK carries many tickers, only common is a candidate).
_COMMON_RE = re.compile(r"[A-Z]{1,5}")

# Cross-source pacing (SEC asks <=10 req/s; Yahoo dislikes bursts).
_last_hit: dict[str, float] = {}
_MIN_GAP = {"sec": 0.12, "yahoo": 0.25}


def configure(log_fn=None):
    global _log
    if log_fn:
        _log = log_fn


def _pace(host: str):
    gap = _MIN_GAP.get(host, 0.15)
    with _lock:
        wait = gap - (time.time() - _last_hit.get(host, 0.0))
        if wait > 0:
            time.sleep(wait)
        _last_hit[host] = time.time()


def _get(url: str, ua: str, host: str, timeout: int = 25, opener=None):
    _pace(host)
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    if opener is not None:
        with opener.open(req, timeout=timeout) as r:
            return r.read()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ── disk cache (TTL) ──────────────────────────────────────────────────────────
def _cache_read(name: str, ttl_sec: float):
    p = os.path.join(_CACHE, name)
    try:
        if time.time() - os.path.getmtime(p) <= ttl_sec:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return None


def _cache_write(name: str, obj):
    try:
        p = os.path.join(_CACHE, name)
        tmp = f"{p}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, p)
    except Exception:
        pass


# ── 1. UNIVERSE (SEC official) ────────────────────────────────────────────────
_UNIVERSE_TTL = 24 * 3600


def get_universe(force: bool = False) -> list[dict]:
    """The full official US universe: [{ticker, cik, title}], ~10.4k names. SEC, cached 24h."""
    if not force:
        c = _cache_read("universe_sec.json", _UNIVERSE_TTL)
        if c:
            return c
    try:
        raw = _get("https://www.sec.gov/files/company_tickers.json", _SEC_UA, "sec")
        d = json.loads(raw)
        out = [{"ticker": (v.get("ticker") or "").upper().strip(),
                "cik": int(v.get("cik_str") or 0),
                "title": v.get("title") or ""}
               for v in d.values() if v.get("ticker")]
        out = [x for x in out if x["ticker"] and x["cik"]]
        if out:
            _cache_write("universe_sec.json", out)
        return out
    except Exception as e:
        _log(f"[MKT] SEC universe fetch failed: {e}")
        return _cache_read("universe_sec.json", ttl_sec=90 * 24 * 3600) or []


# ── 2. QUOTES (Yahoo batch w/ crumb → chart fallback) ─────────────────────────
_crumb_state: dict = {"crumb": None, "opener": None, "ts": 0.0}
_CRUMB_TTL = 25 * 60


def _yahoo_opener():
    """Cookie-jar opener + crumb (Yahoo locked v7 behind a crumb in 2024). Cached ~25m."""
    if _crumb_state["crumb"] and (time.time() - _crumb_state["ts"] < _CRUMB_TTL):
        return _crumb_state["opener"], _crumb_state["crumb"]
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [("User-Agent", _BROWSER_UA)]
    for seed in ("https://fc.yahoo.com", "https://finance.yahoo.com"):
        try:
            op.open(seed, timeout=12).read()
            break
        except Exception:
            continue
    crumb = op.open("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=12).read().decode().strip()
    if not crumb or len(crumb) > 40:
        raise RuntimeError("bad crumb")
    _crumb_state.update({"crumb": crumb, "opener": op, "ts": time.time()})
    return op, crumb


def _chunk(xs, n):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def batch_quotes(tickers: list[str]) -> dict[str, dict]:
    """{TICKER: {price, change_pct, market_cap, pe, shares, name, exch}} for many symbols.
    Yahoo v7 batch (crumb) primary; per-symbol v8 chart fallback for any misses. Best-effort:
    missing names are simply absent, never an exception."""
    out: dict[str, dict] = {}
    syms = [str(t).upper().strip() for t in (tickers or []) if str(t).strip()]
    if not syms:
        return out
    # Yahoo v7 batch (up to ~100/req)
    try:
        op, crumb = _yahoo_opener()
        for grp in _chunk(syms, 100):
            _pace("yahoo")
            u = ("https://query1.finance.yahoo.com/v7/finance/quote?symbols="
                 + urllib.parse.quote(",".join(grp)) + "&crumb=" + urllib.parse.quote(crumb))
            try:
                d = json.loads(op.open(u, timeout=20).read())
            except Exception as e:
                _log(f"[MKT] yahoo batch chunk failed ({e}) — will chart-fallback")
                continue
            for r in d.get("quoteResponse", {}).get("result", []) or []:
                s = (r.get("symbol") or "").upper()
                if not s:
                    continue
                out[s] = {
                    "price": r.get("regularMarketPrice"),
                    "change_pct": r.get("regularMarketChangePercent"),
                    "market_cap": r.get("marketCap"),
                    "pe": r.get("trailingPE"),
                    "shares": r.get("sharesOutstanding"),
                    "name": r.get("shortName") or r.get("longName"),
                    "exch": r.get("fullExchangeName"),
                    "quote_type": r.get("quoteType"),
                    "volume": r.get("regularMarketVolume"),
                    "avg_volume": r.get("averageDailyVolume3Month"),
                    "_src": "yahoo_batch",
                }
    except Exception as e:
        _log(f"[MKT] yahoo crumb/batch unavailable ({e}) — chart fallback for all")
    # v8 chart fallback for anything missing (no crumb needed)
    for s in [x for x in syms if x not in out]:
        q = _chart_quote(s)
        if q:
            out[s] = q
    return out


def _chart_quote(sym: str) -> dict | None:
    try:
        raw = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
                   "?interval=1d&range=1d", _BROWSER_UA, "yahoo", timeout=15)
        m = json.loads(raw)["chart"]["result"][0]["meta"]
        px = m.get("regularMarketPrice")
        prev = m.get("chartPreviousClose") or m.get("previousClose")
        chg = ((px - prev) / prev * 100.0) if (px and prev) else None
        return {"price": px, "change_pct": chg, "market_cap": None, "pe": None,
                "shares": None, "name": m.get("shortName"), "exch": m.get("exchangeName"),
                "volume": m.get("regularMarketVolume"), "avg_volume": None, "_src": "yahoo_chart"}
    except Exception:
        return None


# ── LIVE FUNDAMENTALS (restore the forward feed the compounder's live_snapshot + cyclical ──
# override read — the 7/4 vendor swap dropped these deep fields, blinding the override so MU's
# trailing-trough F leaked through). One free Yahoo quoteSummary call carries forward EPS growth
# (the override's key gate) + live margins/returns, in FINVIZ-COMPATIBLE keys.
def _yahoo_quote_summary(ticker: str) -> dict | None:
    try:
        op, crumb = _yahoo_opener()
        u = ("https://query1.finance.yahoo.com/v10/finance/quoteSummary/"
             + urllib.parse.quote(ticker)
             + "?modules=earningsTrend,financialData,defaultKeyStatistics&crumb="
             + urllib.parse.quote(crumb))
        _pace("yahoo")
        d = json.loads(op.open(u, timeout=20).read())
        return (d.get("quoteSummary", {}).get("result") or [None])[0]
    except Exception as e:
        _log(f"[MKT] yahoo quoteSummary({ticker}) failed: {e}")
        return None


_LF_TTL = 6 * 3600


def live_fundamentals(ticker: str) -> dict:
    """Live fundamental snapshot in FINVIZ-COMPATIBLE keys — what the compounder's live_snapshot
    and cyclical override consume. Free (Yahoo quoteSummary), cached 6h per ticker so a full
    rank doesn't burst Yahoo into a rate-limit. Returns {} if unavailable (the feed then reads
    dark exactly as before — fail-open, never fabricates a number)."""
    tk = str(ticker or "").upper().strip()
    if not tk:
        return {}
    _cn = f"livefund_{tk}.json"
    _c = _cache_read(_cn, _LF_TTL)
    if _c is not None:
        return _c
    r = _yahoo_quote_summary(tk)
    if not r:
        return {}
    fd = r.get("financialData") or {}
    et = {t.get("period"): ((t.get("growth") or {}).get("raw"))
          for t in ((r.get("earningsTrend") or {}).get("trend") or [])}

    def _pct(node, key):
        v = (node.get(key) or {}).get("raw")
        return f"{v * 100:.2f}%" if isinstance(v, (int, float)) else ""

    out = {}
    if isinstance(et.get("+1y"), (int, float)):          # forward NTM EPS growth — the override's gate
        out["EPS Growth Next Year"] = f"{et['+1y'] * 100:.2f}%"
    if isinstance(et.get("+5y"), (int, float)):
        out["EPS Growth Next 5 Years"] = f"{et['+5y'] * 100:.2f}%"
    gm, pm = _pct(fd, "grossMargins"), _pct(fd, "profitMargins")
    if gm:
        out["Gross Margin"] = gm
    if pm:
        out["Profit Margin"] = pm
    # operating margin only if it passes the basic sanity gate (op <= gross; Yahoo sometimes noisy)
    om_raw = (fd.get("operatingMargins") or {}).get("raw")
    gm_raw = (fd.get("grossMargins") or {}).get("raw")
    if isinstance(om_raw, (int, float)) and (not isinstance(gm_raw, (int, float)) or om_raw <= gm_raw + 1e-9):
        out["Operating Margin"] = f"{om_raw * 100:.2f}%"
    roe = _pct(fd, "returnOnEquity")
    if roe:                                              # ROE as the live ROIC proxy (Yahoo has no ROIC)
        out["Return on Invested Capital"] = roe
    if out:                                              # cache only a real payload — never memoize a dark read
        _cache_write(_cn, out)
    return out


# ── DRAWDOWN OFF THE RECENT HIGH (restore the add-engine's dip source) ─────────
# The 7/4 Finviz retirement dropped the scraped "50-Day High"/"52-Week High" distance
# fields that iron_mind_add_engine._drawdown_off_50d_high read — silently blinding the
# daily add-on-quality scan (every name returned no drawdown -> false-empty). This
# recomputes a TRUE trailing-N-day high (and the 52-week high) from the FREE Yahoo daily
# chart series. Its own 3h cache keeps the extra chart call OFF the hot quote() path —
# only the once-daily drawdown scan (~20 names) pays for it.
_HILO_TTL = 3 * 3600


def pct_off_high(ticker: str, window: int = 50) -> dict:
    """Distance below the trailing `window`-trading-day high AND the 52-week high, from
    the free Yahoo daily chart. Returns e.g.
      {"ticker","last","high_50d","pct_off_50d_high","high_52w","pct_off_52w_high",
       "n_bars","_source":"yahoo_chart"}
    with pct_off_* <= 0 (0 = at the high, -12.9 = 12.9% below). Returns {} on any
    failure — fail-open, the caller then reads dark exactly as before, never a fake 0."""
    tk = str(ticker or "").upper().strip()
    if not tk:
        return {}
    cn = f"hilo_{tk}_{window}.json"
    c = _cache_read(cn, _HILO_TTL)
    if c is not None:
        return c
    try:
        raw = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}"
                   "?interval=1d&range=3mo", _BROWSER_UA, "yahoo", timeout=20)
        res = json.loads(raw)["chart"]["result"][0]
        meta = res.get("meta") or {}
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        highs = [h for h in (q.get("high") or []) if isinstance(h, (int, float))]
        closes = [x for x in (q.get("close") or []) if isinstance(x, (int, float))]
        last = meta.get("regularMarketPrice")
        if not isinstance(last, (int, float)):
            last = closes[-1] if closes else None
        if not highs or not isinstance(last, (int, float)) or last <= 0:
            return {}
        hi_n = max(highs[-window:])
        wk52 = meta.get("fiftyTwoWeekHigh")
        out = {
            "ticker": tk,
            "last": round(float(last), 4),
            f"high_{window}d": round(float(hi_n), 4) if hi_n else None,
            f"pct_off_{window}d_high": (round((last / hi_n - 1.0) * 100.0, 2)
                                        if hi_n else None),
            "high_52w": round(float(wk52), 4) if isinstance(wk52, (int, float)) else None,
            "pct_off_52w_high": (round((last / float(wk52) - 1.0) * 100.0, 2)
                                 if isinstance(wk52, (int, float)) and wk52 else None),
            "n_bars": len(closes),
            "_source": "yahoo_chart",
        }
        _cache_write(cn, out)
        return out
    except Exception as e:
        _log(f"[MKT] pct_off_high({tk}) failed: {e}")
        return {}


# ── 3. FINVIZ-COMPATIBLE QUOTE (drop-in for finviz_quote) ─────────────────────
def _fmt_mcap(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    if v <= 0:
        return ""
    for suf, div in (("T", 1e12), ("B", 1e9), ("M", 1e6)):
        if v >= div:
            return f"{v / div:.2f}{suf}"
    return f"{v:.0f}"


def quote(ticker: str, deep: bool = True) -> dict:
    """Finviz-compatible fundamental snapshot from FREE sources. Keys mirror the Finviz quote
    fields callers already read (Price, Change, Market Cap, P/E, Volume, Sector, ...). With
    deep=True (default) it ALSO merges the LIVE fundamentals the grader's live_snapshot + cyclical
    override consume (ROIC/margins/forward EPS growth) — the fields the 7/4 vendor swap had dropped.
    Returns {"_error": ...} only if the ticker can't be priced at all."""
    tk = str(ticker or "").upper().strip()
    if not tk:
        return {"_error": "empty ticker"}
    bq = batch_quotes([tk]).get(tk)
    if not bq or bq.get("price") in (None, 0):
        return {"_error": f"no free quote for {tk}"}
    chg = bq.get("change_pct")
    out = {
        "Ticker": tk,
        "Company": bq.get("name") or "",
        "Price": f"{float(bq['price']):.2f}" if bq.get("price") else "",
        "Change": f"{float(chg):.2f}%" if chg is not None else "",
        "Market Cap": _fmt_mcap(bq.get("market_cap")),
        "P/E": f"{float(bq['pe']):.2f}" if bq.get("pe") else "",
        "Volume": str(bq.get("volume") or ""),
        "Average Volume": str(bq.get("avg_volume") or ""),
        "_market_cap_usd": float(bq["market_cap"]) if bq.get("market_cap") else None,
        "_shares": bq.get("shares"),
        "_source": bq.get("_src", "market_data"),
    }
    if deep:                     # restore the deep forward feed (live_snapshot + cyclical override)
        try:
            lf = live_fundamentals(tk)
            if lf:
                out.update(lf)
                out["_live_fundamentals"] = True
        except Exception:
            pass
    return out


# ── 4. SEC-FRAMES QUALITY SCREEN (drop-in for finviz_screen_universe) ─────────
_FRAMES_TTL = 20 * 3600


def _frame(concept: str, unit: str, period: str) -> dict:
    """SEC XBRL frame: {CIK(int): value} for a concept across ALL filers in one period. Cached."""
    name = f"frame_{concept}_{unit}_{period}.json".replace("/", "_")
    c = _cache_read(name, _FRAMES_TTL)
    if c is not None:
        return {int(k): v for k, v in c.items()}
    try:
        url = f"https://data.sec.gov/api/xbrl/frames/us-gaap/{concept}/{unit}/{period}.json"
        d = json.loads(_get(url, _SEC_UA, "sec"))
        out = {}
        for row in d.get("data", []) or []:
            cik = row.get("cik")
            val = row.get("val")
            if cik is not None and val is not None:
                out[int(cik)] = float(val)
        _cache_write(name, {str(k): v for k, v in out.items()})
        return out
    except urllib.error.HTTPError as e:
        if e.code != 404:   # 404 = that period simply isn't filed yet (expected as we probe newest-first)
            _log(f"[MKT] SEC frame {concept}/{period} HTTP {e.code}")
        return {}
    except Exception as e:
        _log(f"[MKT] SEC frame {concept}/{period} failed: {e}")
        return {}


def _latest_frame(concept: str, unit: str, periods: list[str]) -> dict:
    """Try periods newest-first; return the first non-empty frame (data lags a quarter or two)."""
    for p in periods:
        f = _frame(concept, unit, p)
        if f:
            return f
    return {}


def _recent_periods(instant: bool):
    """Recent CY period ids to try, newest first. Instant (balance-sheet) uses ...I; duration uses CY."""
    y = datetime.now(timezone.utc).year
    out = []
    for yr in (y, y - 1):
        if instant:
            out += [f"CY{yr}Q{q}I" for q in (4, 3, 2, 1)]
        else:
            out += [f"CY{yr}", f"CY{yr}Q4", f"CY{yr}Q3"]
    return out


def screen_universe(filters: dict, max_results: int = 100) -> dict:
    """Finviz-compatible quality screen built on SEC frames (official) + Yahoo mcap band. Honors
    the same filter intents finviz used: market_cap band, roic_min, debt_eq_max, profit_margin_min,
    sales_growth_5y_past_min. Returns {tickers:[{Ticker, Sector, "Market Cap", ...}], count, ...}.
    Degrades gracefully: if frames are unavailable it still returns an mcap-banded liquid pool
    (never the old 45-name cliff)."""
    filters = filters or {}
    uni = get_universe()
    if not uni:
        return {"_error": "SEC universe unavailable", "tickers": [], "count": 0}
    by_cik = {u["cik"]: u for u in uni}

    # Pull the quality frames once (each is ONE call for the whole market, cached ~20h).
    ni = _latest_frame("NetIncomeLoss", "USD", _recent_periods(False))
    rev = _latest_frame("Revenues", "USD", _recent_periods(False)) or \
        _latest_frame("RevenueFromContractWithCustomerExcludingAssessedTax", "USD", _recent_periods(False))
    eq = _latest_frame("StockholdersEquity", "USD", _recent_periods(True))
    liab = _latest_frame("Liabilities", "USD", _recent_periods(True))
    # 5y-ago revenue for growth
    y = datetime.now(timezone.utc).year
    rev5 = _latest_frame("Revenues", "USD", [f"CY{y - 5}", f"CY{y - 6}"]) or \
        _latest_frame("RevenueFromContractWithCustomerExcludingAssessedTax", "USD", [f"CY{y - 5}", f"CY{y - 6}"])

    roic_min = float(filters.get("roic_min", 0) or 0)            # % (NI/equity proxy)
    de_max = float(filters.get("debt_eq_max", 9e9) or 9e9)
    pm_min = float(filters.get("profit_margin_min", -9e9) or -9e9)   # %
    g5_min = float(filters.get("sales_growth_5y_past_min", -9e9) or -9e9)  # %
    frames_ok = bool(ni or rev or eq)

    prelim = []   # (cik, ticker) passing the SEC-fundamental gate
    for cik, u in by_cik.items():
        if frames_ok:
            e = eq.get(cik)
            r = rev.get(cik)
            n = ni.get(cik)
            if e and e > 0 and n is not None:
                roic = n / e * 100.0
                if roic < roic_min:
                    continue
            if liab.get(cik) is not None and e and e > 0:
                if (liab[cik] / e) > de_max:
                    continue
            if r and r > 0 and n is not None:
                if (n / r * 100.0) < pm_min:
                    continue
            if g5_min > -9e8 and isinstance(r, (int, float)) and r > 0 and rev5.get(cik, 0) > 0:
                ratio = r / rev5[cik]
                if ratio > 0:                       # guard: (neg)**0.2 is complex in Python
                    cagr = (ratio ** 0.2 - 1) * 100.0
                    if cagr < g5_min:
                        continue
        # COMMON-STOCK shape only: 1-5 plain letters. Excludes preferreds (GS-PD),
        # warrants/units (-W/-U), and dot/class tickers — a CIK carries many tickers and
        # only the common is an investment candidate.
        if _COMMON_RE.fullmatch(u["ticker"]):
            prelim.append(u["ticker"])
    # cap the prelim pool we price (mcap band needs a quote); keep it bounded for pacing
    prelim = list(dict.fromkeys(prelim))[: max(max_results * 8, 600)]

    # Market-cap band via Yahoo batch.
    cap_lo, cap_hi = _mcap_band(filters.get("market_cap_min"), filters.get("market_cap_max"))
    q = batch_quotes(prelim)
    rows = []
    for tk in prelim:
        info = q.get(tk)
        if not info:
            continue
        # Require a REAL, in-band Yahoo market cap on a US common-equity listing. This drops the
        # untradeable junk (OTC/foreign shells, preferreds Yahoo half-covers) that has no live
        # market — a name we can't even price is not an investment candidate.
        mc = info.get("market_cap")
        if not (isinstance(mc, (int, float)) and cap_lo <= mc <= cap_hi):
            continue
        if info.get("quote_type") and info["quote_type"] != "EQUITY":
            continue
        exch = (info.get("exch") or "")
        if "OTC" in exch or "Pink" in exch:
            continue
        rows.append({
            "Ticker": tk,
            "Company": info.get("name") or by_cik_title(by_cik, tk),
            "Market Cap": _fmt_mcap(mc),
            "P/E": f"{float(info['pe']):.2f}" if info.get("pe") else "",
            "Price": f"{float(info['price']):.2f}" if info.get("price") else "",
            "_market_cap_usd": mc,
        })
        if len(rows) >= max_results:
            break
    return {"tickers": rows, "count": len(rows),
            "total_match_estimate": len(prelim),
            "source": "sec_frames+yahoo" if frames_ok else "yahoo_mcap_band"}


def by_cik_title(by_cik: dict, ticker: str) -> str:
    for u in by_cik.values():
        if u.get("ticker") == ticker:
            return u.get("title", "")
    return ""


def _mcap_band(mn, mx):
    """Translate Finviz-style mcap tokens (or raw $) to (lo, hi) in dollars."""
    tok = {"nano": (0, 5e7), "micro": (5e7, 3e8), "small": (3e8, 2e9),
           "mid": (2e9, 1e10), "large": (1e10, 2e11), "mega": (2e11, 9e15),
           "midunder": (0, 1e10), "smallunder": (0, 2e9), "largeover": (1e10, 9e15)}
    lo, hi = 0.0, 9e15
    if isinstance(mn, str) and mn in tok:
        lo, hi = tok[mn]
    else:
        try:
            lo = float(mn)
        except (TypeError, ValueError):
            pass
    try:
        if mx is not None:
            hi = float(mx)
    except (TypeError, ValueError):
        pass
    return lo, hi


# Public surface used by iron_mind_finance delegation.
def available() -> bool:
    """Cheap readiness check — True if the SEC universe is reachable/cached."""
    return bool(get_universe())
