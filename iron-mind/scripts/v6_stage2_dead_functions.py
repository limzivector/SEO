"""Lean pass 2 (2026-06-09): delete 44 dead top-level functions (~960 lines).

Selection rule: name appears exactly ONCE repo-wide (its own def) across
.py/.md/.json/.ps1/.js -- unreachable even via the string-name dispatch tables
-- AND has no decorator (framework-registered handlers are live).
Excluded from deletion: save_agentic_sleeve (NOT dead -- the known 6/8 audit
gap; being wired into the trader's post-fill path instead).
"""
from __future__ import annotations
import ast
import io
import os

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEAD = {
    "iron_mind_v6.py": ["_self_heal", "_proactive_can_ping", "autonomous_improvement_cycle",
                          "_wire_msgraph_tg", "_boot_smoke_test_claude_code_consult",
                          "_boot_smoke_test_log_writer", "cron_cc_oauth_weekly_check",
                          "cowork_tg_send", "_heartbeat_writer", "_log_evolution_event",
                          "gemini_call_tiered", "_proactive_record", "mark_in_flight",
                          "tg_updates", "_mark_loop_progress", "cron_weighin_reminder"],
    "iron_mind_outbound_gate.py": ["require_cowork_dispatch_authorization"],
    "iron_mind_claude.py": ["_format_telegram_summary", "translate_shell_for_windows"],
    "iron_mind_wealth.py": ["_score_rationale", "render_household_table"],
    "iron_mind_dispatch_broker.py": ["format_full_diagnostic", "format_tool_anomaly_surface",
                                       "get_active_task"],
    "iron_mind_advisor.py": ["active_decision_locks", "clear_decision_lock"],
    "iron_mind_outcomes.py": ["daily_outcome_sweep", "parse_outcome_reply"],
    "iron_mind_cc_decisions.py": ["fetch_decisions", "push_morning_brief", "push_ops",
                                    "push_self_correction", "push_alert", "push_advisory",
                                    "push_trade_hold"],
    "iron_mind_error_handling.py": ["_write_error_dict"],
    "iron_mind_shell.py": ["list_pending"],
    "iron_mind_semantic.py": ["hook_memory"],
    "iron_mind_robinhood.py": ["prewarm_orders_bg"],
    "iron_mind_agents.py": ["research_query", "_vision_tool_called"],
    "iron_mind_perms.py": ["clear_behavioral_refusal", "get_behavioral_refusal"],
    "iron_mind_price_monitor.py": ["is_running"],
}

total = 0
for fname, names in DEAD.items():
    path = os.path.join(BASE, fname)
    src = io.open(path, encoding="utf-8").read()
    lines = src.splitlines(keepends=True)
    tree = ast.parse(src)
    spans = []
    found = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
            assert not node.decorator_list, f"{fname}:{node.name} has a decorator -- ABORT"
            spans.append((node.lineno, node.end_lineno))
            found.add(node.name)
    missing = set(names) - found
    assert not missing, f"{fname}: not found: {missing}"
    for s, e in sorted(spans, reverse=True):
        total += e - s + 1
        lines[s - 1:e] = []
    io.open(path, "w", encoding="utf-8", newline="").writelines(lines)
    print(f"{fname}: removed {len(spans)} functions")
print(f"TOTAL: {total} lines removed")
