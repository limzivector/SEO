"""
iron_mind_self_tuning.py — the learning loop for Vector/BMG ops (Alex 2026-06-19).

Weekly: measure what ACTUALLY converts from the real estimate history (direct
clients only — dealers excluded), then have the Opus 4.8 brain (Claude Max, NO
OpenRouter) turn the numbers into specific tuning proposals for the follow-up
workflows + estimating. It PROPOSES; Alex ratifies — it never silently edits a
live customer workflow (same doctrine as the masters digest). Pure Supabase reads
+ one brain call; pings the Operations chat.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import statistics
from typing import Callable

_VEC = ("11111111-1111-4111-8111-111111111111", "44444444-4444-4444-8444-444444444444")
_BMG = ("33333333-3333-4333-8333-333333333333",)
# Mirror of lib/dealer-guard.ts DEALER_DOMAINS — direct-client metrics exclude dealers.
_DEALER_DOMAINS = {
    "uiinteriors.com", "sourcecoi.com", "vertexbus.com", "cfsinstall.com", "nbf.com",
    "emeraldblue.com", "wbmason.com", "exemplis.com", "kinnarpsusa.com", "extraoffice.net",
}
_WON = {"approved", "accepted", "signed", "won", "converted", "paid"}


def _is_dealer(email: str | None) -> bool:
    if not email:
        return False
    dom = email.lower().strip().split("@")[-1]
    return dom in _DEALER_DOMAINS


def _days(a: str | None, b: str | None) -> float | None:
    try:
        ta = dt.datetime.fromisoformat((a or "").replace("Z", "+00:00"))
        tb = dt.datetime.fromisoformat((b or "").replace("Z", "+00:00"))
        return (tb - ta).total_seconds() / 86400.0
    except Exception:
        return None


def build_metrics(sb_get: Callable[[str], list]) -> dict:
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%S")
    out: dict = {}
    for brand, wss in (("vector", _VEC), ("bmg", _BMG)):
        try:
            rows = sb_get(
                "estimates?select=total,status,client_email,client_company,sent_at,created_at,approved_at,viewed_at,first_viewed_at"
                f"&workspace_id=in.({','.join(wss)})&created_at=gte.{since}&order=created_at.desc&limit=1000"
            )
        except Exception:
            rows = []
        direct = [r for r in rows if not _is_dealer(r.get("client_email"))
                  and not any(x in (r.get("client_company") or "").lower() for x in ("test", "smoke", "qa "))
                  and float(r.get("total") or 0) > 0]
        won = [r for r in direct if (r.get("status") or "").lower() in _WON]
        totals = sorted(float(r["total"]) for r in direct)
        # days from sent->approved for won (how long the close takes -> tunes touch timing)
        d2s = [d for d in (_days(r.get("sent_at") or r.get("created_at"), r.get("approved_at")) for r in won) if d is not None and d >= 0]
        viewed = [r for r in direct if r.get("viewed_at") or r.get("first_viewed_at")]
        viewed_won = [r for r in won if r.get("viewed_at") or r.get("first_viewed_at")]
        out[brand] = {
            "direct_n": len(direct),
            "won_n": len(won),
            "conv_pct": round(100.0 * len(won) / len(direct), 1) if direct else 0.0,
            "median_total": round(statistics.median(totals)) if totals else 0,
            "median_days_to_sign": round(statistics.median(d2s), 1) if d2s else None,
            "signed_by_day": {
                "<=2": sum(1 for d in d2s if d <= 2),
                "3-7": sum(1 for d in d2s if 2 < d <= 7),
                "8-14": sum(1 for d in d2s if 7 < d <= 14),
                ">14": sum(1 for d in d2s if d > 14),
            } if d2s else {},
            "viewed_conv_pct": round(100.0 * len(viewed_won) / len(viewed), 1) if viewed else None,
            "dealer_excluded": sum(1 for r in rows if _is_dealer(r.get("client_email"))),
        }
    return out


_PROMPT = (
    "You are the ops analyst for Vector Installation Services + Business Moving Group. Below are the LAST-180-DAY "
    "DIRECT-CLIENT estimate metrics (dealers excluded; dealers get quotes only, never follow-ups). The live follow-up "
    "drip touches at day 2 (email), 5 (SMS), 9 (email), 14 (email), and stops the instant the client replies or the "
    "estimate is approved/declined.\n\nMETRICS:\n{metrics}\n\n"
    "A clean METRICS TABLE (conversion, median quote, close time, sign-timing bars) is shown to Alex "
    "ABOVE your text — so do NOT restate the raw numbers. Give ONLY the analysis + proposals, plain text, "
    "no markdown, 2-4 short lines:\n"
    "1) The single most notable read across the two brands (what jumps out).\n"
    "2) Using 'signed_by_day', say whether the drip timing matches when clients actually sign — and propose SPECIFIC "
    "changes (e.g., 'most signs land by day 5, so move touch 3 from day 9 to day 7' or 'signs trail to day 14, keep "
    "the late touch'). \n"
    "3) Any other concrete, data-backed tuning (price band, viewed-but-unsigned gap). \n"
    "Be specific and brief. End with: 'Reply 'apply' to ratify any change and I'll update the workflow.' "
    "(You PROPOSE; Alex ratifies — never claim a change was made.)"
)


_BRAND_HEAD = {"vector": "🔵  VECTOR", "bmg": "🟢  BMG"}
_DAY_LABEL = {"<=2": "≤2 days", "3-7": "3–7 days", "8-14": "8–14 days", ">14": "14+ days"}


def _bar(n: int, mx: int, width: int = 10) -> str:
    if mx <= 0:
        return "·" * width
    fill = max(0, min(width, round(width * n / mx)))
    return "▓" * fill + "░" * (width - fill)


def _fmt_money(v) -> str:
    try:
        return f"${float(v):,.0f}"
    except Exception:
        return "—"


def _format_brief(metrics: dict, insight: str = "") -> str:
    """A clean, deterministic Telegram brief rendered through the shared aesthetic toolkit
    (iron_mind_tg_format) — PLAIN TEXT, never a raw-JSON dump, one look across every agent message."""
    import iron_mind_tg_format as F
    body: list = []
    for brand in ("vector", "bmg"):
        m = metrics.get(brand) or {}
        if not m.get("direct_n"):
            continue
        body += F.section(F.brand_head(brand))
        body.append(F.kv("Conversion", f"{F.pct(m.get('conv_pct', 0))}   ·   {m.get('won_n', 0)} of {m.get('direct_n', 0)} won"))
        body.append(F.kv("Median quote", F.money(m.get("median_total"))))
        mds = m.get("median_days_to_sign")
        body.append(F.kv("Median close", f"{mds} days" if mds is not None else "—"))
        vc = m.get("viewed_conv_pct")
        if vc is not None:
            body.append(F.kv("Viewed → won", F.pct(vc)))
        sbd = m.get("signed_by_day") or {}
        if sbd and sum(sbd.values()):
            mx = max(sbd.values())
            body.append(F.kv("When they sign", ""))
            for k in ("<=2", "3-7", "8-14", ">14"):
                n = int(sbd.get(k, 0))
                body.append(f"     {_DAY_LABEL[k]:<9} {F.bar(n, mx)} {n}")
        de = int(m.get("dealer_excluded") or 0)
        if de:
            body.append(f"   ({de} dealer quotes excluded)")
    return F.card(icon=F.UP, title="Weekly Self-Tuning Brief",
                  subtitle="direct clients · dealers excluded · 180d",
                  body_lines=body, footer_text=insight)


def _fallback_insight(metrics: dict) -> str:
    """A short data-derived line when the brain is unavailable — NEVER a raw JSON dump."""
    bits = []
    for brand in ("vector", "bmg"):
        m = metrics.get(brand) or {}
        if not m.get("direct_n"):
            continue
        bits.append(f"{brand.upper()} converting {m.get('conv_pct', 0)}% at a {_fmt_money(m.get('median_total'))} median.")
    bits.append("Reply “apply” to ratify a drip change and I'll update the workflow.")
    return " ".join(bits)


def run(*, sb_get: Callable[[str], list], brain_fn: Callable[[str, list], str],
        tg_fn: Callable[[str], None], log_fn: Callable = lambda *_a, **_k: None) -> bool:
    """Compute metrics, have Opus propose tuning, ping Alex. Returns True if sent."""
    try:
        metrics = build_metrics(sb_get)
        if not any(metrics.get(b, {}).get("direct_n") for b in ("vector", "bmg")):
            log_fn("[SELF-TUNE] no direct-client estimates to analyze")
            return False
        insight = ""
        try:
            insight = (brain_fn(_PROMPT.format(metrics=json.dumps(metrics, indent=1)), []) or "").strip()
        except Exception as _be:
            log_fn(f"[SELF-TUNE] brain unavailable, using deterministic insight: {_be}")
        if not insight:
            insight = _fallback_insight(metrics)                 # never a raw-JSON dump
        tg_fn(_format_brief(metrics, insight[:2600]))            # metrics table always renders cleanly
        return True
    except Exception as e:
        log_fn(f"[SELF-TUNE] run failed: {e}")
        return False
