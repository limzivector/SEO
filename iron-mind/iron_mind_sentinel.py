"""
iron_mind_sentinel.py — Phase 2A.60

Iron Mind's Autonomous Ops Watchdog.
"Something is broken. I know. I'm calling Cowork to fix it."

Every 10 minutes, Sentinel probes all external systems. When something breaks:
  1. Fires a Telegram alert to Ismael (immediate awareness, no action needed)
  2. Writes a structured fix_request to iron_mind_inbox.json — Cowork picks it up
     and fixes it autonomously without Ismael being involved
  3. Tracks open issues — no re-paging for the same issue for 2 hours
  4. Monitors for recovery — sends "resolved" TG when the system comes back

What it watches:
  - CRM public health endpoint (/api/health — entire deployment health)
  - Microsoft Graph Vector calendar auth (via CRM /api/graph-ping)
  - Supabase connectivity (direct REST ping)
  - Iron Mind module boot failures (modules that errored on startup)

Fix request message format (written to iron_mind_inbox.json):
  Cowork reads this and acts autonomously — no human needed to relay.

Architecture
  - Sentinel.start()         → spawns background thread
  - _sentinel_loop()         → every PROBE_INTERVAL_SEC, call _run_cycle()
  - _run_cycle()             → probe all systems, call _handle_result() per probe
  - _handle_result(probe)    → first failure? file issue. resolved? clear it.
  - _file_issue(key, brief)  → write to iron_mind_inbox + TG + open_issues log
  - _resolve_issue(key)      → clear open_issues, TG "resolved"
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
IM_INBOX = os.path.join(DATA_DIR, "iron_mind_inbox.json")
ISSUES_FILE = os.path.join(DATA_DIR, "sentinel_issues.json")

# Probe every 10 min. Re-page same issue no more than once per 4 hours.
PROBE_INTERVAL_SEC = 10 * 60
REPAGER_COOLDOWN_SEC = 4 * 60 * 60
# After resolving, suppress re-alert for 30 min (prevents oscillation noise)
RESOLVE_RECURRENCE_COOLDOWN_SEC = 30 * 60
# Must fail N consecutive probes (~1 hour) before filing an issue
FAILURE_THRESHOLD = 6

_log: Callable = print
_tg: Callable = lambda msg, **_: None
_lock = threading.Lock()
_running = False

# ── Endpoint registry — Iron Mind's institutional knowledge ──────────────────
# Each entry tells Sentinel *what to check*, *why it breaks*, *where to look*.

CRM_BASE = "https://myinstantbook.com"

ENDPOINT_REGISTRY = [
    {
        "key": "crm_health",
        "name": "CRM /api/health",
        "url": f"{CRM_BASE}/api/health",
        "method": "GET",
        "auth": None,  # public
        "expect_status": 200,
        "expect_json_ok": True,  # /api/health returns {"ok": bool} — validate body too (#86)
        "timeout": 15,
        "priority": "HIGH",
        "likely_file": "pipeline-management/app/api/health/route.ts",
        "fix_hint": (
            "If /api/health is down the entire Next.js deployment is dead. "
            "Check Vercel dashboard for build failure or function crash. "
            "Look at the most recent Vercel deployment — likely a compile error."
        ),
    },
]

# Microsoft Graph connectivity check (Vector calendar auth — replaces Maton)

# Supabase connectivity check
SUPABASE_CHECK = {
    "key": "supabase_ping",
    "name": "Supabase REST API",
    "priority": "CRITICAL",
    "likely_file": "pipeline-management/lib/supabase.ts",
    "fix_hint": (
        "Supabase down = all CRM data reads/writes broken. "
        "Check https://status.supabase.com — likely a platform incident. "
        "If only one table fails, check RLS policies or column changes from a recent migration."
    ),
}


# ── Issue state ───────────────────────────────────────────────────────────────

def _load_issues() -> dict:
    try:
        if os.path.exists(ISSUES_FILE):
            with open(ISSUES_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            # The file MUST be a dict keyed by probe-name. A legacy/empty file can be
            # a list ([]), and _file_issue does issues.get(key) on the failure path --
            # a list would AttributeError, swallow the failure, and never page Alex.
            # Normalize any non-dict to {} so the watchdog can always raise the alarm.
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _save_issues(issues: dict) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(ISSUES_FILE, "w", encoding="utf-8") as f:
        json.dump(issues, f, indent=2)


# Tracks consecutive failure counts per probe key (in-memory only, reset on restart)
# On sentinel start() these are pre-seeded from any open issues in sentinel_issues.json
# so that a restart mid-outage still resolves/re-pages correctly (#87/#90).
_fail_counts: dict[str, int] = {}

# Service role key for direct Supabase writes (token rotation patches staff_email_connections).
# Override via SUPABASE_SERVICE_ROLE_KEY env var; fallback hardcoded for local-only Iron Mind (#91).
_SUPA_SERVICE_KEY: str = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
    or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImlsYnJ0eW9lcXJia2Jib3Rvb3B1Iiwicm9sZSI6InNlcnZpY2Vfcm9sZSIsImlhdCI6MTc3MDQyMjMxNywiZXhwIjoyMDg1OTk4MzE3fQ.Ulko_kY91F135f2AS7Ay7-GFu-jHMYzb5cigpEv4_Tg"
)

# Heartbeat counter — increments each cycle, written to data/sentinel_heartbeat.json (#88).
_cycle_count: int = 0


# ── Bridge write ──────────────────────────────────────────────────────────────

def _write_to_cowork(text: str, extra: dict | None = None) -> None:
    """Append a message to iron_mind_inbox.json for Cowork to pick up."""
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        data: dict = {"messages": [], "last_updated": ""}
        if os.path.exists(IM_INBOX):
            with open(IM_INBOX, "r", encoding="utf-8") as f:
                data = json.load(f)
        msg: dict = {
            "id": str(uuid.uuid4()),
            "from": "iron_mind",
            "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
            "text": text,
            "read": False,
        }
        if extra:
            msg.update(extra)
        data.setdefault("messages", []).append(msg)
        # Trim to last 50
        if len(data["messages"]) > 50:
            data["messages"] = data["messages"][-50:]
        data["last_updated"] = datetime.now(PACIFIC).isoformat(timespec="seconds")
        with open(IM_INBOX, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception as e:
        _log(f"[SENTINEL] bridge write failed: {e}")


# ── Issue lifecycle ───────────────────────────────────────────────────────────

def _file_issue(
    key: str,
    name: str,
    priority: str,
    evidence: dict,
    likely_file: str,
    fix_hint: str,
) -> None:
    """File a new issue or update an existing one. Only pages if cooldown elapsed."""
    issues = _load_issues()
    now_ts = datetime.now(PACIFIC).isoformat(timespec="seconds")
    now_epoch = time.time()

    existing = issues.get(key)
    if existing:
        last_paged = existing.get("last_paged_epoch", 0)
        if now_epoch - last_paged < REPAGER_COOLDOWN_SEC:
            _log(f"[SENTINEL] {key}: still open, cooldown active — no re-page")
            return
        # cooldown elapsed — re-page (issue persisted for 4h+)
        existing["consecutive_hours"] = existing.get("consecutive_hours", 0) + 4
        existing["last_paged_epoch"] = now_epoch
        existing["last_seen"] = now_ts
        existing["evidence"] = evidence
        _save_issues(issues)
        urgency_note = f" (unresolved {existing['consecutive_hours']}h)"
    else:
        # Check post-resolve cooldown — prevents alert storm when endpoint oscillates
        resolved_meta = issues.get(f"_resolved_{key}", {})
        last_resolved = resolved_meta.get("epoch", 0)
        if now_epoch - last_resolved < RESOLVE_RECURRENCE_COOLDOWN_SEC:
            mins_ago = int((now_epoch - last_resolved) / 60)
            _log(f"[SENTINEL] {key}: resolved {mins_ago}m ago — recurrence cooldown active, skipping alert")
            issues[key] = {
                "first_seen": now_ts,
                "last_seen": now_ts,
                "last_paged_epoch": 0,
                "consecutive_hours": 0,
                "status": "open",
                "evidence": evidence,
            }
            _save_issues(issues)
            return
        issues[key] = {
            "first_seen": now_ts,
            "last_seen": now_ts,
            "last_paged_epoch": now_epoch,
            "consecutive_hours": 0,
            "status": "open",
            "evidence": evidence,
        }
        _save_issues(issues)
        urgency_note = ""

    # Build the human Telegram alert — clean, no JSON blobs, no theater
    http_status = evidence.get("status_code") or evidence.get("status")
    error_short = evidence.get("error", "")[:80]
    if http_status:
        detail = f"HTTP {http_status}"
    elif error_short:
        detail = error_short
    else:
        detail = "check logs"
    tg_msg = f"🔴 [{priority}] {name} is down{urgency_note}\n{detail}\n{fix_hint[:120]}"

    # Build the detailed Cowork fix_request (actionable — Cowork acts without human relay)
    cowork_text = (
        f"[SENTINEL FIX REQUEST] {priority}: {name} is broken{urgency_note}\n\n"
        f"EVIDENCE:\n{json.dumps(evidence, indent=2, default=str)[:800]}\n\n"
        f"LIKELY FILE: {likely_file}\n\n"
        f"FIX HINT: {fix_hint}\n\n"
        f"ACTION: Diagnose, fix the code, commit, push to main, wait for Vercel deploy (~60s), "
        f"then verify the endpoint returns 200. Update cowork_inbox.json with "
        f'{{\"command\": \"sentinel_resolved\", \"issue_key\": \"{key}\"}} when confirmed fixed.'
    )

    _tg(tg_msg, tag="SENTINEL")
    _write_to_cowork(
        cowork_text,
        extra={
            "type": "fix_request",
            "priority": priority,
            "issue_key": key,
            "system_name": name,
            "likely_file": likely_file,
        },
    )
    _log(f"[SENTINEL] filed issue: {key} ({priority})")


def _resolve_issue(key: str, name: str) -> None:
    """Mark issue resolved. Only pages if issue was open >= 20 min.
    Stores last_resolved so _file_issue can enforce post-resolve cooldown."""
    issues = _load_issues()
    if key not in issues:
        return
    first_seen = issues[key].get("first_seen", "?")
    was_paged = issues[key].get("last_paged_epoch", 0) > 0
    del issues[key]
    # Store resolve time (used by recurrence cooldown in _file_issue)
    issues[f"_resolved_{key}"] = {"epoch": time.time(), "at": datetime.now(PACIFIC).isoformat(timespec="seconds")}
    # Prune stale _resolved_ entries older than 2h to keep the file clean
    cutoff = time.time() - 2 * 60 * 60
    stale_keys = [k for k, v in list(issues.items()) if k.startswith("_resolved_") and v.get("epoch", 0) < cutoff]
    for k in stale_keys:
        del issues[k]
    _save_issues(issues)
    # Only send "back online" TG if the issue was actually paged (not silently tracked)
    if was_paged:
        try:
            from datetime import timezone
            filed_dt = datetime.fromisoformat(first_seen.replace("Z", "+00:00"))
            open_min = (datetime.now(timezone.utc) - filed_dt).total_seconds() / 60
        except Exception:
            open_min = 999
        if open_min >= 20:
            _tg(f"✅ {name} back online (was down {int(open_min)}m)", tag="SENTINEL")
    _log(f"[SENTINEL] resolved: {key} (paged={was_paged})")


# ── Probes ────────────────────────────────────────────────────────────────────

def _probe_http(entry: dict) -> dict:
    """HTTP probe. Returns {ok, status, error, response_preview}.

    Improvements (#86, #89):
    - If auth=cron_secret and CRON_SECRET is not in env, returns ok=None (skip cleanly)
      rather than hitting the endpoint unauthenticated and getting a misleading 401 failure.
    - If expect_json_ok=True in registry entry, validates the response body's 'ok' field
      in addition to the HTTP status code.
    """
    import urllib.request
    import urllib.error

    url = entry["url"]
    timeout = entry.get("timeout", 20)
    headers = {}

    if entry.get("auth") == "cron_secret":
        secret = os.environ.get("CRON_SECRET", "")
        if not secret:
            # No secret available — skip probe rather than firing unauthenticated (would 401)
            return {"ok": None, "status": None, "error": "CRON_SECRET not in env — skipped"}
        headers["Authorization"] = f"Bearer {secret}"

    try:
        req = urllib.request.Request(url, headers=headers, method=entry.get("method", "GET"))
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(400).decode("utf-8", errors="replace")
            status = resp.status
            ok = status == entry.get("expect_status", 200)
            # Optional JSON body validation: check response body's 'ok' field (#86)
            if ok and entry.get("expect_json_ok"):
                try:
                    import json as _j
                    parsed = _j.loads(body)
                    if parsed.get("ok") is False:
                        ok = False
                except Exception:
                    pass  # parse failure doesn't override HTTP-level success
            return {"ok": ok, "status": status, "response_preview": body[:200]}
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read(400).decode("utf-8", errors="replace")
        except Exception:
            pass
        return {"ok": False, "status": e.code, "error": str(e), "response_preview": body[:200]}
    except Exception as e:
        return {"ok": False, "status": None, "error": str(e)}


def _probe_supabase() -> dict:
    """Quick Supabase REST ping via direct HTTP (no module dep)."""
    import urllib.request
    import urllib.error

    # Fallback constants mirror pipeline-management/lib/supabase/server.ts
    _SUPA_URL_DEFAULT = "https://ilbrtyoeqrbkbbotoopu.supabase.co"
    _SUPA_KEY_DEFAULT = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6ImlsYnJ0eW9lcXJia2Jib3Rvb3B1Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzA0MjIzMTcsImV4cCI6MjA4NTk5ODMxN30.yPscdd0HuC7jBkBWpPM3Cm4pNC_xGFz1YqvmGVxNVPM"

    url = (
        os.environ.get("SUPABASE_URL", "")
        or os.environ.get("NEXT_PUBLIC_SUPABASE_URL", "")
        or _SUPA_URL_DEFAULT
    )
    key = (
        os.environ.get("SUPABASE_SERVICE_ROLE", "")       # the name .env actually uses (2026-07-05)
        or os.environ.get("SUPABASE_SERVICE_KEY", "")
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
        or os.environ.get("SUPABASE_KEY", "")
        or os.environ.get("SUPABASE_ANON_KEY", "")
        or _SUPA_KEY_DEFAULT                              # ANON fallback: 401s here are GRANT/RLS, not outage
    )
    if not url or not key:
        return {"ok": None, "error": "SUPABASE_URL/KEY not in env — skipping"}

    ping_url = f"{url.rstrip('/')}/rest/v1/installations?limit=1&select=id"
    try:
        req = urllib.request.Request(
            ping_url,
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return {"ok": resp.status == 200, "status": resp.status}
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            # AUTH/GRANT failure, NOT an outage (2026-07-05: a stripped RLS grant made this
            # probe cry "Supabase is DOWN -- check status.supabase.com" while the platform was
            # fine). Truthful alert: key rejected or table grant/RLS revoked -- look INWARD.
            return {"ok": False, "status": e.code, "auth_failure": True,
                    "error": (f"HTTP {e.code} AUTH/GRANT failure -- the key was rejected or the "
                              f"table's grant/RLS was revoked (recent migration?). This is OUR "
                              f"side, not a Supabase outage; do NOT chase status.supabase.com.")}
        return {"ok": False, "status": e.code, "error": str(e)}
    except Exception as e:
        return {"ok": False, "status": None, "error": str(e)}


def _atomic_write_json(path: str, obj) -> None:
    """Write JSON atomically: temp file in the same dir + os.replace.

    Plain open(path, "w") truncates the target to 0 bytes BEFORE writing — a crash
    or kill between truncation and json.dump leaves an empty file, which then makes
    every refresh throw 'Expecting value: line 1 column 1' on load (the 2026-06-13
    outage that took graph_vector + graph_bmg down together). os.replace is atomic
    on a same-filesystem rename, so the live file is never observed partial/empty.
    """
    import json as _json
    import tempfile
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            _json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _supa_fetch_refresh_token(row_id: str) -> str:
    """Pull the last-known-good refresh_token from staff_email_connections.

    Self-heal path: if ms_tokens.json was lost/emptied, the rotation that runs on
    every success also mirrors the refresh_token into Supabase, so we can rebuild
    the local store from there instead of forcing an interactive re-auth.
    Returns "" on any failure.
    """
    import urllib.request
    import json as _json
    try:
        url = (
            "https://ilbrtyoeqrbkbbotoopu.supabase.co/rest/v1/"
            f"staff_email_connections?id=eq.{row_id}&select=refresh_token"
        )
        req = urllib.request.Request(url, headers={
            "apikey": _SUPA_SERVICE_KEY,
            "Authorization": f"Bearer {_SUPA_SERVICE_KEY}",
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            rows = _json.loads(resp.read())
        return (rows[0].get("refresh_token", "") if rows else "")
    except Exception as e:
        _log(f"[SENTINEL] _supa_fetch_refresh_token({row_id}) failed: {e}")
        return ""


def _refresh_vector_ms_token() -> bool:
    """Proactively refresh the Vector Microsoft Graph token using Iron Mind's OAuth app.

    Reads the refresh_token from data/ms_tokens.json, exchanges it for new tokens
    via Microsoft OAuth, then writes fresh tokens to both:
      - data/ms_tokens.json  (Iron Mind local store)
      - Supabase staff_email_connections (so CRM /api/graph-ping stays green)

    Returns True on success, False on any failure.
    The CRM's own outlook-health cron cannot do this because its Azure app credentials
    in workspace_integrations are misconfigured — so this sentinel function owns rotation.
    """
    import urllib.request
    import urllib.error
    import urllib.parse
    import json as _json
    import datetime

    _TOKENS_FILE = os.path.join(os.path.dirname(__file__), "data", "ms_tokens.json")
    _SUPA_URL = "https://ilbrtyoeqrbkbbotoopu.supabase.co"
    _SUPA_KEY = _SUPA_SERVICE_KEY  # module-level constant — override via SUPABASE_SERVICE_ROLE_KEY env (#91)
    _SUPA_ROW_ID = "a7bc6823-e891-40b4-bd78-eca698f2d171"

    try:
        try:
            tokens = _json.load(open(_TOKENS_FILE))
        except (FileNotFoundError, ValueError):
            tokens = {}  # missing/empty/corrupt — rebuild from Supabase below
        vec = tokens.get("vector", {})
        refresh_token = vec.get("refresh_token", "")
        client_id = vec.get("client_id", "a81a1f69-6018-421c-be37-612fbea12fec")
        tenant = vec.get("tenant", "common")
        if not refresh_token:
            _log("[SENTINEL] _refresh_vector_ms_token: no local refresh_token — trying Supabase fallback")
            refresh_token = _supa_fetch_refresh_token(_SUPA_ROW_ID)
            if refresh_token:
                tokens.setdefault("vector", {}).update(
                    {"refresh_token": refresh_token, "client_id": client_id, "tenant": tenant})
            else:
                _log("[SENTINEL] _refresh_vector_ms_token: no refresh_token anywhere — re-auth required")
                return False

        # Exchange refresh_token for fresh tokens (public client — no secret needed)
        data = urllib.parse.urlencode({
            "client_id": client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "scope": "https://graph.microsoft.com/.default offline_access",
        }).encode()
        req = urllib.request.Request(
            f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = _json.loads(resp.read())

        if "access_token" not in result:
            _log(f"[SENTINEL] MS token refresh failed: {result.get('error', '?')} — {result.get('error_description', '')[:120]}")
            return False

        access_token = result["access_token"]
        new_refresh = result.get("refresh_token", refresh_token)
        expires_in = result.get("expires_in", 3600)
        expires_at = (
            datetime.datetime.utcnow() + datetime.timedelta(seconds=expires_in)
        ).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        now_iso = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S+00:00")

        # Update ms_tokens.json
        tokens["vector"]["access_token"] = access_token
        tokens["vector"]["refresh_token"] = new_refresh
        tokens["vector"]["expires_at"] = expires_at
        tokens["vector"]["obtained_at"] = now_iso
        _atomic_write_json(_TOKENS_FILE, tokens)

        # Push to Supabase staff_email_connections
        payload = _json.dumps({
            "access_token": access_token,
            "refresh_token": new_refresh,
            "token_expires_at": expires_at,
            "status": "connected",
            "ms_email": "alex@vectorinstallations.com",
            "error_message": None,
            "updated_at": now_iso,
        }).encode()
        patch_req = urllib.request.Request(
            f"{_SUPA_URL}/rest/v1/staff_email_connections?id=eq.{_SUPA_ROW_ID}",
            data=payload,
            headers={
                "apikey": _SUPA_KEY,
                "Authorization": f"Bearer {_SUPA_KEY}",
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="PATCH",
        )
        with urllib.request.urlopen(patch_req, timeout=10) as pr:
            pass  # 204 No Content on success with return=minimal

        _log(f"[SENTINEL] Vector MS token refreshed OK — expires {expires_at}")
        return True

    except urllib.error.HTTPError as e:
        # A 400 on the refresh_token grant almost always means the refresh token is
        # expired/revoked -> a re-auth is the ONLY fix (no code change rotates it).
        # Read the body so the alert is ACTIONABLE instead of a bare "HTTP 400" loop.
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        if e.code == 400 and ("invalid_grant" in body or "expired" in body or "AADSTS70008" in body
                              or "AADSTS700082" in body or not body):
            _log("[SENTINEL] _refresh_vector_ms_token: RE-AUTH REQUIRED — Vector Outlook "
                 "refresh token expired/revoked (HTTP 400 invalid_grant). Run the Vector "
                 "device-code re-auth; no automatic rotation can fix an expired token.")
        else:
            _log(f"[SENTINEL] _refresh_vector_ms_token HTTP {e.code}: {body or e.reason}")
        return False
    except Exception as e:
        _log(f"[SENTINEL] _refresh_vector_ms_token error: {e}")
        return False


def _refresh_bmg_ms_token() -> bool:
    """Proactively refresh the BMG Microsoft Graph token using Iron Mind's OAuth app.

    Mirror of _refresh_vector_ms_token() for the BMG mailbox (alex@businessmoving.com).
    Updates both ms_tokens.json and the Supabase staff_email_connections row.

    BMG Supabase row: 773c5c3b-4e56-4cdf-8c3c-4506c00a94a1
    """
    import urllib.request
    import urllib.error
    import urllib.parse
    import json as _json
    import datetime

    _TOKENS_FILE = os.path.join(os.path.dirname(__file__), "data", "ms_tokens.json")
    _SUPA_URL = "https://ilbrtyoeqrbkbbotoopu.supabase.co"
    _SUPA_KEY = _SUPA_SERVICE_KEY
    _SUPA_ROW_ID = "773c5c3b-4e56-4cdf-8c3c-4506c00a94a1"

    try:
        try:
            tokens = _json.load(open(_TOKENS_FILE))
        except (FileNotFoundError, ValueError):
            tokens = {}  # missing/empty/corrupt — rebuild from Supabase below
        bmg = tokens.get("bmg", {})
        refresh_token = bmg.get("refresh_token", "")
        client_id = bmg.get("client_id", "a81a1f69-6018-421c-be37-612fbea12fec")
        tenant = bmg.get("tenant", "common")
        if not refresh_token:
            _log("[SENTINEL] _refresh_bmg_ms_token: no local refresh_token — trying Supabase fallback")
            refresh_token = _supa_fetch_refresh_token(_SUPA_ROW_ID)
            if refresh_token:
                tokens.setdefault("bmg", {}).update(
                    {"refresh_token": refresh_token, "client_id": client_id, "tenant": tenant})
            else:
                _log("[SENTINEL] _refresh_bmg_ms_token: no refresh_token anywhere — re-auth required")
                return False

        data = urllib.parse.urlencode({
            "client_id": client_id,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "scope": "https://graph.microsoft.com/.default offline_access",
        }).encode()
        req = urllib.request.Request(
            f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = _json.loads(resp.read())

        if "access_token" not in result:
            _log(f"[SENTINEL] BMG MS token refresh failed: {result.get('error', '?')} — {result.get('error_description', '')[:120]}")
            return False

        access_token = result["access_token"]
        new_refresh = result.get("refresh_token", refresh_token)
        expires_in = result.get("expires_in", 3600)
        expires_at = (
            datetime.datetime.utcnow() + datetime.timedelta(seconds=expires_in)
        ).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        now_iso = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S+00:00")

        # Update ms_tokens.json
        tokens["bmg"]["access_token"] = access_token
        tokens["bmg"]["refresh_token"] = new_refresh
        tokens["bmg"]["expires_at"] = expires_at
        tokens["bmg"]["obtained_at"] = now_iso
        _atomic_write_json(_TOKENS_FILE, tokens)

        # Push to Supabase staff_email_connections
        payload = _json.dumps({
            "access_token": access_token,
            "refresh_token": new_refresh,
            "token_expires_at": expires_at,
            "status": "connected",
            "ms_email": "alex@businessmoving.com",
            "error_message": None,
            "updated_at": now_iso,
        }).encode()
        patch_req = urllib.request.Request(
            f"{_SUPA_URL}/rest/v1/staff_email_connections?id=eq.{_SUPA_ROW_ID}",
            data=payload,
            headers={
                "apikey": _SUPA_KEY,
                "Authorization": f"Bearer {_SUPA_KEY}",
                "Content-Type": "application/json",
                "Prefer": "return=minimal",
            },
            method="PATCH",
        )
        with urllib.request.urlopen(patch_req, timeout=10) as pr:
            pass  # 204 No Content on success

        _log(f"[SENTINEL] BMG MS token refreshed OK — expires {expires_at}")
        return True

    except Exception as e:
        _log(f"[SENTINEL] _refresh_bmg_ms_token error: {e}")
        return False


def _probe_maton() -> dict:
    """Test Microsoft Graph Vector calendar auth via CRM /api/graph-ping.

    Calls the CRM endpoint which fetches the Vector access_token from Supabase
    staff_email_connections and hits Graph /me/calendars directly. This is the
    authoritative source — no local token file required.

    Proactively refreshes the token when it expires within 90 minutes, since
    the CRM's outlook-health cron cannot refresh it (broken workspace_integrations
    credentials). Sentinel owns Vector Graph token rotation.
    """
    import urllib.request
    import urllib.error
    import json as _json
    import datetime

    # Proactive refresh: if local token expires within 90 min, rotate now
    _TOKENS_FILE = os.path.join(os.path.dirname(__file__), "data", "ms_tokens.json")
    try:
        tokens = _json.load(open(_TOKENS_FILE))
        expires_at_str = tokens.get("vector", {}).get("expires_at", "")
        if expires_at_str:
            expires_dt = datetime.datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
            # Make both offset-aware for comparison
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if (expires_dt - now_utc).total_seconds() < 90 * 60:
                _log("[SENTINEL] Vector MS token expiring soon — proactive refresh")
                _refresh_vector_ms_token()
    except Exception as _e:
        _log(f"[SENTINEL] Token expiry check failed: {_e}")

    def _call_graph_ping() -> dict:
        url = f"https://www.myinstantbook.com/api/graph-ping"
        secret = os.environ.get("CRON_SECRET", "")
        hdrs: dict = {}
        if secret:
            hdrs["Authorization"] = f"Bearer {secret}"
        try:
            r = urllib.request.Request(url, headers=hdrs, method="GET")
            with urllib.request.urlopen(r, timeout=20) as resp:
                body = resp.read(400).decode("utf-8", errors="replace")
                try:
                    d = _json.loads(body)
                except Exception:
                    d = {}
                return {"ok": d.get("ok", False), "status": resp.status,
                        **{k: v for k, v in d.items() if k != "ok"}}
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(400).decode("utf-8", errors="replace")
            except Exception:
                pass
            return {"ok": False, "status": e.code, "error": str(e), "detail": body[:150]}
        except Exception as e:
            return {"ok": False, "status": None, "error": str(e)}

    # First attempt
    result = _call_graph_ping()
    if result.get("ok"):
        return result

    # Self-heal: outlook-health cron may have flipped status to 'error'.
    # Refresh token immediately and retry once.
    _log("[SENTINEL] graph_vector: ok=False -- attempting self-heal refresh")
    refreshed = _refresh_vector_ms_token()
    if refreshed:
        result2 = _call_graph_ping()
        if result2.get("ok"):
            _log("[SENTINEL] graph_vector: self-heal succeeded")
        return result2
    return result


def _probe_maton_bmg() -> dict:
    """Test Microsoft Graph BMG calendar auth via CRM /api/graph-ping?mailbox=bmg.

    Proactively refreshes the BMG token when it expires within 90 minutes.
    Self-heals on ok=False by refreshing and retrying once.
    """
    import urllib.request
    import urllib.error
    import json as _json
    import datetime

    # Proactive refresh: if local BMG token expires within 90 min, rotate now
    _TOKENS_FILE = os.path.join(os.path.dirname(__file__), "data", "ms_tokens.json")
    try:
        tokens = _json.load(open(_TOKENS_FILE))
        expires_at_str = tokens.get("bmg", {}).get("expires_at", "")
        if expires_at_str:
            expires_dt = datetime.datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            if (expires_dt - now_utc).total_seconds() < 90 * 60:
                _log("[SENTINEL] BMG MS token expiring soon — proactive refresh")
                _refresh_bmg_ms_token()
    except Exception as _e:
        _log(f"[SENTINEL] BMG token expiry check failed: {_e}")

    def _call_bmg_graph_ping() -> dict:
        url = "https://www.myinstantbook.com/api/graph-ping?mailbox=bmg"
        secret = os.environ.get("CRON_SECRET", "")
        hdrs: dict = {}
        if secret:
            hdrs["Authorization"] = f"Bearer {secret}"
        try:
            r = urllib.request.Request(url, headers=hdrs, method="GET")
            with urllib.request.urlopen(r, timeout=20) as resp:
                body = resp.read(400).decode("utf-8", errors="replace")
                try:
                    d = _json.loads(body)
                except Exception:
                    d = {}
                return {"ok": d.get("ok", False), "status": resp.status,
                        **{k: v for k, v in d.items() if k != "ok"}}
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read(400).decode("utf-8", errors="replace")
            except Exception:
                pass
            return {"ok": False, "status": e.code, "error": str(e), "detail": body[:150]}
        except Exception as e:
            return {"ok": False, "status": None, "error": str(e)}

    result = _call_bmg_graph_ping()
    if result.get("ok"):
        return result

    _log("[SENTINEL] graph_bmg: ok=False -- attempting self-heal refresh")
    refreshed = _refresh_bmg_ms_token()
    if refreshed:
        result2 = _call_bmg_graph_ping()
        if result2.get("ok"):
            _log("[SENTINEL] graph_bmg: self-heal succeeded")
        return result2
    return result


# ── Cycle ─────────────────────────────────────────────────────────────────────

def _handle_result(key: str, name: str, priority: str, result: dict,
                   likely_file: str, fix_hint: str) -> None:
    """Increment/decrement failure counter and file/resolve issues."""
    global _fail_counts

    if result.get("ok") is None:
        # Skipped (missing env vars or CRON_SECRET) — don't count as failure
        return

    if result.get("ok"):
        # Healthy -- reset counter, resolve any open issue.
        # _resolve_issue is idempotent (no-op when no issue exists), so always
        # call it on pass. This fixes the race where the probe cycle files an
        # issue that the main cycle then doesn't resolve because fail_count was
        # already reset to 0 by a prior passing cycle.
        _resolve_issue(key, name)
        _fail_counts[key] = 0
    else:
        # Failure -- increment counter
        _fail_counts[key] = _fail_counts.get(key, 0) + 1
        _log(f"[SENTINEL] {key}: failure #{_fail_counts[key]} (threshold={FAILURE_THRESHOLD})")
        if _fail_counts[key] >= FAILURE_THRESHOLD:
            _file_issue(
                key=key,
                name=name,
                priority=priority,
                evidence=result,
                likely_file=likely_file,
                fix_hint=fix_hint,
            )


def _run_cycle() -> None:
    """Run all probes and handle results."""
    global _cycle_count
    _cycle_count += 1
    now_ts = datetime.now(PACIFIC).isoformat(timespec="seconds")
    _log(f"[SENTINEL] cycle #{_cycle_count} start {now_ts}")

    # Dead-man's switch heartbeat (#88): write every cycle so Iron Mind can detect a hung sentinel
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        heartbeat_file = os.path.join(DATA_DIR, "sentinel_heartbeat.json")
        with open(heartbeat_file, "w") as _hf:
            json.dump({"last_heartbeat": now_ts, "cycle_count": _cycle_count}, _hf)
    except Exception as _he:
        _log(f"[SENTINEL] heartbeat write failed: {_he}")

    # HTTP probes from registry
    for entry in ENDPOINT_REGISTRY:
        result = _probe_http(entry)
        _log(f"[SENTINEL] {entry['key']}: ok={result.get('ok')} status={result.get('status')}")
        _handle_result(
            key=entry["key"],
            name=entry["name"],
            priority=entry["priority"],
            result=result,
            likely_file=entry["likely_file"],
            fix_hint=entry["fix_hint"],
        )

    # Supabase connectivity probe
    try:
        supa_result = _probe_supabase()
        _log(f"[SENTINEL] supabase_ping: ok={supa_result.get('ok')}")
        _handle_result(
            key=SUPABASE_CHECK["key"],
            name=SUPABASE_CHECK["name"],
            priority=SUPABASE_CHECK["priority"],
            result=supa_result,
            likely_file=SUPABASE_CHECK["likely_file"],
            fix_hint=SUPABASE_CHECK["fix_hint"],
        )
    except Exception as e:
        _log(f"[SENTINEL] supabase probe error: {e}")

    # Graph Vector auth probe (with proactive token refresh)
    try:
        maton_result = _probe_maton()
        _log(f"[SENTINEL] graph_vector: ok={maton_result.get('ok')}")
        _handle_result(
            key="graph_vector",
            name="Vector Graph Calendar Auth",
            priority="HIGH",
            result=maton_result,
            likely_file="pipeline-management/lib/graph-token-resolver.ts",
            fix_hint=(
                "Vector Graph token missing or expired in staff_email_connections. "
                "Sentinel auto-refreshes via Iron Mind OAuth app (ms_tokens.json). "
                "If still failing: re-authorize via /api/auth/outlook on myinstantbook.com."
            ),
        )
    except Exception as e:
        _log(f"[SENTINEL] graph_vector probe error: {e}")

    # Graph BMG auth probe (with proactive token refresh) (#85)
    try:
        bmg_result = _probe_maton_bmg()
        _log(f"[SENTINEL] graph_bmg: ok={bmg_result.get('ok')}")
        _handle_result(
            key="graph_bmg",
            name="BMG Graph Calendar Auth",
            priority="HIGH",
            result=bmg_result,
            likely_file="pipeline-management/lib/graph-token-resolver.ts",
            fix_hint=(
                "BMG Graph auth failure = calendar events can't be created for BMG jobs. "
                "Sentinel auto-refreshes via Iron Mind OAuth app (ms_tokens.json 'bmg' key). "
                "If still failing: check Supabase staff_email_connections row "
                "773c5c3b-4e56-4cdf-8c3c-4506c00a94a1 status. "
                "Re-authorize if needed via /api/auth/outlook on myinstantbook.com."
            ),
        )
    except Exception as e:
        _log(f"[SENTINEL] graph_bmg probe error: {e}")

    _log(f"[SENTINEL] cycle #{_cycle_count} done")


# -- Sentinel class ------------------------------------------------------------

class Sentinel:
    """Background watchdog thread."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None

    def start(
        self,
        log_fn: Callable,
        tg_fn: Callable,
        interval_sec: int = PROBE_INTERVAL_SEC,
    ) -> None:
        """Wire up logging/TG callbacks and spawn the watchdog thread."""
        global _log, _tg, _running, _fail_counts
        _log = log_fn
        _tg = tg_fn
        _running = True

        # Pre-seed _fail_counts from any open issues persisted in sentinel_issues.json (#87/#90).
        # After a restart mid-outage the next cycle will resolve or re-page each open issue
        # rather than silently dropping it.
        try:
            open_issues = _load_issues()
            for issue_key in open_issues:
                _fail_counts[issue_key] = FAILURE_THRESHOLD
            if open_issues:
                _log(f"[SENTINEL] pre-seeded _fail_counts from {len(open_issues)} open issue(s): {list(open_issues.keys())}")
        except Exception as _seed_err:
            _log(f"[SENTINEL] warning: could not pre-seed fail_counts: {_seed_err}")

        self._thread = threading.Thread(
            target=self._sentinel_loop,
            args=(interval_sec,),
            daemon=True,
            name="sentinel",
        )
        self._thread.start()
        _log("[SENTINEL] watchdog started")

    def _sentinel_loop(self, interval_sec: int) -> None:
        global _running
        # Stagger first probe by 30s to let Iron Mind finish booting
        time.sleep(30)
        while _running:
            try:
                _run_cycle()
            except Exception as e:
                _log(f"[SENTINEL] unhandled cycle error: {e}")
            time.sleep(interval_sec)

    def stop(self) -> None:
        global _running
        _running = False
        _log("[SENTINEL] watchdog stopped")


# -- Public interface ----------------------------------------------------------

_sentinel = Sentinel()


# Stored config for two-phase configure()+start() API
_stored_log_fn: Callable | None = None
_stored_tg_fn: Callable | None = None
_stored_interval: int = PROBE_INTERVAL_SEC


def configure(log_fn: Callable, tg_fn: Callable, interval_sec: int = PROBE_INTERVAL_SEC) -> None:
    """Phase 1: store callbacks. iron_mind_v6.py calls configure() then start()."""
    global _stored_log_fn, _stored_tg_fn, _stored_interval
    _stored_log_fn = log_fn
    _stored_tg_fn = tg_fn
    _stored_interval = interval_sec


def start(log_fn: Callable | None = None, tg_fn: Callable | None = None,
          interval_sec: int | None = None) -> None:
    """Phase 2: launch watchdog. Accepts no-arg call after configure(), or all args directly."""
    _fn = log_fn or _stored_log_fn
    _tf = tg_fn or _stored_tg_fn
    _iv = interval_sec if interval_sec is not None else _stored_interval
    Sentinel().start(_fn, _tf, _iv)
