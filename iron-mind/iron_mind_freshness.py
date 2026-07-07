"""
iron_mind_freshness.py — Phase 2A.29.21

Single source of truth for DATA-AGE staleness across every live-data
tool. Fetch-age (how long ago we called the API) is NOT data-age (how
old the underlying datapoint is). The 2026-06-03 MU F->SELL miss happened
because a freshly-FETCHED capital-allocation result carried 33-month-old
FISCAL data and nothing checked the gap.

The durable defense is to stamp EVERY market-data result that feeds a
wealth decision with the age of the underlying datapoint, through one
chokepoint, in one shape:

    {data_as_of, data_age_days, stale, reason}

so renderers, verdict gates, and tests all read the same fields. The
compounder fiscal gate, whale 13F ownership, the FRED macro snapshot,
and the finviz quote path all flow through `assess()` here.

Fail-closed contract
====================
A missing or unparseable as-of date is STALE. Silence must never read as
fresh — that asymmetry is the entire point. The MU score *looked*
complete; it was 33 months out of date.
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

# Canonical max DATA-AGE (days) per data class. Each threshold is
# (normal publication cadence + filing/release lag + grace) — the point
# past which the newest available datapoint is too old to trust, NOT the
# cadence itself. Set generously so routine lag never false-flags; the
# job is to catch a feed that has genuinely frozen or a cache serving
# something months stale.
MAX_AGE_DAYS = {
    "fiscal_annual":   456,  # ~15mo: an annual 10-K is missing past this
    "filing_13f":      165,  # quarterly + up to 45d filing lag + grace
    "filing_form4":     10,  # Form 4s file within 2 business days
    "filing_8k":        10,  # 8-Ks are same/next-business-day
    "macro_daily":      10,  # DFF, treasuries, VIX (business-day series)
    "macro_monthly":    75,  # CPI, unemployment (~2wk release lag + grace)
    "macro_quarterly": 150,  # real GDP (~1mo release lag + grace)
    "quote_intraday":    3,  # a "live" quote older than a few days is broken
}


def _today() -> date:
    return datetime.now(PACIFIC).date()


def _parse(as_of) -> date | None:
    """Parse an as-of value to a date. Accepts a date, or an ISO-ish
    string (only the leading YYYY-MM-DD is read). Returns None on
    anything unparseable — callers treat None as STALE (fail-closed)."""
    if as_of is None:
        return None
    if isinstance(as_of, datetime):
        return as_of.date()
    if isinstance(as_of, date):
        return as_of
    try:
        return datetime.strptime(str(as_of)[:10], "%Y-%m-%d").date()
    except Exception:
        return None


def assess(as_of, max_age_days: int, *, today: date | None = None) -> dict:
    """Uniform freshness verdict for one datapoint.

    Returns {data_as_of, data_age_days, stale, reason}. Fail-closed: a
    missing or unparseable `as_of` is STALE with data_age_days=None.
    A future-dated `as_of` (age < 0) is treated as fresh (age clamped at
    report, not flagged) — clock skew is not staleness.
    """
    t = today or _today()
    d = _parse(as_of)
    if d is None:
        return {
            "data_as_of": (str(as_of) if as_of not in (None, "") else None),
            "data_age_days": None,
            "stale": True,
            "reason": "missing/unparseable as-of date (fail-closed)",
        }
    age = (t - d).days
    stale = age > max_age_days
    return {
        "data_as_of": d.isoformat(),
        "data_age_days": age,
        "stale": stale,
        "reason": (f"newest datapoint {age}d old > {max_age_days}d limit"
                   if stale else ""),
    }


def assess_class(as_of, data_class: str, *, today: date | None = None) -> dict:
    """`assess()` keyed by a named class in MAX_AGE_DAYS.

    Raises KeyError on an unknown class so a typo fails loud at call
    time rather than silently picking a wrong threshold."""
    limit = MAX_AGE_DAYS.get(data_class)
    if limit is None:
        raise KeyError(f"unknown freshness data_class {data_class!r}")
    return assess(as_of, limit, today=today)
