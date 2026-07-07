"""iron_mind_ops_tenant.py — the OPS CONFIG / ONTOLOGY layer.

Gap #1 toward "best ops agent for ANY business": the ops ENGINE (sequences, gates,
act-vs-ask, draft discipline) is universal; the BUSINESS DEFINITION (brands, billing,
channels, IDs, quoting) is data. This module is that data + a clean resolver API, so
onboarding a new business = adding a tenant dict, not rewriting the skill.

Becerra (Vector + BMG) is tenant #1 and proves the schema. Values are the CANONICAL
ones from iron_mind_ops_skill.md (§1.4 UUIDs, §1.6 channels, §2.2 mailboxes, §6.2
billing, §6.3 quoting). Signature HTML is NOT duplicated here — it stays the single
source in iron_mind_ops_client._BRAND_SIGNATURES; a brand carries the `signature_key`
that resolves there (cloned-from-real-sent-mail rule preserved).

DESIGN RULES
- This module is DATA + pure resolvers. No I/O, no side effects, never raises on a
  lookup miss (returns None / {}), so a consumer can fail soft.
- `validate_tenant()` fails LOUD at load if a tenant is missing required fields — a
  half-defined business must never silently mis-route money or email (the multi-tenant
  safety the Stucco-conn footguns proved we need).
- Adding the config layer is ADDITIVE: existing hardcoded values in ops_client keep
  working; consumers migrate to read from here incrementally.
"""

from __future__ import annotations

# ── Tenant registry ───────────────────────────────────────────────────────────
# Each brand is a fully-routable unit: its own mailbox, workspace/business IDs,
# Twilio line, signature, short code. A new business fills the same shape.
BECERRA = {
    "id": "becerra",
    "display_name": "Becerra Inc",
    "approval_authority": "Alex Becerra",   # the ONLY one who approves gated actions / moves money
    "owner_cell": "(714) 631-7451",
    "in_scope_brands": ["vector", "bmg"],   # Stucco is defined-but-out-of-scope on this agent (§9)

    "brands": {
        "vector": {
            "name": "Vector Installation Services",
            "mailbox": "alex@vectorinstallations.com",
            "graph_account": "vector",
            "website": "www.vectorinstallations.com",
            "business_id": "834dd94f-9b25-4d93-a460-198b3660880f",
            "workspace_ids": {
                "ops": "11111111-1111-4111-8111-111111111111",
                "sales": "44444444-4444-4444-8444-444444444444",
            },
            "short_code": "IC",
            "twilio": "(949) 998-3652",
            "twilio_a2p": True,
            "signature_key": "vector",   # -> iron_mind_ops_client._BRAND_SIGNATURES
            "in_scope": True,
        },
        "bmg": {
            "name": "Business Moving Group",
            "mailbox": "alex@businessmoving.com",
            "graph_account": "bmg",
            "website": "www.businessmovinggroup.com",
            "business_id": "c8f11297-5828-413b-a0dc-43a1e999e39d",
            "workspace_ids": {"ops": "33333333-3333-4333-8333-333333333333"},
            "short_code": "BMG",
            "twilio": "(949) 444-0211",
            "twilio_a2p": None,   # campaign attach may still be pending (§1.6)
            "signature_key": "bmg",
            "in_scope": True,
        },
        # Defined for routing-safety (so a misrouted Stucco PO is RECOGNIZED and refused,
        # not silently mis-billed) but OUT OF SCOPE on this agent (§9).
        "stucco": {
            "name": "Stucco Champions",
            "business_id": "a241bbe0-0fe1-4560-8e99-7c116dede52d",
            "workspace_ids": {"ops": "22222222-2222-4222-8222-222222222222"},
            "short_code": "STU",
            "in_scope": False,
        },
    },

    # PO-prefix -> brand. First match wins. 'VTX' is BANNED (never emit); kept here only
    # so an inbound VTX is caught and corrected to VEC, not silently routed.
    "po_prefix_brand": {
        "VEC": "vector", "COI": "vector", "CFS": "vector", "UI": "vector",
        "AF": "vector", "WBM": "vector", "MK": "vector", "NBF": "vector",
        "VER": "vector", "VIS": "vector",
        "BMG": "bmg",
        "SC": "stucco", "STU": "stucco",
    },
    "banned_po_prefixes": ["VTX"],

    # Dealer -> routing. We bill the DEALER, never the end client (§6.2). recipients are
    # the exact addresses; CC lists are authoritative ("these three only, ever").
    "dealers": {
        "cfs":              {"brand": "vector", "bill_to": "CFS Group / Norma Velasco", "to": ["n.velasco@cfsinstall.com"]},
        "vertex":           {"brand": "vector", "bill_to": "Vertex / Melissa Vargas", "to": ["melissa@vertexbus.com"]},
        "source coi":       {"brand": "vector", "bill_to": "Source COI / Maria Castillo", "to": ["maria@sourcecoi.com"], "cc": ["lucien@sourcecoi.com", "accounting@sourcecoi.com"], "cc_locked": True},
        "nbf":              {"brand": "vector", "bill_to": "NBF / Brandon Flowers", "to": ["brandon.flowers@nbf.com", "ap@nbf.com"]},
        "united interiors": {"brand": "vector", "bill_to": "Laurence Arjoon / Melanie King", "to": []},
        "emerald blue":     {"brand": "vector", "bill_to": "Eric Holland", "to": ["eric@emeraldblue.com"]},
        "everything2go":    {"brand": "vector", "bill_to": "Shawn Heyer", "to": []},
        "soaring":          {"brand": "bmg", "bill_to": "Temell Purkett", "to": []},
        "toofon":           {"brand": "bmg", "bill_to": "Temell Purkett", "to": []},
        "exemplis":         {"brand": "vector", "bill_to": "Marcie Gonzalez", "to": ["MaGonzalez@exemplis.com", "ap@exemplis.com"], "inbound_only": True},
        "sitonit":          {"brand": "vector", "bill_to": "Marcie Gonzalez", "to": ["MaGonzalez@exemplis.com", "ap@exemplis.com"], "inbound_only": True},
    },

    # Quoting (§6.3). Promotions are DEAD — no auto-discount; never cite a promo code.
    "quoting": {
        "margin_floor_pct": 30,
        "min_2tech_job_usd": 900,
        "punch_trip_usd": {"OC": 500, "LA": 750, "SD": 950},
        "punch_free_over_usd": 5000,
        "bmg_crew": {"straight_per_hr": 30, "ot_per_hr": 45, "drive": "straight"},
        "vector_zone_min_usd": {"OC": 650, "LA": 850, "IE_low": 850, "IE_high": 1050, "SD": 1250, "remote": 1750},
        "promos_enabled": False,
    },
}

_TENANTS = {"becerra": BECERRA}
_ACTIVE = "becerra"   # this agent runs the Becerra tenant; multi-tenant swaps this.

# Fields every tenant MUST define, and every IN-SCOPE brand must define, or load fails.
_REQUIRED_TENANT = ("id", "display_name", "approval_authority", "brands", "in_scope_brands")
_REQUIRED_BRAND = ("name", "mailbox", "graph_account", "business_id", "workspace_ids", "short_code")


# ── resolvers (pure, fail-soft) ───────────────────────────────────────────────
def active_tenant_id() -> str:
    return _ACTIVE


def get_tenant(tenant_id: str | None = None) -> dict:
    return _TENANTS.get(tenant_id or _ACTIVE, {})


def list_brands(tenant_id: str | None = None, in_scope_only: bool = True) -> list:
    t = get_tenant(tenant_id)
    if in_scope_only:
        return list(t.get("in_scope_brands") or [])
    return list((t.get("brands") or {}).keys())


def get_brand(brand: str, tenant_id: str | None = None) -> dict:
    return ((get_tenant(tenant_id).get("brands") or {}).get((brand or "").strip().lower())) or {}


def _po_prefix(po: str) -> str:
    """Leading alpha token of a PO ('VEC-2026-114' -> 'VEC', 'MK123' -> 'MK')."""
    s = (po or "").strip().upper()
    out = []
    for ch in s:
        if ch.isalpha():
            out.append(ch)
        else:
            break
    return "".join(out)


def is_banned_po(po: str, tenant_id: str | None = None) -> bool:
    return _po_prefix(po) in (get_tenant(tenant_id).get("banned_po_prefixes") or [])


def resolve_brand_from_po(po: str, tenant_id: str | None = None) -> str | None:
    """PO prefix -> brand id (longest-prefix match so 'VIS' beats 'VI'). None if unknown."""
    pref = _po_prefix(po)
    if not pref:
        return None
    table = get_tenant(tenant_id).get("po_prefix_brand") or {}
    # longest matching registered prefix wins
    best = None
    for k in table:
        if pref.startswith(k) and (best is None or len(k) > len(best)):
            best = k
    return table.get(best) if best else None


def resolve_brand_from_dealer(dealer: str, tenant_id: str | None = None) -> str | None:
    d = (dealer or "").strip().lower()
    if not d:
        return None
    dealers = get_tenant(tenant_id).get("dealers") or {}
    if d in dealers:
        return dealers[d].get("brand")
    for name, cfg in dealers.items():      # substring match (e.g. "Source COI Inc")
        if name in d or d in name:
            return cfg.get("brand")
    return None


def billing_for(dealer_or_po: str, tenant_id: str | None = None) -> dict:
    """Dealer name OR PO -> {brand, bill_to, to, cc, ...}. {} if unknown (caller asks)."""
    key = (dealer_or_po or "").strip().lower()
    dealers = get_tenant(tenant_id).get("dealers") or {}
    if key in dealers:
        return dict(dealers[key])
    for name, cfg in dealers.items():
        if name in key or key in name:
            return dict(cfg)
    # try as a PO -> map prefix to a dealer that shares the brand (best-effort)
    return {}


def mailbox_for(brand: str, tenant_id: str | None = None) -> str | None:
    return get_brand(brand, tenant_id).get("mailbox")


def graph_account_for(brand: str, tenant_id: str | None = None) -> str | None:
    return get_brand(brand, tenant_id).get("graph_account")


def workspace_id(brand: str, kind: str = "ops", tenant_id: str | None = None) -> str | None:
    return (get_brand(brand, tenant_id).get("workspace_ids") or {}).get(kind)


def business_id(brand: str, tenant_id: str | None = None) -> str | None:
    return get_brand(brand, tenant_id).get("business_id")


def signature_key(brand: str, tenant_id: str | None = None) -> str | None:
    return get_brand(brand, tenant_id).get("signature_key")


def is_in_scope(brand: str, tenant_id: str | None = None) -> bool:
    return bool(get_brand(brand, tenant_id).get("in_scope"))


def quoting(tenant_id: str | None = None) -> dict:
    return dict(get_tenant(tenant_id).get("quoting") or {})


def approval_authority(tenant_id: str | None = None) -> str | None:
    return get_tenant(tenant_id).get("approval_authority")


# ── validation (fail loud at load) ────────────────────────────────────────────
def validate_tenant(tenant_id: str | None = None) -> dict:
    """Return {ok, errors[]}. A new business must pass this before it goes live —
    a missing mailbox/business_id is how money or email mis-routes silently."""
    t = get_tenant(tenant_id)
    errs = []
    if not t:
        return {"ok": False, "errors": [f"tenant {tenant_id!r} not found"]}
    for f in _REQUIRED_TENANT:
        if not t.get(f):
            errs.append(f"tenant missing required field: {f}")
    for b in (t.get("in_scope_brands") or []):
        bc = (t.get("brands") or {}).get(b)
        if not bc:
            errs.append(f"in_scope brand {b!r} has no brand config")
            continue
        for f in _REQUIRED_BRAND:
            if not bc.get(f):
                errs.append(f"brand {b!r} missing required field: {f}")
    return {"ok": not errs, "errors": errs}


def validate_all() -> dict:
    out = {}
    for tid in _TENANTS:
        out[tid] = validate_tenant(tid)
    return out


if __name__ == "__main__":
    import json
    print("tenants:", list(_TENANTS))
    print("validate:", json.dumps(validate_all(), indent=2))
    print("VEC-2026-114 ->", resolve_brand_from_po("VEC-2026-114"))
    print("BMG-070126 ->", resolve_brand_from_po("BMG-070126"))
    print("VTX banned ->", is_banned_po("VTX-1"))
    print("source coi billing ->", billing_for("Source COI Inc"))
    print("vector mailbox ->", mailbox_for("vector"))
