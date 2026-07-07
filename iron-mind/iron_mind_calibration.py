"""
Iron Mind — Calibration Loop (V4 import from COMMANDER_IMPORT_PLAN.md §V4 + §V5)

Tracks Iron Mind's prediction accuracy per business domain. Every implicit or
explicit prediction Iron Mind makes (this customer will pay on time, this
estimate will close, this hire will retain, this vendor will deliver) is
loggable; a daily 22:00 PT scheduled task grades any prediction whose
deadline passed. The aggregate calibration table is what turns conviction
language from rhetoric into earned signal.

Domains (V4):
    estimate_close_rate
    customer_paid_on_time
    vendor_delivered_on_spec
    hire_retained_30d
    hire_retained_90d
    project_margin_at_quote
    schedule_held_to_promise
    negotiated_price_held
    scope_creep_realized

V5 — auto-lesson extraction: after every grade_prediction(hit=False),
trailing 30-day misses in the same domain are queried; if >= 3, the
verbatim §V5 extraction prompt fires and the result is auto-filed via
update_preference('lessons', f'{domain}_pattern_{ts}', lesson_text,
origin='graded_outcome', confidence=0.8, evidence=[miss_ids]).
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CAL_LOG = os.path.join(DATA_DIR, "calibration.jsonl")

_lock = threading.Lock()
_LOG = print
_CALL_LITE = None
_CALL_PRO = None


def configure(call_pro_fn=None, call_lite_fn=None, log_fn=None):
    global _CALL_PRO, _CALL_LITE, _LOG
    if call_pro_fn: _CALL_PRO = call_pro_fn
    if call_lite_fn: _CALL_LITE = call_lite_fn
    if log_fn: _LOG = log_fn


VALID_DOMAINS = {
    "estimate_close_rate",
    "customer_paid_on_time",
    "vendor_delivered_on_spec",
    "hire_retained_30d",
    "hire_retained_90d",
    "project_margin_at_quote",
    "schedule_held_to_promise",
    "negotiated_price_held",
    "scope_creep_realized",
    # --- Phase 2A trading slice ---
    "trading_thesis_30d",
}


# ════════════════════════════════════════════════════════════════
# STORAGE
# ════════════════════════════════════════════════════════════════

def _iso_now() -> str:
    return datetime.now(PACIFIC).isoformat(timespec="seconds")


def _load_all() -> list:
    if not os.path.exists(CAL_LOG):
        return []
    out = []
    try:
        with open(CAL_LOG, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line: continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except Exception as ex:
        _LOG(f"[CAL] load failed: {ex}")
        return []
    return out


def _append(entry: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(CAL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
            f.flush()
            try: os.fsync(f.fileno())
            except OSError: pass


def _rewrite_all(entries: list):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CAL_LOG + ".tmp"
    with _lock:
        with open(tmp, "w", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e, ensure_ascii=False, default=str) + "\n")
            f.flush()
            try: os.fsync(f.fileno())
            except OSError: pass
        os.replace(tmp, CAL_LOG)


# ════════════════════════════════════════════════════════════════
# TOOLS — log / grade / summarize
# ════════════════════════════════════════════════════════════════

def log_prediction(claim: str, domain: str, deadline_days: int = 30,
                   confidence_pct: int = 60, customer: str = "",
                   business: str = "", *, ticker: str = "", entry_price: float = None,
                   direction: str = "", benchmark: str = "SPY") -> dict:
    """Log a prediction Iron Mind is making. Domain must be in VALID_DOMAINS.
    Returns {ok, id, summary}.

    STRUCTURED RESOLUTION FIELDS (2026-06-27 — the deterministic-grading upgrade):
    for a single-name trading thesis, pass `ticker`, `entry_price`, and `direction`
    ('long' = predicting it beats the benchmark, 'avoid' = predicting it lags,
    'hold' = predicting it roughly tracks). When these are present, the prediction
    grades itself with ZERO LLM at its deadline (resolve_due_trading_predictions):
    the benchmark price at log time is captured NOW so resolution is a pure two-point
    return comparison later. Without them, the prediction stays manual-grade (the old
    path) — never fabricated."""
    if not claim or not isinstance(claim, str):
        return {"ok": False, "error": "claim is required"}
    if domain not in VALID_DOMAINS:
        return {"ok": False,
                "error": f"unknown domain {domain!r}; valid: {sorted(VALID_DOMAINS)}"}
    try:
        days = max(1, min(730, int(deadline_days or 30)))
    except (TypeError, ValueError):
        days = 30
    try:
        conf = max(0, min(100, int(confidence_pct or 60)))
    except (TypeError, ValueError):
        conf = 60
    now = datetime.now(PACIFIC)
    deadline = (now + timedelta(days=days)).isoformat()
    pred_id = f"p-{now.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    entry = {
        "id": pred_id,
        "logged_at": _iso_now(),
        "claim": claim[:1500],
        "domain": domain,
        "confidence_pct": conf,
        "deadline": deadline,
        "deadline_days": days,
        "customer": customer or "",
        "business": business or "",
        "graded": False,
        "hit": None,
        "evidence": "",
    }
    # Structured trading-resolution metadata: only attached when a ticker + a usable
    # direction are supplied, so non-trading predictions are untouched. entry_price and
    # the benchmark anchor are captured at log time -> deterministic SPY-relative grading.
    tk = (ticker or "").upper().strip()
    dirn = (direction or "").lower().strip()
    if tk and dirn in ("long", "avoid", "hold"):
        try:
            ep = float(entry_price) if entry_price is not None else _trading_price(tk)
        except (TypeError, ValueError):
            ep = None
        bench = (benchmark or "SPY").upper().strip()
        entry["resolve"] = {
            "ticker": tk,
            "direction": dirn,
            "entry_price": (round(ep, 4) if ep else None),
            "benchmark": bench,
            "benchmark_price0": _trading_price(bench),
        }
    _append(entry)
    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("PREDICTION_LOGGED", id=pred_id, domain=domain,
                         confidence_pct=conf, deadline_days=days)
    except Exception:
        pass
    return {"ok": True, "id": pred_id,
            "summary": f"logged prediction {pred_id} domain={domain} due in {days}d"}


def grade_prediction(pred_id: str, hit: bool = False, evidence: str = "",
                     outcome_known: bool = True) -> dict:
    """Mark a prediction hit/miss with evidence. Triggers auto-lesson extraction
    (§V5) when 3+ misses in the same domain occur in trailing 30 days."""
    if not pred_id:
        return {"ok": False, "error": "pred_id is required"}
    entries = _load_all()
    found = None
    for e in entries:
        if e.get("id") == pred_id:
            found = e
            break
    if not found:
        return {"ok": False, "error": f"prediction {pred_id} not found"}
    if not outcome_known:
        # Defer — record evidence-of-deferral but don't lock in a grade.
        found["evidence"] = (evidence or "")[:1500]
        found["last_check"] = _iso_now()
        _rewrite_all(entries)
        return {"ok": True, "deferred": True,
                "summary": f"prediction {pred_id} deferred (outcome_known=false)"}
    found["graded"] = True
    found["graded_at"] = _iso_now()
    found["hit"] = bool(hit)
    found["outcome_known"] = True   # a graded hit/miss IS outcome-known (was never persisted)
    found["evidence"] = (evidence or "")[:1500]
    _rewrite_all(entries)
    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("PREDICTION_GRADED", id=pred_id,
                         domain=found.get("domain"), hit=bool(hit))
    except Exception:
        pass

    extraction = None
    if not hit:
        # V5 hook — fire on every miss; extractor itself decides whether 3+
        # misses in the same domain in the trailing 30 days triggers a lesson.
        try:
            extraction = extract_lesson_from_misses(found.get("domain") or "",
                                                    _recent_misses(found.get("domain"), 30))
        except Exception as ex:
            _LOG(f"[CAL] auto-lesson extraction failed: {ex}")
    return {"ok": True, "graded": True, "hit": bool(hit),
            "lesson_extracted": bool(extraction and extraction.get("ok") and extraction.get("filed")),
            "lesson": extraction,
            "summary": f"prediction {pred_id} graded hit={hit}"}


def _recent_misses(domain: str, days: int = 30) -> list:
    """Return graded misses in `domain` within the last `days`."""
    if not domain:
        return []
    cutoff = (datetime.now(PACIFIC) - timedelta(days=int(days))).isoformat()
    out = []
    for e in _load_all():
        if (e.get("domain") == domain
                and e.get("graded")
                and e.get("hit") is False
                and (e.get("graded_at", e.get("logged_at", "")) or "") >= cutoff):
            out.append(e)
    return out


# ════════════════════════════════════════════════════════════════
# DETERMINISTIC TRADING-THESIS RESOLUTION (2026-06-27)
# The central calibration loop RECORDED trading predictions but never GRADED them:
# grade_prediction() needs an LLM/human to decide hit/miss, and the scheduled
# grading task wasn't completing it -> matured predictions sat ungraded forever and
# calibration_summary read empty. A single-name directional thesis vs a benchmark is
# PURE MATH, though. This grades every matured trading_thesis_* prediction
# deterministically off live prices -- no LLM -- so calibration_summary, the
# conviction critic, and forecast_domain_accuracy finally see a real, growing record.
# Never fabricates: a prediction it cannot price or parse is left ungraded (deferred).
# ════════════════════════════════════════════════════════════════

_TRADING_DOMAINS = {"trading_thesis_30d"}   # plus any domain starting with 'trading_'


def _trading_price(ticker: str) -> float | None:
    """Live price for `ticker` via the canonical Finviz feed. Lazy import keeps this
    module importable with no finance dependency (tests inject their own price_fn).
    Returns None on any failure -- callers DEFER, never fabricate."""
    if not ticker:
        return None
    try:
        import iron_mind_finance as _FIN
        q = _FIN.finviz_quote(ticker) or {}
        p = q.get("Price")
        if p in (None, "", "-"):
            return None
        return float(str(p).replace(",", "").replace("$", ""))
    except Exception:
        return None


_AVOID_HINTS = ("verdict=avoid", "does not outperform", "=pass", "prune", "overvalued")
_LONG_HINTS = ("verdict=buy", "outperform", "agreement", "sovereign buy", "elite + cheap",
               "does not underperform")
_TICKER_RE = re.compile(r"\b([A-Z]{1,5})\b")
_PRICE_RE = re.compile(r"price\s*=\s*\$?([\d][\d,]*\.?\d*)", re.I)
_PARSE_STOP = {"COUNCIL", "VERDICT", "BUY", "SELL", "AVOID", "HOLD", "PASS", "DCF",
               "FV", "SPY", "QQQ", "NTM", "EPS", "FCF", "ROIC", "AI", "VS", "P", "E"}


def _parse_trading_claim(claim: str) -> dict:
    """Best-effort parse of a LEGACY free-text trading claim into structured
    resolution fields. Conservative by design: returns {} whenever the ticker OR the
    direction is ambiguous, so the resolver DEFERS rather than grading a guess. New
    predictions carry structured `resolve` metadata and never hit this path."""
    if not claim:
        return {}
    low = claim.lower()
    ticker = ""
    for m in _TICKER_RE.finditer(claim):
        cand = m.group(1)
        if cand in _PARSE_STOP:
            continue
        ticker = cand
        break
    if not ticker:
        return {}
    direction = ""
    if any(h in low for h in _AVOID_HINTS):
        direction = "avoid"
    elif any(h in low for h in _LONG_HINTS):
        direction = "long"
    if not direction:
        return {}
    out = {"ticker": ticker, "direction": direction, "benchmark": "SPY"}
    mp = _PRICE_RE.search(claim)
    if mp:
        try:
            out["entry_price"] = float(mp.group(1).replace(",", ""))
        except ValueError:
            pass
    return out


def resolve_due_trading_predictions(price_fn=None) -> dict:
    """Deterministically grade every ungraded trading_thesis_* prediction whose
    deadline has passed, by comparing the named ticker's return to its benchmark's
    over the called window. Uses structured `resolve` metadata when present (clean
    path) or a conservative parse of the claim (legacy). Defers -- no grade -- when it
    can't price or can't parse; NEVER fabricates. Idempotent (grade_prediction stamps
    graded=True). Returns {ok, resolved, deferred, graded:[...]}.

    price_fn(ticker)->float|None is injectable for testing; defaults to live Finviz."""
    pf = price_fn or _trading_price
    now = datetime.now(PACIFIC)
    resolved, deferred, details = 0, 0, []
    for e in _load_all():
        if e.get("graded"):
            continue
        dom = e.get("domain") or ""
        if dom not in _TRADING_DOMAINS and not dom.startswith("trading_"):
            continue
        try:
            dl = datetime.fromisoformat(e.get("deadline"))
            if dl.tzinfo is None:
                dl = dl.replace(tzinfo=PACIFIC)
        except Exception:
            continue
        if now < dl:
            continue   # not mature yet
        rv = e.get("resolve") or _parse_trading_claim(e.get("claim", ""))
        ticker = (rv.get("ticker") or "").upper()
        direction = (rv.get("direction") or "").lower()
        entry_price = rv.get("entry_price")
        if not ticker or direction not in ("long", "avoid", "hold") or not entry_price:
            deferred += 1
            continue
        price_now = pf(ticker)
        if not price_now or price_now <= 0:
            deferred += 1
            continue
        try:
            name_ret = price_now / float(entry_price) - 1.0
        except (TypeError, ValueError, ZeroDivisionError):
            deferred += 1
            continue
        bench = (rv.get("benchmark") or "SPY").upper()
        bench0 = rv.get("benchmark_price0")
        bench_now = pf(bench)
        if bench0 and bench_now and bench_now > 0:
            bench_ret = bench_now / float(bench0) - 1.0
            basis = f"vs {bench}"
        else:
            bench_ret = None
            basis = "absolute (no benchmark anchor)"
        ref = bench_ret if bench_ret is not None else 0.0
        if direction == "long":
            hit = name_ret > ref
        elif direction == "avoid":
            hit = name_ret < ref
        else:   # hold -> within +/-5pp of the benchmark counts as right
            hit = abs(name_ret - ref) <= 0.05
        ev = (f"DETERMINISTIC: {ticker} {name_ret*100:+.1f}% "
              + (f"vs {bench} {bench_ret*100:+.1f}% (alpha {(name_ret-bench_ret)*100:+.1f}pp) "
                 if bench_ret is not None else "(absolute) ")
              + f"over called window; direction={direction} -> {'HIT' if hit else 'MISS'}. {basis}.")
        r = grade_prediction(e["id"], hit=bool(hit), evidence=ev)
        if r.get("ok") and r.get("graded"):
            resolved += 1
            details.append({"id": e["id"], "ticker": ticker, "hit": bool(hit),
                            "name_ret_pct": round(name_ret * 100, 1),
                            "bench_ret_pct": (round(bench_ret * 100, 1)
                                              if bench_ret is not None else None)})
        else:
            deferred += 1
    return {"ok": True, "resolved": resolved, "deferred": deferred, "graded": details}


def resolve_trading_predictions() -> dict:
    """Tool surface: deterministically grade all matured trading-thesis predictions."""
    return resolve_due_trading_predictions()


def calibration_summary(since_days: int = 180) -> dict:
    """Aggregate per-domain {n, hits, hit_rate, confidence_avg} over the last
    `since_days`. Used by the critic conviction check, /whoami, and the
    extraction trigger."""
    try:
        days = int(since_days or 180)
    except (TypeError, ValueError):
        days = 180
    cutoff = (datetime.now(PACIFIC) - timedelta(days=days)).isoformat()
    by_domain = {}
    for e in _load_all():
        if (e.get("logged_at", "") or "") < cutoff:
            continue
        if not e.get("graded"):
            continue
        d = e.get("domain") or "unknown"
        slot = by_domain.setdefault(d, {"n": 0, "hits": 0, "conf_sum": 0, "pairs": []})
        slot["n"] += 1
        if e.get("hit"):
            slot["hits"] += 1
        conf = int(e.get("confidence_pct") or 0)
        slot["conf_sum"] += conf
        # (predicted probability in [0,1], realized outcome in {0,1}) — the raw material
        # for proper-scoring calibration metrics below.
        slot["pairs"].append((max(0.0, min(1.0, conf / 100.0)), 1.0 if e.get("hit") else 0.0))
    out_rows = {}
    all_pairs = []
    for d, s in by_domain.items():
        n = s["n"]
        hits = s["hits"]
        all_pairs.extend(s["pairs"])
        cal = _calibration_metrics(s["pairs"])
        out_rows[d] = {
            "n": n,
            "hits": hits,
            "miss": n - hits,
            "hit_rate": (hits / n) if n else 0.0,
            "confidence_avg": (s["conf_sum"] / n) if n else 0.0,
            # Proper-scoring calibration (2026-07-02): hit_rate alone can't tell a
            # well-calibrated 70%-confident domain from a recklessly-overconfident one.
            "brier": cal["brier"],                    # lower is better (0=perfect, 0.25=coinflip)
            "ece": cal["ece"],                        # expected calibration error (0=perfectly calibrated)
            "overconfidence": cal["overconfidence"],  # avg_conf - hit_rate (signed; >0 = overconfident)
            "debias_factor": cal["debias_factor"],    # multiply stated confidence by this to match reality
        }
    overall = _calibration_metrics(all_pairs)
    return {"ok": True, "since_days": days, "by_domain": out_rows,
            "calibration": {"n": len(all_pairs), **overall},
            "summary": ", ".join(
                f"{d}: n={r['n']} hr={r['hit_rate']:.0%} brier={r['brier']:.3f}"
                for d, r in out_rows.items()
            ) or "no graded predictions yet"}


def _calibration_metrics(pairs: list) -> dict:
    """Proper-scoring calibration from (predicted_prob, outcome) pairs.

    - brier: mean squared error of the probability forecast (0 perfect .. 1 worst; 0.25=coinflip).
    - ece:   expected calibration error over 10 equal-width confidence bins — the size-weighted
             average gap between stated confidence and realized frequency in each bin.
    - overconfidence: avg_confidence - avg_outcome (signed; positive = says more than it delivers).
    - debias_factor: a Platt-lite shrink — realized_rate / avg_confidence, clamped to [0.3, 1.0] —
             so a caller can scale an overconfident stated probability back toward the truth. 1.0
             when calibrated or under-confident; <1 when overconfident. Returns neutral 1.0 / None
             metrics on an empty set (never fabricates a score from no data)."""
    n = len(pairs)
    if not n:
        return {"brier": None, "ece": None, "overconfidence": None, "debias_factor": 1.0}
    brier = sum((p - o) ** 2 for p, o in pairs) / n
    avg_conf = sum(p for p, _ in pairs) / n
    avg_out = sum(o for _, o in pairs) / n
    # ECE over 10 bins.
    bins = [[] for _ in range(10)]
    for p, o in pairs:
        idx = min(9, int(p * 10))
        bins[idx].append((p, o))
    ece = 0.0
    for b in bins:
        if not b:
            continue
        bp = sum(p for p, _ in b) / len(b)
        bo = sum(o for _, o in b) / len(b)
        ece += (len(b) / n) * abs(bp - bo)
    debias = 1.0 if avg_conf <= 0 else max(0.3, min(1.0, avg_out / avg_conf))
    return {"brier": round(brier, 4), "ece": round(ece, 4),
            "overconfidence": round(avg_conf - avg_out, 4), "debias_factor": round(debias, 3)}


def _calibration_kelly_multiplier(domain: str) -> dict:
    """Return a 0.0-1.0 conviction-weight for a domain — used by callers that
    want to soften conviction language when the bot has no track record. Maps:
        n < 5         -> 0.3 (skeptical floor)
        hit_rate <60% -> 0.5
        60-75%        -> 0.85
        >75% & n >=10 -> 1.0
    ...then CAPS the result by the calibration ceiling (2026-07-02): hit_rate alone rewards a
    domain that is frequently right but chronically OVER-confident (says 90%, delivers 75%).
    debias_factor = realized/stated (clamped [0.3,1.0]) is exactly that ceiling — conviction may
    not exceed what calibration supports. Well-calibrated / under-confident domains have
    debias=1.0, so this is a no-op for them (fully backward compatible); only overconfident
    domains get shrunk toward the truth."""
    cs = calibration_summary(since_days=365)
    row = cs.get("by_domain", {}).get(domain)
    if not row or row["n"] < 5:
        return {"ok": True, "domain": domain, "n": (row["n"] if row else 0),
                "multiplier": 0.3, "reason": "n<5 — conviction not earned"}
    hr = row["hit_rate"]
    if hr < 0.60:
        base, why = 0.5, f"hit_rate {hr:.0%} below 60% floor"
    elif hr < 0.75:
        base, why = 0.85, f"hit_rate {hr:.0%} acceptable"
    elif row["n"] >= 10:
        base, why = 1.0, f"hit_rate {hr:.0%} earned conviction"
    else:
        base, why = 0.85, "high hit_rate but n<10 — provisional"
    # Calibration cap: conviction can't exceed realized/stated (debias_factor).
    debias = row.get("debias_factor", 1.0)
    if debias is None:
        debias = 1.0
    final = round(min(base, debias), 2)
    if final < base:
        why += (f"; capped {base:.2f}->{final:.2f} by calibration "
                f"(overconfident {row.get('overconfidence', 0):+.0%})")
    return {"ok": True, "domain": domain, "n": row["n"], "multiplier": final,
            "base_multiplier": base, "debias_factor": debias, "reason": why}


# ════════════════════════════════════════════════════════════════
# V5 — AUTO-LESSON EXTRACTION
# ════════════════════════════════════════════════════════════════

V5_EXTRACTION_PROMPT = """Three or more recent predictions in domain "{domain}" have failed in the last 30 days.
Look for the common pattern.

Misses:
{misses_block}

Find the COMMON FAILURE MODE. Not "we got unlucky" — a pattern Iron Mind can
encode as a rule. Examples of valid patterns:
  - "Predictions of 'customer will pay in 30 days' for customers with prior
    AR aging > 60 days have a 70% miss rate. Default to 60-day prediction."
  - "Predictions of 'hire will retain 30 days' for hires sourced through
    referrals from current crew miss 50% of the time. Default to 50%
    confidence regardless of interview signal."

Return ONLY this JSON:
{{
  "pattern": "<one sentence describing the failure pattern>",
  "evidence": "<one sentence summarizing the 3+ supporting cases>",
  "action": "<one sentence: the rule to encode>",
  "rule_kind": "default_lower_confidence|require_extra_evidence|refuse_prediction|surface_warning",
  "confidence": <0.0-1.0>
}}

The calling task auto-files this as a preference (origin='inferred') and the
nightly reflection prompts Alex to confirm/reject the rule before it gates
future predictions.
"""


def _format_misses_block(misses: list) -> str:
    lines = []
    for m in misses:
        lines.append(
            f"  - {m.get('logged_at','?')[:10]}: predicted {m.get('claim','')[:200]} "
            f"(confidence {m.get('confidence_pct','?')}%) about "
            f"{m.get('customer') or m.get('business') or '?'}; "
            f"reality: {m.get('evidence','')[:200]}"
        )
    return "\n".join(lines) if lines else "(none)"


def extract_lesson_from_misses(domain: str, misses_list=None) -> dict:
    """Run the V5 extractor when 3+ misses in `domain` have accumulated in
    trailing 30 days. Files the lesson via update_preference if confidence high
    enough. Returns {ok, fired, filed, pattern?, ...}."""
    if not domain:
        return {"ok": False, "error": "domain required"}
    misses = misses_list if misses_list is not None else _recent_misses(domain, 30)
    if len(misses) < 3:
        return {"ok": True, "fired": False,
                "reason": f"only {len(misses)} misses in trailing 30 days; threshold=3"}
    fn = _CALL_PRO or _CALL_LITE
    if fn is None:
        return {"ok": False, "fired": False, "error": "no LLM caller configured"}
    prompt = V5_EXTRACTION_PROMPT.format(
        domain=domain,
        misses_block=_format_misses_block(misses),
    )
    try:
        raw = fn(prompt, "", 1500)
    except TypeError:
        try:
            raw = fn(prompt, 1500)
        except Exception as ex:
            return {"ok": False, "fired": False, "error": f"LLM call failed: {ex}"}
    except Exception as ex:
        return {"ok": False, "fired": False, "error": f"LLM call failed: {ex}"}
    if not raw or not isinstance(raw, str):
        return {"ok": False, "fired": False, "error": "empty extractor reply"}
    cleaned = re.sub(r"```(?:json)?", "", raw).strip()
    s, e = cleaned.find("{"), cleaned.rfind("}") + 1
    if s < 0:
        return {"ok": False, "fired": False, "error": "no JSON in extractor output",
                "raw": cleaned[:400]}
    try:
        verdict = json.loads(cleaned[s:e])
    except json.JSONDecodeError as je:
        return {"ok": False, "fired": False, "error": f"JSON parse failed: {je}",
                "raw": cleaned[:400]}
    pattern = (verdict.get("pattern") or "").strip()
    action = (verdict.get("action") or "").strip()
    if not pattern or not action:
        return {"ok": True, "fired": True, "filed": False,
                "verdict": verdict, "reason": "missing pattern or action"}
    miss_ids = [m.get("id") for m in misses if m.get("id")][:8]
    ts_key = datetime.now(PACIFIC).strftime("%Y%m%d_%H%M%S")
    pref_key = f"{domain}_pattern_{ts_key}"
    lesson_text = f"{pattern} — Action: {action}"
    filed = False
    try:
        import iron_mind_preferences as PREFS
        # Per spec: confidence=0.8, origin='inferred', evidence=[miss_ids].
        r = PREFS.update_preference("lessons", pref_key, lesson_text,
                                    origin="graded_outcome", confidence=0.8,
                                    evidence=miss_ids, force=True)
        filed = bool(r.get("ok") and r.get("applied"))
    except Exception as ex:
        _LOG(f"[CAL] preference filing failed: {ex}")
    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("LESSON_AUTO_EXTRACTED", domain=domain, key=pref_key,
                         miss_count=len(misses), filed=filed)
    except Exception:
        pass
    return {"ok": True, "fired": True, "filed": filed, "domain": domain,
            "key": pref_key, "lesson_text": lesson_text,
            "verdict": verdict, "miss_ids": miss_ids}


# ════════════════════════════════════════════════════════════════
# CRITIC-SIDE ENFORCEMENT (V4)
# ════════════════════════════════════════════════════════════════

CONVICTION_PATTERNS = [
    re.compile(r"\bhigh\s+conviction\b", re.I),
    re.compile(r"\bthis\s+will\b", re.I),
    re.compile(r"\bconfident\s+that\b", re.I),
    re.compile(r"\btrust\s+me\b", re.I),
    re.compile(r"\bi\s+guarantee\b", re.I),
    re.compile(r"\bguarantee\s+that\b", re.I),
]


def detect_conviction_language(text: str) -> dict:
    """Return {hit, phrases} indicating whether the proposed reply contains
    conviction language the V4 critic check should evaluate."""
    if not text or not isinstance(text, str):
        return {"hit": False, "phrases": []}
    hits = []
    for pat in CONVICTION_PATTERNS:
        m = pat.search(text)
        if m:
            hits.append(m.group(0))
    return {"hit": bool(hits), "phrases": hits}


def critic_conviction_check(proposed_response: str,
                            inferred_domain: str = "") -> dict:
    """Used by iron_mind_agents.critic_audit. Returns:
        {reject: bool, reason: str?, calibration: dict?}

    If the response contains conviction language tied to a calibration domain
    AND the calibration has n<5 OR hit_rate<60%, the critic should reject."""
    detect = detect_conviction_language(proposed_response)
    if not detect["hit"]:
        return {"reject": False}
    # If a domain was named, consult its calibration.
    domain = inferred_domain or _infer_domain_from_text(proposed_response)
    if not domain:
        # Conviction language without a clear domain — leave the call to the
        # broader critic. Don't auto-reject just for "this will".
        return {"reject": False, "phrases": detect["phrases"], "domain": None}
    cs = calibration_summary(since_days=365)
    row = cs.get("by_domain", {}).get(domain)
    if not row:
        return {"reject": True,
                "reason": (f"conviction language ({detect['phrases']}) tied to "
                           f"domain '{domain}' but n=0 — no track record yet. "
                           "Soften to 'leaning' until calibrated."),
                "phrases": detect["phrases"], "domain": domain,
                "calibration": {"n": 0}}
    if row["n"] < 5:
        return {"reject": True,
                "reason": (f"conviction language ({detect['phrases']}) on "
                           f"domain '{domain}' but n={row['n']} (<5) — soften "
                           f"to 'leaning' until at least 5 graded predictions."),
                "phrases": detect["phrases"], "domain": domain,
                "calibration": row}
    if row["hit_rate"] < 0.60:
        return {"reject": True,
                "reason": (f"conviction language ({detect['phrases']}) on "
                           f"domain '{domain}' with n={row['n']} and "
                           f"hit_rate={row['hit_rate']:.0%} (<60%) — based on "
                           f"the historical record this is 'leaning' not "
                           f"'high conviction'."),
                "phrases": detect["phrases"], "domain": domain,
                "calibration": row}
    return {"reject": False, "phrases": detect["phrases"], "domain": domain,
            "calibration": row}


_DOMAIN_HINTS = [
    # Ordered list of (domain, hint_list). Longer / more specific hints come
    # first so 'pay on time' is classified as customer_paid_on_time before
    # 'on time' alone trips schedule_held_to_promise.
    ("customer_paid_on_time", ["pay on time", "paid on time", "pay in 30",
                                "balance due", "outstanding ar", "ar aging",
                                "paid", "payment", "invoice"]),
    ("estimate_close_rate", ["estimate close", "quote close", "bid will close",
                              "estimate", "quote", "bid", "proposal"]),
    ("hire_retained_90d", ["retain 90", "retained 90", "stays 90", "90-day retention"]),
    ("hire_retained_30d", ["retain 30", "retained 30", "stays 30", "30-day retention",
                            "new hire", "new crew", "onboard"]),
    ("vendor_delivered_on_spec", ["vendor", "supplier", "deliver on spec",
                                   "lead time", "on spec"]),
    ("project_margin_at_quote", ["margin", "gross profit", "labor cost", "job cost"]),
    ("schedule_held_to_promise", ["schedule", "deadline", "on time",
                                   "promise", "by friday"]),
    ("negotiated_price_held", ["price hold", "negotiate", "discount", "concession"]),
    ("scope_creep_realized", ["scope creep", "change order", "extra work"]),
]


def _infer_domain_from_text(text: str) -> str:
    """Best-effort domain inference from response text. Conservative — returns
    empty string when uncertain so the critic doesn't false-reject."""
    if not text: return ""
    low = text.lower()
    for d, hints in _DOMAIN_HINTS:
        for h in hints:
            if h in low:
                return d
    return ""


# ════════════════════════════════════════════════════════════════
# SCHEDULED-TASK PROMPT (V4)
# ════════════════════════════════════════════════════════════════

GRADING_TASK_NAME = "prediction_grading_sweep"
GRADING_TASK_TIME = "22:00"


# ════════════════════════════════════════════════════════════════
# BAYESIAN FORWARD MODEL (Gap #3 — Surgery 2026-05-16)
# Beta-Binomial posterior with 95% HDI credible interval.
# Purpose: turn backward-looking hit_rate into a forward probability
# estimate with uncertainty bounds, so the trading pre-execution gate
# can distinguish "80% on 50 trials" from "80% on 5 trials."
# ════════════════════════════════════════════════════════════════

def forecast_domain_accuracy(domain: str, since_days: int = 180) -> dict:
    """
    Bayesian Beta-Binomial forward model for a calibration domain.

    Uses a Beta(alpha=1+hits, beta=1+misses) posterior (uniform prior).
    Returns:
        domain, n, hits, misses, hit_rate_pct, mean_pct, hdi_low_pct,
        hdi_high_pct, confidence (LOW/MEDIUM/HIGH), interpretation

    Confidence tiers:
        LOW    — n < 5  : posterior is prior-dominated; wide HDI
        MEDIUM — 5 <= n < 20 : decent signal, still meaningful uncertainty
        HIGH   — n >= 20 : posterior tight; mean is reliable

    The 95% HDI is computed analytically via the beta quantile function
    using the incomplete beta function (pure Python, no scipy dependency).
    """
    if domain not in VALID_DOMAINS:
        return {"ok": False, "error": f"Unknown domain {domain!r}. Valid: {sorted(VALID_DOMAINS)}"}

    records = _load_all()
    cutoff = (datetime.now(PACIFIC) - timedelta(days=since_days)).isoformat()
    graded = [
        r for r in records
        if r.get("domain") == domain
        and r.get("graded")
        and r.get("outcome_known", True)   # graded record == outcome-known unless explicitly deferred (fixes historical rows that predate persistence -> forecaster was permanently blind, always LOW)
        and r.get("graded_at", "") >= cutoff
    ]

    n = len(graded)
    hits = sum(1 for r in graded if r.get("hit"))
    misses = n - hits

    # Beta(alpha, beta) posterior — uniform prior Beta(1,1)
    alpha = 1 + hits
    beta_param = 1 + misses

    # Mean of Beta distribution
    mean = alpha / (alpha + beta_param)

    # 95% HDI via beta quantile (numerical inversion using bisection)
    low_95 = _beta_quantile(0.025, alpha, beta_param)
    high_95 = _beta_quantile(0.975, alpha, beta_param)

    # Confidence tier
    if n < 5:
        confidence = "LOW"
        interpretation = (
            f"Too few graded predictions ({n}) to trust this forward estimate. "
            f"The {mean*100:.0f}% mean is heavily prior-dominated. "
            f"Block any trading decision that depends on this domain being reliable."
        )
    elif n < 20:
        confidence = "MEDIUM"
        interpretation = (
            f"{n} graded predictions, {hits} hits. "
            f"Forward estimate: {mean*100:.0f}% [{low_95*100:.0f}%–{high_95*100:.0f}% HDI]. "
            f"Usable but widen your uncertainty. "
            f"{'Above 60%: reasonable to proceed with caution.' if mean > 0.6 else 'Below 60%: this domain is underperforming.'}"
        )
    else:
        confidence = "HIGH"
        interpretation = (
            f"{n} graded predictions, {hits} hits ({mean*100:.0f}%). "
            f"95% HDI: [{low_95*100:.0f}%–{high_95*100:.0f}%]. "
            f"{'Strong track record — high-conviction language is earned.' if mean > 0.7 else 'Moderate track record — use measured confidence language.' if mean > 0.5 else 'This domain is poorly calibrated — audit your assumptions.'}"
        )

    return {
        "ok": True,
        "domain": domain,
        "since_days": since_days,
        "n": n,
        "hits": hits,
        "misses": misses,
        "hit_rate_pct": round(hits / n * 100, 1) if n > 0 else None,
        "mean_pct": round(mean * 100, 1),
        "hdi_low_pct": round(low_95 * 100, 1),
        "hdi_high_pct": round(high_95 * 100, 1),
        "confidence": confidence,
        "interpretation": interpretation,
    }


def _beta_quantile(p: float, alpha: float, beta: float,
                   tol: float = 1e-8, max_iter: int = 200) -> float:
    """Inverse CDF of Beta(alpha, beta) via bisection. Pure Python, no scipy."""
    if p <= 0.0:
        return 0.0
    if p >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(max_iter):
        mid = (lo + hi) / 2
        if _beta_cdf(mid, alpha, beta) < p:
            lo = mid
        else:
            hi = mid
        if hi - lo < tol:
            break
    return (lo + hi) / 2


def _beta_cdf(x: float, alpha: float, beta: float) -> float:
    """Regularized incomplete beta function I_x(a,b) via series expansion."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    # Use continued fraction for stability (Lentz's method simplified)
    # For x < (a+1)/(a+b+2) use direct series; else use symmetry relation
    if x < (alpha + 1.0) / (alpha + beta + 2.0):
        return _betainc_series(x, alpha, beta) / _beta_fn(alpha, beta)
    else:
        return 1.0 - _betainc_series(1.0 - x, beta, alpha) / _beta_fn(alpha, beta)


def _betainc_series(x: float, a: float, b: float,
                    max_terms: int = 300) -> float:
    """Incomplete beta integral via power series: sum_{n=0}^inf Gamma(a+b+n)/(Gamma(a+1+n)*n!) * x^(a+n)."""
    result = 0.0
    term = (x ** a) / a
    result = term
    for n in range(1, max_terms):
        term *= x * (a + b + n - 1.0) / (n * (a + n))
        result += term
        if abs(term) < 1e-12 * abs(result):
            break
    return result


def _beta_fn(a: float, b: float) -> float:
    """Beta function B(a,b) via log-gamma."""
    import math
    return math.exp(math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b))


def forecast_all_domains(since_days: int = 180) -> dict:
    """Run forecast_domain_accuracy across all domains. Returns a sorted
    summary — most reliable domains first (HIGH confidence, high mean)."""
    results = []
    for d in sorted(VALID_DOMAINS):
        r = forecast_domain_accuracy(d, since_days=since_days)
        if r.get("ok"):
            results.append(r)
    results.sort(key=lambda x: (
        {"HIGH": 0, "MEDIUM": 1, "LOW": 2}.get(x["confidence"], 3),
        -(x["mean_pct"] or 0)
    ))
    return {"ok": True, "since_days": since_days, "domains": results}


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

CALIBRATION_TOOL_IMPLS = {
    "log_prediction": log_prediction,
    "grade_prediction": grade_prediction,
    "calibration_summary": calibration_summary,
    "calibration_kelly_multiplier": _calibration_kelly_multiplier,
    "extract_lesson_from_misses": extract_lesson_from_misses,
    "forecast_domain_accuracy": forecast_domain_accuracy,
    "forecast_all_domains": forecast_all_domains,
    "resolve_trading_predictions": resolve_trading_predictions,
}

CALIBRATION_TOOL_SCHEMAS = [
    {"name": "log_prediction", "description": (
        "Log a prediction Iron Mind is making, for calibration tracking. Business outcomes "
        "(customer paying, estimate closing, hire retaining) OR a single-name TRADING thesis "
        "(domain trading_thesis_30d). For a trading thesis ALWAYS pass the structured fields "
        "ticker + direction (+ entry_price if you have a live quote) so it grades itself "
        "DETERMINISTICALLY vs its benchmark at the deadline with zero LLM -- direction='long' "
        "predicts it BEATS SPY, 'avoid' predicts it LAGS, 'hold' predicts it tracks. Without "
        "them the thesis falls back to a weaker absolute-return parse. domain must be a valid domain."),
     "parameters": {"type": "object", "properties": {
         "claim": {"type": "string"},
         "domain": {"type": "string", "enum": sorted(VALID_DOMAINS)},
         "deadline_days": {"type": "integer", "description": "Days from now until the prediction can be graded."},
         "confidence_pct": {"type": "integer", "description": "0-100."},
         "customer": {"type": "string"},
         "business": {"type": "string"},
         "ticker": {"type": "string", "description": "TRADING thesis only: the single ticker the call is about."},
         "direction": {"type": "string", "enum": ["long", "avoid", "hold"],
                       "description": "TRADING thesis only: long=beats SPY, avoid=lags SPY, hold=tracks SPY."},
         "entry_price": {"type": "number", "description": "TRADING thesis only: live price now (anchors the return). Omit to capture it automatically."},
         "benchmark": {"type": "string", "description": "TRADING thesis only: benchmark ticker (default SPY)."},
     }, "required": ["claim", "domain"]}},

    {"name": "grade_prediction", "description": "Mark a prediction hit/miss with evidence. Auto-fires the V5 lesson extractor on misses when 3+ misses in the same domain accumulate in trailing 30 days. Use outcome_known=false to defer when reality is still unclear.",
     "parameters": {"type": "object", "properties": {
         "pred_id": {"type": "string"},
         "hit": {"type": "boolean"},
         "evidence": {"type": "string"},
         "outcome_known": {"type": "boolean"},
     }, "required": ["pred_id"]}},

    {"name": "calibration_summary", "description": "Aggregate per-domain calibration over the last `since_days` (default 180). Returns {n, hits, miss, hit_rate, confidence_avg} per domain.",
     "parameters": {"type": "object", "properties": {
         "since_days": {"type": "integer"},
     }, "required": []}},

    {"name": "calibration_kelly_multiplier", "description": "Return a 0.0-1.0 conviction-weight for a domain. Used to soften 'high conviction' language when the bot has no track record (n<5 or hit_rate<60%).",
     "parameters": {"type": "object", "properties": {
         "domain": {"type": "string"},
     }, "required": ["domain"]}},

    {"name": "extract_lesson_from_misses", "description": "Run the V5 extraction on 3+ misses in the same domain within trailing 30 days. Auto-fires from grade_prediction on misses; you can also call it manually.",
     "parameters": {"type": "object", "properties": {
         "domain": {"type": "string"},
     }, "required": ["domain"]}},

    {"name": "forecast_domain_accuracy", "description": (
        "Bayesian Beta-Binomial forward model for a calibration domain. "
        "Returns mean forecast accuracy with 95% HDI credible interval and "
        "confidence tier (LOW/MEDIUM/HIGH based on sample size). "
        "Use before high-stakes decisions: confidence=LOW means 'I don't actually know if I'm right here.' "
        "The trading pre-execution gate reads this for trading_thesis_30d."
    ),
     "parameters": {"type": "object", "properties": {
         "domain": {"type": "string", "enum": sorted(VALID_DOMAINS),
                    "description": "The calibration domain to forecast."},
         "since_days": {"type": "integer",
                        "description": "Window of graded predictions to use (default 180)."},
     }, "required": ["domain"]}},

    {"name": "forecast_all_domains", "description": (
        "Run forecast_domain_accuracy across every calibration domain in one call. "
        "Returns a sorted list — HIGH confidence + high mean first. "
        "Use in daily_reflection to surface calibration health overview."
    ),
     "parameters": {"type": "object", "properties": {
         "since_days": {"type": "integer",
                        "description": "Window of graded predictions to use (default 180)."},
     }, "required": []}},

    {"name": "resolve_trading_predictions", "description": (
        "Deterministically grade every matured trading-thesis prediction (hit/miss vs "
        "its benchmark) with ZERO LLM — pure two-point return math off live prices. "
        "Runs automatically every day from the trader cycle; call it manually to force "
        "an immediate sweep. Defers (never fabricates) any prediction it can't price or "
        "parse. This is what keeps calibration_summary and the conviction critic current."
    ),
     "parameters": {"type": "object", "properties": {}, "required": []}},
]


if __name__ == "__main__":
    print(f"Tools: {len(CALIBRATION_TOOL_IMPLS)}")
    print(f"Task: {GRADING_TASK_NAME} @ {GRADING_TASK_TIME}")
    assert len(CALIBRATION_TOOL_IMPLS) == len(CALIBRATION_TOOL_SCHEMAS), (
        f"MISMATCH: {len(CALIBRATION_TOOL_IMPLS)} impls vs {len(CALIBRATION_TOOL_SCHEMAS)} schemas"
    )
    # Smoke test Bayesian forward model (no data → LOW confidence)
    r = forecast_domain_accuracy("trading_thesis_30d")
    print(f"forecast trading_thesis_30d: {r}")
    r2 = forecast_all_domains()
    print(f"forecast_all_domains: {r2['domains'][0]['domain']} @ {r2['domains'][0]['confidence']}")
