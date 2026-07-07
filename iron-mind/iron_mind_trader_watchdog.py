"""
External heartbeat watchdog for the Agentic trader.

The trader writes `heartbeat_ts` to its state on every loop iteration. PM2 only
restarts a process that EXITS -- it can't catch a HANG (process alive but stuck on
a wedged subprocess), and it can't tell you the trader silently stopped trading +
guarding your positions. This tiny isolated process watches that heartbeat and
texts Alex if it goes stale during market hours. Zero LLM, just a timestamp read
every 10 minutes -- and isolated, so a trader crash can't take its own alarm down.

Run under PM2:  pm2 start ecosystem.trader.config.js   (this app is included)
"""
from __future__ import annotations
import os
import json
import time
import urllib.request
import urllib.parse
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(BASE_DIR, "data", "agentic_trader_state.json")
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
    PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:
    # Windows without the `tzdata` package raises at ZoneInfo() -- never let the
    # watchdog die at import (that would silently leave the trader unmonitored).
    from datetime import timezone
    EASTERN = PACIFIC = timezone.utc

STALE_MIN = 75       # heartbeat older than this during market hours = likely down
RECENT_MAX_MIN = 360  # ...but only if it was alive in the last 6h (else: intentional stop)
CHECK_EVERY_S = 600   # poll every 10 min
ALERT_COOLDOWN_S = 3600  # at most one alert per hour


def _load_env(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
    except Exception:
        pass


_load_env(os.path.join(BASE_DIR, ".env"))


def _market_open():
    now = datetime.now(EASTERN)
    if now.weekday() >= 5:
        return False
    m = now.hour * 60 + now.minute
    return (9 * 60 + 30) <= m <= (16 * 60)


def _alert(text):
    token = os.environ.get("TG_IRONMIND_TOKEN", "").strip()
    try:
        chat = json.load(open(STATE_PATH, encoding="utf-8")).get("report_chat_id")
    except Exception:
        chat = None
    if not token or not chat:
        print(f"[WATCHDOG] (no telegram target) {text}", flush=True)
        return
    try:
        body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body),
            timeout=15)
        print(f"[WATCHDOG] alerted: {text}", flush=True)
    except Exception as e:
        print(f"[WATCHDOG] alert failed: {e}", flush=True)


SENTINEL_OK_PATH = os.path.join(BASE_DIR, "data", "sentinel_last_ok.txt")
SENTINEL_STALE_H = 50    # ok-stamp older than ~2 days = the daily trigger check is dead


def main():
    print("[WATCHDOG] trader heartbeat watchdog started.", flush=True)
    last_alert = 0.0
    last_sentinel_alert = 0.0
    while True:
        try:
            if _market_open():
                st = json.load(open(STATE_PATH, encoding="utf-8"))
                armed = str(st.get("mode")) == "armed"
                hb = st.get("heartbeat_ts")
                if armed and hb:
                    age_min = (datetime.now(PACIFIC) - datetime.fromisoformat(hb)).total_seconds() / 60
                    # Alert only if it was alive recently then went stale (a real death/hang),
                    # not if it's been off for hours/days (an intentional stop).
                    if STALE_MIN < age_min < RECENT_MAX_MIN and (time.time() - last_alert) > ALERT_COOLDOWN_S:
                        _alert(f"[Agentic] WATCHDOG: trader heartbeat is {age_min:.0f} min stale during "
                               f"market hours -- it may be DOWN or hung. Check `pm2 list` / `pm2 restart "
                               f"iron-mind-trader`. (Positions are unguarded while it's down.)")
                        last_alert = time.time()
                # 2026-06-09 — also watch the DAILY thesis-trigger sentinel from this
                # isolated process: if its last clean run is ~2+ days old, the main
                # book's exit triggers are not being checked and nobody else notices
                # (the in-process alert dies with the process that should have run it).
                try:
                    okt = open(SENTINEL_OK_PATH, encoding="utf-8").read().strip()
                    s_age_h = (datetime.now(PACIFIC) - datetime.fromisoformat(okt)).total_seconds() / 3600
                except Exception:
                    s_age_h = None  # never ran / unreadable: alert once a day below
                if (s_age_h is None or s_age_h > SENTINEL_STALE_H) and \
                        (time.time() - last_sentinel_alert) > 24 * 3600:
                    _age_txt = "has never recorded a clean run" if s_age_h is None \
                        else f"last clean run {s_age_h:.0f}h ago"
                    _alert(f"[Sentinel] WATCHDOG: the daily thesis-trigger sentinel {_age_txt} -- "
                           f"the main book's exit triggers are NOT being checked. Run "
                           f"`python iron_mind_trader.py triggers` and check iron_mind_v6 cron logs.")
                    last_sentinel_alert = time.time()
        except Exception as e:
            print(f"[WATCHDOG] loop error (continuing): {e}", flush=True)
        time.sleep(CHECK_EVERY_S)


if __name__ == "__main__":
    main()
