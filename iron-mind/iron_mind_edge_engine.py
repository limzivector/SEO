"""
iron_mind_edge_engine.py — Law 17 EDGE DISCOVERY ENGINE

The cowboy-account alpha source (Agentic ••5833, 2026-06-18 — Alex: "the
absolute edge", "max growth, I have the balls to hold").

THE PROBLEM IT SOLVES
=====================
The live edge-scan (telegram `_scan_edge`) used to screen only the ~9
mega-cap whale names — the structural NO-EDGE zone (Law 12: a name on every
public screen is where the giants already are; a small account has no
corner there). The real small-account edge lives in quality small/mid-caps
(<= $10B) with fresh opportunistic insider clusters — but screening that
field is expensive (~6s/ticker over a few hundred names), far too slow for
a live Telegram turn.

THE FIX: run the WIDE, expensive hunt OFF the hot path (scheduled, paced),
writing a ranked candidate cache. The live scan reads it instantly and
grades the top names LIVE.

SOURCES (merged & ranked)
=========================
  1. Opportunistic insider clusters across a WIDE quality small/mid-cap
     universe (Finviz Elite: <= $10B, ROIC > 12, sane debt, real growth)
     — the structural small-account edge (Law 12/17,
     Cohen-Malloy-Pomorski J.Finance 2012: opportunistic open-market buys
     by non-routine insiders earn ~9.8%/yr value-weighted).
  2. Whale 13F consensus ADDs / NEW initiations (whale_delta) — multiple
     curated super-investors buying the same name this quarter.

CONFLUENCE (a name with BOTH a fresh insider cluster AND multi-whale 13F
consensus) is the strongest signal and is scored highest.

OUTPUT: data/cache/edge_candidates.json
  {ok, ts, scanned, universe_size, insider_hits, whale_adds,
   candidates: [{ticker, edge_score, edge_reasons, insider, whale}], ...}

Public API
==========
  configure(finance_module, sec_module, tg_fn, log_fn)
  run_edge_discovery(...) -> dict
  load_edge_candidates(max_age_hours=48) -> dict   # fast read for live scan
  run_scheduled_discovery() -> dict                # SCHEDULER_TASK entry
  SCHEDULER_TASK
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

# A clean, actionable equity ticker (1–5 letters, optional .CLASS suffix). 13F
# holdings that don't resolve to a public ticker come back as "CUSIP:xxxxxxxxx"
# pseudo-tickers — not actionable, must never reach the candidate field.
_TICKER_RE = re.compile(r"^[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?$")


def _is_real_ticker(t: str) -> bool:
    return bool(t) and not t.startswith("CUSIP:") and bool(_TICKER_RE.match(t))

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "data", "cache")
EDGE_CACHE_F = os.path.join(CACHE_DIR, "edge_candidates.json")
# Disk-cached small/mid-cap universe (24h). The wide Finviz screen is the 429-storm
# source — it was re-run on EVERY edge scan. Caching it to disk (shared across
# processes) means the screen fires ~once/day, not every run; a stale cache still
# beats the static curated fallback. (2026-06-26 fix for the recurring 429 storm.)
_UNIVERSE_CACHE_F = os.path.join(CACHE_DIR, "edge_universe.json")
_UNIVERSE_TTL_H = 24.0
# A universe smaller than this is a throttled/partial screen, NOT the real field —
# never trust or cache it. The 2026-06-27 poison: a 429-truncated 2-name Finviz screen
# got cached as the canonical 24h universe and collapsed the daily insider-cluster hunt
# to 2 names. A healthy screen (100+) and the curated fallback (45) both clear this floor;
# only degraded results fail it. Scaled by min(.., max_n) so a deliberately small request
# is never over-rejected.
_MIN_UNIVERSE = 20

# ── Injected dependencies (set by configure) ───────────────────────────────────
FIN = None   # iron_mind_finance
SEC = None   # iron_mind_sec
_TG: Callable = lambda *_a, **_kw: None
_LOG: Callable = lambda *_a, **_kw: None


def configure(*, finance_module=None, sec_module=None, tg_fn=None, log_fn=None):
    global FIN, SEC, _TG, _LOG
    if finance_module is not None:
        FIN = finance_module
    if sec_module is not None:
        SEC = sec_module
    if tg_fn is not None:
        _TG = tg_fn
    if log_fn is not None:
        _LOG = log_fn


# ── Wide edge universe ──────────────────────────────────────────────────────────
# The Finviz screen is the systematic, refreshing source. The fallback list is a
# curated set of quality compounder-class small/mid-caps so the engine still
# produces a real field if Finviz Elite is unreachable (the engine never goes
# blind). Names roughly <= $10B with durable economics — the edge zone.
_FALLBACK_EDGE_UNIVERSE: tuple[str, ...] = (
    "CPRT", "POOL", "TREX", "WST", "EXPO", "FICO", "TPL", "WING", "DECK",
    "CSWI", "WSO", "ENSG", "EVR", "MEDP", "HALO", "RMD", "TYL", "MANH",
    "PCTY", "DOCN", "GLOB", "CELH", "FND", "SITE", "AAON", "ATKR", "IBP",
    "BLD", "SKY", "CROX", "ELF", "MGNI", "PLMR", "KNSL", "AX", "WD",
    "SFBS", "FFIN", "PJT", "HQY", "PRGS", "QLYS", "RELY", "DV", "NVEE",
)


def _read_universe_cache(max_age_h: float | None) -> list[str] | None:
    """Read the cached edge universe. max_age_h=None -> any age (stale OK). None if
    missing/empty/too-old."""
    try:
        with open(_UNIVERSE_CACHE_F, encoding="utf-8") as f:
            d = json.load(f)
        tk = d.get("tickers") or []
        if not tk:
            return None
        if max_age_h is not None:
            import time as _t
            age_h = (_t.time() - float(d.get("ts_epoch") or 0)) / 3600.0
            if age_h > max_age_h:
                return None
        return [str(t).upper() for t in tk if t]
    except Exception:
        return None


def _write_universe_cache(tickers: list[str]) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        import time as _t
        tmp = _UNIVERSE_CACHE_F + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts_epoch": _t.time(), "n": len(tickers), "tickers": tickers}, f)
        os.replace(tmp, _UNIVERSE_CACHE_F)
    except Exception as e:
        _LOG(f"[EDGE] universe cache write failed: {e}")


def _build_edge_universe(max_n: int) -> list[str]:
    """The WIDE quality small/mid-cap field (<= $10B — the edge zone). 24h DISK CACHE
    first (so the daily scan doesn't cold-screen Finviz every run — the 429-storm
    source); live Elite screen on a cache miss; a STALE cache beats the curated
    fallback (a day-old real screen > a static list); curated fallback only if no
    cache exists at all. The hunt never goes blind, and Finviz isn't hammered."""
    # The "real field" floor: a partial/throttled screen (or an already-poisoned
    # cache) that yields only a handful of names is NOT the universe and must never
    # collapse the hunt. Scaled down for a deliberately small request so it never
    # over-rejects a legitimately small one.
    eff_min = min(_MIN_UNIVERSE, max_n)
    # 1) Fresh cache — the common path; no Finviz hit at all. A "fresh" cache below the
    #    floor is a poisoned partial (the 2026-06-27 2-name poison) — reject + rebuild.
    fresh = _read_universe_cache(max_age_h=_UNIVERSE_TTL_H)
    if fresh and len(fresh) >= eff_min:
        return fresh[:max_n]
    if fresh:
        _LOG(f"[EDGE] universe cache has only {len(fresh)} names (< {eff_min}) — "
             f"poisoned/partial, ignoring and rebuilding")
    # 2) Cache miss/expired/poisoned — run the live screen ONCE and re-cache it.
    tickers: list[str] = []
    if FIN is not None:
        try:
            filters = {
                "market_cap_min": "midunder",   # <= $10B — the small-account edge zone (Law 12)
                "roic_min": 12,                 # quality capital allocation
                "debt_eq_max": 1,               # sane balance sheet
                "sales_growth_5y_past_min": 10, # real organic growth
                "profit_margin_min": 5,         # actually profitable
            }
            res = FIN.finviz_screen_universe(filters, max_results=max_n) or {}
            if isinstance(res, dict) and res.get("_error"):
                _LOG(f"[EDGE] universe screen error: {res['_error']} — trying stale cache/fallback")
            for row in res.get("tickers", []) or []:
                if not isinstance(row, dict):
                    continue
                t = (row.get("Ticker") or row.get("ticker") or "").upper().strip()
                if t:
                    tickers.append(t)
        except Exception as e:
            _LOG(f"[EDGE] universe screen exception: {e} — trying stale cache/fallback")
    tickers = list(dict.fromkeys(tickers))[:max_n]
    # Only trust + cache a screen that returned a REAL field. A tiny partial result
    # (throttled / 429 mid-stream) is NEVER cached — that is exactly the poison that
    # collapsed the hunt to 2 names; discard it and fall through to a sane field.
    if len(tickers) >= eff_min:
        _write_universe_cache(tickers)
        return tickers
    if tickers:
        _LOG(f"[EDGE] live screen returned only {len(tickers)} names (< {eff_min}) — "
             f"degraded/throttled, NOT caching; falling back")
    # 3) Screen failed/degraded — a STALE cached screen beats the static list, but only
    #    if it too clears the floor (a poisoned stale cache is worthless).
    stale = _read_universe_cache(max_age_h=None)
    if stale and len(stale) >= eff_min:
        _LOG(f"[EDGE] live screen unavailable — using stale universe cache ({len(stale)} names)")
        return stale[:max_n]
    # 4) No usable cache — curated fallback so the hunt is never blind.
    _LOG("[EDGE] no usable universe cache — using curated fallback list")
    return list(_FALLBACK_EDGE_UNIVERSE)[:max_n]


# ── Edge scoring ────────────────────────────────────────────────────────────────
def _score_candidate(rec: dict) -> tuple[float, list[str]]:
    """Rank a candidate by edge STRENGTH. Confluence (insider + whale) tops the
    board; a fresh open-market insider CLUSTER outweighs a single buy; multi-whale
    13F consensus adds independent conviction. Explainable, bounded 0–100ish."""
    s = 0.0
    reasons: list[str] = []
    ins = rec.get("insider")
    if ins:
        if ins.get("cluster_buy_detected"):
            s += 40.0
            reasons.append(f"insider CLUSTER buy ({ins.get('cluster_n_insiders', 0)} insiders)")
        else:
            s += 18.0
            reasons.append("opportunistic insider buy")
        val = float(ins.get("cluster_opp_value") or ins.get("opportunistic_buy_value") or 0.0)
        s += min(20.0, val / 1_000_000 * 20.0)   # $1M opportunistic buy -> +20 (capped)
        n = int(ins.get("cluster_n_insiders") or ins.get("opportunistic_buy_count") or 0)
        s += min(10.0, n * 3.0)
    whale = rec.get("whale")
    if whale:
        nw = int(whale.get("n_whales") or len(whale.get("whales") or []))
        s += min(25.0, nw * 8.0)
        reasons.append(f"{nw}-whale 13F consensus")
        actions = whale.get("actions") or []
        if "NEW" in actions:
            s += 5.0
            reasons.append("new whale initiation")
    if ins and whale:
        s += 15.0
        reasons.insert(0, "CONFLUENCE: insider + whale")
    return round(s, 1), reasons


# ── Discovery run ────────────────────────────────────────────────────────────────
def run_edge_discovery(*, max_universe: int = 120, lookback_days: int = 21,
                       min_buy_value: float = 100_000.0) -> dict:
    """Run the WIDE edge hunt and write the ranked candidate cache.

    Heavy (~6s/insider-screened ticker) — meant for the SCHEDULED off-path job,
    never the live turn. Returns the cache payload.
    """
    if SEC is None:
        return {"ok": False, "error": "SEC layer not configured"}
    ts = datetime.now(PACIFIC).isoformat(timespec="seconds")
    errors: list[str] = []

    universe = _build_edge_universe(max_universe)
    _LOG(f"[EDGE] discovery: scanning {len(universe)} small/mid-cap names for "
         f"opportunistic insider clusters (lookback {lookback_days}d)…")

    # 1. Opportunistic insider clusters across the WIDE field — the real edge hunt.
    insider_hits: dict[str, dict] = {}
    try:
        ins = SEC.opportunistic_insider_screen(
            universe, lookback_days=lookback_days,
            min_buy_value=min_buy_value, max_tickers=max_universe) or {}
        if ins.get("_error"):
            errors.append(f"insider_screen: {ins['_error']}")
        for c in ins.get("candidates", []) or []:
            t = (c.get("ticker") or "").upper().strip()
            if _is_real_ticker(t):
                insider_hits[t] = c
    except Exception as e:
        errors.append(f"insider_screen exception: {e}")

    # 2. Whale 13F consensus ADDs / NEW initiations — independent conviction.
    whale_adds: dict[str, dict] = {}
    try:
        wd = SEC.whale_delta(min_consensus=2, cluster_only=True) or {}
        if wd.get("errors"):
            # whale_delta returns per-filer errors; only note if it produced nothing
            pass
        for a in wd.get("consensus_adds", []) or []:
            t = (a.get("ticker") or "").upper().strip()
            if _is_real_ticker(t):
                # normalize whale list -> count
                a = dict(a)
                a["n_whales"] = int(a.get("n_whales") or len(a.get("whales") or []))
                whale_adds[t] = a
    except Exception as e:
        errors.append(f"whale_delta exception: {e}")

    # 3. Merge into per-ticker records.
    recs: dict[str, dict] = {}
    for t, c in insider_hits.items():
        recs.setdefault(t, {"ticker": t})["insider"] = c
    for t, a in whale_adds.items():
        recs.setdefault(t, {"ticker": t})["whale"] = a

    for t, r in recs.items():
        r["edge_score"], r["edge_reasons"] = _score_candidate(r)

    ranked = sorted(recs.values(), key=lambda r: -r["edge_score"])[:40]

    out = {
        "ok": True,
        "ts": ts,
        "universe_size": len(universe),
        "scanned": len(universe),
        "insider_hits": len(insider_hits),
        "whale_adds": len(whale_adds),
        "candidates": ranked,
        "lookback_days": lookback_days,
        "errors": errors,
    }
    _write_cache(out)
    _LOG(f"[EDGE] discovery complete — {len(ranked)} ranked candidates "
         f"({len(insider_hits)} insider, {len(whale_adds)} whale-consensus), "
         f"{len(errors)} errors")
    return out


def _write_cache(payload: dict) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = EDGE_CACHE_F + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, EDGE_CACHE_F)
    except Exception as e:
        _LOG(f"[EDGE] cache write failed: {e}")


def load_edge_candidates(max_age_hours: float = 48.0) -> dict:
    """Fast read of the ranked candidate cache for the live edge-scan.

    Returns {ok, fresh, age_hours, ts, candidates, ...}. fresh=False means the
    cache is missing or older than max_age_hours — the caller should fall back to
    a live scan (and the cache is still returned so a slightly-stale field beats
    nothing).
    """
    try:
        with open(EDGE_CACHE_F, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"ok": False, "fresh": False, "reason": "no cache yet", "candidates": []}
    except Exception as e:
        return {"ok": False, "fresh": False, "reason": f"cache unreadable: {e}",
                "candidates": []}
    age_hours = None
    try:
        ts = datetime.fromisoformat(data.get("ts"))
        age_hours = (datetime.now(PACIFIC) - ts).total_seconds() / 3600.0
    except Exception:
        pass
    fresh = age_hours is not None and age_hours <= max_age_hours
    data["fresh"] = fresh
    data["age_hours"] = round(age_hours, 1) if age_hours is not None else None
    return data


# ── Scheduler entry point ────────────────────────────────────────────────────────
def run_scheduled_discovery() -> dict:
    """Called daily by SCHEDULER_TASK. Runs the wide hunt and pings Telegram ONLY
    when a genuinely strong setup surfaces (edge_score >= 50 — typically a
    confluence or a hard insider cluster), so it's signal, never noise."""
    _LOG("[EDGE] scheduled edge discovery starting…")
    try:
        result = run_edge_discovery()
    except Exception as e:
        _LOG(f"[EDGE] scheduled discovery failed: {e}")
        return {"ok": False, "error": str(e)}
    # ATTRIBUTION: tag the top discovery candidates so we later measure whether the
    # edge engine's picks actually print alpha (source="edge"). Best-effort.
    try:
        import iron_mind_attribution as ATTR
        for c in (result.get("candidates") or [])[:8]:
            tk = c.get("ticker")
            if tk:
                ATTR.record("edge", tk, "long", horizon_days=90,
                            rationale=" | ".join((c.get("edge_reasons") or [])[:2]),
                            meta={"edge_score": c.get("edge_score")})
    except Exception as e:
        _LOG(f"[EDGE] attribution record failed: {e}")

    strong = [c for c in result.get("candidates", []) if c.get("edge_score", 0) >= 50]
    if strong:
        try:
            _TG(_format_digest(strong, result), tag="operator_question_answer")
        except Exception as e:
            _LOG(f"[EDGE] digest send failed: {e}")
        # Event-driven War Room presence: announce the edge setup so the Forge can
        # underwrite it (fail-open, rate-capped, deduped -- never breaks the scan).
        try:
            import iron_mind_forge as _FORGE
            top = strong[0]
            tk = top.get("ticker") or top.get("symbol") or ""
            extra = ", ".join(str(c.get("ticker") or c.get("symbol") or "") for c in strong[1:4] if (c.get("ticker") or c.get("symbol")))
            hl = (f"Edge setup: {tk} edge_score {top.get('edge_score')}"
                  + (f" ({top.get('signal') or top.get('reason')})" if (top.get('signal') or top.get('reason')) else "")
                  + (f"; also {extra}" if extra else "") + " — Forge, underwrite it?")
            _FORGE.forge_warroom_announce("edge", hl, ticker=tk)
        except Exception as e:
            _LOG(f"[EDGE] war room announce failed (non-fatal): {e}")
    return result


def _format_digest(strong: list[dict], result: dict) -> str:
    lines = [
        "🔭 *Edge Discovery — strong setup surfaced*",
        f"Scanned {result.get('scanned', 0)} small/mid-caps | "
        f"{result.get('insider_hits', 0)} insider clusters | "
        f"{result.get('whale_adds', 0)} whale-consensus adds",
        "",
    ]
    for c in strong[:6]:
        reasons = " · ".join(c.get("edge_reasons", [])[:3])
        lines.append(f"• *{c['ticker']}* — edge {c['edge_score']} ({reasons})")
    lines.append("")
    lines.append("Say \"research the edge\" for the ranked write-up with thesis, size + kill-trigger.")
    return "\n".join(lines)


# ── Scheduler task definition — picked up by iron_mind_v6 boot block ─────────────
SCHEDULER_TASK = {
    "name": "edge_discovery_scan",
    "prompt": (
        "[EDGE DISCOVERY SCAN — daily 4:30 AM PT]\n\n"
        "Call iron_mind_edge_engine.run_scheduled_discovery().\n"
        "It runs the WIDE Law-17 hunt (opportunistic insider clusters across a "
        "quality small/mid-cap universe + 13F whale consensus adds), writes the "
        "ranked candidate cache the live edge-scan reads, and pings Telegram ONLY "
        "if a strong setup (edge_score >= 50) surfaces.\n"
        "NO_ACTION if run_scheduled_discovery already fired within the last 12 hours.\n\n"
        "OUTPUT DISCIPLINE (2026-06-29 lean): the cache refresh IS the job and is "
        "silent by design. Output EXACTLY NO_ACTION unless a setup actually cleared "
        "the edge>=50 ping threshold (a real actionable candidate). Never narrate "
        "plumbing — 'scan complete / cache written / nothing fired / working as "
        "designed / merged PR / reseeder running / 429 cooldown' is NO_ACTION, not a "
        "Telegram message."
    ),
    "trigger": {"type": "daily", "at": "04:30"},
    "window_note": "Edge discovery scan — daily 4:30 AM PT",
}
