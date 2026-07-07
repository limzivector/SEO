"""
iron_mind_thesis.py — Phase 2A.29.3 Stage 7.

Thesis tracker + IPS (Investment Policy Statement) enforcement for the
$400k personal compounder portfolio. The piece that turns Iron Mind from
"compounder analyst" into "compounder discipline enforcer."

Core idea
=========
After Alex deploys $400k across 7-10 quality compounders, the dominant
risk is NOT picking — it's behavior. 90% of investors who say "I can hold
this 20 years" sell in the first -40% drawdown. The IPS is the
pre-commitment device that survives the bear market.

Iron Mind enforces the IPS by gating every sell decision through
`ips_check_sell(ticker, reason)`. Drawdown-driven panic sells get
rejected unless `/clear_ips_lock <ticker>` is fired first. Other
permitted sell reasons:
  • thesis_break       — a kill trigger fired (operator change, moat
                          collapse, capital allocation failure)
  • business_reinvestment — documented business reinvestment with
                              IRR > 15% needs the capital
  • age_53             — the stated horizon end (33 → 53 = 20 years)
  • rebalance          — annual equal-weight rebalance

State
=====
data/holdings/{ticker}.json   — per-holding state file
data/ips.json                 — the active IPS document
data/thesis_audit.jsonl       — append-only log of every check

Public surface
==============
  configure(log_fn=None) -> None
  register_holding(ticker, shares, cost_basis, entry_thesis, kill_triggers)
  list_holdings() -> list[dict]
  thesis_status(ticker=None) -> dict
  thesis_review(ticker) -> dict
  ips_check_sell(ticker, reason, drawdown_pct=None) -> dict
  clear_ips_lock(ticker, reason) -> dict
  set_ips(ips_doc) -> dict
  get_ips() -> dict
  thesis_weekly_review() -> dict   # scheduler entry point
  THESIS_TOOL_IMPLS / THESIS_TOOL_SCHEMAS / SCHEDULER_TASKS

All public functions return either the expected payload or
{"ok": false, "error": str}. They never raise.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
HOLDINGS_DIR = DATA_DIR / "holdings"
HOLDINGS_DIR.mkdir(parents=True, exist_ok=True)
IPS_PATH = DATA_DIR / "ips.json"
AUDIT_PATH = DATA_DIR / "thesis_audit.jsonl"

try:
    import iron_mind_compounder as COMPOUNDER
except ImportError:
    COMPOUNDER = None

_LOG: Callable[[str], None] = print
_TG_SEND: Callable[..., None] | None = None


def configure(log_fn: Callable[[str], None] | None = None,
               tg_send_fn: Callable[..., None] | None = None) -> None:
    global _LOG, _TG_SEND
    if log_fn is not None:
        _LOG = log_fn
    if tg_send_fn is not None:
        _TG_SEND = tg_send_fn


def _log(msg: str) -> None:
    try:
        _LOG(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


def _now_iso() -> str:
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def _audit(event: str, payload: dict) -> None:
    """Append-only audit log. Failure tolerated."""
    try:
        rec = {"ts": _now_iso(), "event": event, **payload}
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        _log(f"[THESIS] audit write failed: {e}")


# ════════════════════════════════════════════════════════════════
# IPS — the Investment Policy Statement
# ════════════════════════════════════════════════════════════════
#
# Default IPS is a strict-discipline template. Operator can overwrite
# via set_ips() but the defaults match the 20-year compounder thesis.

DEFAULT_IPS: dict = {
    "horizon_years": 20,
    "operator_age_at_inception": 33,
    "horizon_end_age": 53,
    # 2026-06-09 -- aligned with the code-enforced reality (iron_mind_trader.py
    # PER_NAME_CAP = 0.60, commit a0b434e "max conviction in the best"). The old
    # 20% here contradicted the 60% the trader enforces, and an LLM reading the
    # IPS would hedge sizing down to 20. ONE number everywhere: 60.
    "max_single_position_pct": 60.0,
    "target_position_pct": None,        # no equal-weight target -- conviction-weighted (Law 3)
    # Never-sell default for a taxable compounder book (Law 12): scheduled
    # rebalancing trims winners and realizes tax. Drift is surfaced, not traded.
    "rebalance_frequency": "never",
    "permitted_sell_reasons": [
        "thesis_break",
        "business_reinvestment",
        "age_53",
        "kill_trigger_fired",
    ],
    "prohibited_sell_reasons": [
        "drawdown",
        "panic",
        "market_timing",
        "tax_loss_only",
        "fomo_into_other_name",
    ],
    "drawdown_lock": {
        "enabled": True,
        "min_holding_period_days": 365,
        "description": (
            "Drawdown-only sells are rejected. To sell on drawdown, the "
            "operator must first /clear_ips_lock <ticker> <reason> and "
            "name a documented thesis break, not a price move."
        ),
    },
    "concentration_floor": {
        "min_holdings": 5,
        "max_holdings": 12,
    },
    # Step 30 (2026-05-26): 35% sector cap REMOVED. The cap was
    # institutional risk-management heuristic, not the discipline that
    # great concentrated investors actually used. Buffett ran Apple at
    # 50%, Berkshire top 5 at 70-80%. Munger held BAC+WFC simultaneously
    # in same sector. Greenblatt, Druckenmiller, Miller, Fisher, Sequoia
    # all ran concentrated books without sector caps.
    #
    # The real disciplines that replace the cap (enforced in
    # compounder_audit + renderer + oracle prompt, not as IPS rules):
    #   1. moat-type diversity check (informational, 3+ same moat >25%)
    #   2. catalyst correlation check (informational, single catalyst >60%)
    #   3. thesis ledger requirement for positions >10% (hard gate)
    #   4. conviction-weighted sizing visibility (informational)
    # See data/thesis.json for the per-position written theses.
    # Phase 2A.29.9 — tax assumptions (US federal + CA state defaults).
    # Used by ips_check_sell to flag STCG vs LTCG impact. Operator can
    # override via set_ips() if filing differently.
    "tax_assumptions": {
        "federal_stcg_pct": 37.0,   # ordinary income top bracket
        "federal_ltcg_pct": 20.0,   # long-term capital gains top bracket
        "state_cap_gains_pct": 13.3,  # CA top rate (treats LTCG as ordinary)
        "niit_pct": 3.8,              # net investment income tax (>$200k single / $250k married)
        "ltcg_holding_days": 366,     # >1 year for long-term treatment
        "description": (
            "Tax drag estimates per sell. STCG = 37% + 13.3% CA + "
            "3.8% NIIT = 54.1% effective. LTCG = 20% + 13.3% CA + "
            "3.8% NIIT = 37.1% effective. Holding > 366 days qualifies "
            "for LTCG. Difference compounds materially over 20y."
        ),
    },
    "version": "1.3-default",  # display layer prepends 'v'
    "last_modified": _now_iso(),
}


def get_ips() -> dict:
    """Return the active IPS doc. If none exists, return DEFAULT_IPS
    (without persisting — first set_ips() writes the file)."""
    if not IPS_PATH.exists():
        return dict(DEFAULT_IPS)
    try:
        return json.loads(IPS_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        _log(f"[IPS] read failed: {e} — falling back to default")
        return dict(DEFAULT_IPS)


def set_ips(ips_doc: dict) -> dict:
    """Overwrite the IPS doc with `ips_doc`. Merges with defaults so
    missing fields don't drop. Returns the resulting IPS or {ok: False}."""
    if not isinstance(ips_doc, dict):
        return {"ok": False, "error": "ips_doc must be a dict"}
    merged = dict(DEFAULT_IPS)
    merged.update(ips_doc)
    merged["last_modified"] = _now_iso()
    try:
        IPS_PATH.write_text(json.dumps(merged, indent=2, ensure_ascii=False),
                              encoding="utf-8")
    except Exception as e:
        return {"ok": False, "error": f"IPS write failed: {e}"}
    _audit("ips_set", {"version": merged.get("version", "?")})
    _log(f"[IPS] updated — version {merged.get('version', '?')}")
    return {"ok": True, "ips": merged}


# ════════════════════════════════════════════════════════════════
# Per-holding state
# ════════════════════════════════════════════════════════════════

def _holding_path(ticker: str) -> Path:
    return HOLDINGS_DIR / f"{ticker.upper()}.json"


def _load_holding(ticker: str) -> dict | None:
    p = _holding_path(ticker)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        _log(f"[THESIS] holding read failed for {ticker}: {e}")
        return None


def _save_holding(ticker: str, payload: dict) -> bool:
    try:
        _holding_path(ticker).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8")
        return True
    except Exception as e:
        _log(f"[THESIS] holding write failed for {ticker}: {e}")
        return False


def register_holding(ticker: str, shares: float = 0,
                      cost_basis: float = 0, *,
                      weight_pct: float = 0,
                      entry_thesis: str = "",
                      kill_triggers: list[str] | None = None,
                      trigger_metrics: list[dict] | None = None,
                      entry_date: str | None = None,
                      ips_version: str | None = None) -> dict:
    """Register a new holding or update an existing one.

    Phase 2A.29.11 — accepts EITHER (shares, cost_basis) OR weight_pct.
    Weight-only registration is for cases where the operator knows the
    portfolio % but doesn't have exact share count / cost basis handy
    (e.g. checking Robinhood quickly and reading off the weight). Bare
    /audit will use weight_pct directly when present; falls back to
    shares × cost_basis when not.

    Args:
      ticker:        e.g. "MSFT"
      shares:        position size (optional if weight_pct given)
      cost_basis:    average cost per share (optional if weight_pct given)
      weight_pct:    portfolio weight % (optional if shares+cost_basis given)
      entry_thesis:  free-text reason for owning
      kill_triggers: list of named conditions that invalidate thesis
      entry_date:    ISO date; defaults to today
      ips_version:   IPS version this entry conformed to
    """
    if not ticker:
        return {"ok": False, "error": "ticker required"}
    # Require EITHER weight_pct OR (shares AND cost_basis).
    has_shares_basis = (shares > 0 and cost_basis > 0)
    has_weight = (weight_pct > 0)
    if not (has_shares_basis or has_weight):
        return {"ok": False,
                "error": "supply either weight_pct OR (shares + cost_basis)"}
    ticker = ticker.upper().strip()
    existing = _load_holding(ticker)
    ips = get_ips()
    payload = existing or {
        "ticker": ticker,
        "history": [],
    }
    payload.update({
        "shares": shares,
        "cost_basis": cost_basis,
        "weight_pct": weight_pct,  # Phase 2A.29.11 — weight-only registration
        "entry_date": entry_date or _now_iso(),
        "entry_thesis": entry_thesis,
        "kill_triggers": kill_triggers or [],
        # Phase 2A.64 (2026-06-18) — STRUCTURED, machine-checkable kill-triggers.
        # Each: {"metric": str, "op": "<"|"<="|">"|">=", "value": float, "note": str}.
        # Evaluated live every thesis_review/daily_check; a fired trigger is a HARD
        # break (vs the soft IPS-floor flags). Preserve existing on update if omitted.
        "trigger_metrics": (trigger_metrics
                            if trigger_metrics is not None
                            else (existing or {}).get("trigger_metrics", [])),
        "ips_version": ips_version or ips.get("version", "v1.0-default"),
        "last_modified": _now_iso(),
        "thesis_state": "active",
    })
    payload.setdefault("history", []).append({
        "ts": _now_iso(),
        "event": "register",
        "shares": shares,
        "cost_basis": cost_basis,
        "weight_pct": weight_pct,
    })
    if not _save_holding(ticker, payload):
        return {"ok": False, "error": "save failed"}
    _audit("holding_registered", {"ticker": ticker, "shares": shares,
                                    "cost_basis": cost_basis})
    return {"ok": True, "holding": payload}


def list_holdings(include_removed: bool = False) -> list[dict]:
    """Return all registered holdings as a list.

    Phase 2A.29.11b — filters out holdings marked thesis_state='removed'
    so a soft-deleted holding doesn't leak into /audit. Pass
    include_removed=True to see the full history."""
    out: list[dict] = []
    for p in sorted(HOLDINGS_DIR.glob("*.json")):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if not payload.get("ticker"):
            continue
        if not include_removed:
            if payload.get("thesis_state") == "removed":
                continue
            if payload.get("removed_at"):
                continue
        out.append(payload)
    return out


# ════════════════════════════════════════════════════════════════
# IPS sell-gate
# ════════════════════════════════════════════════════════════════
#
# ips_check_sell(ticker, reason) — the gatekeeper.
#
#   Returns {permitted: bool, reason: str, evidence: str}.
#   Iron Mind's trade-execution layer MUST call this before placing
#   any sell order on a registered holding. If permitted=False, the
#   operator must /clear_ips_lock first.

_IPS_REASON_ALIASES = {
    "ar_collection": "business_reinvestment",
    "business_capex": "business_reinvestment",
    "reinvestment": "business_reinvestment",
    "rebalancing": "rebalance",
    "annual_rebalance": "rebalance",
    "thesis_invalidated": "thesis_break",
    "moat_collapse": "thesis_break",
    "operator_replaced": "thesis_break",
    "kill_trigger": "kill_trigger_fired",
    "retirement": "age_53",
    "horizon_end": "age_53",
    # PROHIBITED-class variants (2026-06-11 stress round 4): the panic-gate
    # compares the NORMALIZED reason against the prohibited list, and these
    # separator/synonym variants normalized to strings NOT on the list --
    # "Draw-Down" -> "draw_down" walked straight past the gate. Free prose
    # citing a broken thesis is untouched (exact-token match only).
    "draw_down": "drawdown",
    "panic_sell": "panic",
    "panic_selling": "panic",
    "panic_exit": "panic",
    "capitulation": "panic",
    # LAW 20 (time arbitrage, 2026-06-27): volatility is the TOLL a forced seller
    # pays and a permanent-capital owner COLLECTS -- never a sell reason. These
    # one-word/synonym variants normalize onto the prohibited panic/drawdown/timing
    # tokens so the gate catches a bare volatility sell. EXACT-TOKEN match only --
    # prose citing a real thesis break (even if it mentions a "correction") is
    # untouched, so a legitimate exit is never blocked.
    "volatility": "market_timing",
    "vol": "market_timing",
    "correction": "market_timing",
    "pullback": "market_timing",
    "downturn": "market_timing",
    "bear_market": "market_timing",
    "selloff": "panic",
    "sell_off": "panic",
    "crash": "panic",
    "market_crash": "panic",
    "fear": "panic",
    "scared": "panic",
    "nervous": "panic",
    "red_day": "panic",
    "its_down": "drawdown",
    "it_dropped": "drawdown",
    "price_dropped": "drawdown",
    "stock_dropped": "drawdown",
    "down_a_lot": "drawdown",
    "fomo": "fomo_into_other_name",
    "stop_loss": "drawdown",   # a price-only stop IS a drawdown sell (Law 5)
    "market_timing_exit": "market_timing",
}


def _normalize_sell_reason(reason: str) -> str:
    """Lowercase, strip, and alias-resolve. Returns canonical permitted
    reason or the lowercased input if no alias matches."""
    r = (reason or "").strip().lower().replace(" ", "_").replace("-", "_")
    return _IPS_REASON_ALIASES.get(r, r)


def _compute_tax_drag(holding: dict | None, ips: dict,
                       gain_estimate_dollars: float | None = None) -> dict:
    """Phase 2A.29.9 — estimate STCG vs LTCG tax drag for a sell.

    Args:
      holding:   the registered holding dict (entry_date used for
                   holding-period computation). None if untracked.
      ips:       current IPS doc with tax_assumptions.
      gain_estimate_dollars: optional; if not provided returns drag
                                rates only.

    Returns {holding_period_days, tax_treatment ("STCG"|"LTCG"|"UNKNOWN"),
             effective_drag_pct, estimated_drag_dollars (if gain provided),
             evidence}.
    """
    tax = ips.get("tax_assumptions") or {}
    fed_stcg = tax.get("federal_stcg_pct", 37.0)
    fed_ltcg = tax.get("federal_ltcg_pct", 20.0)
    state = tax.get("state_cap_gains_pct", 13.3)
    niit = tax.get("niit_pct", 3.8)
    ltcg_days = tax.get("ltcg_holding_days", 366)

    stcg_total = fed_stcg + state + niit
    ltcg_total = fed_ltcg + state + niit

    holding_days: int | None = None
    treatment = "UNKNOWN"
    if holding and holding.get("entry_date"):
        try:
            entry = datetime.fromisoformat(holding["entry_date"])
            holding_days = max(0, (datetime.now(PACIFIC) - entry).days)
            treatment = "LTCG" if holding_days >= ltcg_days else "STCG"
        except Exception:
            pass

    drag_pct = (ltcg_total if treatment == "LTCG"
                 else stcg_total if treatment == "STCG"
                 else None)
    drag_dollars: float | None = None
    if drag_pct is not None and gain_estimate_dollars is not None:
        drag_dollars = gain_estimate_dollars * (drag_pct / 100.0)

    evidence_parts = []
    if holding_days is not None:
        evidence_parts.append(f"held {holding_days}d")
        if treatment == "STCG":
            diff = stcg_total - ltcg_total
            days_to_ltcg = ltcg_days - holding_days
            if days_to_ltcg > 0:
                evidence_parts.append(
                    f"hold {days_to_ltcg} more days for LTCG "
                    f"({diff:.1f}pp tax savings)")
        elif treatment == "LTCG":
            evidence_parts.append("LTCG qualified")
    else:
        evidence_parts.append("entry date unknown — tax treatment "
                                "UNKNOWN")
    if drag_pct is not None:
        evidence_parts.append(f"effective drag {drag_pct:.1f}%")
    return {
        "holding_period_days": holding_days,
        "tax_treatment": treatment,
        "effective_drag_pct": drag_pct,
        "estimated_drag_dollars": drag_dollars,
        "stcg_total_pct": round(stcg_total, 1),
        "ltcg_total_pct": round(ltcg_total, 1),
        "evidence": "; ".join(evidence_parts),
    }


def ips_check_sell(ticker: str, reason: str,
                    drawdown_pct: float | None = None,
                    gain_estimate_dollars: float | None = None) -> dict:
    """Gate a sell decision through the IPS.

    Returns:
      {
        "permitted": bool,
        "reason_normalized": str,
        "evidence": str,
        "lock_clear_required": bool,
        "ticker": str,
        "tax_drag": {...},   # Phase 2A.29.9 — STCG/LTCG drag estimate
      }

    Drawdown-only sells (reason matches prohibited list) are rejected
    UNLESS a prior `/clear_ips_lock` was fired on this ticker.
    """
    if not ticker:
        return {"permitted": False, "reason_normalized": "",
                 "evidence": "empty ticker",
                 "lock_clear_required": False, "ticker": ""}
    ticker = ticker.upper().strip()
    norm = _normalize_sell_reason(reason)
    ips = get_ips()
    permitted = ips.get("permitted_sell_reasons", [])
    prohibited = ips.get("prohibited_sell_reasons", [])

    # Check for an active /clear_ips_lock entry.
    holding = _load_holding(ticker)
    lock_cleared = False
    if holding:
        last_clear = holding.get("ips_lock_cleared_at")
        last_clear_reason = holding.get("ips_lock_cleared_reason", "")
        # Clear is only valid for 24h — operator must reclear if not
        # acted on same-day. Prevents stale "I cleared the lock last
        # week" justifying a today drawdown sell.
        if last_clear:
            try:
                ts = datetime.fromisoformat(last_clear)
                age = (datetime.now(PACIFIC) - ts).total_seconds()
                if age < 24 * 3600:
                    lock_cleared = True
            except Exception:
                pass

    if norm in permitted:
        verdict = {
            "permitted": True,
            "reason_normalized": norm,
            "evidence": f"reason {norm!r} is in IPS permitted list",
            "lock_clear_required": False,
            "ticker": ticker,
        }
    elif norm in prohibited:
        if lock_cleared:
            verdict = {
                "permitted": True,
                "reason_normalized": norm,
                "evidence": (f"reason {norm!r} is prohibited BUT operator "
                              f"cleared IPS lock at "
                              f"{holding.get('ips_lock_cleared_at')} "
                              f"({holding.get('ips_lock_cleared_reason','')!r})"),
                "lock_clear_required": False,
                "ticker": ticker,
            }
        else:
            verdict = {
                "permitted": False,
                "reason_normalized": norm,
                "evidence": (f"reason {norm!r} is in IPS prohibited list. "
                              f"To sell on this reason, fire "
                              f"/clear_ips_lock {ticker} <documented "
                              f"thesis-break reason> first."),
                "lock_clear_required": True,
                "ticker": ticker,
            }
    else:
        # Unknown reason — default to require explicit lock clear.
        verdict = {
            "permitted": False,
            "reason_normalized": norm,
            "evidence": (f"reason {norm!r} is not in IPS permitted OR "
                          f"prohibited list. Treating as ambiguous. Use "
                          f"/clear_ips_lock {ticker} <canonical reason> "
                          f"or pick from {permitted}."),
            "lock_clear_required": True,
            "ticker": ticker,
        }

    if drawdown_pct is not None:
        verdict["drawdown_pct_observed"] = drawdown_pct
        if drawdown_pct <= -30 and not verdict["permitted"]:
            verdict["evidence"] += (
                f" (Operator at {drawdown_pct:.0f}% drawdown — this is "
                f"PRECISELY the situation the IPS exists to prevent.)")

    # Phase 2A.29.9 — attach tax drag estimate to every sell-gate check.
    try:
        verdict["tax_drag"] = _compute_tax_drag(
            holding, ips, gain_estimate_dollars)
    except Exception as e:
        verdict["tax_drag"] = {"error": f"{type(e).__name__}: {e}"}

    _audit("ips_check_sell", {
        "ticker": ticker, "reason": reason, "normalized": norm,
        "permitted": verdict["permitted"],
        "drawdown_pct": drawdown_pct,
        "tax_treatment": verdict.get("tax_drag", {}).get("tax_treatment"),
    })
    return verdict


def clear_ips_lock(ticker: str, reason: str) -> dict:
    """Operator-initiated unlock of the IPS sell-gate for `ticker`.

    The unlock is valid for 24 hours. Operator must name the reason in
    writing — it's persisted in the holding state for accountability.
    """
    if not ticker or not reason or len(reason) < 10:
        return {"ok": False,
                 "error": "ticker and reason (>=10 chars) required"}
    ticker = ticker.upper().strip()
    holding = _load_holding(ticker) or {"ticker": ticker, "history": []}
    holding["ips_lock_cleared_at"] = _now_iso()
    holding["ips_lock_cleared_reason"] = reason
    holding.setdefault("history", []).append({
        "ts": _now_iso(),
        "event": "ips_lock_cleared",
        "reason": reason,
    })
    if not _save_holding(ticker, holding):
        return {"ok": False, "error": "save failed"}
    _audit("ips_lock_cleared", {"ticker": ticker, "reason": reason})
    _log(f"[IPS] lock CLEARED for {ticker}: {reason[:120]}")
    return {"ok": True, "ticker": ticker, "expires_in_hours": 24,
            "reason": reason}


# ════════════════════════════════════════════════════════════════
# Thesis review — does the compounder thesis still hold?
# ════════════════════════════════════════════════════════════════

# ════════════════════════════════════════════════════════════════
# Structured kill-trigger evaluation (Phase 2A.64 — the living monitor)
# ════════════════════════════════════════════════════════════════

_TRIGGER_OPS: dict[str, Callable[[float, float], bool]] = {
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
}


def _resolve_metric(score: dict, metric: str):
    """Resolve a trigger metric to a live number from a compounder_score result.

    Supported:
      "composite"            -> the 0-100 composite
      "<subdim>"             -> the RAW value of a sub-score (e.g. "roic" -> 55.1%)
                                — this is what an operator means by "ROIC < 15"
      "<subdim>.score" / "<subdim>_score" -> the 0-100 sub-score
    Sub-dims: roic, valuation, reinvestment, balance_sheet, cash_conversion,
    pricing_power, management, capital_intensity (whatever the engine emits).

    Returns (value, kind) or (None, reason). Unresolvable -> never fires (no
    false break off a missing metric — the MU stale-data failure class).
    """
    m = (metric or "").strip().lower()
    if not m:
        return None, "empty metric"
    if m == "composite":
        v = score.get("composite")
        return (v, "composite") if isinstance(v, (int, float)) else (None, "no composite")
    scores = score.get("scores") or {}
    base, want_score = m, False
    if m.endswith(".score"):
        base, want_score = m[:-6], True
    elif m.endswith("_score"):
        base, want_score = m[:-6], True
    sub = scores.get(base)
    if isinstance(sub, dict):
        if not want_score:
            v = sub.get("value")
            if isinstance(v, (int, float)):
                return v, f"{base}.value"
        v2 = sub.get("score")
        if isinstance(v2, (int, float)):
            return v2, f"{base}.score"
    return None, f"unresolvable metric {metric!r}"


def _eval_triggers(holding: dict, score: dict) -> list[dict]:
    """Evaluate a holding's structured kill-triggers against a live score.
    Returns the list of FIRED triggers (each a dict with desc). Never raises;
    an unresolvable metric or malformed trigger is skipped, never a false fire."""
    fired: list[dict] = []
    for trg in (holding.get("trigger_metrics") or []):
        try:
            if not isinstance(trg, dict):
                continue
            metric = trg.get("metric")
            op = trg.get("op")
            thr = trg.get("value")
            fn = _TRIGGER_OPS.get(op)
            if fn is None or not isinstance(thr, (int, float)):
                continue
            val, kind = _resolve_metric(score, metric)
            if val is None:
                continue  # unresolvable -> do NOT fire (truth over a false alarm)
            if fn(float(val), float(thr)):
                fired.append({
                    "metric": metric, "op": op, "threshold": thr,
                    "value": round(float(val), 2), "resolved_as": kind,
                    "note": trg.get("note", ""),
                    "desc": f"{metric} {op} {thr} (now {round(float(val), 2)})",
                })
        except Exception:
            continue
    return fired


def thesis_review(ticker: str) -> dict:
    """Run a thesis review on a single holding.

    Pulls the current Quality Compounder score and flags:
      • Composite dropped below 50 → CRITICAL flag
      • ROIC score dropped below 50 → moat erosion
      • Revenue growth dropped below 30 → growth engine stalling
      • FCF margin trend turning negative → pricing power slipping

    Returns {ticker, composite_now, composite_at_entry?, flags: [...], state}.
    """
    if not ticker:
        return {"ok": False, "error": "empty ticker"}
    ticker = ticker.upper().strip()
    holding = _load_holding(ticker)
    if not holding:
        return {"ok": False, "error": f"{ticker} not in holdings"}
    if COMPOUNDER is None:
        return {"ok": False, "error": "compounder engine unavailable"}
    try:
        score = COMPOUNDER.compounder_score(ticker)
    except Exception as e:
        return {"ok": False,
                 "error": f"score failed: {type(e).__name__}: {e}"}
    if "_error" in score:
        return {"ok": False, "error": score["_error"]}

    # Fiscal freshness gate — same chokepoint as the compounder audit.
    # compounder_score() stamps `stale` when its newest fiscal year is past
    # the data-age limit. A thesis review that flagged "ROIC degraded" /
    # "composite < 50 → thesis_break_imminent" off stale fundamentals is the
    # exact 2026-06-03 MU failure class in a different surface: the FY2023
    # trough would read as a moat collapse. Refuse to derive thesis-break
    # flags from a stale snapshot; route to a STALE state so the next step is
    # "re-fetch," not "trim/sell." See iron_mind_freshness.
    # 2026-06-11: hybrid_live grades (foreign-filer class, e.g. TSM -- live
    # ROIC/margins/valuation over an old annual) are REVIEWABLE; only the
    # no-live-override stale class (MU dead-feed) suppresses. The TSM review
    # was being suppressed on "527d-old fiscals" while carrying live numbers.
    if score.get("stale") and score.get("grade_basis") != "hybrid_live":
        _asof = score.get("data_as_of") or "unknown"
        _age = score.get("data_age_days")
        _aged = f"{_age}d old" if _age is not None else "fiscal date missing"
        return {
            "ok": True,
            "ticker": ticker,
            "composite_now": score.get("composite"),
            "grade": score.get("grade"),
            "entry_date": holding.get("entry_date"),
            "entry_thesis": holding.get("entry_thesis", "")[:200],
            "kill_triggers": holding.get("kill_triggers", []),
            "flags": [f"STALE DATA: newest fiscal year {_asof} ({_aged}) — "
                      f"thesis review suppressed; re-fetch before acting"],
            "state": "stale_data",
            "data_as_of": score.get("data_as_of"),
            "data_age_days": score.get("data_age_days"),
            "stale": True,
            "fetched_at": _now_iso(),
        }

    composite = score.get("composite")
    if not isinstance(composite, (int, float)):
        # Partial/unscoreable result (no composite). Report cleanly instead of
        # crashing the whole digest on `None < 50` or a None `:.1f` format.
        return {"ok": False, "ticker": ticker,
                "error": "composite score unavailable (insufficient data)"}
    scores = score.get("scores") or {}
    flags: list[str] = []

    if composite < 50:
        flags.append(f"CRITICAL: composite {composite:.1f} < 50 floor")

    def _flag_low(key: str, floor: float, msg: str) -> None:
        # Only flag a genuine degradation: the sub-score must EXIST and be low.
        # A missing sub-score must not crash (old bug: KeyError) nor raise a
        # false alarm by defaulting to 0.
        sc = scores.get(key)
        if isinstance(sc, dict) and isinstance(sc.get("score"), (int, float)) and sc["score"] < floor:
            flags.append(f"{msg}: {sc['score']:.1f}")

    _flag_low("roic", 50, "ROIC degraded")
    _flag_low("revenue_growth", 30, "Revenue growth stalling")
    _flag_low("fcf_margin_trend", 30, "FCF margin trend negative")
    _flag_low("capital_allocation", 40, "Capital allocation weakening")

    # Structured kill-triggers — the operator's OWN break conditions, evaluated
    # live. A fired trigger is a HARD break (stronger signal than the soft IPS
    # floors above): it's the exact condition Alex said invalidates the thesis.
    fired_triggers = _eval_triggers(holding, score)
    for ft in fired_triggers:
        flags.append(f"KILL-TRIGGER FIRED: {ft['desc']}"
                     + (f" — {ft['note']}" if ft.get("note") else ""))

    state = "intact"
    if fired_triggers or any("CRITICAL" in f for f in flags):
        state = "thesis_break_imminent"
    elif flags:
        state = "monitoring"

    return {
        "ok": True,
        "ticker": ticker,
        "composite_now": composite,
        "grade": score.get("grade"),
        "entry_date": holding.get("entry_date"),
        "entry_thesis": holding.get("entry_thesis", "")[:200],
        "kill_triggers": holding.get("kill_triggers", []),
        "trigger_metrics": holding.get("trigger_metrics", []),
        "fired_triggers": fired_triggers,
        "flags": flags,
        "state": state,
        "latest_filing": score.get("latest_filing"),
        "fetched_at": _now_iso(),
    }


def thesis_status(ticker: str | None = None) -> dict:
    """Aggregate thesis review across all holdings (or one ticker if
    specified). Returns a digest summary."""
    holdings = ([_load_holding(ticker.upper())] if ticker
                 else list_holdings())
    holdings = [h for h in holdings if h]
    if not holdings:
        return {"ok": True, "count": 0, "reviews": [],
                "summary": "No holdings registered."}
    reviews: list[dict] = []
    unscored: list[str] = []
    flags_total = 0
    for h in holdings:
        rev = thesis_review(h["ticker"])
        if rev.get("ok"):
            reviews.append(rev)
            flags_total += len(rev.get("flags") or [])
        else:
            unscored.append(h["ticker"])
    summary_lines = [
        f"Thesis status — {len(reviews)} holdings, {flags_total} flags."
        + (f" ({len(unscored)} unscored: {', '.join(unscored)})" if unscored else "")
    ]
    for r in reviews:
        flag_summary = (f" — {len(r['flags'])} flag(s)"
                          if r.get("flags") else "")
        summary_lines.append(
            f"  {r['ticker']}: composite {r['composite_now']:.1f} "
            f"({r['grade']}), state={r['state']}{flag_summary}")
    return {
        "ok": True,
        "count": len(reviews),
        "flags_total": flags_total,
        "reviews": reviews,
        "summary": "\n".join(summary_lines),
    }


def thesis_weekly_review() -> dict:
    """Scheduler entry point — Sunday 09:00 PT weekly thesis review.

    Calls thesis_status(), computes portfolio drift vs target weights
    (Phase 2A.29.7), and returns a Telegram-ready digest. The scheduler
    wrapper handles the actual TG delivery via advisor_memo tag
    (decision_lock if any holding hits CRITICAL state)."""
    status = thesis_status()
    if not status.get("ok"):
        return {"ok": False, "digest": "",
                 "error": status.get("error", "thesis_status failed")}
    reviews = status.get("reviews", [])
    critical = [r for r in reviews
                  if r.get("state") == "thesis_break_imminent"]
    monitoring = [r for r in reviews if r.get("state") == "monitoring"]

    # Phase 2A.29.7 — portfolio drift analysis.
    ips = get_ips()
    # target_position_pct may be None (conviction-weighted book, no equal-weight
    # target). Drift-vs-target rows are skipped then; the hard cap check stays.
    target_pct = ips.get("target_position_pct")
    max_pct = ips.get("max_single_position_pct", 60.0)
    drift_rows: list[dict] = []
    holdings = list_holdings()
    # Compute current weights from cost_basis * shares (rough proxy —
    # Weight basis priority: live market_value > stored weight_pct (set by the
    # live-sync) > shares×cost_basis fallback. The old code weighted off
    # shares×cost_basis ALONE — but weight-only registrations carry shares=0,
    # so total_basis collapsed to ~0 and the drift/concentration check silently
    # did nothing for the whole book. Prefer the market-value weight that
    # actually reflects how concentrated the book is right now.
    def _hold_value(h: dict) -> float:
        mv = h.get("market_value")
        if isinstance(mv, (int, float)) and mv > 0:
            return float(mv)
        try:
            basis = float(h.get("shares", 0)) * float(h.get("cost_basis", 0))
        except Exception:
            basis = 0.0
        return basis

    total_value = sum(_hold_value(h) for h in holdings)
    # Fallback to stored weight_pct sum only if we have no dollar values at all.
    use_stored_weight = total_value <= 0
    if total_value > 0 or use_stored_weight:
        for h in holdings:
            try:
                if use_stored_weight:
                    weight_pct = float(h.get("weight_pct", 0))
                    if weight_pct <= 0:
                        continue
                else:
                    weight_pct = (_hold_value(h) / total_value) * 100
                drift_pp = (weight_pct - target_pct) if isinstance(target_pct, (int, float)) else None
                action = ""
                if weight_pct > max_pct:
                    action = f"REVIEW — exceeds {max_pct}% conviction ceiling by {weight_pct-max_pct:.1f}pp"
                elif drift_pp is not None and drift_pp > 5:
                    action = f"watch — drifted +{drift_pp:.1f}pp above target"
                elif drift_pp is not None and drift_pp < -5:
                    action = f"add — drifted {drift_pp:.1f}pp below target"
                drift_rows.append({
                    "ticker": h["ticker"],
                    "weight_pct": round(weight_pct, 1),
                    "drift_pp": round(drift_pp, 1) if drift_pp is not None else None,
                    "action": action,
                })
            except Exception:
                continue

    lines = [f"[THESIS WEEKLY {_now_iso()[:16].replace('T', ' ')}]"]
    lines.append(f"Holdings: {len(reviews)}. "
                  f"Critical: {len(critical)}. "
                  f"Monitoring: {len(monitoring)}.")
    if critical:
        lines.append("")
        lines.append("*** CRITICAL — thesis break imminent ***")
        for r in critical:
            lines.append(f"  {r['ticker']}: composite "
                          f"{r['composite_now']:.1f} — "
                          + "; ".join(r.get("flags", [])))
    if monitoring:
        lines.append("")
        lines.append("Monitoring:")
        for r in monitoring:
            lines.append(f"  {r['ticker']}: composite "
                          f"{r['composite_now']:.1f} — "
                          + "; ".join(r.get("flags", [])))
    # Stale holdings are deliberately NOT in critical/monitoring — their
    # fundamentals are too old to grade (the MU failure class). Surface them
    # explicitly so a re-fetch happens; never let them drop silently and read
    # as "no issues."
    stale = [r for r in reviews if r.get("state") == "stale_data"]
    if stale:
        lines.append("")
        lines.append("⏳ STALE — data too old to review (re-fetch before acting):")
        for r in stale:
            lines.append(f"  {r['ticker']}: "
                          + "; ".join(r.get("flags", [])))
    intact = [r for r in reviews if r.get("state") == "intact"]
    if intact:
        lines.append("")
        lines.append("Intact:")
        for r in intact:
            lines.append(f"  {r['ticker']}: composite "
                          f"{r['composite_now']:.1f} ({r['grade']})")

    # Phase 2A.29.7 — drift section. drift_pp is None on a conviction-weighted
    # book (no equal-weight target); weights + cap breaches still render.
    if drift_rows:
        actions = [d for d in drift_rows if d["action"]]
        lines.append("")
        if isinstance(target_pct, (int, float)):
            lines.append(f"PORTFOLIO DRIFT (target {target_pct}% per holding)")
        else:
            lines.append("PORTFOLIO WEIGHTS (conviction-weighted -- no target; "
                          f"hard ceiling {max_pct}%)")
        for d in sorted(drift_rows,
                         key=lambda x: -(abs(x["drift_pp"]) if x["drift_pp"] is not None
                                          else x["weight_pct"] or 0)):
            if d["drift_pp"] is not None:
                arrow = "↑" if d["drift_pp"] > 0 else "↓"
                drift_txt = f"({arrow}{abs(d['drift_pp']):>4.1f}pp)"
            else:
                drift_txt = ""
            note = f"  {d['action']}" if d["action"] else ""
            lines.append(f"  {d['ticker']:<6} {d['weight_pct']:>5.1f}% "
                          f"{drift_txt}{note}")
        if actions:
            lines.append("")
            lines.append(f"  {len(actions)} position(s) flagged for review")

    return {
        "ok": True,
        "as_of": _now_iso(),
        "critical_count": len(critical),
        "monitoring_count": len(monitoring),
        "stale_count": len([r for r in reviews if r.get("state") == "stale_data"]),
        "drift_rows": drift_rows,
        "digest": "\n".join(lines),
    }


# ════════════════════════════════════════════════════════════════
# Living thesis-break monitor — daily sentinel (Phase 2A.64)
# ════════════════════════════════════════════════════════════════
#
# The weekly review is a scheduled sweep; this is the DAILY watcher that pings
# the day a break actually happens. It re-reviews every holding (structured
# triggers + IPS floors), notices a fresh fundamental filing (latest_filing
# date change), and surfaces ONLY what CHANGED since the last check — a state
# worsening, a newly-fired kill-trigger, or a new filing. Silent (NO_ACTION)
# when nothing moved, so it's signal, never daily noise.

MONITOR_STATE_PATH = DATA_DIR / "thesis_monitor_state.json"

# Severity ordering for "worsened" detection. stale_data ranks with intact:
# a holding going stale is a re-fetch prompt, not a thesis break (MU class).
_STATE_RANK = {"unscored": 0, "stale_data": 0, "intact": 0,
               "monitoring": 1, "thesis_break_imminent": 2}


def _load_monitor_state() -> dict:
    try:
        with open(MONITOR_STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_monitor_state(state: dict) -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = str(MONITOR_STATE_PATH) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp, MONITOR_STATE_PATH)
    except Exception as e:
        _log(f"[THESIS] monitor-state save failed: {e}")


def thesis_daily_check() -> dict:
    """Daily thesis sentinel — pings the DAY a thesis break happens.

    For every holding: re-review (structured kill-triggers + IPS floors), detect
    a fresh fundamental filing (latest_filing date moved), and compare against the
    last recorded state. Alerts ONLY on a real change:
      • state worsened (intact/monitoring -> monitoring/break_imminent)
      • a NEW kill-trigger fired since last check
      • a new 10-K/10-Q landed (re-grade event)
    Returns {ok, changed:[...], digest}. Empty changed -> caller emits NO_ACTION.
    """
    holdings = list_holdings()
    if not holdings:
        return {"ok": True, "changed": [], "digest": "",
                "summary": "no holdings registered"}
    prev = _load_monitor_state()
    new_state: dict = {}
    alerts: list[dict] = []

    for h in holdings:
        tk = h.get("ticker")
        if not tk:
            continue
        rev = thesis_review(tk)
        ok = rev.get("ok")
        state = rev.get("state", "unscored") if ok else "unscored"
        fired = rev.get("fired_triggers") or []
        cur_fired = sorted({f["desc"] for f in fired})
        lf = rev.get("latest_filing") or {}
        cur_filing = lf.get("filed") or lf.get("period_end") or ""

        # Capex/R&D Bloodhound — leading moat-bleed indicator (capital efficiency
        # deteriorating before the trailing grade rolls over). Best-effort; cached XBRL.
        bh_verdict = ""
        try:
            import iron_mind_bloodhound as _BH
            bh = _BH.capex_bloodhound(tk)
            if bh.get("ok") and bh.get("leading_flag"):
                bh_verdict = bh.get("verdict", "")
                _bh_note = bh.get("note", "")
        except Exception:
            _bh_note = ""

        first_sight = tk not in prev
        p = prev.get(tk, {})
        prev_state = p.get("state", "intact")
        prev_fired = set(p.get("fired_keys", []))
        prev_filing = p.get("last_filing", "")
        prev_bh = p.get("bloodhound", "")

        # First time we see a holding, just record its baseline — no alert. The
        # daily monitor reports CHANGES; the weekly review already surfaces the
        # current standing state, so a pre-existing break isn't re-dumped here on
        # deploy day. Alerts begin once there's a prior snapshot to diff against.
        worsened = (not first_sight) and _STATE_RANK.get(state, 0) > _STATE_RANK.get(prev_state, 0)
        newly_fired = [] if first_sight else [d for d in cur_fired if d not in prev_fired]
        new_filing = (not first_sight) and bool(cur_filing) and bool(prev_filing) and cur_filing != prev_filing
        # NEW moat-bleed flag (leading indicator) since last check
        new_bleed = (not first_sight) and bool(bh_verdict) and bh_verdict != prev_bh

        if worsened or newly_fired or new_filing or new_bleed:
            reasons = []
            if worsened:
                reasons.append(f"state {prev_state} → {state}")
            if newly_fired:
                reasons.append("kill-trigger fired: " + "; ".join(newly_fired))
            if new_filing:
                reasons.append(f"new filing (filed {cur_filing})")
            if new_bleed:
                reasons.append(f"BLOODHOUND {bh_verdict}: {_bh_note[:160]}")
            alerts.append({
                "ticker": tk,
                "state": state,
                "prev_state": prev_state,
                "composite": rev.get("composite_now"),
                "grade": rev.get("grade"),
                "reasons": reasons,
                "flags": rev.get("flags", []),
                "newly_fired": newly_fired,
                "new_filing": cur_filing if new_filing else None,
            })

        new_state[tk] = {
            "state": state,
            "fired_keys": cur_fired,
            "last_filing": cur_filing or prev_filing,
            "bloodhound": bh_verdict,
            "checked": _now_iso(),
        }

    _save_monitor_state(new_state)
    if not alerts:
        return {"ok": True, "changed": [], "digest": "",
                "summary": "NO_ACTION — no thesis changes today"}
    # Event-driven War Room: a THESIS BREAK is the highest-signal event -- announce
    # it so the Forge pressure-tests the exit. Display-only, AFTER all alerts are
    # computed (never touches sell/grade logic); fail-open, deduped 24h, rate-capped.
    try:
        breaks = [a for a in alerts if a.get("state") == "thesis_break_imminent"]
        if breaks:
            import iron_mind_forge as _FORGE
            b = breaks[0]
            comp = b.get("composite")
            comp_s = f"{comp:.0f}" if isinstance(comp, (int, float)) else "?"
            extra = ", ".join(a["ticker"] for a in breaks[1:4] if a.get("ticker"))
            hl = (f"THESIS BREAK: {b['ticker']} (composite {comp_s}, {b.get('grade','?')}) — "
                  + " | ".join((b.get("reasons") or [])[:2])
                  + (f"; also {extra}" if extra else "") + ". Forge, pressure-test the exit.")
            _FORGE.forge_warroom_announce("thesis_break", hl, ticker=b["ticker"], dedup_hours=24)
    except Exception:
        pass
    return {"ok": True, "changed": alerts, "digest": _format_daily_alerts(alerts)}


def _format_daily_alerts(alerts: list[dict]) -> str:
    breaks = [a for a in alerts if a["state"] == "thesis_break_imminent"]
    lines = [f"🚨 *Thesis Monitor — {len(alerts)} change(s) today*"]
    if breaks:
        lines.append("")
        lines.append("*** THESIS BREAK ***")
        for a in breaks:
            comp = a.get("composite")
            comp_s = f"{comp:.1f}" if isinstance(comp, (int, float)) else "?"
            lines.append(f"  *{a['ticker']}* (composite {comp_s}, {a.get('grade','?')}): "
                         + " | ".join(a["reasons"]))
    other = [a for a in alerts if a["state"] != "thesis_break_imminent"]
    if other:
        lines.append("")
        lines.append("Changed (watch):")
        for a in other:
            lines.append(f"  {a['ticker']}: " + " | ".join(a["reasons"]))
    lines.append("")
    lines.append("Drill any name for the full live grade + the call (trim/hold/sell).")
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════════
# Scheduler tasks + tool registry
# ════════════════════════════════════════════════════════════════

SCHEDULER_TASKS = (
    {
        "name": "thesis_weekly_review",
        "prompt": (
            "[THESIS WEEKLY — Sunday 09:00 PT]\n\n"
            "Call iron_mind_thesis.thesis_weekly_review(). The cycle runs "
            "compounder_score across all registered holdings, flags any "
            "deteriorating dimensions (ROIC, revenue growth, FCF trend, "
            "capital allocation), and returns a Telegram-ready digest. "
            "Critical thesis breaks ship as decision_lock; everything "
            "else as advisor_memo. If no holdings are registered, "
            "output exactly NO_ACTION."
        ),
        "trigger": {"type": "weekly", "day": "sunday", "at": "09:00"},
        "window_note": "Sunday 09:00 PT (weekly)",
    },
    {
        "name": "thesis_daily_check",
        "prompt": (
            "[THESIS DAILY MONITOR — 6:30 AM PT]\n\n"
            "Call iron_mind_thesis.thesis_daily_check(). It re-reviews every "
            "registered holding (structured kill-triggers + IPS floors), notices "
            "any fresh 10-K/10-Q filing, and returns ONLY what changed since "
            "yesterday — a state worsening, a newly-fired kill-trigger, or a new "
            "filing. If the result's `changed` list is non-empty, relay the "
            "`digest` (a thesis break ships as decision_lock; a watch-level change "
            "as advisor_memo). If `changed` is empty OR no holdings are "
            "registered, output exactly NO_ACTION."
        ),
        "trigger": {"type": "daily", "at": "06:30"},
        "window_note": "Daily 6:30 AM PT — living thesis-break monitor",
    },
)


THESIS_TOOL_IMPLS: dict[str, Callable] = {
    "register_holding": register_holding,
    "list_holdings": list_holdings,
    "thesis_review": thesis_review,
    "thesis_status": thesis_status,
    "thesis_weekly_review": thesis_weekly_review,
    "thesis_daily_check": thesis_daily_check,
    "ips_check_sell": ips_check_sell,
    "clear_ips_lock": clear_ips_lock,
    "set_ips": set_ips,
    "get_ips": get_ips,
}


THESIS_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "register_holding",
        "description": (
            "Register a new compounder holding (or update an existing one). "
            "Records ticker, shares, cost basis, entry thesis, free-text kill "
            "triggers, and STRUCTURED machine-checkable trigger_metrics. Used "
            "after deploying capital into a name from the weekly compounder rank."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "shares": {"type": "number"},
                "cost_basis": {"type": "number"},
                "entry_thesis": {"type": "string",
                                   "description": "Why you own it"},
                "kill_triggers": {"type": "array", "items": {"type": "string"},
                                   "description": "Free-text invalidation conditions (human-read)."},
                "trigger_metrics": {
                    "type": "array",
                    "description": ("Structured, auto-checked kill-triggers evaluated live every "
                                    "daily/weekly review. metric is 'composite' or a sub-dimension "
                                    "(roic, valuation, reinvestment, balance_sheet, cash_conversion, "
                                    "pricing_power, management, capital_intensity) for its RAW value "
                                    "(e.g. roic=ROIC%), or '<dim>_score' for the 0-100 score. A fired "
                                    "trigger is a HARD thesis break. Example: "
                                    "[{\"metric\":\"roic\",\"op\":\"<\",\"value\":15,\"note\":\"moat gone\"}]"),
                    "items": {
                        "type": "object",
                        "properties": {
                            "metric": {"type": "string"},
                            "op": {"type": "string", "enum": ["<", "<=", ">", ">="]},
                            "value": {"type": "number"},
                            "note": {"type": "string"},
                        },
                        "required": ["metric", "op", "value"],
                    },
                },
                "entry_date": {"type": "string"},
            },
            "required": ["ticker", "shares", "cost_basis"],
        },
    },
    {
        "name": "list_holdings",
        "description": "Return all registered compounder holdings.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "thesis_review",
        "description": ("Run a thesis review on a single holding: current "
                         "composite, dimension scores, kill-trigger checks, "
                         "and thesis state (intact/monitoring/break_imminent)."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": ["ticker"],
        },
    },
    {
        "name": "thesis_status",
        "description": ("Aggregate thesis review across all holdings (or "
                         "one specific ticker)."),
        "parameters": {
            "type": "object",
            "properties": {"ticker": {"type": "string"}},
            "required": [],
        },
    },
    {
        "name": "thesis_weekly_review",
        "description": ("Weekly Sunday 09:00 PT thesis review — runs the "
                         "full holdings audit, flags deteriorating positions, "
                         "and returns a Telegram-ready digest."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "thesis_daily_check",
        "description": ("Daily thesis-break monitor — re-reviews every holding "
                         "(structured kill-triggers + IPS floors + fresh-filing "
                         "detection) and returns ONLY what changed since the last "
                         "check (state worsening, newly-fired trigger, new filing). "
                         "Pings the day a break happens; empty `changed` = nothing moved."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "ips_check_sell",
        "description": (
            "Gate a sell decision through the IPS. Returns {permitted, "
            "evidence, lock_clear_required}. Drawdown-only sells are "
            "rejected unless /clear_ips_lock was fired in the prior 24h. "
            "The trade-execution layer MUST call this before any sell."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "reason": {"type": "string",
                             "description": "Why you want to sell"},
                "drawdown_pct": {"type": "number",
                                   "description": "Current drawdown vs entry (negative)"},
            },
            "required": ["ticker", "reason"],
        },
    },
    {
        "name": "clear_ips_lock",
        "description": ("Operator-initiated 24h unlock of the IPS sell-gate "
                         "for `ticker`. Requires a documented written reason "
                         "(>= 10 chars). Logged to audit trail."),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["ticker", "reason"],
        },
    },
    {
        "name": "get_ips",
        "description": "Return the active Investment Policy Statement.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "set_ips",
        "description": ("Overwrite the IPS doc. Merges with defaults so "
                         "missing fields don't drop. Use when adjusting "
                         "horizon, permitted reasons, or rebalance cadence."),
        "parameters": {
            "type": "object",
            "properties": {"ips_doc": {"type": "object"}},
            "required": ["ips_doc"],
        },
    },
]

__all__ = [
    "configure",
    "register_holding",
    "list_holdings",
    "thesis_review",
    "thesis_status",
    "thesis_weekly_review",
    "ips_check_sell",
    "clear_ips_lock",
    "get_ips",
    "set_ips",
    "DEFAULT_IPS",
    "THESIS_TOOL_IMPLS",
    "THESIS_TOOL_SCHEMAS",
    "SCHEDULER_TASKS",
]
