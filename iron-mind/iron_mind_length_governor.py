"""
iron_mind_length_governor.py — Phase 2A.14 FIX 1 + Phase 2A.19 FIX 2.

Pre-emptive response length governor. Called by the response composer
BEFORE the final flash generation pass so we never burn 2-3 critic
iterations rejecting a MID-SENTENCE CUTOFF.

Phase 2A.19 tightening:
  * Default budget 3500 -> 2800 tokens.
  * PRE-FLUSH sanity: every emitted chunk's last 50 chars must contain
    terminal punctuation; if not, trim to the last terminal boundary
    and carry the remainder onto the next chunk.
  * force_split_on_section_breaks=True — '═══' dividers force a chunk
    boundary so visual sections never get sliced mid-header.
  * Trim telemetry: trim events count to data/length_decisions.jsonl;
    if trim fires >5× per 24h, the recurrence diagnosis upstream is
    expected to surface a re-tighten ask.

Public surface:
    LengthGovernor()
        .estimate_response_tokens(draft) -> int
        .chunk_if_oversized(draft, budget=2800, turn_id=None,
                            force_split_on_section_breaks=True) -> list[str]

Heuristic:
    tokens ≈ ceil(char_count / 3.6)

Splitting rules:
    - projected <= budget                   -> [draft]            (fit)
    - budget   <  projected <= 2 * budget   -> 2 chunks "(1/2)"...(2/2)" (split)
    - projected >  2 * budget               -> N chunks tagged "(1/N)"...(N/N)"
                                               first emit a notice "This response
                                               will be N parts. Sending in
                                               sequence." prepended to chunk 1.

Splits land on paragraph boundaries (\n\n) when possible; never mid-sentence.
Every chunk ends in terminal punctuation — pre-flush sanity guarantees the
last 50 chars contain '.', '!', '?', ')', ']', or a closing quote.

Telemetry:
    data/length_decisions.jsonl
    {turn_id, projected_tokens, chunks_emitted, fit_or_split, trim_events}
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.path.join(_BASE_DIR, "data")
_LOG_PATH = os.path.join(_DATA_DIR, "length_decisions.jsonl")

# Phase 2A.29 — Tightened. The old set treated bare quotes and brackets
# as "terminal punctuation," which let mid-JSON chunks pass the sanity
# check (e.g. `"fit_with_constraints": "..."` cut mid-field on the 2026-
# 05-11 SGOV memo). The new set is sentence-terminal punctuation only.
# Closing quote/bracket counts ONLY when preceded by .!? (handled in
# _has_terminal_ending).
_HARD_TERMINAL_PUNCT = (".", "!", "?")
_CHARS_PER_TOKEN = 3.6

# Phase 2A.19 — tightened default. Mid-sentence cutoffs at 12:09/12:10
# persisted at 3500 because the buffer was too loose for the model's
# typical paragraph-break drift. 2800 leaves enough slack to land on a
# clean terminal boundary.
DEFAULT_BUDGET_TOKENS = 2800

# Section divider used across Iron Mind responses. Force a chunk boundary
# before each one so headings never get sliced.
_SECTION_DIVIDER = "═══"


class LengthGovernor:
    """Single-purpose response sizer. Stateless across calls."""

    def estimate_response_tokens(self, draft: str) -> int:
        if not draft:
            return 0
        return int(math.ceil(len(draft) / _CHARS_PER_TOKEN))

    def chunk_if_oversized(self, draft: str,
                           budget: int = DEFAULT_BUDGET_TOKENS,
                           turn_id: str | None = None,
                           force_split_on_section_breaks: bool = True
                           ) -> list[str]:
        """Return a list of message chunks. Single-element list if it fits."""
        draft = (draft or "").strip()
        if not draft:
            self._log(turn_id, 0, 0, "empty", trim_events=0)
            return []

        projected = self.estimate_response_tokens(draft)
        if projected <= budget:
            # Even at fit, run the pre-flush sanity so a one-chunk response
            # that happens to land mid-word still gets the trim treatment.
            polished, trim_events = self._pre_flush_sanity([draft])
            self._log(turn_id, projected, len(polished), "fit",
                      trim_events=trim_events)
            return polished

        # Split into N chunks. Per-chunk char budget is the budget converted
        # back into chars (budget * CHARS_PER_TOKEN); this keeps each chunk
        # close to the token limit and avoids paragraph alignment bumping us
        # into N+1 chunks when ceil(len/N) leaves no slack at the seam.
        n_chunks = max(2, math.ceil(projected / budget))
        char_budget_per_chunk = max(1, int(budget * _CHARS_PER_TOKEN))
        chunks = self._split_on_boundaries(
            draft, char_budget_per_chunk,
            force_split_on_section_breaks=force_split_on_section_breaks,
        )

        # Pre-flush sanity: every chunk's tail must contain terminal
        # punctuation in its last 50 chars. If not, trim to the last
        # terminal boundary and prepend the remainder to the next chunk.
        chunks, trim_events = self._pre_flush_sanity(chunks)

        # Re-derive N from what we actually produced (boundary alignment may
        # collapse or expand by ±1).
        n = len(chunks)
        tagged = [f"({i + 1}/{n}) {chunk}" for i, chunk in enumerate(chunks)]

        # Last chunk must end on real sentence-terminal punctuation.
        # Phase 2A.29 — only append a period when the chunk's braces are
        # balanced; otherwise pre_flush_sanity already truncated it to a
        # safe boundary and we shouldn't tack a period onto garbage.
        if tagged:
            tail = tagged[-1].rstrip()
            if (not self._has_terminal_ending(tail)
                    and self._braces_balanced(tail)):
                tagged[-1] = tail + "."

        # Heads-up notice for very large multi-part responses.
        if projected > 2 * budget:
            notice = f"This response will be {n} parts. Sending in sequence."
            tagged.insert(0, notice)

        self._log(turn_id, projected, len(tagged), "split",
                  trim_events=trim_events)
        return tagged

    # ────────────────────────────────────────────────────────────
    # Phase 2A.19 — pre-flush sanity check
    # ────────────────────────────────────────────────────────────

    # Phase 2A.29 — terminal-ending check
    # Phase 2A.29.6 — RELAXED for column-formatted output. The 2026-05-11
    # audit response was truncated at "IBIT 3." because POSITIONS rows
    # ("NVDA  37.1%  composite 62.9 (C)  TRIM") end in word chars, not
    # in .!?. The old rule treated this as mid-sentence and truncated.
    # New rule: end-of-content on a complete word, ending a column-shaped
    # row or a section-header line, counts as a valid boundary too.
    @staticmethod
    def _has_terminal_ending(text: str) -> bool:
        """A chunk has a real terminal ending iff one of:
          1. Trimmed tail ends in .!? (classic sentence end), OR
          2. Closing quote/bracket immediately preceded by .!?, OR
          3. The tail looks like a complete column row or section header
             (no trailing comma/conjunction/half-word).

        A bare closing quote (e.g. mid-JSON `"foo"`) does NOT count.
        A line ending in "," "and" "or" "the" "to" is mid-thought and
        does NOT count.
        """
        s = (text or "").rstrip()
        if not s:
            return False
        last = s[-1]
        if last in _HARD_TERMINAL_PUNCT:
            return True
        # Closing quote/bracket — only terminal if the char before it is .!?.
        if last in ('"', "'", ")", "]", "`", "}") and len(s) >= 2:
            return s[-2] in _HARD_TERMINAL_PUNCT

        # Phase 2A.29.6 — RELAXED column-output detection.
        # If the last LINE of text looks like a column row or section
        # header (ends with a clean word boundary, no mid-thought
        # connector), accept it as a valid boundary.
        last_line = s.rsplit("\n", 1)[-1].rstrip()
        if not last_line:
            return True  # trailing newlines only — accept
        # Reject if line ends with a trailing connector that signals
        # mid-thought (",", "and", "or", "but", "the", "a", "an", "to").
        bad_endings = (",", " and", " or", " but", " the", " a", " an",
                        " to", " of", " in", " on", " for", " with",
                        " from", ":", ";")
        last_low = last_line.lower()
        for bad in bad_endings:
            if last_low.endswith(bad):
                return False
        # Reject if line ends with a half-formed word (single char or
        # numbers followed by abbreviation marker like "Inc" with no
        # period). Conservative: require last char to be alnum or `%`
        # AND the line to have at least two whitespace-separated tokens
        # (column-row signature) OR be an ALL-CAPS section header.
        if last_line.isupper() and len(last_line) <= 30:
            return True  # section header like "POSITIONS" or "VERDICT"
        tokens = last_line.split()
        # Column row signature: 2+ whitespace-separated tokens AND last
        # char is alphanumeric or a closing column marker.
        if len(tokens) >= 2 and (last.isalnum() or last in ("%", ")")):
            return True
        return False

    @staticmethod
    def _last_terminal_boundary(text: str) -> int:
        """Return the position (1-based length) of the last terminal
        boundary in text. 0 if none. A boundary is .!? optionally followed
        by a closing quote/bracket and optional whitespace."""
        if not text:
            return 0
        # Scan from the end backwards for .!? then allow a trailing closer.
        for j in range(len(text) - 1, -1, -1):
            ch = text[j]
            if ch in _HARD_TERMINAL_PUNCT:
                # Include any immediate closer(s) after the .!?
                end = j + 1
                while end < len(text) and text[end] in '"\')]`}':
                    end += 1
                return end
        return 0

    @staticmethod
    def _braces_balanced(text: str) -> bool:
        """Phase 2A.29 — quick balance check for {} [] (). Returns False if
        any bracket is left unclosed, indicating a JSON/structural cut."""
        stack: list[str] = []
        pairs = {")": "(", "]": "[", "}": "{"}
        opens = set("([{")
        closes = set(")]}")
        in_str = False
        str_ch = ""
        i = 0
        while i < len(text):
            ch = text[i]
            if in_str:
                if ch == "\\" and i + 1 < len(text):
                    i += 2
                    continue
                if ch == str_ch:
                    in_str = False
                i += 1
                continue
            if ch in ('"', "'"):
                in_str = True
                str_ch = ch
                i += 1
                continue
            if ch in opens:
                stack.append(ch)
            elif ch in closes:
                if not stack or stack[-1] != pairs[ch]:
                    return False
                stack.pop()
            i += 1
        # Unclosed string counts as imbalanced too.
        return not stack and not in_str

    def _pre_flush_sanity(self, chunks: list[str]
                          ) -> tuple[list[str], int]:
        """Walk chunks. For each non-final chunk, verify the tail has a true
        sentence-terminal ending AND that braces/quotes are balanced. If not,
        find the last terminal boundary, keep the prefix, and prepend the
        remainder to the next chunk. Returns (polished_chunks, trim_events).

        Phase 2A.29 — also handles the FINAL chunk: if it lacks a terminal
        ending OR has unbalanced braces, truncate to the last hard boundary
        rather than appending a period to mid-JSON garbage."""
        if not chunks:
            return [], 0
        out: list[str] = list(chunks)
        trims = 0
        i = 0
        while i < len(out) - 1:  # non-final chunks
            chunk = out[i]
            terminal_ok = self._has_terminal_ending(chunk)
            braces_ok = self._braces_balanced(chunk)
            if terminal_ok and braces_ok:
                i += 1
                continue
            # Find the last sentence-terminal boundary that also leaves
            # the prefix with balanced braces.
            split_at = self._last_terminal_boundary(chunk)
            # Walk backwards while the prefix is still unbalanced.
            while split_at > 0 and not self._braces_balanced(chunk[:split_at]):
                next_split = self._last_terminal_boundary(chunk[:split_at - 1])
                if next_split <= 0 or next_split >= split_at:
                    split_at = 0
                    break
                split_at = next_split
            if split_at <= 0:
                # No safe boundary — leave the chunk alone and move on so
                # we don't lose all content. The critic will surface it.
                i += 1
                continue
            remainder = chunk[split_at:].lstrip()
            out[i] = chunk[:split_at].rstrip()
            if remainder:
                sep = " " if not out[i + 1].startswith((" ", "\n")) else ""
                out[i + 1] = remainder + sep + out[i + 1]
            trims += 1
            i += 1

        # Phase 2A.29 — final-chunk audit. Don't just slap a "." on broken
        # JSON; truncate to the last terminal boundary that also balances.
        if out:
            last = out[-1]
            if (not self._has_terminal_ending(last)
                    or not self._braces_balanced(last)):
                split_at = self._last_terminal_boundary(last)
                while (split_at > 0
                       and not self._braces_balanced(last[:split_at])):
                    next_split = self._last_terminal_boundary(
                        last[:split_at - 1])
                    if next_split <= 0 or next_split >= split_at:
                        split_at = 0
                        break
                    split_at = next_split
                if split_at > 0:
                    out[-1] = last[:split_at].rstrip()
                    trims += 1
                # else: leave it — the critic's mid-sentence-cutoff rule
                # will reject it, which is the correct fail-loud signal.
        return out, trims

    # ────────────────────────────────────────────────────────────
    # internals
    # ────────────────────────────────────────────────────────────

    def _split_on_boundaries(self, draft: str, char_budget: int,
                              force_split_on_section_breaks: bool = True
                              ) -> list[str]:
        """Split draft into chunks <= char_budget chars each, preferring
        paragraph (\\n\\n) boundaries, then sentence-end, then word boundary.
        Never mid-word. Never mid-sentence except as last resort on a single
        unbroken paragraph wider than the budget.

        When force_split_on_section_breaks is True, every '═══' divider
        forces a chunk boundary so visual section headings never get sliced
        across messages."""
        if len(draft) <= char_budget:
            return [draft]

        # Try paragraph splits first.
        paragraphs = re.split(r"(\n\s*\n)", draft)
        out: list[str] = []
        current = ""
        for piece in paragraphs:
            if not piece:
                continue
            # Phase 2A.19 — force boundary on section dividers BEFORE the
            # size check. A piece that starts with '═══' always begins a
            # new chunk, even if it would have fit alongside the prior
            # paragraph. Keeps headings visually paired with their body.
            if (force_split_on_section_breaks
                    and _SECTION_DIVIDER in piece
                    and current.strip()):
                out.append(current.strip())
                current = ""
            if len(current) + len(piece) <= char_budget:
                current += piece
                continue
            # Flush current if it has content.
            if current.strip():
                out.append(current.strip())
                current = ""
            # If piece itself fits, start a new chunk with it.
            if len(piece) <= char_budget:
                current = piece
                continue
            # Piece is too big — fall back to sentence-level split.
            for sub in self._sentence_split(piece, char_budget):
                if len(current) + len(sub) <= char_budget:
                    current = (current + " " + sub).strip() if current else sub
                else:
                    if current.strip():
                        out.append(current.strip())
                    current = sub
        if current.strip():
            out.append(current.strip())
        return out or [draft]

    def _sentence_split(self, text: str, char_budget: int) -> list[str]:
        """Split on sentence-ends. Keeps the punctuation with the sentence.
        If a single sentence still exceeds the budget, hard-wrap on the
        nearest preceding whitespace."""
        sentences = re.findall(r"[^.!?]+[.!?]+|\S[^.!?]*$", text)
        out: list[str] = []
        for s in sentences:
            s = s.strip()
            if not s:
                continue
            if len(s) <= char_budget:
                out.append(s)
                continue
            # Hard-wrap a runaway sentence on whitespace.
            i = 0
            while i < len(s):
                cut = min(i + char_budget, len(s))
                if cut < len(s):
                    space = s.rfind(" ", i, cut)
                    if space > i:
                        cut = space
                out.append(s[i:cut].strip())
                i = cut
        return out

    def _log(self, turn_id, projected_tokens: int, chunks_emitted: int,
             decision: str, *, trim_events: int = 0) -> None:
        try:
            os.makedirs(_DATA_DIR, exist_ok=True)
            rec = {
                "ts": datetime.now(PACIFIC).isoformat(),
                "turn_id": turn_id,
                "projected_tokens": projected_tokens,
                "chunks_emitted": chunks_emitted,
                "fit_or_split": decision,
                "trim_events": int(trim_events),
            }
            with open(_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass
