"""
iron_mind_health_monitor.py — Phase 2A.20

Reliability triage layer. Iron Mind's primary failure modes during the
2026-05-09 incident:

  1. Gemini 503 storms (all keys rotating, retry rounds burning seconds).
  2. Claude Code subprocess stalling on the interactive OAuth prompt.
  3. The main agent loop falling silent for 5+ min with no Telegram
     ack — Alex sent four messages before he noticed Iron Mind had
     stopped responding.

This module centralizes degraded-state handling so the listener stops
sending fresh work into a sick stack, and instead:

  * acknowledges Alex on Telegram ("queued — Iron Mind is in DEGRADED
    state, will replay when healthy"),
  * queues the request to disk so a crash + restart doesn't lose it
    (FIFO, capped at MAX_QUEUE_DEPTH — oldest dropped on overflow),
  * watches for recovery (router breaker clears, claude smoke test
    passes), then replays the queue in arrival order.

State machine (spec-compliant — Phase 2A.20):

      HEALTHY  ──signal: gemini storm     ─►  DEGRADED
      HEALTHY  ──signal: claude auth fail ─►  DEGRADED
      DEGRADED ──signal: all triggers cleared ─► RECOVERING (drains queue)
      RECOVERING ──drain complete         ─►  HEALTHY

A separate `stall_alert` flag (NOT a state) raises the 5-min Telegram
alarm when the listener heartbeat goes silent with queued work pending.
Stall-alert reset is automatic once the heartbeat resumes.

Status snapshot is mirrored to data/system_health.json on every
transition. The disk queue lives at data/pending_user_requests.jsonl.

Module is import-safe (no side effects at import time). configure()
wires the parent's tg_send / log functions. start() spawns the
background watcher daemon thread.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
# Phase 2A.20 — spec paths. Older builds wrote data/health_queue.jsonl
# and data/health_state.json; those files are left in place untouched
# and ignored (no migration to avoid double-replay of stale records).
QUEUE_FILE = DATA_DIR / "pending_user_requests.jsonl"
STATE_FILE = DATA_DIR / "system_health.json"
EVENT_LOG = DATA_DIR / "health_events.jsonl"

# Tunables — keep in sync with the design above.
STALL_THRESHOLD_SEC = 5 * 60       # 5 minutes of silence → fire stall TG alert
DEGRADED_GRACE_SEC = 30            # don't stall-alert during DEGRADED grace
RECOVERY_PROBE_INTERVAL_SEC = 60   # how often the watcher checks for healing
WATCHER_TICK_SEC = 60              # background loop cadence (spec: 60s)
TG_ALERT_COOLDOWN_SEC = 10 * 60    # don't spam the same alert
MAX_QUEUE_DEPTH = 20               # spec: cap 20, FIFO drop-oldest on overflow
RECOVERING_LINGER_SEC = 30         # RECOVERING → HEALTHY after drain + linger

# State constants (strings — they're written to disk + Telegram)
HEALTHY = "HEALTHY"
DEGRADED = "DEGRADED"
RECOVERING = "RECOVERING"

_LOG: Callable = print
_TG_SEND: Callable | None = None
_REPLAY_HANDLER: Callable | None = None  # called with each queued item on drain


def configure(*, log_fn: Callable | None = None,
              tg_send_fn: Callable | None = None,
              replay_handler: Callable | None = None) -> None:
    """Wire in iron_mind_v6's log + tg_send + handle() so the monitor can
    acknowledge Alex and replay queued items on recovery.

    `replay_handler(item: dict)` — called once per queued item when the
    state transitions DEGRADED → HEALTHY. The handler must be reentrant
    against the listener thread (i.e. don't call back into the listener
    via a blocking primitive)."""
    global _LOG, _TG_SEND, _REPLAY_HANDLER
    if log_fn is not None:
        _LOG = log_fn
    if tg_send_fn is not None:
        _TG_SEND = tg_send_fn
    if replay_handler is not None:
        _REPLAY_HANDLER = replay_handler


@dataclass
class _State:
    state: str = HEALTHY
    reason: str = "boot"
    since_ts: float = field(default_factory=time.time)
    last_heartbeat_ts: float = field(default_factory=time.time)
    last_tg_alert_ts: float = 0.0
    last_recovery_probe_ts: float = 0.0
    # While DEGRADED, modules report what tripped the state so we can
    # decide on recovery without rechecking everything.
    triggers: dict = field(default_factory=dict)
    # Phase 2A.20 — separate stall ALERT flag (not a state). True when the
    # listener heartbeat has gone silent past STALL_THRESHOLD_SEC with
    # queued work pending; cleared automatically on the next heartbeat.
    stall_alert: bool = False
    # When did RECOVERING start — used to linger briefly before HEALTHY.
    recovering_since_ts: float = 0.0


_STATE = _State()
_STATE_LOCK = threading.Lock()
_QUEUE_LOCK = threading.Lock()
# Phase 2A.20 — last-known status of each subsystem we probe. Mirrored
# into system_health.json so a poller can read overall health without
# importing this module.
_LAST_CHECKS: dict = {
    "claude_code": {"ok": None, "ts": 0.0, "reason": "not yet checked"},
    "gemini": {"ok": None, "ts": 0.0, "reason": "not yet checked"},
    "agent_loop": {"ok": None, "ts": 0.0, "reason": "not yet checked"},
    "critic": {"ok": None, "ts": 0.0, "reason": "not yet checked"},
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _log_event(**fields) -> None:
    """Append a JSONL event for offline diagnostics. Best-effort."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        rec = {"ts": _now_iso(), **fields}
        with EVENT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _persist_state() -> None:
    """Mirror the in-memory state to disk so a restart can pick up where
    we left off (queue is the source of truth either way). Writes to
    data/system_health.json — readers can poll this file for a cheap
    health-check that doesn't require importing this module."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _STATE_LOCK:
            snap = {
                "state": _STATE.state,
                "reason": _STATE.reason,
                "since_ts": _STATE.since_ts,
                "since_iso": datetime.fromtimestamp(
                    _STATE.since_ts, tz=timezone.utc
                ).isoformat(timespec="seconds"),
                "last_heartbeat_ts": _STATE.last_heartbeat_ts,
                "last_heartbeat_age_sec": round(
                    time.time() - _STATE.last_heartbeat_ts, 1
                ),
                "stall_alert": _STATE.stall_alert,
                "triggers": dict(_STATE.triggers),
                "checks": dict(_LAST_CHECKS),
                "queue_depth": _queue_depth_unlocked(),
                "queue_cap": MAX_QUEUE_DEPTH,
                "watcher_tick_sec": WATCHER_TICK_SEC,
            }
        STATE_FILE.write_text(
            json.dumps(snap, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as e:
        try:
            _LOG(f"[HEALTH] state persist failed (non-fatal): {e}")
        except Exception:
            pass


def get_state() -> dict:
    """Return a snapshot of the current state. Cheap; safe to call from
    any thread."""
    with _STATE_LOCK:
        return {
            "state": _STATE.state,
            "reason": _STATE.reason,
            "since_ts": _STATE.since_ts,
            "age_sec": round(time.time() - _STATE.since_ts, 1),
            "last_heartbeat_age_sec": round(
                time.time() - _STATE.last_heartbeat_ts, 1
            ),
            "queue_depth": _queue_depth_unlocked(),
            "queue_cap": MAX_QUEUE_DEPTH,
            "stall_alert": _STATE.stall_alert,
            "triggers": dict(_STATE.triggers),
            "checks": dict(_LAST_CHECKS),
        }


def is_degraded() -> bool:
    """True if state is DEGRADED — listener should queue instead of
    dispatching directly. RECOVERING is treated as 'still queue' so the
    drain finishes before new work piles on."""
    with _STATE_LOCK:
        return _STATE.state in (DEGRADED, RECOVERING)


def heartbeat(source: str = "agent_chat") -> None:
    """Called from the main agent loop to record liveness. Clears the
    stall_alert flag automatically. State stays the same — heartbeat does
    not by itself transition out of DEGRADED."""
    now = time.time()
    cleared_alert = False
    with _STATE_LOCK:
        _STATE.last_heartbeat_ts = now
        if _STATE.stall_alert:
            _STATE.stall_alert = False
            cleared_alert = True
    if cleared_alert:
        _log_event(event="stall_cleared", source=source)
        _persist_state()


# ════════════════════════════════════════════════════════════════
# Signals — modules call these to push state transitions
# ════════════════════════════════════════════════════════════════

def report_claude_auth(*, ok: bool, reason: str = "") -> None:
    """Hook called by iron_mind_claude after the boot smoke test (and
    optionally after any post-failure auth probe). ok=False → DEGRADED."""
    if ok:
        _mark_healthy_if_only_trigger(trigger="claude_auth")
    else:
        _mark_degraded(trigger="claude_auth",
                       reason=reason or "claude headless auth failed")


def _mark_degraded(*, trigger: str, reason: str) -> None:
    """Idempotent: marking degraded twice from the same trigger doesn't
    move since_ts so the stall timer stays accurate. RECOVERING is
    interrupted back to DEGRADED if a fresh failure lands mid-drain."""
    now = time.time()
    fresh_transition = False
    already_set_for_trigger = False
    with _STATE_LOCK:
        if trigger in _STATE.triggers:
            already_set_for_trigger = True
        _STATE.triggers[trigger] = {"reason": reason, "ts": now}
        if _STATE.state in (HEALTHY, RECOVERING):
            _STATE.state = DEGRADED
            _STATE.reason = f"{trigger}: {reason}"
            _STATE.since_ts = now
            _STATE.recovering_since_ts = 0.0
            fresh_transition = True
    if already_set_for_trigger:
        return  # nothing to log/notify — same trigger fires repeatedly
    _log_event(event="state_transition", to=DEGRADED,
               trigger=trigger, reason=reason)
    _persist_state()
    if fresh_transition:
        _tg_safe(f"[health] DEGRADED ({trigger}): {reason[:200]}. "
                 f"New requests will be queued and replayed on recovery.")


def _mark_healthy_if_only_trigger(*, trigger: str) -> None:
    """Clear the named trigger; if no other trigger is still active,
    transition DEGRADED → RECOVERING and drain the queue. The watcher
    promotes RECOVERING → HEALTHY after RECOVERING_LINGER_SEC, giving
    upstream services a brief settle window."""
    transition_to_recovering = False
    with _STATE_LOCK:
        if trigger in _STATE.triggers:
            del _STATE.triggers[trigger]
        if _STATE.state == DEGRADED and not _STATE.triggers:
            _STATE.state = RECOVERING
            _STATE.reason = f"{trigger} cleared — replaying queue"
            _STATE.since_ts = time.time()
            _STATE.recovering_since_ts = time.time()
            transition_to_recovering = True
    if transition_to_recovering:
        _log_event(event="state_transition", to=RECOVERING,
                   trigger_cleared=trigger)
        _persist_state()
        _tg_safe(f"[health] DEGRADED -> RECOVERING ({trigger} cleared). "
                 f"Replaying queued requests.")
        _drain_queue()


# ════════════════════════════════════════════════════════════════
# Queue — append-only JSONL on disk, in-memory cache for cheap reads
# ════════════════════════════════════════════════════════════════

def enqueue(item: dict) -> str:
    """Append an opaque dict to the disk queue. FIFO, capped at
    MAX_QUEUE_DEPTH (20 per spec) — when full, the OLDEST un-replayed
    record is dropped to make room. Returns the assigned queue id.
    The dict should carry whatever the replay handler needs to re-fire
    the user's intent — typically {kind: 'tg_update', update: ...}."""
    qid = uuid.uuid4().hex[:12]
    rec = {
        "qid": qid,
        "enqueued_ts": time.time(),
        "enqueued_iso": _now_iso(),
        "item": item,
        "replayed": False,
    }
    dropped: list[str] = []
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        with _QUEUE_LOCK:
            # Read existing un-replayed records, append the new one, and
            # apply the FIFO cap by trimming oldest. Rewriting the whole
            # file on every enqueue is fine — capacity is bounded.
            rows: list[dict] = []
            if QUEUE_FILE.exists():
                try:
                    with QUEUE_FILE.open("r", encoding="utf-8") as f:
                        for line in f:
                            if not line.strip():
                                continue
                            try:
                                rows.append(json.loads(line))
                            except Exception:
                                continue
                except Exception:
                    rows = []
            rows.append(rec)
            # Cap only the un-replayed window. Replayed records are
            # kept inline for audit but don't count toward the cap.
            unreplayed = [r for r in rows if not r.get("replayed")]
            if len(unreplayed) > MAX_QUEUE_DEPTH:
                excess = len(unreplayed) - MAX_QUEUE_DEPTH
                # Drop oldest un-replayed (FIFO)
                trimmed: list[dict] = []
                drop_count = excess
                for r in rows:
                    if drop_count > 0 and not r.get("replayed"):
                        dropped.append(r.get("qid", "?"))
                        drop_count -= 1
                        continue
                    trimmed.append(r)
                rows = trimmed
            tmp = QUEUE_FILE.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            os.replace(tmp, QUEUE_FILE)
    except Exception as e:
        _LOG(f"[HEALTH] enqueue write failed: {e}")
        return ""
    if dropped:
        _log_event(event="queue_overflow_drop", dropped=dropped,
                   cap=MAX_QUEUE_DEPTH)
        _LOG(f"[HEALTH] queue at cap ({MAX_QUEUE_DEPTH}); "
             f"dropped {len(dropped)} oldest: {dropped}")
    _log_event(event="enqueue", qid=qid,
               kind=item.get("kind"), depth=_queue_depth())
    return qid


def _queue_depth_unlocked() -> int:
    """Caller MUST hold _STATE_LOCK or accept a stale read. We don't hold
    the queue lock here because get_state() reads it on every monitor tick
    and we'd rather report stale-by-one than serialize the watcher."""
    if not QUEUE_FILE.exists():
        return 0
    try:
        with QUEUE_FILE.open("r", encoding="utf-8") as f:
            return sum(1 for line in f
                       if line.strip()
                       and '"replayed": false' in line.lower())
    except Exception:
        return 0


def _queue_depth() -> int:
    with _QUEUE_LOCK:
        return _queue_depth_unlocked()


def _drain_queue() -> int:
    """Replay every un-replayed item via _REPLAY_HANDLER, then rewrite the
    file with the replayed flag set. Returns the number of items replayed.
    No-op if the handler isn't configured."""
    if _REPLAY_HANDLER is None:
        _LOG("[HEALTH] queue drain requested but no replay_handler — "
             "leaving items pending")
        return 0
    if not QUEUE_FILE.exists():
        return 0
    replayed = 0
    survivors: list[dict] = []
    with _QUEUE_LOCK:
        try:
            with QUEUE_FILE.open("r", encoding="utf-8") as f:
                rows = [json.loads(line) for line in f if line.strip()]
        except Exception as e:
            _LOG(f"[HEALTH] queue read failed during drain: {e}")
            return 0
        for rec in rows:
            if rec.get("replayed"):
                survivors.append(rec)
                continue
            try:
                _REPLAY_HANDLER(rec.get("item") or {})
                rec["replayed"] = True
                rec["replayed_ts"] = time.time()
                replayed += 1
            except Exception as e:
                _LOG(f"[HEALTH] replay_handler raised on qid="
                     f"{rec.get('qid')}: {e} — leaving in queue")
            survivors.append(rec)
        try:
            tmp = QUEUE_FILE.with_suffix(".jsonl.tmp")
            with tmp.open("w", encoding="utf-8") as f:
                for rec in survivors:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            os.replace(tmp, QUEUE_FILE)
        except Exception as e:
            _LOG(f"[HEALTH] queue rewrite failed (replays may rerun): {e}")
    if replayed:
        _log_event(event="queue_drained", replayed=replayed)
        _tg_safe(f"[health] replayed {replayed} queued request(s).")
    return replayed


# ════════════════════════════════════════════════════════════════
# Watcher loop — detect stalls + probe for recovery
# ════════════════════════════════════════════════════════════════

def _tg_safe(text: str) -> None:
    """Send to Telegram if wired; never raise. Honors the alert cooldown
    so a sticky DEGRADED doesn't spam Alex every tick."""
    if _TG_SEND is None:
        try: _LOG(f"[HEALTH/no-tg] {text}")
        except Exception: pass
        return
    now = time.time()
    with _STATE_LOCK:
        if now - _STATE.last_tg_alert_ts < TG_ALERT_COOLDOWN_SEC:
            return
        _STATE.last_tg_alert_ts = now
    try:
        _TG_SEND(text, tag="health")
    except TypeError:
        # tg_send signature may not accept tag in some test stubs
        try: _TG_SEND(text)
        except Exception: pass
    except Exception:
        pass


def _run_health_checks() -> dict:
    """Spec: probe CC, Gemini, agent loop, and critic every tick. Updates
    _LAST_CHECKS in place and returns a summary dict. Best-effort — any
    exception in a probe just yields ok=None with a reason. We never let
    a sick probe crash the watcher thread."""
    now = time.time()
    results: dict = {}

    # Claude Code — cached smoke result if recent (≤5min), else re-probe.
    cc = _LAST_CHECKS.get("claude_code") or {}
    if now - cc.get("ts", 0.0) > 5 * 60:
        try:
            import iron_mind_claude as _CC
            smoke = _CC.headless_auth_smoke_test(timeout_sec=20)
            cc = {
                "ok": bool(smoke.get("ok")),
                "ts": now,
                "reason": smoke.get("reason", "")[:200],
                "has_api_key": smoke.get("has_api_key"),
                "duration_sec": smoke.get("duration_sec"),
            }
        except Exception as e:
            cc = {"ok": None, "ts": now, "reason": f"probe error: {e}"[:200]}
    results["claude_code"] = cc

    # Gemini backend — REMOVED 2026-06-25 (Gemini fully ripped; all tiers route to
    # Opus). No longer probed: a no-longer-used backend must not be able to flip the
    # system to DEGRADED. Static "presumed nominal" so existing consumers don't KeyError.
    results["gemini"] = {"ok": None, "ts": now, "reason": "gemini removed (all-Opus)"}

    # Agent loop — heartbeat age. We treat >5min silent as not-ok.
    with _STATE_LOCK:
        hb_age = now - _STATE.last_heartbeat_ts
    results["agent_loop"] = {
        "ok": hb_age < STALL_THRESHOLD_SEC,
        "ts": now,
        "reason": f"last heartbeat {round(hb_age,1)}s ago",
        "heartbeat_age_sec": round(hb_age, 1),
    }

    # Critic — best-effort. iron_mind_v6 owns the critic, but it exposes
    # no direct probe; we infer via a recent-success counter if present.
    try:
        import iron_mind_v6 as _V6
        # If a CRITIC_LAST_OK_TS sentinel exists, use it; otherwise
        # presume nominal (None) so we don't false-alarm.
        last_ok_ts = getattr(_V6, "CRITIC_LAST_OK_TS", None)
        if last_ok_ts is not None:
            age = now - float(last_ok_ts)
            results["critic"] = {
                "ok": age < 30 * 60,  # 30min — critic only runs on dispatches
                "ts": now,
                "reason": f"last approval {round(age,1)}s ago",
                "last_ok_age_sec": round(age, 1),
            }
        else:
            results["critic"] = {
                "ok": None, "ts": now,
                "reason": "no critic heartbeat exported (presumed nominal)",
            }
    except Exception as e:
        results["critic"] = {"ok": None, "ts": now,
                             "reason": f"probe error: {e}"[:200]}

    _LAST_CHECKS.update(results)
    return results


def _probe_recovery() -> None:
    """Active recovery probe. Asks the router breaker if it's still
    flipped and re-runs the claude smoke test if claude_auth is the
    standing trigger. Auto-clears triggers when conditions return to
    nominal."""
    now = time.time()
    with _STATE_LOCK:
        if now - _STATE.last_recovery_probe_ts < RECOVERY_PROBE_INTERVAL_SEC:
            return
        _STATE.last_recovery_probe_ts = now
        active = dict(_STATE.triggers)
    if "claude_auth" in active:
        try:
            import iron_mind_claude as _CC
            smoke = _CC.headless_auth_smoke_test(timeout_sec=20)
            if smoke.get("ok"):
                _mark_healthy_if_only_trigger(trigger="claude_auth")
        except Exception:
            pass


def _watch_tick() -> None:
    """One iteration of the watcher loop. Fires the stall alert when
    listener silence > STALL_THRESHOLD with queued work pending; promotes
    RECOVERING → HEALTHY after the linger window; runs subsystem health
    probes; persists state."""
    now = time.time()
    fire_stall_alert = False
    promote_to_healthy = False
    age = 0.0
    depth = 0
    with _STATE_LOCK:
        depth = _queue_depth_unlocked()
        age = now - _STATE.last_heartbeat_ts
        # Stall alert (NOT a state) — set once when we cross the threshold
        # with queued work; cleared automatically by heartbeat().
        if (depth > 0
                and age > STALL_THRESHOLD_SEC
                and not _STATE.stall_alert
                and now - _STATE.since_ts > DEGRADED_GRACE_SEC):
            _STATE.stall_alert = True
            fire_stall_alert = True
        # RECOVERING → HEALTHY after the linger window AND queue drained.
        if (_STATE.state == RECOVERING
                and _STATE.recovering_since_ts > 0
                and now - _STATE.recovering_since_ts > RECOVERING_LINGER_SEC
                and depth == 0):
            _STATE.state = HEALTHY
            _STATE.reason = "drain complete"
            _STATE.since_ts = now
            _STATE.recovering_since_ts = 0.0
            promote_to_healthy = True

    if fire_stall_alert:
        _log_event(event="stall_alert_fired", age_sec=int(age), depth=depth)
        _tg_safe(
            f"[health] STALL: no listener activity in {int(age)}s with "
            f"{depth} queued. Investigating recovery automatically."
        )

    if promote_to_healthy:
        _log_event(event="state_transition", to=HEALTHY,
                   reason="drain complete")
        _tg_safe("[health] RECOVERING -> HEALTHY (queue drained).")

    # Subsystem probes + state snapshot. Always run so system_health.json
    # stays fresh and Alex can `cat` it for a status.
    try:
        _run_health_checks()
    except Exception as e:
        try: _LOG(f"[HEALTH] check pass raised: {e}")
        except Exception: pass

    _persist_state()
    _probe_recovery()


_WATCHER_STOP = threading.Event()
_WATCHER_THREAD: threading.Thread | None = None


def start() -> None:
    """Start the background watcher. Idempotent — re-calls are no-ops once
    the thread is alive."""
    global _WATCHER_THREAD
    if _WATCHER_THREAD is not None and _WATCHER_THREAD.is_alive():
        return
    _WATCHER_STOP.clear()

    def _loop():
        while not _WATCHER_STOP.is_set():
            try:
                _watch_tick()
            except Exception as e:
                try: _LOG(f"[HEALTH] watcher tick error: {e}")
                except Exception: pass
            _WATCHER_STOP.wait(WATCHER_TICK_SEC)

    _WATCHER_THREAD = threading.Thread(
        target=_loop, name="health-monitor", daemon=True
    )
    _WATCHER_THREAD.start()
    _LOG("[HEALTH] watcher started "
         f"(stall_threshold={STALL_THRESHOLD_SEC}s, "
         f"tick={WATCHER_TICK_SEC}s)")


def stop() -> None:
    """Stop the watcher thread. Used by tests; production never calls."""
    _WATCHER_STOP.set()
