"""
iron_mind_lead_watch.py — OPS LEAD WATCHER (Telegram cockpit for Vector/BMG leads)

Closes the loop Alex asked for: a website lead lands -> @Becerra_Bot pings him on
Telegram with the lead -> he replies right there ("draft BMG estimate for Ryan,
$4800") -> the ops agent drafts it. The capture, the instant email first-touch, and
the nudge state machine all live in the CRM (Vercel/Maton); this is purely the
Telegram cockpit layer so the OPERATIONS agent is visibly on top of every lead.

Pings on:
  - NEW LEAD        a touch_sent event fired (the lead got the instant first-touch)
  - INTAKE REPLIED  intake.status == engaged (client replied; hand off)
  - READY TO QUOTE  intake.status == complete (all fields in)

Vector + BMG only (Stucco is out of scope). Dedupe via a disk marker so a lead is
pinged once per kind. First run SEEDS (marks current state seen, sends nothing) so a
deploy never blasts the backlog. Best-effort + crash-proof: a bad cycle never kills
the thread, and it never invents an all-clear.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Callable

_LOG: Callable = lambda *_a, **_kw: None
_TG: Callable | None = None
_POLL_SEC = 180
_LOOKBACK_HOURS = 48
_STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "lead_watch_state.json")
_SUPA_URL = ""
_SUPA_KEY = ""

_BRAND_LABEL = {"vector": "Vector", "bmg": "BMG"}
# Vector Ops + Vector Sales + BMG workspaces (Stucco deliberately excluded).
_VB_WORKSPACES = (
    "11111111-1111-4111-8111-111111111111",
    "44444444-4444-4444-8444-444444444444",
    "33333333-3333-4333-8333-333333333333",
)
_WS_BRAND = {
    "11111111-1111-4111-8111-111111111111": "vector",
    "44444444-4444-4444-8444-444444444444": "vector",
    "33333333-3333-4333-8333-333333333333": "bmg",
}

# Stucco numbers (auth.ts STUCCO_LAST10). Operations is Vector+BMG ONLY and must
# NEVER surface Stucco — even when a cross-workspace test contact mis-tags a
# Stucco send/reply under a V/B workspace (the 2026-06-19 leak: a Stucco
# walkthrough reminder from 949-444-0054 logged under the BMG workspace). Hard
# guard on the Stucco numbers AND any "stucco" in the body.
_STUCCO_L10 = {"9494440044", "9494440054", "9494440065", "9494440081"}


def _l10(s: str) -> str:
    return "".join(ch for ch in (s or "") if ch.isdigit())[-10:]


def _stucco_bleed(content: str, frm: str = "", to: str = "") -> bool:
    if "stucco" in (content or "").lower():
        return True
    return _l10(frm) in _STUCCO_L10 or _l10(to) in _STUCCO_L10


def configure(*, tg_fn: Callable | None = None, log_fn: Callable | None = None) -> None:
    global _TG, _LOG, _SUPA_URL, _SUPA_KEY
    if tg_fn is not None:
        _TG = tg_fn
    if log_fn is not None:
        _LOG = log_fn
    _SUPA_URL = (os.environ.get("SUPABASE_URL") or "").strip()
    _SUPA_KEY = (os.environ.get("SUPABASE_SERVICE_ROLE")
                 or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()


def _load_state() -> dict:
    try:
        with open(_STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(d: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_STATE_PATH), exist_ok=True)
        tmp = _STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, _STATE_PATH)
    except Exception as e:
        _LOG(f"[LEAD-WATCH] state save failed: {e}")


def _sb(path: str):
    req = urllib.request.Request(
        _SUPA_URL.rstrip("/") + "/rest/v1/" + path,
        headers={"apikey": _SUPA_KEY, "Authorization": "Bearer " + _SUPA_KEY},
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def _contact(cid: str) -> dict:
    try:
        rows = _sb(f"contacts?id=eq.{cid}&select=first_name,last_name,company_name,email,phone,address,workspace_id,custom_values")
        return rows[0] if rows else {}
    except Exception:
        return {}


def _name(c: dict) -> str:
    return (" ".join([c.get("first_name") or "", c.get("last_name") or ""]).strip()) or "(no name)"


def _detail_block(c: dict) -> str:
    """Client contact lines for the ping, so the ops agent drafts to the REAL client
    (it has no name->contact lookup tool; without this it falls back to a placeholder)."""
    cv = c.get("custom_values") or {}
    addr = c.get("address") or cv.get("from_address") or cv.get("to_address") or ""
    lines = [f"Email: {c.get('email') or '—'}"]
    if c.get("phone"):
        lines.append(f"Phone: {c.get('phone')}")
    if addr:
        lines.append(f"Address: {addr}")
    if cv.get("service_type"):
        lines.append(f"Scope: {cv.get('service_type')}")
    return "\n".join(lines)


def _collect() -> list[tuple[str, str, str]]:
    """Return [(dedupe_key, brand, message)] for everything that should be pinged now."""
    out: list[tuple[str, str, str]] = []
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=_LOOKBACK_HOURS)).strftime("%Y-%m-%dT%H:%M:%S")

    # 1) NEW LEADS — a first-touch went out (touch_sent).
    try:
        evs = _sb("lead_intake_events?select=contact_id,brand,occurred_at"
                  "&event_type=eq.touch_sent&brand=in.(vector,bmg)"
                  f"&occurred_at=gte.{since}&order=occurred_at.desc&limit=80")
    except Exception as e:
        _LOG(f"[LEAD-WATCH] touch_sent query failed: {e}")
        evs = []
    seen_lead = set()
    for e in evs:
        cid = e.get("contact_id")
        brand = e.get("brand")
        if not cid or cid in seen_lead:
            continue
        seen_lead.add(cid)
        c = _contact(cid)
        cv = c.get("custom_values") or {}
        svc = cv.get("service_type") or "—"
        company = c.get("company_name") or "—"
        msg = (f"🟢 New {_BRAND_LABEL.get(brand, brand)} lead — {_name(c)} ({company})\n"
               f"{_detail_block(c)}\n"
               f"The intake email auto-went out. I'll chase what's missing and ping you when it's ready to quote.\n"
               f"You can reply here anytime, e.g. \"draft {brand} estimate for {_name(c)}, $____\".")
        out.append((f"lead:{cid}", brand, msg))

    # 2) REPLIED / READY-TO-QUOTE — detected DIRECTLY from captured inbound replies
    #    + bookings, NOT from the nudge cron's status field. So the ping fires within
    #    a watcher cycle of the reply being captured (floored by the 30-min inbound
    #    import), instead of waiting hours for the 3x/weekday nudge cron.
    touched: dict[str, tuple[str, str]] = {}  # cid -> (brand, earliest_touch_iso)
    for e in evs:
        cid = e.get("contact_id")
        if not cid:
            continue
        prev = touched.get(cid)
        ts = e.get("occurred_at") or ""
        if prev is None or ts < prev[1]:
            touched[cid] = (e.get("brand") or "vector", ts)
    ids = list(touched)
    replies_by: dict[str, list] = {}
    booked: set[str] = set()
    if ids:
        idlist = ",".join(ids)
        try:
            for r in _sb(f"email_messages?select=contact_id,has_attachments,received_at"
                         f"&contact_id=in.({idlist})&direction=eq.inbound&received_at=gte.{since}&limit=300"):
                replies_by.setdefault(r.get("contact_id"), []).append(r)
        except Exception as e:
            _LOG(f"[LEAD-WATCH] replies query failed: {e}")
        try:
            for b in _sb(f"calendar_bookings?select=contact_id,status,cancelled_at&contact_id=in.({idlist})&limit=300"):
                if not b.get("cancelled_at") and str(b.get("status") or "").lower() != "cancelled":
                    booked.add(b.get("contact_id"))
        except Exception as e:
            _LOG(f"[LEAD-WATCH] bookings query failed: {e}")
    for cid, (brand, tts) in touched.items():
        reps = [r for r in replies_by.get(cid, []) if (r.get("received_at") or "") > tts]
        is_booked = cid in booked
        if not reps and not is_booked:
            continue  # no client engagement yet
        c = _contact(cid)
        cv = c.get("custom_values") or {}
        has_addr = bool(c.get("address") or cv.get("from_address") or cv.get("to_address"))
        has_scope = bool(cv.get("service_type") or cv.get("scope") or cv.get("message"))
        has_photos = any(r.get("has_attachments") for r in reps)
        company = c.get("company_name") or "—"
        if is_booked or (has_addr and has_scope and has_photos):
            head, key = "✅ Client Intake Complete — Ready to Quote", f"complete:{cid}"
        else:
            head, key = "💬 Lead replied — ready for you", f"replied:{cid}"
        msg = (f"{head}\n{_name(c)} ({_BRAND_LABEL.get(brand, brand)}) — {company}\n"
               f"{_detail_block(c)}\n"
               f"Reply to draft, e.g. \"draft {brand} estimate for {_name(c)}, $____\" "
               f"and I'll build the gold-standard draft to this client for your one-tap approval.")
        out.append((key, brand, msg))

    # 3) INBOUND CALLS + TEXTS — a lead phoned or texted a Vector/BMG number.
    #    Ping so the cockpit sees phone/SMS leads too, not just web forms.
    #    Deduped per contact+channel+day so a returning caller re-pings next day
    #    but a burst of texts in one day pings once.
    try:
        wslist = ",".join(_VB_WORKSPACES)
        rows = _sb("communication_logs?select=id,contact_id,channel,content,from_address,sent_at,workspace_id"
                   "&direction=eq.inbound&channel=in.(call,sms)"
                   f"&workspace_id=in.({wslist})&sent_at=gte.{since}&order=sent_at.desc&limit=120")
    except Exception as e:
        _LOG(f"[LEAD-WATCH] inbound call/text query failed: {e}")
        rows = []
    seen_inb: set = set()
    for r in rows:
        cid = r.get("contact_id")
        ch = (r.get("channel") or "").lower()
        # Stucco hard-wall: drop any row that's Stucco by number or body even if a
        # cross-workspace contact mis-tagged it under a V/B workspace.
        if _stucco_bleed(r.get("content") or "", r.get("from_address") or ""):
            continue
        brand = _WS_BRAND.get(r.get("workspace_id") or "", "vector")
        day = (r.get("sent_at") or "")[:10]
        key = f"inbound:{ch}:{cid or r.get('from_address')}:{day}"
        if key in seen_inb:
            continue
        seen_inb.add(key)
        c = _contact(cid) if cid else {}
        who = _name(c) if c else (r.get("from_address") or "unknown")
        if ch == "call":
            vm = (r.get("content") or "").strip()
            if vm:
                # VOICEMAIL = a real lead who LEFT A MESSAGE. The Twilio voicemail webhook
                # logs the transcript into `content`, so a call row WITH content is a genuine
                # lead — ALWAYS surface it, even from an unknown number. (2026-07-02 REGRESSION
                # FIX: the spam-call drop below was silently eating every voicemail from a
                # not-yet-in-CRM caller — revenue-lethal for a speed-to-lead shop.)
                head = f"📞 New {_BRAND_LABEL.get(brand, brand)} voicemail — {who}"
                tail = f"\"{vm.replace(chr(10), ' ')[:200]}\""
            else:
                # SPAM-CALL DROP (Alex 2026-07-02): a bare inbound call with NO voicemail from
                # an UNKNOWN / nameless number is spam — silently ignore. Only a NAMED CRM
                # contact calling back surfaces.
                if (not c) or _name(c) == "(no name)":
                    continue
                head = f"📞 {_BRAND_LABEL.get(brand, brand)} call back — {who}"
                tail = "A known contact called our line (forwarded to your cell)."
        else:
            snippet = (r.get("content") or "").strip().replace("\n", " ")[:120]
            head = f"💬 New {_BRAND_LABEL.get(brand, brand)} text — {who}"
            tail = f"\"{snippet}\"" if snippet else "(no text body)"
        det = _detail_block(c) if c else f"Phone: {r.get('from_address') or '—'}"
        msg = (f"{head}\n{det}\n{tail}\n"
               f"Reply to draft, e.g. \"draft {brand} estimate for {who}, $____\".")
        out.append((key, brand, msg))

    # 4) OUTBOUND TEXTS — what WE (auto first-touch / missed-call-back / the agent
    #    via ops_send_sms) texted a client. So Alex SEES every text going out, in
    #    the same Operations chat. Deduped per message id (each send shows once).
    try:
        wslist = ",".join(_VB_WORKSPACES)
        outs = _sb("communication_logs?select=id,contact_id,content,from_address,to_address,sent_at,workspace_id"
                   "&direction=eq.outbound&channel=eq.sms"
                   f"&workspace_id=in.({wslist})&sent_at=gte.{since}&order=sent_at.desc&limit=120")
    except Exception as e:
        _LOG(f"[LEAD-WATCH] outbound text query failed: {e}")
        outs = []
    _CELL10 = "7146317451"  # Alex's cell — internal alert target, never a client text
    for r in outs:
        cid = r.get("contact_id")
        brand = _WS_BRAND.get(r.get("workspace_id") or "", "vector")
        body_full = (r.get("content") or "").strip().replace("\n", " ")
        low = body_full.lower()
        to_l10 = _l10(r.get("to_address") or "")
        # HARD EXCLUDES (Alex 2026-06-19): Operations is Vector+BMG ONLY and never
        # surfaces Stucco — drop anything Stucco by number or body even if a
        # cross-workspace contact mis-tagged it under a V/B workspace. Also skip
        # internal alerts to Alex's cell (call notifications, not client texts) and
        # the automated walkthrough-reminder feed.
        if _stucco_bleed(body_full, r.get("from_address") or "", r.get("to_address") or ""):
            continue
        if to_l10 == _CELL10:
            continue
        if "walkthrough tomorrow" in low or low.startswith("incoming "):
            continue
        key = f"out:{r.get('id')}"
        c = _contact(cid) if cid else {}
        who = _name(c) if c else (r.get("to_address") or "client")
        # SPAM-DROP (2026-07-02, Alex): don't mirror automated texts to UNKNOWN / nameless
        # numbers — the missed-call auto-text-backs to spam callers. Legit client + first-touch
        # texts go to NAMED contacts (and a voicemail auto-reply is already surfaced by the
        # voicemail ping). Only a named recipient's text is worth mirroring.
        if (not c) or _name(c) == "(no name)":
            continue
        msg = (f"📤 Texted {_BRAND_LABEL.get(brand, brand)} {who} ({r.get('to_address') or '—'})\n"
               f"\"{body_full[:160]}\"")
        out.append((key, brand, msg))
    return out


def _check_once() -> None:
    if not (_SUPA_URL and _SUPA_KEY and _TG):
        return
    state = _load_state()
    pinged = set(state.get("pinged", []))
    items = _collect()

    # First run (no prior state): SEED — mark everything seen, send nothing, so a
    # fresh deploy never blasts the 48h backlog.
    if not state.get("seeded"):
        for key, _b, _m in items:
            pinged.add(key)
        _save_state({"seeded": True, "pinged": sorted(pinged)[-2000:]})
        _LOG(f"[LEAD-WATCH] seeded {len(items)} existing items (no pings sent)")
        return

    sent = 0
    for key, _brand, msg in items:
        if key in pinged:
            continue
        try:
            _TG(msg)
            pinged.add(key)
            sent += 1
        except Exception as e:
            _LOG(f"[LEAD-WATCH] ping send failed for {key}: {e}")
    if sent:
        _save_state({"seeded": True, "pinged": sorted(pinged)[-2000:]})
        _LOG(f"[LEAD-WATCH] sent {sent} ops ping(s)")


def _loop() -> None:
    # small initial delay so boot settles
    time.sleep(20)
    while True:
        try:
            _check_once()
        except Exception as e:
            _LOG(f"[LEAD-WATCH] cycle error (non-fatal): {e}")
        time.sleep(_POLL_SEC)


def start() -> None:
    if not (_SUPA_URL and _SUPA_KEY):
        _LOG("[LEAD-WATCH] not started — Supabase creds missing")
        return
    threading.Thread(target=_loop, daemon=True, name="lead-watch").start()
    _LOG("[LEAD-WATCH] started — Vector/BMG lead + handoff pings via Operations bot")
