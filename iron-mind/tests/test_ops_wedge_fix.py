"""Ops wedge fix (2026-07-02): ops moved to Sonnet 5 FOR SPEED, so it must NOT run
at effort=max on the 18-min audit-synth budget (that made open-ended turns think
10-25 min into the 1500s wall). Ops now uses the interactive budget: xhigh + the
900s backstop. Only the heavy WEALTH paths keep max + the long budget."""
from __future__ import annotations
import inspect
import iron_mind_telegram as TG


def test_ops_not_pinned_to_max_or_audit_budget():
    src = open("iron_mind_telegram.py", encoding="utf-8").read()
    # locate the effort/timeout selection
    assert '_eff = "max" if _heavy else "xhigh"' in src, "ops must run xhigh, not max"
    assert '_to = AUDIT_SYNTH_TIMEOUT_SEC if _heavy else BRAIN_ABS_BACKSTOP_SEC' in src
    assert '_idle = AUDIT_SYNTH_IDLE_SEC if _heavy else None' in src
    # the old self-defeating gate (ops OR heavy -> max/long) must be gone
    assert '(_heavy or _is_ops)' not in src, \
        "ops must NOT share the heavy max-effort/long-budget path (the wedge)"


def test_backstop_below_outer_wall():
    # a bounded ops turn (900s) must fail well under the 1500s worker wall so it
    # returns/kills instead of wedging silently.
    assert TG.BRAIN_ABS_BACKSTOP_SEC < TG.MAX_TURN_SEC
    assert TG.BRAIN_ABS_BACKSTOP_SEC <= 900
