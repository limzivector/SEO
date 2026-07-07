"""
iron_mind_regime.py — MACRO/CREDIT REGIME GATE ("Bunker Mode")

The blind spot that kills bottom-up funds: the Add-On-Quality engine buys 15%
drawdowns mechanically — brilliant in a healthy rotation, suicidal in a systemic
credit-spread blowout (2008, Mar-2020, 2022) where every dip is a falling knife and
cash is king. The playbook already says "macro is a RISK THROTTLE" — this WIRES that
doctrine into the deploy engines.

It reads the regime from the data that actually front-runs equity crashes:
  • HY credit spreads (level AND rate-of-change — a BLOWOUT is the velocity, not just
    the level) — the king systemic-stress signal
  • VIX (equity fear), the yield curve (cycle), IG spreads (quality-credit stress)
  • the risk-free rate (3-mo T-bill) — the CASH HURDLE: at 5.5% risk-free, the bar to
    take equity risk is higher than at 0%

…and turns it into a deploy posture that throttles the add engine:
  RISK_ON   → aggressive  (full pig dip-buying)
  NEUTRAL   → normal
  RISK_OFF  → selective   (raise the drawdown + grade bar; spreads are widening)
  CRISIS    → BUNKER      (suppress blind adds; cash is king; systemic, not a sale)

Read-only/advisory — it gates a SIGNAL and scales aggression. It touches no trade
authority and never places an order.

Public API
==========
  configure(fred_module, finance_module, log_fn)
  regime_gate() -> dict          # the read + the deploy posture
  macro_regime() -> dict         # tool surface (regime_gate + summary)
  REGIME_TOOL_IMPLS / REGIME_TOOL_SCHEMAS
"""

from __future__ import annotations

from typing import Callable

FRED = None
FIN = None
_LOG: Callable = lambda *_a, **_kw: None

# ── Thresholds (HY OAS in %; calm ~3-4, stress 5-6, crisis 8+; 2020≈11, 2008≈20) ──
HY_CRISIS = 7.0
HY_RISKOFF = 4.75
HY_RISKON = 3.25
HY_BLOWOUT_20D = 1.5      # +1.5pp in ~20 sessions = a credit blowout in progress
HY_WIDENING_20D = 0.75    # +0.75pp = spreads meaningfully widening
VIX_CRISIS = 38.0
VIX_RISKOFF = 27.0
VIX_RISKON = 20.0     # conventional "low vol" line
_BLOWOUT_LOOKBACK = 20    # ~1 trading month of daily obs


def configure(*, fred_module=None, finance_module=None, log_fn=None):
    global FRED, FIN, _LOG
    if fred_module is not None:
        FRED = fred_module
    if finance_module is not None:
        FIN = finance_module
    if log_fn is not None:
        _LOG = log_fn


def _series_latest_and_change(series_id: str, lookback: int = _BLOWOUT_LOOKBACK):
    """Return (latest_value, change_over_lookback) for a FRED series, or (None,None)."""
    if FRED is None:
        return None, None
    try:
        r = FRED.fred_series(series_id, count=max(lookback + 5, 30))
        obs = [o for o in (r.get("observations") or [])
               if isinstance(o.get("value"), (int, float))]
        if not obs:
            return None, None
        latest = float(obs[0]["value"])          # observations are newest-first
        change = None
        if len(obs) > lookback:
            change = round(latest - float(obs[lookback]["value"]), 2)
        return latest, change
    except Exception as e:
        _LOG(f"[REGIME] series {series_id} failed: {e}")
        return None, None


def regime_gate() -> dict:
    """Classify the macro/credit regime and emit the deploy posture the add engine,
    sizer and board consult. Best-effort: degrades to NEUTRAL if data is unavailable
    (fail-safe — never silently flips to 'aggressive' on missing data)."""
    hy_oas, hy_chg = _series_latest_and_change("BAMLH0A0HYM2")
    ig_oas, _ = _series_latest_and_change("BAMLC0A0CM")
    vix, _ = _series_latest_and_change("VIXCLS")
    curve, _ = _series_latest_and_change("T10Y2Y")
    rfr, _ = _series_latest_and_change("DGS3MO")

    reasons: list[str] = []
    data_ok = hy_oas is not None or vix is not None

    # ── Classify (credit is king; VIX + blowout velocity escalate) ──
    regime = "NEUTRAL"
    if hy_oas is not None and hy_oas >= HY_CRISIS:
        regime = "CRISIS"; reasons.append(f"HY OAS {hy_oas:.2f}% (crisis-wide)")
    elif hy_chg is not None and hy_chg >= HY_BLOWOUT_20D:
        regime = "CRISIS"; reasons.append(f"HY OAS +{hy_chg:.2f}pp/~1mo (credit BLOWOUT in progress)")
    elif vix is not None and vix >= VIX_CRISIS:
        regime = "CRISIS"; reasons.append(f"VIX {vix:.0f} (panic)")
    elif hy_oas is not None and hy_oas >= HY_RISKOFF:
        regime = "RISK_OFF"; reasons.append(f"HY OAS {hy_oas:.2f}% (stressed)")
    elif hy_chg is not None and hy_chg >= HY_WIDENING_20D:
        regime = "RISK_OFF"; reasons.append(f"HY OAS +{hy_chg:.2f}pp/~1mo (spreads widening)")
    elif vix is not None and vix >= VIX_RISKOFF:
        regime = "RISK_OFF"; reasons.append(f"VIX {vix:.0f} (elevated fear)")
    elif (hy_oas is not None and hy_oas < HY_RISKON and vix is not None and vix < VIX_RISKON
          and (hy_chg is None or hy_chg < 0.3)):
        regime = "RISK_ON"; reasons.append(f"HY OAS {hy_oas:.2f}% tight, VIX {vix:.0f} calm")
    else:
        reasons.append("mixed / mid-regime")
    if not data_ok:
        regime = "NEUTRAL"; reasons = ["macro data DARK — throttling to selective (a risk throttle "
                                       "that opens fully when its sensor dies is fail-open, not fail-safe)"]

    # ── Deploy posture: how the add engine should behave ──
    if regime == "CRISIS":
        posture, add_mult = "bunker", 0.0
        dd_floor, min_grade = 25.0, 80.0
        note = ("BUNKER — systemic credit stress. Dips are likely falling knives, not a "
                "sale. Cash is king; suppress blind adds. Only a generational-quality name "
                "at a generational discount clears the bar. This is NOT a rotation.")
    elif regime == "RISK_OFF":
        posture, add_mult = "selective", 0.5
        dd_floor, min_grade = 15.0, 72.0
        note = ("SELECTIVE — credit/vol stress building. Raise the bar: deeper drawdowns + "
                "higher grade only; size half. A dip here may keep going.")
    elif regime == "RISK_ON":
        posture, add_mult = "aggressive", 1.0
        dd_floor, min_grade = 8.0, 65.0
        note = "RISK-ON — credit calm. Healthy-rotation dips on quality are the pig's add."
    elif not data_ok:
        # 2026-07-04 (Alex-approved): sensor-dark = HALF throttle, never full deployment.
        posture, add_mult = "selective", 0.5
        dd_floor, min_grade = 15.0, 72.0
        note = ("DATA-DARK — FRED/VIX unreadable; deploying at HALF size with a raised bar "
                "until the macro sensors are back. Blind full-throttle is how you buy a crisis.")
    else:
        posture, add_mult = "normal", 1.0
        dd_floor, min_grade = 8.0, 65.0
        note = "NEUTRAL — deploy on quality dips at the normal bar; watch credit for a turn."

    return {
        "ok": True,
        "regime": regime,
        "deploy_posture": posture,
        "add_multiplier": add_mult,
        "add_drawdown_floor_pct": dd_floor,   # min drawdown to ADD in this regime
        "add_min_composite": min_grade,       # min grade to ADD in this regime
        "credit": {"hy_oas_pct": hy_oas, "hy_oas_chg_1mo_pp": hy_chg, "ig_oas_pct": ig_oas},
        "vix": vix,
        "yield_curve_10y2y_pp": curve,
        "risk_free_rate_pct": rfr,            # the CASH HURDLE
        "reasons": reasons,
        "note": note,
    }


def macro_regime() -> dict:
    """Tool surface — the regime read + a one-line human summary."""
    g = regime_gate()
    hy = g["credit"].get("hy_oas_pct")
    chg = g["credit"].get("hy_oas_chg_1mo_pp")
    rfr = g.get("risk_free_rate_pct")
    g["summary"] = (
        f"Regime: {g['regime']} ({g['deploy_posture']}). "
        f"HY credit {hy:.2f}%" if hy is not None else f"Regime: {g['regime']} ({g['deploy_posture']})."
    )
    if hy is not None:
        if chg is not None:
            g["summary"] += f" ({chg:+.2f}pp/1mo)"
        if g.get("vix") is not None:
            g["summary"] += f", VIX {g['vix']:.0f}"
        if rfr is not None:
            g["summary"] += f", cash {rfr:.1f}% risk-free"
        g["summary"] += f". {g['note']}"
    return g


REGIME_TOOL_IMPLS: dict[str, Callable] = {
    "macro_regime": macro_regime,
}

REGIME_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "macro_regime",
        "description": ("The macro/credit REGIME GATE — reads HY credit spreads (level + "
                         "blowout velocity), VIX, the yield curve and the risk-free rate, and "
                         "returns the regime (RISK_ON/NEUTRAL/RISK_OFF/CRISIS) + the deploy "
                         "posture (aggressive/normal/selective/bunker). Use before deploying "
                         "capital or buying a dip: in RISK_OFF/CRISIS a dip may be a falling "
                         "knife, not a sale. Also gives the cash hurdle (risk-free rate)."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]
