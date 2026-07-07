"""
iron_mind_error_handling.py — Step 7 (2026-05-24)

Traceback suppression layer. Prevents raw Python tracebacks from reaching
Alex's Telegram. Every internal exception is:
  1. Logged in full to data/cowork_errors.jsonl (Cowork reads this)
  2. Summarised in one plain-English line to Telegram

Usage:
  # In v6.py boot block:
  import iron_mind_error_handling as ERR_HANDLING
  ERR_HANDLING.init(tg_send)

  # As decorator on high-risk functions:
  @ERR_HANDLING.suppress_user_traceback("dossier")
  def dossier(ticker): ...

  # In except clauses that still need manual handling:
  tg_send(_err_summary("score", e), tag="operator_question_answer")

  # To read the log:
  /errors [N]  (tail last N entries, default 20, cap 50)
"""
from __future__ import annotations

import functools
import json
import os
import threading
import traceback
from datetime import datetime

try:
    from zoneinfo import ZoneInfo as _ZI
except ImportError:
    from backports.zoneinfo import ZoneInfo as _ZI

_PACIFIC = _ZI("America/Los_Angeles")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
COWORK_ERRORS_PATH = os.path.join(DATA_DIR, "cowork_errors.jsonl")

# ── tg_send reference (injected at boot) ─────────────────────────────────────

_TG_SEND_FN = None


def init(tg_send_fn):
    """Call from v6.py boot block: ERR_HANDLING.init(tg_send)"""
    global _TG_SEND_FN
    _TG_SEND_FN = tg_send_fn


# ── Exception → English map ──────────────────────────────────────────────────

EXCEPTION_TO_ENGLISH = {
    "NameError": (
        "Internal code error — a function was missing a reference. "
        "Logged for diagnosis."
    ),
    "AttributeError": (
        "Internal code error — tried to access a field that doesn't exist. "
        "Logged."
    ),
    "KeyError": (
        "Internal data error — expected field missing from a result. Logged."
    ),
    "TypeError": (
        "Internal type error — passing wrong shape of data. Logged."
    ),
    "ValueError": (
        "Internal validation error — input rejected. Logged."
    ),
    "FileNotFoundError": (
        "Internal file error — required file missing. Logged."
    ),
    "PermissionError": (
        "Internal permission error — couldn't access a file or resource. "
        "Logged."
    ),
    "TimeoutError": (
        "External service timeout. Will retry on next scheduled cycle."
    ),
    "ConnectionError": (
        "External service unreachable. Will retry on next scheduled cycle."
    ),
    "JSONDecodeError": (
        "Internal data error — received malformed JSON from a service. Logged."
    ),
    "HTTPError": (
        "External service returned an error. Will retry on next cycle. Logged."
    ),
    "RequestException": (
        "External service unreachable. Will retry on next scheduled cycle."
    ),
    "OSError": (
        "Internal file system error. Logged."
    ),
    "RuntimeError": (
        "Internal runtime error. Logged for diagnosis."
    ),
    "IndexError": (
        "Internal data error — list index out of range. Logged."
    ),
    "ZeroDivisionError": (
        "Internal math error — division by zero. Logged."
    ),
    "ImportError": (
        "Internal module error — required component failed to load. Logged."
    ),
    "ModuleNotFoundError": (
        "Internal module error — required component not found. Logged."
    ),
}

_FALLBACK_ENGLISH = "Internal error. Logged for diagnosis."


def _summarize_exception_for_user(component: str, exc_type: str, exc_msg: str) -> str:
    """
    Turn an exception into a one-line plain-English Telegram message.

    NEVER includes the original exc_msg — exception messages leak file paths,
    variable names, API keys embedded in URLs, and SQL strings.
    """
    english = EXCEPTION_TO_ENGLISH.get(exc_type)
    if english:
        body = english
    else:
        body = _FALLBACK_ENGLISH
    return (
        f"{component}: {body}\n"
        f"(logged to cowork_errors — Cowork can diagnose tomorrow)"
    )


# ── Safe repr (for logging args without crashing) ────────────────────────────

def _safe_repr(obj) -> str:
    try:
        r = repr(obj)
        return r if len(r) <= 1000 else r[:1000] + "...<truncated>"
    except Exception:
        return "<repr failed>"


# ── Error record writer ───────────────────────────────────────────────────────

def _write_error_record(component: str, fn_qualname: str, exc: Exception,
                         args, kwargs) -> None:
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        ts = datetime.now(_PACIFIC).isoformat(timespec="seconds")
        record = {
            "timestamp": ts,
            "component": component,
            "function": fn_qualname,
            "exception_type": type(exc).__name__,
            "exception_msg": str(exc),
            "traceback": traceback.format_exc(),
            "args_repr": _safe_repr(args)[:500],
            "kwargs_repr": _safe_repr(kwargs)[:500],
        }
        # Add user_visible_summary to record for /errors command display
        record["user_visible_summary"] = _summarize_exception_for_user(
            component, type(exc).__name__, str(exc)
        )
        with open(COWORK_ERRORS_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        pass  # never let the error logger crash the process




# ── Dedup throttle (7.6) ──────────────────────────────────────────────────────

_dedup: dict = {}          # (component, exc_type) -> {"count": int, "window_start": float}
_dedup_lock = threading.Lock()
_DEDUP_WINDOW_SECS = 60
_DEDUP_THRESHOLD = 10

import time as _time


def _check_dedup(component: str, exc_type: str) -> str:
    """
    Returns:
      "send"   — first occurrence in window, caller should send to Telegram
      "silent" — within window but below threshold, log only
      "loop"   — just crossed threshold, send loop-alert then go silent
    """
    key = (component, exc_type)
    now = _time.monotonic()
    with _dedup_lock:
        rec = _dedup.get(key)
        if rec is None or (now - rec["window_start"]) >= _DEDUP_WINDOW_SECS:
            # New window — first occurrence, send to Telegram
            _dedup[key] = {"count": 1, "window_start": now}
            return "send"
        rec["count"] += 1
        count = rec["count"]
    # count >= 2: silent until threshold, then loop-alert, then silent again
    if count == _DEDUP_THRESHOLD:
        return "loop"
    return "silent"


# ── Main decorator (7.2) ──────────────────────────────────────────────────────

def suppress_user_traceback(component_name=None):
    """
    Decorator that wraps a function. On exception:
      - Logs full traceback + context to data/cowork_errors.jsonl
      - Sends Alex a one-line plain English summary via tg_send
      - Returns a structured error result so the caller can react
      - Dedup throttle: suppresses tg_send after 10 identical exceptions
        in 60s, then sends a single loop-alert

    Usage:
        @suppress_user_traceback("dossier")
        def dossier(ticker): ...
    """
    def decorator(fn):
        _cname = component_name or fn.__name__

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                _write_error_record(_cname, fn.__qualname__, exc, args, kwargs)
                summary = _summarize_exception_for_user(
                    _cname, type(exc).__name__, str(exc)
                )
                decision = _check_dedup(_cname, type(exc).__name__)
                if decision == "send" and _TG_SEND_FN is not None:
                    # Step 22B: consolidated single-message UX.
                    # Previously this branch sent TWO messages — the Step 7
                    # English summary, then the Step 18 dispatch surface.
                    # Now we send ONE consolidated message that carries both
                    # the safe English summary AND the YES/NO/DETAILS prompt.
                    # The broker's store_pending_dispatch is still called so
                    # "DISPATCH DIAGNOSTIC" replies have state to act on; we
                    # just don't use the broker's format_error_surface here
                    # because that formatter leaks str(exc) into the message.
                    _broker_ok = False
                    try:
                        import iron_mind_dispatch_broker as _BROKER18e
                        _fix18, _files18, _smoke18 = _BROKER18e.propose_fix(
                            _cname, type(exc).__name__, str(exc)
                        )
                        _BROKER18e.store_pending_dispatch(
                            component=_cname,
                            exception_type=type(exc).__name__,
                            reason=str(exc)[:200],
                            proposed_fix=_fix18,
                            proposed_files=_files18,
                            smoke_test=_smoke18,
                            error_record={
                                "component": _cname,
                                "exception_type": type(exc).__name__,
                                "traceback": traceback.format_exc(),
                            },
                            source="cowork_errors",
                        )
                        _broker_ok = True
                    except Exception:
                        # Broker unavailable -> we degrade to a clean
                        # English-summary-only message (still ONE send).
                        pass

                    _english_body = EXCEPTION_TO_ENGLISH.get(
                        type(exc).__name__, _FALLBACK_ENGLISH
                    )
                    if _broker_ok:
                        _consolidated = (
                            f"[error] {_cname}: {type(exc).__name__}\n"
                            f"{_english_body}\n"
                            f"Cowork can diagnose. Reply DISPATCH DIAGNOSTIC "
                            f"to send Cowork in, NO to skip, DETAILS for the "
                            f"full trace.\n"
                            f"(full trace in cowork_errors.jsonl)"
                        )
                    else:
                        _consolidated = (
                            f"[error] {_cname}: {type(exc).__name__}\n"
                            f"{_english_body}\n"
                            f"(logged to cowork_errors.jsonl - dispatch "
                            f"broker unavailable)"
                        )

                    # Telegram hard limit is 4096 chars; we cap at 4000
                    # defensively so the [truncated] marker fits.
                    if len(_consolidated) > 4000:
                        _consolidated = _consolidated[:3950] + "\n[truncated]"
                    _TG_SEND_FN(_consolidated)
                elif decision == "loop" and _TG_SEND_FN is not None:
                    loop_msg = (
                        f"{_cname} has thrown {type(exc).__name__} 10+ times "
                        f"in 60s. Possible loop. Investigate via /errors."
                    )
                    _TG_SEND_FN(loop_msg)
                # decision == "silent": log only, no Telegram
                return {
                    "ok": False,
                    "error": "internal error logged",
                    "error_class": type(exc).__name__,
                    "user_visible_summary": summary,
                }
        return wrapper
    return decorator


# ── Inline helper for except clauses (7.3) ───────────────────────────────────

def tg_safe_err(component: str, exc: Exception) -> str:
    """
    For use in manual except blocks that still call tg_send themselves.
    Logs the full traceback to cowork_errors.jsonl and returns the
    plain-English summary string. The caller passes it to tg_send.

    Usage:
        except Exception as e:
            tg_send(_err_summary("score", e), tag="operator_question_answer")
    """
    _write_error_record(component, component, exc, (), {})
    return _summarize_exception_for_user(
        component, type(exc).__name__, str(exc)
    )


def strip_traceback(s: str) -> str:
    """
    Strip traceback-looking content from a string.
    Used to clean result-dict error fields before sending to Telegram.
    Returns the first line only if a traceback marker is present.
    """
    if not isinstance(s, str):
        return str(s)[:120]
    lines = s.split("\n")
    for i, line in enumerate(lines):
        if line.strip().startswith("Traceback (most recent call last):"):
            # Return only the text before the traceback
            clean = "\n".join(lines[:i]).strip()
            return clean if clean else "internal error logged"
    # No full traceback marker — still strip any "File ..." or "line " patterns
    # that look like stack frames
    cleaned = []
    for line in lines:
        stripped = line.strip()
        if (stripped.startswith('File "') and
                (', line ' in stripped or stripped.endswith('"'))):
            break  # stop at first stack frame line
        cleaned.append(line)
    result = "\n".join(cleaned).strip()
    return result[:300] if result else "internal error logged"


# ── /errors command handler ───────────────────────────────────────────────────

def handle_errors_command(text: str) -> str:
    """
    Handle /errors [N] command. Returns formatted string for tg_send.
    N defaults to 20, capped at 50. Does NOT include traceback or args.
    """
    parts = text.strip().split()
    n = 20
    if len(parts) >= 2:
        try:
            n = max(1, min(50, int(parts[1])))
        except ValueError:
            pass

    if not os.path.exists(COWORK_ERRORS_PATH):
        return "No errors logged yet. System clean."

    try:
        with open(COWORK_ERRORS_PATH, encoding="utf-8") as f:
            lines = [l.strip() for l in f if l.strip()]
    except Exception as e:
        return f"Could not read error log: {type(e).__name__}"

    recent = lines[-n:]
    if not recent:
        return "No errors logged yet. System clean."

    rows = []
    for raw in recent:
        try:
            rec = json.loads(raw)
            ts = rec.get("timestamp", "?")[:16].replace("T", " ")
            comp = rec.get("component", "?")[:20]
            exc = rec.get("exception_type", "?")[:30]
            # Use first line of summary only to keep compact
            summary_first = rec.get("user_visible_summary", "?").split("\n")[0][:80]
            rows.append(f"{ts} | {comp:<20} | {exc:<20} | {summary_first}")
        except Exception:
            rows.append(f"<malformed entry: {raw[:60]}>")

    header = f"Recent errors (last {len(rows)}):"
    return header + "\n" + "\n".join(rows)
