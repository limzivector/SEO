"""
iron_mind_watchdog.py -- system self-healer.

Keeps the whole Iron Mind stack alive with nobody at the PC:
  1. restarts any pm2 app that is not 'online' (a crash pm2 didn't recover)
  2. restarts a process that is 'online' but HUNG (its liveness heartbeat is stale)
  3. detects AI-credit / API exhaustion -- the one failure it CANNOT self-heal,
     where every claude subprocess returns empty -- and alerts Alex to refill
  4. alerts Alex (Telegram) on any action; stays silent when all is well

Runs as its own pm2 app (autorestart covers the watchdog itself). Per-app
cooldowns prevent restart storms. Zero LLM, tiny + isolated on purpose.
"""
from __future__ import annotations
import os
import sys
import json
import time
import socket
import subprocess
import urllib.request
import urllib.parse

# Windows: hide the console window every pm2 shell-out would otherwise flash.
# The watchdog polls pm2 on a loop, so without this it pops a window every cycle
# (the "ghost PowerShell pop-ups"). No-op on non-Windows.
_WD_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# Force UTF-8 stdout/stderr (Windows cp1252 default -> '�' + UnicodeEncodeError on
# non-ASCII subprocess/brain output). errors=replace = never crash on a stray byte.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")


def _load_env(path):
    if not os.path.exists(path):
        return
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


_load_env(os.path.join(BASE, ".env"))

# Alert channel. Prefer explicit TG_OPERATIONS_TOKEN/TG_ALLOWED_USER_IDS if set,
# but fall back to the var names that actually live in this .env
# (IRON_MIND_TELEGRAM_TOKEN + IRON_MIND_TELEGRAM_CHAT_ID — the wealth bot DMing
# Alex, a known-working pair). Without this fallback the watchdog ran mute
# ("(no alert channel)") so re-auth/credit/crash-loop alerts went nowhere.
ALERT_TOKEN = (os.environ.get("TG_OPERATIONS_TOKEN", "").strip()
               or os.environ.get("IRON_MIND_TELEGRAM_TOKEN", "").strip()
               or os.environ.get("BECERRA_BOT_TOKEN", "").strip())
ALERT_CHAT = (next((x for x in os.environ.get("TG_ALLOWED_USER_IDS", "").replace(",", " ").split()
                    if x.strip().isdigit()), None)
              or os.environ.get("IRON_MIND_TELEGRAM_CHAT_ID", "").strip() or None)

CHECK_EVERY_S = 120
RESTART_COOLDOWN_S = 900        # never restart the same app more than once / 15 min
CREDIT_ALERT_COOLDOWN_S = 3600  # at most one credits alert / hour
# Crash-loop detection (2026-06-15): an app that boots then dies every ~30s shows
# 'online' between crashes, so the not-online and hung-heartbeat checks BOTH miss
# it -- an mcp orphan/port war crash-looped ~100x over 48 min completely silently.
# Watch the pm2 restart-count delta over a window and ALERT (a restart can't fix a
# crash loop; it needs a stop/sweep/start or a code fix).
CRASH_LOOP_WINDOW_S = 360
CRASH_LOOP_THRESHOLD = 5        # >= this many restarts within the window = looping
CRASH_LOOP_ALERT_COOLDOWN_S = 1800

# Apps the watchdog keeps alive. Not itself (pm2 autorestart covers the watchdog),
# and not iron-mind-trader-watchdog (it's a tiny independent alerter).
WATCHED = ["iron-mind-telegram", "iron-mind-mcp", "iron-mind-trader", "iron-mind-blackboard"]

# Hang detection: process shows 'online' but its heartbeat went stale -> wedged.
# (file, key, max_age_seconds)
HEARTBEATS = {
    "iron-mind-telegram": ("tg_heartbeat.json", "ts", 360),  # polls ~50s; 6 min = hung
}

# The household book stays LIVE only while the in-telegram OAuth refresh daemon
# thread runs (every ~90 min). It can die while telegram stays 'online' + polling
# (so the tg_heartbeat check misses it) -> the broker cache silently goes stale.
# Past 3h (2x cadence + deferral margin) the loop is dead -> restart telegram.
OAUTH_REFRESH_MAX_AGE_S = 3 * 60 * 60

_last_restart = {}
_last_credit_alert = [0.0]
_last_oauth_alert = [0.0]
_restart_baseline = {}     # app -> (pm2_restart_count, window_start_ts)
_last_crashloop_alert = {} # app -> ts


def _alert(text):
    if not ALERT_TOKEN or not ALERT_CHAT:
        print("[WATCHDOG] (no alert channel) " + text, flush=True)
        return
    try:
        data = urllib.parse.urlencode({"chat_id": ALERT_CHAT, "text": text[:3500]}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{ALERT_TOKEN}/sendMessage",
                               data=data, timeout=30)
    except Exception as e:
        print(f"[WATCHDOG] alert failed: {e}", flush=True)


def _pm2(*args):
    try:
        # encoding/errors pinned: pm2's output carries non-ASCII (box-drawing,
        # process names) and the cp1252 default crashed the reader thread with
        # UnicodeDecodeError (byte 0x90), killing watchdog reads mid-flight.
        # Windowless pm2 (no shell=True -> no cmd.exe flash; SW_HIDE startupinfo).
        # This 120s loop was the recurring "PowerShell popup" — shell=True spawned a
        # cmd/pm2.cmd console every cycle that CREATE_NO_WINDOW alone didn't suppress.
        import iron_mind_subprocess_safe as _S
        r = _S.pm2(list(args), timeout=60)
        return r.stdout or ""
    except Exception as e:
        print(f"[WATCHDOG] pm2 {args} err: {e}", flush=True)
        return ""


def _pm2_status():
    out = _pm2("jlist")
    try:
        d = json.loads(out)
        return {p["name"]: p["pm2_env"]["status"] for p in d}
    except Exception:
        return {}


def _pm2_restarts():
    """{app: pm2 restart_time (the ↺ count)} -- the crash-loop signal."""
    out = _pm2("jlist")
    try:
        d = json.loads(out)
        return {p["name"]: int(p["pm2_env"].get("restart_time") or 0) for p in d}
    except Exception:
        return {}


def _mcp_serving(host="127.0.0.1", port=8765, timeout=3.0):
    """Is the MCP actually serving on its port right now? A pm2 ↺-count climb on
    iron-mind-mcp is EXPECTED harmless churn (pm2 fork-mode on Windows respawns a
    tracked twin that fast-defers to the live singleton -- 2026-07-05) as long as
    the port is served. Only a climb WITH a dead port is a real crash loop."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def _check_crash_loops(restarts):
    """ALERT (don't restart) when an app's pm2 restart count climbs past the
    threshold within the window -- it boots then dies, so it reads 'online'
    between crashes and the other checks miss it. A restart won't fix a crash
    loop (orphan/port war, boot error) -- it needs a stop/sweep/start or a code
    fix, so we surface it instead of thrashing pm2."""
    now = time.time()
    looping = []
    for app in WATCHED:
        cur = restarts.get(app)
        if cur is None:
            continue
        base = _restart_baseline.get(app)
        if base is None or (now - base[1]) > CRASH_LOOP_WINDOW_S:
            _restart_baseline[app] = (cur, now)
            continue
        # iron-mind-mcp: a ↺ climb while the port is SERVING is the benign
        # deferring-twin churn, not a crash -> reset window, don't cry wolf.
        if app == "iron-mind-mcp" and _mcp_serving():
            _restart_baseline[app] = (cur, now)
            continue
        if cur - base[0] >= CRASH_LOOP_THRESHOLD:
            if now - _last_crashloop_alert.get(app, 0) > CRASH_LOOP_ALERT_COOLDOWN_S:
                _last_crashloop_alert[app] = now
                looping.append((app, cur - base[0], int((now - base[1]) / 60), cur))
            _restart_baseline[app] = (cur, now)   # reset the window after acting
    for app, delta, mins, total in looping:
        _alert(f"WATCHDOG: {app} is CRASH-LOOPING -- {delta} restarts in ~{mins} min "
               f"(pm2 ↺ now {total}). It boots then dies, so it reads 'online' between "
               "crashes and slips the other checks. A plain restart won't fix it -- "
               "stop/sweep/start (orphan/port war) or a boot-time code error.")
    return [a for a, *_ in looping]


def _restart(app, reason):
    now = time.time()
    if now - _last_restart.get(app, 0) < RESTART_COOLDOWN_S:
        return False  # cooldown -- avoid a restart storm
    _last_restart[app] = now
    _pm2("restart", app)
    _alert(f"WATCHDOG: restarted {app}. Reason: {reason}.")
    print(f"[WATCHDOG] restarted {app}: {reason}", flush=True)
    return True


def _hb_age(fname, key):
    try:
        d = json.load(open(os.path.join(DATA, fname)))
        return time.time() - float(d.get(key) or 0)
    except Exception:
        return None


def _credits_failing():
    log = os.path.join(os.path.expanduser("~"), ".pm2", "logs", "iron-mind-telegram-error.log")
    try:
        with open(log, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 8000))
            tail = f.read().decode("utf-8", "ignore")
        return tail.count("empty or failed subprocess") >= 2 or "credit balance is too low" in tail.lower()
    except Exception:
        return False


def main():
    print("[WATCHDOG] system self-healer started.", flush=True)
    while True:
        try:
            status = _pm2_status()
            # 1. process liveness -- restart only on TERMINAL dead states. NOT on
            # transient PM2 states ('waiting restart', 'launching', 'stopping')
            # that occur DURING a normal restart/backoff: restarting then force-
            # spawns a duplicate that collides with the still-coming-up instance
            # and feeds the mcp reaper war (2026-07-05). PM2 recovers transient
            # states on its own; we only step in when it has truly given up.
            for app in WATCHED:
                st = status.get(app)
                if st in ("stopped", "errored"):
                    _restart(app, f"pm2 status was '{st}'")
            # 2. hang detection -- online but heartbeat stale
            for app, (fname, key, thresh) in HEARTBEATS.items():
                if status.get(app) == "online":
                    age = _hb_age(fname, key)
                    if age is not None and age > thresh:
                        _restart(app, f"heartbeat {age:.0f}s stale (hung)")
            # 2c. OAuth refresh-loop liveness -- keeps the household book LIVE. The
            # daemon thread can die while telegram stays online + polling (the
            # tg_heartbeat check misses it). Heartbeat far past cadence = dead loop ->
            # restart telegram to respawn it. Alive-but-failing (ok=False) = expired
            # OAuth a restart can't fix -> alert to re-auth (rate-limited).
            if status.get("iron-mind-telegram") == "online":
                _oa = _hb_age("oauth_refresh_heartbeat.json", "ts")
                if _oa is not None and _oa > OAUTH_REFRESH_MAX_AGE_S:
                    _restart("iron-mind-telegram",
                             f"OAuth refresh loop dead (heartbeat {_oa/60:.0f}min stale)")
                else:
                    try:
                        _oh = json.load(open(os.path.join(DATA, "oauth_refresh_heartbeat.json")))
                        if _oh.get("ok") is False:
                            now = time.time()
                            if now - _last_oauth_alert[0] > CREDIT_ALERT_COOLDOWN_S:
                                _last_oauth_alert[0] = now
                                _alert("WATCHDOG: Robinhood OAuth refresh is FAILING (loop alive, pull "
                                       "not-ok) -- the household book is going stale and a restart won't "
                                       "fix it. Re-auth the Robinhood OAuth connection.")
                    except Exception:
                        pass
            # 2b. crash-loop detection -- mostly-online app respawning every few
            # seconds (the 48-min silent mcp orphan war). Alert, don't thrash.
            _check_crash_loops(_pm2_restarts())
            # 3. credits/API exhaustion -- cannot self-heal, alert (rate-limited)
            if _credits_failing():
                now = time.time()
                if now - _last_credit_alert[0] > CREDIT_ALERT_COOLDOWN_S:
                    _last_credit_alert[0] = now
                    _alert("WATCHDOG: both agents are erroring with empty AI subprocesses -- your "
                           "Claude/API credits may be EXHAUSTED. This is the one thing I cannot "
                           "self-heal. Refill credits and the agents recover automatically.")
            # own heartbeat
            try:
                json.dump({"ts": time.time()}, open(os.path.join(DATA, "watchdog_system_heartbeat.json"), "w"))
            except Exception:
                pass
        except Exception as e:
            print(f"[WATCHDOG] loop error: {e}", flush=True)
        time.sleep(CHECK_EVERY_S)


if __name__ == "__main__":
    main()
