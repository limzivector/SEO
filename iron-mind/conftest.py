"""Repo-root pytest configuration.

tests_v6.py is a SELF-RUNNING script (module-level test execution + exit code),
not a pytest module. Collecting it used to execute every test at import time and
its module-level sys.exit() crashed the whole pytest run with an INTERNALERROR.
Run it standalone instead: `python tests_v6.py`.

Engineering-log isolation (2026-06-16). Any test that exercises
iron_mind_claude.claude_engineer() -- e.g. tests/test_stress_dispatch_starvation.py
-- must NEVER write to the PRODUCTION engineering log. claude_engineer pre-writes a
"running" index row before it spawns; the starvation suite stubs Popen + _finalize,
so the spawn never runs and no terminal record is ever written, leaving an
unterminated "running" phantom every test run. 300+ such zombies accumulated in
data/engineering_log.jsonl, making the live log untrustworthy. iron_mind_claude
reads IRONMIND_ENG_LOG_DIR at import for exactly this reason; we point it at a
throwaway dir BEFORE any test module imports the module, so no test -- this one or
any future one -- can pollute the real log.
"""
from __future__ import annotations
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

_ENG_LOG_TMP = tempfile.mkdtemp(prefix="ironmind_eng_test_")
os.environ["IRONMIND_ENG_LOG_DIR"] = _ENG_LOG_TMP
atexit.register(lambda: shutil.rmtree(_ENG_LOG_TMP, ignore_errors=True))

# Defensive re-bind: if iron_mind_claude was already imported (plugin / earlier
# conftest), its module-level path constants are already computed off DATA_DIR.
# Re-point the live globals so the redirect holds regardless of import order.
_m = sys.modules.get("iron_mind_claude")
if _m is not None:
    _d = Path(_ENG_LOG_TMP)
    _m._ENG_LOG_DIR = _d
    _m.LOG_DIR = _d / "engineering_log"
    _m.INDEX_FILE = _d / "engineering_log.jsonl"
    _m.PRE_DISPATCH_REVIEWS_F = _d / "pre_dispatch_reviews.jsonl"

collect_ignore = ["tests_v6.py"]
