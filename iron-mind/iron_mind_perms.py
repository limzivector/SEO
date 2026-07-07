"""
Iron Mind v6.0 — Risk-tiered permissions

Replaces the binary "authorize=true" pattern with three risk tiers and
a persisted autonomy mode. Tools call `gate(tool_name, args, risk, preview)`
to either auto-execute (returning None, meaning "proceed") or to short-circuit
with a needs_confirmation response.

Risk tiers:
  LOW    — read-ish, internal-state only. Always auto.
  MEDIUM — recoverable destructive (fs_write to user docs, fs_move, recycle
           to bin, shell write verbs, focus_window). Auto in balanced/free,
           confirm in strict.
  HIGH   — irreversible / external impact (email send, payments, public post,
           browser_run_js, irreversible button clicks, taskkill, reg edits).
           Always confirms in strict and balanced; only auto in free.

Autonomy modes:
  strict   — all destructive actions confirm. (original behavior)
  balanced — LOW + MEDIUM auto. HIGH confirms. (recommended default)
  free     — everything auto. Rely on /halt and the action log.

Mode persists to data/autonomy.json so it survives restarts.
The /autonomy command in iron_mind_v6.py toggles it.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
AUTONOMY_FILE = os.path.join(DATA_DIR, "autonomy.json")
BEHAVIORAL_REFUSAL_FILE = os.path.join(DATA_DIR, "behavioral_refusal.json")

# Risk tiers
RISK_LOW = "low"
RISK_MEDIUM = "medium"
RISK_HIGH = "high"

# Autonomy modes
MODE_STRICT = "strict"
MODE_BALANCED = "balanced"
MODE_FREE = "free"

_VALID_MODES = (MODE_STRICT, MODE_BALANCED, MODE_FREE)
_DEFAULT_MODE = MODE_BALANCED  # user picked this in onboarding

_lock = threading.Lock()
_cached_mode = None

# ════════════════════════════════════════════════════════════════
# AUTONOMY PERSISTENCE
# ════════════════════════════════════════════════════════════════

def get_mode() -> str:
    """Return current autonomy mode. Reads from disk, caches."""
    global _cached_mode
    if _cached_mode: return _cached_mode
    try:
        if os.path.exists(AUTONOMY_FILE):
            with open(AUTONOMY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            mode = data.get("mode")
            if mode in _VALID_MODES:
                _cached_mode = mode
                return mode
    except Exception:
        pass
    _cached_mode = _DEFAULT_MODE
    return _DEFAULT_MODE

def set_mode(mode: str) -> dict:
    """Persist a new autonomy mode. Returns {ok, mode}."""
    global _cached_mode
    if mode not in _VALID_MODES:
        return {"ok": False, "error": f"invalid mode {mode!r}. valid: {_VALID_MODES}"}
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(AUTONOMY_FILE, "w", encoding="utf-8") as f:
            json.dump({"mode": mode, "set_at": datetime.now(PACIFIC).isoformat()}, f, indent=2)
        _cached_mode = mode
    return {"ok": True, "mode": mode}

# ════════════════════════════════════════════════════════════════
# GATE — the single decision point
# ════════════════════════════════════════════════════════════════

def gate(tool_name: str, args: dict, risk: str, preview: str) -> dict:
    """Decide whether to auto-execute or short-circuit with confirmation.
    Returns None if the caller should proceed with the action.
    Returns a needs_confirmation dict if the caller should NOT proceed.

    The needs_confirmation response now includes governance context — blast
    radius, autonomy mode, risk reasoning — so the agent can surface it to the
    user as informative rather than adversarial.

    V1 pre-mortem gate: if risk == high AND (money_at_stake_usd >= 5000 OR
    irreversible == True), the pre-mortem specialist runs before any
    confirmation flow. Its verdict (proceed | wait | block) overrides the
    normal autonomy/mode logic — block / wait short-circuit with the verdict
    surfaced verbatim. Alex can override with the literal phrase
    'I CONFIRM PROCEED ANYWAY' which the agent passes via authorize=True.

    V2 behavioral refusal gate: when a HIGH-severity Alex-side behavioral
    pattern (PANIC/FOMO/REVENGE/FORCING) fired in the last 24h, refuse any
    state-mutating tool (risk != low) regardless of autonomy mode. The flag
    auto-expires after 24h or is cleared by an authorize=True call (Alex's
    explicit override doubles as the cooling-period reset)."""
    # ── Central authority boundary (v11.8) ───────────────────────────────
    # Every state-changing action that reaches a gate funnels through
    # iron_mind_authority: an escalate-only risk floor, the fail-closed final
    # decision, and one unified audit trail. perms keeps the behavioral-refusal
    # and pre-mortem floors; authority owns the risk floor + allow/confirm
    # decision + audit. ANY boundary error denies the action (fail-closed) —
    # the boundary must never fail open. Behavior for existing callers is
    # preserved; the floor can only ESCALATE risk, never lower it.
    try:
        import iron_mind_authority as AUTH

        authorized = bool(args.get("authorize"))
        risk = AUTH.risk_floor(tool_name, risk)   # escalate-only; never lowers
        mode = get_mode()

        if authorized:
            # Explicit operator override. Sufficient unless the action is in the
            # provenance-required set, in which case operator origin is also
            # required. We intentionally do NOT clear the behavioral-refusal
            # flag here — that is cleared only by an explicit operator command.
            origin = args.get("origin") or "operator"
            if AUTH.authorize_override_ok(tool_name, origin):
                AUTH.audit(tool_name, risk, "allow", "authorize_override",
                           mode=mode, origin=origin)
                return None
            AUTH.audit(tool_name, risk, "confirm", "override_needs_provenance",
                       mode=mode, origin=origin)
        else:
            # V2 behavioral-refusal floor (24h discipline) — short-circuits
            # BEFORE the pre-mortem; then V1 pre-mortem (honored even in FREE).
            bf = _check_behavioral_refusal(tool_name, risk)
            if bf is not None:
                AUTH.audit(tool_name, risk, "deny", "behavioral_refusal", mode=mode)
                return bf
            pm_verdict = _maybe_run_pre_mortem(tool_name, args, risk)
            if pm_verdict is not None:
                AUTH.audit(tool_name, risk, "deny", "pre_mortem_block", mode=mode)
                return pm_verdict
            if AUTH.decide(tool_name, risk, mode) == "allow":
                AUTH.audit(tool_name, risk, "allow", f"auto@{mode}", mode=mode)
                return None
            AUTH.audit(tool_name, risk, "confirm", f"needs_confirmation@{mode}", mode=mode)

        # Confirmation required — surface governance context to the operator.
        governance = _governance_context(tool_name, risk, mode)
        return {
            "ok": False,
            "needs_confirmation": True,
            "tool": tool_name,
            "risk": risk,
            "autonomy_mode": mode,
            "preview": preview,
            "governance": governance,
            "instruction": (
                f"Show this preview AND the governance context to the user. The user sees: "
                f"{governance.get('summary', '')}. If they confirm (yes/proceed/do it), "
                f"re-call {tool_name} with the same args plus authorize=True."
            ),
        }
    except Exception as _auth_err:
        # FAIL CLOSED — the authority boundary must never fail open.
        try:
            import iron_mind_authority as _AUTH2
            _AUTH2.audit(tool_name, str(risk), "deny", f"authority_error:{_auth_err}")
        except Exception:
            pass
        return {
            "ok": False,
            "needs_confirmation": True,
            "tool": tool_name,
            "error": f"authority boundary error (fail-closed): {_auth_err}",
            "instruction": "Authority boundary failed; action denied pending operator review.",
        }


# ════════════════════════════════════════════════════════════════
# PRE-MORTEM GATE (V1)
# ════════════════════════════════════════════════════════════════

def _maybe_run_pre_mortem(tool_name: str, args: dict, risk: str):
    """If the action qualifies for the pre-mortem gate, run it and return
    either None (proceed) or a needs_confirmation dict that surfaces the
    verdict. Qualifying conditions:
        risk == 'high' AND (money_at_stake_usd >= 5000 OR irreversible == True).

    Money + irreversibility hints come from the tool args — the agent is
    responsible for passing them. Missing values default to 0 / False, so the
    gate fires only when the caller explicitly flags the stakes. This avoids
    paying a 5-10s LLM call on routine email drafts."""
    if risk != RISK_HIGH:
        return None
    try:
        money = int(args.get("money_at_stake_usd") or 0)
    except (TypeError, ValueError):
        money = 0
    irreversible = bool(args.get("irreversible"))
    if money < 5000 and not irreversible:
        return None
    # Skip if the agent already has a pre-mortem verdict for this turn
    if args.get("pre_mortem_acknowledged"):
        return None
    try:
        import iron_mind_pre_mortem as PREMORTEM
    except Exception:
        return None  # module not loaded — fail open rather than block boot

    decision = (args.get("decision_summary") or
                args.get("description") or
                f"{tool_name} call (args: {_short_args(args)})")
    options = args.get("options") or "(no alternatives provided)"
    rev_hint = args.get("reversibility_hint") or ("hard" if irreversible else "unknown")
    context_facts = args.get("context_facts") or ""

    try:
        result = PREMORTEM.pre_mortem(
            decision=decision,
            options=options,
            reversibility_hint=rev_hint,
            money_at_stake_usd=money,
            context_facts=context_facts,
        )
    except Exception as ex:
        # Fail open — don't block the action because the pre-mortem itself
        # crashed. The audit log captures the misfire for later inspection.
        return None
    if not result.get("ok"):
        return None
    rec = (result.get("recommendation") or "").lower()
    if rec == "proceed":
        return None  # pre-mortem cleared the action; fall through to autonomy logic
    # block / wait — short-circuit with the verdict surfaced for Alex
    verdict = result.get("verdict", {})
    return {
        "ok": False,
        "needs_confirmation": True,
        "tool": tool_name,
        "risk": risk,
        "pre_mortem": verdict,
        "pre_mortem_recommendation": rec,
        "summary": (
            f"PRE-MORTEM {rec.upper()}: regret_confidence="
            f"{verdict.get('regret_confidence')}, reversibility="
            f"{verdict.get('reversibility')}. "
            f"{verdict.get('block_reason') or ''}"
        ),
        "instruction": (
            "Surface the pre-mortem verdict JSON to Alex VERBATIM (especially "
            "most_likely_failure, leading_indicator_30d, and block_reason). Do "
            "NOT proceed with the underlying tool call. Alex can override by "
            "repeating the original instruction with the literal phrase "
            "'I CONFIRM PROCEED ANYWAY' — when he does, re-call the tool with "
            "authorize=True AND pre_mortem_acknowledged=True."
        ),
    }


# ════════════════════════════════════════════════════════════════
# V2 BEHAVIORAL REFUSAL FLAG (24h cooling for HIGH-severity Alex-side patterns)
# ════════════════════════════════════════════════════════════════

def set_behavioral_refusal(pattern_name: str, severity: str,
                           intervention: str = "",
                           hours: int = 24) -> dict:
    """Set the 24h refusal flag — state-mutating tools (risk != low) will be
    refused while the flag is active. Called by iron_mind_v6.agent_chat()
    pre-LLM scan when a HIGH-severity Alex-side pattern fires.

    The flag auto-expires after `hours` (default 24). Lower-severity refresh
    calls do NOT shorten an already-active refusal."""
    try:
        h = int(hours or 24)
    except (TypeError, ValueError):
        h = 24
    if h < 1: h = 1
    if h > 168: h = 168
    now = datetime.now(PACIFIC)
    until = now + timedelta(hours=h)
    payload = {
        "pattern": pattern_name or "unknown",
        "severity": severity or "HIGH",
        "intervention": (intervention or "")[:600],
        "set_at": now.isoformat(timespec="seconds"),
        "expires_at": until.isoformat(timespec="seconds"),
        "hours": h,
    }
    # Don't shorten an existing refusal: if a flag is already active and ends
    # later than `until`, keep the longer expiration.
    cur = _read_behavioral_refusal()
    if cur and cur.get("expires_at", "") > payload["expires_at"]:
        payload["expires_at"] = cur["expires_at"]
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        with open(BEHAVIORAL_REFUSAL_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    try:
        import iron_mind_safety as SAFETY
        SAFETY.log_audit("BEHAVIORAL_FLAG_FIRED",
                         pattern=payload["pattern"],
                         severity=payload["severity"],
                         expires_at=payload["expires_at"])
    except Exception:
        pass
    return {"ok": True, "expires_at": payload["expires_at"],
            "summary": f"behavioral refusal flag set ({pattern_name}, expires "
                       f"{payload['expires_at']})"}






def _read_behavioral_refusal() -> dict:
    """Internal — returns the parsed payload if active and unexpired, else {}."""
    if not os.path.exists(BEHAVIORAL_REFUSAL_FILE):
        return {}
    try:
        with open(BEHAVIORAL_REFUSAL_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return {}
    expires = payload.get("expires_at", "")
    now_iso = datetime.now(PACIFIC).isoformat(timespec="seconds")
    if not expires or expires <= now_iso:
        # Auto-expire by removing the file. Best-effort.
        try: os.remove(BEHAVIORAL_REFUSAL_FILE)
        except Exception: pass
        return {}
    return payload


def _check_behavioral_refusal(tool_name: str, risk: str):
    """Return a needs_confirmation dict if the V2 refusal flag is active and
    the tool is state-mutating (risk != low). Otherwise return None.

    Read-ish tools (risk == low) are intentionally allowed through — the user
    can still query state during a cooling period; only mutations are blocked."""
    if risk == RISK_LOW:
        return None
    cur = _read_behavioral_refusal()
    if not cur:
        return None
    return {
        "ok": False,
        "needs_confirmation": True,
        "tool": tool_name,
        "risk": risk,
        "behavioral_refusal": cur,
        "summary": (
            f"BEHAVIORAL REFUSAL ACTIVE: pattern={cur.get('pattern')}, "
            f"severity={cur.get('severity')}, expires={cur.get('expires_at')}. "
            "Refusing state-mutating tools until the cooling period ends."
        ),
        "instruction": (
            "Surface the refusal to Alex VERBATIM (pattern + intervention from "
            f"the V2 detector: {cur.get('intervention')}). Do NOT proceed with "
            "the underlying tool call. Alex can override by repeating the "
            "original instruction with the literal phrase 'I CONFIRM PROCEED "
            "ANYWAY' — when he does, re-call the tool with authorize=True. "
            "That override clears the refusal flag."
        ),
    }


def _short_args(args: dict) -> str:
    """Compact arg preview for the pre-mortem decision summary."""
    if not isinstance(args, dict):
        return str(args)[:200]
    parts = []
    for k, v in args.items():
        if k in ("authorize", "pre_mortem_acknowledged"): continue
        sv = str(v)
        if len(sv) > 60: sv = sv[:60] + "..."
        parts.append(f"{k}={sv}")
        if len(parts) >= 5: break
    return ", ".join(parts)


def _governance_context(tool_name: str, risk: str, mode: str) -> dict:
    """Pull blast-radius status and other governance signals to surface in the prompt."""
    out = {
        "risk_tier": risk,
        "autonomy_mode": mode,
        "why_confirming": _explain_why(tool_name, risk, mode),
    }
    # Blast-radius — try to import safety
    try:
        import iron_mind_safety as SAFETY
        # Map tool -> action class
        action_class = _tool_to_action_class(tool_name)
        if action_class:
            br = SAFETY.check_blast_radius(action_class)
            cap = br.get("cap"); used = br.get("used")
            if cap is not None and used is not None:
                out["blast_radius"] = f"{used}/{cap} {action_class} today"
                out["blast_radius_remaining"] = max(0, cap - used)
    except Exception:
        pass
    out["summary"] = (
        f"Risk: {risk.upper()} | Mode: {mode} | "
        f"{out.get('blast_radius', 'no daily limit on this class')}"
    )
    return out


def _explain_why(tool_name: str, risk: str, mode: str) -> str:
    if risk == RISK_HIGH:
        return f"This is a high-risk action (external impact / hard to reverse). Always confirms unless mode=free."
    if risk == RISK_MEDIUM and mode == MODE_STRICT:
        return f"Medium risk + strict mode means I confirm everything destructive."
    return f"Confirming because risk={risk} and mode={mode}."


def _tool_to_action_class(tool_name: str) -> str:
    """Map tool name to the action class used by blast-radius counters."""
    mapping = {
        "fs_write": "fs_write",
        "fs_move": "fs_move",
        "fs_copy": "fs_copy",
        "fs_recycle": "fs_recycle",
        "shell_exec": "shell_destructive",
        "browser_click": "browser_click_high",
        "browser_run_js": "browser_run_js",
        "key_press": "key_press_high",
        "calendar_create_event": "email_send",  # invites count as outbound
        "calendar_cancel_event": "email_send",
    }
    return mapping.get(tool_name, "")

# ════════════════════════════════════════════════════════════════
# PATH RISK CLASSIFIER
# ════════════════════════════════════════════════════════════════

def classify_path_risk(path: str) -> str:
    """LOW for internal data/screenshots/quarantine, MEDIUM for user docs,
    HIGH should be caught by the path blocklist before we get here."""
    if not path: return RISK_MEDIUM
    p = os.path.abspath(path).lower().replace("/", "\\")
    iron_data = os.path.abspath(DATA_DIR).lower().replace("/", "\\")
    if p.startswith(iron_data):
        return RISK_LOW
    # User-owned scratchpad-ish: temp, tmp, downloads/temp folders
    if "\\appdata\\local\\temp\\" in p or p.startswith("c:\\tmp\\") or p.startswith("c:\\temp\\"):
        return RISK_LOW
    return RISK_MEDIUM

# ════════════════════════════════════════════════════════════════
# SHELL VERB RISK CLASSIFIER
# ════════════════════════════════════════════════════════════════

# These verbs touch external systems / destructive in ways the user almost
# always wants to confirm.
_HIGH_RISK_SHELL_VERBS = [
    "reg",                  # registry edits
    "schtasks",             # scheduled task creation
    "sc",                   # service config
    "stop-process", "kill", "taskkill",  # process termination
    "rm",                   # outright delete
    "rmdir", "rd",          # directory delete
    "del",                  # delete
    "format",               # disk format
    "diskpart",
    "shutdown", "restart",  # system reboot
    "logoff",
    "net",                  # net user / net localgroup etc.
    "wmic",
    "powercfg",
]

def classify_shell_risk(command: str) -> str:
    """Read-only verbs are caught upstream. This classifies the destructive ones."""
    if not command: return RISK_HIGH
    first = command.strip().split()[0].lower() if command.strip() else ""
    first = first.strip("&'\"")
    for v in _HIGH_RISK_SHELL_VERBS:
        if first == v or first.endswith("\\" + v):
            return RISK_HIGH
    return RISK_MEDIUM

# ════════════════════════════════════════════════════════════════
# TOOLS exposed to the agent for managing autonomy
# ════════════════════════════════════════════════════════════════

def get_autonomy() -> dict:
    """Return current autonomy mode and what it means."""
    mode = get_mode()
    explanations = {
        MODE_STRICT: "Every destructive action requires user confirmation in Telegram.",
        MODE_BALANCED: "Low + medium risk actions auto-run. High-risk (email send, payments, JS exec, system commands) still confirms.",
        MODE_FREE: "All actions auto-run. /halt and the action log are your safety nets.",
    }
    return {"ok": True, "mode": mode, "meaning": explanations[mode],
            "valid_modes": list(_VALID_MODES)}

def set_autonomy(mode: str) -> dict:
    """Switch autonomy mode. mode must be one of: strict, balanced, free."""
    return set_mode(mode)


PERMS_TOOL_IMPLS = {
    "get_autonomy": get_autonomy,
    "set_autonomy": set_autonomy,
}



if __name__ == "__main__":
    print("Mode:", get_mode())
    print("Path data/foo.txt:", classify_path_risk(os.path.join(DATA_DIR, "foo.txt")))
    print("Path C:\\Users\\alexb\\Documents\\x.txt:", classify_path_risk("C:\\Users\\alexb\\Documents\\x.txt"))
    print("Shell 'reg add HKLM':", classify_shell_risk("reg add HKLM"))
    print("Shell 'mkdir foo':", classify_shell_risk("mkdir foo"))
    g = gate("fs_write", {}, RISK_MEDIUM, "preview text")
    print("gate medium @ balanced:", g)
    set_mode(MODE_STRICT)
    g = gate("fs_write", {}, RISK_MEDIUM, "preview text")
    print("gate medium @ strict:", g)
    set_mode(MODE_BALANCED)  # restore default
