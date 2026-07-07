"""No-console-flash invariant (2026-07-01, 'terminal keeps popping up'). Every
subprocess spawn in the fleet must carry the hide flags (directly or via the
iron_mind_subprocess_safe wrapper). This test re-runs the audit sweep so a new
raw spawn can never silently reintroduce the flash."""
from __future__ import annotations
import glob
import re

# Files where a raw spawn is verified-hidden via kwargs built earlier in scope
# (the 6-line window heuristic can't see them) — verified by hand 2026-07-01.
_VERIFIED_HIDDEN = {"iron_mind_subprocess_safe.py", "iron_mind_claude.py"}


def test_every_spawn_is_windowless():
    offenders = []
    for f in sorted(glob.glob("iron_mind_*.py")) + ["model_router.py"]:
        base = f.split("\\")[-1].split("/")[-1]
        if base in _VERIFIED_HIDDEN:
            continue
        src = open(f, encoding="utf-8").read()
        lines = src.splitlines()
        for i, ln in enumerate(lines, 1):
            if re.search(r"subprocess\.(run|Popen|check_output|call)\(|os\.system\(", ln):
                window = "\n".join(lines[max(0, i - 4):i + 6])
                hidden = any(k in window for k in
                             ("creationflags", "startupinfo", "NO_WINDOW",
                              "_hidden_si", "_safe_run", "_Ssafe", "safe.run("))
                if not hidden:
                    offenders.append(f"{base}:{i} {ln.strip()[:70]}")
    assert not offenders, "raw console-flashing spawn(s): " + "; ".join(offenders)
