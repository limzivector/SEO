"""
Iron Mind v11.x — L6 Email Drafts + AR Portal Pointer (Phase 2A.11)

L6 = "Chief of Staff completes the next-action draft, but never sends."

Two drafting opportunities:
    1. Inbox drafts — for senders in known_customers, non-promotional,
       older than 6h, no existing draft. Capped at 5 per cycle.
    2. AR portal pointers — for AR > 30d customers with no contact in 7d,
       no dispute, no active payment plan. Capped at 5 per cycle.

Drafts NEVER auto-send. Each one is queued to data/pending_drafts/<id>.md
with a 24h TTL, and a Telegram preview goes to Alex ONCE per draft (HIGH
severity bypasses outbound interval). Alex confirms with /approve_draft
<id> or kills with /reject_draft <id> [reason].

24h SHADOW MODE: For the first 24h after deploy, drafts are written
to data/l6_shadow_log.jsonl as `would_queue` records and are NEVER
queued or surfaced. After 24h, real queueing begins.

Persistence:
    data/pending_drafts/<id>.md   — queued draft (live mode)
    data/l6_shadow_log.jsonl       — shadow-mode would_queue records
    data/l6_state.json             — {deploy_ts, shadow}
    data/l6_audit.jsonl            — every draft outcome (approve/reject/expire)
    data/ar_portal_config.json     — portal URL configuration
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

PENDING_DRAFTS_DIR = os.path.join(DATA_DIR, "pending_drafts")
SHADOW_LOG_F = os.path.join(DATA_DIR, "l6_shadow_log.jsonl")
STATE_F = os.path.join(DATA_DIR, "l6_state.json")
AUDIT_F = os.path.join(DATA_DIR, "l6_audit.jsonl")
AR_PORTAL_CONFIG_F = os.path.join(DATA_DIR, "ar_portal_config.json")

L6_SHADOW_DURATION_SEC = 24 * 60 * 60
DRAFT_TTL_SEC = 24 * 60 * 60
MAX_INBOX_DRAFTS_PER_CYCLE = 5
MAX_AR_PORTAL_DRAFTS_PER_CYCLE = 5
INBOX_DRAFT_AGE_HOURS = 6
AR_AGE_DAYS = 30
AR_NO_CONTACT_DAYS = 7

_LOG = print
_TG_SEND = None


def configure(log_fn=None, tg_send_fn=None):
    global _LOG, _TG_SEND
    if log_fn:
        _LOG = log_fn
    if tg_send_fn:
        _TG_SEND = tg_send_fn


def _now() -> datetime:
    return datetime.now(PACIFIC)


def _ensure_dirs():
    os.makedirs(PENDING_DRAFTS_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)


def _short_id(seed: str) -> str:
    return hashlib.sha1(seed.encode("utf-8", errors="replace")).hexdigest()[:10]


def _append_jsonl(path: str, rec: dict):
    _ensure_dirs()
    rec.setdefault("ts", _now().isoformat())
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        _LOG(f"[L6] could not append {path}: {e}")


def _load_state() -> dict:
    if not os.path.isfile(STATE_F):
        return {}
    try:
        with open(STATE_F, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _save_state(state: dict):
    _ensure_dirs()
    try:
        with open(STATE_F, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, default=str)
    except Exception:
        pass


def _shadow_active() -> bool:
    state = _load_state()
    iso = state.get("deploy_ts")
    if not iso:
        _save_state({"deploy_ts": _now().isoformat(), "shadow": True})
        return True
    if state.get("shadow") is False:
        return False
    try:
        deploy = datetime.fromisoformat(iso)
        if (_now() - deploy).total_seconds() >= L6_SHADOW_DURATION_SEC:
            state["shadow"] = False
            _save_state(state)
            return False
    except Exception:
        _save_state({"deploy_ts": _now().isoformat(), "shadow": False})
        return False
    return True


def shadow_status() -> dict:
    state = _load_state()
    iso = state.get("deploy_ts")
    if not iso:
        return {"shadow": True, "deploy_ts": None,
                "remaining_sec": L6_SHADOW_DURATION_SEC}
    try:
        deploy = datetime.fromisoformat(iso)
        expires = deploy + timedelta(seconds=L6_SHADOW_DURATION_SEC)
        remaining = max(0.0, (expires - _now()).total_seconds())
        return {"shadow": _shadow_active(),
                "deploy_ts": deploy.isoformat(),
                "expires_at": expires.isoformat(),
                "remaining_sec": int(remaining)}
    except Exception:
        return {"shadow": True, "deploy_ts": iso, "remaining_sec": None}


def _portal_url() -> str:
    if not os.path.isfile(AR_PORTAL_CONFIG_F):
        return ""
    try:
        with open(AR_PORTAL_CONFIG_F, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
        return (cfg.get("url") or cfg.get("portal_url") or "").strip()
    except Exception:
        return ""


# ════════════════════════════════════════════════════════════════
# DraftDetector — inbox.
# ════════════════════════════════════════════════════════════════

class DraftDetector:
    PROMO_TOKENS = ("unsubscribe", "newsletter", "promo", "marketing",
                     "sale ends", "% off")

    def __init__(self):
        pass

    @staticmethod
    def _ts_age_hours(iso: str) -> float:
        try:
            t = datetime.fromisoformat(iso)
            if t.tzinfo is None:
                t = t.replace(tzinfo=PACIFIC)
            return (_now() - t).total_seconds() / 3600.0
        except Exception:
            return 1e9  # treat unparseable as ancient (skipped by other rules)

    @staticmethod
    def _known_customers() -> list:
        # Best-effort lookup via the customer intel module.
        try:
            import iron_mind_customer_intel as INTEL
            if hasattr(INTEL, "list_known_customers"):
                return INTEL.list_known_customers()
            if hasattr(INTEL, "known_customers"):
                return INTEL.known_customers()
        except Exception:
            pass
        # Fallback: read the inbox brain's own contacts list.
        path = os.path.join(DATA_DIR, "inbox_brain.json")
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f) or {}
            return list(d.get("known_customers") or [])
        except Exception:
            return []

    @staticmethod
    def _existing_drafts() -> set:
        out = set()
        if not os.path.isdir(PENDING_DRAFTS_DIR):
            return out
        for fn in os.listdir(PENDING_DRAFTS_DIR):
            if fn.endswith(".md"):
                out.add(fn[:-3])
        return out

    def detect(self) -> list:
        """Returns up to MAX_INBOX_DRAFTS_PER_CYCLE opportunities."""
        # Pull recent inbox items.
        try:
            import iron_mind_inbox_brain as IB
            if hasattr(IB, "recent_items"):
                items = IB.recent_items(limit=200) or []
            else:
                items = []
        except Exception:
            items = []
        if not items:
            # Fallback: read inbox_brain.json's items directly.
            path = os.path.join(DATA_DIR, "inbox_brain.json")
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        d = json.load(f) or {}
                    items = d.get("items") or []
                except Exception:
                    items = []

        known = {(c or "").lower() for c in self._known_customers()}
        existing = self._existing_drafts()

        opps = []
        for it in items:
            if len(opps) >= MAX_INBOX_DRAFTS_PER_CYCLE:
                break
            sender = (it.get("from") or it.get("sender") or "").lower()
            if not sender:
                continue
            if known and sender not in known and \
                    not any(sender.endswith("@" + k) or k in sender
                            for k in known):
                continue
            text = (it.get("subject", "") + " "
                    + (it.get("preview") or it.get("snippet") or "")).lower()
            if any(t in text for t in self.PROMO_TOKENS):
                continue
            ts_iso = (it.get("received_at") or it.get("ts") or "")
            if self._ts_age_hours(ts_iso) < INBOX_DRAFT_AGE_HOURS:
                continue
            seed = f"inbox:{sender}:{it.get('subject','')}:{ts_iso}"
            did = _short_id(seed)
            if did in existing:
                continue
            opps.append({"draft_id": did,
                         "kind": "inbox_reply",
                         "sender": sender,
                         "subject": it.get("subject", "(no subject)"),
                         "preview": (it.get("preview")
                                     or it.get("snippet") or "")[:1000],
                         "received_at": ts_iso,
                         "thread_id": it.get("thread_id")})
        return opps


# ════════════════════════════════════════════════════════════════
# DraftGenerator — uses customer dossier + thread history.
# ════════════════════════════════════════════════════════════════

class DraftGenerator:
    def __init__(self, draft_fn=None):
        self._draft_fn = draft_fn

    @staticmethod
    def _customer_dossier(sender: str) -> dict:
        try:
            import iron_mind_customer_intel as INTEL
            if hasattr(INTEL, "get_customer_dossier"):
                return INTEL.get_customer_dossier(sender) or {}
            if hasattr(INTEL, "dossier"):
                return INTEL.dossier(sender) or {}
        except Exception:
            pass
        return {}

    @staticmethod
    def _thread_history(thread_id) -> list:
        if not thread_id:
            return []
        try:
            import iron_mind_inbox_brain as IB
            if hasattr(IB, "get_thread"):
                t = IB.get_thread(thread_id) or {}
                return t.get("messages") or []
        except Exception:
            pass
        return []

    def generate_draft(self, opportunity: dict) -> dict:
        sender = opportunity.get("sender", "")
        subject = opportunity.get("subject", "")
        dossier = self._customer_dossier(sender)
        history = self._thread_history(opportunity.get("thread_id"))

        spec = {
            "to": sender,
            "subject": ("Re: " + subject) if subject and not subject.lower().startswith("re:") else subject,
            "context": {"dossier_keys": sorted(dossier.keys()),
                        "thread_messages": len(history)},
        }

        # Try the registered email_draft tool. If unavailable, fall back to
        # a plain template so the queue isn't blocked on tool registration.
        body_text = None
        try:
            fn = self._draft_fn
            if fn is None:
                try:
                    import iron_mind_tools as TOOLS
                    fn = (TOOLS.TOOL_IMPLS or {}).get("email_draft")
                except Exception:
                    fn = None
            if fn is not None:
                payload = {"to": spec["to"], "subject": spec["subject"],
                           "context_summary": (
                               f"customer={sender}\n"
                               f"dossier_keys={', '.join(sorted(dossier.keys())) or '(none)'}\n"
                               f"thread_messages={len(history)}\n"
                               f"original_subject={subject}\n"
                               f"original_preview={opportunity.get('preview','')[:600]}"
                           ),
                           "tone": "professional, brief, action-oriented"}
                r = fn(**payload) if callable(fn) else None
                if isinstance(r, dict) and r.get("body"):
                    body_text = r["body"]
                elif isinstance(r, str):
                    body_text = r
        except Exception as e:
            _LOG(f"[L6] email_draft tool unavailable: {e}")

        if not body_text:
            body_text = (f"Hi,\n\nThanks for reaching out about "
                         f"\"{subject}\". I'll review and get back to you "
                         f"with specifics shortly.\n\nBest,\nAlex")

        return {"draft_id": opportunity["draft_id"],
                "kind": "inbox_reply",
                "spec": spec,
                "body": body_text,
                "subject": spec["subject"],
                "to": spec["to"],
                "context": {
                    "sender": sender,
                    "subject": subject,
                    "preview": opportunity.get("preview", "")[:1000],
                    "dossier": dossier,
                    "thread_msg_count": len(history),
                }}


# ════════════════════════════════════════════════════════════════
# ARPortalDetector — AR > 30d, no contact 7d, no dispute/plan.
# ════════════════════════════════════════════════════════════════

class ARPortalDetector:
    @staticmethod
    def _ts_age_days(iso: str) -> float:
        try:
            t = datetime.fromisoformat(iso)
            if t.tzinfo is None:
                t = t.replace(tzinfo=PACIFIC)
            return (_now() - t).total_seconds() / 86400.0
        except Exception:
            return 1e9

    def detect(self) -> list:
        # Pull AR aging from ops bridge.
        ar_records = []
        try:
            import iron_mind_ops_client as OPS
            if hasattr(OPS, "get_ar_aging_detail"):
                ar_records = OPS.get_ar_aging_detail() or []
            elif hasattr(OPS, "get_ar_aging"):
                # shape may be summary; try to dig in.
                d = OPS.get_ar_aging() or {}
                ar_records = d.get("invoices") or d.get("rows") or []
        except Exception:
            pass

        opps = []
        existing = set()
        if os.path.isdir(PENDING_DRAFTS_DIR):
            for fn in os.listdir(PENDING_DRAFTS_DIR):
                if fn.endswith(".md"):
                    existing.add(fn[:-3])

        for inv in ar_records:
            if len(opps) >= MAX_AR_PORTAL_DRAFTS_PER_CYCLE:
                break
            try:
                age_days = float(inv.get("age_days")
                                  or inv.get("days_outstanding") or 0)
            except Exception:
                age_days = 0.0
            if age_days < AR_AGE_DAYS:
                continue
            if (inv.get("status") or "").lower() in ("paid", "closed",
                                                       "void"):
                continue
            if inv.get("dispute") or inv.get("disputed"):
                continue
            if (inv.get("payment_plan_active")
                    or inv.get("on_payment_plan")):
                continue
            last_contact = (inv.get("last_contact_at")
                             or inv.get("last_touch_at"))
            if last_contact and self._ts_age_days(last_contact) < AR_NO_CONTACT_DAYS:
                continue
            sender = (inv.get("customer_email")
                       or inv.get("contact_email") or "").lower()
            if not sender:
                continue
            seed = f"ar:{sender}:{inv.get('invoice_id') or inv.get('id') or ''}"
            did = _short_id(seed)
            if did in existing:
                continue
            opps.append({"draft_id": did,
                         "kind": "ar_portal_pointer",
                         "customer_email": sender,
                         "customer_name": inv.get("customer_name") or "",
                         "invoice_id": inv.get("invoice_id") or inv.get("id"),
                         "amount_due": (inv.get("amount_due")
                                         or inv.get("balance")),
                         "age_days": age_days,
                         "last_contact_at": last_contact})
        return opps


# ════════════════════════════════════════════════════════════════
# ARPortalDrafter — generate portal-pointer email body.
# ════════════════════════════════════════════════════════════════

class ARPortalDrafter:
    def generate_draft(self, opportunity: dict) -> dict:
        portal = _portal_url() or "(AR portal URL not configured)"
        name = opportunity.get("customer_name") or ""
        amount = opportunity.get("amount_due")
        amount_str = f"${float(amount):,.2f}" if amount else "the outstanding balance"
        invoice = opportunity.get("invoice_id") or "(invoice id missing)"
        days = opportunity.get("age_days") or AR_AGE_DAYS
        body = (
            f"Hi{(' ' + name) if name else ''},\n\n"
            f"Quick note — invoice {invoice} ({amount_str}) is now "
            f"{int(days)} days outstanding. To make payment easy, you can "
            f"use our self-serve portal here:\n\n"
            f"  {portal}\n\n"
            f"If anything's unclear or there's a hold-up on your end, just "
            f"reply and I'll sort it.\n\nThanks,\nAlex"
        )
        return {"draft_id": opportunity["draft_id"],
                "kind": "ar_portal_pointer",
                "to": opportunity.get("customer_email"),
                "subject": f"Quick payment link — invoice {invoice}",
                "body": body,
                "context": opportunity}


# ════════════════════════════════════════════════════════════════
# DraftQueue — write/load/expire pending drafts.
# ════════════════════════════════════════════════════════════════

class DraftQueue:
    def __init__(self, dir_path: str = PENDING_DRAFTS_DIR):
        self.dir = dir_path

    def _path(self, draft_id: str) -> str:
        return os.path.join(self.dir, f"{draft_id}.md")

    def write(self, draft: dict) -> str:
        _ensure_dirs()
        spec = self._render(draft)
        p = self._path(draft["draft_id"])
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write(spec)
        except Exception as e:
            _LOG(f"[L6] could not write draft {p}: {e}")
        return p

    @staticmethod
    def _render(draft: dict) -> str:
        ctx = draft.get("context") or {}
        ctx_lines = "\n".join(f"  {k}: {str(v)[:240]}"
                               for k, v in ctx.items() if k != "thread_history")
        return (
            f"---\n"
            f"draft_id: {draft.get('draft_id')}\n"
            f"kind: {draft.get('kind')}\n"
            f"to: {draft.get('to')}\n"
            f"subject: {draft.get('subject')}\n"
            f"created_at: {_now().isoformat()}\n"
            f"expires_at: {(_now() + timedelta(seconds=DRAFT_TTL_SEC)).isoformat()}\n"
            f"---\n\n"
            f"## Body\n\n{draft.get('body','')}\n\n"
            f"## Context\n{ctx_lines}\n"
        )

    def list(self) -> list:
        if not os.path.isdir(self.dir):
            return []
        out = []
        for fn in sorted(os.listdir(self.dir)):
            if not fn.endswith(".md"):
                continue
            p = os.path.join(self.dir, fn)
            try:
                with open(p, "r", encoding="utf-8") as f:
                    raw = f.read()
            except Exception:
                continue
            d = self._parse_meta(raw)
            d["draft_id"] = fn[:-3]
            d["path"] = p
            out.append(d)
        return out

    @staticmethod
    def _parse_meta(raw: str) -> dict:
        meta = {}
        m = re.match(r"^---\n([\s\S]*?)\n---\n", raw)
        if m:
            for line in m.group(1).splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
        return meta

    @staticmethod
    def _parse_body(raw: str) -> str:
        """4.5.5: Extract the ## Body section from the rendered markdown file.
        Returns empty string if not found."""
        m = re.search(r"## Body\n\n([\s\S]*?)\n\n##", raw)
        if m:
            return m.group(1).strip()
        # Fallback: everything after --- frontmatter block
        m2 = re.search(r"^---\n[\s\S]*?\n---\n\n(.*)$", raw, re.DOTALL)
        if m2:
            return m2.group(1).strip()
        return ""

    def get(self, draft_id: str) -> dict | None:
        p = self._path(draft_id)
        if not os.path.isfile(p):
            return None
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = f.read()
        except Exception:
            return None
        meta = self._parse_meta(raw)
        meta["draft_id"] = draft_id
        meta["path"] = p
        meta["raw"] = raw
        # 4.5.5: populate "body" from parsed markdown so preview + send use clean text
        meta["body"] = self._parse_body(raw)
        return meta

    def remove(self, draft_id: str) -> bool:
        p = self._path(draft_id)
        if not os.path.isfile(p):
            return False
        try:
            os.remove(p)
            return True
        except Exception:
            return False

    def expire_old(self) -> int:
        n = 0
        for d in self.list():
            try:
                exp = d.get("expires_at")
                if exp:
                    t = datetime.fromisoformat(exp)
                    if t.tzinfo is None:
                        t = t.replace(tzinfo=PACIFIC)
                    if _now() > t:
                        if self.remove(d["draft_id"]):
                            _append_jsonl(AUDIT_F,
                                           {"draft_id": d["draft_id"],
                                            "outcome": "expired"})
                            n += 1
            except Exception:
                continue
        return n


# ════════════════════════════════════════════════════════════════
# ApprovalGate — Telegram preview, ONCE per draft (HIGH severity).
# ════════════════════════════════════════════════════════════════

class ApprovalGate:
    def __init__(self, tg_send_fn=None):
        self._tg = tg_send_fn or _TG_SEND

    def preview(self, draft: dict) -> bool:
        if self._tg is None:
            _LOG(f"[L6] no tg_send wired — skipping preview for {draft.get('draft_id')}")
            return False
        body = (draft.get("body") or "")[:200].replace("\n", " ")
        msg = (f"[L6 DRAFT {draft.get('draft_id')}] "
               f"To: {draft.get('to')} | "
               f"Subject: {draft.get('subject')} | "
               f"Preview: {body}. "
               f"/approve_draft {draft.get('draft_id')} sends. "
               f"/reject_draft {draft.get('draft_id')} [reason] discards.")
        try:
            self._tg(msg, tag="L6_DRAFT", severity="HIGH")
        except TypeError:
            self._tg(msg)
        return True


# ════════════════════════════════════════════════════════════════
# Public entry — daily cycle (called from self_audit.run_daily_audit)
# ════════════════════════════════════════════════════════════════

def run_l6_cycle() -> dict:
    """Daily L6 cycle. Capped at 5 inbox drafts + 5 AR pointer drafts.

    24h SHADOW MODE: drafts are logged to data/l6_shadow_log.jsonl as
    `would_queue` records and NOT actually queued or surfaced. After
    the shadow window closes, real queueing begins.

    OUTBOUND GATE (Step 15): autonomous L6 cycles are blocked unless
    called within a user_chat turn. The cycle logs signals to Alex via
    Telegram but does NOT initiate any Graph API calls."""
    # OUTBOUND GATE -- block autonomous L6 from touching Graph API.
    try:
        import iron_mind_outbound_gate as _OG
        origin = _OG.get_turn_origin()
        if origin != "user_chat":
            _LOG(
                f"[L6] run_l6_cycle BLOCKED by outbound gate "
                f"(turn_origin={origin!r}). "
                f"L6 autonomy disabled per Step 15. "
                f"Alex must request drafts explicitly via Telegram."
            )
            return {"ok": False, "blocked": True, "turn_origin": origin,
                    "reason": "outbound_gate: autonomous L6 cycle blocked"}
    except ImportError:
        pass  # gate module missing -- fail open until deployed
    _ensure_dirs()
    shadow = _shadow_active()
    summary = {"shadow": shadow,
               "inbox_drafts_made": 0,
               "ar_drafts_made": 0,
               "previewed": 0,
               "shadow_logged": 0,
               "expired": 0}

    queue = DraftQueue()
    summary["expired"] = queue.expire_old()
    gate = ApprovalGate(tg_send_fn=_TG_SEND)

    inbox_dets = DraftDetector().detect()
    inbox_drafter = DraftGenerator()
    for opp in inbox_dets:
        try:
            d = inbox_drafter.generate_draft(opp)
        except Exception as e:
            _LOG(f"[L6] generate_draft failed: {e}")
            continue
        if shadow:
            _append_jsonl(SHADOW_LOG_F,
                          {"action": "would_queue",
                           "draft_id": d["draft_id"],
                           "kind": d["kind"],
                           "to": d.get("to"),
                           "subject": d.get("subject"),
                           "preview": (d.get("body") or "")[:200]})
            summary["shadow_logged"] += 1
        else:
            queue.write(d)
            if gate.preview(d):
                summary["previewed"] += 1
            summary["inbox_drafts_made"] += 1

    ar_dets = ARPortalDetector().detect()
    ar_drafter = ARPortalDrafter()
    for opp in ar_dets:
        try:
            d = ar_drafter.generate_draft(opp)
        except Exception as e:
            _LOG(f"[L6] AR drafter failed: {e}")
            continue
        if shadow:
            _append_jsonl(SHADOW_LOG_F,
                          {"action": "would_queue",
                           "draft_id": d["draft_id"],
                           "kind": d["kind"],
                           "to": d.get("to"),
                           "subject": d.get("subject"),
                           "preview": (d.get("body") or "")[:200]})
            summary["shadow_logged"] += 1
        else:
            queue.write(d)
            if gate.preview(d):
                summary["previewed"] += 1
            summary["ar_drafts_made"] += 1

    _LOG(f"[L6] cycle: shadow={shadow} "
         f"inbox={summary['inbox_drafts_made']} "
         f"ar={summary['ar_drafts_made']} "
         f"previewed={summary['previewed']} "
         f"shadow_logged={summary['shadow_logged']} "
         f"expired={summary['expired']}")
    return summary


# ════════════════════════════════════════════════════════════════
# Slash-command helpers (called from iron_mind_v6.py).
# ════════════════════════════════════════════════════════════════

def list_drafts() -> dict:
    queue = DraftQueue()
    drafts = queue.list()
    return {"ok": True, "drafts": drafts, "count": len(drafts)}


def approve_draft(draft_id: str) -> dict:
    """Approve a queued draft. We do NOT auto-send from here — we hand
    off to the email_send tool if available; otherwise audit + retain."""
    queue = DraftQueue()
    d = queue.get(draft_id)
    if not d:
        return {"ok": False, "error": "draft not found"}
    sent = False
    send_err = None
    try:
        import iron_mind_tools as TOOLS
        send_fn = (TOOLS.TOOL_IMPLS or {}).get("email_send")
        if callable(send_fn):
            # 4.5.5: send parsed body text, not the raw markdown file
            email_body = d.get("body") or DraftQueue._parse_body(d.get("raw", ""))
            r = send_fn(to=d.get("to"), subject=d.get("subject"),
                         body=email_body)
            sent = bool(r and r.get("ok"))
            send_err = (r or {}).get("error")
    except Exception as e:
        send_err = str(e)
    queue.remove(draft_id)
    _append_jsonl(AUDIT_F, {"draft_id": draft_id,
                              "outcome": "approved",
                              "sent": sent,
                              "send_error": send_err})
    return {"ok": True, "draft_id": draft_id, "sent": sent,
            "send_error": send_err}


def reject_draft(draft_id: str, reason: str = "") -> dict:
    queue = DraftQueue()
    if not queue.get(draft_id):
        return {"ok": False, "error": "draft not found"}
    queue.remove(draft_id)
    _append_jsonl(AUDIT_F, {"draft_id": draft_id,
                              "outcome": "rejected",
                              "reason": reason})
    return {"ok": True, "draft_id": draft_id, "reason": reason}


def draft_audit(limit: int = 20) -> dict:
    out = []
    if os.path.isfile(AUDIT_F):
        try:
            with open(AUDIT_F, "r", encoding="utf-8") as f:
                lines = f.readlines()
            for line in lines[-limit:]:
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
        except Exception:
            pass
    return {"ok": True, "events": out, "count": len(out)}


# ════════════════════════════════════════════════════════════════
# Smoke test
# ════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    r = run_l6_cycle()
    print(json.dumps(r, indent=2, default=str))
