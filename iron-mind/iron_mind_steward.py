"""
Law 19 — STEWARD GATE (capital allocation = the per-share compounding engine).

Doctrine (iron_mind_playbook Law 19): a great business run by a bad capital
allocator is a mediocre INVESTMENT. The single most measurable steward signal is
what management does to the SHARE COUNT: a true steward holds it flat or shrinks it
(buybacks at a discount), so per-share value compounds; a poor steward serially
DILUTES (issuance, undisciplined stock-funded M&A), so the owner's slice shrinks
even as the business grows.

This module makes that signal EXPLICIT and deterministic (CODE, no LLM). The
compounder already folds buyback/dilution into per-share growth; Law 19 surfaces it
as a NAMED leading verdict + a buy co-gate, so dilution is caught up front, not
buried in a composite number.

FAIL-OPEN by design (same contract as the Law 18 valuation gate): a name we cannot
measure (no share series / split artifact / stale) yields verdict UNKNOWN and never
blocks anything — survival is owned by the caps + drawdown kill, not this signal.
"""
from __future__ import annotations

# Annualized share-count change thresholds (negative = net buyback).
_STRONG_BUYBACK_PCT = -0.3   # shrinking the count -> strong steward
_SOUND_MAX_PCT = 1.5         # roughly flat -> sound
_DILUTIVE_MAX_PCT = 4.0      # creeping dilution -> watch; above this -> weak
# Above this magnitude the move is a split / data artifact, not a real program
# (XBRL diluted shares are as-reported; NVDA 10:1 showed ~72%/yr). Mirror the
# compounder's _BUYBACK_SANITY_PCT so the two engines agree.
_SPLIT_ARTIFACT_PCT = 18.0


def _classify(cagr_pct: float) -> tuple[str, str]:
    if cagr_pct <= _STRONG_BUYBACK_PCT:
        return ("STRONG STEWARD", "net buyback — share count shrinking, per-share value compounding")
    if cagr_pct <= _SOUND_MAX_PCT:
        return ("SOUND STEWARD", "share count roughly flat — no dilution drag")
    if cagr_pct <= _DILUTIVE_MAX_PCT:
        return ("DILUTIVE", "creeping share-count growth — a per-share headwind, watch the program")
    return ("WEAK STEWARD", "heavy serial dilution — the owner's slice is shrinking as shares are issued")


def steward_check(ticker: str, *, fin_module=None) -> dict:
    """Deterministic Law 19 steward read from the 5y diluted-share trend.

    Returns {ticker, verdict, share_cagr_pct, n_years, evidence} or
    {_error} / {stale} / verdict 'UNKNOWN' when it cannot measure (fail-open)."""
    tk = str(ticker or "").upper().strip()
    if not tk:
        return {"_error": "no ticker"}
    FIN = fin_module
    if FIN is None:
        try:
            import iron_mind_finance as FIN  # type: ignore
        except Exception as e:
            return {"_error": f"finance layer unavailable: {e}", "ticker": tk}
    try:
        cap = FIN.fmp_capital_allocation(tk, years=5)
    except Exception as e:
        return {"_error": f"capital-allocation fetch failed: {e}", "ticker": tk}
    if not isinstance(cap, dict):
        return {"_error": "no capital-allocation data", "ticker": tk}
    years = cap.get("years") or []
    sh = [y.get("diluted_shares") for y in years[:5]
          if isinstance(y, dict)]
    sh = [s for s in sh if isinstance(s, (int, float)) and s and s > 0]
    if len(sh) < 3:
        return {"ticker": tk, "verdict": "UNKNOWN",
                "evidence": f"insufficient diluted-share history ({len(sh)} pts)"}
    sh_new, sh_old = sh[0], sh[-1]   # years[0] = latest
    n = len(sh) - 1
    try:
        cagr = ((sh_new / sh_old) ** (1.0 / n) - 1.0) * 100.0
    except Exception:
        return {"ticker": tk, "verdict": "UNKNOWN",
                "evidence": "share CAGR uncomputable"}
    if abs(cagr) > _SPLIT_ARTIFACT_PCT:
        return {"ticker": tk, "verdict": "UNKNOWN", "share_cagr_pct": round(cagr, 1),
                "evidence": (f"share-count moved {cagr:.0f}%/yr over {n}y — a split / data "
                             "artifact, not a real issuance/buyback program; not scored")}
    verdict, why = _classify(cagr)
    return {
        "ticker": tk,
        "verdict": verdict,
        "share_cagr_pct": round(cagr, 2),
        "n_years": n,
        "evidence": (f"diluted shares {sh_old:.3g} -> {sh_new:.3g} over {n}y "
                     f"({cagr:+.1f}%/yr) — {why}"),
    }


def steward_gate(orders, check_fn=None):
    """Law 19 BUY co-gate for the autonomous trader — runs alongside quality + the
    Law 18 valuation gate. SOFT by design: it NEVER hard-blocks (dilution is already
    in the quality grade; a steward flag steers the marginal dollar, it doesn't veto a
    thesis-intact compounder). It ANNOTATES each buy with the steward verdict and
    flags WEAK STEWARD names so the operator/brain sees serial dilution up front.
    Sells pass untouched. FAIL-OPEN. Returns (orders, flagged[(ticker, note)])."""
    check_fn = check_fn or steward_check
    flagged = []
    for o in orders or []:
        if str(o.get("side", "")).lower().strip() != "buy":
            continue
        tk = str(o.get("ticker", "")).upper().strip()
        try:
            r = check_fn(tk)
        except Exception:
            r = None
        if not isinstance(r, dict) or r.get("_error") or r.get("stale"):
            o["_steward"] = "unavailable"
            continue
        verdict = str(r.get("verdict", "UNKNOWN"))
        o["_steward"] = verdict
        if verdict == "WEAK STEWARD":
            flagged.append((tk, f"LAW 19 steward flag: {r.get('evidence', 'heavy dilution')} "
                                "— quality may grade elite but the allocator is shrinking your "
                                "per-share slice; size with eyes open, the marginal dollar prefers "
                                "a sound steward."))
    return list(orders or []), flagged


# ── tool surface ─────────────────────────────────────────────────────────────
def steward_report(ticker: str) -> dict:
    """Tool: the Law 19 steward read for one name."""
    return steward_check(ticker)


STEWARD_TOOL_IMPLS = {"steward_report": steward_report}
STEWARD_TOOL_SCHEMAS = [{
    "name": "steward_report",
    "description": ("Law 19 STEWARD check: is management a good capital allocator? "
                    "Returns the deterministic share-count-trend verdict (STRONG/SOUND "
                    "STEWARD vs DILUTIVE/WEAK STEWARD) from the 5y diluted-share series. "
                    "A WEAK STEWARD serially dilutes — per-share value erodes even as the "
                    "business grows. UNKNOWN on split artifacts / thin history (fail-open)."),
    "parameters": {"type": "object",
                   "properties": {"ticker": {"type": "string"}},
                   "required": ["ticker"]},
}]
