# Iron Mind — Cowork Session Skill Guide

> Read this on every Cowork cold start that touches the Iron Mind codebase.
> This file is versioned in the Iron Mind repo. Update it when new operational patterns emerge.

---

## Lessons from 2026-05-24 hardening session

- **Edit tool truncates files over ~3,000 lines on the NTFS mount.** After every edit to a large file, verify byte count and trailing newline via `wc -c` or by reading the last 10 lines. If the file is shorter than expected, the edit was silently truncated — re-apply from the last good state. Reference: iron_mind_dossier.py truncation during Step 3 sector-validation work.

- **NTFS file locks can prevent Linux-side delete operations even when the sandbox user owns the file.** Workaround: use `force_restart.bat` to kill the Windows process holding the lock, then retry the delete. If the bash sandbox is also down, write the bat file via the Write tool and execute via the Run dialog (Win+R). Reference: Step 4.5 restart fight.

- **Before un-retiring any task in `_RETIRED_TASK_NAMES`, audit the task prompt for operator identity (Alex vs Ismael), citation requirements, and `confirmed_by` values.** The retired graveyard contains prompts written before the Step 11 doctrine gate and Step 12 background extractor discipline were in place. Reference: Step 12 audit finding.

- **When fixing a write path that goes through a wrapper function (e.g., `update_preference`, `store_fact`), grep for the function definition and check what `origin`/`confirmed_by` values it actually accepts.** The task prompt fix is only effective if the underlying function accepts the new value — a mismatch causes a silent no-op that is indistinguishable from success at the call site. Reference: Step 12.5 finding where `decision_review`'s `origin='graded_outcome'` would have been silently rejected by `iron_mind_preferences.py:155`.

- **Default parameter values matter. If a doctrine-writing function has `origin='inferred'` as the default, every caller that forgets to pass an origin gets the most permissive label.** Defaults should fail closed (most restrictive), not fail open. Audit defaults when auditing gates. Reference: Step 12.5 `iron_mind_preferences.py` default inversion from `"inferred"` to `"user_stated"`.

- **The VM/bash sandbox can go down mid-session without warning.** When it does, write the next critical commands as a `.bat` file via the Write tool and run via the Run dialog (Win+R), or document the exact commands for Alex to run manually rather than waiting for the sandbox to come back. Reference: Step 12 git push (bash down, used Run dialog + batch file).

- **The doctrine layer has multiple write paths. Closing one (`store_fact`) without auditing the others (`update_preference`, `add_memory`, `persist_*`) leaves silent bypass routes.** After closing any doctrine gate, grep for adjacent functions and verify they have matching discipline. Do this in the same session — not a follow-up. Reference: Step 11 → Step 12 → Step 12.5 chain.

- **Calibration data is the floor for trust. `n=0` graded predictions means no AI output is trustworthy as analysis, regardless of how confident it sounds.** Always pull `calibration_summary` before deciding what capabilities a system has earned. An eloquent answer does not imply a calibrated one. Reference: Step 9 finding.
