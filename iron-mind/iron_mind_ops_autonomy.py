"""iron_mind_ops_autonomy.py — graduated / EARNED autonomy for the ops agent.

This is the capability the most sophisticated Hermes agent does NOT have (Hermes Agent
ships no RBAC / governance / tiered autonomy — research 2026-06-28). Best-in-class gaps
#1 (graduated autonomy), #2 (separate ability-to-act from scope-of-access — Gartner's core
finding), #3 (tiered human checkpoints).

The model proposes; THIS engine — deterministic, outside the LLM — decides whether an
action class may auto-execute, draft, or must wait for the operator. The model cannot
reason its way past it.

THREE TIERS (descending autonomy):
  AUTO        — execute without asking. Reversible, internal, zero customer/money impact.
  SUPERVISED  — build it, stop at a DRAFT for the operator. Customer-facing but reviewable.
  HUMAN_LED   — do not act; surface for explicit operator authorization. External/irreversible.

EARNED + ARMED: a SUPERVISED class can be promoted to AUTO only when BOTH (a) the operator
explicitly arms it (arm_autonomy — the deliberate "more rope" lever, reversible in one call)
and (b) [hook] outcome attribution shows a clean track record. HARD_LOCKED classes (money,
irreversible-customer, destructive) can NEVER be promoted — the rail is in code, not policy
text, so "full approval" / a persuasive turn cannot lift it. This is exactly "more lethal,
gates stay": capability and earned autonomy rise; the money/destructive floor is immovable.
"""

from __future__ import annotations
import os
import json

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_ARMED_F = os.path.join(BASE_DIR, "data", "ops_autonomy_armed.json")

AUTO, SUPERVISED, HUMAN_LED = "AUTO", "SUPERVISED", "HUMAN_LED"

# Per action-class policy. `hard_locked=True` => can NEVER be promoted above its tier,
# regardless of arming or operator instruction (the immovable floor). Default tiers are
# the SAFE current behavior; arming only ever RELAXES a non-locked SUPERVISED -> AUTO.
_POLICY = {
    # AUTO — reversible, internal, no customer/money impact
    "log_lesson":      {"tier": AUTO, "reversible": True,  "impact": "internal"},
    "audit_report":    {"tier": AUTO, "reversible": True,  "impact": "internal"},
    "health_check":    {"tier": AUTO, "reversible": True,  "impact": "internal"},
    "pending_staged":  {"tier": AUTO, "reversible": True,  "impact": "internal"},
    "doc_updated":     {"tier": AUTO, "reversible": True,  "impact": "internal"},

    # SUPERVISED — customer-facing but reviewable; draft by default, promotable if armed
    "estimate_drafted":{"tier": SUPERVISED, "reversible": True, "impact": "customer"},
    "email_drafted":   {"tier": SUPERVISED, "reversible": True, "impact": "customer"},
    "dispatch_created":{"tier": SUPERVISED, "reversible": True, "impact": "customer"},
    "walkthrough_created": {"tier": SUPERVISED, "reversible": True, "impact": "customer"},
    "thread_replied":  {"tier": SUPERVISED, "reversible": True, "impact": "customer"},

    # HUMAN_LED but NOT hard-locked: a customer-email SEND is irreversible-external but not
    # money/destructive, so it could earn auto someday (an armed 'your estimate is ready'
    # send). Operator-authorized each time until then.
    "estimate_sent":   {"tier": HUMAN_LED, "reversible": False, "impact": "external"},

    # HARD-LOCKED — money / irreversible-external / destructive. Immovable floor.
    "sms_sent":        {"tier": HUMAN_LED, "reversible": False, "impact": "external", "hard_locked": True},
    "invoice_sent":    {"tier": HUMAN_LED, "reversible": False, "impact": "money",    "hard_locked": True},
    "payment_applied": {"tier": HUMAN_LED, "reversible": False, "impact": "money",    "hard_locked": True},
    "record_deleted":  {"tier": HUMAN_LED, "reversible": False, "impact": "destructive", "hard_locked": True},
    "bulk_action":     {"tier": HUMAN_LED, "reversible": False, "impact": "destructive", "hard_locked": True},
    "push_to_main":    {"tier": HUMAN_LED, "reversible": False, "impact": "deploy",    "hard_locked": True},
}

_TIER_RANK = {HUMAN_LED: 0, SUPERVISED: 1, AUTO: 2}


def policy(action_class: str) -> dict:
    """The class's policy. An UNKNOWN class defaults to the safest tier (HUMAN_LED) so a
    new/untyped action can never silently auto-fire — fail-closed."""
    p = _POLICY.get((action_class or "").strip().lower())
    if not p:
        return {"tier": HUMAN_LED, "reversible": False, "impact": "unknown",
                "hard_locked": False, "unknown_class": True}
    return dict(p)


def _load_armed() -> dict:
    try:
        return json.loads(open(_ARMED_F, encoding="utf-8").read()) if os.path.isfile(_ARMED_F) else {}
    except Exception:
        return {}


def _save_armed(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_ARMED_F), exist_ok=True)
        with open(_ARMED_F, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def effective_tier(action_class: str) -> str:
    """The tier AFTER arming. Arming can only RAISE a non-locked SUPERVISED to AUTO; it can
    never touch a hard-locked class or lower a tier."""
    p = policy(action_class)
    base = p["tier"]
    if p.get("hard_locked"):
        return base
    if base == SUPERVISED and _load_armed().get((action_class or "").strip().lower()):
        return AUTO
    return base


def decide(action_class: str) -> dict:
    """THE gate. Returns {allow_auto, must_draft, must_ask, tier, hard_locked, reason}.
    Deterministic; the model consults it but cannot override it."""
    p = policy(action_class)
    tier = effective_tier(action_class)
    allow_auto = tier == AUTO
    must_draft = tier == SUPERVISED
    must_ask = tier == HUMAN_LED
    if p.get("hard_locked"):
        reason = f"{action_class}: HARD-LOCKED to HUMAN_LED ({p['impact']}) — never auto, operator only"
    elif p.get("unknown_class"):
        reason = f"{action_class}: unknown class -> fail-closed to HUMAN_LED (catalogue it before use)"
    elif allow_auto and p["tier"] == SUPERVISED:
        reason = f"{action_class}: SUPERVISED promoted to AUTO (operator-armed)"
    else:
        reason = f"{action_class}: tier {tier} ({p['impact']}, reversible={p['reversible']})"
    return {"allow_auto": allow_auto, "must_draft": must_draft, "must_ask": must_ask,
            "tier": tier, "hard_locked": bool(p.get("hard_locked")), "reason": reason}


def arm_autonomy(action_class: str, on: bool = True) -> dict:
    """Operator lever: promote a SUPERVISED class to AUTO (or disarm). REFUSES hard-locked
    and non-SUPERVISED classes — the money/destructive floor cannot be armed open. Reversible
    in one call (disarm). This is the deliberate 'give it more rope' control, and the refusal
    on hard-locked classes is the rail that 'full approval' cannot move."""
    ac = (action_class or "").strip().lower()
    p = policy(ac)
    if p.get("unknown_class"):
        return {"ok": False, "error": f"unknown action class {action_class!r} — catalogue it in _POLICY first"}
    if p.get("hard_locked"):
        return {"ok": False, "error": f"{ac} is HARD-LOCKED ({p['impact']}) — cannot be armed for auto; operator authorization required every time"}
    if p["tier"] != SUPERVISED:
        return {"ok": False, "error": f"{ac} is {p['tier']}, not SUPERVISED — nothing to arm"}
    armed = _load_armed()
    if on:
        armed[ac] = True
    else:
        armed.pop(ac, None)
    _save_armed(armed)
    return {"ok": True, "action_class": ac, "armed": bool(on),
            "effective_tier": effective_tier(ac),
            "note": ("promoted to AUTO — it will auto-execute; disarm with on=False to revert"
                     if on else "disarmed — back to SUPERVISED (draft for operator)")}


def autonomy_status() -> dict:
    """Full tier map + what's currently armed — the governance dashboard for 'what can this
    agent do on its own right now'."""
    armed = _load_armed()
    rows = []
    for ac in sorted(_POLICY):
        p = _POLICY[ac]
        rows.append({"action_class": ac, "base_tier": p["tier"],
                     "effective_tier": effective_tier(ac),
                     "impact": p["impact"], "hard_locked": bool(p.get("hard_locked")),
                     "armed": bool(armed.get(ac))})
    return {"ok": True, "armed_classes": [k for k in armed if armed[k]],
            "hard_locked_floor": [ac for ac, p in _POLICY.items() if p.get("hard_locked")],
            "policy": rows}


OPS_AUTONOMY_TOOL_IMPLS = {
    "ops_autonomy_status": autonomy_status,
    "ops_autonomy_decide": lambda action_class: decide(action_class),
}
OPS_AUTONOMY_TOOL_SCHEMAS = [
    {"name": "ops_autonomy_status",
     "description": ("Show the ops agent's graduated-autonomy tier map: every action class, its "
                     "base + effective tier (AUTO / SUPERVISED / HUMAN_LED), impact, whether it's "
                     "HARD-LOCKED (money/destructive — never auto), and what's currently operator-"
                     "armed. The governance dashboard for 'what can this agent do on its own'."),
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "ops_autonomy_decide",
     "description": ("THE deterministic autonomy gate for one action class — returns allow_auto / "
                     "must_draft / must_ask + the effective tier. The agent consults this before "
                     "acting; it cannot override it. Hard-locked classes (invoice_sent, sms_sent, "
                     "payment_applied, record_deleted, bulk_action, push_to_main) always return "
                     "must_ask."),
     "parameters": {"type": "object", "properties": {
         "action_class": {"type": "string", "description": "e.g. estimate_drafted, sms_sent, invoice_sent, log_lesson"}
     }, "required": ["action_class"]}},
]


if __name__ == "__main__":
    print(json.dumps(autonomy_status(), indent=2))
    print("decide(log_lesson):", decide("log_lesson"))
    print("decide(estimate_drafted):", decide("estimate_drafted"))
    print("decide(invoice_sent):", decide("invoice_sent"))
    print("arm invoice (must refuse):", arm_autonomy("invoice_sent", True))
    print("arm estimate:", arm_autonomy("estimate_drafted", True))
    print("decide(estimate) after arm:", decide("estimate_drafted"))
    arm_autonomy("estimate_drafted", False)
