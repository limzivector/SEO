"""
Iron Mind v12.0 — Wealth Compounding Engine

Portfolio + thesis data layer and read-only market tooling for the compounder.

Two components:

  1. PORTFOLIO STORE  — data/portfolio.json
     All positions with shares, avg cost, conviction, hold notes.
     Updated via update_portfolio_position() after each RH screenshot review.

  2. THESIS ENGINE  — data/thesis.json
     Investment thesis per ticker, in Alex's voice. Advisory context for a trade
     discussion (add_thesis to write; get_position reads it alongside a position).

NOTE (2026-06): the legacy 48-hour `check_trade_thesis` "trade firewall" (plus
get_thesis / get_all_theses) was REMOVED per operator decision. It was orphaned
(never registered in WEALTH_TOOL_IMPLS) and imposed no live hold, so trade
discussion and proposals proceed with no behavioral cooldown. Real-money ORDER
EXECUTION is still gated by the v6 `propose_trade` two-key approval and the
compounder kill-switch (COMPOUNDER_EXECUTION_ENABLED, default OFF) — those are
the execution safety gates and remain in force.

Design rules:
  - No live price fetching at rest. Portfolio values updated by Alex after RH screenshots.
  - Thesis is written in Alex's voice, from Alex's conviction, not hedge-fund boilerplate.
"""
from __future__ import annotations

import json
import os
import re
import time
import threading
import urllib.request

# Phase 14 — shared decision router (replaces local _create_decision)
try:
    import iron_mind_cc_decisions as _DECISIONS
except ImportError:
    _DECISIONS = None
import urllib.parse
import urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")


_FINVIZ_GLITCH_THRESHOLD = 0.35   # >35% Finviz-vs-broker gap = likely glitch


def _reconcile_holding_price(finviz_px, broker_px) -> tuple[float, str]:
    """Pick the per-holding price for portfolio valuation, cross-checking the
    fresher Finviz quote against the broker's own implied price (a genuinely
    independent source already in hand from rh_equity/shares).

    - Finviz present, agrees with broker (or no broker): use Finviz (fresher).
    - Finviz present but >35% off the broker: almost never a real intraday move
      on a held position -- it's a Finviz glitch (wrong symbol, missed split,
      decimal error). Trust the broker (executable truth) and flag it.
    - Finviz missing: fall back to the broker's cached price.

    Returns (price, price_source). Never raises."""
    try:
        fpx = float(finviz_px) if finviz_px else 0.0
    except Exception:
        fpx = 0.0
    try:
        bpx = float(broker_px) if broker_px else 0.0
    except Exception:
        bpx = 0.0
    if fpx > 0:
        if bpx > 0 and abs(fpx / bpx - 1.0) > _FINVIZ_GLITCH_THRESHOLD:
            return bpx, "broker_finviz_divergence"
        return fpx, "finviz_live"
    return (bpx if bpx > 0 else 0.0), "robinhood_cache"


def _log(msg: str) -> None:
    """Reuse finance's configured log sink (falls back to print)."""
    try:
        import iron_mind_finance as _F
        _F._log(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass

PORTFOLIO_F = os.path.join(DATA_DIR, "portfolio.json")
THESIS_F    = os.path.join(DATA_DIR, "thesis.json")
TRADES_F    = os.path.join(DATA_DIR, "trade_queue.json")
NOTES_F     = os.path.join(DATA_DIR, "market_notes.json")
AGENTIC_SLEEVE_F = os.path.join(DATA_DIR, "agentic_sleeve.json")
# LIVE OAuth book cache (2026-06-16): the household holdings (individual + roth)
# pulled from the official Robinhood OAuth MCP -- the SOURCE OF TRUTH, written by
# the scheduled brain refresh (refresh_book_from_oauth) and read by
# _sync_portfolio_from_rh in preference to the legacy robin_stocks login.
OAUTH_HOLDINGS_F = os.path.join(DATA_DIR, "oauth_holdings.json")

_lock = threading.Lock()
_LOG  = print
_AGENT_FN = None
_TG_SEND  = None
_BROWSER_FN = None

# Supabase constants — matches iron_mind_supabase.py
SUPABASE_HOST = "ilbrtyoeqrbkbbotoopu.supabase.co"
BASE_URL = f"https://{SUPABASE_HOST}/rest/v1"
IM_DECISIONS_TABLE = "im_decisions"

# Trade action constants
ACTION_BUY_ADD  = "buy_add"      # Adding to existing position on a dip — 4h hold, fast-track if thesis aligned
ACTION_BUY_NEW  = "buy_new"      # New position — 48h hold always
ACTION_SELL     = "sell"         # Any sell — 48h hold always
ACTION_BUY_BTC  = "buy_btc"     # BTC/IBIT DCA — 2h hold (thesis is DCA, low friction)


def configure(agent_fn=None, tg_send_fn=None, log_fn=None, browser_fn=None):
    global _AGENT_FN, _TG_SEND, _LOG, _BROWSER_FN
    if agent_fn: _AGENT_FN = agent_fn
    if tg_send_fn: _TG_SEND = tg_send_fn
    if log_fn: _LOG = log_fn
    if browser_fn: _BROWSER_FN = browser_fn

# ════════════════════════════════════════════════════════════════
# FILE HELPERS
# ════════════════════════════════════════════════════════════════

def _load(fp, default):
    try:
        if os.path.exists(fp):
            with open(fp, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        _LOG(f"[WEALTH/_load] {fp}: {e}")
    return default

def _save(fp, data):
    with _lock:
        try:
            tmp = fp + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                try: os.fsync(f.fileno())
                except (OSError, AttributeError): pass
            os.replace(tmp, fp)
            return True
        except Exception as e:
            _LOG(f"[WEALTH/_save] {fp}: {e}")
            return False

_btc_price_cache = {"ts": 0.0, "price": None, "src": None}
_BTC_PRICE_TTL = 600  # 10 min -- crypto trades 24/7; don't hammer the API per read


def _live_crypto_price(symbol="BTC"):
    """Live USD spot for a crypto symbol from a free, no-auth API.
    Tries Coinbase -> Kraken -> Coingecko. Cached 10 min. Returns
    (price_float, source_str) or (None, None) if every source fails.

    Robinhood's equity feed does not return crypto, so quantity stays manually
    tracked -- but the PRICE no longer goes stale: it is fetched online here."""
    import time as _t
    s = symbol.upper().replace("-USD", "")
    now = _t.time()
    c = _btc_price_cache
    if s == "BTC" and c["price"] and (now - c["ts"]) < _BTC_PRICE_TTL:
        return c["price"], c["src"]
    kraken_pair = "XBTUSD" if s == "BTC" else f"{s}USD"
    cg_id = {"BTC": "bitcoin", "ETH": "ethereum"}.get(s, s.lower())
    sources = [
        (f"https://api.coinbase.com/v2/prices/{s}-USD/spot",
         lambda d: float(d["data"]["amount"]), "coinbase"),
        (f"https://api.kraken.com/0/public/Ticker?pair={kraken_pair}",
         lambda d: float(next(iter(d["result"].values()))["c"][0]), "kraken"),
        (f"https://api.coingecko.com/api/v3/simple/price?ids={cg_id}&vs_currencies=usd",
         lambda d: float(d[cg_id]["usd"]), "coingecko"),
    ]
    import json as _j
    import urllib.request as _u
    for url, parse, src in sources:
        try:
            req = _u.Request(url, headers={"User-Agent": "iron-mind/1.0"})
            with _u.urlopen(req, timeout=6) as r:
                px = parse(_j.loads(r.read().decode("utf-8")))
            if px and px > 0:
                if s == "BTC":
                    c.update(ts=now, price=px, src=src)
                return px, src
        except Exception:
            continue
    return None, None


_eq_price_cache = {"ts": 0.0, "prices": {}}
_EQ_PRICE_TTL = 300  # 5 min -- real-time enough for advice without hammering Finviz


def _finviz_pace():
    """Route wealth's Elite calls through the SAME process-wide Finviz pacer used by
    the finance cold-sweep path, so a portfolio price pull and a compounder grade
    sweep can never burst Elite into a 429 together (2026-06-17 anti-burst)."""
    try:
        import iron_mind_finance as _F
        _F._finviz_pace()
    except Exception:
        pass


def _finviz_bulk_prices(tickers):
    """Live Finviz Elite prices for a list of equity tickers -> {ticker: price}.
    One bulk CSV call (the paid Elite export -- real-time, no scrape rate-limits),
    cached 5 min. Returns {} if FINVIZ_AUTH_TOKEN is unset or the fetch fails, so
    the caller falls back to the broker price per ticker."""
    import time as _t
    want = {str(t).upper().strip() for t in (tickers or []) if t}
    if not want:
        return {}
    now = _t.time()
    c = _eq_price_cache
    if c["prices"] and (now - c["ts"]) < _EQ_PRICE_TTL and want.issubset(c["prices"].keys()):
        return {t: c["prices"][t] for t in want if t in c["prices"]}
    auth = _get_finviz_auth()
    if not auth:
        return {}
    try:
        tl = ",".join(sorted(want))
        url = f"https://elite.finviz.com/export.ashx?v=150&t={urllib.parse.quote(tl)}&auth={urllib.parse.quote(auth)}"
        req = urllib.request.Request(
            url, headers={"Cookie": f"finvizauth={auth}", "User-Agent": "Mozilla/5.0"})
        _finviz_pace()
        with urllib.request.urlopen(req, timeout=15) as r:
            parsed = _parse_finviz_csv(r.read().decode("utf-8"))
        out = {t: v["price"] for t, v in parsed.items() if v.get("price")}
        if out:
            merged = dict(c["prices"]); merged.update(out)
            c.update(ts=now, prices=merged)
        return out
    except Exception:
        return {}


def _now():
    return datetime.now(PACIFIC)

def _now_iso():
    return _now().isoformat(timespec="seconds")

# ════════════════════════════════════════════════════════════════
# PORTFOLIO TOOLS
# ════════════════════════════════════════════════════════════════

_RH_SYNC_FAIL_TS = 0.0           # last RH-sync failure (epoch); 0 = none/cleared
_RH_SYNC_FAIL_COOLDOWN = 900     # after a failure, don't re-attempt for 15 min
_LAST_SYNC_TS = 0.0              # last SUCCESSFUL sync (epoch)
_LAST_SYNC_RESULT = None         # its status dict
_SYNC_DEDUP_SEC = 10             # within this window, reuse the just-built result


def apply_oauth_book(parsed: dict) -> dict:
    """Transform a LIVE Robinhood OAuth-MCP pull into the household book cache.

    `parsed` = {"accounts":[{account_number,type,buying_power}],
                "positions":[{ticker,shares,account,average_buy_price}]} where
    `account` is one of individual / roth / agentic. Writes the main+roth holdings
    to OAUTH_HOLDINGS_F in the rh_holdings() shape (consumed by
    _sync_portfolio_from_rh) and the agentic slice via save_agentic_sleeve. Pure
    data write -- NO trade authority, touches no account.

    VALIDATES HARD before writing (2026-06-16 incident discipline): refuses an
    empty pull or one with no main/roth rows, so a partial/garbled OAuth response
    can never wipe the book. Returns a status dict."""
    if not isinstance(parsed, dict):
        return {"ok": False, "error": "parsed not a dict"}
    positions = parsed.get("positions") or []
    accounts = parsed.get("accounts") or []
    if not isinstance(positions, list) or not positions:
        return {"ok": False, "error": "no positions in OAuth pull -- refused (won't wipe book)"}

    def _acct(p):
        return str((p or {}).get("account", "")).lower().strip()

    book_pos = [p for p in positions if _acct(p) in
                ("individual", "taxable", "main", "roth", "roth_ira")]
    agentic_pos = [p for p in positions if _acct(p) == "agentic"]
    types_seen = sorted({_acct(p) for p in positions})
    if not book_pos:
        return {"ok": False, "error": f"no main/roth positions (types={types_seen}) -- refused"}

    holdings: dict = {}
    for p in book_pos:
        tk = str(p.get("ticker", "")).upper().strip()
        if not tk:
            continue
        try:
            sh = float(p.get("shares") or 0)
        except (TypeError, ValueError):
            sh = 0.0
        if sh <= 0:
            continue
        atype = "roth_ira" if _acct(p) in ("roth", "roth_ira") else "taxable"
        try:
            avg = float(p.get("average_buy_price") or p.get("avg_buy_price")
                        or p.get("avg_cost") or 0)
        except (TypeError, ValueError):
            avg = 0.0
        try:
            mv = float(p.get("market_value") or 0)
        except (TypeError, ValueError):
            mv = 0.0
        h = holdings.setdefault(tk, {"shares": 0.0, "_cost": 0.0, "_mv": 0.0, "accounts": []})
        h["shares"] += sh
        h["_cost"] += avg * sh
        h["_mv"] += mv
        h["accounts"].append({"type": atype, "shares": round(sh, 6)})
    if not holdings:
        return {"ok": False, "error": "no positive-share book positions -- refused"}
    for tk, h in holdings.items():
        sh = h["shares"]
        h["avg_buy_price"] = round(h["_cost"] / sh, 4) if sh else 0.0
        # equity = CURRENT market value from OAuth (not cost basis) so the price
        # fallback (equity/shares) is the live price, not avg cost -- _sync overlays
        # Finviz on top, and the divergence guard compares like-for-like. 0 if the
        # feed omitted it -> _sync prices purely off Finviz.
        h["equity"] = round(h["_mv"], 2)
        h["shares"] = round(sh, 6)
        del h["_cost"]
        del h["_mv"]

    book_cash = 0.0
    for a in (accounts or []):
        if str(a.get("type", "")).lower().strip() == "agentic" or \
                str(a.get("account_number", "")) == "440425833":
            continue
        try:
            book_cash += float(a.get("buying_power") or 0)
        except (TypeError, ValueError):
            pass

    # SHRINK GUARD (2026-07-02): the checks above stop a FULLY empty pull, but a PARTIAL /
    # paginated / rate-limited OAuth response (say 3 rows when the book has 15) would still
    # overwrite the last-good cache with a truncated book — poisoning every downstream reader.
    # A real book does not lose half its names in one refresh (liquidations are gradual), so a
    # >50% drop vs a healthy prior cache reads as a degraded pull: keep the last-good, refuse.
    try:
        _prior = _load(OAUTH_HOLDINGS_F, None)
        _prior_n = len((_prior or {}).get("holdings") or {}) if isinstance(_prior, dict) and _prior.get("ok") else 0
    except Exception:
        _prior_n = 0
    _new_n = len(holdings)
    if _prior_n >= 5 and _new_n < _prior_n * 0.5:
        _log(f"[WEALTH] OAuth book shrink refused: {_prior_n}->{_new_n} names "
             f"(partial pull?) -- kept last-good cache")
        return {"ok": False, "error": (f"book shrank {_prior_n}->{_new_n} names in one pull "
                f"(partial/degraded OAuth response) -- refused to overwrite the cache"),
                "prior_tickers": _prior_n, "pulled_tickers": _new_n, "types": types_seen}

    d = {"ok": True, "holdings": holdings, "total_cash_usd": round(book_cash, 2),
         "as_of": _now_iso(), "source": "robinhood_oauth_mcp"}
    _save(OAUTH_HOLDINGS_F, d)

    sleeve_n = 0
    if agentic_pos:
        ag = []
        for p in agentic_pos:
            try:
                ag.append({"ticker": p.get("ticker"), "shares": float(p.get("shares") or 0),
                           "avg_cost": p.get("average_buy_price") or p.get("avg_cost")})
            except (TypeError, ValueError):
                continue
        # CROSS-PROCESS RACE GUARD (2026-06-17): the TRADER process also writes this
        # sleeve after a fill (its post-fill counts are the freshest truth). Don't let
        # this refresh clobber a trader write from the last 2 min -- skip if the
        # on-disk sleeve was just updated. (os.replace is atomic, so no torn file; this
        # only prevents a benign last-writer-wins revert to seconds-stale counts.)
        try:
            _existing = _load_agentic_sleeve()
            _sa = (_existing.get("_meta") or {}).get("synced_at") or ""
            _recent = False
            if _sa:
                from datetime import datetime as _dt
                _ts = _dt.fromisoformat(_sa)
                _recent = (_dt.now(_ts.tzinfo) - _ts).total_seconds() < 120
            if _recent:
                _log("[WEALTH] OAuth refresh skipped agentic sleeve write -- trader wrote it <2min ago")
                sleeve_n = len(_existing.get("positions") or [])
            else:
                save_agentic_sleeve(ag, account_number="440425833", synced_at=_now_iso())
                sleeve_n = len([x for x in ag if (x.get("shares") or 0) > 0])
        except Exception as e:
            _log(f"[WEALTH] agentic sleeve write failed: {e}")
    return {"ok": True, "book_tickers": len(holdings), "agentic_tickers": sleeve_n,
            "types": types_seen, "book_cash": round(book_cash, 2)}


def _read_fresh_oauth_holdings(max_age_h: float = 6.0):
    """Return the OAuth book cache in rh_holdings() shape if it's fresh enough,
    else None (caller falls back to robin_stocks). The cache is the SOURCE OF
    TRUTH when present and recent."""
    try:
        d = _load(OAUTH_HOLDINGS_F, None)
        if not (isinstance(d, dict) and d.get("ok") and d.get("holdings")):
            return None
        from datetime import datetime
        as_of = d.get("as_of") or ""
        ts = datetime.fromisoformat(as_of) if as_of else None
        if ts is None:
            return None
        age_h = (datetime.now(ts.tzinfo) - ts).total_seconds() / 3600.0
        if age_h > max_age_h:
            return None
        return d
    except Exception:
        return None


def _sync_portfolio_from_rh():
    """Refresh portfolio.json positions from LIVE Robinhood -- the source of truth.

    Why this exists: portfolio.json used to be a MANUALLY maintained mirror and
    had drifted badly (NVDA/AMZN showed only the Roth lot ~$5.9k while the real
    combined position was ~$64k; Roth rows were null-priced duplicates; buying
    power read a stale $1,193 when settled cash was ~$0). The broker is the only
    trustworthy source, so we pull it on read.

    Behavior:
      - One aggregated row per equity ticker (shares/avg/price/value/accounts
        straight from Robinhood across Individual + Roth IRA).
      - theme/thesis/notes metadata is carried over from the prior row.
      - Holds Robinhood's equity feed does NOT return (e.g. BTC crypto, tracked
        manually) are carried forward and flagged live=False so they are never
        mistaken for broker-confirmed data.
      - summary totals + buying_power are recomputed from live data.

    Cheap: rh_holdings() is disk-cached 24h, so this logs in at most once a day.
    Never raises. Returns a small status dict."""
    global _RH_SYNC_FAIL_TS, _LAST_SYNC_TS, _LAST_SYNC_RESULT
    # DEDUP (2026-06-17): get_household() calls get_portfolio() which calls this, and
    # the brain may also call get_portfolio separately in the same turn -> the rebuild
    # ran 2-3x with byte-identical output. If we synced successfully <10s ago, reuse
    # it (portfolio.json is already current on disk).
    if _LAST_SYNC_RESULT is not None and (time.time() - _LAST_SYNC_TS) < _SYNC_DEDUP_SEC:
        return _LAST_SYNC_RESULT
    # SOURCE OF TRUTH = the live Robinhood OAuth feed (2026-06-16). The scheduled
    # brain refresh writes the household holdings (individual + roth, all live via
    # the official OAuth MCP) to OAUTH_HOLDINGS_F. Prefer that fresh cache; fall back
    # to the legacy robin_stocks login only if the OAuth cache is missing/stale.
    d = _read_fresh_oauth_holdings(max_age_h=6)
    _oauth_used = d is not None
    if not _oauth_used:
        try:
            import iron_mind_robinhood as RH
            if not RH.rh_credentials_present():
                return {"ok": False, "source": "static", "reason": "no_rh_credentials_and_no_oauth_cache"}
            # FAIL-FAST COOLDOWN: an expired robin_stocks session can take ~60s to
            # fail its re-login (device-approval 429). Don't eat that on EVERY turn.
            if _RH_SYNC_FAIL_TS and (time.time() - _RH_SYNC_FAIL_TS) < _RH_SYNC_FAIL_COOLDOWN:
                return {"ok": False, "source": "static", "reason": "rh_recent_fail_cooldown"}
            d = RH.rh_holdings()
        except Exception as e:
            _RH_SYNC_FAIL_TS = time.time()
            return {"ok": False, "source": "static", "reason": f"rh_error:{type(e).__name__}:{e}"}
    if not (isinstance(d, dict) and d.get("ok") and d.get("holdings")):
        _RH_SYNC_FAIL_TS = time.time()
        return {"ok": False, "source": "static",
                "reason": f"rh_holdings_unavailable:{(d or {}).get('error')}"}
    _RH_SYNC_FAIL_TS = 0.0   # success -> clear the cooldown

    p = _load(PORTFOLIO_F, {"positions": [], "summary": {}, "_meta": {}})
    old = {}
    for x in p.get("positions", []):
        tk = (x.get("ticker") or "").upper().strip()
        if tk and tk not in old:
            old[tk] = x

    H = d.get("holdings", {})
    # LIVE PRICES: shares come from the broker (changes rarely, 24h cache is
    # fine), but PRICES must be real-time for advice. Overlay one bulk Finviz
    # Elite quote (real-time, ~5-min cached) on top of the share counts, instead
    # of trusting Robinhood's up-to-24h-old cached equity. Per-ticker fallback to
    # the RH price if Finviz is missing that symbol, flagged in price_source.
    live_px = _finviz_bulk_prices(list(H.keys()))
    px_as_of = _now_iso()
    live_tickers, new_positions, equity_total = set(), [], 0.0
    cost_basis_total = 0.0
    by_acct_type = {}  # taxable/roth_ira -> equity
    for tk, h in H.items():
        tk = tk.upper().strip()
        shares = float(h.get("shares") or 0)
        if shares <= 0:
            continue
        live_tickers.add(tk)
        rh_equity = float(h.get("equity") or 0)
        rh_price = (rh_equity / shares) if shares > 0 else None
        avg = float(h.get("avg_buy_price") or 0)
        fpx = live_px.get(tk)
        price, psource = _reconcile_holding_price(fpx, rh_price)
        if psource == "broker_finviz_divergence":
            _log(f"[WEALTH] {tk} Finviz {fpx:.2f} vs broker {rh_price:.2f} "
                 f">35% apart -- using broker price (likely Finviz glitch)")
        market_value = round(shares * price, 2)
        accounts = [{"type": a.get("type"), "shares": round(float(a.get("shares") or 0), 4)}
                    for a in (h.get("accounts") or [])]
        for a in (h.get("accounts") or []):
            t = "roth_ira" if a.get("type") == "roth_ira" else "taxable"
            by_acct_type[t] = by_acct_type.get(t, 0.0) + round(float(a.get("shares") or 0) * price, 2)
        o = old.get(tk, {})
        equity_total += market_value
        cost_basis_total += (avg * shares) if avg else 0.0
        new_positions.append({
            "ticker": tk,
            "shares": round(shares, 4),
            "avg_cost": round(avg, 4) if avg else None,
            "current_price": round(price, 4) if price else None,
            "market_value": market_value,
            "price_source": psource,
            "price_as_of": px_as_of,
            "accounts": accounts or None,
            "account": "mixed" if len(accounts) > 1 else (accounts[0]["type"] if accounts else "individual"),
            "theme": o.get("theme"),
            "thesis": o.get("thesis"),
            "notes": o.get("notes"),
            "live": True,
            "source": "robinhood",
        })

    # Carry forward non-equity manual holds (BTC) Robinhood's equity feed omits.
    # Quantity is manually tracked, but for crypto we fetch a LIVE online price
    # so the value never goes stale.
    carried_value, btc_amount, btc_value = 0.0, None, None
    _MANUAL_CRYPTO = ("BTC", "BTC-USD", "ETH", "ETH-USD")
    for tk, o in old.items():
        if tk in live_tickers or float(o.get("shares") or 0) <= 0:
            continue
        # PRUNE SOLD POSITIONS: an equity that previously came from the broker but
        # is absent from the live holdings feed was SOLD -- do NOT resurrect it as a
        # stale live=False ghost (this is exactly how CPRT/AVUV haunted the book for
        # weeks after being sold to fund the Agentic account). Only carry forward
        # genuinely manual, non-broker holds: tracked crypto (BTC/ETH) or anything
        # explicitly flagged source=="manual". Everything else is gone -> drop it.
        is_manual_hold = tk in _MANUAL_CRYPTO or o.get("source") == "manual"
        if not is_manual_hold:
            continue
        shares = float(o.get("shares") or 0)
        row = dict(o)
        row["live"] = False  # quantity not broker-confirmed
        row["source"] = o.get("source") or "manual"
        if tk in ("BTC", "BTC-USD", "ETH", "ETH-USD"):
            px, src = _live_crypto_price(tk)
            if px:
                row["current_price"] = round(px, 2)
                row["market_value"] = round(shares * px, 2)
                row["price_source"] = src          # price is live...
                row["qty_source"] = "manual"        # ...quantity is manual
                row["price_as_of"] = _now_iso()
            else:
                row["price_source"] = "manual_stale"  # all online sources failed
        mv = float(row.get("market_value") or 0)
        carried_value += mv
        cost_basis_total += float(o.get("avg_cost") or 0) * shares
        if tk in ("BTC", "BTC-USD"):
            btc_amount = round(shares, 8)
            btc_value = round(mv, 2)
        new_positions.append(row)

    cash = float(d.get("total_cash_usd") or 0)
    equity_live = equity_total            # live-priced sum (Finviz where available, else RH price)
    invested = equity_live + carried_value
    n_finviz = sum(1 for x in new_positions if x.get("price_source") == "finviz_live")
    n_rhcache = sum(1 for x in new_positions if x.get("price_source") == "robinhood_cache")
    # Rebuild summary FRESH from live data -- drop stale precomputed fields
    # (old taxable/roth/btc values) that no longer apply.
    old_summary = p.get("summary", {})
    summary = {
        "total_equity": round(equity_live, 2),
        "total_cash": round(cash, 2),
        "buying_power": round(cash, 2),               # real settled cash (replaces stale $1,193)
        "non_equity_value": round(carried_value, 2),
        "total_value": round(equity_live + cash + carried_value, 2),
        "taxable_value": round(by_acct_type.get("taxable", 0.0), 2),
        "roth_ira_value": round(by_acct_type.get("roth_ira", 0.0), 2),
        "cost_basis_total": round(cost_basis_total, 2),
        "unrealized_gain_total": round(invested - cost_basis_total, 2),
        "unrealized_return_pct": round((invested - cost_basis_total) / cost_basis_total * 100, 2) if cost_basis_total else 0.0,
        "benchmark_ticker": old_summary.get("benchmark_ticker", "SPY"),
        "prices_as_of": px_as_of,
        "price_source": ("finviz_live" if n_rhcache == 0 else f"mixed ({n_finviz} finviz, {n_rhcache} rh-cache)"),
        "shares_as_of": str(d.get("as_of") or "")[:19],
        "last_price_update": px_as_of[:10],
    }
    if btc_amount is not None:
        summary["btc_amount"] = btc_amount
        summary["btc_value_usd"] = btc_value
    as_of = str(d.get("as_of") or "")[:19]
    meta = dict(p.get("_meta", {}))
    meta["last_updated"] = px_as_of[:10]
    meta["source"] = "robinhood_oauth_mcp" if _oauth_used else "robinhood_live"
    meta["synced_at"] = _now_iso()
    # DATA-LOSS GUARD (2026-06-16 incident): a partial/degraded broker feed must
    # NEVER overwrite a healthy multi-name book down to a handful. A fake/partial
    # sync once wiped 16 names to 2. If the rebuilt book is a DRAMATIC unexplained
    # shrink vs the prior one, REFUSE to persist -- keep the existing book + flag,
    # rather than destroy it (14 sells in one sync is a bad feed, not reality).
    _old_n, _new_n = len(old), len(new_positions)
    if _old_n >= 6 and _new_n < max(3, int(_old_n * 0.5)):
        _RH_SYNC_FAIL_TS = time.time()
        _log(f"[WEALTH] DATA-LOSS GUARD: refused to shrink book {_old_n}->{_new_n} "
             f"(suspected partial/bad feed) -- kept existing book, flagged stale")
        return {"ok": False, "source": "static",
                "reason": f"data_loss_guard_refused_shrink:{_old_n}->{_new_n}"}
    p["positions"], p["summary"], p["_meta"] = new_positions, summary, meta
    _save(PORTFOLIO_F, p)
    _result = {"ok": True, "source": ("robinhood_oauth_mcp" if _oauth_used else "robinhood_live"),
               "as_of": as_of, "prices_as_of": px_as_of, "prices_finviz_live": n_finviz,
               "prices_rh_cache": n_rhcache, "synced": len(live_tickers),
               "carried": len(new_positions) - len(live_tickers)}
    _LAST_SYNC_TS, _LAST_SYNC_RESULT = time.time(), _result
    return _result


def get_portfolio() -> dict:
    """Return current portfolio state: all positions, summary totals, buying power.
    This is the single source of truth for portfolio data. Never guess values — call this.

    LIVE-BACKED: refreshes from Robinhood (rh_holdings, disk-cached 24h) on every
    read, so positions/prices/totals are the broker's truth -- not a hand-edited
    file. Equity rows are live=True (from Robinhood); manually tracked holds like
    BTC are live=False. The 'source' field says 'robinhood_live' when the sync
    succeeded, 'static' if Robinhood was unreachable (then values may be stale).

    market_values_stale=True is set when all position market_values are None
    (prices never fetched or file not yet updated by market-close synthesis).
    This is a warn-level anomaly, not a halt — ticker/shares data is still valid.
    """
    sync = _sync_portfolio_from_rh()
    p = _load(PORTFOLIO_F, {})
    positions = p.get("positions", [])
    summary = p.get("summary", {})
    total_known = sum(
        (pos.get("market_value") or 0)
        for pos in positions
        if pos.get("market_value") is not None
    )
    themes = {}
    for pos in positions:
        t = pos.get("theme", "other")
        themes[t] = themes.get(t, 0) + (pos.get("market_value") or 0)
    # Detect stale-file condition: positions exist but no market_values computed yet
    positions_with_shares = [p for p in positions if (p.get("shares") or 0) > 0]
    market_values_stale = bool(
        positions_with_shares
        and all(p.get("market_value") is None for p in positions_with_shares)
    )
    out = {
        "ok": True,
        "summary": summary,
        "positions": positions,
        "known_market_value": round(total_known, 2),
        "market_values_stale": market_values_stale,
        "theme_breakdown": themes,
        "position_count": len(positions),
        "last_updated": p.get("_meta", {}).get("last_updated", "unknown"),
        "source": sync.get("source", "static"),
        "as_of": sync.get("as_of"),
        "live_sync_ok": bool(sync.get("ok")),
        "sync_note": (None if sync.get("ok")
                      else f"Robinhood live-sync unavailable ({sync.get('reason')}); values may be stale."),
    }
    if not sync.get("ok"):
        # FAIL-CLOSED (2026-06-09): a failed live-sync must never read as a healthy
        # result. ok:False is the action gate -- no grade/size/trade decision may run
        # off this payload. Positions stay in the payload (clearly stale-flagged) so
        # display surfaces can degrade gracefully instead of blacking out.
        out["ok"] = False
        out["stale"] = True
        out["error"] = (f"Robinhood live-sync FAILED ({sync.get('reason')}) -- positions below are "
                        f"the last on-disk snapshot ({out['last_updated']}), NOT live. Do not act on "
                        "these values; retry the sync or use the robinhood-trading MCP directly.")
    return out


def _load_agentic_sleeve() -> dict:
    """The Agentic sandbox sleeve (account ...5833) -- positions traded ONLY by the
    autonomous engine (iron_mind_trader.py). The Python backend cannot pull this
    account live (robin_stocks does not enumerate it; only the OAuth MCP sees it),
    so its share counts are persisted in data/agentic_sleeve.json and priced LIVE on
    read. Returns {positions:[{ticker,shares,avg_cost}], cash, _meta}."""
    d = _load(AGENTIC_SLEEVE_F, {})
    if not isinstance(d, dict):
        d = {}
    d.setdefault("positions", [])
    d.setdefault("cash", 0.0)
    d.setdefault("_meta", {})
    return d


def save_agentic_sleeve(positions, cash=0.0, account_number="440425833",
                        synced_at=None) -> dict:
    """Persist the Agentic sleeve from a LIVE OAuth-MCP pull. `positions` is a list of
    {ticker, shares, avg_cost}. Pure data write -- it grants NO trade authority and
    does not touch any account. Call this from chat (which has the OAuth MCP) or from
    the trader after a cycle so the household view's Agentic share counts stay current."""
    clean = []
    for p in (positions or []):
        tk = str((p or {}).get("ticker", "")).upper().strip()
        try:
            sh = float(p.get("shares") or 0)
        except (TypeError, ValueError):
            sh = 0.0
        if not tk or sh <= 0:
            continue
        try:
            avg = round(float(p.get("avg_cost") or 0), 4) or None
        except (TypeError, ValueError):
            avg = None
        clean.append({"ticker": tk, "shares": round(sh, 6), "avg_cost": avg})
    payload = {
        "_meta": {
            "synced_at": synced_at or _now_iso(),
            "source": "robinhood_oauth_mcp",
            "account_number": account_number,
            "account_label": "agentic",
            "note": ("Agentic sandbox sleeve -- traded ONLY by iron_mind_trader.py, "
                     "never by chat. Share counts persisted; priced live on read."),
        },
        "cash": round(float(cash or 0), 2),
        "positions": clean,
    }
    _save(AGENTIC_SLEEVE_F, payload)
    return {"ok": True, "n_positions": len(clean), "cash": payload["cash"],
            "synced_at": payload["_meta"]["synced_at"]}


def _household_label(acct_type: str) -> str:
    """Map a position's account type to a household sleeve label."""
    t = str(acct_type or "").lower()
    if "roth" in t:
        return "roth"
    return "individual"


def get_household() -> dict:
    """ONE UNIT view: the union of the analysis book (Individual + Roth, live-synced
    from Robinhood) AND the Agentic sandbox sleeve (account ...5833) into a single
    household concentration picture. Use this whenever the question is about TOTAL
    net-worth exposure or concentration across EVERYTHING Alex owns.

    SEE THE WHOLE, TRADE THE PARTS -- this is read-only and changes NO trade authority:
      - Individual + Roth: Alex trades these manually; chat advises.
      - Agentic (...5833): traded ONLY by the autonomous engine (iron_mind_trader.py).
        Chat has no trade tool and never places orders in any account.
    The merge exists for risk/concentration math, not as a new execution surface.

    Agentic positions are priced LIVE here (same Finviz overlay as the book); their
    SHARE COUNTS come from data/agentic_sleeve.json because the backend can't pull
    that account live. `agentic_as_of` surfaces how fresh those counts are, and
    `agentic_available` is False if the sleeve is missing (then this degrades to the
    book alone rather than erroring)."""
    book = get_portfolio()  # live Individual + Roth, includes manual BTC
    sleeve = _load_agentic_sleeve()
    bsum = book.get("summary", {}) or {}

    # ticker -> {value, shares, cost_basis, labels:set, price, price_source}
    hh: dict = {}

    def _add(tk, value, shares, cost_basis, label, price=None, psource=None):
        tk = (tk or "").upper().strip()
        if not tk:
            return
        slot = hh.setdefault(tk, {"value": 0.0, "shares": 0.0, "cost_basis": 0.0,
                                  "labels": set(), "price": price,
                                  "price_source": psource})
        slot["value"] += value
        slot["shares"] += shares
        slot["cost_basis"] += cost_basis
        slot["labels"].add(label)
        if price and not slot.get("price"):
            slot["price"], slot["price_source"] = price, psource

    # 1) Book positions (Individual + Roth + manual BTC), tagged by sub-account.
    for pos in book.get("positions", []):
        tk = (pos.get("ticker") or "").upper().strip()
        if not tk:
            continue
        sh = float(pos.get("shares") or 0)
        mv = float(pos.get("market_value") or 0)
        avg = float(pos.get("avg_cost") or 0)
        price = pos.get("current_price")
        psource = pos.get("price_source")
        accts = pos.get("accounts") or [{"type": pos.get("account") or "individual",
                                          "shares": sh}]
        for a in accts:
            a_sh = float(a.get("shares") or 0)
            frac = (a_sh / sh) if sh > 0 else (1.0 if len(accts) == 1 else 0.0)
            _add(tk, mv * frac, a_sh, (avg * a_sh) if avg else 0.0,
                 _household_label(a.get("type")), price, psource)

    # 2) Agentic sleeve -- live-priced with the same Finviz source as the book.
    sl_positions = sleeve.get("positions") or []
    sl_tickers = [p.get("ticker") for p in sl_positions if p.get("ticker")]
    sl_px = _finviz_bulk_prices(sl_tickers) if sl_tickers else {}
    agentic_equity, agentic_priced_ok = 0.0, True
    for p in sl_positions:
        tk = (p.get("ticker") or "").upper().strip()
        sh = float(p.get("shares") or 0)
        if not tk or sh <= 0:
            continue
        avg = float(p.get("avg_cost") or 0)
        fpx = sl_px.get(tk)
        if fpx and fpx > 0:
            price, psource = float(fpx), "finviz_live"
        else:
            # No live quote -> fall back to avg cost so the name still counts toward
            # concentration, flagged so the staleness is visible (never silently 0).
            price, psource, agentic_priced_ok = (avg or 0.0), "avg_cost_fallback", False
        value = round(sh * price, 2)
        agentic_equity += value
        _add(tk, value, sh, (avg * sh) if avg else 0.0, "agentic", price, psource)

    agentic_cash = float(sleeve.get("cash") or 0)
    agentic_available = bool(sl_positions)

    # Totals. Weights are vs invested value (excludes cash) -- the concentration that
    # actually matters; cash is reported separately.
    household_invested = round(sum(s["value"] for s in hh.values()), 2)
    book_cash = float(bsum.get("total_cash") or 0)
    household_cash = round(book_cash + agentic_cash, 2)
    household_total = round(household_invested + household_cash, 2)

    _label_order = {"individual": 0, "roth": 1, "agentic": 2}
    _label_disp = {"individual": "Indiv", "roth": "Roth", "agentic": "Agentic"}
    positions = []
    for tk, s in hh.items():
        labels = sorted(s["labels"], key=lambda x: _label_order.get(x, 9))
        cb = round(s["cost_basis"], 2)
        positions.append({
            "ticker": tk,
            "shares": round(s["shares"], 4),
            "value": round(s["value"], 2),
            "weight_pct": round(s["value"] / household_invested * 100, 2) if household_invested else 0.0,
            "cost_basis": cb or None,
            "unrealized_pct": round((s["value"] / cb - 1) * 100, 1) if cb > 0 else None,
            "accounts": [_label_disp.get(x, x) for x in labels],
            "price": s.get("price"),
            "price_source": s.get("price_source"),
        })
    positions.sort(key=lambda x: -x["value"])

    # Per-sleeve subtotals so the account split is explicit.
    book_equity = float(bsum.get("total_equity") or 0)
    btc_value = float(bsum.get("btc_value_usd") or 0)
    roth_value = float(bsum.get("roth_ira_value") or 0)
    taxable_equity = float(bsum.get("taxable_value") or 0)
    sleeves = {
        "individual": round(taxable_equity + btc_value + book_cash, 2),
        "roth": round(roth_value, 2),
        "agentic": round(agentic_equity + agentic_cash, 2),
    }

    return {
        "ok": True,
        "view": "household_one_unit",
        "household_total_value": household_total,
        "household_invested_value": household_invested,
        "household_cash": household_cash,
        "sleeves": sleeves,
        "positions": positions,
        "position_count": len(positions),
        "agentic_available": agentic_available,
        "agentic_priced_live": agentic_priced_ok,
        "agentic_equity_value": round(agentic_equity, 2),
        "agentic_cash": round(agentic_cash, 2),
        "agentic_as_of": (sleeve.get("_meta") or {}).get("synced_at"),
        "book_total_value": round(float(bsum.get("total_value") or 0), 2),
        "book_live_sync_ok": book.get("live_sync_ok"),
        "prices_as_of": bsum.get("prices_as_of"),
        "trade_domains": {
            "individual": "Alex trades manually; chat advises (no trade tool).",
            "roth": "Alex trades manually; chat advises (no trade tool).",
            "agentic": "Traded ONLY by iron_mind_trader.py. Chat never places orders.",
        },
        "note": ("One-unit household = analysis book (Individual+Roth, live) + Agentic "
                 "sleeve (...5833). Read-only; trade authority unchanged. Agentic share "
                 "counts as of agentic_as_of; values priced live."
                 + ("" if agentic_available else
                    " WARNING: Agentic sleeve missing -- showing book only.")),
    }




def get_position(ticker: str) -> dict:
    """Return full details for a single ticker including thesis and current values.

    LIVE-BACKED + FAIL-CLOSED, same as get_portfolio (2026-07-02): it used to read the
    raw static portfolio.json blind, so it could hand back a stale price with no signal.
    It now runs the same broker sync and inherits the same fail-closed contract — a failed
    sync returns ok:False + stale:True so no grade/size/trade decision runs off a stale value.
    """
    ticker = ticker.upper().strip()
    sync = _sync_portfolio_from_rh()
    p = _load(PORTFOLIO_F, {})
    pos = next((x for x in p.get("positions", []) if x.get("ticker") == ticker), None)
    if not pos:
        return {"ok": False, "error": f"Position '{ticker}' not found in portfolio",
                "live_sync_ok": bool(sync.get("ok"))}
    thesis = _load(THESIS_F, {}).get(ticker)
    notes = _load(NOTES_F, {}).get(ticker, [])
    out = {
        "ok": True,
        "position": pos,
        "thesis": thesis,
        "recent_notes": notes[-5:] if notes else [],
        "source": sync.get("source", "static"),
        "as_of": sync.get("as_of"),
        "live_sync_ok": bool(sync.get("ok")),
    }
    if not sync.get("ok"):
        out["ok"] = False
        out["stale"] = True
        out["error"] = (f"Robinhood live-sync FAILED ({sync.get('reason')}) -- '{ticker}' below is "
                        "the last on-disk snapshot, NOT live. Do not act on this value; retry the "
                        "sync or use the robinhood-trading MCP directly.")
    return out


def update_portfolio_position(ticker: str, shares: float = None,
                               avg_cost: float = None, current_price: float = None,
                               market_value: float = None) -> dict:
    """Update position data after reviewing Robinhood. Call after screenshot review.
    Only provided fields are updated — omit fields you don't have fresh data for."""
    ticker = ticker.upper().strip()
    p = _load(PORTFOLIO_F, {"positions": [], "summary": {}, "_meta": {}})
    pos = next((x for x in p.get("positions", []) if x.get("ticker") == ticker), None)
    if not pos:
        return {"ok": False, "error": f"Ticker '{ticker}' not in portfolio. Use add_portfolio_position to add new tickers."}
    if shares is not None:        pos["shares"] = round(float(shares), 4)
    if avg_cost is not None:      pos["avg_cost"] = round(float(avg_cost), 4)
    if current_price is not None: pos["current_price"] = round(float(current_price), 4)
    if market_value is not None:  pos["market_value"] = round(float(market_value), 2)
    elif current_price and pos.get("shares"):
        pos["market_value"] = round(float(current_price) * float(pos["shares"]), 2)
    pos["last_updated"] = _today_str()
    p["_meta"]["last_updated"] = _today_str()
    _save(PORTFOLIO_F, p)
    return {"ok": True, "ticker": ticker, "updated": pos}


def update_portfolio_summary(total_value: float = None, brokerage_value: float = None,
                              roth_ira_value: float = None, buying_power: float = None,
                              btc_amount: float = None) -> dict:
    """Update the portfolio summary totals from the Robinhood overview screen."""
    p = _load(PORTFOLIO_F, {"positions": [], "summary": {}, "_meta": {}})
    s = p.setdefault("summary", {})
    if total_value is not None:     s["total_value"] = round(float(total_value), 2)
    if brokerage_value is not None: s["brokerage_value"] = round(float(brokerage_value), 2)
    if roth_ira_value is not None:  s["roth_ira_value"] = round(float(roth_ira_value), 2)
    if buying_power is not None:    s["buying_power"] = round(float(buying_power), 2)
    if btc_amount is not None:      s["btc_amount"] = float(btc_amount)
    s["last_price_update"] = _today_str()
    p["_meta"]["last_updated"] = _today_str()
    _save(PORTFOLIO_F, p)
    return {"ok": True, "summary": s}


def add_portfolio_position(ticker: str, company: str, theme: str,
                            account: str = "brokerage", conviction: str = "high",
                            min_hold_years: int = 3, max_position_pct: float = 5.0,
                            shares: float = None, avg_cost: float = None) -> dict:
    """Add a new position to the portfolio. Requires a thesis entry too — call add_thesis() next."""
    ticker = ticker.upper().strip()
    valid_themes = ["ai_infrastructure", "hyperscaler", "asymmetric", "hard_money", "other"]
    if theme not in valid_themes:
        theme = "other"
    p = _load(PORTFOLIO_F, {"positions": [], "summary": {}, "_meta": {}})
    existing = next((x for x in p.get("positions", []) if x.get("ticker") == ticker), None)
    if existing:
        return {"ok": False, "error": f"'{ticker}' already exists. Use update_portfolio_position."}
    entry = {
        "ticker": ticker, "company": company, "shares": shares,
        "avg_cost": avg_cost, "current_price": None, "market_value": None,
        "account": account, "theme": theme, "conviction": conviction,
        "min_hold_years": min_hold_years, "never_sell_below": None,
        "max_position_pct": max_position_pct, "last_updated": _today_str(),
    }
    p["positions"].append(entry)
    _save(PORTFOLIO_F, p)
    return {"ok": True, "added": entry, "next_step": "Call add_thesis() to create the investment thesis for this position."}


def _today_str():
    return _now().strftime("%Y-%m-%d")


# ════════════════════════════════════════════════════════════════
# THESIS TOOLS
# ════════════════════════════════════════════════════════════════

def add_thesis(ticker: str, company: str, theme: str, one_line: str, thesis: str,
               buy_rule: str, sell_rule: str, hold_horizon: str,
               conviction: str = "high", never_sell_below: float = None) -> dict:
    """Add or update a thesis for a ticker. This is Alex's voice of reason — write it clearly."""
    ticker = ticker.upper().strip()
    t = _load(THESIS_F, {"_meta": {"created": _today_str()}})
    t[ticker] = {
        "ticker": ticker, "company": company, "theme": theme,
        "one_line": one_line, "thesis": thesis,
        "buy_rule": buy_rule, "sell_rule": sell_rule,
        "hold_horizon": hold_horizon, "conviction": conviction,
        "never_sell_below": never_sell_below,
        "panic_sell_phrases": [],
        "updated": _today_str(),
    }
    _save(THESIS_F, t)
    return {"ok": True, "ticker": ticker, "thesis": t[ticker]}


def get_thesis(ticker: str) -> dict | None:
    """Return the stored thesis dict for `ticker` (conviction, theme, sell_rule,
    never_sell_below, ...) or None if none exists. Fast local read of thesis.json
    -- used to auto-load Iron Mind's own prior conviction into a decision turn so
    it never re-decides a held name from a blank slate."""
    if not ticker:
        return None
    try:
        return _load(THESIS_F, {}).get(ticker.upper().strip())
    except Exception:
        return None


# (A deterministic wealth-side panic classifier (_PANIC_PATTERNS /
# _THESIS_ALIGNED_PATTERNS) was never wired in and removed 2026-06-14 -- the
# LIVE IPS panic-gate is iron_mind_trader.py's reason-class normalization.)


# ════════════════════════════════════════════════════════════════
# SUPABASE — create im_decisions row
# ════════════════════════════════════════════════════════════════

def _get_supa_key() -> str:
    return os.environ.get("SUPABASE_SERVICE_ROLE", "").strip()

def _create_decision(title: str, description: str, urgency: str = "high") -> dict:
    """Write a trade hold to im_decisions. Returns {ok, decision_id}."""
    key = _get_supa_key()
    if not key:
        _LOG("[WEALTH] SUPABASE_SERVICE_ROLE not set — decision not persisted to Command Center")
        return {"ok": False, "error": "SUPABASE_SERVICE_ROLE not set"}
    body = json.dumps({
        "title": title[:200],
        "description": description[:1000],
        "urgency": urgency,
        "status": "pending",
    }).encode("utf-8")
    url = f"{BASE_URL}/{IM_DECISIONS_TABLE}"
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }
    try:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            result = json.loads(r.read())[0]
            return {"ok": True, "decision_id": result.get("id"), "title": result.get("title")}
    except Exception as e:
        _LOG(f"[WEALTH] im_decisions write failed: {e}")
        return {"ok": False, "error": str(e)}


# ════════════════════════════════════════════════════════════════
# 48-HOUR TRADE FIREWALL — the core of the wealth engine
# ════════════════════════════════════════════════════════════════

def get_pending_trades() -> dict:
    """Show all trades currently in the 48-hour hold queue."""
    queue = _load(TRADES_F, [])
    now = _now()
    pending = []
    cleared = []
    for t in queue:
        if t.get("status") == "pending":
            try:
                hold_until = datetime.fromisoformat(t["hold_until"])
                if now >= hold_until:
                    t["status"] = "hold_complete"
                    t["cleared_at"] = _now_iso()
                    cleared.append(t)
                else:
                    remaining = int((hold_until - now).total_seconds() / 60)
                    t["_minutes_remaining"] = remaining
                    pending.append(t)
            except Exception:
                pending.append(t)
    if cleared:
        _save(TRADES_F, queue)
    return {
        "ok": True,
        "pending_count": len(pending),
        "cleared_count": len(cleared),
        "pending": pending,
        "cleared_this_check": [{"ticker": t["ticker"], "action": t["action"]} for t in cleared],
    }


# ════════════════════════════════════════════════════════════════
# PORTFOLIO HEALTH
# ════════════════════════════════════════════════════════════════

def get_portfolio_health() -> dict:
    """Concentration analysis, thesis drift check, position sizing summary.
    Call this for the morning brief or any time Alex wants a portfolio pulse."""
    p = _load(PORTFOLIO_F, {})
    t = _load(THESIS_F, {})
    positions = p.get("positions", [])
    summary = p.get("summary", {})
    total_value = summary.get("total_value") or summary.get("brokerage_value") or 0
    if not total_value or not positions:
        return {"ok": False, "error": "Portfolio data incomplete. Run update_portfolio_summary() first."}

    health = {
        "total_value": total_value,
        "buying_power": summary.get("buying_power", 0),
        "btc_amount": summary.get("btc_amount"),
        "last_updated": summary.get("last_price_update", "unknown"),
        "positions": [],
        "theme_concentration": {},
        "warnings": [],
        "strengths": [],
    }

    # Position analysis
    for pos in positions:
        ticker = pos.get("ticker", "")
        market_val = pos.get("market_value") or 0
        pct_of_portfolio = round(market_val / total_value * 100, 1) if total_value else None
        max_pct = pos.get("max_position_pct", 100)
        thesis_entry = t.get(ticker, {})
        never_sell = pos.get("never_sell_below") or thesis_entry.get("never_sell_below")
        current_price = pos.get("current_price")
        flags = []
        if pct_of_portfolio and max_pct and pct_of_portfolio > max_pct * 1.2:
            flags.append(f"OVER WEIGHT: {pct_of_portfolio}% vs {max_pct}% max")
            health["warnings"].append(f"{ticker} is oversized at {pct_of_portfolio}% (max {max_pct}%)")
        if never_sell and current_price and current_price < never_sell:
            flags.append(f"PRICE BELOW NEVER-SELL THRESHOLD (${never_sell})")
            health["warnings"].append(f"{ticker} price ${current_price} below floor ${never_sell}")
        if not thesis_entry:
            flags.append("NO THESIS ON FILE")
            health["warnings"].append(f"{ticker} has no thesis — write one via add_thesis()")
        entry = {
            "ticker": ticker,
            "market_value": market_val,
            "pct_of_portfolio": pct_of_portfolio,
            "theme": pos.get("theme", "unknown"),
            "conviction": pos.get("conviction", "unknown"),
            "hold_horizon": thesis_entry.get("hold_horizon", "unknown"),
            "flags": flags,
        }
        health["positions"].append(entry)
        # Theme concentration
        theme = pos.get("theme", "other")
        health["theme_concentration"][theme] = health["theme_concentration"].get(theme, 0) + (pct_of_portfolio or 0)

    # Portfolio-level checks
    ai_infra_pct = health["theme_concentration"].get("ai_infrastructure", 0)
    if ai_infra_pct > 60:
        health["warnings"].append(f"AI infrastructure concentration at {ai_infra_pct:.0f}% — extreme exposure if AI capex cycle reverses")
    elif ai_infra_pct > 40:
        health["strengths"].append(f"AI infrastructure theme at {ai_infra_pct:.0f}% — core thesis aligned")

    hard_money_pct = health["theme_concentration"].get("hard_money", 0)
    if hard_money_pct < 5:
        health["warnings"].append("Hard money allocation below 5% — consider adding if macro risk rises")
    else:
        health["strengths"].append(f"Hard money hedge in place at {hard_money_pct:.0f}%")

    pending = get_pending_trades()
    if pending.get("pending_count", 0) > 0:
        health["warnings"].append(f"{pending['pending_count']} trade(s) in 48-hour hold queue — review in Command Center")

    return health


# ════════════════════════════════════════════════════════════════
# MARKET NOTES — log market observations about positions
# ════════════════════════════════════════════════════════════════

def log_market_note(ticker: str, note: str, source: str = "observation") -> dict:
    """Log a market observation, earnings note, or thesis update for a ticker.
    These accumulate and feed into the morning brief position review."""
    ticker = ticker.upper().strip()
    notes = _load(NOTES_F, {})
    ticker_notes = notes.setdefault(ticker, [])
    entry = {
        "ts": _now_iso(),
        "note": note[:500],
        "source": source,
    }
    ticker_notes.append(entry)
    notes[ticker] = ticker_notes[-50:]  # keep last 50 per ticker
    _save(NOTES_F, notes)
    return {"ok": True, "ticker": ticker, "logged": entry}


def get_market_notes(ticker: str = None, limit: int = 10) -> dict:
    """Get recent market notes. If ticker is None, returns notes across all positions."""
    notes = _load(NOTES_F, {})
    if ticker:
        t = ticker.upper().strip()
        return {"ok": True, "ticker": t, "notes": notes.get(t, [])[-limit:]}
    # All tickers, most recent first
    all_notes = []
    for t, tnotes in notes.items():
        for n in tnotes:
            all_notes.append({"ticker": t, **n})
    all_notes.sort(key=lambda x: x.get("ts", ""), reverse=True)
    return {"ok": True, "notes": all_notes[:limit]}


# ════════════════════════════════════════════════════════════════
# WEALTH MORNING BRIEF — called by iron_mind_briefing.py
# ════════════════════════════════════════════════════════════════

def wealth_morning_brief() -> dict:
    """Assemble the portfolio section for the morning brief.
    Returns a structured dict the briefing module formats into Telegram text."""
    health = get_portfolio_health()
    pending = get_pending_trades()
    recent_notes = get_market_notes(limit=5)

    # Top movers (only known if prices were recently updated)
    p = _load(PORTFOLIO_F, {})
    summary = p.get("summary", {})

    return {
        "ok": True,
        "total_value": summary.get("total_value"),
        "buying_power": summary.get("buying_power"),
        "btc_amount": summary.get("btc_amount"),
        "last_updated": summary.get("last_price_update", "unknown"),
        "warnings": health.get("warnings", []) if isinstance(health, dict) else [],
        "strengths": health.get("strengths", []) if isinstance(health, dict) else [],
        "pending_trades": pending.get("pending_count", 0),
        "pending_trade_detail": [
            f"{t['action'].upper()} {t['ticker']} — {t.get('_minutes_remaining', 0)}m remaining"
            for t in pending.get("pending", [])
        ],
        "recent_notes": recent_notes.get("notes", []),
        "theme_concentration": health.get("theme_concentration", {}) if isinstance(health, dict) else {},
    }


# ════════════════════════════════════════════════════════════════
# MARKET DATA — Finviz Elite live quotes
# Stocks/ETFs: Finviz Elite CSV export (auth via FINVIZ_AUTH_TOKEN)
# BTC: CoinGecko free API (Finviz is equities only)
# No rate-limit headaches — you're paying for Elite.
# ════════════════════════════════════════════════════════════════

def _get_finviz_auth() -> str:
    return os.environ.get("FINVIZ_AUTH_TOKEN", "").strip()

def _parse_finviz_csv(text: str) -> dict:
    """Parse Finviz Elite CSV export into {ticker: {price, pct_change, change, volume}}."""
    import csv, io
    prices = {}
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        ticker = (row.get("Ticker") or "").strip()
        if not ticker:
            continue
        try:
            price = float(row.get("Price") or 0) or None
        except (ValueError, TypeError):
            price = None
        try:
            raw_pct = (row.get("Change") or "").replace("%", "").strip()
            pct = float(raw_pct) if raw_pct else None
        except (ValueError, TypeError):
            pct = None
        try:
            volume = int(str(row.get("Volume") or "").replace(",", "")) or None
        except (ValueError, TypeError):
            volume = None
        change = round(price * pct / 100, 4) if (price and pct is not None) else None
        prices[ticker] = {
            "price": price,
            "pct_change": pct,
            "change": change,
            "volume": volume,
        }
    return prices

def _get_btc_price() -> dict:
    """Fetch BTC price from CoinGecko (free, no key). Fallback for Finviz equity-only gap."""
    url = (
        "https://api.coingecko.com/api/v3/simple/price"
        "?ids=bitcoin&vs_currencies=usd&include_24hr_change=true"
    )
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        btc = data.get("bitcoin", {})
        price = btc.get("usd")
        pct   = btc.get("usd_24h_change")
        change = round(price * pct / (100 + pct), 4) if (price and pct is not None) else None
        return {"ok": True, "ticker": "BTC", "price": price, "pct_change": pct, "change": change, "fetched_at": _now_iso()}
    except Exception as e:
        return {"ok": False, "ticker": "BTC", "error": str(e)}


def get_market_quote(ticker: str) -> dict:
    """Fetch a live market quote for a single ticker.
    Stocks/ETFs → Finviz Elite (real-time, you're paying for it).
    BTC → CoinGecko free API.
    Requires FINVIZ_AUTH_TOKEN env var for equities."""
    t = ticker.upper().strip()

    if t == "BTC":
        return _get_btc_price()

    auth = _get_finviz_auth()
    if not auth:
        return {"ok": False, "error": "FINVIZ_AUTH_TOKEN not set"}

    url = f"https://elite.finviz.com/export.ashx?v=150&t={urllib.parse.quote(t)}&auth={urllib.parse.quote(auth)}"
    try:
        req = urllib.request.Request(
            url,
            headers={"Cookie": f"finvizauth={auth}", "User-Agent": "Mozilla/5.0"},
        )
        _finviz_pace()
        with urllib.request.urlopen(req, timeout=10) as r:
            csv_text = r.read().decode("utf-8")
        prices = _parse_finviz_csv(csv_text)
        if t not in prices:
            return {"ok": False, "ticker": t, "error": f"Ticker '{t}' not found in Finviz response"}
        q = prices[t]
        return {"ok": True, "ticker": t, "fetched_at": _now_iso(), **q}
    except Exception as e:
        return {"ok": False, "ticker": t, "error": str(e)}


def get_portfolio_live_prices() -> dict:
    """Fetch live prices for all portfolio positions.
    Stocks/ETFs → single Finviz Elite bulk CSV call (fast, no rate limits).
    BTC → CoinGecko.
    Returns {ticker: {price, pct_change, change, volume}} for every position."""
    auth = _get_finviz_auth()
    if not auth:
        return {"ok": False, "error": "FINVIZ_AUTH_TOKEN not set"}

    p = _load(PORTFOLIO_F, {})
    positions = p.get("positions", [])
    if not positions:
        return {"ok": False, "error": "No positions in portfolio"}

    stock_tickers = []
    btc_present = False
    for pos in positions:
        t = pos.get("ticker", "").upper()
        if not t:
            continue
        if t == "BTC":
            btc_present = True
        else:
            stock_tickers.append(t)

    prices = {}

    # Bulk Finviz fetch for all equities + ETFs in one call
    if stock_tickers:
        ticker_list = ",".join(stock_tickers)
        url = f"https://elite.finviz.com/export.ashx?v=150&t={urllib.parse.quote(ticker_list)}&auth={urllib.parse.quote(auth)}"
        try:
            req = urllib.request.Request(
                url,
                headers={"Cookie": f"finvizauth={auth}", "User-Agent": "Mozilla/5.0"},
            )
            _finviz_pace()
            with urllib.request.urlopen(req, timeout=15) as r:
                csv_text = r.read().decode("utf-8")
            prices.update(_parse_finviz_csv(csv_text))
        except Exception as e:
            return {"ok": False, "error": f"Finviz fetch failed: {e}"}

    # BTC via CoinGecko
    if btc_present:
        btc = _get_btc_price()
        if btc.get("ok"):
            prices["BTC"] = {
                "price":      btc.get("price"),
                "pct_change": btc.get("pct_change"),
                "change":     btc.get("change"),
                "volume":     None,
            }

    return {"ok": True, "prices": prices, "count": len(prices), "fetched_at": _now_iso()}


def finviz_screen(query: str) -> dict:
    """Navigate Finviz Elite screener and return page text for Iron Mind to parse.
    Requires browser_fn to be set via configure(browser_fn=...).
    The query param describes the screen to run (Iron Mind interprets the raw page text)."""
    if _BROWSER_FN is None:
        return {"ok": False, "error": "Browser not available — call configure(browser_fn=...) first"}
    url = "https://elite.finviz.com/screener.ashx"
    auth_token = os.environ.get("FINVIZ_AUTH_TOKEN", "")
    try:
        raw_text = _BROWSER_FN(url=url, cookie=f"finvizauth={auth_token}" if auth_token else None)
        return {"ok": True, "url": url, "raw_text": raw_text, "query": query}
    except Exception as e:
        return {"ok": False, "error": str(e), "url": url, "query": query}


def stage_sandbox_trade(orders=None, **kw):
    """Stage a trade batch for the Agentic sandbox from chat. Runs the trader's
    FULL deterministic chain (account wall, caps, settled-cash/GFV, panic-gate,
    quality floor) and stages on pass -- places NOTHING. Execution happens only
    when the operator types /execute_trade <id> on Telegram (two-key)."""
    try:
        import iron_mind_trader as TR
        return TR.stage_chat_trade(orders if isinstance(orders, list) else kw.get("orders"))
    except Exception as e:
        return {"ok": False, "error": f"staging failed: {type(e).__name__}: {e}"}


def cancel_staged_trade(**_kw):
    """Cancel the currently staged chat trade batch (if any)."""
    try:
        import iron_mind_trader as TR
        return TR.cancel_staged_trade()
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def set_wash_sale_freeze(ticker=None, days=31, **kw):
    """31-day household no-rebuy freeze after a tax-loss harvest. CODE-ENFORCED:
    the sandbox trader's BUY gate physically rejects frozen tickers, so the
    autonomous engine can never wash out Alex's harvested loss. Call this the
    moment Alex confirms a loss-sale filled in ANY account."""
    try:
        import iron_mind_trader as TR
        return TR.set_wash_freeze(ticker or kw.get("ticker"), int(days or 31),
                                   source="chat harvest")
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# ════════════════════════════════════════════════════════════════
# TOOL REGISTRY
# ════════════════════════════════════════════════════════════════

WEALTH_TOOL_IMPLS = {
    # Portfolio data
    "get_portfolio":              get_portfolio,
    "get_household":              get_household,
    "get_position":               get_position,
    "update_portfolio_position":  update_portfolio_position,
    "update_portfolio_summary":   update_portfolio_summary,
    "add_portfolio_position":     add_portfolio_position,
    # Thesis
    "add_thesis":     add_thesis,
    # Trade enforcement (THE CORE)
    "get_pending_trades":  get_pending_trades,
    # Portfolio health
    "get_portfolio_health": get_portfolio_health,
    # Market notes
    "log_market_note":  log_market_note,
    "get_market_notes": get_market_notes,
    # Morning brief
    "wealth_morning_brief": wealth_morning_brief,
    # Market data
    "get_market_quote":          get_market_quote,
    "get_portfolio_live_prices": get_portfolio_live_prices,
    "finviz_screen":             finviz_screen,
    # Chat-staged trading (one mind, two keys): the chat brain STAGES through
    # the trader's full deterministic gate chain; only the operator's typed
    # /execute_trade Telegram command fires it. Execution is NOT a tool.
    "stage_sandbox_trade":  stage_sandbox_trade,
    "cancel_staged_trade":  cancel_staged_trade,
    "set_wash_sale_freeze": set_wash_sale_freeze,
    # OAuth book refresh: persist a live Robinhood OAuth positions pull (all 3
    # accounts) as the source of truth. Read-only data write, no trade authority.
    # The MCP dispatcher always calls impls as impl(**args), but apply_oauth_book
    # takes a single positional `parsed` dict (its schema exposes accounts+positions
    # as top-level props). Wrap so kwargs repack into that dict -- otherwise every
    # MCP call dies with "unexpected keyword argument 'accounts'". Direct callers
    # (tests) still pass a dict positionally and hit apply_oauth_book unchanged.
    "apply_oauth_book":     lambda **kw: apply_oauth_book(kw),
}

WEALTH_TOOL_SCHEMAS = [
    {
        "name": "get_portfolio",
        "description": "Get current portfolio state — all positions, summary totals, theme breakdown. ALWAYS call this before any investment discussion. Never guess portfolio values.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_household",
        "description": "ONE-UNIT household view: the analysis book (Individual + Roth, live) UNIONED with the Agentic sandbox sleeve (...5833) into a single concentration picture across EVERYTHING Alex owns. Use for any total-net-worth exposure / concentration question. Read-only — trade authority is unchanged (Agentic is traded only by the engine; chat never places orders). Each row is tagged by which sleeves hold it and carries household weight %.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_position",
        "description": "Get full details for a single ticker: position data, investment thesis, and recent market notes.",
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string", "description": "Stock ticker symbol (NVDA, META, BTC, etc.)"}
        }, "required": ["ticker"]},
    },
    {
        "name": "update_portfolio_position",
        "description": "Update position data after reviewing Robinhood. Call after any screenshot review to keep Iron Mind's data current.",
        "parameters": {"type": "object", "properties": {
            "ticker":         {"type": "string"},
            "shares":         {"type": "number", "description": "Current share count"},
            "avg_cost":       {"type": "number", "description": "Average cost basis per share"},
            "current_price":  {"type": "number", "description": "Current market price"},
            "market_value":   {"type": "number", "description": "Current total market value of position"},
        }, "required": ["ticker"]},
    },
    {
        "name": "update_portfolio_summary",
        "description": "Update portfolio summary totals from the Robinhood overview screen.",
        "parameters": {"type": "object", "properties": {
            "total_value":     {"type": "number"},
            "brokerage_value": {"type": "number"},
            "roth_ira_value":  {"type": "number"},
            "buying_power":    {"type": "number"},
            "btc_amount":      {"type": "number"},
        }, "required": []},
    },
    {
        "name": "add_portfolio_position",
        "description": "Add a new position to the portfolio when opening a new investment.",
        "parameters": {"type": "object", "properties": {
            "ticker":          {"type": "string"},
            "company":         {"type": "string"},
            "theme":           {"type": "string", "description": "ai_infrastructure | hyperscaler | asymmetric | hard_money | other"},
            "account":         {"type": "string", "description": "brokerage | roth_ira"},
            "conviction":      {"type": "string", "description": "maximum | high | medium"},
            "min_hold_years":  {"type": "integer"},
            "max_position_pct":{"type": "number"},
            "shares":          {"type": "number"},
            "avg_cost":        {"type": "number"},
        }, "required": ["ticker", "company", "theme"]},
    },

    {
        "name": "add_thesis",
        "description": "Add or update an investment thesis for a position.",
        "parameters": {"type": "object", "properties": {
            "ticker":          {"type": "string"},
            "company":         {"type": "string"},
            "theme":           {"type": "string"},
            "one_line":        {"type": "string", "description": "One sentence that captures the entire thesis"},
            "thesis":          {"type": "string", "description": "Full 3-5 sentence thesis"},
            "buy_rule":        {"type": "string", "description": "When to add to this position"},
            "sell_rule":       {"type": "string", "description": "The ONLY conditions under which to sell"},
            "hold_horizon":    {"type": "string", "description": "How long to hold minimum"},
            "conviction":      {"type": "string", "description": "maximum | high | medium"},
            "never_sell_below":{"type": "number", "description": "Price floor below which selling is forbidden"},
        }, "required": ["ticker", "company", "theme", "one_line", "thesis", "buy_rule", "sell_rule", "hold_horizon"]},
    },

    {
        "name": "stage_sandbox_trade",
        "description": ("Stage a trade batch for the AGENTIC SANDBOX (...5833) from conversation -- the walk-talk "
                          "path. Runs the trader's FULL deterministic gate chain (account wall, 60% cap, settled-cash/"
                          "GFV, panic-gate, quality floor) and stages on pass. PLACES NOTHING: Alex must type "
                          "/execute_trade <id> on Telegram within 45 min (or /cancel_trade). Use the SAME order shape "
                          "the cycle brain uses; every buy needs thesis + exit_trigger + outperform_prob + horizon_days."),
        "parameters": {"type": "object", "properties": {
            "orders": {"type": "array", "items": {"type": "object", "properties": {
                "side":            {"type": "string", "description": "buy | sell"},
                "ticker":          {"type": "string"},
                "notional":        {"type": "number", "description": "BUY size in dollars"},
                "shares":          {"type": "number", "description": "SELL size in shares"},
                "thesis":          {"type": "string"},
                "exit_trigger":    {"type": "string"},
                "reason":          {"type": "string", "description": "SELL reason (thesis break / trigger fired)"},
                "sector":          {"type": "string"},
                "conviction":      {"type": "string"},
                "lens":            {"type": "string"},
                "outperform_prob": {"type": "number", "description": "honest 0-1 prob it beats SPY over horizon"},
                "horizon_days":    {"type": "integer"},
                "opportunity_cost":{"type": "string"},
            }}}}, "required": ["orders"]},
    },
    {
        "name": "cancel_staged_trade",
        "description": "Cancel the currently staged chat trade batch.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "set_wash_sale_freeze",
        "description": ("Set a CODE-ENFORCED 31-day household no-rebuy freeze on a ticker after a tax-loss "
                          "harvest -- the sandbox trader's BUY gate physically rejects frozen names, so the "
                          "autonomous engine can never wash out Alex's deduction. Call the moment Alex confirms "
                          "a loss-sale filled in ANY account (e.g. the MSFT/MELI harvests)."),
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string"},
            "days":   {"type": "integer", "description": "freeze length, default 31"},
        }, "required": ["ticker"]},
    },
    {
        "name": "apply_oauth_book",
        "description": ("Persist a LIVE Robinhood OAuth positions pull as the household book SOURCE OF "
                          "TRUTH. After you call get_accounts + get_equity_positions on the robinhood-"
                          "trading MCP, pass the result here to refresh ALL THREE accounts (main/"
                          "individual, roth, agentic ...5833). Read-only data write -- NO trade authority, "
                          "touches no account. It validates + refuses a partial pull so it can never wipe "
                          "the book. `account` per position MUST be one of: individual, roth, agentic."),
        "parameters": {"type": "object", "properties": {
            "accounts": {"type": "array", "items": {"type": "object", "properties": {
                "account_number": {"type": "string"},
                "type": {"type": "string", "description": "individual | roth | agentic"},
                "buying_power": {"type": "number"}}}},
            "positions": {"type": "array", "items": {"type": "object", "properties": {
                "ticker": {"type": "string"},
                "shares": {"type": "number"},
                "account": {"type": "string", "description": "individual | roth | agentic"},
                "average_buy_price": {"type": "number"},
                "market_value": {"type": "number", "description": "current $ value of the position"}}}},
        }, "required": ["positions"]},
    },
    {
        "name": "get_pending_trades",
        "description": "Show all trades currently in the hold queue — ones that have been scored but not yet approved or rejected.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_portfolio_health",
        "description": "Concentration analysis, thesis drift check, position sizing. Returns warnings and strengths. Use for morning brief or any portfolio review.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "log_market_note",
        "description": "Log a market observation, earnings note, or thesis-relevant event for a ticker.",
        "parameters": {"type": "object", "properties": {
            "ticker":  {"type": "string"},
            "note":    {"type": "string", "description": "The observation — earnings, news, thesis update, etc."},
            "source":  {"type": "string", "description": "observation | earnings | news | thesis_update"},
        }, "required": ["ticker", "note"]},
    },
    {
        "name": "get_market_notes",
        "description": "Get recent market notes for a ticker or across all positions.",
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string", "description": "Specific ticker, or omit for all positions"},
            "limit":  {"type": "integer", "description": "Max entries to return (default 10)"},
        }, "required": []},
    },
    {
        "name": "wealth_morning_brief",
        "description": "Assemble the portfolio section for the morning brief — totals, warnings, pending trades, recent notes.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "get_market_quote",
        "description": "Fetch a live market quote for a single ticker. Stocks/ETFs use Finviz Elite (real-time, no rate limits). BTC uses CoinGecko. Requires FINVIZ_AUTH_TOKEN env var for equities.",
        "parameters": {"type": "object", "properties": {
            "ticker": {"type": "string", "description": "Stock, ETF, or crypto ticker symbol (NVDA, IBIT, BTC, etc.)"}
        }, "required": ["ticker"]},
    },
    {
        "name": "get_portfolio_live_prices",
        "description": "Fetch live prices for all portfolio positions in one Finviz Elite bulk call. BTC fetched separately via CoinGecko. Returns {ticker: {price, pct_change, change, volume}}. Requires FINVIZ_AUTH_TOKEN env var.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "finviz_screen",
        "description": "Navigate Finviz Elite screener via browser and return raw page text for Iron Mind to parse. Use for complex screener queries with filters (sector, EPS growth, MA, etc.). Requires configure(browser_fn=...) and FINVIZ_AUTH_TOKEN env var.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Free-text description of the screen to run (e.g. 'AI infrastructure stocks above 50-day MA with EPS growth > 20%')"}
        }, "required": ["query"]},
    },
]

if __name__ == "__main__":
    print(f"Wealth module: {len(WEALTH_TOOL_IMPLS)} tools, {len(WEALTH_TOOL_SCHEMAS)} schemas")
    p = get_portfolio()
    print(f"Portfolio: {p['position_count']} positions, known value: ${p['known_market_value']:,.0f}")
