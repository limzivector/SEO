"""
Iron Mind v8.0 — Microsoft Graph integration

Email + Calendar + Microsoft To Do across multiple Microsoft accounts.

CRITICAL CONSTRAINT: Iron Mind NEVER sends email. The Mail.Send scope is
intentionally NOT requested. Iron Mind composes drafts; the drafts land in
the user's Outlook Drafts folder; the user opens Outlook and clicks Send
themselves. Microsoft enforces the boundary at the API level.

Calendar IS allowed to send invites (Calendars.ReadWrite includes attendee
notification). Each calendar invite is gated as HIGH risk by the perms
layer so the user still confirms each one.

OAuth flow: device code. First time any tool runs for an account that
isn't connected, the tool returns instructions to visit microsoft.com/devicelogin
with a code. User authenticates in their browser; Iron Mind polls for the token.

Tokens persist to data/ms_tokens.json with refresh-token rotation. Access
tokens expire in ~1h; refresh tokens last ~90 days of inactivity.

Module supports MULTIPLE ACCOUNTS by label. Each tool takes an `account`
parameter. Connected accounts are labeled: 'vec' (Alex@vectorinstallations.com),
'bmg' (Alex@businessmoving.com).
Default account for all tools is 'vec'. NEVER use 'work', 'personal', 'vector', or 'stu' — those labels do not exist.

The Client ID comes from the user's Azure AD app registration — see the
setup notes in the conversation that birthed this file.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
TOKENS_FILE = os.path.join(DATA_DIR, "ms_tokens.json")
PENDING_AUTH_FILE = os.path.join(DATA_DIR, "ms_pending_auth.json")

# Tenant 'common' allows both work AND personal MS accounts on the same app.
DEFAULT_TENANT = "common"
SCOPES = "Mail.ReadWrite Calendars.ReadWrite Tasks.ReadWrite User.Read offline_access"
GRAPH_BASE = "https://graph.microsoft.com/v1.0"

_lock = threading.Lock()
_LOG = print
_TG_SEND = None  # injected at boot for sending device-code messages

def configure(log_fn=None, tg_send_fn=None):
    global _LOG, _TG_SEND
    if log_fn: _LOG = log_fn
    if tg_send_fn: _TG_SEND = tg_send_fn

# ════════════════════════════════════════════════════════════════
# TOKEN STORE — multi-account
# ════════════════════════════════════════════════════════════════

def _load_tokens() -> dict:
    if not os.path.exists(TOKENS_FILE):
        return {}
    try:
        with open(TOKENS_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception as e:
        _LOG(f"[MSGRAPH] failed to load tokens: {e}")
        return {}

def _save_tokens(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with _lock:
        tmp = TOKENS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, TOKENS_FILE)

def _now_utc():
    return datetime.now(timezone.utc)

def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")

# ════════════════════════════════════════════════════════════════
# OAUTH — device code flow
# ════════════════════════════════════════════════════════════════

def _post_form(url: str, data: dict) -> dict:
    """POST application/x-www-form-urlencoded and return JSON."""
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try: payload = json.loads(e.read())
        except Exception: payload = {"error": "http", "error_description": str(e)}
        payload["_status"] = e.code
        return payload


def _device_code_init(client_id: str, tenant: str = DEFAULT_TENANT) -> dict:
    """Step 1: ask Microsoft for a device code + user code + URL."""
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode"
    return _post_form(url, {"client_id": client_id, "scope": SCOPES})


def _device_code_poll(client_id: str, device_code: str, tenant: str = DEFAULT_TENANT) -> dict:
    """Step 2: poll for the user finishing auth in their browser."""
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    return _post_form(url, {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        "client_id": client_id,
        "device_code": device_code,
    })


def add_account(label: str, client_id: str, tenant: str = DEFAULT_TENANT) -> dict:
    """Initiate device-code flow for a new account. Returns the URL + code
    the user needs to visit. Iron Mind will Telegram-send these AND poll
    in a background thread for completion. Once authenticated, tokens are
    saved under `label`."""
    if not label or not client_id:
        return {"ok": False, "error": "label and client_id required"}
    init = _device_code_init(client_id, tenant)
    if "device_code" not in init:
        return {"ok": False, "error": init.get("error_description", "device-code init failed"),
                "raw": init}
    # Persist pending auth state so we can resume if Iron Mind restarts mid-auth
    pending = _load_pending()
    pending[label] = {
        "client_id": client_id, "tenant": tenant,
        "device_code": init["device_code"],
        "user_code": init["user_code"],
        "interval": init.get("interval", 5),
        "started_at": _iso(_now_utc()),
        "expires_in": init.get("expires_in", 900),
    }
    _save_pending(pending)

    # Spawn poller thread
    threading.Thread(target=_poll_until_done, args=(label,), daemon=True).start()

    msg = (
        f"Authenticate Microsoft account '{label}':\n"
        f"1. Go to: {init.get('verification_uri', 'https://microsoft.com/devicelogin')}\n"
        f"2. Enter code: {init['user_code']}\n"
        f"3. Sign in with the {label} account.\n"
        f"4. Approve permissions.\n"
        f"I'll auto-detect when you're done — usually within a minute. "
        f"This code expires in ~15 min."
    )
    if _TG_SEND:
        try: _TG_SEND(msg, tag="MSGRAPH_AUTH")
        except Exception: pass
    return {
        "ok": True, "label": label,
        "verification_uri": init.get("verification_uri", "https://microsoft.com/devicelogin"),
        "user_code": init["user_code"],
        "expires_in": init.get("expires_in", 900),
        "summary": msg,
    }


def _load_pending() -> dict:
    if not os.path.exists(PENDING_AUTH_FILE): return {}
    try:
        with open(PENDING_AUTH_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception: return {}

def _save_pending(d: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(PENDING_AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)


def _poll_until_done(label: str):
    """Background thread: keep asking Microsoft until the user completes auth or codes expire."""
    pending = _load_pending().get(label)
    if not pending: return
    started = datetime.fromisoformat(pending["started_at"])
    expires_at = started + timedelta(seconds=pending["expires_in"])
    interval = max(2, int(pending.get("interval", 5)))
    while True:
        if _now_utc() >= expires_at:
            _LOG(f"[MSGRAPH] device code expired for {label}")
            if _TG_SEND:
                try: _TG_SEND(f"Microsoft auth code for '{label}' expired. Run add_account again to retry.", tag="MSGRAPH_AUTH")
                except Exception: pass
            p = _load_pending(); p.pop(label, None); _save_pending(p)
            return
        time.sleep(interval)
        r = _device_code_poll(pending["client_id"], pending["device_code"], pending["tenant"])
        if "access_token" in r:
            tokens = _load_tokens()
            tokens[label] = {
                "client_id": pending["client_id"],
                "tenant": pending["tenant"],
                "access_token": r["access_token"],
                "refresh_token": r.get("refresh_token"),
                "expires_at": _iso(_now_utc() + timedelta(seconds=int(r.get("expires_in", 3600)) - 60)),
                "scope": r.get("scope", SCOPES),
                "obtained_at": _iso(_now_utc()),
            }
            _save_tokens(tokens)
            p = _load_pending(); p.pop(label, None); _save_pending(p)
            _LOG(f"[MSGRAPH] {label} account connected")
            # Try to identify the user
            who = _graph_get(label, "/me")
            email = (who.get("userPrincipalName") if isinstance(who, dict) else "") or ""
            tokens[label]["user_email"] = email
            _save_tokens(tokens)
            if _TG_SEND:
                try: _TG_SEND(f"Microsoft account '{label}' connected ({email}). Email + calendar + To Do tools live.", tag="MSGRAPH_AUTH")
                except Exception: pass
            return
        err = r.get("error", "")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval = min(interval + 5, 30)
            continue
        if err in ("expired_token", "code_expired", "authorization_declined", "bad_verification_code"):
            _LOG(f"[MSGRAPH] device-code poll fatal: {err}")
            p = _load_pending(); p.pop(label, None); _save_pending(p)
            if _TG_SEND:
                try: _TG_SEND(f"Microsoft auth for '{label}' failed: {err}. Run add_account again.", tag="MSGRAPH_AUTH")
                except Exception: pass
            return
        # Unknown error — log + retry once or twice
        _LOG(f"[MSGRAPH] poll unknown error: {r}")


def _refresh_token(label: str) -> dict:
    """Exchange refresh_token for new access_token. Updates tokens file."""
    if label == "vec":
        label = "vector"
    tokens = _load_tokens()
    t = tokens.get(label)
    if not t: return {"ok": False, "error": f"unknown account '{label}'"}
    if not t.get("refresh_token"):
        return {"ok": False, "error": f"no refresh_token for '{label}' — re-auth required"}
    url = f"https://login.microsoftonline.com/{t.get('tenant', DEFAULT_TENANT)}/oauth2/v2.0/token"
    r = _post_form(url, {
        "grant_type": "refresh_token",
        "client_id": t["client_id"],
        "refresh_token": t["refresh_token"],
        "scope": SCOPES,
    })
    if "access_token" not in r:
        return {"ok": False, "error": r.get("error_description", "refresh failed"), "raw": r}
    t["access_token"] = r["access_token"]
    if r.get("refresh_token"):
        t["refresh_token"] = r["refresh_token"]
    t["expires_at"] = _iso(_now_utc() + timedelta(seconds=int(r.get("expires_in", 3600)) - 60))
    tokens[label] = t
    _save_tokens(tokens)
    return {"ok": True}


def _ensure_token(label: str) -> dict:
    """Return access_token, refreshing if expired. {ok, token} or {ok: False, error}."""
    if label == "vec":
        label = "vector"
    tokens = _load_tokens()
    t = tokens.get(label)
    if not t:
        return {"ok": False, "error": f"account '{label}' not connected. Call add_account('{label}', '<client_id>') first."}
    try:
        exp = datetime.fromisoformat(t["expires_at"])
        if exp <= _now_utc():
            r = _refresh_token(label)
            if not r.get("ok"): return r
            t = _load_tokens()[label]
    except Exception as e:
        return {"ok": False, "error": f"token state corrupt: {e}"}
    return {"ok": True, "token": t["access_token"]}

# ════════════════════════════════════════════════════════════════
# GRAPH HTTP HELPERS
# ════════════════════════════════════════════════════════════════

def _graph_request(label: str, method: str, path: str, body: dict = None,
                   query: dict = None) -> dict:
    """Make an authenticated request. Auto-refresh on 401."""
    tok = _ensure_token(label)
    if not tok.get("ok"): return {"ok": False, "error": tok["error"]}
    url = GRAPH_BASE + path
    if query:
        url += "?" + urllib.parse.urlencode(query, quote_via=urllib.parse.quote)
    headers = {
        "Authorization": f"Bearer {tok['token']}",
        "Accept": "application/json",
        "Prefer": 'IdType="ImmutableId"'
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode("utf-8")
            if not text.strip(): return {"ok": True, "status": r.status, "data": None}
            return {"ok": True, "status": r.status, "data": json.loads(text)}
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read() or "{}")
        except Exception:
            err_body = {}
        # 401 — try one refresh + retry
        if e.code == 401:
            r2 = _refresh_token(label)
            if r2.get("ok"):
                return _graph_request(label, method, path, body, query)
        return {"ok": False, "status": e.code,
                "error": err_body.get("error", {}).get("message") or str(e),
                "raw": err_body}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _graph_get(label: str, path: str, query: dict = None) -> dict:
    r = _graph_request(label, "GET", path, query=query)
    return r.get("data") if r.get("ok") else r

# ════════════════════════════════════════════════════════════════
# ACCOUNT TOOLS
# ════════════════════════════════════════════════════════════════

def list_accounts() -> dict:
    """List connected Microsoft accounts."""
    tokens = _load_tokens()
    out = []
    for label, t in tokens.items():
        out.append({
            "label": label,
            "user_email": t.get("user_email", "?"),
            "tenant": t.get("tenant"),
            "expires_at": t.get("expires_at"),
        })
    return {"ok": True, "count": len(out), "accounts": out}


def remove_account(label: str) -> dict:
    """Disconnect an account (deletes its tokens)."""
    tokens = _load_tokens()
    if label not in tokens:
        return {"ok": False, "error": f"no account '{label}'"}
    del tokens[label]
    _save_tokens(tokens)
    return {"ok": True, "summary": f"removed account {label}"}

# ════════════════════════════════════════════════════════════════
# EMAIL — read + draft only. NEVER send.
# ════════════════════════════════════════════════════════════════

def email_read_recent(account: str = "vec", limit: int = 10, folder: str = "Inbox",
                       unread_only: bool = False) -> dict:
    """Read recent emails from a folder. Read-only."""
    q = {"$top": min(int(limit or 10), 50),
         "$select": "id,subject,from,receivedDateTime,bodyPreview,isRead,importance",
         "$orderby": "receivedDateTime desc"}
    if unread_only: q["$filter"] = "isRead eq false"
    r = _graph_request(account, "GET",
                       f"/me/mailFolders/{urllib.parse.quote(folder)}/messages",
                       query=q)
    if not r.get("ok"): return r
    msgs = (r.get("data") or {}).get("value", [])
    return {"ok": True, "count": len(msgs), "messages": [
        {"id": m["id"], "subject": m.get("subject", ""),
         "from": (m.get("from") or {}).get("emailAddress", {}).get("address", ""),
         "from_name": (m.get("from") or {}).get("emailAddress", {}).get("name", ""),
         "received": m.get("receivedDateTime", ""),
         "preview": (m.get("bodyPreview") or "")[:300],
         "unread": not m.get("isRead", True),
         "importance": m.get("importance", "normal")}
        for m in msgs]}


def email_search(account: str = "vec", query: str = "", limit: int = 15) -> dict:
    """Full-text search across mail. Uses Microsoft Search."""
    if not query: return {"ok": False, "error": "query required"}
    q = {"$top": min(int(limit or 15), 50),
         "$select": "id,subject,from,receivedDateTime,bodyPreview",
         "$search": f"\"{query}\""}
    r = _graph_request(account, "GET", "/me/messages", query=q)
    if not r.get("ok"): return r
    msgs = (r.get("data") or {}).get("value", [])
    return {"ok": True, "count": len(msgs), "messages": [
        {"id": m["id"], "subject": m.get("subject", ""),
         "from": (m.get("from") or {}).get("emailAddress", {}).get("address", ""),
         "received": m.get("receivedDateTime", ""),
         "preview": (m.get("bodyPreview") or "")[:300]} for m in msgs]}


def email_get(account: str = "vec", message_id: str = "") -> dict:
    """Full body of one email."""
    if not message_id: return {"ok": False, "error": "message_id required"}
    r = _graph_request(account, "GET",
                       f"/me/messages/{urllib.parse.quote(message_id)}",
                       query={"$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,body,importance,isRead,conversationId"})
    if not r.get("ok"): return r
    m = r.get("data") or {}
    return {"ok": True,
            "id": m.get("id"),
            "subject": m.get("subject", ""),
            "from": (m.get("from") or {}).get("emailAddress", {}).get("address", ""),
            "to": [a.get("emailAddress", {}).get("address", "") for a in (m.get("toRecipients") or [])],
            "cc": [a.get("emailAddress", {}).get("address", "") for a in (m.get("ccRecipients") or [])],
            "received": m.get("receivedDateTime", ""),
            "body": (m.get("body") or {}).get("content", "")[:8000],
            "body_type": (m.get("body") or {}).get("contentType", "html"),
            "importance": m.get("importance", "normal"),
            "unread": not m.get("isRead", True),
            "conversation_id": m.get("conversationId", "")}


def _build_recipients(addresses) -> list:
    """Normalize a list/string of email addresses into Graph format."""
    if not addresses: return []
    if isinstance(addresses, str):
        addresses = [a.strip() for a in addresses.replace(";", ",").split(",") if a.strip()]
    return [{"emailAddress": {"address": a}} for a in addresses]


def email_draft(account: str = "vec", to=None, subject: str = "", body: str = "",
                cc=None, bcc=None, importance: str = "normal",
                reply_to_message_id: str = None) -> dict:
    """Compose a NEW draft email. Lands in the user's Drafts folder.
    Iron Mind NEVER sends -- user opens Outlook to review and click Send.

    If reply_to_message_id is provided, this creates a reply draft instead."""
    # OUTBOUND GATE (Step 15) -- block autonomous draft attempts.
    # OutboundGateBlocked is NOT ImportError; it propagates naturally if raised.
    try:
        import iron_mind_outbound_gate as _OG
        _dest = (to[0] if isinstance(to, list) and to else to) or f"(draft/{account})"
        _OG.require_explicit_instruction(str(_dest), "email_draft", "email_draft()")
        
        # Hardened Domain & Status-Aware Stale Estimate Follow-up Firewall
        origin = _OG.get_turn_origin()
        if origin != "user_chat":
            # 1. Domain firewall check for central billing dealers and existing clients
            blocked_domains = {
                "cfsinstall.com", "vertexbus.com", "sourcecoi.com",
                "uiinteriors.com", "unitedinteriors.com", "nbf.com",
                "emeraldblue.com"
            }
            all_recipients = []
            for r_list in (to, cc, bcc):
                if not r_list:
                    continue
                if isinstance(r_list, str):
                    r_list = [a.strip() for a in r_list.replace(";", ",").split(",") if a.strip()]
                for r in r_list:
                    if isinstance(r, dict):
                        addr = r.get("emailAddress", {}).get("address", "")
                    else:
                        addr = str(r)
                    if "@" in addr:
                        all_recipients.append(addr.lower().strip())

            for email_addr in all_recipients:
                domain = email_addr.split("@")[-1]
                if domain in blocked_domains:
                    raise _OG.OutboundGateBlocked(
                        f"Domain Firewall: Autonomous draft creation blocked for central billing dealer/client domain '{domain}' (recipient: {email_addr})"
                    )

            # 2. Sent estimate status check
            import re
            import iron_mind_supabase as supa
            content = f"{subject} {body}"
            matches = re.finditer(r'(?i)(VEC|BMG)-2026-\d+', content)
            for match in matches:
                doc_no = match.group(0).upper()
                # BMG estimates live in bmg_estimates (status "Sent" + sent_at),
                # Vector in estimates (status "sent" + client_company). Query the
                # RIGHT table per brand so the firewall covers BOTH -- a BMG doc
                # was previously looked up in `estimates`, never matched, and so
                # never blocked (2026-06-15).
                if doc_no.startswith("BMG"):
                    db_res = supa.supa_get("bmg_estimates", filter=f"doc_number=eq.{doc_no}", select="status,sent_at")
                    if db_res.get("ok") and db_res.get("rows"):
                        row = db_res["rows"][0]
                        if str(row.get("status", "")).lower() == "sent" or row.get("sent_at"):
                            raise _OG.OutboundGateBlocked(
                                f"Stale Estimate Firewall: autonomous draft follow-up blocked for sent BMG estimate '{doc_no}'"
                            )
                else:
                    db_res = supa.supa_get("estimates", filter=f"doc_number=eq.{doc_no}", select="status,client_company")
                    if db_res.get("ok") and db_res.get("rows"):
                        row = db_res["rows"][0]
                        if str(row.get("status", "")).lower() == "sent":
                            raise _OG.OutboundGateBlocked(
                                f"Stale Estimate Firewall: Autonomous draft follow-up blocked for sent estimate '{doc_no}' (client: {row.get('client_company', '')})"
                            )
    except _OG.OutboundGateBlocked:
        raise
    except ImportError:
        pass  # gate module missing -- fail open until module is deployed
    if reply_to_message_id:
        # Reply path — Microsoft creates a fully-formed draft with quoted history
        body_payload = {"comment": body or "",
                        "message": {
                            "toRecipients": _build_recipients(to) if to else None,
                            "ccRecipients": _build_recipients(cc),
                            "importance": importance,
                        }}
        # Strip None fields from message
        body_payload["message"] = {k: v for k, v in body_payload["message"].items() if v is not None}
        r = _graph_request(account, "POST",
                           f"/me/messages/{urllib.parse.quote(reply_to_message_id)}/createReply",
                           body=body_payload)
    else:
        # Auto-detect HTML so a branded/gold-standard draft RENDERS instead of showing
        # raw markup (6/27: an HTML draft shipped as Text and displayed the literal
        # <td> tags). Plain string checks (no `re` -- it's imported function-locally
        # below the gate and isn't bound on every path). A plain-text body stays Text.
        _bl = (body or "").lower()
        _is_html = any(t in _bl for t in ("<div", "<p>", "<p ", "<table", "<td", "<tr",
                                          "<span", "<br", "<a ", "<strong", "<b>",
                                          "<h1", "<h2", "<h3", "<ul", "<li", "<img"))
        msg = {
            "subject": subject or "(no subject)",
            "body": {"contentType": ("HTML" if _is_html else "Text"), "content": body or ""},
            "toRecipients": _build_recipients(to),
            "ccRecipients": _build_recipients(cc),
            "bccRecipients": _build_recipients(bcc),
            "importance": importance,
        }
        r = _graph_request(account, "POST", "/me/messages", body=msg)
    if not r.get("ok"): return r
    d = r.get("data") or {}
    web_link = d.get("webLink", "")
    return {"ok": True, "draft_id": d.get("id"), "web_link": web_link,
            "subject": d.get("subject", subject),
            "summary": f"draft saved to {account} Drafts. Open: {web_link}"}


def email_list_drafts(account: str = "vec", limit: int = 20) -> dict:
    return email_read_recent(account=account, limit=limit, folder="Drafts")


def email_get_draft(account: str = "vec", draft_id: str = "") -> dict:
    return email_get(account=account, message_id=draft_id)


def email_update_draft(account: str = "vec", draft_id: str = "", subject: str = None,
                       body: str = None, to=None, cc=None, bcc=None,
                       importance: str = None) -> dict:
    """Edit an existing draft. Pass only the fields you want to change."""
    # OUTBOUND GATE (Step 15) -- block autonomous draft edits.
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(f"(draft/{account}/{draft_id[:12]})",
                                         "email_update_draft", "email_update_draft()")
    except ImportError:
        pass
    if not draft_id: return {"ok": False, "error": "draft_id required"}
    payload = {}
    if subject is not None: payload["subject"] = subject
    if body is not None:
        # 2026-07-06: hardcoded "Text" rendered RAW HTML markup inside updated drafts
        # (client saw literal <div><span...> soup). Detect markup -> HTML, else Text.
        _ct = "HTML" if ("<" in body and ">" in body) else "Text"
        payload["body"] = {"contentType": _ct, "content": body}
    if to is not None: payload["toRecipients"] = _build_recipients(to)
    if cc is not None: payload["ccRecipients"] = _build_recipients(cc)
    if bcc is not None: payload["bccRecipients"] = _build_recipients(bcc)
    if importance is not None: payload["importance"] = importance
    if not payload: return {"ok": False, "error": "nothing to update"}
    r = _graph_request(account, "PATCH",
                       f"/me/messages/{urllib.parse.quote(draft_id)}",
                       body=payload)
    if not r.get("ok"): return r
    return {"ok": True, "draft_id": draft_id, "summary": f"updated draft {draft_id}"}


def email_delete_draft(account: str = "vec", draft_id: str = "") -> dict:
    """Remove a draft permanently."""
    if not draft_id: return {"ok": False, "error": "draft_id required"}
    r = _graph_request(account, "DELETE",
                       f"/me/messages/{urllib.parse.quote(draft_id)}")
    if not r.get("ok"): return r
    return {"ok": True, "summary": f"deleted draft {draft_id}"}

# ════════════════════════════════════════════════════════════════
# CALENDAR — read + create with attendee invites
# ════════════════════════════════════════════════════════════════

def calendar_list_events(account: str = "vec", days_ahead: int = 7,
                          days_back: int = 0) -> dict:
    """List events in a window around now. Times in user's timezone."""
    start = _now_utc() - timedelta(days=int(days_back or 0))
    end = _now_utc() + timedelta(days=int(days_ahead or 7))
    q = {"startDateTime": _iso(start), "endDateTime": _iso(end),
         "$top": "100",
         "$select": "id,subject,start,end,location,attendees,bodyPreview,isAllDay,organizer",
         "$orderby": "start/dateTime"}
    r = _graph_request(account, "GET", "/me/calendarView", query=q)
    if not r.get("ok"): return r
    items = (r.get("data") or {}).get("value", [])
    return {"ok": True, "count": len(items), "events": [
        {"id": e["id"], "subject": e.get("subject", ""),
         "start": (e.get("start") or {}).get("dateTime", ""),
         "tz": (e.get("start") or {}).get("timeZone", ""),
         "end": (e.get("end") or {}).get("dateTime", ""),
         "location": ((e.get("location") or {}).get("displayName") or ""),
         "attendees": [a.get("emailAddress", {}).get("address", "")
                       for a in (e.get("attendees") or [])],
         "preview": (e.get("bodyPreview") or "")[:200],
         "all_day": e.get("isAllDay", False),
         "organizer": (e.get("organizer") or {}).get("emailAddress", {}).get("address", "")}
        for e in items]}


def calendar_get_event(account: str = "vec", event_id: str = "") -> dict:
    if not event_id: return {"ok": False, "error": "event_id required"}
    r = _graph_request(account, "GET", f"/me/events/{urllib.parse.quote(event_id)}")
    if not r.get("ok"): return r
    return {"ok": True, "event": r.get("data")}


def _la_wall_clock(iso: str) -> str:
    """Normalize an ISO datetime to a naive LA wall-clock string for Graph's
    dateTimeTimeZone. Graph mis-times an event when `dateTime` carries its own
    offset AND a separate `timeZone` is set — so strip the offset (converting to
    America/Los_Angeles first if one is present). 2026-07-02 fix."""
    try:
        dt = datetime.fromisoformat(str(iso))
    except Exception:
        # unparseable — best-effort strip of a trailing offset/Z
        return str(iso).split("+")[0].split("Z")[0]
    if dt.tzinfo is not None:
        dt = dt.astimezone(ZoneInfo("America/Los_Angeles"))
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def calendar_create_event(account: str = "vec", subject: str = "", start: str = "",
                          end: str = "", attendees=None, location: str = "",
                          body: str = "", all_day: bool = False,
                          send_invites: bool = True, authorize: bool = False) -> dict:
    """Create a calendar event. If attendees are provided AND send_invites=True,
    Microsoft sends real invites. That's HIGH risk — gated by perms layer.

    start/end: ISO 8601 with timezone, e.g. '2026-05-08T15:00:00-07:00'.
    Or for all-day events, just YYYY-MM-DD."""
    if not subject or not start or not end:
        return {"ok": False, "error": "subject, start, end required"}

    # Build payload first so the preview is accurate
    if all_day:
        payload = {
            "subject": subject, "isAllDay": True,
            "start": {"dateTime": start[:10] + "T00:00:00", "timeZone": "America/Los_Angeles"},
            "end":   {"dateTime": end[:10] + "T00:00:00",   "timeZone": "America/Los_Angeles"},
            "body": {"contentType": "Text", "content": body or ""},
        }
    else:
        payload = {
            "subject": subject,
            "start": {"dateTime": _la_wall_clock(start), "timeZone": "America/Los_Angeles"},
            "end":   {"dateTime": _la_wall_clock(end),   "timeZone": "America/Los_Angeles"},
            "body": {"contentType": "Text", "content": body or ""},
        }
    if location: payload["location"] = {"displayName": location}
    attendee_list = _build_recipients(attendees) if attendees else []
    if attendee_list:
        for a in attendee_list:
            a["type"] = "required"
        payload["attendees"] = attendee_list

    # Risk gate: if attendees + send_invites → HIGH (sending email-like invites)
    if attendee_list and send_invites:
        try:
            import iron_mind_perms as PERMS
            preview = f"CREATE event {subject!r} on {start} with {len(attendee_list)} attendee(s); WILL SEND INVITES"
            g = PERMS.gate("calendar_create_event",
                           {"subject": subject, "attendees": attendees, "authorize": authorize},
                           PERMS.RISK_HIGH, preview)
            if g: return g
        except ImportError:
            pass  # perms not available; proceed (already authenticated)

    # Append ?sendInvites=true|false to control
    path = "/me/events"
    if attendee_list:
        path += f"?sendInvitations={'true' if send_invites else 'false'}"
    r = _graph_request(account, "POST", path, body=payload)
    if not r.get("ok"): return r
    e = r.get("data") or {}
    return {"ok": True, "event_id": e.get("id"), "web_link": e.get("webLink", ""),
            "subject": subject, "attendees_invited": len(attendee_list) if send_invites else 0,
            "summary": f"event created: {subject} ({start})"}


def calendar_cancel_event(account: str = "vec", event_id: str = "",
                           comment: str = "", authorize: bool = False) -> dict:
    """Cancel an event. If attendees exist, Outlook notifies them. HIGH risk."""
    if not event_id: return {"ok": False, "error": "event_id required"}
    try:
        import iron_mind_perms as PERMS
        g = PERMS.gate("calendar_cancel_event",
                       {"event_id": event_id, "authorize": authorize},
                       PERMS.RISK_HIGH, f"CANCEL event {event_id} (notifies attendees)")
        if g: return g
    except ImportError:
        pass
    r = _graph_request(account, "POST",
                       f"/me/events/{urllib.parse.quote(event_id)}/cancel",
                       body={"Comment": comment} if comment else {})
    if not r.get("ok"): return r
    return {"ok": True, "summary": f"cancelled event {event_id}"}

# ════════════════════════════════════════════════════════════════
# MICROSOFT TO DO
# ════════════════════════════════════════════════════════════════

def todo_list_lists(account: str = "vec") -> dict:
    """List the user's To Do lists."""
    r = _graph_request(account, "GET", "/me/todo/lists")
    if not r.get("ok"): return r
    items = (r.get("data") or {}).get("value", [])
    return {"ok": True, "count": len(items),
            "lists": [{"id": l["id"], "name": l.get("displayName", "")} for l in items]}


def todo_list_tasks(account: str = "vec", list_id: str = "",
                    completed: bool = False, limit: int = 50) -> dict:
    """List tasks in a list. Default: only incomplete tasks."""
    if not list_id: return {"ok": False, "error": "list_id required"}
    q = {"$top": min(int(limit or 50), 100),
         "$select": "id,title,status,importance,dueDateTime,createdDateTime,body"}
    if not completed:
        q["$filter"] = "status ne 'completed'"
    r = _graph_request(account, "GET",
                       f"/me/todo/lists/{urllib.parse.quote(list_id)}/tasks",
                       query=q)
    if not r.get("ok"): return r
    items = (r.get("data") or {}).get("value", [])
    return {"ok": True, "count": len(items), "tasks": [
        {"id": t["id"], "title": t.get("title", ""),
         "status": t.get("status", ""),
         "importance": t.get("importance", ""),
         "due": (t.get("dueDateTime") or {}).get("dateTime", ""),
         "preview": ((t.get("body") or {}).get("content") or "")[:200]}
        for t in items]}


def todo_create_task(account: str = "vec", list_id: str = "", title: str = "",
                     body: str = "", due: str = None, importance: str = "normal") -> dict:
    if not list_id or not title:
        return {"ok": False, "error": "list_id and title required"}
    payload = {"title": title, "importance": importance}
    if body: payload["body"] = {"contentType": "Text", "content": body}
    if due:
        payload["dueDateTime"] = {"dateTime": due, "timeZone": "America/Los_Angeles"}
    r = _graph_request(account, "POST",
                       f"/me/todo/lists/{urllib.parse.quote(list_id)}/tasks",
                       body=payload)
    if not r.get("ok"): return r
    t = r.get("data") or {}
    return {"ok": True, "task_id": t.get("id"), "summary": f"created task: {title}"}


def todo_complete_task(account: str = "vec", list_id: str = "", task_id: str = "") -> dict:
    if not list_id or not task_id:
        return {"ok": False, "error": "list_id and task_id required"}
    r = _graph_request(account, "PATCH",
                       f"/me/todo/lists/{urllib.parse.quote(list_id)}/tasks/{urllib.parse.quote(task_id)}",
                       body={"status": "completed"})
    if not r.get("ok"): return r
    return {"ok": True, "summary": f"completed task {task_id}"}


def todo_delete_task(account: str = "vec", list_id: str = "", task_id: str = "") -> dict:
    if not list_id or not task_id:
        return {"ok": False, "error": "list_id and task_id required"}
    r = _graph_request(account, "DELETE",
                       f"/me/todo/lists/{urllib.parse.quote(list_id)}/tasks/{urllib.parse.quote(task_id)}")
    if not r.get("ok"): return r
    return {"ok": True, "summary": f"deleted task {task_id}"}

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

MSGRAPH_TOOL_IMPLS = {
    # Account management
    "ms_add_account": add_account,
    "ms_list_accounts": list_accounts,
    "ms_remove_account": remove_account,
    # Email (drafts only — NEVER send)
    "email_read_recent": email_read_recent,
    "email_search": email_search,
    "email_get": email_get,
    "email_draft": email_draft,
    "email_list_drafts": email_list_drafts,
    "email_get_draft": email_get_draft,
    "email_update_draft": email_update_draft,
    "email_delete_draft": email_delete_draft,
    # Calendar
    "calendar_list_events": calendar_list_events,
    "calendar_get_event": calendar_get_event,
    "calendar_create_event": calendar_create_event,
    "calendar_cancel_event": calendar_cancel_event,
    # Microsoft To Do
    "todo_list_lists": todo_list_lists,
    "todo_list_tasks": todo_list_tasks,
    "todo_create_task": todo_create_task,
    "todo_complete_task": todo_complete_task,
    "todo_delete_task": todo_delete_task,
}

MSGRAPH_TOOL_SCHEMAS = [
    {"name": "ms_add_account", "description": "Connect a new Microsoft account via device-code OAuth. Sends the user a URL+code via Telegram. Polls in background until they complete auth. Account labels are: vector | bmg.",
     "parameters": {"type": "object", "properties": {
         "label": {"type": "string", "description": "Account label: vector | bmg"},
         "client_id": {"type": "string", "description": "Azure AD app Client ID"},
         "tenant": {"type": "string", "description": "Default 'common' for both work and personal"},
     }, "required": ["label", "client_id"]}},

    {"name": "ms_list_accounts", "description": "Show connected Microsoft accounts and their email addresses.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "ms_remove_account", "description": "Disconnect a Microsoft account (deletes its tokens).",
     "parameters": {"type": "object", "properties": {"label": {"type": "string"}}, "required": ["label"]}},

    {"name": "email_read_recent", "description": "Read recent emails from a folder. Read-only. Default folder is Inbox.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string", "description": "Account label: 'vec' (Alex@vectorinstallations.com) or 'bmg' (Alex@businessmoving.com). Default: 'vec'."},
         "limit": {"type": "integer", "description": "Default 10."},
         "folder": {"type": "string", "description": "Default 'Inbox'."},
         "unread_only": {"type": "boolean"},
     }, "required": []}},

    {"name": "email_search", "description": "Full-text search across all mail folders. Read-only.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string", "description": "vec | bmg | stu. Default: vec."}, "query": {"type": "string"}, "limit": {"type": "integer"},
     }, "required": ["query"]}},

    {"name": "email_get", "description": "Get the full body of one email by id. Read-only.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "message_id": {"type": "string"},
     }, "required": ["message_id"]}},

    {"name": "email_draft", "description": "Compose a NEW draft email. Lands in the user's Drafts folder. Iron Mind NEVER sends — the user opens Outlook to review and click Send. Pass reply_to_message_id to create a reply draft (preserves history).",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"},
         "to": {"description": "List of email addresses or comma-separated string."},
         "subject": {"type": "string"},
         "body": {"type": "string", "description": "Plain text or HTML."},
         "cc": {"description": "Optional"},
         "bcc": {"description": "Optional"},
         "importance": {"type": "string", "enum": ["low", "normal", "high"]},
         "reply_to_message_id": {"type": "string", "description": "Optional: id of the message to reply to."},
     }, "required": []}},

    {"name": "email_list_drafts", "description": "List existing drafts in the Drafts folder.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "limit": {"type": "integer"},
     }, "required": []}},

    {"name": "email_get_draft", "description": "Read a draft for review or refinement.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "draft_id": {"type": "string"},
     }, "required": ["draft_id"]}},

    {"name": "email_update_draft", "description": "Edit an existing draft. Pass only fields you want to change.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "draft_id": {"type": "string"},
         "subject": {"type": "string"}, "body": {"type": "string"},
         "to": {}, "cc": {}, "bcc": {}, "importance": {"type": "string"},
     }, "required": ["draft_id"]}},

    {"name": "email_delete_draft", "description": "Remove a draft permanently.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "draft_id": {"type": "string"},
     }, "required": ["draft_id"]}},

    {"name": "calendar_list_events", "description": "List events in a window around now (Pacific time).",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"},
         "days_ahead": {"type": "integer", "description": "Default 7."},
         "days_back": {"type": "integer", "description": "Default 0."},
     }, "required": []}},

    {"name": "calendar_get_event", "description": "Get full event details by id.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "event_id": {"type": "string"},
     }, "required": ["event_id"]}},

    {"name": "calendar_create_event", "description": "Create a calendar event. If attendees are passed AND send_invites=true, Microsoft sends real invites — that's HIGH risk and gated by the perms layer (you'll see a confirmation prompt unless autonomy=free). start/end are ISO 8601 with offset, e.g. '2026-05-08T15:00:00-07:00'.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"},
         "subject": {"type": "string"},
         "start": {"type": "string"}, "end": {"type": "string"},
         "attendees": {"description": "List of email addresses or comma-separated string. Optional."},
         "location": {"type": "string"},
         "body": {"type": "string"},
         "all_day": {"type": "boolean"},
         "send_invites": {"type": "boolean", "description": "Default true if attendees provided."},
         "authorize": {"type": "boolean"},
     }, "required": ["subject", "start", "end"]}},

    {"name": "calendar_cancel_event", "description": "Cancel a calendar event. Notifies attendees. HIGH risk.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"},
         "event_id": {"type": "string"},
         "comment": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["event_id"]}},

    {"name": "todo_list_lists", "description": "List the user's Microsoft To Do lists.",
     "parameters": {"type": "object", "properties": {"account": {"type": "string"}}, "required": []}},

    {"name": "todo_list_tasks", "description": "List tasks in a To Do list. Default: only incomplete.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "list_id": {"type": "string"},
         "completed": {"type": "boolean"}, "limit": {"type": "integer"},
     }, "required": ["list_id"]}},

    {"name": "todo_create_task", "description": "Add a task to a To Do list.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "list_id": {"type": "string"},
         "title": {"type": "string"}, "body": {"type": "string"},
         "due": {"type": "string", "description": "ISO datetime, Pacific tz."},
         "importance": {"type": "string"},
     }, "required": ["list_id", "title"]}},

    {"name": "todo_complete_task", "description": "Mark a To Do task complete.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "list_id": {"type": "string"}, "task_id": {"type": "string"},
     }, "required": ["list_id", "task_id"]}},

    {"name": "todo_delete_task", "description": "Delete a To Do task permanently.",
     "parameters": {"type": "object", "properties": {
         "account": {"type": "string"}, "list_id": {"type": "string"}, "task_id": {"type": "string"},
     }, "required": ["list_id", "task_id"]}},
]


def setup_cli(label: str, client_id: str = None) -> bool:
    """Interactive console-based device-code flow. Prints URL + code to stdout
    instead of Telegram. Synchronous — blocks until auth completes or expires.
    Used to pre-authenticate accounts before Iron Mind boots."""
    if not client_id:
        existing = _load_tokens()
        for _, t in existing.items():
            if t.get("client_id"):
                client_id = t["client_id"]
                break
        if not client_id:
            client_id = input("Client ID: ").strip()

    print(f"\n--- Connecting Microsoft account: {label} ---")
    print(f"Client ID: {client_id}\n")

    init = _device_code_init(client_id, DEFAULT_TENANT)
    if "device_code" not in init:
        print(f"ERROR: {init.get('error_description', 'device-code init failed')}")
        print(f"Raw: {init}")
        return False

    print(f"  1. Open in your browser: {init.get('verification_uri', 'https://microsoft.com/devicelogin')}")
    print(f"  2. Enter code: {init['user_code']}")
    print(f"  3. Sign in with the {label.upper()} account email")
    print(f"  4. Approve the permissions screen\n")
    print("Waiting for authentication", end="", flush=True)

    started = _now_utc()
    expires_at = started + timedelta(seconds=init.get("expires_in", 900))
    interval = max(2, int(init.get("interval", 5)))
    while _now_utc() < expires_at:
        time.sleep(interval)
        print(".", end="", flush=True)
        r = _device_code_poll(client_id, init["device_code"], DEFAULT_TENANT)
        if "access_token" in r:
            tokens = _load_tokens()
            tokens[label] = {
                "client_id": client_id, "tenant": DEFAULT_TENANT,
                "access_token": r["access_token"],
                "refresh_token": r.get("refresh_token"),
                "expires_at": _iso(_now_utc() + timedelta(seconds=int(r.get("expires_in", 3600)) - 60)),
                "scope": r.get("scope", SCOPES),
                "obtained_at": _iso(_now_utc()),
            }
            _save_tokens(tokens)
            who = _graph_get(label, "/me")
            email = (who.get("userPrincipalName") if isinstance(who, dict) else "") or "?"
            tokens[label]["user_email"] = email
            _save_tokens(tokens)
            print(f"\n\n  Authenticated as: {email}")
            print(f"  Saved as label: {label}")
            print(f"  Tokens at: {TOKENS_FILE}\n")
            return True
        err = r.get("error", "")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval = min(interval + 5, 30)
            continue
        if err:
            print(f"\n\nERROR: {err}")
            print(f"  {r.get('error_description', '')}")
            return False
    print("\n\nERROR: device code expired before sign-in completed.")
    return False


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 2 and sys.argv[1] == "setup":
        label_arg = sys.argv[2] if len(sys.argv) >= 3 else input("Account label (e.g. vector, bmg): ").strip()
        cid_arg = sys.argv[3] if len(sys.argv) >= 4 else None
        ok = setup_cli(label_arg, cid_arg)
        sys.exit(0 if ok else 1)
    if len(sys.argv) >= 2 and sys.argv[1] == "list":
        r = list_accounts()
        print(json.dumps(r, indent=2))
        sys.exit(0)
    if len(sys.argv) >= 2 and sys.argv[1] == "remove":
        label_arg = sys.argv[2] if len(sys.argv) >= 3 else input("Label to remove: ").strip()
        r = remove_account(label_arg)
        print(json.dumps(r, indent=2))
        sys.exit(0)
    # Default: self-check
    print(f"Tools: {len(MSGRAPH_TOOL_IMPLS)} | Schemas: {len(MSGRAPH_TOOL_SCHEMAS)}")
    assert len(MSGRAPH_TOOL_IMPLS) == len(MSGRAPH_TOOL_SCHEMAS)
    assert "Mail.Send" not in SCOPES, "SAFETY: Mail.Send must never be in scopes!"
    assert "Mail.ReadWrite" in SCOPES
    print("scopes OK (no Mail.Send):", SCOPES)
    print("\nUsage:")
    print("  python iron_mind_msgraph.py setup <label> [client_id]")
    print("  python iron_mind_msgraph.py list")
    print("  python iron_mind_msgraph.py remove <label>")
