"""
reauth_msgraph.py — one-shot device-code re-auth for a Microsoft Graph mailbox.

Usage:  python reauth_msgraph.py <label>     # label = vector | bmg

MS Graph refresh tokens expire (~90d) or get revoked; when that happens the agent
loses email/calendar for that mailbox and the only fix is a fresh device-code login
(interactive — the human signs in once). This helper runs that flow INLINE (no daemon
thread that dies when a short process exits): it prints the URL + code, polls until you
authenticate, then writes a fresh token to data/ms_tokens.json in the exact format the
agent + the sentinel read. Reuse it for Vector or BMG whenever a token dies.
"""
from __future__ import annotations
import sys
import time

import iron_mind_msgraph as MG


def main(label: str):
    label = (label or "").strip().lower()
    if label == "vec":
        label = "vector"
    if label not in ("vector", "bmg"):
        print(f"ERROR: label must be 'vector' or 'bmg' (got {label!r})"); return 2

    toks = MG._load_tokens()
    entry = toks.get(label, {})
    client_id = entry.get("client_id") or "a81a1f69-6018-421c-be37-612fbea12fec"
    tenant = entry.get("tenant") or MG.DEFAULT_TENANT

    init = MG._device_code_init(client_id, tenant)
    if "device_code" not in init:
        print(f"DEVICECODE_INIT_FAILED: {init.get('error_description', init)}"); return 1

    print("AUTH_URL=" + init.get("verification_uri", "https://microsoft.com/devicelogin"), flush=True)
    print("USER_CODE=" + init.get("user_code", "?"), flush=True)
    print(f"MAILBOX={label} (sign in with the {label} account)", flush=True)
    print("POLLING (sign in within the window)...", flush=True)

    device_code = init["device_code"]
    interval = int(init.get("interval", 5))
    deadline = time.time() + int(init.get("expires_in", 900))

    while time.time() < deadline:
        time.sleep(interval)
        r = MG._device_code_poll(client_id, device_code, tenant)
        if "access_token" in r:
            toks = MG._load_tokens()
            toks[label] = {
                "client_id": client_id,
                "tenant": tenant,
                "access_token": r["access_token"],
                "refresh_token": r.get("refresh_token", entry.get("refresh_token", "")),
                "expires_at": MG._iso(MG._now_utc() + MG.timedelta(seconds=int(r.get("expires_in", 3600)) - 60)),
                "scope": r.get("scope", MG.SCOPES),
            }
            MG._save_tokens(toks)
            print(f"SUCCESS: {label} re-authed; fresh token written to data/ms_tokens.json", flush=True)
            return 0
        err = r.get("error", "")
        if err in ("authorization_pending", "slow_down"):
            if err == "slow_down":
                interval += 5
            continue
        print(f"AUTH_FAILED: {err} — {r.get('error_description', '')[:160]}", flush=True)
        return 1
    print("EXPIRED: code window elapsed before sign-in. Re-run to get a new code.", flush=True)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "vector"))
