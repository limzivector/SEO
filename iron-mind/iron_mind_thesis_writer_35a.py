"""
iron_mind_thesis_writer_35a.py -- Step 35a (2026-05-26)

Thesis write infrastructure. Adds the operator-facing path to author
written theses with versioning + history, satisfying the Step 30
thesis-gate.

Context: 2026-05-26 11:06 AM operator confirmed 18 of 19 portfolio
positions lack a complete thesis. Step 30 built the BLOCKING flag
for >10% positions without thesis -- meaningless if there's no
write path. This module + the /thesis_write Telegram command give
operator a low-friction way to author theses one at a time.

Storage: extends existing data/thesis.json. The file already has
14 legacy entries from 2026-05-14 (rich operator-written content
with theme, thesis, buy_rule, sell_rule, conviction categorical).
This module ADDS new fields without removing legacy data:

  Required (Step 35a, gate-satisfying):
    conviction        (enum: maximum/high/medium/starter/passive)
    theme             (lowercase_underscore phrase, 3-50 chars)
    thesis            (50-500 chars)
    kill_condition    (must contain a number, event, or trigger)
    written_at        (ISO8601 PT)
    version           (int, increments on update)
    history           (list of prior versions)

  Preserved (legacy, optional):
    company, one_line, buy_rule, sell_rule, hold_horizon,
    never_sell_below, panic_sell_phrases, updated

A thesis "counts" toward Step 30 gate ONLY when it has all the
Step 35a required fields. Legacy entries are read-only display;
operator must use /thesis_write to make them gate-satisfying.

Pending-write state: /thesis_write opens a 5-minute window where
the next non-slash message from the operator is parsed as the
four-field payload. State persists at data/pending_thesis_write.json
keyed by chat_id, with TTL enforced on read.

Public API
==========
  CONVICTION_ENUM
  validate_thesis_payload(payload) -> (ok: bool, errors: list[str])
  write_thesis(ticker, payload) -> dict (new entry with version + history)
  load_thesis(ticker) -> dict | None
  thesis_is_complete(entry) -> bool
  get_thesis_coverage(portfolio_tickers) -> dict
  set_pending_write(chat_id, ticker) -> None
  get_pending_write(chat_id) -> dict | None
  clear_pending_write(chat_id) -> None
  parse_four_field_payload(text) -> dict | None
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
    _PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:
    _PACIFIC = None


_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
THESIS_PATH = os.path.join(_BASE_DIR, "data", "thesis.json")
PENDING_WRITE_PATH = os.path.join(
    _BASE_DIR, "data", "pending_thesis_write.json"
)
PENDING_TTL_SECS = 5 * 60  # 5-minute window


# ─── Conviction enum ────────────────────────────────────────────────────────

CONVICTION_ENUM = {
    "maximum":  {"sizing_range": "25%+",    "score": 10},
    "high":     {"sizing_range": "10-20%",  "score": 8},
    "medium":   {"sizing_range": "3-10%",   "score": 6},
    "starter":  {"sizing_range": "1-3%",    "score": 4},
    "passive":  {"sizing_range": "index",   "score": 2},
}


# ─── Validation ─────────────────────────────────────────────────────────────

# Kill-condition must contain at least one of:
#   - A number (with %, $, or trailing units like "quarters")
#   - A specific event verb ("displaced", "acquired", "loss of",
#     "drops below", "exceeds", etc.)
#   - An if/then trigger
_KILL_NUMBER_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|quarters?|years?|months?|days?|bps?|x|m|b)?|"
    r"\$\d+(?:\.\d+)?\s*[kKmMbB]?",
    re.IGNORECASE,
)
# Step 35a v2: REMOVED single-word "if " / "when " conditionals.
# "Sell when the thesis breaks somehow" was passing because "when "
# matched as a substring -- but it's just English grammar, not a
# specific trigger. Real if-then triggers are now validated via the
# separate _KILL_IF_THEN_RE which requires BOTH a conditional AND
# an explicit action verb downstream.
#
# Single-word verbs that are too generic without specific objects
# (e.g. "break", "breaks", "broken" alone) are NOT in this list.
# Phrases here require multi-word specificity.
_KILL_EVENT_PHRASES = (
    # Replacement / displacement (multi-word, requires "by" or object)
    "displaced by", "displaces", "is displaced",
    "replaced by", "is replaced by",
    # Acquisition / corporate events
    "acquired by", "acquires", "merged with", "merger of",
    "spin-off", "spinoff", "spun off",
    # Quantitative direction (multi-word, requires direction)
    "drops below", "drop below",
    "rises above", "rise above",
    "falls below", "fall below",
    "climbs above", "climb above",
    "exceeds",
    "deteriorates below", "deteriorate below",
    # Loss / cessation (requires object via "of" or specific verb)
    "loss of",
    "loses to",
    "ceases to", "ceased to",
    # Specific equity / regulatory events
    "patent cliff", "patent expires", "patent expiration",
    "ceo departs", "ceo replaced", "ceo retires", "ceo resigns",
    "discontinued", "discontinues", "halts production",
    "investigated", "wells notice", "doj action", "ftc action",
    "restatement", "bankruptcy", "delisting", "delisted",
    # Specific TA-style breakdowns (multi-word, direction-bearing)
    "breaks down through", "breaks above resistance",
)


# Step 35a v2: explicit if/then trigger requires BOTH a conditional
# (if / when / should) AND an action verb (then / sell / trim / exit /
# reduce / cut / close / liquidate / unwind) downstream within the
# same condition. This catches "If X exceeds Y then exit" but rejects
# the vague "Sell when the thesis breaks somehow" (which has "when"
# but no downstream action verb -- the "Sell" at the start is BEFORE
# the conditional).
_KILL_IF_THEN_RE = re.compile(
    r"\b(?:if|when|should|whenever|provided)\b"
    r".{15,}?"  # at least 15 chars of substance between condition and action
    r"\b(?:then|"
    r"sell|trim|exit|reduce|cut|close|liquidate|unwind|"
    r"stop\s+holding|stop\s+owning|"
    r"reduce\s+to|trim\s+to|cut\s+to|exit\s+the|sell\s+the)\b",
    re.IGNORECASE | re.DOTALL,
)
_THEME_RE = re.compile(r"^[a-z][a-z0-9_]{2,49}$")


def validate_thesis_payload(payload: dict) -> tuple[bool, list[str]]:
    """Returns (ok, errors). Empty errors list when ok=True.
    All four fields must pass independently -- partial validation
    is not accepted (per spec: "Don't write partial theses")."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return False, ["payload must be a dict"]

    # 1. Conviction
    conviction = (payload.get("conviction") or "").strip().lower()
    if conviction not in CONVICTION_ENUM:
        errors.append(
            f"conviction must be one of {sorted(CONVICTION_ENUM)}; "
            f"got {payload.get('conviction')!r}"
        )

    # 2. Theme
    theme = (payload.get("theme") or "").strip()
    if not _THEME_RE.match(theme):
        errors.append(
            "theme must be lowercase_underscore, 3-50 chars "
            "(e.g. 'ai_compute_infrastructure'); got "
            f"{payload.get('theme')!r}"
        )

    # 3. Thesis
    thesis = (payload.get("thesis") or "").strip()
    if not (50 <= len(thesis) <= 500):
        errors.append(
            f"thesis must be 50-500 chars (substantive but sharp); "
            f"got {len(thesis)} chars"
        )

    # 4. Kill condition (Step 35a v2: three independent specificity signals)
    kill = (payload.get("kill_condition") or "").strip()
    if len(kill) < 20:
        errors.append(
            f"kill_condition too short (got {len(kill)} chars); "
            "must be specific and falsifiable"
        )
    else:
        has_number = bool(_KILL_NUMBER_RE.search(kill))
        has_event = any(p in kill.lower() for p in _KILL_EVENT_PHRASES)
        # Explicit if/then: must have BOTH a conditional AND an
        # explicit action verb downstream. The vague "Sell when the
        # thesis breaks somehow" pattern is rejected because "when"
        # alone (no downstream action) isn't enough.
        has_if_then = bool(_KILL_IF_THEN_RE.search(kill))
        if not (has_number or has_event or has_if_then):
            errors.append(
                "kill_condition must contain a specific trigger: "
                "a number (e.g. 'below 50%', '$25', '2 quarters'), "
                "a specific event (e.g. 'displaced by', 'acquired by'), "
                "or an explicit if/then with action verb (e.g. 'if X "
                "exceeds Y then exit'). Vague kill conditions like "
                "'sell when the thesis breaks somehow' defeat the "
                "purpose -- the validator now requires real specificity."
            )

    return (len(errors) == 0), errors


# ─── Disk IO helpers ────────────────────────────────────────────────────────

def _load_thesis_file() -> dict:
    """Read thesis.json. Returns {} on missing/malformed."""
    try:
        if not os.path.exists(THESIS_PATH):
            return {}
        with open(THESIS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
        return data
    except Exception:
        return {}


def _write_thesis_file(data: dict) -> bool:
    """Atomic write via temp + rename. Returns True on success."""
    try:
        os.makedirs(os.path.dirname(THESIS_PATH), exist_ok=True)
        tmp_path = THESIS_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, THESIS_PATH)
        return True
    except Exception:
        return False


def _now_iso_pt() -> str:
    try:
        now = datetime.now(_PACIFIC) if _PACIFIC else datetime.now()
        return now.isoformat(timespec="seconds")
    except Exception:
        return ""


# ─── Read / write thesis entries ────────────────────────────────────────────

def load_thesis(ticker: str) -> dict | None:
    """Return the thesis entry for ticker (uppercase). None if missing."""
    if not ticker:
        return None
    tk = ticker.upper().strip()
    if not tk:
        return None
    data = _load_thesis_file()
    entry = data.get(tk)
    if isinstance(entry, dict):
        return entry
    return None


def thesis_is_complete(entry: dict | None) -> bool:
    """True if the entry has all four Step 35a required fields with
    valid values. Legacy entries (Step 30 pre-35a) are incomplete by
    design and don't satisfy the Step 30 gate."""
    if not isinstance(entry, dict):
        return False
    payload = {
        "conviction":     entry.get("conviction"),
        "theme":          entry.get("theme"),
        "thesis":         entry.get("thesis"),
        "kill_condition": entry.get("kill_condition"),
    }
    ok, _ = validate_thesis_payload(payload)
    return ok


def write_thesis(ticker: str, payload: dict) -> dict:
    """Persist a thesis entry. Increments version on update; preserves
    history of all prior versions. Validates before writing. Returns
    the new entry. Raises ValueError on validation failure."""
    if not ticker:
        raise ValueError("ticker required")
    tk = ticker.upper().strip()
    if not tk:
        raise ValueError("ticker required")
    ok, errors = validate_thesis_payload(payload)
    if not ok:
        raise ValueError("validation failed: " + "; ".join(errors))

    data = _load_thesis_file()
    existing = data.get(tk) or {}

    # Determine version + history
    prior_version = int(existing.get("version") or 0)
    new_version = prior_version + 1
    prior_history = existing.get("history") or []
    if not isinstance(prior_history, list):
        prior_history = []
    if prior_version > 0 and thesis_is_complete(existing):
        # Push the previous Step-35a-complete entry into history
        snapshot = {
            "version":        prior_version,
            "conviction":     existing.get("conviction"),
            "theme":          existing.get("theme"),
            "thesis":         existing.get("thesis"),
            "kill_condition": existing.get("kill_condition"),
            "written_at":     existing.get("written_at"),
        }
        prior_history = prior_history + [snapshot]

    # Build new entry. Preserve any legacy fields the operator set
    # historically (company, one_line, buy_rule, etc.) so /thesis read
    # can show the richer view -- but the Step 35a required fields
    # come from the new payload only.
    new_entry: dict = dict(existing)  # preserve legacy fields
    new_entry["ticker"] = tk
    new_entry["conviction"] = payload["conviction"].strip().lower()
    new_entry["theme"] = payload["theme"].strip()
    new_entry["thesis"] = payload["thesis"].strip()
    new_entry["kill_condition"] = payload["kill_condition"].strip()
    new_entry["written_at"] = _now_iso_pt()
    new_entry["version"] = new_version
    new_entry["history"] = prior_history

    data[tk] = new_entry
    if not _write_thesis_file(data):
        raise IOError("disk write failed")
    return new_entry


# ─── Coverage ───────────────────────────────────────────────────────────────

def get_thesis_coverage(portfolio_tickers) -> dict:
    """Given an iterable of portfolio tickers, return a coverage dict:
      {
        "total": int,
        "has_thesis": [{"ticker": ..., "conviction": ..., "theme": ...}],
        "missing":    [ticker, ...],
        "legacy_only":[ticker, ...]   # has entry but not Step 35a complete
      }
    A ticker is in 'has_thesis' iff thesis_is_complete(entry) returns True.
    """
    tickers = [t.upper().strip() for t in (portfolio_tickers or []) if t]
    data = _load_thesis_file()
    has = []
    missing = []
    legacy_only = []
    for tk in tickers:
        entry = data.get(tk)
        if entry and thesis_is_complete(entry):
            has.append({
                "ticker":     tk,
                "conviction": entry.get("conviction"),
                "theme":      entry.get("theme"),
            })
        elif entry:
            legacy_only.append(tk)
            missing.append(tk)
        else:
            missing.append(tk)
    return {
        "total":       len(tickers),
        "has_thesis":  has,
        "missing":     missing,
        "legacy_only": legacy_only,
    }


# ─── Pending-write state machine ────────────────────────────────────────────

def _load_pending_file() -> dict:
    try:
        if not os.path.exists(PENDING_WRITE_PATH):
            return {}
        with open(PENDING_WRITE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return {}
        return data
    except Exception:
        return {}


def _write_pending_file(data: dict) -> bool:
    try:
        os.makedirs(os.path.dirname(PENDING_WRITE_PATH), exist_ok=True)
        tmp_path = PENDING_WRITE_PATH + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, PENDING_WRITE_PATH)
        return True
    except Exception:
        return False


def set_pending_write(chat_id, ticker: str) -> None:
    """Open a 5-minute window for the next non-slash message from
    chat_id to be parsed as a thesis-write payload for ticker."""
    if not chat_id or not ticker:
        return
    data = _load_pending_file()
    data[str(chat_id)] = {
        "ticker":    ticker.upper().strip(),
        "ts":        time.time(),
    }
    _write_pending_file(data)


def get_pending_write(chat_id) -> dict | None:
    """Return the pending-write state for chat_id, or None if absent
    or expired (TTL: PENDING_TTL_SECS). Auto-purges expired entries
    on read."""
    if not chat_id:
        return None
    data = _load_pending_file()
    entry = data.get(str(chat_id))
    if not entry:
        return None
    ts = entry.get("ts", 0.0)
    if (time.time() - float(ts)) > PENDING_TTL_SECS:
        # Expired -- clean it up
        data.pop(str(chat_id), None)
        _write_pending_file(data)
        return None
    return entry


def clear_pending_write(chat_id) -> None:
    if not chat_id:
        return
    data = _load_pending_file()
    if str(chat_id) in data:
        data.pop(str(chat_id), None)
        _write_pending_file(data)


# ─── Four-field payload parser ──────────────────────────────────────────────
#
# Operator's reply to /thesis_write TICKER is a multi-line message:
#   line 1 = conviction (one word)
#   line 2 = theme (one phrase, lowercase_underscore)
#   line 3 = thesis (1-3 sentences)
#   line 4 = kill_condition (specific falsifiable trigger)
#
# Empty lines between fields are tolerated. Field 3 and 4 may also be
# explicitly numbered ("3. Thesis is...") -- those prefixes are stripped.

_LINE_NUMBER_PREFIX_RE = re.compile(r"^\s*\d+\.\s*", re.MULTILINE)


def parse_four_field_payload(text: str) -> dict | None:
    """Parse a 4-line operator reply into a thesis payload dict.
    Returns None if fewer than 4 substantive lines."""
    if not text:
        return None
    # Strip "1. ", "2. " style line-number prefixes
    cleaned = _LINE_NUMBER_PREFIX_RE.sub("", text)
    # Strip "Conviction:" / "Theme:" / "Thesis:" / "Kill condition:"
    # labels if the operator includes them
    label_re = re.compile(
        r"^\s*(?:conviction|theme|thesis|kill\s+condition|kill_condition)\s*[:\-]\s*",
        re.IGNORECASE | re.MULTILINE,
    )
    cleaned = label_re.sub("", cleaned)

    # Split into non-empty lines
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    if len(lines) < 4:
        return None
    # First 4 substantive lines map to the 4 fields
    return {
        "conviction":     lines[0],
        "theme":          lines[1],
        "thesis":         lines[2],
        "kill_condition": " ".join(lines[3:]),  # combine remainder
    }


# ─── Test helpers ───────────────────────────────────────────────────────────

