"""
Iron Mind — Operations auto-recall (the learning loop, always-on)

Auto-injects the @Becerra_Bot's OWN past lessons (claude_lessons table) that are
RELEVANT to the current turn, so every ops decision starts from what the agent
already learned — not a blank slate, and not "only if the brain remembers to call
recall_episodes." Mirrors the wealth bot's _recall_book_context, but for ops.

Design (cutting-edge, safe):
- The CHAT PATH reads a LOCAL cache only (`data/ops_lessons_cache.json`) —
  microseconds, NO network, NO LLM, ZERO turn-deadline risk. Fully non-fatal:
  any error returns "" and the turn proceeds.
- Relevance-GATED: a lesson is injected only if it keyword-matches the turn
  (dealer/brand/PO/sequence). Zero noise on unrelated turns.
- SELF-WARMING: the cache is refreshed from claude_lessons in a background daemon
  thread when it's missing or older than the TTL — never on the turn's critical path.
- CROSS-AGENT: ALL brands are included by default so a lesson learned by any
  agent (CRM Athena, stucco-sales/csr/ops, cloud Claude) propagates here too.
  Set OPS_RECALL_EXCLUDE_BRANDS (comma-separated, e.g. "stucco") to narrow the
  scope explicitly — exclusions are config, never hardcoded. Superseded lessons
  are always excluded.
"""
from __future__ import annotations

import os
import re
import json
import time
import threading
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_CACHE_FILE = os.path.join(BASE_DIR, "data", "ops_lessons_cache.json")
_TTL_SEC = 6 * 3600          # background-refresh the cache when older than this
_MAX_INJECT = 5              # at most N lessons per turn
_FETCH_LIMIT = 400           # rows pulled per refresh

def _LOG_DEFAULT(msg):
    # Swallow-safe print: refresh_cache runs on a daemon thread, and by the time a
    # slow network refresh finishes the spawning context (e.g. a pytest capture
    # stream) may be gone — a print to a closed stream must never raise out of the
    # thread (it surfaced as PytestUnhandledThreadExceptionWarning on random tests).
    try:
        print(msg)
    except Exception:
        pass


_LOG = _LOG_DEFAULT
_refreshing = threading.Lock()

_STOP = {
    "the", "and", "for", "you", "your", "with", "this", "that", "have", "from",
    "what", "when", "who", "how", "why", "are", "was", "can", "did", "does",
    "draft", "send", "please", "need", "want", "get", "got", "now", "out",
    "into", "about", "they", "them", "his", "her", "ops", "estimate", "invoice",
}


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


def _read_cache() -> dict:
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _cache_age_sec() -> float:
    try:
        return time.time() - os.path.getmtime(_CACHE_FILE)
    except Exception:
        return float("inf")   # missing -> infinitely stale -> trigger refresh


def _excluded_brands() -> set:
    """Brands to EXCLUDE from recall. Default: none — every agent learns from
    every brand (cross-agent propagation). Read from the environment on every
    call so tests and live config changes take effect without a reload."""
    raw = os.environ.get("OPS_RECALL_EXCLUDE_BRANDS", "")
    return {b.strip().lower() for b in raw.split(",") if b.strip()}


def _keep_lesson(r: dict) -> bool:
    """Pure row filter for claude_lessons: drop superseded lessons always;
    drop brands only when explicitly excluded via OPS_RECALL_EXCLUDE_BRANDS."""
    if (r.get("status") or "").lower() == "superseded":
        return False
    if r.get("superseded_by"):
        return False
    if (r.get("brand") or "").lower() in _excluded_brands():
        return False
    return True


def refresh_cache(limit: int = _FETCH_LIMIT) -> dict:
    """Pull recent, non-superseded lessons (ALL brands unless excluded via
    OPS_RECALL_EXCLUDE_BRANDS) from claude_lessons into the local cache.
    NETWORK — call in the background, never on a turn. Non-fatal."""
    if not _refreshing.acquire(blocking=False):
        return {"ok": False, "skipped": "refresh already running"}
    try:
        import iron_mind_supabase as supa
        cols = ("id,created_at,category,summary,detail,prevention,brand,domain,"
                "related_pos,severity,status,superseded_by")
        res = supa.supa_get("claude_lessons", select=cols,
                            order="created_at.desc", limit=limit)
        rows = (res or {}).get("rows") or []
        keep = []
        for r in rows:
            if not _keep_lesson(r):
                continue
            keep.append({
                "category": r.get("category") or "",
                "summary": r.get("summary") or "",
                "detail": (r.get("detail") or "")[:400],
                "prevention": r.get("prevention") or "",
                "brand": r.get("brand") or "",
                "domain": r.get("domain") or "",
                "related_pos": r.get("related_pos") or "",
                "severity": r.get("severity") or "",
                "created_at": r.get("created_at") or "",
            })
        os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
        tmp = _CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"updated": datetime.now(timezone.utc).isoformat(),
                       "lessons": keep}, f)
        os.replace(tmp, _CACHE_FILE)
        _LOG(f"[OPS-RECALL] cache refreshed: {len(keep)} lessons")
        return {"ok": True, "count": len(keep)}
    except Exception as e:
        try:
            _LOG(f"[OPS-RECALL] refresh failed (non-fatal): {type(e).__name__}: {str(e)[:160]}")
        except Exception:
            pass   # logging must never raise out of the daemon thread
        return {"ok": False, "error": str(e)[:200]}
    finally:
        # _refreshing is a plain (non-owner-aware) Lock shared by the synchronous warm()
        # path and the background-refresh daemon; guard the release so an already-free lock
        # never throws a RuntimeError out of the daemon thread (the module's invariant).
        try:
            _refreshing.release()
        except RuntimeError:
            pass


def _maybe_background_refresh():
    """Fire a one-shot daemon refresh if the cache is missing/stale. Never blocks."""
    if _cache_age_sec() <= _TTL_SEC:
        return
    if _refreshing.locked():
        return
    try:
        threading.Thread(target=refresh_cache, name="ops-recall-refresh",
                         daemon=True).start()
    except Exception:
        pass


def _tokens(text: str) -> set:
    toks = set()
    for w in re.findall(r"[A-Za-z]{3,}", text or ""):
        wl = w.lower()
        if wl not in _STOP:
            toks.add(wl)
    # PO-ish / dealer codes / acronyms (VEC, BMG, COI, CFS, NBF, MK623858, ...)
    for u in re.findall(r"\b[A-Z]{2,}[A-Z0-9-]*\b", text or ""):
        toks.add(u.lower())
    return toks


def recall_ops_context(user_text: str, max_items: int = _MAX_INJECT) -> str:
    """LOCAL-only, relevance-gated recall block for the ops turn. Returns "" when
    nothing relevant (or the cache is cold). Microseconds; never raises."""
    try:
        _maybe_background_refresh()   # self-warming; non-blocking
        if not user_text:
            return ""
        lessons = (_read_cache() or {}).get("lessons") or []
        if not lessons:
            return ""
        toks = _tokens(user_text)
        if not toks:
            return ""
        sev_w = {"critical": 3, "high": 2, "medium": 1, "low": 0}
        scored = []
        for L in lessons:
            hay = " ".join(str(L.get(k, "")) for k in
                           ("summary", "detail", "prevention", "category",
                            "brand", "domain", "related_pos")).lower()
            hits = sum(1 for t in toks if t in hay)
            if hits == 0:
                continue
            score = hits * 3 + sev_w.get((L.get("severity") or "").lower(), 0)
            scored.append((score, L))
        if not scored:
            return ""
        scored.sort(key=lambda x: -x[0])
        lines = []
        for _score, L in scored[:max_items]:
            cat = (L.get("category") or "").strip()
            br = (L.get("brand") or "").strip()
            tag = "/".join([p for p in (cat, br) if p]) or "lesson"
            s = (L.get("summary") or "").strip()
            line = f"- [{tag}] {s}"
            prev = (L.get("prevention") or "").strip()
            if prev:
                line += f" -- prevention: {prev}"
            pos = (L.get("related_pos") or "")
            if pos:
                line += f" (PO: {pos})"
            lines.append(line[:300])
        return ("Relevant past lessons (logged from real mistakes -- heed them "
                "before you act):\n" + "\n".join(lines))
    except Exception:
        return ""


def warm():
    """Best-effort synchronous warm (call once at boot in a thread if desired)."""
    return refresh_cache()
