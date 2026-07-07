"""Restore drill CLI: prove the newest offsite .enc actually decrypts and the
tarball inside is readable. In-memory only -- no plaintext touches disk.
The logic lives in backup_state.run_restore_drill() so the monthly automated
drill (iron_mind_tasks) and this manual CLI are the SAME code path."""
from __future__ import annotations
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import backup_state as BK

r = BK.run_restore_drill()
if r.get("ok"):
    print(f"OK: {r['file']} decrypts; {r['members']} members; "
          f"critical present: {r['critical'][:5]}")
else:
    raise SystemExit(f"FAIL: {r.get('error')}")
