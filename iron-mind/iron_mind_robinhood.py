"""
iron_mind_robinhood.py — Phase 2A.29.7.

Live Robinhood portfolio reader via the unofficial `robin_stocks` API.
OFF BY DEFAULT — only activates when RH_USERNAME + RH_PASSWORD are
present in .env. Without credentials, Iron Mind falls back to the
existing memory/CSV portfolio sources.

Why unofficial API instead of browser automation
================================================
Robinhood's web UI is heavily client-side JS. Screen-scraping is
brittle. The unofficial `robin_stocks` library wraps the same API that
the Robinhood mobile/web apps use. Login flow handles MFA via TOTP if
RH_TOTP_SECRET is set; otherwise prompts via SMS challenge.

Security posture
================
- Credentials read from .env via _load_env_value (no prompts, no logs)
- TOTP secret optional; if absent, login fails clean (no SMS auto-poll)
- Holdings cache 5 min — avoids hammering RH after each /audit
- Logout on shutdown if `robin_stocks` is loaded

Public surface
==============
  configure(log_fn=None) -> None
  rh_credentials_present() -> bool
  rh_login() -> dict       # idempotent; returns auth state
  rh_holdings() -> dict    # {ticker → {shares, avg_buy_price, equity, weight_pct}}
  rh_logout() -> dict
  rh_health_check() -> dict
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo
import time

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
_ENV_PATH = BASE_DIR / ".env"
_DATA_DIR = BASE_DIR / "data"
_MANUAL_ACCOUNTS_FILE = _DATA_DIR / "manual_rh_accounts.json"


_SECRETS_PATH = BASE_DIR / "secrets.local.json"
_secrets_cache: dict = {}


def _load_secrets_json() -> dict:
    """Read the gitignored secrets.local.json (the fail-closed secret store). Cached."""
    global _secrets_cache
    if _secrets_cache:
        return _secrets_cache
    try:
        if _SECRETS_PATH.exists():
            import json as _json
            d = _json.loads(_SECRETS_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                _secrets_cache = d
    except Exception:
        pass
    return _secrets_cache


def _load_env_value(key: str, default: str = "") -> str:
    # Priority: process env -> gitignored secrets.local.json (the proper secret store
    # per the secret-hygiene rule) -> .env. So a secret like RH_TOTP_SECRET can live in
    # secrets.local.json (never committed) and still be picked up.
    v = os.environ.get(key, "")
    if v:
        return v
    sj = _load_secrets_json().get(key, "")
    if sj:
        return str(sj)
    if not _ENV_PATH.exists():
        return default
    try:
        for line in _ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, val = line.partition("=")
            if k.strip() == key:
                return val.strip().strip('"').strip("'")
    except Exception:
        pass
    return default


RH_USERNAME = _load_env_value("RH_USERNAME", "")
RH_PASSWORD = _load_env_value("RH_PASSWORD", "")
RH_TOTP_SECRET = _load_env_value("RH_TOTP_SECRET", "")

_LOG: Callable[[str], None] = print
_rh = None  # lazy-imported robin_stocks module
_logged_in = False
_last_relogin_ts = 0.0  # backoff clock for keep-alive relogin attempts (anti-429)
_holdings_cache: dict = {"ts": 0, "data": None}
_HOLDINGS_TTL_SECS = 86400  # 24h — login once per day, not per query
_HOLDINGS_DISK_CACHE = _DATA_DIR / "rh_holdings_cache.json"

# Full Robinhood order history is the SAME data for every ticker, but
# get_all_stock_orders() paginates through years of orders -- 3-8s+ uncached,
# so rebuilding tax lots per ticker was timing out the agent. Fetch it ONCE and
# cache it (memory + disk, 12h). All per-ticker FIFO then runs off the cache.
_orders_cache: dict = {"ts": 0, "data": None}
_ORDERS_TTL_SECS = 43200  # 12h
_ORDERS_DISK_CACHE = _DATA_DIR / "rh_orders_cache.json"


def _get_all_orders_cached(force: bool = False) -> list:
    """All stock orders, cached (memory -> disk -> live). The slow fetch happens
    at most once per 12h; tax-lot reconstruction for any ticker reuses it."""
    import time as _t
    import json as _j
    now = _t.time()
    if not force:
        c = _orders_cache.get("data")
        if c is not None and (now - _orders_cache["ts"]) < _ORDERS_TTL_SECS:
            return c
        if c is None and _ORDERS_DISK_CACHE.exists():
            try:
                disk = _j.loads(_ORDERS_DISK_CACHE.read_text(encoding="utf-8"))
                if (now - disk.get("_cache_ts", 0)) < _ORDERS_TTL_SECS and isinstance(disk.get("orders"), list):
                    _orders_cache["ts"], _orders_cache["data"] = disk["_cache_ts"], disk["orders"]
                    _log("[RH] orders loaded from disk cache")
                    return disk["orders"]
            except Exception:
                pass
    login = rh_login()
    if not login.get("ok"):
        # Return whatever we have rather than crash; caller surfaces the staleness.
        return _orders_cache.get("data") or []
    rh = _lazy_import_robin_stocks()

    def _fetch():
        return (rh.orders.get_all_stock_orders() if rh else []) or []

    try:
        orders = _fetch()
    except Exception as e:
        # SELF-HEAL: the session can die mid-process-life ("...can only be called when
        # logged in"). Force a fresh login (auto-MFA via RH_TOTP_SECRET) and retry ONCE
        # so the tax-lot tool recovers itself instead of going stale.
        _log(f"[RH] orders fetch failed ({type(e).__name__}) -- soft re-login (refresh token) + retry")
        if _relogin_soft().get("ok"):
            try:
                orders = _fetch()
            except Exception as e2:
                _log(f"[RH] orders re-fetch failed after re-login: {e2}")
                return _orders_cache.get("data") or []
        else:
            return _orders_cache.get("data") or []
    _orders_cache["ts"], _orders_cache["data"] = now, orders
    try:
        _ORDERS_DISK_CACHE.write_text(_j.dumps({"_cache_ts": now, "orders": orders}, default=str),
                                      encoding="utf-8")
    except Exception:
        pass
    return orders




def configure(log_fn: Callable[[str], None] | None = None) -> None:
    global _LOG
    if log_fn is not None:
        _LOG = log_fn


def _log(msg: str) -> None:
    try:
        _LOG(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


def rh_credentials_present() -> bool:
    """Returns True if RH_USERNAME + RH_PASSWORD are both set in .env."""
    return bool(RH_USERNAME and RH_PASSWORD)


def _lazy_import_robin_stocks():
    """Import robin_stocks on demand. Returns the module or None."""
    global _rh
    if _rh is not None:
        return _rh
    try:
        import robin_stocks.robinhood as rh  # type: ignore
        import robin_stocks.robinhood.authentication as auth  # type: ignore
        import json
        import os
        import random
        
        # --- MONKEY PATCH A: Persist device_token ---
        if not hasattr(auth, "_patched_device_token"):
            _original_generate_device_token = auth.generate_device_token
            def _persistent_device_token():
                secrets_path = os.path.join(os.path.dirname(__file__), "secrets.local.json")
                token = None
                try:
                    if os.path.exists(secrets_path):
                        with open(secrets_path, "r") as f:
                            secrets = json.load(f)
                        token = secrets.get("RH_DEVICE_TOKEN")
                except Exception:
                    pass
                if not token:
                    token = _original_generate_device_token()
                    try:
                        if os.path.exists(secrets_path):
                            with open(secrets_path, "r") as f:
                                secrets = json.load(f)
                        else:
                            secrets = {}
                        secrets["RH_DEVICE_TOKEN"] = token
                        with open(secrets_path, "w") as f:
                            json.dump(secrets, f, indent=2)
                        _log(f"[RH] Generated and persisted new RH_DEVICE_TOKEN.")
                    except Exception as e:
                        _log(f"[RH] failed to save RH_DEVICE_TOKEN to secrets.local.json: {e}")
                return token
            auth.generate_device_token = _persistent_device_token
            auth._patched_device_token = True

        # --- MONKEY PATCH C & D: 429 Discipline & None-Guard ---
        if not hasattr(auth, "_patched_sherrif_id"):
            def _robust_validate_sherrif_id(device_token: str, workflow_id: str):
                _log("[RH] _validate_sherrif_id intercepted: initiating robust device approval flow")
                pathfinder_url = "https://api.robinhood.com/pathfinder/user_machine/"
                machine_payload = {'device_id': device_token, 'flow': 'suv', 'input': {'workflow_id': workflow_id}}
                machine_data = auth.request_post(url=pathfinder_url, payload=machine_payload, json=True)
                if not machine_data:
                    raise Exception("Robinhood pathfinder returned None (possible 429)")
                
                machine_id = auth._get_sherrif_id(machine_data)
                inquiries_url = f"https://api.robinhood.com/pathfinder/inquiries/{machine_id}/user_view/"
                start_time = time.time()
                
                while time.time() - start_time < 120:
                    time.sleep(5)
                    inquiries_response = auth.request_get(inquiries_url)
                    if not inquiries_response:
                        continue
                    
                    if "context" in inquiries_response and "sheriff_challenge" in inquiries_response["context"]:
                        challenge = inquiries_response["context"]["sheriff_challenge"]
                        if not isinstance(challenge, dict):
                            continue
                        challenge_type = challenge.get("type")
                        challenge_status = challenge.get("status")
                        challenge_id = challenge.get("id")
                        
                        if challenge_type == "prompt":
                            _log("[RH] Check robinhood app for device approvals method... (robust polling)")
                            prompt_url = f"https://api.robinhood.com/push/{challenge_id}/get_prompts_status/"
                            backoff = 5.0
                            attempts = 0
                            while time.time() - start_time < 120:
                                time.sleep(backoff + random.uniform(0, 1.0))
                                attempts += 1
                                if attempts > 15:
                                    raise Exception("Timeout waiting for Robinhood prompt approval")
                                prompt_challenge_status = auth.request_get(url=prompt_url)
                                if prompt_challenge_status is None or not isinstance(prompt_challenge_status, dict):
                                    _log(f"[RH] get_prompts_status returned None/invalid (possible 429). Backing off {backoff}s...")
                                    backoff = min(backoff * 2, 30.0)
                                    continue
                                backoff = 5.0
                                if prompt_challenge_status.get("challenge_status") == "validated":
                                    break
                            break

                        if challenge_status == "validated":
                            break
                            
                        if challenge_type in ["sms", "email"] and challenge_status == "issued":
                            raise Exception(f"Robinhood requires manual {challenge_type} 2FA input which is not supported in headless mode.")
                            
                inquiries_url = f"https://api.robinhood.com/pathfinder/inquiries/{machine_id}/user_view/"
                retry_attempts = 5
                backoff = 5.0
                import requests
                while time.time() - start_time < 120:
                    try:
                        inquiries_payload = {"sequence": 0, "user_input": {"status": "continue"}}
                        inquiries_response = auth.request_post(url=inquiries_url, payload=inquiries_payload, json=True)
                        if inquiries_response and isinstance(inquiries_response, dict) and "type_context" in inquiries_response:
                            if inquiries_response["type_context"].get("result") == "workflow_status_approved":
                                _log("[RH] Verification successful!")
                                return
                        time.sleep(backoff + random.uniform(0, 1.0))
                    except requests.exceptions.RequestException as e:
                        time.sleep(backoff)
                        retry_attempts -= 1
                        if retry_attempts <= 0:
                            raise TimeoutError("Max retries reached on workflow status.")
                        continue

                    if not inquiries_response or not isinstance(inquiries_response, dict):
                        time.sleep(backoff)
                        retry_attempts -= 1
                        if retry_attempts <= 0:
                            raise TimeoutError("Max retries reached on workflow status due to None responses (429).")
                        continue
                    
                    workflow_status = inquiries_response.get("verification_workflow", {}).get("workflow_status")
                    if workflow_status == "workflow_status_approved":
                        _log("[RH] Workflow status approved! Proceeding with login...")
                        return
                    elif workflow_status == "workflow_status_internal_pending":
                        pass
                    else:
                        retry_attempts -= 1
                        if retry_attempts <= 0:
                            raise TimeoutError("Max retries reached.")

                raise TimeoutError("Timeout reached in sherrif validation.")
            auth._validate_sherrif_id = _robust_validate_sherrif_id
            auth._patched_sherrif_id = True

        _rh = rh
        return rh
    except ImportError:
        _log("[RH] robin_stocks not installed — pip install robin_stocks")
        return None
    except Exception as e:
        _log(f"[RH] import failed: {type(e).__name__}: {e}")
        return None


def _compute_totp_code(secret: str) -> str | None:
    """Generate 6-digit TOTP code from base32 secret. Returns None on failure."""
    if not secret:
        return None
    try:
        import base64
        import hmac
        import hashlib
        import struct
        # Normalize secret (Robinhood TOTP secrets are base32).
        secret = secret.replace(" ", "").upper()
        try:
            key = base64.b32decode(secret, casefold=True)
        except Exception:
            return None
        now = int(time.time() // 30)
        msg = struct.pack(">Q", now)
        h = hmac.new(key, msg, hashlib.sha1).digest()
        offset = h[-1] & 0x0F
        binary = ((h[offset] & 0x7F) << 24
                  | (h[offset + 1] & 0xFF) << 16
                  | (h[offset + 2] & 0xFF) << 8
                  | (h[offset + 3] & 0xFF))
        otp = binary % 1_000_000
        return f"{otp:06d}"
    except Exception as e:
        _log(f"[RH] TOTP compute failed: {e}")
        return None


def _rh_session_alive(rh) -> bool:
    """Cheap authenticated probe — is the robin_stocks session actually live?"""
    try:
        return bool(rh and rh.profiles.load_account_profile())
    except Exception:
        return False


def _relogin_soft() -> dict:
    """Re-establish the session via the STORED REFRESH TOKEN (no logout, no 2FA). This
    is the auto-recovery path that works WITHOUT a TOTP seed: rh.login() reloads the
    pickle and does a refresh-token grant when the access token has lapsed, only
    falling back to a full (2FA) login if the refresh token itself is dead. Bypasses
    the idempotent short-circuit WITHOUT destroying the refresh token (which force=True
    /logout would do, needlessly forcing 2FA)."""
    global _logged_in
    _logged_in = False
    return rh_login()


def rh_login(force: bool = False) -> dict:
    """Log in to Robinhood. Idempotent — returns immediately if already
    authenticated. force=True clears the cached session and re-logs in (used by the
    self-heal + keep-alive paths so a silently-dead session always recovers when
    RH_TOTP_SECRET is set). Returns {ok, message, authenticated, username}."""
    global _logged_in
    if not rh_credentials_present():
        return {"ok": False,
                 "message": ("RH_USERNAME / RH_PASSWORD not in .env. "
                              "Add them to enable live Robinhood holdings."),
                 "authenticated": False}
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return {"ok": False,
                 "message": "robin_stocks library not installed",
                 "authenticated": False,
                 "remediation": ("pip install robin_stocks --break-system-packages")}
    if force:
        # Drop the (possibly stale) belief so we actually re-authenticate.
        _logged_in = False
        try:
            rh.authentication.logout()
        except Exception:
            pass
    if _logged_in:
        return {"ok": True, "message": "already authenticated",
                 "authenticated": True, "username": RH_USERNAME}
    try:
        # Compute MFA code from TOTP secret if available.
        mfa = _compute_totp_code(RH_TOTP_SECRET) if RH_TOTP_SECRET else None
        # Phase 2A.29.12 — share the cached-session pickle with
        # setup_rh_session.py so one-time interactive login (when TOTP
        # isn't configured) is reusable across processes. Drop the 24h
        # expiresIn cap; robin_stocks default session is much longer.
        kwargs: dict = {"username": RH_USERNAME, "password": RH_PASSWORD,
                         "store_session": True,
                         "pickle_name": "iron_mind_rh.pickle"}
        if mfa:
            kwargs["mfa_code"] = mfa
        result = rh.login(**kwargs)
        # robin_stocks does NOT raise when a device-approval / MFA challenge
        # fails (e.g. the approval poll gets 429-throttled). It prints
        # "Login failed" and returns None or a token-less dict, leaving NO valid
        # session. Old code ignored the return and set _logged_in=True anyway --
        # so every later live call ("get_all_stock_orders can only be called
        # when logged in") failed while rh_login claimed success. VERIFY instead.
        authed = bool(isinstance(result, dict) and result.get("access_token"))
        if not authed:
            try:
                authed = bool(rh.profiles.load_account_profile())  # cheap authed probe
            except Exception:
                authed = False
        if not authed:
            _logged_in = False
            return {"ok": False, "authenticated": False,
                    "message": ("Robinhood re-auth required: the saved session expired and "
                                "automatic re-login could not complete (no TOTP, device-approval "
                                "2FA was rate-limited)."),
                    "remediation": ("Set RH_TOTP_SECRET in .env -- the base32 secret from "
                                    "Robinhood > Settings > Security > Two-Factor > Authenticator App. "
                                    "Then re-login is fully automatic (no phone tap, no 429). "
                                    "One-time alternative: run setup_rh_session.py and approve on your phone.")}
        _logged_in = True
        _log(f"[RH] authenticated as {RH_USERNAME}")
        return {"ok": True, "message": "login successful",
                 "authenticated": True, "username": RH_USERNAME}
    except Exception as e:
        _logged_in = False
        return {"ok": False, "message": f"login failed: {type(e).__name__}: {e}",
                 "authenticated": False,
                 "remediation": ("Check RH_USERNAME/RH_PASSWORD and "
                                  "RH_TOTP_SECRET in secrets.local.json. SMS-only accounts "
                                  "need RH_TOTP_SECRET (base32 from "
                                  "RH 2FA setup screen).")}


_relogin_attempts = []

def rh_session_keepalive() -> dict:
    """PROACTIVE keep-alive — verify the robin_stocks session is live and re-login
    BEFORE it silently dies. Called on a timer (the OAuth refresh loop). With
    RH_TOTP_SECRET set this renews fully autonomously forever; without it, it reports
    the one-time re-auth that's needed. Returns {ok, authenticated, action}."""
    if not rh_credentials_present():
        return {"ok": False, "authenticated": False, "action": "no_credentials"}
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return {"ok": False, "authenticated": False, "action": "no_library"}
    if _logged_in and _rh_session_alive(rh):
        return {"ok": True, "authenticated": True, "action": "alive"}
    
    # ANTI-429 BACKOFF: max 3 attempts per hour tracking.
    global _relogin_attempts
    _now = time.time()
    # Prune attempts older than 1 hour
    _relogin_attempts = [ts for ts in _relogin_attempts if _now - ts < 3600]
    
    if len(_relogin_attempts) >= 3:
        return {"ok": False, "authenticated": False, "action": "reauth_pending_backoff",
                "message": ("Robinhood session lapsed and max 3 automated relogin attempts "
                            "per hour exceeded (possible 429 storm or persistent rejection). "
                            "Requires Alex review (needs Alex) to manually clear or approve device.")}
                            
    _relogin_attempts.append(_now)

    # Session lapsed -> SOFT re-login via the stored refresh token (no 2FA). This keeps
    # the session alive for the refresh token's full lifetime with NO TOTP seed.
    r = _relogin_soft()
    return {"ok": bool(r.get("ok")), "authenticated": bool(r.get("authenticated")),
            "action": "relogin_ok" if r.get("ok") else "relogin_failed",
            "message": r.get("message"), "remediation": r.get("remediation")}

def rh_session_health() -> dict:
    """Health surface for the watchdog/sentinel. With the refresh-token soft-relogin +
    90-min keep-alive + desktop-screenshot fallback, NO TOTP is needed — TOTP is only
    optional belt-and-suspenders. The only hard-stop is missing credentials."""
    creds = rh_credentials_present()
    totp = bool(RH_TOTP_SECRET)
    rh = _lazy_import_robin_stocks()
    alive = bool(_logged_in and rh and _rh_session_alive(rh)) if creds else False
    if not creds:
        status, note = "no_credentials", "RH_USERNAME/RH_PASSWORD not set."
    elif alive:
        status, note = "healthy", ("Session live; keep-alive renews it via the refresh "
                                   "token (no 2FA). " + ("TOTP set." if totp else "No TOTP needed."))
    else:
        status, note = ("reauth_pending",
                        "Access token lapsed; the keep-alive will soft-relogin via the "
                        "refresh token (no 2FA). If the refresh token is fully dead, the "
                        "tax-lot tool falls back to reading the on-screen RH via screenshot. "
                        + ("TOTP set for a clean API re-login." if totp else
                           "TOTP optional (refresh token + screenshot fallback cover it)."))
    return {"ok": status in ("healthy",), "status": status,
            "credentials": creds, "totp_configured": totp, "session_alive": alive,
            "note": note}


# ---------------------------------------------------------------------------
# Manual account layer — Roth IRA and other accounts NOT reachable via the
# unofficial robin_stocks API.
#
# Why this exists
# ===============
# RH launched Retirement (IRAs) in 2023 on a separate API surface:
#   - /retirement/* paths on api.robinhood.com don't exist (404)
#   - phoenix.robinhood.com requires TLS 1.3 cipher suites that Python's
#     requests stack can't negotiate (SSL handshake failure)
#   - The unofficial robin_stocks library was never updated to support
#     retirement accounts
#
# So Iron Mind stores Roth IRA holdings in a local JSON file and merges
# them into rh_holdings() as a synthetic second account. The audit
# pipeline can't tell the difference between live and manual — same
# compounder math runs on both.
#
# Operator updates the file via /roth_set TICKER=SHARES@PRICE,... or by
# hand-editing data/manual_rh_accounts.json.
# ---------------------------------------------------------------------------

def _load_manual_accounts() -> list[dict]:
    """Load manually-registered RH accounts (Roth IRA, etc.) from disk.

    File format (data/manual_rh_accounts.json):
      {
        "as_of": "2026-05-12",
        "accounts": [
          {
            "account_number": "ROTH-IRA",
            "type": "roth_ira",
            "type_raw": "ira_roth",
            "portfolio_cash": 0.00,
            "holdings": {
              "TICKER": {"shares": 10.5, "avg_buy_price": 150.25,
                          "equity": 1750.00, "name": "..."}
            }
          }
        ]
      }
    Returns [] if file missing or unreadable."""
    if not _MANUAL_ACCOUNTS_FILE.exists():
        return []
    try:
        data = json.loads(_MANUAL_ACCOUNTS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        _log(f"[RH] manual accounts load failed: {type(e).__name__}: {e}")
        return []
    if not isinstance(data, dict):
        return []
    accounts = data.get("accounts", [])
    if not isinstance(accounts, list):
        return []
    return accounts


def manual_roth_set(positions: dict) -> dict:
    """Replace the Roth IRA holdings file. positions is
    {ticker: {shares, avg_buy_price, equity}}.

    Returns {ok, message, total_equity, n_positions}."""
    if not isinstance(positions, dict):
        return {"ok": False, "error": "positions must be a dict"}
    cleaned: dict = {}
    total_eq = 0.0
    for tk, p in positions.items():
        if not isinstance(p, dict):
            continue
        try:
            shares = float(p.get("shares", 0) or 0)
            avg = float(p.get("avg_buy_price", 0) or 0)
            equity = float(p.get("equity", 0) or 0)
        except Exception:
            continue
        if shares <= 0:
            continue
        # If equity not given, fall back to shares * avg (rough).
        if equity <= 0:
            equity = shares * avg
        cleaned[tk.upper()] = {
            "shares": round(shares, 6),
            "avg_buy_price": round(avg, 4),
            "equity": round(equity, 2),
            "cost_basis_total": round(shares * avg, 2),
            "name": p.get("name", ""),
            "type": p.get("type", "stock"),
        }
        total_eq += equity
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "as_of": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
        "accounts": [
            {
                "account_number": "ROTH-IRA",
                "type": "roth_ira",
                "type_raw": "ira_roth",
                "equity_total": round(total_eq, 2),
                "portfolio_cash": 0.0,
                "holdings": cleaned,
            }
        ],
    }
    try:
        _MANUAL_ACCOUNTS_FILE.write_text(
            json.dumps(payload, indent=2), encoding="utf-8")
    except Exception as e:
        return {"ok": False,
                 "error": f"write failed: {type(e).__name__}: {e}"}
    # Invalidate cache so next rh_holdings() pulls fresh.
    _holdings_cache["ts"] = 0
    _holdings_cache["data"] = None
    return {"ok": True,
             "message": f"Wrote {len(cleaned)} Roth positions "
                         f"(${total_eq:,.2f} equity) to "
                         f"{_MANUAL_ACCOUNTS_FILE.name}",
             "total_equity": round(total_eq, 2),
             "n_positions": len(cleaned),
             "path": str(_MANUAL_ACCOUNTS_FILE)}


def manual_roth_clear() -> dict:
    """Delete the manual Roth holdings file."""
    if not _MANUAL_ACCOUNTS_FILE.exists():
        return {"ok": True, "message": "no manual accounts file to clear"}
    try:
        _MANUAL_ACCOUNTS_FILE.unlink()
    except Exception as e:
        return {"ok": False, "error": f"unlink failed: {e}"}
    _holdings_cache["ts"] = 0
    _holdings_cache["data"] = None
    return {"ok": True, "message": "manual Roth holdings cleared"}


def manual_roth_get() -> dict:
    """Return current manual Roth contents (debug/inspection)."""
    accounts = _load_manual_accounts()
    return {"ok": True, "accounts": accounts,
             "path": str(_MANUAL_ACCOUNTS_FILE)}


_ACCOUNT_TYPE_LABELS = {
    "individual": "individual",
    "ira_roth": "roth_ira",
    "ira_traditional": "traditional_ira",
    "ira_rollover": "rollover_ira",
    "joint": "joint",
    "cash_management": "cash_mgmt",
}

# Phase 2A.47 — Dead/delisted tickers that the RH API returns 400 for on
# every fundamentals/quotes fetch. robin_stocks' build_holdings() iterates
# ALL positions including zero-share stale entries and hits the RH API for
# each one. These ghost tickers show up as 400 errors on every rh_holdings()
# call. Filter them out at the merge stage (they have 0 shares / 0 equity
# so they carry no value anyway).
# SBRCY = Sberbank ADR (delisted after Russia sanctions, 2022)
# OGZPY = Gazprom ADR (delisted after Russia sanctions, 2022)
# PSTH^ = Bill Ackman SPAC warrants (expired/delisted)
_DEAD_TICKERS: set = {"SBRCY", "OGZPY", "PSTH^", "PSTH"}


def _normalize_account_type(raw_type: str) -> str:
    """Map RH brokerage_account_type → Iron Mind canonical label."""
    if not raw_type:
        return "unknown"
    return _ACCOUNT_TYPE_LABELS.get(raw_type.lower(), raw_type.lower())


def _list_rh_accounts() -> list[dict]:
    """Enumerate ALL Robinhood accounts on this login (individual, Roth IRA,
    traditional IRA, etc.). Returns a list of dicts with keys:
      {account_number, type, equity_total, portfolio_cash, url}
    Returns [] on failure (caller falls back to default account)."""
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return []
    accounts: list[dict] = []
    try:
        # robin_stocks exposes a generic GET helper. The accounts endpoint
        # is paginated; request_get with dataType='results' auto-paginates.
        results = None
        try:
            from robin_stocks.robinhood.helper import request_get  # type: ignore
            results = request_get(
                "https://api.robinhood.com/accounts/",
                dataType="results",
            )
        except Exception:
            # Fallback: try urls module if helper path moved
            try:
                from robin_stocks.robinhood import urls as _urls  # type: ignore
                from robin_stocks.robinhood.helper import request_get  # type: ignore
                results = request_get(_urls.accounts(), dataType="results")
            except Exception as e2:
                _log(f"[RH] accounts enumeration failed: "
                     f"{type(e2).__name__}: {e2}")
                return []
        if not isinstance(results, list):
            return []
        for acct in results:
            if not isinstance(acct, dict):
                continue
            acct_num = acct.get("account_number") or ""
            if not acct_num:
                continue
            raw_type = (acct.get("brokerage_account_type") or "").strip()
            # Some Roth IRA accounts surface type under "type" instead.
            if not raw_type:
                raw_type = (acct.get("type") or "").strip()
            try:
                eq_total = float(acct.get("equity_total")
                                 or acct.get("equity")
                                 or 0)
            except Exception:
                eq_total = 0.0
            try:
                cash = float(acct.get("portfolio_cash") or 0)
            except Exception:
                cash = 0.0
            accounts.append({
                "account_number": acct_num,
                "type_raw": raw_type,
                "type": _normalize_account_type(raw_type),
                "equity_total": round(eq_total, 2),
                "portfolio_cash": round(cash, 2),
                "url": acct.get("url", ""),
            })
    except Exception as e:
        _log(f"[RH] _list_rh_accounts unexpected: {type(e).__name__}: {e}")
        return []
    return accounts


def _build_holdings_for_account(account_number: str) -> dict:
    """Wrap rh.account.build_holdings(account_number=...) with safe fallback
    on signature differences across robin_stocks versions."""
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return {}
    try:
        return rh.account.build_holdings(account_number=account_number) or {}
    except TypeError:
        # Older robin_stocks versions don't accept account_number — drop it.
        # In that case we can only get the primary account; signal upstream.
        try:
            return rh.account.build_holdings() or {}
        except Exception as e:
            _log(f"[RH] build_holdings(no-acct) failed: "
                 f"{type(e).__name__}: {e}")
            return {}
    except Exception as e:
        _log(f"[RH] build_holdings({account_number}) failed: "
             f"{type(e).__name__}: {e}")
        return {}


def rh_holdings() -> dict:
    """Fetch current Robinhood holdings across ALL accounts (Individual +
    Roth IRA + any others). 5-minute cache.

    Returns:
      {
        "ok": bool,
        "as_of": iso8601,
        "total_equity_usd": float,             # COMBINED across accounts
        "total_cash_usd": float,                # COMBINED cash sweep
        "holdings": {ticker → {shares, avg_buy_price, equity, weight_pct,
                                 cost_basis_total, unrealized_pnl_pct,
                                 accounts: [{type, shares, equity}, ...]}},
        "accounts": [
          {account_number, type, equity_total, portfolio_cash,
           n_positions, holdings: {ticker → {...}}},
          ...
        ],
        "n_positions": int,                     # unique tickers across all
      }
      or {"ok": False, "error": str}.
    """
    now = time.time()
    cached = _holdings_cache.get("data")
    if cached and (now - _holdings_cache["ts"]) < _HOLDINGS_TTL_SECS:
        return cached
    # Disk cache — avoids live login across process restarts within 24h.
    # Load from disk if the in-memory cache is cold but file is fresh.
    if not cached and _HOLDINGS_DISK_CACHE.exists():
        try:
            disk = json.loads(_HOLDINGS_DISK_CACHE.read_text(encoding="utf-8"))
            disk_ts = disk.get("_cache_ts", 0)
            if (now - disk_ts) < _HOLDINGS_TTL_SECS and disk.get("ok"):
                _holdings_cache["ts"] = disk_ts
                _holdings_cache["data"] = disk
                _log("[RH] holdings loaded from disk cache (no login needed)")
                return disk
        except Exception as _dc_e:
            _log(f"[RH] disk cache read failed (will live-fetch): {_dc_e}")
    login = rh_login()
    if not login.get("ok"):
        return {"ok": False, "error": login.get("message", "login failed")}
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return {"ok": False, "error": "robin_stocks not available"}

    accounts = _list_rh_accounts()
    if not accounts:
        # Couldn't enumerate — fall back to primary-account-only behavior so
        # we don't hard-fail when the helper path changes between versions.
        _log("[RH] account enumeration empty; falling back to primary "
             "build_holdings()")
        try:
            raw = rh.account.build_holdings() or {}
        except Exception as e:
            return {"ok": False,
                    "error": f"build_holdings failed: "
                             f"{type(e).__name__}: {e}"}
        accounts = [{
            "account_number": "(primary)",
            "type": "individual",
            "type_raw": "individual",
            "equity_total": 0.0,
            "portfolio_cash": 0.0,
            "url": "",
            "_raw_holdings": raw,
        }]
    else:
        # Pull holdings for each enumerated account.
        for acct in accounts:
            acct["_raw_holdings"] = _build_holdings_for_account(
                acct["account_number"])

    # Merge in manually-registered accounts (Roth IRA, etc.). These come
    # from data/manual_rh_accounts.json because the unofficial robin_stocks
    # API can't reach RH Retirement. Same shape as live accounts so the
    # downstream pipeline can't tell them apart.
    #
    # Live pricing: shares + avg_buy_price are stored; equity is RECOMPUTED
    # on every call using live FMP/Finviz prices (via iron_mind_finance).
    # This gives genuine 24/7 live equity values for IRA positions without
    # any RH API access — share counts only change when the operator
    # actually trades in the Roth (rare; contribution-driven account).
    manual_accounts = _load_manual_accounts()
    live_prices: dict = {}
    if manual_accounts:
        # Collect every ticker across all manual accounts.
        tickers_needed = set()
        for ma in manual_accounts:
            for tk in (ma.get("holdings") or {}).keys():
                tickers_needed.add(tk.upper())
        # Pull live prices in one batch. Graceful fallback to stored
        # equity if FMP unavailable.
        if tickers_needed:
            try:
                import iron_mind_finance as _FIN  # type: ignore
                for tk in tickers_needed:
                    try:
                        px = None
                        if hasattr(_FIN, "reconcile_price"):
                            r = _FIN.reconcile_price(tk)
                            if isinstance(r, dict):
                                # Prefer mid-of-sources (agreed_price), else
                                # whichever single source returned data.
                                px = (r.get("agreed_price")
                                      or r.get("broker_price")
                                      or r.get("finviz_price")
                                      or r.get("fmp_price"))
                        if px and float(px) > 0:
                            live_prices[tk] = float(px)
                    except Exception as e:
                        _log(f"[RH] live price fetch failed for {tk}: "
                             f"{type(e).__name__}: {e}")
            except Exception as e:
                _log(f"[RH] iron_mind_finance import failed; falling back "
                     f"to stored equity for manual accounts: {e}")

    for manual in manual_accounts:
        if not isinstance(manual, dict):
            continue
        m_holdings = manual.get("holdings", {})
        if not isinstance(m_holdings, dict):
            m_holdings = {}
        # Convert {ticker: {shares, avg_buy_price, equity}} to the same
        # shape build_holdings() returns ({ticker: {quantity, ...}}).
        # Use live FMP price × shares if available, else fall back to
        # the stored equity from the file.
        raw_shaped: dict = {}
        recomputed_total = 0.0
        for tk, p in m_holdings.items():
            try:
                tk_u = tk.upper()
                shares = float(p.get("shares", 0) or 0)
                avg = float(p.get("avg_buy_price", 0) or 0)
                stored_equity = float(p.get("equity", 0) or 0)
                live_px = live_prices.get(tk_u)
                if live_px and shares > 0:
                    equity = round(shares * live_px, 2)
                    price_source = "live"
                else:
                    equity = stored_equity
                    price_source = "stored"
                raw_shaped[tk_u] = {
                    "quantity": shares,
                    "average_buy_price": avg,
                    "equity": equity,
                    "name": p.get("name", ""),
                    "type": p.get("type", "stock"),
                    "_price_source": price_source,
                    "_live_price": live_px or 0,
                }
                recomputed_total += equity
            except Exception:
                continue
        # Prefer recomputed total when we got at least one live price;
        # otherwise fall back to file-stored equity_total.
        if any(v["_price_source"] == "live" for v in raw_shaped.values()):
            eq_total = recomputed_total
        else:
            eq_total = manual.get("equity_total")
            if not eq_total:
                try:
                    eq_total = sum(float(p.get("equity", 0) or 0)
                                     for p in m_holdings.values())
                except Exception:
                    eq_total = 0.0
        accounts.append({
            "account_number": manual.get("account_number", "MANUAL"),
            "type": _normalize_account_type(
                manual.get("type_raw") or manual.get("type", "unknown")),
            "type_raw": manual.get("type_raw", manual.get("type", "manual")),
            "equity_total": round(float(eq_total or 0), 2),
            "portfolio_cash": round(
                float(manual.get("portfolio_cash") or 0), 2),
            "url": "",
            "_raw_holdings": raw_shaped,
            "_source": "manual",
        })

    combined: dict = {}
    accounts_out: list[dict] = []
    grand_equity = 0.0
    grand_cash = 0.0

    for acct in accounts:
        raw = acct.get("_raw_holdings") or {}
        if not isinstance(raw, dict):
            raw = {}
        acct_label = acct.get("type", "unknown")
        acct_eq = 0.0
        acct_positions: dict = {}
        for ticker, h in raw.items():
            tk = ticker.upper()
            # Phase 2A.47 — skip known-dead/delisted tickers. These produce
            # 400 errors on every RH API fundamentals/quotes call and carry
            # no value (0 shares, 0 equity). Silently drop them here so the
            # 400 errors stop spamming the boot log.
            if tk in _DEAD_TICKERS:
                continue
            try:
                shares = float(h.get("quantity", 0) or 0)
                avg = float(h.get("average_buy_price", 0) or 0)
                equity = float(h.get("equity", 0) or 0)
            except Exception:
                continue
            if shares <= 0 and equity <= 0:
                continue
            pos = {
                "shares": shares,
                "avg_buy_price": round(avg, 2),
                "equity": round(equity, 2),
                "cost_basis_total": round(shares * avg, 2),
                "name": (h.get("name", "") or "")[:60],
                "type": h.get("type", ""),
            }
            acct_positions[tk] = pos
            acct_eq += equity
            # Merge into combined view, summing equity + shares across accts.
            if tk not in combined:
                combined[tk] = {
                    "shares": shares,
                    "avg_buy_price": round(avg, 2),
                    "equity": round(equity, 2),
                    "cost_basis_total": round(shares * avg, 2),
                    "name": pos["name"],
                    "type": pos["type"],
                    "accounts": [{"type": acct_label,
                                   "shares": shares,
                                   "equity": round(equity, 2),
                                   "avg_buy_price": round(avg, 2)}],
                }
            else:
                c = combined[tk]
                old_shares = c["shares"]
                old_cb = c["cost_basis_total"]
                c["shares"] = old_shares + shares
                c["equity"] = round(c["equity"] + equity, 2)
                c["cost_basis_total"] = round(old_cb + (shares * avg), 2)
                # share-weighted avg buy price across accounts
                if c["shares"] > 0:
                    c["avg_buy_price"] = round(
                        c["cost_basis_total"] / c["shares"], 2)
                c["accounts"].append({"type": acct_label,
                                       "shares": shares,
                                       "equity": round(equity, 2),
                                       "avg_buy_price": round(avg, 2)})

        # Account-level totals: prefer authoritative RH equity_total when
        # available, fall back to computed sum.
        reported_eq = acct.get("equity_total") or 0.0
        cash = acct.get("portfolio_cash") or 0.0
        if reported_eq > 0:
            grand_equity += reported_eq
        else:
            grand_equity += acct_eq
        grand_cash += cash

        accounts_out.append({
            "account_number": acct.get("account_number", ""),
            "type": acct_label,
            "type_raw": acct.get("type_raw", ""),
            "equity_total": round(reported_eq if reported_eq > 0 else acct_eq, 2),
            "positions_equity": round(acct_eq, 2),
            "portfolio_cash": round(cash, 2),
            "n_positions": len(acct_positions),
            "holdings": acct_positions,
        })

    # Compute weights against combined position equity (excludes cash).
    combined_position_eq = sum(h["equity"] for h in combined.values())
    if combined_position_eq > 0:
        for tk, h in combined.items():
            h["weight_pct"] = round(
                (h["equity"] / combined_position_eq) * 100, 2)
            if h["cost_basis_total"] > 0:
                pnl = ((h["equity"] / h["cost_basis_total"]) - 1) * 100
                h["unrealized_pnl_pct"] = round(pnl, 1)

    out = {
        "ok": True,
        "as_of": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        "total_equity_usd": round(grand_equity, 2),
        "total_cash_usd": round(grand_cash, 2),
        "positions_equity_usd": round(combined_position_eq, 2),
        "holdings": combined,
        "accounts": accounts_out,
        "n_accounts": len(accounts_out),
        "n_positions": len(combined),
    }
    _holdings_cache["ts"] = now
    _holdings_cache["data"] = out
    # Persist to disk so the next process restart skips live login.
    try:
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        disk_out = dict(out)
        disk_out["_cache_ts"] = now
        _HOLDINGS_DISK_CACHE.write_text(
            json.dumps(disk_out, default=str), encoding="utf-8"
        )
        _log("[RH] holdings saved to disk cache")
    except Exception as _dw_e:
        _log(f"[RH] disk cache write failed (non-fatal): {_dw_e}")
    return out


def rh_position_lots(ticker: str) -> dict:
    """Reconstruct the CURRENT tax lots for `ticker` from Robinhood order history
    via FIFO, so holding period (STCG vs LTCG) is computed on the shares ACTUALLY
    held right now.

    This is the only correct source. A position's `created_at` is the date it was
    FIRST opened, which is WRONG once you've sold to zero and rebought -- e.g. MU
    opened 2017, fully sold by 2020, rebought 2026; the held shares are 2026
    short-term, not 2017 long-term. FIFO matches Robinhood's default lot method.

    Returns {ok, ticker, current_shares, avg_cost, lots:[{date,shares,price,
    days_held,term}], oldest_acquisition_date, tax_treatment ('STCG'|'LTCG'|
    'MIXED'), short_term_shares, long_term_shares}."""
    from datetime import datetime, timezone
    t = (ticker or "").upper().strip()
    if not t:
        return {"ok": False, "error": "no ticker"}
    login = rh_login()
    if not login.get("ok"):
        # The API session is down and couldn't auto-heal (no TOTP yet). Do NOT dead-end:
        # RH is always open + logged in on Alex's desktop, so direct Iron Mind to read
        # the lots from the SCREEN via screenshot + analyze_screenshot (the
        # update_portfolio_position pattern -- reads pixels, not the safety-blocked
        # brokerage automation). This makes the tool actionable with zero re-auth.
        return {"ok": False,
                "error": login.get("message", "robinhood login failed"),
                "browser_fallback": True,
                "fallback_hint": (
                    f"RH API session is down. Robinhood is open + logged in on the desktop "
                    f"-- read {t}'s lots directly: navigate the on-screen RH to Account > "
                    f"Tax center (or the {t} position's cost-basis detail), screenshot(), then "
                    f"analyze_screenshot('extract the tax lots for {t}: acquired date, shares, "
                    f"cost/share, and short- vs long-term'). Reads the screen, not the API."),
                "remediation": login.get("remediation")}
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return {"ok": False, "error": "robin_stocks not available"}
    try:
        instr = rh.stocks.get_instruments_by_symbols(t)
        if not instr or not instr[0].get("url"):
            return {"ok": False, "error": f"no instrument for {t}"}
        url = instr[0]["url"]
        orders = _get_all_orders_cached()   # cached 12h -- the slow fetch happens once, not per ticker
    except Exception as e:
        return {"ok": False,
                "error": f"order history fetch failed: {e}",
                "browser_fallback": True,
                "fallback_hint": (
                    f"RH order-history fetch failed. RH is open + logged in on the desktop -- "
                    f"read {t}'s lots from the SCREEN: screenshot() the RH Tax center / {t} "
                    f"cost-basis, then analyze_screenshot to extract acquired date, shares, "
                    f"cost/share, ST vs LT."),
                "remediation": ("Robinhood session likely expired. Add RH_TOTP_SECRET to "
                                "secrets.local.json for automatic re-login (base32 from RH 2FA "
                                "> Authenticator App), OR rely on the desktop-screenshot fallback above.")}

    def _odate(o):
        return o.get("last_transaction_at") or o.get("created_at") or ""
    filled = sorted((o for o in orders if o.get("instrument") == url and o.get("state") == "filled"), key=_odate)

    # Corporate-action adjustment (2026-06-09): the orders API stores quantities
    # and prices AS TRADED -- pre-split orders carry pre-split numbers. Replaying
    # FIFO without scaling makes post-split sells over-consume old lots and
    # misclassifies ST vs LT shares (a 10:1 split like NVDA 2024 would make 90%
    # of an old lot's shares look newly acquired). Scale every OPEN lot at each
    # split's execution date while replaying chronologically.
    splits: list[tuple] = []
    splits_adjusted = True
    try:
        for s in (rh.stocks.get_splits(t) or []):
            ed = str(s.get("execution_date") or "")[:10]
            mult = float(s.get("multiplier") or 0)
            div = float(s.get("divisor") or 0)
            if ed and mult > 0 and div > 0 and abs(mult / div - 1.0) > 1e-9:
                splits.append((ed, mult / div))
        splits.sort()
    except Exception:
        splits, splits_adjusted = [], False  # degrade: lots stand unadjusted, flagged below

    # FIFO: buys push lots; sells consume the OLDEST lots first.
    lots: list[list] = []  # [shares_remaining, "YYYY-MM-DD", price]
    _si = 0

    def _apply_splits_until(date_str: str):
        nonlocal _si
        while _si < len(splits) and splits[_si][0] <= date_str:
            ratio = splits[_si][1]
            for _l in lots:
                _l[0] *= ratio
                _l[2] /= ratio
            _si += 1

    for o in filled:
        qty = float(o.get("cumulative_quantity", 0) or 0)
        if qty <= 0:
            continue
        px = float(o.get("average_price", 0) or 0)
        dt = _odate(o)[:10]
        _apply_splits_until(dt)
        if o.get("side") == "buy":
            lots.append([qty, dt, px])
        else:  # sell -> FIFO consume
            rem = qty
            while rem > 1e-9 and lots:
                if lots[0][0] <= rem + 1e-9:
                    rem -= lots[0][0]; lots.pop(0)
                else:
                    lots[0][0] -= rem; rem = 0.0
    _apply_splits_until("9999-12-31")   # splits after the last order still scale held lots

    now = datetime.now(timezone.utc)
    LTCG_DAYS = 366
    out_lots, st_sh, lt_sh = [], 0.0, 0.0
    for shares, dt, px in lots:
        days = None
        try:
            if dt:
                d = datetime.fromisoformat(dt).replace(tzinfo=timezone.utc)
                days = (now - d).days
        except Exception:
            pass
        term = "LTCG" if (days is not None and days >= LTCG_DAYS) else "STCG" if days is not None else "UNKNOWN"
        if term == "LTCG":
            lt_sh += shares
        elif term == "STCG":
            st_sh += shares
        out_lots.append({"date": dt, "shares": round(shares, 4), "price": round(px, 2),
                         "days_held": days, "term": term})
    cur = round(st_sh + lt_sh, 4)
    avg = round(sum(l[0] * l[2] for l in lots) / cur, 4) if cur > 0 else 0.0
    treatment = ("LTCG" if (st_sh < 1e-6 and lt_sh > 0)
                 else "STCG" if (lt_sh < 1e-6 and st_sh > 0)
                 else "MIXED" if (st_sh > 0 and lt_sh > 0) else "UNKNOWN")
    return {"ok": True, "ticker": t, "current_shares": cur, "avg_cost": avg,
            "lots": out_lots, "oldest_acquisition_date": out_lots[0]["date"] if out_lots else None,
            "tax_treatment": treatment,
            "short_term_shares": round(st_sh, 4), "long_term_shares": round(lt_sh, 4),
            "splits_adjusted": splits_adjusted,
            "splits_applied": len(splits)}


def rh_logout() -> dict:
    """Best-effort logout. Returns {ok, message}."""
    global _logged_in
    rh = _lazy_import_robin_stocks()
    if rh is None or not _logged_in:
        return {"ok": True, "message": "not logged in"}
    try:
        rh.logout()
        _logged_in = False
        return {"ok": True, "message": "logged out"}
    except Exception as e:
        return {"ok": False, "message": f"logout failed: {e}"}


def rh_health_check() -> dict:
    """Probe — credentials present, library installed, login + fetch one
    field. Returns {ok, credentials, library, login, sample}."""
    out: dict = {
        "ok": True,
        "credentials_present": rh_credentials_present(),
        "totp_present": bool(RH_TOTP_SECRET),
        "library_installed": False,
        "login_ok": False,
        "sample_ticker_count": 0,
    }
    if not out["credentials_present"]:
        out["ok"] = False
        out["message"] = ("RH_USERNAME/RH_PASSWORD not in .env. "
                           "Add them and restart to enable live holdings.")
        return out
    rh = _lazy_import_robin_stocks()
    out["library_installed"] = (rh is not None)
    if not out["library_installed"]:
        out["ok"] = False
        out["message"] = ("Run: pip install robin_stocks "
                           "--break-system-packages")
        return out
    login = rh_login()
    out["login_ok"] = login.get("ok", False)
    if not out["login_ok"]:
        out["ok"] = False
        out["message"] = login.get("message", "login failed")
        return out
    holdings = rh_holdings()
    if holdings.get("ok"):
        out["sample_ticker_count"] = holdings.get("n_positions", 0)
        out["total_equity_usd"] = holdings.get("total_equity_usd")
        out["total_cash_usd"] = holdings.get("total_cash_usd", 0)
        accounts = holdings.get("accounts", []) or []
        out["n_accounts"] = len(accounts)
        out["accounts_breakdown"] = [
            {"type": a.get("type"),
             "equity_total": a.get("equity_total"),
             "n_positions": a.get("n_positions"),
             "cash": a.get("portfolio_cash")}
            for a in accounts
        ]
        acct_blurb = ", ".join(
            f"{a.get('type')} ${a.get('equity_total', 0):,.0f}"
            f" ({a.get('n_positions', 0)}p)"
            for a in accounts
        )
        out["message"] = (
            f"Live RH connection OK. "
            f"{out['sample_ticker_count']} unique tickers across "
            f"{out['n_accounts']} account(s). "
            f"Total ${out['total_equity_usd']:,.2f}"
            f" + cash ${out['total_cash_usd']:,.2f}. "
            f"Breakdown: {acct_blurb}."
        )
    else:
        out["ok"] = False
        out["message"] = holdings.get("error", "holdings fetch failed")
    return out


RH_TOOL_IMPLS: dict[str, Callable] = {
    "rh_login": rh_login,
    "rh_holdings": rh_holdings,
    "rh_position_lots": rh_position_lots,
    "rh_logout": rh_logout,
    "rh_health_check": rh_health_check,
    "manual_roth_set": manual_roth_set,
    "manual_roth_clear": manual_roth_clear,
    "manual_roth_get": manual_roth_get,
}

RH_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "rh_holdings",
        "description": (
            "Fetch live Robinhood holdings via unofficial robin_stocks "
            "API. 5-min cache. Returns ticker → {shares, avg_buy_price, "
            "equity, weight_pct, unrealized_pnl_pct} plus total equity. "
            "Off by default — only works if RH_USERNAME/RH_PASSWORD set "
            "in .env."
        ),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "rh_position_lots",
        "description": (
            "Reconstruct the CURRENT tax lots for a ticker from Robinhood order "
            "history (FIFO) -- the ONLY correct way to get holding period / "
            "STCG vs LTCG on the shares actually held, even after a sell-and-rebuy "
            "(position open date is wrong then). Returns current_shares, avg_cost, "
            "per-lot date+days_held+term, oldest_acquisition_date, tax_treatment "
            "(STCG/LTCG/MIXED), and short_term/long_term share counts. ALWAYS call "
            "this to determine holding period before recommending a sell/trim."
        ),
        "parameters": {"type": "object",
                       "properties": {"ticker": {"type": "string", "description": "stock symbol, e.g. MU"}},
                       "required": ["ticker"]},
    },
    {
        "name": "rh_health_check",
        "description": ("Probe live Robinhood connection — credentials, "
                         "library, login, holdings fetch."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "rh_logout",
        "description": "Logout of Robinhood session.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]

# ============================================================================
# BLUEPRINT v3.0 section 14.8 -- COMPOUNDER ENGINE SECURE EXECUTION LAYER
# (the Guardian Gate). ASCII only (rule #19).
# ----------------------------------------------------------------------------
# Permanent laws enforced here, in code:
#   * NOTHING places a live order without BOTH (a) the kill-switch explicitly
#     ON and (b) a per-batch human approval whose fingerprint matches the EXACT
#     proposal. Default = OFF => dry-run. Fail-safe, never fail-open.
#   * Every structural cap is REJECT-not-clamp: 5-10 names, hard 25% per-name
#     weight at cost, fractional (half) Kelly ceiling, 5% cash reserve floor,
#     20% per-batch turnover, 30% minimum margin of safety on buys.
#   * NO leverage / margin / options / shorting -- only equity cash buy/sell.
#   * Drawdown circuit-breaker pauses BUYING (never auto-sells).
#   * Double-entry append-only ledger + broker reconciliation; mismatch HALTS.
# Every function is pure / injectable (portfolio, submit_fn, ledger_path) so it
# is fully unit-testable with no network and no robin_stocks installed.
# ============================================================================

import hashlib

# Structural locks (BLUEPRINT section 14). These are hard ceilings; config may
# only make them STRICTER, never looser. (A min-positions floor was declared but
# never enforced and removed 2026-06-14 -- it conflicts with concentrate-with-
# conviction; the MAX caps are the real risk control. Re-add as a two-key
# trading-safety change if a hard diversification floor is ever wanted.)
# The ONLY account this compounder-execution layer may ever place on -- the
# Agentic sandbox (mirrors iron_mind_trader.AGENTIC_ACCOUNT). Even though this
# layer is dormant (kill-switch OFF, registered in no tool registry), pin the
# account so a future wiring can NEVER route a fractional order to a real
# Individual/Roth. Env override, else the pinned sandbox number. (2026-06-15)
_SANDBOX_ACCOUNT_LITERAL = "440425833"   # un-overridable sandbox pin (matches trader.py)
_AGENTIC_ACCOUNT = (os.environ.get("AGENTIC_ACCOUNT_NUMBER") or _SANDBOX_ACCOUNT_LITERAL).strip()

EXEC_MAX_POSITIONS = 10
EXEC_MAX_NAME_WEIGHT = 0.25       # hard per-name cap AT COST; Kelly cannot exceed
EXEC_MIN_NAME_WEIGHT = 0.05       # min meaningful NEW position
EXEC_KELLY_FRACTION = 0.5         # half-Kelly; never exceed
EXEC_CASH_RESERVE_FLOOR = 0.05
EXEC_MAX_BATCH_TURNOVER = 0.20
EXEC_DRAWDOWN_BREAKER = 0.25
EXEC_MIN_MOS = 0.30
_EXEC_ENABLED_ENV = "COMPOUNDER_EXECUTION_ENABLED"
_OPS_LOG = _DATA_DIR / "becerra_ops_log.jsonl"
_EPS = 1e-9


def _execution_enabled() -> bool:
    """Kill-switch. Fail-safe: only an explicit true-ish value arms execution;
    unset, anything else, or any error => OFF. Never fail-open."""
    try:
        raw = str(_load_env_value(_EXEC_ENABLED_ENV, "")).strip().lower()
    except Exception:
        return False
    return raw in ("1", "true", "yes", "on")


def _batch_fingerprint(orders: list) -> str:
    """Deterministic sha256 of the EXACT order set. An approval carries this;
    approving batch A then swapping in batch B fails the gate."""
    norm = []
    for o in (orders or []):
        norm.append({
            "ticker": str(o.get("ticker", "")).upper().strip(),
            "side": str(o.get("side", "")).lower().strip(),
            "notional": round(float(o.get("notional", 0) or 0), 2),
            "shares": round(float(o.get("shares", 0) or 0), 6),
        })
    norm.sort(key=lambda x: (x["ticker"], x["side"]))
    blob = json.dumps(norm, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def fractional_kelly_weight(full_kelly: float) -> float:
    """The maximum weight a name may be sized to: half-Kelly, hard-capped at
    the per-name ceiling. full_kelly is the raw Kelly fraction (0..1)."""
    fk = max(0.0, float(full_kelly or 0))
    return min(EXEC_KELLY_FRACTION * fk, EXEC_MAX_NAME_WEIGHT)


def validate_proposal(proposal: dict, portfolio: dict) -> dict:
    """Reject-not-clamp validation against every section-14 structural lock.
    Pure function. Returns {ok, violations:[...], summary:{...}}."""
    violations: list[str] = []
    orders = (proposal or {}).get("orders") or []
    if not isinstance(orders, list) or not orders:
        return {"ok": False, "violations": ["empty or malformed proposal"], "summary": {}}

    total_equity = float((portfolio or {}).get("total_equity", 0) or 0)
    cash = float((portfolio or {}).get("cash", 0) or 0)
    positions = (portfolio or {}).get("positions") or {}
    if total_equity <= 0:
        return {"ok": False,
                "violations": ["portfolio total_equity unavailable -- fail-safe refuse"],
                "summary": {}}

    held = {t: float(p.get("equity", 0) or 0) for t, p in positions.items()}
    held_shares = {t: float(p.get("shares", 0) or 0) for t, p in positions.items()}
    cash_after = cash
    turnover_notional = 0.0
    names_after = {t for t, e in held.items() if e > 0}

    for o in orders:
        tk = str(o.get("ticker", "")).upper().strip()
        side = str(o.get("side", "")).lower().strip()
        if not tk:
            violations.append("order missing ticker")
            continue
        # No leverage / options / shorting -- forbid the order shapes outright.
        for forbidden in ("option", "leg", "leverage", "margin", "short", "multiplier", "strike", "expiration"):
            if forbidden in o:
                violations.append(f"{tk}: forbidden field '{forbidden}' (no leverage/options/short)")
        if side not in ("buy", "sell"):
            violations.append(f"{tk}: illegal side '{side}' (only equity buy/sell)")
            continue

        if side == "buy":
            notional = float(o.get("notional", 0) or 0)
            if notional <= 0:
                violations.append(f"{tk}: buy notional must be > 0")
                continue
            turnover_notional += notional
            cash_after -= notional
            add_weight = notional / total_equity
            new_equity = held.get(tk, 0.0) + notional
            new_weight = new_equity / total_equity
            if new_weight > EXEC_MAX_NAME_WEIGHT + _EPS:
                violations.append(
                    f"{tk}: post-buy weight {new_weight:.1%} exceeds hard "
                    f"{EXEC_MAX_NAME_WEIGHT:.0%} per-name cap")
            fk_cap = fractional_kelly_weight(o.get("full_kelly", 0))
            if add_weight > fk_cap + _EPS:
                violations.append(
                    f"{tk}: buy weight {add_weight:.1%} exceeds fractional-Kelly "
                    f"cap {fk_cap:.1%} (full_kelly={float(o.get('full_kelly', 0) or 0):.2f})")
            if held.get(tk, 0.0) <= 0 and new_weight < EXEC_MIN_NAME_WEIGHT - _EPS:
                violations.append(
                    f"{tk}: new position {new_weight:.1%} below min meaningful "
                    f"{EXEC_MIN_NAME_WEIGHT:.0%}")
            mos = float(o.get("mos", 0) or 0)
            if mos < EXEC_MIN_MOS - _EPS:
                violations.append(
                    f"{tk}: margin of safety {mos:.0%} below required {EXEC_MIN_MOS:.0%}")
            held[tk] = new_equity
            names_after.add(tk)
        else:  # sell
            shares = float(o.get("shares", 0) or 0)
            held_now = held_shares.get(tk, 0.0)
            if shares <= 0:
                violations.append(f"{tk}: sell shares must be > 0")
                continue
            if shares > held_now + _EPS:
                violations.append(f"{tk}: sell {shares} exceeds held {held_now} (no shorting)")
            px = (held.get(tk, 0.0) / held_now) if held_now > 0 else 0.0
            proceeds = px * shares
            turnover_notional += proceeds
            cash_after += proceeds
            held[tk] = max(0.0, held.get(tk, 0.0) - proceeds)
            held_shares[tk] = max(0.0, held_now - shares)
            if held[tk] <= 0:
                names_after.discard(tk)

    reserve_floor = EXEC_CASH_RESERVE_FLOOR * total_equity
    if cash_after < reserve_floor - 1e-6:
        violations.append(
            f"post-batch cash ${cash_after:,.2f} below {EXEC_CASH_RESERVE_FLOOR:.0%} "
            f"reserve floor ${reserve_floor:,.2f} (or would require leverage)")
    turnover = turnover_notional / total_equity if total_equity else 1.0
    if turnover > EXEC_MAX_BATCH_TURNOVER + _EPS:
        violations.append(
            f"batch turnover {turnover:.1%} exceeds {EXEC_MAX_BATCH_TURNOVER:.0%} cap")
    if len(names_after) > EXEC_MAX_POSITIONS:
        violations.append(
            f"book would hold {len(names_after)} names, exceeds {EXEC_MAX_POSITIONS}")

    return {"ok": len(violations) == 0, "violations": violations,
            "summary": {"cash_after": round(cash_after, 2),
                        "turnover": round(turnover, 4),
                        "names_after": sorted(names_after)}}


def check_drawdown_breaker(portfolio: dict, high_water: float | None = None) -> dict:
    """Pauses BUYING (not selling) once the book is >= EXEC_DRAWDOWN_BREAKER off
    its high-water mark. No reliable HWM => not tripped but flagged."""
    total_equity = float((portfolio or {}).get("total_equity", 0) or 0)
    hwm = float(high_water if high_water is not None
                else (portfolio or {}).get("high_water", 0) or 0)
    if hwm <= 0 or total_equity <= 0:
        return {"breaker_tripped": False, "drawdown": 0.0, "reason": "no high-water reference"}
    dd = max(0.0, (hwm - total_equity) / hwm)
    return {"breaker_tripped": dd >= EXEC_DRAWDOWN_BREAKER - _EPS,
            "drawdown": round(dd, 4), "limit": EXEC_DRAWDOWN_BREAKER}


def record_ledger_entry(entry: dict, ledger_path=None) -> dict:
    """Append-only write to becerra_ops_log.jsonl. Never rewrites history."""
    path = Path(ledger_path) if ledger_path else _OPS_LOG
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = dict(entry)
        line.setdefault("ts", datetime.now(PACIFIC).isoformat())
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, separators=(",", ":")) + "\n")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _record_fill_double_entry(order: dict, fill: dict, approved_by: str, ledger_path=None) -> None:
    """Two ledger legs per fill. Buy: cash debit + shares credit. Sell: reverse."""
    qty = float(fill.get("shares") or fill.get("quantity") or 0)
    px = float(fill.get("price") or 0)
    base = {
        "kind": "compounder_fill", "ticker": str(order.get("ticker", "")).upper().strip(),
        "side": str(order.get("side", "")).lower().strip(), "approved_by": approved_by,
        "mos": order.get("mos"), "conviction": order.get("conviction"),
        "full_kelly": order.get("full_kelly"), "kelly_fraction": EXEC_KELLY_FRACTION,
        "broker_order_id": fill.get("id") or fill.get("order_id"),
        "price": px, "shares": qty, "fees": fill.get("fees", 0),
    }
    if base["side"] == "buy":
        record_ledger_entry({**base, "leg": "cash", "amount": -round(qty * px, 2)}, ledger_path)
        record_ledger_entry({**base, "leg": "shares", "amount": round(qty, 6)}, ledger_path)
    else:
        record_ledger_entry({**base, "leg": "shares", "amount": -round(qty, 6)}, ledger_path)
        record_ledger_entry({**base, "leg": "cash", "amount": round(qty * px, 2)}, ledger_path)


def reconcile_ledger(broker_positions: dict, baseline: dict | None = None, ledger_path=None) -> dict:
    """Sum the ledger's per-ticker share legs on top of an optional baseline
    snapshot and compare to the broker's truth. Any mismatch beyond tolerance
    => not ok => the caller HALTS execution. The broker is truth."""
    path = Path(ledger_path) if ledger_path else _OPS_LOG
    derived: dict[str, float] = {t: float(s or 0) for t, s in (baseline or {}).items()}
    try:
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        e = json.loads(raw)
                    except Exception:
                        continue
                    if e.get("kind") == "compounder_fill" and e.get("leg") == "shares":
                        tk = str(e.get("ticker", "")).upper().strip()
                        derived[tk] = derived.get(tk, 0.0) + float(e.get("amount", 0) or 0)
    except Exception as ex:
        return {"ok": False, "error": f"ledger read failed: {ex}", "mismatches": []}

    broker = {str(t).upper().strip(): float(s or 0) for t, s in (broker_positions or {}).items()}
    tol = 1e-4
    mismatches = []
    for tk in set(derived) | set(broker):
        d = round(derived.get(tk, 0.0), 6)
        b = round(broker.get(tk, 0.0), 6)
        if abs(d - b) > tol:
            mismatches.append({"ticker": tk, "ledger": d, "broker": b})
    return {"ok": len(mismatches) == 0, "mismatches": mismatches}


def approve_batch(proposal: dict, approved_by: str) -> dict:
    """Human Guardian Gate. Mints an approval bound to the EXACT proposal
    fingerprint. Editing the proposal after approval invalidates it."""
    if not approved_by or not str(approved_by).strip():
        return {"ok": False, "error": "approved_by (a human) is required"}
    fp = _batch_fingerprint((proposal or {}).get("orders") or [])
    return {"fingerprint": fp, "approved_by": str(approved_by).strip(),
            "human_approved": True, "ts": datetime.now(PACIFIC).isoformat()}


def _approval_valid(approval, fingerprint: str) -> bool:
    if not isinstance(approval, dict):
        return False
    if approval.get("fingerprint") != fingerprint:
        return False
    if not approval.get("approved_by"):
        return False
    return approval.get("human_approved") is True


def _submit_order_to_broker(order: dict) -> dict:
    """The ONLY function that places a live order. Re-checks the kill-switch
    (defense in depth) and ONLY ever calls equity cash order endpoints --
    never options/margin/short. Returns a normalized fill dict."""
    if not _execution_enabled():
        return {"ok": False, "error": "kill-switch OFF at submit (defense-in-depth)"}
    # REAL-ACCOUNT WALL (2026-06-15): pin every order to the Agentic sandbox
    # account, fail-closed. Without a confirmed sandbox account this layer would
    # let robin_stocks route to its DEFAULT (real personal) account -- the one
    # money path that lacked the wall the trader.py path has (execute_order:713).
    if not _AGENTIC_ACCOUNT:
        return {"ok": False, "error": "no Agentic account pinned -- refusing (real-account wall)"}
    # Hard literal wall (2026-06-15 red-team): a non-empty check let an env
    # override (AGENTIC_ACCOUNT_NUMBER) silently route to ANY account, incl. a
    # real one. The sandbox number is un-overridable here, exactly like
    # trader.execute_order; an env that differs REFUSES rather than redirects.
    if _AGENTIC_ACCOUNT != _SANDBOX_ACCOUNT_LITERAL:
        return {"ok": False, "error": f"account wall: pinned {_AGENTIC_ACCOUNT!r} != sandbox "
                f"{_SANDBOX_ACCOUNT_LITERAL!r} -- REFUSED (env cannot override the wall)"}
    rh = _lazy_import_robin_stocks()
    if rh is None:
        return {"ok": False, "error": "robin_stocks not installed"}
    tk = str(order.get("ticker", "")).upper().strip()
    side = str(order.get("side", "")).lower().strip()
    try:
        if side == "buy":
            notional = round(float(order.get("notional", 0) or 0), 2)
            res = rh.orders.order_buy_fractional_by_price(
                tk, notional, account_number=_AGENTIC_ACCOUNT, timeInForce="gfd")
        elif side == "sell":
            shares = float(order.get("shares", 0) or 0)
            res = rh.orders.order_sell_fractional_by_quantity(
                tk, shares, account_number=_AGENTIC_ACCOUNT, timeInForce="gfd")
        else:
            return {"ok": False, "error": f"illegal side '{side}'"}
        res = res or {}
        return {"ok": True, "id": res.get("id"), "price": res.get("price"),
                "shares": res.get("quantity"), "notional": order.get("notional"), "raw": res}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def execute_batch(proposal: dict, approval: dict | None = None, portfolio: dict | None = None, *,
                  submit_fn: Callable[[dict], dict] | None = None,
                  broker_positions: dict | None = None, baseline: dict | None = None,
                  high_water: float | None = None, ledger_path=None) -> dict:
    """The Guardian Gate. Places NO order unless ALL of: structural validation
    clean, drawdown breaker clear (for buys), ledger reconciled to broker,
    kill-switch ON, and a human approval whose fingerprint matches THIS exact
    proposal. Otherwise it dry-runs or refuses -- and submit_fn is never called.
    submit_fn / portfolio / broker_positions are injectable for testing."""
    orders = (proposal or {}).get("orders") or []
    fingerprint = _batch_fingerprint(orders)
    result = {"fingerprint": fingerprint, "executed": False, "placed": [],
              "reason": None, "dry_run": not _execution_enabled()}

    # 1. Structural validation (reject-not-clamp) -- always.
    if portfolio is None:
        result["reason"] = "no_portfolio_snapshot_fail_safe_refuse"
        return result
    v = validate_proposal(proposal, portfolio)
    result["validation"] = v
    if not v["ok"]:
        result["reason"] = "validation_failed"
        return result

    # 2. Drawdown circuit-breaker -- blocks BUYS only.
    has_buy = any(str(o.get("side", "")).lower() == "buy" for o in orders)
    # HWM precedence: explicit param > portfolio snapshot > persisted state.
    if high_water is None and not (portfolio or {}).get("high_water"):
        high_water = load_compounder_state().get("high_water") or None
    dd = check_drawdown_breaker(portfolio, high_water)
    result["drawdown"] = dd
    if has_buy and dd["breaker_tripped"]:
        result["reason"] = "drawdown_circuit_breaker"
        return result

    # 3. Ledger reconciliation -- broker is truth; mismatch halts.
    if broker_positions is not None:
        eff_baseline = baseline if baseline is not None else load_compounder_state().get("baseline")
        rec = reconcile_ledger(broker_positions, baseline=eff_baseline, ledger_path=ledger_path)
        result["reconciliation"] = rec
        if not rec["ok"]:
            result["reason"] = "ledger_reconciliation_mismatch"
            return result

    # 4. Kill-switch -- default OFF => dry-run, place nothing.
    if not _execution_enabled():
        result["reason"] = "execution_disabled_dry_run"
        result["plan"] = orders
        return result

    # 5. Human approval gate -- must match THIS batch exactly.
    if not _approval_valid(approval, fingerprint):
        result["reason"] = "approval_required_or_mismatch"
        return result

    # 6. Execute -- only now does anything touch the broker.
    submit = submit_fn or _submit_order_to_broker
    approved_by = approval.get("approved_by")
    for o in orders:
        try:
            fill = submit(o)
            if fill and fill.get("ok", True):
                _record_fill_double_entry(o, fill, approved_by, ledger_path)
                result["placed"].append({"ticker": o.get("ticker"), "side": o.get("side"), "fill": fill})
            else:
                result["placed"].append({"ticker": o.get("ticker"),
                                         "error": (fill or {}).get("error", "submit failed")})
        except Exception as e:
            result["placed"].append({"ticker": o.get("ticker"), "error": str(e)})
    record_ledger_entry({"kind": "compounder_batch", "fingerprint": fingerprint,
                         "approved_by": approved_by, "n_orders": len(orders)}, ledger_path)
    result["executed"] = True
    result["reason"] = "executed"
    return result


# ============================================================================
# Persistent durable memory: high-water mark + reconciliation baseline.
# Gives the drawdown breaker (section 14.8 #6) and ledger reconciliation
# (section 14.9) memory across runs. Atomic writes; corrupt/missing => defaults.
# ============================================================================
_STATE_FILE = _DATA_DIR / "compounder_state.json"


def load_compounder_state() -> dict:
    """Durable {high_water, baseline:{ticker:shares}, updated_at}. Missing or
    corrupt file => safe defaults (never raises)."""
    try:
        path = _STATE_FILE
        if path.exists():
            with open(path, "r", encoding="utf-8") as f:
                s = json.load(f)
            if isinstance(s, dict):
                s.setdefault("high_water", 0.0)
                s.setdefault("baseline", {})
                return s
    except Exception as e:
        _log(f"[compounder] state read failed: {e}")
    return {"high_water": 0.0, "baseline": {}, "updated_at": None}


def save_compounder_state(state: dict) -> dict:
    """Atomic write (temp + os.replace) so a crash mid-write cannot corrupt it."""
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        s = dict(state)
        s["updated_at"] = datetime.now(PACIFIC).isoformat()
        tmp = _STATE_FILE.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s, f, separators=(",", ":"))
        os.replace(tmp, _STATE_FILE)
        return {"ok": True, "state": s}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def update_high_water(total_equity: float) -> dict:
    """Ratchet the high-water mark UP only (never lowers it). Call with the
    current book equity on each run; the drawdown breaker measures against this."""
    st = load_compounder_state()
    prev = float(st.get("high_water", 0) or 0)
    new = max(prev, float(total_equity or 0))
    if new > prev:
        st["high_water"] = new
        save_compounder_state(st)
    return {"high_water": new, "raised": new > prev}


def snapshot_baseline(positions: dict) -> dict:
    """Bless the current broker share counts as the reconciliation baseline.
    Call ONLY when ledger and broker are known-aligned (init, or after a manual
    reconcile). Accepts {ticker: shares} or a holdings dict {ticker: {shares}}."""
    base = {}
    for tk, p in (positions or {}).items():
        shares = p.get("shares") if isinstance(p, dict) else p
        base[str(tk).upper().strip()] = round(float(shares or 0), 6)
    st = load_compounder_state()
    st["baseline"] = base
    res = save_compounder_state(st)
    return {"ok": res.get("ok", False), "baseline": base}


# ============================================================================
# Proposal-builder: maps Compounder scores (conviction / Kelly / MoS) to a
# validated BUY proposal that is guaranteed to pass validate_proposal().
# It sizes each name to its fractional-Kelly target, proposes the gap-to-target
# as a buy, ranks by conviction x Kelly, and allocates greedily inside the cash
# reserve floor + turnover cap + 10-name cap. It does NOT propose sells -- those
# are human thesis-break decisions (section 14.6).
# ============================================================================
_CONVICTION_PRIORITY = {"maximum": 4, "high": 3, "medium": 2, "low": 1}


def build_proposal(candidates: list, portfolio: dict, *, min_conviction: str = "medium") -> dict:
    """candidates: [{ticker, full_kelly, conviction, mos | intrinsic_value+price}].
    Returns {orders, rationale, skipped, valid, validation}. Buys only."""
    total_equity = float((portfolio or {}).get("total_equity", 0) or 0)
    cash = float((portfolio or {}).get("cash", 0) or 0)
    positions = (portfolio or {}).get("positions") or {}
    out = {"orders": [], "rationale": [], "skipped": []}
    if total_equity <= 0:
        out["skipped"].append({"reason": "no total_equity -- fail-safe, empty proposal"})
        out["valid"] = True
        return out

    min_pri = _CONVICTION_PRIORITY.get(str(min_conviction).lower(), 2)
    held_eq = {t: float(p.get("equity", 0) or 0) for t, p in positions.items()}

    ranked = []
    for c in (candidates or []):
        tk = str(c.get("ticker", "")).upper().strip()
        if not tk:
            continue
        fk = float(c.get("full_kelly", 0) or 0)
        conv = str(c.get("conviction", "")).lower()
        pri = _CONVICTION_PRIORITY.get(conv, 0)
        mos = c.get("mos")
        if mos is None:
            iv = float(c.get("intrinsic_value", 0) or 0)
            px = float(c.get("price", 0) or 0)
            mos = (iv - px) / iv if iv > 0 else 0.0
        mos = float(mos or 0)
        if pri < min_pri:
            out["skipped"].append({"ticker": tk, "reason": f"conviction '{conv or 'none'}' below {min_conviction}"})
            continue
        if mos < EXEC_MIN_MOS - _EPS:
            out["skipped"].append({"ticker": tk, "reason": f"MoS {mos:.0%} below {EXEC_MIN_MOS:.0%} gate"})
            continue
        if fk <= 0:
            out["skipped"].append({"ticker": tk, "reason": "non-positive Kelly"})
            continue
        target_w = fractional_kelly_weight(fk)
        cur_w = held_eq.get(tk, 0.0) / total_equity
        gap_w = target_w - cur_w
        if gap_w <= _EPS:
            out["skipped"].append({"ticker": tk, "reason": "already at/above fractional-Kelly target"})
            continue
        ranked.append({"ticker": tk, "full_kelly": fk, "conviction": conv, "mos": mos,
                       "priority": pri * fk, "gap_w": gap_w, "cur_w": cur_w,
                       "is_new": held_eq.get(tk, 0.0) <= 0})

    ranked.sort(key=lambda x: x["priority"], reverse=True)

    reserve_floor = EXEC_CASH_RESERVE_FLOOR * total_equity
    spendable = max(0.0, cash - reserve_floor)
    turnover_budget = EXEC_MAX_BATCH_TURNOVER * total_equity
    names_after = {t for t, e in held_eq.items() if e > 0}

    for r in ranked:
        if r["is_new"] and len(names_after) >= EXEC_MAX_POSITIONS:
            out["skipped"].append({"ticker": r["ticker"], "reason": "book already at 10 names"})
            continue
        notional = min(r["gap_w"] * total_equity, spendable, turnover_budget)
        if notional <= 0:
            out["skipped"].append({"ticker": r["ticker"], "reason": "no cash/turnover budget remaining"})
            continue
        result_w = (held_eq.get(r["ticker"], 0.0) + notional) / total_equity
        if r["is_new"] and result_w < EXEC_MIN_NAME_WEIGHT - _EPS:
            out["skipped"].append({"ticker": r["ticker"],
                                   "reason": f"buy would be a sub-{EXEC_MIN_NAME_WEIGHT:.0%} new position"})
            continue
        notional = round(notional, 2)
        out["orders"].append({"ticker": r["ticker"], "side": "buy", "notional": notional,
                              "full_kelly": r["full_kelly"], "mos": r["mos"],
                              "conviction": r["conviction"]})
        out["rationale"].append({"ticker": r["ticker"], "notional": notional,
                                 "target_weight": round(fractional_kelly_weight(r["full_kelly"]), 4),
                                 "current_weight": round(r["cur_w"], 4),
                                 "full_kelly": r["full_kelly"], "mos": round(r["mos"], 4),
                                 "conviction": r["conviction"]})
        spendable -= notional
        turnover_budget -= notional
        names_after.add(r["ticker"])

    # The assembled proposal MUST pass the gate (empty = trivially fine).
    v = validate_proposal(out, portfolio) if out["orders"] else {"ok": True, "violations": []}
    out["valid"] = v["ok"]
    out["validation"] = v
    return out


__all__ = [
    "configure",
    "rh_credentials_present",
    "rh_login",
    "rh_holdings",
    "rh_logout",
    "rh_health_check",
    "manual_roth_set",
    "manual_roth_clear",
    "manual_roth_get",
    "RH_TOOL_IMPLS",
    "RH_TOOL_SCHEMAS",
    # BLUEPRINT section 14.8 -- Compounder Engine secure execution layer
    "validate_proposal",
    "fractional_kelly_weight",
    "check_drawdown_breaker",
    "reconcile_ledger",
    "record_ledger_entry",
    "approve_batch",
    "execute_batch",
    # Proposal-builder + persistent durable state
    "build_proposal",
    "load_compounder_state",
    "save_compounder_state",
    "update_high_water",
    "snapshot_baseline",
]
