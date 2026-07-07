"""iron_mind_dunning.py — AR self-collection via escalating dunning ladder.

Closes the cash-collection end of the money lifecycle so AR doesn't depend on
Alex catching it by hand. Same event-driven pattern as payment-thank-you,
pointed at the other end.

Ladder (days since invoice created/sent):
  D+7  — soft nudge
  D+14 — firm reminder
  D+30 — final notice + late-fee flag

Two-key gate: every touch returns a DRAFT action for the brain to stage
via ops helpers. Nothing auto-sends.
Cancel-on-terminal: sequence stops the instant the invoice is paid or voided.
State persisted in data/dunning_state.json.

Smoketest rows are excluded (client_email = smoketest@example.invalid).
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone, timedelta

_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
_STATE_FILE = os.path.join(_DIR, "dunning_state.json")

LADDER = [
    (7,  "soft",
     "Just following up on invoice {doc_number} for ${total}. "
     "Please let us know if you have any questions or need anything to process payment."),
    (14, "firm",
     "Reminder: invoice {doc_number} for ${total} remains outstanding "
     "(due {due_date}). Please arrange payment at your earliest convenience."),
    (30, "final",
     "Invoice {doc_number} for ${total} is now 30+ days past due. "
     "Please contact us to discuss. A late fee may apply."),
]

_OPEN = {"sent", "overdue", "viewed", "partial"}   # 'viewed' IS open/owed (2026-07-02 fix)
_TERMINAL = {"paid", "void", "voided", "cancelled", "written_off"}
_GC_DAYS = 90
_LEVEL_ORDER = {"soft": 0, "firm": 1, "final": 2}


def _load_state() -> dict:
    try:
        with open(_STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sequences": {}, "last_cycle": None}


def _save_state(state: dict):
    os.makedirs(_DIR, exist_ok=True)
    with open(_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, default=str)


def _age_days(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - d).days
    except Exception:
        return None


def _is_smoketest(row: dict) -> bool:
    email = str(row.get("client_email") or "").lower()
    name = str(row.get("client_name") or row.get("client_company") or "").lower()
    return email == "smoketest@example.invalid" or "__smoketest__" in name


def _suppressed_terms(state: dict) -> list[str]:
    return [str(t).strip().lower() for t in state.get("suppressed_clients", []) if str(t).strip()]


def _is_suppressed(row: dict, terms: list[str]) -> bool:
    """True if this invoice's client is on the mute list. Alex mutes a client he's
    already handling ('I know they owe, stop pinging me') — the ladder still tracks
    the debt, it just stops surfacing it. Matches a suppressed term as a substring of
    client_company OR client_email (case-insensitive), so 'source' catches
    'Source Refrigeration' and its billing address alike."""
    if not terms:
        return False
    hay = (str(row.get("client_company") or "") + " " + str(row.get("client_email") or "")).lower()
    return any(t in hay for t in terms)


def _fmt_total(val) -> str:
    try:
        return f"{float(val):,.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _next_touch(age: int, sent_levels: list[str]) -> tuple[int, str, str] | None:
    """Pick the AGE-APPROPRIATE next rung, monotonic (never steps back down).

    The old logic returned the lowest unsent rung whose threshold was met, so on a
    cold start EVERY untouched invoice — even one 100+ days overdue — came back at
    'soft'. Fix (2026-07-02 stress test): target the HIGHEST rung the invoice's age
    qualifies for, and only fire it if it's strictly above the highest rung already
    sent. A 111-day invoice surfaces at 'final' immediately; a firm-then-final path
    still escalates as an invoice ages. Draft-only, so Alex reviews every rung."""
    highest_sent = max((_LEVEL_ORDER[l] for l in sent_levels if l in _LEVEL_ORDER),
                       default=-1)
    target = None
    for day, level, template in LADDER:          # ascending day thresholds
        if age >= day:
            target = (day, level, template)      # keep the highest one the age clears
    if target is None:
        return None
    return target if _LEVEL_ORDER[target[1]] > highest_sent else None


def _gc_old_sequences(state: dict):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=_GC_DAYS)).isoformat()
    seqs = state.get("sequences", {})
    to_drop = [k for k, v in seqs.items()
               if v.get("cancelled") and str(v.get("cancelled_at", "")) < cutoff]
    for k in to_drop:
        del seqs[k]


def _rows(res):
    if isinstance(res, dict):
        return res.get("data") or res.get("rows") or []
    return res if isinstance(res, list) else []


def assess_dunning(brand: str = "all") -> dict:
    """Scan open invoices, determine which need a dunning touch, cancel
    sequences for paid/voided invoices. Returns structured actions for the
    brain to execute via ops helpers — never auto-sends."""
    try:
        import iron_mind_crm_ops as C
        import iron_mind_supabase as S
    except Exception as e:
        return {"ok": False, "error": f"data layer unavailable: {e}"}

    wss = C._workspaces(brand)
    if not wss:
        return {"ok": False, "error": f"no workspaces for brand {brand!r}"}
    ws_filter = f"({','.join(wss)})"

    try:
        r = S.supa_get(
            "invoices",
            filter=f"workspace_id=in.{ws_filter}&status=in.(sent,overdue,viewed,partial,paid,void,voided,cancelled,written_off)",
            select="id,doc_number,client_company,client_email,total_amount,balance_due,due_date,created_at,sent_at,status,workspace_id",
            order="created_at.asc", limit=200)
        rows = _rows(r)
    except Exception as e:
        return {"ok": False, "error": f"invoice read failed: {e}"}

    state = _load_state()
    seqs = state.setdefault("sequences", {})
    terms = _suppressed_terms(state)
    actions = []
    cancelled = []
    suppressed = 0

    for inv in rows:
        inv_id = inv.get("id")
        if not inv_id or _is_smoketest(inv):
            continue
        if _is_suppressed(inv, terms):
            suppressed += 1
            continue
        status = str(inv.get("status", "")).lower()
        # The D+7/14/30 ladder counts from when the invoice was SENT to the client, not when
        # the row was created (create != send would start the clock early). Fall back to
        # created_at only if sent_at is absent.
        age = _age_days(inv.get("sent_at") or inv.get("created_at"))
        if age is None:
            continue

        seq = seqs.get(inv_id, {})

        if status in _TERMINAL:
            if inv_id in seqs and not seq.get("cancelled"):
                seq["cancelled"] = True
                seq["cancel_reason"] = f"invoice {status}"
                seq["cancelled_at"] = datetime.now(timezone.utc).isoformat()
                seqs[inv_id] = seq
                cancelled.append({
                    "id": inv_id,
                    "doc": inv.get("doc_number"),
                    "reason": status,
                })
            continue

        if status not in _OPEN:
            continue

        # Don't chase a SETTLED invoice whose status hasn't flipped to paid yet
        # (balance_due == 0). The old `balance_due or total_amount` treated 0.0 as falsy and
        # dunned the FULL original total on a paid-but-not-flipped row.
        bal = inv.get("balance_due")
        if bal is not None and float(bal) <= 0:
            continue

        sent_levels = [t["level"] for t in seq.get("touches", [])]
        touch = _next_touch(age, sent_levels)
        if touch is None:
            continue

        day, level, template = touch
        total = float(bal if bal is not None else (inv.get("total_amount") or 0))
        body = template.format(
            doc_number=inv.get("doc_number") or "?",
            total=_fmt_total(total),
            due_date=inv.get("due_date") or "N/A",
        )
        actions.append({
            "invoice_id": inv_id,
            "doc_number": inv.get("doc_number"),
            "client_company": inv.get("client_company"),
            "client_email": inv.get("client_email"),
            "total": total,
            "age_days": age,
            "touch_level": level,
            "touch_day": day,
            "body": body,
            "brand": C.WS_LABEL.get(inv.get("workspace_id", ""), "?"),
        })

    _gc_old_sequences(state)
    state["last_cycle"] = datetime.now(timezone.utc).isoformat()
    _save_state(state)

    return {
        "ok": True,
        "actions": actions,
        "cancelled": cancelled,
        "suppressed": suppressed,
        "no_action_count": len(rows) - len(actions) - len(cancelled) - suppressed,
    }


def record_touch(invoice_id: str, level: str):
    """Mark a dunning touch as queued/sent. Called by the brain after staging
    a draft via ops helpers."""
    state = _load_state()
    seq = state.setdefault("sequences", {}).setdefault(
        invoice_id, {"touches": [], "cancelled": False})
    if not any(t["level"] == level for t in seq["touches"]):
        seq["touches"].append({
            "level": level,
            "queued_at": datetime.now(timezone.utc).isoformat(),
        })
    _save_state(state)


def cancel_sequence(invoice_id: str, reason: str = "manual"):
    """Manually cancel a dunning sequence."""
    state = _load_state()
    seq = state.setdefault("sequences", {}).setdefault(
        invoice_id, {"touches": [], "cancelled": False})
    seq["cancelled"] = True
    seq["cancel_reason"] = reason
    seq["cancelled_at"] = datetime.now(timezone.utc).isoformat()
    _save_state(state)


def suppress_client(name: str, mute: bool = True) -> dict:
    """Add (or remove) a client from the dunning mute list. A muted client's invoices
    still track on the ladder but never surface — for accounts Alex is handling by hand
    ('I know Source owes, stop pinging me'). Idempotent; case-insensitive."""
    term = str(name or "").strip()
    if not term:
        return {"ok": False, "error": "name required"}
    state = _load_state()
    lst = state.setdefault("suppressed_clients", [])
    low = {str(t).strip().lower() for t in lst}
    if mute:
        if term.lower() not in low:
            lst.append(term)
    else:
        state["suppressed_clients"] = [t for t in lst if str(t).strip().lower() != term.lower()]
    _save_state(state)
    return {"ok": True, "muted": mute, "client": term,
            "suppressed_clients": state.get("suppressed_clients", [])}


def run_dunning_cycle(brand: str = "all") -> dict:
    """Full cycle entry point. Returns actions for the brain to execute."""
    return assess_dunning(brand)


# ── Autonomous SURFACING (daily scheduled job) ────────────────────────────────
# The ladder computes which invoices are due for a nudge; a daily job SURFACES that
# worklist to Alex on the ops bot so nothing in AR slips through. It deliberately does
# NOT auto-stage Maton drafts -- ops_draft_* is walled by the outbound gate outside a
# user_chat turn (a safety wall, by design). Alex taps in chat ("draft dunning") and the
# ops agent stages the drafts + sends on his ok, which clears the gate naturally and
# advances the ladder via ops_dunning_record_touch. Surfacing is deduped SEPARATELY from
# the touch ladder (which only advances on a real send) so the same rung can't spam daily.

_TG_LIMIT = 3900   # Telegram hard-caps a message at 4096 chars; stay under with headroom.


def _tg_chunks(text: str, limit: int = _TG_LIMIT) -> list:
    """Split a message on line boundaries into <=limit-char pieces so a long worklist is
    never rejected by Telegram's 4096 cap (the 2026-07-05 126-invoice silent drop).
    Boundaries fall between lines, so '\\n'.join(chunks) reconstructs the original."""
    chunks: list = []
    buf = ""
    for line in text.split("\n"):
        while len(line) > limit:                 # pathological single overlong line
            chunks.append(line[:limit])
            line = line[limit:]
        add = (buf + "\n" + line) if buf else line
        if len(add) > limit:
            if buf:
                chunks.append(buf)
            buf = line
        else:
            buf = add
    if buf:
        chunks.append(buf)
    return chunks


def _ops_tg(text: str) -> bool:
    """Direct proactive send on the OPERATIONS bot (@Becerra_Bot) -- the CRM channel Alex
    watches. Env-based so it works in any process; mirrors iron_mind_auto_quote._ops_tg.
    NOT routed through the wealth bot's filter, so a collections ping is never dropped.
    Chunks over Telegram's 4096-char cap so a large worklist still lands; returns True only
    if EVERY chunk is accepted (all-or-nothing, so the caller's dedup retries on any miss)."""
    try:
        import urllib.parse
        import urllib.request
        token = (os.environ.get("TG_OPERATIONS_TOKEN") or "").strip()
        chats = sorted({int(x) for x in (os.environ.get("TG_ALLOWED_USER_IDS") or "").replace(",", " ").split()
                        if x.strip().isdigit()})
        if not token or not chats:
            return False
        ok = True
        for chunk in _tg_chunks(text):
            data = urllib.parse.urlencode({"chat_id": chats[0], "text": chunk,
                                           "disable_web_page_preview": "true"}).encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                         data=data, method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                ok = ok and (r.status == 200)
        return ok
    except Exception:
        return False


_LEVEL_LABEL = {"soft": "D+7 soft nudge", "firm": "D+14 firm reminder", "final": "D+30 final notice"}


def _build_worklist_msg(actions: list) -> str:
    """A clean collections-worklist card (plain text, via the shared aesthetic toolkit)."""
    import iron_mind_tg_format as F
    body: list = []
    for level in ("soft", "firm", "final"):
        grp = [a for a in actions if a.get("touch_level") == level]
        if not grp:
            continue
        body += F.section(_LEVEL_LABEL.get(level, level))
        for a in grp:
            doc = a.get("doc_number") or "(no #)"
            amt = F.money(a.get("total"))
            client = a.get("client_company") or "client"
            brand = a.get("brand") or "?"
            age = a.get("age_days")
            body.append(f"   {F.DOT} {doc} · {amt} · {client} ({brand}) · {age}d")
    n = len(actions)
    sub = f"{n} invoice{'s' if n != 1 else ''} owe you a nudge"
    body += ["", '   Reply "draft dunning" — I\'ll stage each in Outlook (draft-only) for your send.']
    return F.card(icon=F.MONEY, title="Collections worklist", subtitle=sub, body_lines=body)


def run_dunning_surface(brand: str = "all", resurface_days: int = 3, tg_fn=None) -> dict:
    """Daily scheduled entry point. Computes due dunning touches and SURFACES them to Alex
    on the ops bot (a draft-gated worklist). Dedups so the same (invoice, rung) re-pings only
    every `resurface_days`; a rung that escalates by age surfaces fresh. Silent when nothing
    is due. Never auto-sends or auto-stages (outbound gate) -- Alex acts in chat."""
    res = assess_dunning(brand)   # persists cancels + GC + last_cycle
    if not res.get("ok"):
        return res
    actions = res.get("actions") or []
    # Ping-dedup lives in the SAME state file but is independent of the touch ladder.
    state = _load_state()
    surfaced = state.setdefault("surfaced", {})
    now = datetime.now(timezone.utc)
    fresh = []
    fresh_keys = []
    for a in actions:
        key = f"{a.get('invoice_id')}:{a.get('touch_level')}"
        last_dt = None
        if surfaced.get(key):
            try:
                last_dt = datetime.fromisoformat(str(surfaced[key]).replace("Z", "+00:00"))
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
            except Exception:
                last_dt = None
        if last_dt is not None and (now - last_dt).days < max(resurface_days, 1):
            continue
        fresh.append(a)
        fresh_keys.append(key)
    delivered = False
    if fresh:
        send = tg_fn or _ops_tg
        try:
            delivered = bool(send(_build_worklist_msg(fresh)))
        except Exception:
            delivered = False
    # Dedup-record ONLY what actually reached Alex. Marking before the send (the pre-2026-07-05
    # order) silently dropped a worklist that failed to deliver -- e.g. an over-4096-char card
    # Telegram rejected -- and then skipped it for `resurface_days`. A failed push now re-tries
    # next cycle instead of vanishing.
    if delivered:
        for key in fresh_keys:
            surfaced[key] = now.isoformat()
    cut = (now - timedelta(days=120)).isoformat()   # GC stale dedup keys
    for k in [k for k, v in surfaced.items() if str(v) < cut]:
        del surfaced[k]
    _save_state(state)
    return {"ok": True, "due": len(actions), "surfaced": len(fresh) if delivered else 0,
            "delivered": delivered, "cancelled": len(res.get("cancelled") or [])}


def _record_touch_tool(invoice_id: str, level: str) -> dict:
    """Tool wrapper: advance the ladder after the brain stages a draft. Returns
    {ok} so the ladder doesn't re-draft the same touch on the next cycle."""
    if not invoice_id or not level:
        return {"ok": False, "error": "invoice_id and level required"}
    record_touch(invoice_id, level)
    return {"ok": True, "invoice_id": invoice_id, "level": level}


# PERMANENTLY DISABLED 2026-07-06 (Ismael directive): per-invoice dunning emails
# are dead. The ONLY dealer AR touch is the weekly consolidated account statement
# (/api/cron/ar-statement). Do not rebuild. Tools return disabled status so the
# brain cannot propose per-invoice reminder drafts.
_DISABLED_MSG = {
    "ok": False,
    "disabled": True,
    "message": ("Per-invoice dunning ladder permanently disabled (2026-07-06). "
                "Dealer AR = weekly consolidated account statement only."),
}
DUNNING_TOOL_IMPLS = {
    "ops_dunning_cycle": lambda **_: _DISABLED_MSG,
    "ops_dunning_record_touch": lambda **_: _DISABLED_MSG,
    "ops_dunning_mute_client": lambda **_: _DISABLED_MSG,
}
DUNNING_TOOL_SCHEMAS = [
    {"name": "ops_dunning_cycle",
     "description": ("PERMANENTLY DISABLED (2026-07-06). Per-invoice dunning is dead. "
                     "The ONLY dealer AR touch is the weekly consolidated account statement. "
                     "Do not call — returns disabled status."),
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "ops_dunning_record_touch",
     "description": "PERMANENTLY DISABLED. Per-invoice dunning ladder is dead.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "ops_dunning_mute_client",
     "description": "PERMANENTLY DISABLED. Per-invoice dunning ladder is dead.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
]
