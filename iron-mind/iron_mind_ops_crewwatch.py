"""iron_mind_ops_crewwatch.py — crew-issue early-warning for the ops agent.

Alex's #1 pain: workers text HIM when something breaks (today: 3 of them). The agent should
catch that first. Crew texts land in crew_sms_inbox; this scans them, flags problem reports,
and CLUSTERS them — because when 2+ crew report the same thing, it's a BUG, not a one-off, and
that's the signal that should reach Alex as one triaged alert ("3 crew hit the timecard — likely
a bug") instead of three separate fire-drills.

Read-only over crew_sms_inbox (in-process Supabase). Detection + triage + clustering; it does
NOT auto-fix (crew-app code is a prod deploy = Alex's one-tap, same line as the timecard fix).
This is the 'be on the lookout for bugs' half — surfaces the problem the moment crew report it.
"""

from __future__ import annotations
import os
import re
import json
from datetime import datetime, timezone, timedelta

_SEEN_F = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "crew_issue_seen.json")

# Problem-language: a crew text that signals something is broken (vs "running late" / "done").
_ISSUE_TOKENS = (
    "can't", "cant", "cannot", "won't", "wont", "not work", "doesn't", "doesnt", "isn't work",
    "broken", "error", "issue", "problem", "frozen", "freeze", "stuck", "crash", "glitch",
    "bug", "unable", "fail", "won't let", "wont let", "not load", "not open", "blank", "spinning",
    "down", "not showing", "missing", "help",
)
# Feature buckets so reports about the same thing cluster (timecard, photos, login, etc.).
_FEATURE_BUCKETS = {
    "timecard": ("timecard", "time card", "hours", "clock", "punch", "payroll"),
    "login": ("login", "log in", "password", "sign in", "signin", "access", "locked out"),
    "photos": ("photo", "picture", "image", "upload", "camera"),
    "jobs": ("job", "schedule", "address", "dispatch", "site", "calendar"),
    "signoff": ("sign", "sign-off", "signoff", "complete", "wo", "work order"),
    "app": ("app", "loading", "blank", "spinning", "crash", "freeze"),
}


def _supa():
    import iron_mind_supabase as S
    return S


def _bucket(body: str) -> str:
    b = (body or "").lower()
    for name, toks in _FEATURE_BUCKETS.items():
        if any(t in b for t in toks):
            return name
    return "other"


def _is_issue(body: str) -> bool:
    b = (body or "").lower()
    return any(t in b for t in _ISSUE_TOKENS)


def ops_crew_issue_scan(hours: int = 24) -> dict:
    """Scan recent crew texts for problem reports, cluster by feature. Returns {ok, issues[],
    clusters[], summary}. A cluster (>=2 distinct crew on one feature) = likely a real bug."""
    try:
        S = _supa()
    except Exception as e:
        return {"ok": False, "error": f"data layer unavailable: {str(e)[:120]}"}
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat()
    try:
        r = S.supa_get("crew_sms_inbox",
                       filter=f"created_at=gte.{cutoff}",
                       select="id,created_at,from_number,body,status")
        rows = r.get("rows") if isinstance(r, dict) else (r if isinstance(r, list) else [])
        if isinstance(r, dict) and not r.get("ok") and not rows:
            return {"ok": False, "error": r.get("error") or "crew_sms_inbox read failed"}
    except Exception as e:
        return {"ok": False, "error": f"crew_sms_inbox read: {str(e)[:120]}"}

    issues = []
    for row in rows or []:
        if _is_issue(row.get("body", "")):
            issues.append({"id": row.get("id"), "from": row.get("from_number"),
                           "body": (row.get("body") or "")[:200], "at": row.get("created_at"),
                           "feature": _bucket(row.get("body", ""))})

    # Cluster: same feature reported by >=2 DISTINCT crew numbers = systemic, likely a bug.
    by_feature = {}
    for i in issues:
        by_feature.setdefault(i["feature"], []).append(i)
    clusters = []
    for feat, items in by_feature.items():
        senders = {i["from"] for i in items}
        if feat != "other" and len(senders) >= 2:
            clusters.append({"feature": feat, "crew_count": len(senders), "reports": len(items),
                             "severity": "CRITICAL",
                             "detail": f"{len(senders)} different crew reported '{feat}' issues "
                                       f"({len(items)} texts) — likely a BUG, not a one-off. Investigate the {feat} flow."})

    return {"ok": True, "window_hours": hours, "total_issues": len(issues),
            "clusters": clusters, "issues": issues,
            "summary": ("no crew issues reported" if not issues
                        else f"{len(issues)} crew issue report(s)"
                             + (f", {len(clusters)} look systemic (likely bug)" if clusters else ""))}


def _err_sig(message: str) -> str:
    """Normalize a JS error to a cluster key: strip urls/numbers so the same crash from
    different lines/users groups together."""
    m = (message or "").lower()
    m = re.sub(r"https?://\S+", "", m)
    m = re.sub(r"\d+", "", m)
    m = re.sub(r"\s+", " ", m).strip()
    return m[:80]


def ops_crew_error_scan(hours: int = 24, min_cluster: int = 3) -> dict:
    """Read crew_client_errors (front-end crashes auto-reported by the crew PWA) and cluster by
    error signature. A signature recurring >= min_cluster times in the window = a live bug
    crew are hitting RIGHT NOW (before they even text). Returns {ok, total, clusters[]}. Fail-
    soft if the table isn't migrated yet (returns ok:True, empty)."""
    try:
        S = _supa()
    except Exception as e:
        return {"ok": False, "error": f"data layer unavailable: {str(e)[:120]}"}
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))).isoformat()
    try:
        r = S.supa_get("crew_client_errors",
                       filter=f"created_at=gte.{cutoff}&status=eq.new",
                       select="id,created_at,message,url")
        rows = r.get("rows") if isinstance(r, dict) else (r if isinstance(r, list) else [])
    except Exception:
        # table not migrated yet / read miss -> not an error, just no data
        return {"ok": True, "total_errors": 0, "clusters": [], "summary": "no client errors (or table pending migration)"}

    sigs = {}
    for row in rows or []:
        sig = _err_sig(row.get("message", ""))
        if not sig:
            continue
        s = sigs.setdefault(sig, {"sig": sig, "count": 0, "sample": row.get("message", "")[:160],
                                  "url": row.get("url", ""), "ids": []})
        s["count"] += 1
        s["ids"].append(row.get("id"))
    clusters = [s for s in sigs.values() if s["count"] >= min_cluster]
    clusters.sort(key=lambda s: s["count"], reverse=True)
    return {"ok": True, "total_errors": len(rows or []), "clusters": clusters,
            "summary": ("no recurring client crashes" if not clusters
                        else f"{len(clusters)} recurring crash signature(s) crew are hitting now")}


def _load_seen() -> set:
    try:
        return set(json.loads(open(_SEEN_F, encoding="utf-8").read())) if os.path.isfile(_SEEN_F) else set()
    except Exception:
        return set()


def _save_seen(ids: set) -> None:
    try:
        os.makedirs(os.path.dirname(_SEEN_F), exist_ok=True)
        json.dump(sorted(ids)[-500:], open(_SEEN_F, "w", encoding="utf-8"))
    except Exception:
        pass


def run_ops_crew_issue_watchdog() -> dict:
    """Deterministic direct-fn (runs a few times/day). Surfaces NEW crew issue reports to Alex —
    a cluster (likely bug) pings loud; isolated reports ping once each. Dedup by message id so a
    text is surfaced once. Silent when nothing new."""
    rep = ops_crew_issue_scan(24)
    if not rep.get("ok"):
        return {"ok": False, "error": f"crew watch read failed: {rep.get('error')}"}
    seen = _load_seen()
    new = [i for i in rep["issues"] if str(i.get("id")) not in seen]
    if not new:
        return {"ok": True, "summary": "no new crew issues"}
    new_clusters = [c for c in rep["clusters"]]   # clusters always re-surface while active
    try:
        import iron_mind_v6 as _V6
        if new_clusters:
            cl = "\n".join(f"• 🚨 {c['detail']}" for c in new_clusters)
            _V6.tg_send(f"🛠️ Crew issue watch — {len(new)} new report(s), {len(new_clusters)} look like a BUG:\n{cl}\n"
                        f"(I caught these from the crew inbox so you don't have to field them. Want me to "
                        f"diagnose + draft a fix?)", tag="crew_issue_cluster")
        else:
            lines = "\n".join(f"• {i['from']}: \"{i['body'][:90]}\" [{i['feature']}]" for i in new[:6])
            _V6.tg_send(f"🛠️ Crew issue watch — {len(new)} new report(s):\n{lines}", tag="crew_issue")
    except Exception:
        pass
    _save_seen(seen | {str(i.get("id")) for i in new})
    return {"ok": False, "error": rep["summary"]}


def run_ops_crew_error_watchdog() -> dict:
    """Deterministic direct-fn. Surfaces NEW recurring crew-PWA crash clusters (from the crash
    reporter) to Alex — caught the instant crew hit them, before they text. Dedup by signature.
    Silent when nothing new."""
    rep = ops_crew_error_scan(24)
    if not rep.get("ok") or not rep.get("clusters"):
        return {"ok": True, "summary": rep.get("summary", "no client crashes")}
    seen = _load_seen()
    new = [c for c in rep["clusters"] if ("err:" + c["sig"]) not in seen]
    if not new:
        return {"ok": True, "summary": "no new crash clusters"}
    try:
        import iron_mind_v6 as _V6
        lines = "\n".join(f"• 🐞 {c['count']}× \"{c['sample'][:90]}\"" + (f"  ({c['url']})" if c.get('url') else "")
                          for c in new[:6])
        _V6.tg_send(f"🐞 Crew app crash watch — {len(new)} recurring crash(es) crew are hitting NOW "
                    f"(caught before they texted):\n{lines}\n(Want me to diagnose + draft a fix?)",
                    tag="crew_crash_cluster")
    except Exception:
        pass
    _save_seen(seen | {("err:" + c["sig"]) for c in new})
    return {"ok": False, "error": rep["summary"]}


OPS_CREWWATCH_TOOL_IMPLS = {"ops_crew_issues": ops_crew_issue_scan, "ops_crew_errors": ops_crew_error_scan}
OPS_CREWWATCH_TOOL_SCHEMAS = [{
    "name": "ops_crew_issues",
    "description": ("Scan recent crew texts (crew_sms_inbox) for problem reports and CLUSTER them: "
                    "when 2+ different crew report the same feature (timecard/login/photos/jobs/app), "
                    "it's flagged CRITICAL as a likely bug, not a one-off. The 'catch crew issues "
                    "before they become a fire drill' tool — read-only triage; fixing the crew app "
                    "is a separate gated deploy. Use to answer 'is anything breaking for the crew'."),
    "parameters": {"type": "object", "properties": {
        "hours": {"type": "integer", "description": "lookback window (default 24)"}
    }, "required": []}},
    {"name": "ops_crew_errors",
     "description": ("Read + cluster front-end crashes auto-reported by the crew PWA "
                     "(crew_client_errors). A signature recurring 3+ times = a live bug crew are "
                     "hitting RIGHT NOW, caught before they text. Read-only; fixing the crew app is "
                     "a gated deploy. Use to answer 'is the crew app crashing on anyone'."),
     "parameters": {"type": "object", "properties": {
         "hours": {"type": "integer", "description": "lookback window (default 24)"},
         "min_cluster": {"type": "integer", "description": "min occurrences to flag a cluster (default 3)"},
     }, "required": []}},
]


if __name__ == "__main__":
    import json as _j
    print(_j.dumps(ops_crew_issue_scan(24), indent=2, default=str))
