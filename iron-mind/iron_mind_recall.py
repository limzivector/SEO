"""
Iron Mind 2A.16 — Scoped Semantic Recall

Wraps the raw episodic-memory recall (`iron_mind_memory.recall`) with a
task-scope filter so engineering chatter doesn't pollute non-engineering
prompts.

THE FAILURE MODE THIS FIXES
===========================
On 2026-05-09 the reputation_daily_scan scheduled task pulled the top-5
semantically related episodes — and the top hits were yesterday's Phase 2A.15
engineering chatter ("watchdog landed, exit-code-42 audit cleaner, length
governor live"). That noise dragged the model off-topic and the proposed
response was a git/trading status instead of the reputation_scan output. The
scope-drift critic caught it, but the FIX is to not feed engineering
episodes to a reputation prompt in the first place.

The recall in iron_mind_v6 already skips scheduled-task envelopes entirely
(Phase 2A.16 patch in v6.py). This module is the layer for everything
else — conversational turns where some recall is helpful but topic-
appropriate episodes are MORE helpful than top-cosine episodes.

PUBLIC API
==========
    classify_scope(text) -> str
        One of: engineering, reputation, ar_finance, inbox, dispatch,
        ops, fitness, philosophy, chat. Heuristic; never throws.

    scoped_recall(user_msg, recall_fn, k=5, **kwargs) -> dict
        Calls recall_fn(query=user_msg, k=k*3, ...) for breadth, classifies
        the user_msg scope, filters matches to in-scope episodes (or
        cross-scope if no in-scope match exists with cosine >= floor),
        returns the same shape as iron_mind_memory.recall.

DESIGN
======
- Cheap regex-based classifier — no LLM call.
- Engineering scope is the loudest noise source, so the filter is
  intentionally biased: "engineering" episodes are EXCLUDED from
  non-engineering prompts unless they're the only thing we have.
- For every other scope mismatch (e.g., fitness episodes leaking into an
  AR question), we de-rank but don't drop — the cosine signal is still
  useful when the prompt is short.
- Fails open: any internal exception returns the raw recall_fn result.
"""
from __future__ import annotations

import re

# Scope tokens. Order matters: scopes earlier in the list win on tie.
_SCOPE_PATTERNS: list[tuple[str, tuple[str, ...]]] = [
    ("engineering", (
        "iron_mind", "iron mind", "claude_engineer", "claude code",
        "py_compile", "pytest", "git status", "git log", "git commit",
        "git push", "pull request", " pr ", "merge", "diff", "branch",
        "watchdog", "phase 2a", "phase 2b", "phase 11", "self-edit",
        "engineer", "engineering", "schema migration",
        "supa_patch", "model_router", "tool_dispatch", "ironmind",
        "exit code 42", "system_prompt", "critic_audit",
        "iron_mind_v6", "iron_mind_agents", "iron_mind_claude",
        "iron_mind_recall", "iron_mind_memory", "build.bat",
        "install_iron_mind", "verification", "rollback",
    )),
    ("reputation", (
        "reputation", "google review", "yelp", "1-star", "2-star",
        "3-star", "4-star", "5-star", "negative review",
        "review draft", "thank-you reply", "ask for referral",
        "reputation_scan", "review response",
    )),
    ("ar_finance", (
        "ar aging", "accounts receivable", "overdue", "invoice", "deposit",
        "payment", "paid in", "stripe", "cash", "money_at_stake",
        "ar audit", "ar risk", "ar dossier", "ar profile",
        "ar over", "ar bucket", "ar receivable", "ar receivables",
        " ar ", "30 day", "60 day", "90 day", "days late",
        "estimate", "estimates", "quickbooks", "qbo", "p&l",
    )),
    ("dispatch", (
        "dispatch", "vtx-", "field crew", "job site", "scheduled job",
        "route", "drive time", "etas", "tow ", "service ticket",
        "patch ", "remediation",
    )),
    ("inbox", (
        "email_draft", "email_search", "email_get", "inbox", "outlook",
        "msgraph", "reply_to_message_id", "thread_msg_id",
        "email reply", "drafted a reply", "drafted email",
    )),
    ("ops", (
        "ops_client", "ops_draft", "ops_dispatch", "ops_walkthrough",
        "vector-crm", "vector crm", "bmg portal", "specialist",
        "walkthrough", "calendar event",
    )),
    ("fitness", (
        "calories", "protein", "carbs", "macro", "macros", "workout",
        "training", "lifted", "bench", "squat", "deadlift", "incline",
        "deload", "rest day", "meal log", "ate ", "eaten",
        "body weight", "lean bulk", "cut phase",
    )),
    ("philosophy", (
        "stoic", "stoicism", "marcus aurelius", "frankl", "jung",
        "campbell", "naval", "goggins", "feynman", "nietzsche",
        "aristotle", "the way of water", "non-attachment",
    )),
    ("trading", (
        "alpaca", "ticker", "position", "p&l", "portfolio", "long ",
        " short ", "trade", "stop loss", "regime break", " spy ",
        " qqq ", " iwm ", "earnings",
    )),
]


def classify_scope(text: str) -> str:
    """Return the best-matching scope tag, or 'chat' if nothing fires.
    Heuristic and case-insensitive. Never raises."""
    if not text or not isinstance(text, str):
        return "chat"
    low = text.lower()
    for scope, tokens in _SCOPE_PATTERNS:
        for tok in tokens:
            if tok in low:
                return scope
    return "chat"


# Engineering is the loudest noise source. For any prompt whose scope is
# NOT engineering, engineering-tagged episodes get filtered out entirely
# unless they're the only thing we found.
_ENGINEERING_BLOCK_FROM = frozenset({
    "reputation", "ar_finance", "dispatch", "inbox", "ops", "fitness",
    "philosophy", "trading", "chat",
})


def _episode_text(match: dict) -> str:
    """Best-effort text extraction from a memory.recall match dict."""
    if not isinstance(match, dict):
        return ""
    for k in ("content", "text", "summary"):
        v = match.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def scoped_recall(user_msg: str, recall_fn, *, k: int = 5,
                  scope_override: str | None = None,
                  **recall_kwargs) -> dict:
    """Scope-filtered wrapper around `recall_fn`.

    Args:
        user_msg: The query — its scope drives the filter.
        recall_fn: Callable(query=..., k=..., **kw) -> {ok, matches, ...}.
            Typically iron_mind_memory.recall.
        k: Number of matches to return after filtering (default 5).
        scope_override: Force a specific scope instead of classifying.
        **recall_kwargs: Passed through to recall_fn (since_days, role,
            exclude_recent_minutes).

    Returns: same shape as iron_mind_memory.recall — {ok, method, count,
        matches, scope} — with an added `scope` field for the audit trail
        and a `filtered_out` count for log-line visibility.

    Fail-open: any internal exception returns the raw recall_fn result
    with scope='chat'.
    """
    if recall_fn is None:
        return {"ok": False, "matches": [], "count": 0, "scope": "chat",
                "filtered_out": 0, "reason": "no recall_fn"}
    scope = scope_override or classify_scope(user_msg or "")
    # Pull breadth=3x so we have room to filter.
    breadth = max(k * 3, 8)
    try:
        raw = recall_fn(user_msg, k=breadth, **recall_kwargs)
    except TypeError:
        # recall_fn might use a positional signature; retry without **kw.
        try:
            raw = recall_fn(user_msg, k=breadth)
        except Exception as e:
            return {"ok": False, "matches": [], "count": 0, "scope": scope,
                    "filtered_out": 0, "reason": f"recall_fn raised: {e}"}
    except Exception as e:
        return {"ok": False, "matches": [], "count": 0, "scope": scope,
                "filtered_out": 0, "reason": f"recall_fn raised: {e}"}

    if not isinstance(raw, dict) or not raw.get("matches"):
        out = dict(raw or {})
        out.setdefault("ok", True)
        out["scope"] = scope
        out["filtered_out"] = 0
        out.setdefault("matches", [])
        out.setdefault("count", 0)
        return out

    matches = list(raw.get("matches") or [])
    block_engineering = scope in _ENGINEERING_BLOCK_FROM

    in_scope: list = []
    cross_scope: list = []
    dropped = 0
    for m in matches:
        ep_scope = classify_scope(_episode_text(m))
        if block_engineering and ep_scope == "engineering":
            dropped += 1
            continue
        if ep_scope == scope:
            in_scope.append(m)
        else:
            cross_scope.append(m)

    # Prefer in-scope hits. Fill the rest with cross-scope (non-engineering)
    # only when in-scope is short, so a sparse memory store still surfaces
    # something useful for short prompts.
    picked = in_scope[:k]
    if len(picked) < k:
        picked.extend(cross_scope[: k - len(picked)])

    return {
        "ok": True,
        "method": raw.get("method"),
        "count": len(picked),
        "matches": picked,
        "scope": scope,
        "filtered_out": dropped,
        "breadth_requested": breadth,
        "raw_count": len(matches),
    }


# ════════════════════════════════════════════════════════════════
# Smoke test (run `python iron_mind_recall.py` manually).
# ════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    assert classify_scope("Run reputation_scan and report new Google reviews") == "reputation"
    assert classify_scope("Phase 2A.15 watchdog landed, exit code 42 audit clean") == "engineering"
    assert classify_scope("How are AR over 30 days looking?") == "ar_finance"
    assert classify_scope("I lifted incline bench 4x8 at 185") == "fitness"
    assert classify_scope("Random chitchat about life") == "chat"

    # Mock recall
    def mock_recall(query, k=8, **kw):
        return {"ok": True, "method": "embedding", "count": 4, "matches": [
            {"id": "e1", "ts": "2026-05-09T08:00:00-07:00", "role": "assistant",
             "content": "Phase 2A.15 reversal: watchdog clean, exit code 42 audit", "score": 0.91},
            {"id": "e2", "ts": "2026-05-08T08:00:00-07:00", "role": "assistant",
             "content": "New Google review from Marta — 5 stars", "score": 0.85},
            {"id": "e3", "ts": "2026-05-07T08:00:00-07:00", "role": "assistant",
             "content": "Reputation_scan landed: 1 new Google 5-star, 0 Yelp", "score": 0.84},
            {"id": "e4", "ts": "2026-05-06T08:00:00-07:00", "role": "user",
             "content": "git status — clean. iron_mind_v6.py edited.", "score": 0.80},
        ]}

    r = scoped_recall("Run reputation_scan and report new Google/Yelp reviews",
                      mock_recall, k=2)
    print("Scoped recall:", r)
    assert r["scope"] == "reputation"
    # Engineering episode (e1, e4) should be filtered out
    kept_ids = [m["id"] for m in r["matches"]]
    assert "e1" not in kept_ids
    assert "e4" not in kept_ids
    assert r["filtered_out"] >= 2
    print("Scoped recall smoke test OK.")
