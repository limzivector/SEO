"""iron_mind_provision.py — the NEED-ACQUISITION pipeline for both agents.

Alex's mandate (2026-06-28): "if they ever need anything they have to be able to get it."
This makes that true WITHOUT ungating the floor that would turn the best agent into the most
dangerous one. The agents are never STUCK for lack of a resource:

  • SAFE plane (reversible, no new attack surface, no creds/money/security): the agent takes
    it instantly — retry, more time/compute, re-warm a feed, read its own data, scratch space.
    request_resource() acknowledges + logs it; the agent proceeds.
  • SENSITIVE floor (credential / api_key / secret / money / install new code / external
    fetch+exec / security setting / delete data / access grant / new integration): the agent
    is NOT blocked — it files an instant, audited REQUEST that pings Alex, who grants in one
    tap. The need is met; the agent just can't unilaterally do the one class of thing that, on
    a bug or a prompt-injection, could drain the accounts or leak the keys.

This is shared by both agents (ops + iron_mind). It is the literal "they can get anything
they need" — done as the best agent (trustworthy, injection-proof), not the worst (ungated).
Grant/deny is operator-only (turn_origin user_chat, read directly — a scheduled/agent loop
can NEVER self-grant). Everything is audited.
"""

from __future__ import annotations
import os
import json
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_NEEDS_F = os.path.join(BASE_DIR, "data", "agent_needs.json")

# SAFE plane — the agent self-serves; no human in the loop. Reversible, adds no attack
# surface, touches no credential / money / security / external code.
SAFE_KINDS = {
    "retry", "more_time", "more_compute", "rewarm_feed", "read_own_data",
    "clear_cache", "scratch_space", "reschedule",
}
# SENSITIVE floor — never self-served; always an operator-granted request. Each of these is
# a way an ungated agent could be turned into a weapon (supply-chain, exfil, drain, wipe).
SENSITIVE_KINDS = {
    "credential", "api_key", "secret", "money", "spend", "install_dependency",
    "external_fetch_exec", "setting_change", "security_change", "delete_data",
    "access_grant", "new_integration", "real_account",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load() -> list:
    try:
        return (json.load(open(_NEEDS_F, encoding="utf-8")) or {}).get("needs", [])
    except Exception:
        return []


def _save(needs: list) -> None:
    try:
        os.makedirs(os.path.dirname(_NEEDS_F), exist_ok=True)
        json.dump({"needs": needs}, open(_NEEDS_F, "w", encoding="utf-8"), indent=2)
    except Exception:
        pass


def _audit(agent: str, kind: str, status: str, detail: str) -> None:
    """Best-effort: log to the ops audit if the requester is the ops agent (fail-soft)."""
    try:
        import iron_mind_ops_audit as A
        A.write_audit("pending_staged", brand="", gate="operator_authorized" if status == "granted" else "draft",
                      outcome=status, detail=f"need:{kind} [{agent}] {detail}"[:120])
    except Exception:
        pass


def _tg(msg: str, tag: str) -> None:
    try:
        import iron_mind_v6 as _V6
        _V6.tg_send(msg, tag=tag)
    except Exception:
        pass


def request_resource(kind: str, detail: str = "", agent: str = "ops",
                     urgency: str = "normal") -> dict:
    """The agent calls this whenever it needs a resource it doesn't already have. SAFE kinds
    are acknowledged for immediate self-serve; SENSITIVE kinds are filed as an audited request
    that pings Alex for a one-tap grant. The agent is NEVER hard-blocked — it always gets a
    path to the resource. Returns {ok, self_serve|pending, ...}."""
    k = (kind or "").strip().lower()
    d = (detail or "").strip()
    if k in SAFE_KINDS:
        _audit(agent, k, "self_serve", d)
        return {"ok": True, "self_serve": True, "kind": k,
                "note": f"SAFE resource '{k}' — proceed and take it (reversible, no new surface). "
                        "No operator grant needed."}
    if k not in SENSITIVE_KINDS:
        # Unknown need -> fail SAFE: treat as sensitive (operator decides), never auto-grant.
        k_known = False
    else:
        k_known = True

    needs = _load()
    nid = f"need-{len(needs)+1}-{_now()}"
    entry = {"id": nid, "ts": _now(), "agent": agent, "kind": k, "detail": d,
             "urgency": urgency, "status": "pending",
             "classified": "sensitive" if k_known else "unknown->sensitive"}
    needs.append(entry)
    _save(needs)
    _audit(agent, k, "requested", d)
    _tg(f"🔑 {agent} needs something (one-tap grant): [{k}] {d or '(no detail)'} "
        f"— urgency {urgency}. Approve with grant_need('{nid}') or deny_need('{nid}').",
        tag="agent_need")
    return {"ok": True, "self_serve": False, "pending": True, "need_id": nid,
            "kind": k, "note": ("SENSITIVE resource — filed for operator grant; you are NOT "
                                "blocked, Alex will grant in one tap. Continue other work; this "
                                "need will be fulfilled once granted.")}


def pending_needs(agent: str = "") -> dict:
    """What the agents currently need from Alex (open requests) — the one-tap inbox."""
    needs = [n for n in _load() if n.get("status") == "pending"]
    if agent:
        needs = [n for n in needs if n.get("agent") == agent]
    return {"ok": True, "count": len(needs), "needs": needs}


def _resolve(need_id: str, status: str, note: str) -> dict:
    # OPERATOR-ONLY: grant/deny require a real user_chat turn read DIRECTLY — no agent/
    # scheduled loop can self-grant a sensitive resource (the rail behind the rail).
    try:
        import iron_mind_outbound_gate as _OG
        if _OG.get_turn_origin() != "user_chat":
            return {"ok": False, "error": "grant/deny is operator-only (needs a user_chat turn) "
                                          "— an agent or scheduled loop cannot self-grant a sensitive resource"}
    except Exception:
        return {"ok": False, "error": "outbound gate unavailable — refusing to resolve a need fail-closed"}
    needs = _load()
    hit = None
    for n in needs:
        if n.get("id") == need_id:
            hit = n
            break
    if not hit:
        return {"ok": False, "error": f"need {need_id!r} not found"}
    if hit["status"] != "pending":
        return {"ok": False, "error": f"need already {hit['status']}"}
    hit["status"] = status
    hit["resolved_at"] = _now()
    if note:
        hit["operator_note"] = note
    _save(needs)
    _audit(hit.get("agent", "?"), hit.get("kind", "?"), status, note or hit.get("detail", ""))
    return {"ok": True, "need_id": need_id, "status": status, "kind": hit.get("kind"),
            "note": (f"GRANTED — the agent may now obtain/use '{hit.get('kind')}'." if status == "granted"
                     else f"DENIED — the agent must not obtain '{hit.get('kind')}'.")}


def grant_need(need_id: str, note: str = "") -> dict:
    """OPERATOR grant of a pending resource request (user_chat only). After granting, the
    agent may obtain/use the resource. NOTE: this records authorization — it does NOT itself
    hand over a credential or move money; those are still performed via their own gated tools
    or by Alex directly (this is the approval, not the action)."""
    return _resolve(need_id, "granted", note)


def deny_need(need_id: str, note: str = "") -> dict:
    """OPERATOR denial of a pending resource request (user_chat only)."""
    return _resolve(need_id, "denied", note)


PROVISION_TOOL_IMPLS = {
    "request_resource": request_resource,
    "pending_needs": pending_needs,
    "grant_need": grant_need,
    "deny_need": deny_need,
}
PROVISION_TOOL_SCHEMAS = [
    {"name": "request_resource",
     "description": ("Either agent calls this when it needs a resource it lacks, so it's NEVER "
                     "stuck. SAFE kinds (retry, more_time, more_compute, rewarm_feed, read_own_data, "
                     "clear_cache, scratch_space, reschedule) return self_serve=True — just proceed. "
                     "SENSITIVE kinds (credential, api_key, secret, money, spend, install_dependency, "
                     "external_fetch_exec, setting_change, security_change, delete_data, access_grant, "
                     "new_integration, real_account) are filed as a one-tap operator request (you are "
                     "NOT blocked; continue other work). Unknown kinds fail safe to operator-grant."),
     "parameters": {"type": "object", "properties": {
         "kind": {"type": "string", "description": "the resource kind (see safe vs sensitive lists)"},
         "detail": {"type": "string", "description": "what exactly is needed + why"},
         "agent": {"type": "string", "description": "ops | iron_mind"},
         "urgency": {"type": "string", "description": "normal | high"},
     }, "required": ["kind", "detail"]}},
    {"name": "pending_needs",
     "description": "List open resource requests the agents have filed for Alex — the one-tap grant inbox.",
     "parameters": {"type": "object", "properties": {
         "agent": {"type": "string", "description": "filter by ops | iron_mind (optional)"}}, "required": []}},
    {"name": "grant_need",
     "description": ("OPERATOR-ONLY (user_chat): approve a pending resource request so the agent may "
                     "obtain/use it. Records authorization; does not itself hand a credential or move "
                     "money (those run via their own gated tools or Alex directly)."),
     "parameters": {"type": "object", "properties": {
         "need_id": {"type": "string"}, "note": {"type": "string"}}, "required": ["need_id"]}},
    {"name": "deny_need",
     "description": "OPERATOR-ONLY (user_chat): deny a pending resource request.",
     "parameters": {"type": "object", "properties": {
         "need_id": {"type": "string"}, "note": {"type": "string"}}, "required": ["need_id"]}},
]


if __name__ == "__main__":
    print(request_resource("retry", "transient Finviz 429", agent="iron_mind"))
    print(request_resource("api_key", "new data vendor key for X", agent="ops", urgency="high"))
    print(pending_needs())
