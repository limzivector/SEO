"""
Iron Mind — Shared Constants

Module-level constants that are imported by other Iron Mind modules.
Kept minimal — only what downstream modules need at import time.

Extracted from iron_mind_v6.py (Phase 2A.45+) so that:
- iron_mind_agents.py can import BANNED_FLUFF_PHRASES without triggering
  a full iron_mind_v6 re-execution.
- Any future module can import shared constants without a circular-import risk.

DO NOT add runtime state, config that requires env vars, or anything that
has side effects at import time. This module must be importable standalone.
"""
from __future__ import annotations

# Phase 2A.45 — BANNED_FLUFF_PHRASES moved here so iron_mind_agents can
# import it at module level without needing the full v6 entrypoint loaded.
# The definition MUST stay above any iron_mind_agents import in v6.py.
# iron_mind_v6.py re-exports this name for backward compatibility.
BANNED_FLUFF_PHRASES = (
    "protein anchor",
    "great question",
    "I appreciate",
    "let me know if",
    "feel free to",
    "happy to help",
    "I hope this helps",
    "just to clarify",
    "in summary",
    "in conclusion",
)
