"""
iron_mind_concentration.py — the CONCENTRATION X-RAY

A pig concentrates with conviction — but the one thing that ruins a concentrated
book is HIDDEN correlation: thinking you hold 8 positions when you really hold one
macro bet wearing 8 tickers. NVDA + AVGO + TSM + ASML + MU + VRT aren't 6 bets —
they're one bet on the AI capex cycle. This X-rays the household (all 3 accounts)
into correlated THEME clusters so Alex concentrates with his eyes open.

Read-only, advisory, changes no trade authority. Information, not a restriction —
per the household doctrine the brain decides freely; this just makes the real
exposure visible (Munger: "you have to know what you don't know").

OUTPUT: weight by theme, the AI-complex super-cluster, HHI + effective number of
bets, the largest single name, and a plain verdict.

Public API
==========
  configure(wealth_module, finance_module, log_fn)
  concentration_xray() -> dict          # tool surface
  CONCENTRATION_TOOL_IMPLS / CONCENTRATION_TOOL_SCHEMAS
"""

from __future__ import annotations

import time as _time
from typing import Callable

WEALTH = None   # iron_mind_wealth
FIN = None      # iron_mind_finance
_LOG: Callable = lambda *_a, **_kw: None


def configure(*, wealth_module=None, finance_module=None, log_fn=None):
    global WEALTH, FIN, _LOG
    if wealth_module is not None:
        WEALTH = wealth_module
    if finance_module is not None:
        FIN = finance_module
    if log_fn is not None:
        _LOG = log_fn


# Curated correlated-cluster map. More granular than GICS sector on purpose: the
# point is co-movement, not taxonomy. A name in AI_SEMIS or AI_POWER moves with the
# AI capex cycle regardless of its sector label. Maintain by review.
_THEME_MAP: dict[str, str] = {}


def _seed(theme: str, tickers: str):
    for t in tickers.split():
        _THEME_MAP[t.upper()] = theme


_seed("AI_SEMIS", "NVDA AVGO TSM ASML MU AMD LRCX KLAC AMAT ARM MRVL SMCI QCOM TXN ADI ON "
                  "ANET DELL NTAP CIEN COHR")  # incl. AI-datacenter networking/hardware
_seed("AI_POWER_INFRA", "VRT ETN PWR GEV CEG VST NRG TLN")          # AI datacenter power/cooling
_seed("AI_SOFTWARE_HYPERSCALER", "MSFT GOOGL GOOG META AMZN ORCL PLTR NOW CRM SNOW DDOG CRWD PANW NET MDB")
_seed("CRYPTO", "BTC ETH IBIT FBTC COIN MSTR HOOD")
_seed("PAYMENTS", "V MA AXP PYPL FI GPN")
_seed("HEALTHCARE", "LLY UNH ISRG VRTX REGN TMO NVO ABBV MRK AMGN MDT SYK ZTS DHR")
_seed("ECOMMERCE_INTL", "MELI SE BABA PDD CPNG NU")
_seed("CONSUMER", "COST WMT NKE SBUX MCD HD BKNG CMG ELF DECK CROX")
_seed("INDUSTRIAL", "CPRT ODFL WST POOL TREX CAT DE ETN GE HON")
_seed("FINANCIAL", "BX KKR BRK.B JPM GS MS SCHW")
_seed("ENERGY", "XOM CVX OXY COP DVN EOG")

# The AI super-cluster: every theme that rides the same AI capex/adoption wave.
# Reported as one number so "how much of my net worth is the AI bet" is answerable.
_AI_COMPLEX_THEMES = {"AI_SEMIS", "AI_POWER_INFRA", "AI_SOFTWARE_HYPERSCALER"}


def _theme_for(ticker: str) -> str:
    t = (ticker or "").upper().strip()
    if t in _THEME_MAP:
        return _THEME_MAP[t]
    # Fall back to GICS sector (live) so unmapped names still bucket somewhere.
    if FIN is not None:
        try:
            sec = FIN.finviz_sector(t)
            if sec:
                return "SECTOR:" + sec.upper().replace(" ", "_")
        except Exception:
            pass
    return "UNCLASSIFIED"


# Last-known-good x-ray (2026-07-01): a transient household/feed hiccup used to
# null the whole concentration readout (portfolio_plan's effective-bets went
# dark mid-turn). Concentration moves slowly — serving the last good x-ray,
# LOUDLY age-stamped, beats a silent null. Hard 24h ceiling: older than that
# is genuinely dark, not degraded.
_LKG_XRAY: dict | None = None
_LKG_XRAY_TS: float = 0.0
_LKG_MAX_AGE_SEC = 24 * 3600


def concentration_xray() -> dict:
    """X-ray the household into correlated theme clusters. Returns the real
    exposure picture: weight by theme, AI-complex super-cluster, HHI, effective
    number of independent bets, the top name, and a plain verdict.
    On a live failure, serves the last-known-good x-ray age-stamped and
    flagged cached=True (never silently, never past 24h)."""
    global _LKG_XRAY, _LKG_XRAY_TS
    res = _concentration_xray_live()
    if isinstance(res, dict) and res.get("ok"):
        _LKG_XRAY = dict(res)
        _LKG_XRAY_TS = _time.time()
        return res
    # LKG is for FEED failures only. A cleanly-empty book or an unconfigured
    # module is a real state — masking it with yesterday's x-ray would be the
    # 'crew cleared' lie in portfolio form.
    err = str((res or {}).get("error") or "") if isinstance(res, dict) else ""
    if ("no invested positions" in err
            or "no positions with positive value" in err
            or "not configured" in err):
        return res
    age = _time.time() - _LKG_XRAY_TS
    if _LKG_XRAY is not None and age <= _LKG_MAX_AGE_SEC:
        out = dict(_LKG_XRAY)
        out["cached"] = True
        out["cached_age_min"] = round(age / 60.0, 1)
        out["live_error"] = (res or {}).get("error") if isinstance(res, dict) else "xray failed"
        out["note"] = (f"LAST-KNOWN-GOOD x-ray ({out['cached_age_min']} min old) — the live "
                       f"read failed this turn ({out['live_error']}). Concentration moves "
                       f"slowly; treat as approximate, refresh before acting on the margin.")
        return out
    return res


def _concentration_xray_live() -> dict:
    """The live x-ray computation (see concentration_xray wrapper)."""
    if WEALTH is None:
        return {"ok": False, "error": "wealth module not configured"}
    try:
        hh = WEALTH.get_household()
    except Exception as e:
        return {"ok": False, "error": f"household fetch failed: {e}"}
    if not hh.get("ok"):
        return {"ok": False, "error": hh.get("error", "household unavailable")}

    positions = hh.get("positions") or []
    invested = float(hh.get("household_invested_value") or 0)
    if invested <= 0 or not positions:
        return {"ok": False, "error": "no invested positions to x-ray"}

    val_by_tk: dict[str, float] = {}
    theme_val: dict[str, float] = {}
    theme_names: dict[str, list] = {}
    for p in positions:
        tk = p.get("ticker")
        val = float(p.get("value") or 0)
        if not tk or val <= 0:
            continue
        val_by_tk[tk] = val_by_tk.get(tk, 0.0) + val
        theme = _theme_for(tk)
        theme_val[theme] = theme_val.get(theme, 0.0) + val
        theme_names.setdefault(theme, []).append(tk)

    # Normalize against the ACTUALLY-BUCKETED total, not the externally-supplied
    # household figure. They match in the happy path, but one glitched position
    # (None/negative value carried into `invested`, or a stale carried_value)
    # otherwise desyncs them and produces impossible math (HHI>1, eff_bets<1).
    denom = sum(val_by_tk.values())
    if denom <= 0:
        return {"ok": False, "error": "no positions with positive value to x-ray"}
    invested = denom

    by_theme = []
    for theme, val in sorted(theme_val.items(), key=lambda kv: -kv[1]):
        by_theme.append({
            "theme": theme,
            "weight_pct": round(val / invested * 100, 1),
            "value": round(val, 2),
            "tickers": sorted(set(theme_names[theme]), key=lambda t: -val_by_tk.get(t, 0)),
        })

    # AI super-cluster.
    ai_val = sum(v for th, v in theme_val.items() if th in _AI_COMPLEX_THEMES)
    ai_pct = round(ai_val / invested * 100, 1)

    # HHI on theme weights (0-1) -> effective number of independent bets = 1/HHI.
    # Clamp to >=1.0: you can never hold fewer than one effective bet.
    weights = [v / invested for v in theme_val.values()]
    hhi = sum(w * w for w in weights)
    effective_bets = round(max(1.0, 1.0 / hhi), 1) if hhi > 0 else 1.0

    top_tk, top_val = max(val_by_tk.items(), key=lambda kv: kv[1])
    top_name = {"ticker": top_tk,
                "weight_pct": round(top_val / invested * 100, 1)}
    top_theme = by_theme[0] if by_theme else None

    flags = []
    if ai_pct >= 50:
        ai_tk = sorted(
            [t for th in _AI_COMPLEX_THEMES for t in theme_names.get(th, [])])
        flags.append(f"AI complex = {ai_pct}% of invested net worth across "
                     f"{len(ai_tk)} names ({', '.join(ai_tk)}) — that's effectively "
                     f"ONE macro bet on the AI capex cycle.")
    if top_theme and top_theme["weight_pct"] >= 40 and top_theme["theme"] not in _AI_COMPLEX_THEMES:
        flags.append(f"{top_theme['theme']} = {top_theme['weight_pct']}% in "
                     f"{len(top_theme['tickers'])} correlated names — one cluster.")
    if top_name["weight_pct"] >= 35:
        flags.append(f"{top_name['ticker']} alone is {top_name['weight_pct']}% — "
                     f"single-name concentration.")

    if effective_bets <= 2.5:
        verdict = (f"Highly concentrated: ~{effective_bets} effective bets. This is a "
                   f"pig's book — fine IF every cluster is high-conviction and you can "
                   f"hold the drawdown. Know the single point of failure.")
    elif effective_bets <= 4:
        verdict = f"Concentrated: ~{effective_bets} effective bets. Deliberate; watch the top cluster."
    else:
        verdict = f"Diversified: ~{effective_bets} effective bets across themes."

    return {
        "ok": True,
        "household_invested_value": round(invested, 2),
        "position_count": len(val_by_tk),
        "by_theme": by_theme,
        "ai_complex_pct": ai_pct,
        "hhi_theme": round(hhi, 3),
        "effective_bets": effective_bets,
        "top_name": top_name,
        "top_theme": {"theme": top_theme["theme"], "weight_pct": top_theme["weight_pct"]} if top_theme else None,
        "flags": flags,
        "verdict": verdict,
        "as_of": hh.get("prices_as_of"),
        "note": "Read-only correlation X-ray across all 3 accounts. Information for "
                "eyes-open concentration; the call is yours.",
    }


CONCENTRATION_TOOL_IMPLS: dict[str, Callable] = {
    "concentration_xray": concentration_xray,
}

CONCENTRATION_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "concentration_xray",
        "description": ("X-ray the household (all 3 accounts) into CORRELATED theme "
                         "clusters — reveals hidden concentration (e.g. NVDA+AVGO+TSM+"
                         "ASML+MU+VRT = one AI-capex bet), the AI-complex super-cluster "
                         "%, HHI, the effective number of independent bets, and the top "
                         "single-name weight. Use for any risk/concentration question or "
                         "before sizing up a name in an already-correlated cluster."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]
