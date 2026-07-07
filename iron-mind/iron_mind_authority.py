"""
iron_mind_authority.py — Central Authority Boundary (v11.8)

THE single chokepoint every state-changing action passes through.

Why this exists
---------------
Before v11.8 the gate logic was sound but the ways *around* it were scattered:
an `authorize=True` short-circuit here, a fail-open `except: pass` there, a
per-tool ad-hoc check somewhere else. That made the system "mostly safe but
easy to misuse by accident." This module consolidates the *decision* into one
place with three hard guarantees:

  1. FAIL CLOSED. Any internal error -> deny. The boundary never fails open.
  2. ESCALATE ONLY. A server-side risk floor can RAISE a caller's declared
     risk, never lower it. A dangerous action cannot be under-classified by
     the caller (LLM or code).
  3. ONE AUDIT TRAIL. Every decision (allow / confirm / deny / override) is
     appended to data/authority_ledger.jsonl — a single observable record of
     what the system was permitted to do and why.

How it is wired
---------------
`iron_mind_perms.gate()` delegates its risk-floor, final allow/confirm
decision, and audit to this module. Because supa_delete, supa_patch,
propose_trade, and the autonomous desktop primitives already funnel through
gate(), routing gate() through here centralizes them ALL without rewiring
every call site. The outbound gate and the autonomous window check also emit
to this ledger so the boundary has full observability.

This module imports nothing from iron_mind_perms (one-directional dependency:
perms -> authority) to avoid an import cycle.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
    _PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:
    _PACIFIC = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
LEDGER = os.path.join(DATA_DIR, "authority_ledger.jsonl")

# ── Risk vocabulary (string values aligned with iron_mind_perms) ───────────
RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"
RISK_CRITICAL = "critical"
_RISK_ORDER = {RISK_LOW: 0, RISK_MEDIUM: 1, RISK_HIGH: 2, RISK_CRITICAL: 3}

MODE_STRICT = "strict"
MODE_BALANCED = "balanced"
MODE_FREE = "free"

# ── Server-side minimum risk per action — ESCALATE ONLY ────────────────────
# This NEVER lowers a caller's declared risk; it only guarantees a floor so a
# dangerous action cannot be slipped through under-classified. Extend freely.
ACTION_RISK_FLOOR = {
    "supa_delete":            RISK_HIGH,
    "supa_patch":             RISK_HIGH,
    "propose_trade":          RISK_HIGH,
    "stage_sandbox_trade":    RISK_HIGH,
    "place_order":            RISK_CRITICAL,
    "computer_act":           RISK_HIGH,
}

# ── Actions requiring authenticated operator provenance even WITH an ───────
# authorize override. EMPTY by default to preserve existing flows; this is the
# documented hardening dial for the most dangerous, irreversible actions.
# Populate with e.g. {"place_order"} once the live-trade flow plumbs `origin`.
CRITICAL_REQUIRES_PROVENANCE = {"propose_trade", "place_order"}

_lock = threading.Lock()


def _now() -> str:
    try:
        return datetime.now(_PACIFIC).isoformat(timespec="seconds")
    except Exception:
        return datetime.utcnow().isoformat()


def _rank(risk: str) -> int:
    return _RISK_ORDER.get(risk, _RISK_ORDER[RISK_CRITICAL])  # unknown -> treat as most dangerous


def risk_floor(action: str, declared_risk: str) -> str:
    """Return max(declared_risk, floor[action]). Escalate-only — the result is
    never lower-risk than what the caller declared."""
    floor = ACTION_RISK_FLOOR.get(action, RISK_LOW)
    return declared_risk if _rank(declared_risk) >= _rank(floor) else floor


def authorize_override_ok(action: str, origin) -> bool:
    """Is an `authorize=True` override sufficient for this action?
    For provenance-gated CRITICAL actions, the override alone is NOT enough —
    the turn must originate from the authenticated operator."""
    if action in CRITICAL_REQUIRES_PROVENANCE:
        return str(origin) == "operator"
    return True


def decide(action: str, risk: str, mode: str) -> str:
    """Pure mode/risk decision. Returns 'allow' or 'confirm'.

    Mirrors the historical perms semantics exactly so existing behavior is
    preserved:
      LOW              -> always auto
      MEDIUM           -> auto in balanced/free, else confirm
      HIGH             -> auto only in free, else confirm
      CRITICAL/unknown -> never auto (always confirm)
    FAIL CLOSED: any unrecognized risk/mode resolves to 'confirm'."""
    r = _rank(risk)
    if r <= _RISK_ORDER[RISK_LOW]:
        return "allow"
    if r == _RISK_ORDER[RISK_MEDIUM]:
        return "allow" if mode in (MODE_BALANCED, MODE_FREE) else "confirm"
    if r == _RISK_ORDER[RISK_HIGH]:
        return "allow" if mode == MODE_FREE else "confirm"
    return "confirm"  # CRITICAL or unknown -> never auto


def audit(action: str, risk: str, decision: str, reason: str,
          *, mode=None, origin=None, extra=None) -> None:
    """Append one decision to the central ledger. NEVER raises — logging must
    not be able to break the caller or the boundary."""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        rec = {
            "ts": _now(),
            "action": action,
            "risk": risk,
            "decision": decision,   # allow | confirm | deny
            "reason": reason,
            "mode": mode,
            "origin": origin,
        }
        if extra:
            rec["extra"] = extra
        line = json.dumps(rec, default=str)
        with _lock:
            with open(LEDGER, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:
        pass


def recent(limit: int = 50) -> list:
    """Read the tail of the authority ledger (operator inspection helper)."""
    try:
        with open(LEDGER, "r", encoding="utf-8") as f:
            lines = f.readlines()[-int(limit):]
        return [json.loads(x) for x in lines if x.strip()]
    except Exception:
        return []


if __name__ == "__main__":
    # Self-test the invariants.
    assert risk_floor("supa_delete", RISK_LOW) == RISK_HIGH, "floor must escalate"
    assert risk_floor("supa_delete", RISK_CRITICAL) == RISK_CRITICAL, "floor never lowers"
    assert risk_floor("benign_tool", RISK_LOW) == RISK_LOW, "no floor -> unchanged"
    assert decide("x", RISK_LOW, MODE_STRICT) == "allow"
    assert decide("x", RISK_MEDIUM, MODE_STRICT) == "confirm"
    assert decide("x", RISK_MEDIUM, MODE_BALANCED) == "allow"
    assert decide("x", RISK_HIGH, MODE_BALANCED) == "confirm"
    assert decide("x", RISK_HIGH, MODE_FREE) == "allow"
    assert decide("x", RISK_CRITICAL, MODE_FREE) == "confirm", "critical never auto"
    assert decide("x", "garbage", MODE_FREE) == "confirm", "unknown risk fails closed"
    assert authorize_override_ok("anything", "llm") is True
    print("authority self-test: all invariants hold")
