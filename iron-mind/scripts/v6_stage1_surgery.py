"""v6 decomposition stage 1 (2026-06-09): remove the retired execution layer.

Deletes (all verified self-contained, zero external references; the only boot
path is pm2 resurrect -> telegram/mcp/trader, never this file standalone):
  cron_system_health_check, cron_morning_brief, cron_outcome_sweep,
  cron_verdict_grade, cron_thesis_audit, cron_strategic_weekly_brief,
  cron_consolidate, log_error_watcher, scheduler_loop,
  sentinel_heartbeat_watcher, proactive_watcher, main() + __main__ guard.
Keeps cron_thesis_trigger_sentinel (called by iron_mind_telegram critical crons).
One-shot script; spans were measured against the file as of commit f6a66b6.
"""
from __future__ import annotations
import io

PATH = "iron_mind_v6.py"
SPANS = [(7711, 7728), (7729, 7908), (7943, 7949), (7950, 7962), (7963, 7976),
         (8033, 8056), (8092, 8155), (8365, 8466), (8467, 8688), (8789, 8871),
         (8872, 9202), (9245, 10601)]

NOTICE = '''
# ============================================================================
# RETIRED EXECUTION LAYER (2026-06-09 decomposition, stage 1)
# ============================================================================
# This module is a LIBRARY now. Its standalone runtime -- main() with Telegram
# polling, the v6 scheduler_loop + daily-digest crons, the proactive/log-error/
# sentinel-heartbeat watcher daemons, and the watchdog.py supervisor chain --
# was retired when the bots moved to iron_mind_telegram (2026-06-02) and the
# dead remainder was removed 2026-06-09 (it ran NOWHERE: pm2 resurrect is the
# only boot path and it launches telegram/mcp/trader, never this file).
# Live replacements: iron_mind_telegram boots the brain + TASKS scheduler +
# ops sentinel + critical crons (02:00 backup, 06:30 thesis sentinel).
if __name__ == "__main__":
    raise SystemExit(
        "iron_mind_v6 is a library (imported by iron_mind_telegram / iron_mind_mcp). "
        "There is no standalone mode -- start the stack with: pm2 resurrect.")
'''

lines = io.open(PATH, encoding="utf-8").read().splitlines(keepends=True)
assert len(lines) == 10601, f"line count {len(lines)} != expected 10601 -- file drifted, re-measure spans"
removed = 0
for s, e in sorted(SPANS, reverse=True):
    removed += e - s + 1
    lines[s - 1:e] = []
lines.append(NOTICE)
io.open(PATH, "w", encoding="utf-8", newline="").writelines(lines)
print(f"removed {removed} lines; new total {len(lines)}")
