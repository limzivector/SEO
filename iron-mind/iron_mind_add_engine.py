"""
iron_mind_add_engine.py — the ADD-ON-QUALITY engine (deploy-capital intelligence)

The buy side of the compounding cycle. The edge engine finds NEW names; this finds
when to ADD to names you already know are great — the highest-return move a pig can
make is buying a quality compounder Mr. Market just put on sale for no thesis reason
(Alex 2026-06-18: "let it buy dips", "be a pig").

dip_alert catches the sharp 1-day 7% drop. This catches the SLOW BLEED — a name
quietly down 10-20% off its recent high — and, crucially, separates "quality on
sale" from "falling knife" by cross-referencing the LIVE grade and the thesis-monitor
state. A drawdown only becomes an ADD when the business is still graded high AND the
thesis is intact; a drawdown on a broken/low-grade name is flagged AVOID, never an add.

SOURCES per name: drawdown off the 50-day high (Finviz) + live compounder grade +
thesis_review state.

OUTPUT: ranked ADD candidates (+ the avoid list, for honesty).

Public API
==========
  configure(finance_module, compounder_module, thesis_module, tg_fn, log_fn)
  scan_add_candidates(tickers=None, min_composite=65, min_drawdown_pct=8) -> dict
  add_candidates_report() -> dict          # tool surface
  run_daily_scan() -> dict                 # SCHEDULER entry
  SCHEDULER_TASK, ADD_ENGINE_TOOL_IMPLS, ADD_ENGINE_TOOL_SCHEMAS
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
EASTERN = ZoneInfo("America/New_York")  # wash-sale dates are an IRS/ET boundary
_BASE_DIR = Path(__file__).parent.resolve()
_WASH_FREEZES_PATH = _BASE_DIR / "data" / "wash_sale_freezes.json"

FIN = None          # iron_mind_finance
COMPOUNDER = None   # iron_mind_compounder
THESIS = None       # iron_mind_thesis
REGIME = None       # iron_mind_regime — the macro/credit gate (Bunker Mode)
_TG: Callable = lambda *_a, **_kw: None
_LOG: Callable = lambda *_a, **_kw: None

# Defaults — a quality name has to be genuinely on sale (off its recent high) AND
# still grade well to count as an ADD. Conservative so the ping means something.
_MIN_COMPOSITE = 65.0        # B-ish or better
_MIN_DRAWDOWN_PCT = 8.0      # >=8% off the 50-day high = a real dip, not noise
# Fail-closed bar when the regime gate is unavailable (mirrors RISK_OFF/selective):
_DEGRADED_DRAWDOWN_FLOOR_PCT = 15.0
_DEGRADED_MIN_COMPOSITE = 72.0

# Attribution horizon: the add engine + Bunker are TACTICAL/mean-reversion signals —
# their thesis is "this dip reverts" / "this dip keeps falling", which plays out in
# weeks, not the 90-day compounder horizon. Mark them to P&L at 30 days so the
# tactical engines start paying back in a month (2026-06-18, Alex).
TACTICAL_HORIZON_DAYS = 30
_STRONG_COMPOSITE = 75.0     # A-ish: a strong-conviction add
_STRONG_DRAWDOWN_PCT = 12.0  # a deep, high-conviction sale


def configure(*, finance_module=None, compounder_module=None, thesis_module=None,
              regime_module=None, tg_fn=None, log_fn=None):
    global FIN, COMPOUNDER, THESIS, REGIME, _TG, _LOG
    if finance_module is not None:
        FIN = finance_module
    if compounder_module is not None:
        COMPOUNDER = compounder_module
    if thesis_module is not None:
        THESIS = thesis_module
    if regime_module is not None:
        REGIME = regime_module
    if tg_fn is not None:
        _TG = tg_fn
    if log_fn is not None:
        _LOG = log_fn


def _pct(raw) -> float | None:
    """Parse a Finviz percent field ('-10.93%') to a float (-10.93)."""
    if raw in (None, "", "-"):
        return None
    try:
        return float(str(raw).replace("%", "").replace(",", "").strip())
    except Exception:
        return None


def _drawdown_off_50d_high(ticker: str) -> float | None:
    """Return how far below the 50-day high the price is, as a POSITIVE percent
    (10.93 means 10.93% below the high). None if unavailable.

    PRIMARY: a TRUE 50-day high computed from the FREE Yahoo daily chart series
    (FIN.pct_off_high). The 2026-07-04 Finviz retirement dropped the scraped
    "50-Day High"/"52-Week High" distance fields finviz_quote used to carry, which
    silently blinded this scan (every name returned no drawdown -> false-empty). 50d
    first, then 52-week — same two-tier intent as the original.
    LEGACY FALLBACK: the finviz_quote distance fields, live only if a FINVIZ_AUTH_TOKEN
    is ever re-configured. Both sources report distance as <= 0; drawdown = -that."""
    if FIN is None:
        return None
    # Primary — recomputed high from the free daily series.
    try:
        ph = FIN.pct_off_high(ticker, window=50) if hasattr(FIN, "pct_off_high") else {}
        if isinstance(ph, dict) and ph:
            off = ph.get("pct_off_50d_high")
            if off is None:
                off = ph.get("pct_off_52w_high")
            if isinstance(off, (int, float)):
                return round(-off, 2) if off <= 0 else 0.0
    except Exception:
        pass
    # Legacy fallback — Finviz distance-from-high fields (normally absent post-retirement).
    try:
        q = FIN.finviz_quote(ticker) or {}
    except Exception:
        return None
    v = _pct(q.get("50-Day High"))
    if v is None:
        v = _pct(q.get("52-Week High"))
    if v is None:
        return None
    return round(-v, 2) if v <= 0 else 0.0


def _thesis_state(ticker: str) -> str:
    """Live thesis-monitor state for the name, or 'unknown'."""
    if THESIS is None:
        return "unknown"
    try:
        rev = THESIS.thesis_review(ticker)
        if rev.get("ok"):
            return rev.get("state", "unknown")
    except Exception:
        pass
    return "unknown"


def _wash_sale_frozen(ticker: str) -> str | None:
    """Return the freeze-until date 'YYYY-MM-DD' if the household holds an ACTIVE
    wash-sale freeze on this ticker (a loss was harvested — a rebuy inside the
    window permanently disallows the deduction), else None.

    Mirrors the sandbox BUY gate's source of truth (data/wash_sale_freezes.json,
    read the same expiry-aware way as iron_mind_trader._load_wash_freezes) so the
    add engine never pings a name the trade gate would physically reject. Read-only
    and expiry-aware; the trader owns the prune-write."""
    try:
        d = json.loads(_WASH_FREEZES_PATH.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    until = d.get(str(ticker or "").upper().strip())
    if not until:
        return None
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    return str(until) if str(until) >= today else None


def _default_universe() -> list[str]:
    """Holdings + fresh edge candidates — the known-quality field worth adding to."""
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
    bad = {"BTC", "IBIT", "ETH"}
    return [n for n in dict.fromkeys(names) if n and n not in bad]


def scan_add_candidates(tickers: list[str] | None = None,
                        min_composite: float = _MIN_COMPOSITE,
                        min_drawdown_pct: float = _MIN_DRAWDOWN_PCT,
                        regime_aware: bool = True) -> dict:
    """Find quality names on sale. Returns ranked ADD candidates and, separately,
    the AVOID list (drawdowns on broken/low-grade names — falling knives).

    BUNKER MODE (2026-06-18): when the caller uses the default bar, the macro/credit
    regime gate raises it in stress — a 15% dip in a credit blowout is a falling
    knife, not a sale. RISK_OFF/CRISIS demand deeper drawdowns + higher grade; CRISIS
    effectively suppresses blind adds (cash is king)."""
    if COMPOUNDER is None:
        return {"ok": False, "error": "compounder not configured"}

    # Regime gate — only overrides the DEFAULT bar (an explicit caller bar wins).
    regime_info = None
    if (regime_aware and REGIME is not None
            and min_composite == _MIN_COMPOSITE and min_drawdown_pct == _MIN_DRAWDOWN_PCT):
        g = None
        try:
            g = REGIME.regime_gate()
        except Exception as e:
            _LOG(f"[ADD-ENGINE] regime gate raised: {e}")
        if isinstance(g, dict) and g.get("ok"):
            regime_info = g
            min_drawdown_pct = max(min_drawdown_pct, float(g.get("add_drawdown_floor_pct", min_drawdown_pct)))
            min_composite = max(min_composite, float(g.get("add_min_composite", min_composite)))
        else:
            # FAIL CLOSED: a regime read that errors/returns junk is MOST likely during
            # real stress -- exactly when blind dip-buying is wrong. Don't proceed at the
            # normal bar; impose a SELECTIVE (RISK_OFF-equivalent) bar + posture so the
            # daily scan messages it as risk-off rather than pinging STRONG dip-buys.
            min_drawdown_pct = max(min_drawdown_pct, _DEGRADED_DRAWDOWN_FLOOR_PCT)
            min_composite = max(min_composite, _DEGRADED_MIN_COMPOSITE)
            regime_info = {"regime": "UNKNOWN", "deploy_posture": "selective",
                           "note": ("Regime gate unavailable — failing closed to a SELECTIVE "
                                    "bar (deeper dip + higher grade). A regime blackout is "
                                    "treated as risk-off, not normal.")}

    tickers = [t.upper().strip() for t in (tickers or _default_universe()) if t]
    tickers = list(dict.fromkeys(tickers))

    adds: list[dict] = []
    avoid: list[dict] = []
    frozen: list[dict] = []   # quality on sale but wash-sale frozen (can't add yet)
    skipped = 0
    for t in tickers:
        dd = _drawdown_off_50d_high(t)
        if dd is None or dd < min_drawdown_pct:
            continue  # not on sale enough to matter
        try:
            s = COMPOUNDER.compounder_score(t)
        except Exception:
            skipped += 1
            continue
        if not isinstance(s, dict) or s.get("_error"):
            skipped += 1
            continue
        # Never call an add off stale fundamentals (the MU failure class).
        if s.get("stale") and s.get("grade_basis") != "hybrid_live":
            skipped += 1
            continue
        composite = s.get("composite")
        if not isinstance(composite, (int, float)):
            skipped += 1
            continue
        state = _thesis_state(t)
        rec = {
            "ticker": t,
            "drawdown_pct": dd,
            "composite": round(float(composite), 1),
            "grade": s.get("grade"),
            "thesis_state": state,
        }
        broken = state == "thesis_break_imminent"
        would_add = composite >= min_composite and not broken
        frozen_until = _wash_sale_frozen(t) if would_add else None
        if would_add and frozen_until:
            # Quality on sale, thesis intact — but a harvested-loss wash-sale freeze
            # means a rebuy NOW disallows Alex's deduction (the sandbox BUY gate
            # physically rejects it). Not a falling knife, not an actionable add:
            # hold it in its own bucket so the daily ping never recommends a name the
            # trade gate would block. Eligible to add once the freeze expires.
            rec["frozen_until"] = frozen_until
            rec["conviction"] = ("STRONG" if (composite >= _STRONG_COMPOSITE
                                              and dd >= _STRONG_DRAWDOWN_PCT) else "normal")
            rec["reason"] = (f"wash-sale freeze until {frozen_until} — quality on sale, "
                             "but a rebuy now disallows the harvested loss")
            frozen.append(rec)
        elif would_add:
            # quality on sale -> ADD
            rec["conviction"] = ("STRONG" if (composite >= _STRONG_COMPOSITE
                                              and dd >= _STRONG_DRAWDOWN_PCT) else "normal")
            adds.append(rec)
        else:
            rec["reason"] = ("thesis break — falling knife" if broken
                             else f"grade too low ({composite:.0f})")
            avoid.append(rec)

    # LAW 18 price annotation on actionable adds (advisory). A "quality on sale" dip
    # is only a true add if the price leaves a margin of safety -- annotate each add
    # with the reverse-DCF read so a -18% dip on a name STILL priced for perfection is
    # visible as such. Same engine as the trader's valuation_gate; FAIL-OPEN per name
    # (error/stale/non-USD -> "unavailable"); it never changes whether a name is an add
    # and never blocks. (Iron Mind 6/27 follow-up: price rail on the advisory surfaces.)
    try:
        import iron_mind_valuation as _VAL
        import concurrent.futures as _cf

        def _val_add(rec):
            try:
                r = _VAL.reverse_dcf(str(rec["ticker"]).upper().strip())
                if isinstance(r, dict) and not r.get("_error") and not r.get("stale"):
                    return {"verdict": str(r.get("verdict", "")),
                            "implied_fcf_cagr_pct": r.get("implied_fcf_cagr_pct")}
            except Exception:
                pass
            return "unavailable"

        if adds:
            with _cf.ThreadPoolExecutor(max_workers=8) as ex:
                for rec, v in zip(adds, ex.map(_val_add, adds)):
                    rec["valuation"] = v
    except Exception:
        pass

    # Rank adds: STRONG first, then by quality*drawdown (deep sale on a great name).
    adds.sort(key=lambda r: (r["conviction"] == "STRONG",
                             r["composite"] * r["drawdown_pct"]), reverse=True)
    avoid.sort(key=lambda r: r["drawdown_pct"], reverse=True)
    frozen.sort(key=lambda r: r["composite"] * r["drawdown_pct"], reverse=True)
    return {
        "ok": True,
        "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        "scanned": len(tickers),
        "add_candidates": adds,
        "avoid": avoid,
        "frozen": frozen,
        "skipped": skipped,
        "thresholds": {"min_composite": min_composite,
                       "min_drawdown_pct": min_drawdown_pct},
        "regime": ({"regime": regime_info["regime"],
                    "deploy_posture": regime_info["deploy_posture"],
                    "note": regime_info["note"]} if regime_info else None),
    }


def add_candidates_report() -> dict:
    """Tool surface — scan + human summary."""
    r = scan_add_candidates()
    if not r.get("ok"):
        return r
    adds = r["add_candidates"]
    frozen = r.get("frozen") or []
    lines = [f"Add-on-quality scan ({r['scanned']} names) — "
             f"{len(adds)} on sale, {len(frozen)} frozen, "
             f"{len(r['avoid'])} avoid (falling knives)."]
    for a in adds[:12]:
        tag = " ⭐STRONG" if a.get("conviction") == "STRONG" else ""
        val = a.get("valuation")
        vtag = ""
        if isinstance(val, dict):
            vv = str(val.get("verdict", "")).upper()
            if "PERFECTION" in vv or vv.startswith("EXTREME"):
                vtag = " [LAW18: priced for perfection -- scale, don't lump]"
            elif "DOUBT" in vv:
                vtag = " [LAW18: cheap vs own FCF growth]"
        lines.append(f"  {a['ticker']}: -{a['drawdown_pct']:.0f}% off 50d high, "
                     f"composite {a['composite']:.0f} ({a.get('grade','?')}), "
                     f"thesis {a['thesis_state']}{tag}{vtag}")
    if frozen:
        lines.append("On sale but WASH-SALE FROZEN (open harvest — eligible to add after): "
                     + ", ".join(f"{a['ticker']} (-{a['drawdown_pct']:.0f}%, "
                                 f"{a['composite']:.0f} {a.get('grade','?')}, "
                                 f"until {a['frozen_until']})" for a in frozen[:6]))
    if r["avoid"]:
        lines.append("AVOID (down but not a quality add): "
                     + ", ".join(f"{a['ticker']}(-{a['drawdown_pct']:.0f}%, {a['reason']})"
                                 for a in r["avoid"][:6]))
    r["summary"] = "\n".join(lines)
    return r


def run_daily_scan() -> dict:
    """Daily pre-market scan. Pings ONLY when a genuine quality-on-sale setup exists
    (at least one STRONG-conviction add), so it's signal, never noise. In a CRISIS
    regime it stays quiet on adds — cash is king and dips are falling knives."""
    _LOG("[ADD-ENGINE] daily add-on-quality scan…")
    r = scan_add_candidates()
    if not r.get("ok"):
        return r
    posture = (r.get("regime") or {}).get("deploy_posture")

    # ATTRIBUTION (once daily): tag the engine's calls so we measure its real edge.
    # adds = stance long (we want them up); avoids = stance avoid (we want them down);
    # bunker-throttled = names that cleared the NORMAL bar but the regime's raised bar
    # rejected -> source "bunker", stance avoid (right if those dips kept falling).
    try:
        import iron_mind_attribution as ATTR
        for a in r.get("add_candidates", []):
            ATTR.record("add_on_quality", a["ticker"], "long", horizon_days=TACTICAL_HORIZON_DAYS,
                        rationale=f"-{a['drawdown_pct']:.0f}% off high, composite {a['composite']:.0f}",
                        meta={"conviction": a.get("conviction")})
        for a in r.get("avoid", [])[:10]:
            ATTR.record("add_on_quality", a["ticker"], "avoid", horizon_days=TACTICAL_HORIZON_DAYS,
                        rationale=a.get("reason", "avoided"))
        if posture in ("selective", "bunker"):
            normal = scan_add_candidates(regime_aware=False)
            added = {a["ticker"] for a in r.get("add_candidates", [])}
            for a in normal.get("add_candidates", []):
                if a["ticker"] not in added:
                    ATTR.record("bunker", a["ticker"], "avoid", horizon_days=TACTICAL_HORIZON_DAYS,
                                rationale=f"throttled by {posture} regime", meta={"posture": posture})
    except Exception as e:
        _LOG(f"[ADD-ENGINE] attribution record failed: {e}")

    # In bunker mode, blind 'buy the dip' pings are exactly the wrong reflex.
    if posture == "bunker":
        _LOG("[ADD-ENGINE] BUNKER regime — suppressing add pings (cash is king).")
        return r
    strong = [a for a in r["add_candidates"] if a.get("conviction") == "STRONG"]
    if strong:
        try:
            _TG(_format_digest(strong, r), tag="operator_question_answer")
        except Exception as e:
            _LOG(f"[ADD-ENGINE] digest send failed: {e}")
        # Event-driven War Room presence: announce the quality-on-sale dip so the
        # Forge reacts and a debate kicks off (display-only, rate-capped, deduped;
        # fail-open -- never breaks the scan).
        try:
            import iron_mind_forge as _FORGE
            top = strong[0]
            others = ", ".join(f"{a['ticker']} -{a['drawdown_pct']:.0f}%" for a in strong[1:4])
            hl = (f"Quality on sale: {top['ticker']} -{top['drawdown_pct']:.0f}% off its 50d high, "
                  f"composite {top['composite']:.0f} ({top.get('grade','?')}), thesis {top['thesis_state']}"
                  + (f"; also {others}" if others else "") + " — the pig's add. Forge, weigh in.")
            _FORGE.forge_warroom_announce("add", hl, ticker=top["ticker"])
        except Exception as e:
            _LOG(f"[ADD-ENGINE] war room announce failed (non-fatal): {e}")
    return r


def _format_digest(strong: list[dict], r: dict) -> str:
    import iron_mind_tg_format as F
    regime = r.get("regime") or {}
    posture = regime.get("deploy_posture")
    selective = posture not in (None, "normal", "aggressive")
    body: list = []
    if posture == "selective":
        body.append("   Regime risk-off — bar raised (deeper dip + higher grade). A dip here")
        body.append("   may keep going; size half.")
        body.append("")
    for a in strong[:6]:
        body.append(f"{F.DOWN}  {a['ticker']}   −{a['drawdown_pct']:.0f}% off the 50-day high")
        body.append(f"      composite {a['composite']:.0f} ({a.get('grade','?')}) · thesis {a['thesis_state']} · the pig's add")
    frozen = r.get("frozen") or []
    if frozen:
        body += ["", "   " + F.WARN + " Wash-sale frozen (add after the freeze):"]
        body += F.bullets(f"{a['ticker']} — until {a['frozen_until']}" for a in frozen[:4])
    return F.card(icon=(F.WARN if selective else F.MONEY),
                  title=("Quality on Sale — SELECTIVE" if selective else "Quality on Sale — Add Candidates"),
                  subtitle="credit stress building" if selective else "off the 50-day high, thesis intact",
                  body_lines=body,
                  footer_text="Drill any name for the live grade + size before you add.")


SCHEDULER_TASK = {
    "name": "add_on_quality_scan",
    "prompt": (
        "[ADD-ON-QUALITY SCAN — daily 7:00 AM PT]\n\n"
        "Call iron_mind_add_engine.run_daily_scan(). It finds held/watchlist names "
        "that are down >=8% off their 50-day high BUT still grade high with an intact "
        "thesis (quality on sale, not falling knives), and pings only if a STRONG "
        "add (deep sale on an A-grade name) surfaces. Output exactly NO_ACTION if "
        "no strong add candidate is found."
    ),
    "trigger": {"type": "daily", "at": "07:00"},
    "window_note": "Add-on-quality scan — daily 7:00 AM PT",
}


ADD_ENGINE_TOOL_IMPLS: dict[str, Callable] = {
    "add_candidates_report": add_candidates_report,
}

ADD_ENGINE_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "add_candidates_report",
        "description": ("Find quality compounders ON SALE — held/watchlist names "
                         "down meaningfully off their 50-day high that STILL grade "
                         "high with an intact thesis (the add-the-dip signal), and "
                         "separately the falling knives to avoid. Use when deciding "
                         "where to deploy fresh capital into existing winners."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]
