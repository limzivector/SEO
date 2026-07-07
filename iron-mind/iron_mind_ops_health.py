"""iron_mind_ops_health.py — proactive integration health + self-healing for the ops agent.

Best-in-class gap #5/#8 (research-confirmed: proactive monitoring + verification/self-
healing are defining capabilities, both harness-level). A "lethal" agent with full access
must NEVER silently fail a customer-facing rail — it watches its own integrations and
alerts BEFORE a failure bites, and self-heals what it safely can.

Checks the rails the ops agent depends on, per IN-SCOPE brand resolved from the tenant
config (first consumer of iron_mind_ops_tenant):
  - Microsoft Graph mailbox token for each brand (vector, bmg) — _ensure_token both
    verifies AND auto-refreshes, so a healthy check is also a self-heal. A dead/
    unrefreshable token = needs Alex re-auth (the actionable alert).
  - CRM / ops rail reachability (best-effort via ops_status).

Pure-ish + fail-soft: every probe is wrapped; a probe error degrades that one rail, never
raises into the scheduler. run_ops_health_watchdog() is the deterministic scheduled entry
(direct-fn path, never the brain): silent when healthy, alerts Alex ONCE per degradation
episode (dedup), recovery note when it clears.
"""

from __future__ import annotations
import os
import json
import iron_mind_ops_tenant as T

try:
    import iron_mind_msgraph as G
except Exception:
    G = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_SEEN_F = os.path.join(BASE_DIR, "data", "ops_health_seen.json")


def _graph_probe(account: str) -> dict:
    """_ensure_token verifies + auto-refreshes. ok -> healthy (and just self-healed if it
    was near expiry); not ok -> dead, needs re-auth."""
    if G is None:
        return {"status": "unknown", "detail": "msgraph module unavailable"}
    try:
        r = G._ensure_token(account)
        if r.get("ok"):
            exp = None
            try:
                for a in (G.list_accounts() or {}).get("accounts", []):
                    if a.get("label") in (account, "vector" if account == "vec" else account):
                        exp = a.get("expires_at")
                        break
            except Exception:
                pass
            return {"status": "healthy", "detail": f"token valid (auto-refreshed if near expiry); expires {exp}"}
        return {"status": "dead", "detail": r.get("error") or "token could not be ensured -- re-auth needed"}
    except Exception as e:
        return {"status": "dead", "detail": f"probe error: {str(e)[:120]}"}


def _crm_probe() -> dict:
    try:
        import iron_mind_ops_client as O
        if hasattr(O, "ops_status"):
            s = O.ops_status()
            if not isinstance(s, dict):
                return {"status": "unknown", "detail": "no status returned"}
            if s.get("ok") and s.get("loaded"):
                return {"status": "healthy", "detail": f"ops_client loaded (v{s.get('version','?')})"}
            # NOT a rail outage -- the client cold-starts inside the ops agent's own
            # process; a different process (e.g. a probe shell) just hasn't loaded it.
            # Report unknown/skip, never a false 'degraded' alert.
            if s.get("loaded") is False:
                return {"status": "unknown",
                        "detail": "ops_client not cold-started in this process (loads on the ops agent boot)"}
            return {"status": "degraded", "detail": s.get("summary") or s.get("error") or "ops_status not ok"}
    except Exception as e:
        return {"status": "degraded", "detail": f"ops_status error: {str(e)[:120]}"}
    return {"status": "unknown", "detail": "ops_status not available"}


def ops_health(tenant_id: str | None = None) -> dict:
    """Full health sweep across the ops agent's integrations for the active tenant's
    in-scope brands. Returns {ok, integrations[], degraded[], healed_note}. ok=False when
    ANY rail is dead/degraded (the thing worth a human's attention)."""
    integrations = []
    # Per-brand Graph mailbox (resolved from the tenant config)
    for brand in T.list_brands(tenant_id, in_scope_only=True):
        acct = T.graph_account_for(brand, tenant_id)
        if not acct:
            continue
        p = _graph_probe(acct)
        integrations.append({"rail": f"graph:{brand}", "mailbox": T.mailbox_for(brand, tenant_id), **p})
    # CRM / ops rail
    integrations.append({"rail": "crm_ops", **_crm_probe()})

    degraded = [i for i in integrations if i.get("status") in ("dead", "degraded")]
    return {
        "ok": not degraded,
        "tenant": tenant_id or T.active_tenant_id(),
        "integrations": integrations,
        "degraded": degraded,
        "note": ("all rails healthy (tokens auto-refreshed where near expiry)" if not degraded
                 else f"{len(degraded)} rail(s) need attention"),
    }


def _load_seen() -> dict:
    try:
        return json.loads(open(_SEEN_F, encoding="utf-8").read()) if os.path.isfile(_SEEN_F) else {}
    except Exception:
        return {}


def _save_seen(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_SEEN_F), exist_ok=True)
        with open(_SEEN_F, "w", encoding="utf-8") as f:
            json.dump(d, f)
    except Exception:
        pass


def run_ops_health_watchdog() -> dict:
    """Deterministic scheduled entry (direct-fn, never the brain). The probe self-heals
    (token refresh) as a side effect; this adds the ALERT half: ping Alex ONCE per
    degradation episode (dedup on the degraded-rail set), recovery note when it clears.
    Silent NO_ACTION when healthy."""
    rep = ops_health()
    degraded_key = ",".join(sorted(i["rail"] for i in rep["degraded"]))
    seen = _load_seen()
    prev_key = seen.get("degraded_key", "")

    def _tg(msg, tag):
        try:
            import iron_mind_v6 as _V6
            _V6.tg_send(msg, tag=tag)
        except Exception:
            pass

    if rep["ok"]:
        if prev_key:   # was degraded, now clear -> recovery note
            _tg("✅ Ops rails recovered — all integrations healthy again.", tag="ops_health_back")
        _save_seen({"degraded_key": ""})
        return {"ok": True, "summary": "all ops rails healthy"}

    # Degraded. Alert once per distinct degradation set.
    if degraded_key != prev_key:
        lines = "\n".join(f"• {i['rail']}: {i['status']} — {i.get('detail','')}" for i in rep["degraded"])
        _tg(f"⚠️ Ops integration degraded ({len(rep['degraded'])} rail(s)) — fix before it bites a "
            f"customer:\n{lines}", tag="ops_health_degraded")
    _save_seen({"degraded_key": degraded_key})
    return {"ok": False, "error": f"ops rails degraded: {degraded_key}"}


OPS_HEALTH_TOOL_IMPLS = {"ops_health": ops_health}
OPS_HEALTH_TOOL_SCHEMAS = [{
    "name": "ops_health",
    "description": ("Proactive health sweep of the ops agent's own integrations (Microsoft "
                    "Graph mailbox per in-scope brand + CRM/ops rail), resolved from the tenant "
                    "config. The Graph probe AUTO-REFRESHES a near-expiry token (self-heal); a "
                    "dead token = re-auth needed. Returns per-rail status + which rails need "
                    "attention. Use to answer 'are my ops systems healthy' before relying on a "
                    "send/dispatch."),
    "parameters": {"type": "object", "properties": {}, "required": []},
}]


if __name__ == "__main__":
    import json as _j
    print(_j.dumps(ops_health(), indent=2, default=str))
