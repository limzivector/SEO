"""iron_mind_ops_audit.py — append-only action audit trail for the ops agent.

Best-in-class gap #10 (governance/audit) — Iron Mind already has this on the trading side
(iron_mind_safety append-only audit); ops had nothing. Every consequential ops action
(send, dispatch, estimate/invoice build, draft, lesson) writes one immutable line: what,
which brand/target, the gate status (draft / auto / operator-authorized), the outcome, and
when. This is BOTH the governance record a high-access agent must keep AND the substrate the
outcome-attribution + graduated-autonomy increments build on (you can't earn auto-send
trust without a measured history of what you did and how it landed).

Append-only by design: write_audit only ever appends; there is no edit/delete (an audit you
can rewrite isn't an audit). Fail-soft: a logging failure never breaks the action it records.
"""

from __future__ import annotations
import os
import json
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_AUDIT_F = os.path.join(BASE_DIR, "data", "ops_audit.jsonl")

# Controlled vocabulary — like iron_mind_safety, refuse unknown actions so the trail stays
# queryable and a typo can't create a phantom category. Extend deliberately.
ACTIONS = {
    "sms_sent", "email_drafted", "estimate_built", "estimate_drafted", "estimate_sent",
    "invoice_built", "invoice_drafted", "dispatch_created", "walkthrough_created",
    "thread_replied", "lesson_logged", "doc_updated", "pending_staged",
    # HARD-LOCKED classes (mirror iron_mind_ops_autonomy hard_locked floor). These should
    # never normally be audited, but the vocab MUST recognize them so that if one ever IS
    # recorded (a bug/bypass), it lands as ITSELF — not "uncatalogued" — and the oversight
    # watcher's rail-bypass CRITICAL check can catch it. Keep this set in sync with the
    # autonomy policy's hard_locked entries (verification sweep 2026-06-28 caught the drift).
    "invoice_sent", "payment_applied", "record_deleted", "bulk_action", "push_to_main",
}
# Gate status records HOW the action was authorized — the governance-critical field.
GATES = {"auto", "draft", "operator_authorized", "scheduled_task", "blocked"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_audit(action: str, *, brand: str = "", target: str = "", gate: str = "draft",
                outcome: str = "ok", detail: str = "", actor: str = "ops_agent") -> dict:
    """Append one immutable audit line. Returns {ok, id}. NEVER raises into the caller —
    an audit failure must not break the action being audited."""
    a = (action or "").strip().lower()
    if a not in ACTIONS:
        # Don't drop it — record it as an explicit anomaly so the trail is honest about
        # an uncatalogued action rather than silently losing it.
        detail = f"[uncatalogued action {action!r}] {detail}"
        a = "uncatalogued"
    g = (gate or "").strip().lower()
    if g not in GATES:
        g = "draft"
    entry = {
        "ts": _now(), "action": a, "brand": (brand or "").lower(), "target": str(target)[:200],
        "gate": g, "outcome": str(outcome)[:80], "detail": str(detail)[:400], "actor": actor,
    }
    try:
        os.makedirs(os.path.dirname(_AUDIT_F), exist_ok=True)
        with open(_AUDIT_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return {"ok": True, "id": entry["ts"]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:120]}


def _load(limit: int = 0) -> list:
    out = []
    try:
        with open(_AUDIT_F, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
    except FileNotFoundError:
        return []
    return out[-limit:] if limit else out


def ops_audit_report(limit: int = 30, action: str = "", brand: str = "",
                     gate: str = "") -> dict:
    """Query the ops action audit trail — the governance/oversight surface ('what has the
    ops agent actually done, and how was each action authorized'). Filter by action, brand,
    or gate. Returns recent entries newest-first + a per-gate tally so an anomaly (e.g. an
    'auto' send that should have been a draft) is visible at a glance."""
    rows = _load()
    a, b, g = action.strip().lower(), brand.strip().lower(), gate.strip().lower()
    if a:
        rows = [r for r in rows if r.get("action") == a]
    if b:
        rows = [r for r in rows if r.get("brand") == b]
    if g:
        rows = [r for r in rows if r.get("gate") == g]
    from collections import Counter
    tally = Counter(r.get("gate") for r in rows)
    recent = list(reversed(rows))[:max(1, int(limit))]
    return {"ok": True, "total": len(rows), "by_gate": dict(tally), "recent": recent}


OPS_AUDIT_TOOL_IMPLS = {"ops_audit_report": ops_audit_report}
OPS_AUDIT_TOOL_SCHEMAS = [{
    "name": "ops_audit_report",
    "description": ("Read the ops agent's append-only ACTION AUDIT TRAIL — every send / "
                    "dispatch / estimate / invoice / draft it has taken, with the gate status "
                    "(auto / draft / operator_authorized / scheduled_task / blocked) and outcome. "
                    "The governance surface: answers 'what has the agent done and how was each "
                    "action authorized'. Filter by action/brand/gate. A per-gate tally surfaces "
                    "anomalies (e.g. an auto-send that should have been draft-gated)."),
    "parameters": {"type": "object", "properties": {
        "limit": {"type": "integer", "description": "max recent entries (default 30)"},
        "action": {"type": "string", "description": "filter by action, e.g. 'sms_sent', 'invoice_built'"},
        "brand": {"type": "string", "description": "filter by brand: vector / bmg"},
        "gate": {"type": "string", "description": "filter by gate: auto / draft / operator_authorized / scheduled_task / blocked"},
    }, "required": []}},
]


if __name__ == "__main__":
    print(write_audit("sms_sent", brand="vector", target="+1555...", gate="operator_authorized",
                      outcome="sid SM123", detail="lead first-touch"))
    print(json.dumps(ops_audit_report(limit=5), indent=2))
