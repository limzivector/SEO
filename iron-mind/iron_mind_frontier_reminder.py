"""iron_mind_frontier_reminder.py — the "build gap #2 when the ledger is ready" monitor.

A MONITOR, not a tuner. Frontier gap #2 (the held-out-gated self-tuning loop, design in
memory project_frontier_gap_program) is deliberately NOT built yet: as of 2026-07-04 the
forward ledger had only ~3 resolved outcomes — tuning on that is learning from noise. This
runs weekly, stays SILENT until the ledger has enough RESOLVED outcomes for honest held-out
validation, then pings Alex ONCE that #2 is buildable. It never tunes, never touches money
logic — it only watches the data and surfaces readiness. Deterministic; safe to run anytime.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA = os.path.join(_DIR, "data")
_STATE = os.path.join(_DATA, "frontier_gap2_reminder.json")   # dedup: ping once

# Don't even check before this — the ledger physically can't have matured earlier
# (aligns with the autonomy-graduation window, project_autonomy_graduation_ledger).
_EARLIEST_ISO = "2026-09-15"
# Rough minimum RESOLVED outcomes per feeding bucket for an honest held-out fit (>=2 folds).
_MIN_RESOLVED = 50


def _load(path) -> list:
    rows = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return rows


def resolved_counts() -> dict:
    """Count MATURED/scored outcomes per ledger (not just logged rows)."""
    cal = _load(os.path.join(_DATA, "calibration.jsonl"))
    att = _load(os.path.join(_DATA, "attribution.jsonl"))
    go = _load(os.path.join(_DATA, "grade_outcomes.jsonl"))
    return {
        "calibration": sum(1 for r in cal if r.get("graded") or r.get("hit") is not None),
        "attribution": sum(1 for r in att if r.get("scored") is True),
        "grade_outcomes": sum(1 for r in go if r.get("scored") is True),
    }


def _already_pinged() -> bool:
    try:
        with open(_STATE, encoding="utf-8") as f:
            return bool(json.load(f).get("pinged"))
    except Exception:
        return False


def _mark_pinged(counts: dict) -> None:
    try:
        os.makedirs(_DATA, exist_ok=True)
        with open(_STATE, "w", encoding="utf-8") as f:
            json.dump({"pinged": True, "counts": counts,
                       "at": datetime.now(timezone.utc).isoformat()}, f)
    except Exception:
        pass


def _ping(text: str) -> bool:
    """Direct Telegram send on the ops bot (falls back to any configured bot token).
    Env-based so it works in any process; never routed through a filter."""
    try:
        import urllib.parse
        import urllib.request
        token = (os.environ.get("TG_OPERATIONS_TOKEN")
                 or os.environ.get("TG_BOT_TOKEN") or "").strip()
        chats = sorted({int(x) for x in (os.environ.get("TG_ALLOWED_USER_IDS") or "").replace(",", " ").split()
                        if x.strip().isdigit()})
        if not token or not chats:
            return False
        data = urllib.parse.urlencode({"chat_id": chats[0], "text": text,
                                       "disable_web_page_preview": "true"}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 200
    except Exception:
        return False


def run_frontier_gap2_reminder() -> dict:
    """Scheduled entry (weekly). Silent until the ledger matures; pings Alex ONCE when the
    #2 self-tuning loop is buildable. Never builds or tunes anything."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if today < _EARLIEST_ISO:
        return {"ok": True, "action": "none", "note": "before check window"}
    if _already_pinged():
        return {"ok": True, "action": "none", "note": "already surfaced"}
    counts = resolved_counts()
    # The two buckets that feed Phase-1 calibration (stated prob -> realized, and grades).
    ready = counts["calibration"] >= _MIN_RESOLVED and counts["grade_outcomes"] >= _MIN_RESOLVED
    if not ready:
        return {"ok": True, "action": "none", "note": "still data-gated", "counts": counts}
    msg = ("🧠 Frontier gap #2 is now BUILDABLE — the forward ledger matured "
           f"(resolved: calibration {counts['calibration']}, grades {counts['grade_outcomes']}, "
           f"attribution {counts['attribution']}). Want me to build Phase 1 — held-out-gated "
           "probability calibration (isotonic map, ≥2-fold Brier gate, feeds the sizer, "
           "auto-revert on degrade)? Full design in memory project_frontier_gap_program. "
           "Module reweighting + doctrine tweaks stay two-key.")
    _ping(msg)
    _mark_pinged(counts)
    return {"ok": True, "action": "pinged", "counts": counts}
