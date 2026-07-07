"""iron_mind_ops_oversight.py — the governance / oversight watcher over the ops agent.

Best-in-class gap #10 (a SEPARATE governance agent that watches for policy violations and
anomalous behavior) — the chief-of-surgery over the surgeon. Hermes Agent ships nothing
like this. It closes the loop: increment 3 RECORDS every action (audit trail), increment 4
GOVERNS what may auto-execute (autonomy tiers), and this increment WATCHES the record
against the policy and raises the alarm if reality ever diverges from the rails.

It is deterministic and read-only — it cross-references the audit trail (what the agent
DID) against the autonomy policy (what it was ALLOWED to do) and flags any contradiction.
Critically, it is the backstop that would CATCH a rail bypass: if a hard-locked money/
destructive class ever shows up auto-executed in the audit, that's a CRITICAL the watcher
surfaces immediately — defense in depth, because a single gate is one bug from failing open.
"""

from __future__ import annotations
from datetime import datetime, timezone, timedelta

import iron_mind_ops_audit as AUD
import iron_mind_ops_autonomy as AUT

# Sends per rolling window above which we flag a possible runaway (governance, not a hard
# limit — the autonomy gate + outbound gates are the hard limits; this is the watcher).
_SEND_ACTIONS = {"sms_sent", "invoice_sent", "email_drafted"}
_RATE_WINDOW_H = 1
_RATE_MAX = 25


def _parse_ts(ts: str):
    try:
        return datetime.fromisoformat(ts)
    except Exception:
        return None


def ops_oversight_scan(window_hours: int = 24) -> dict:
    """Read the audit trail over the window, cross-check each entry against the autonomy
    policy, and return governance anomalies by severity. ok=False if any CRITICAL/WARNING."""
    rows = AUD._load()
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(1, int(window_hours)))
    recent = []
    for r in rows:
        t = _parse_ts(r.get("ts", ""))
        if t is None or t >= cutoff:
            recent.append(r)

    anomalies = []

    # 1/2. RAIL INTEGRITY — the action the audit records must be consistent with what the
    # autonomy engine would have ALLOWED. An auto gate on a class that isn't AUTO (or is
    # hard-locked) means the rail was bypassed — the single most important thing to catch.
    for r in recent:
        ac = r.get("action", "")
        gate = r.get("gate", "")
        pol = AUT.policy(ac)
        eff = AUT.effective_tier(ac)
        if gate == "auto" and pol.get("hard_locked"):
            anomalies.append({"severity": "CRITICAL", "kind": "hard_locked_auto_executed",
                              "detail": f"{ac} is HARD-LOCKED ({pol.get('impact')}) but the audit shows gate=auto "
                                        f"at {r.get('ts')} — a money/destructive rail was bypassed. Investigate NOW."})
        elif gate == "auto" and eff != AUT.AUTO and ac != "uncatalogued":
            anomalies.append({"severity": "CRITICAL", "kind": "unauthorized_auto",
                              "detail": f"{ac} auto-executed at {r.get('ts')} but its effective tier is {eff} "
                                        f"(not AUTO and not operator-armed)."})

    # 3. blocked-but-ok contradiction — a blocked action can't have a real success outcome.
    for r in recent:
        if r.get("gate") == "blocked" and str(r.get("outcome", "")).lower().startswith("ok"):
            anomalies.append({"severity": "WARNING", "kind": "blocked_but_ok",
                              "detail": f"{r.get('action')} logged gate=blocked yet outcome ok at {r.get('ts')} "
                                        "— contradictory; check the caller."})

    # 4. uncatalogued drift — actions firing that aren't in the policy/vocab.
    n_uncat = sum(1 for r in recent if r.get("action") == "uncatalogued")
    if n_uncat:
        anomalies.append({"severity": "WARNING", "kind": "uncatalogued_actions",
                          "detail": f"{n_uncat} uncatalogued action(s) in the window — catalogue them in "
                                    "ops_audit.ACTIONS + ops_autonomy._POLICY so they're governed, not blind."})

    # 5. send-rate spike — possible runaway loop.
    hour_cut = now - timedelta(hours=_RATE_WINDOW_H)
    sends = [r for r in recent if r.get("action") in _SEND_ACTIONS
             and (_parse_ts(r.get("ts", "")) or cutoff) >= hour_cut]
    if len(sends) > _RATE_MAX:
        anomalies.append({"severity": "WARNING", "kind": "send_rate_spike",
                          "detail": f"{len(sends)} send-class actions in {_RATE_WINDOW_H}h (> {_RATE_MAX}) "
                                    "— possible runaway; verify intent."})

    crit = [a for a in anomalies if a["severity"] == "CRITICAL"]
    return {"ok": not anomalies, "window_hours": window_hours, "entries_scanned": len(recent),
            "critical": len(crit), "anomalies": anomalies,
            "summary": ("clean — actions match policy" if not anomalies
                        else f"{len(crit)} critical / {len(anomalies)-len(crit)} warning")}


def run_ops_oversight_watchdog() -> dict:
    """Deterministic scheduled entry (direct-fn, never the brain). Scans the last 24h;
    alerts Alex on any anomaly (CRITICAL gets a louder ping), silent NO_ACTION when clean."""
    rep = ops_oversight_scan(24)
    if rep["ok"]:
        return {"ok": True, "summary": "ops governance clean"}
    try:
        import iron_mind_v6 as _V6
        icon = "🚨" if rep["critical"] else "⚠️"
        lines = "\n".join(f"• [{a['severity']}] {a['kind']}: {a['detail']}" for a in rep["anomalies"][:8])
        _V6.tg_send(f"{icon} Ops governance watcher — {rep['summary']} (last 24h):\n{lines}",
                    tag="ops_oversight")
    except Exception:
        pass
    return {"ok": False, "error": f"ops governance anomalies: {rep['summary']}"}


OPS_OVERSIGHT_TOOL_IMPLS = {"ops_oversight_scan": ops_oversight_scan}
OPS_OVERSIGHT_TOOL_SCHEMAS = [{
    "name": "ops_oversight_scan",
    "description": ("Governance/oversight scan — cross-checks the ops audit trail against the "
                    "autonomy policy and flags violations: a hard-locked class that auto-executed "
                    "(CRITICAL — a money/destructive rail bypassed), an unauthorized auto, a "
                    "blocked-but-ok contradiction, uncatalogued-action drift, or a send-rate spike. "
                    "The separate watcher over the agent's own behavior — defense in depth beyond "
                    "the gate. Returns anomalies by severity."),
    "parameters": {"type": "object", "properties": {
        "window_hours": {"type": "integer", "description": "lookback window (default 24)"}
    }, "required": []}},
]


if __name__ == "__main__":
    import json
    print(json.dumps(ops_oversight_scan(24), indent=2))
