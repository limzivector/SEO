"""2026-07-05 — bounded orphan takeover: endless polite deferral is itself a failure.
The 915-restart churn: pm2-supervised twins bowed out forever to a HEALTHY but
UNSUPERVISED orphan on 8765. Guard: 6+ defers in 15 min -> reap once, take the port."""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


def test_takeover_guard_pinned_in_source():
    src = open(os.path.join(BASE_DIR, "iron_mind_mcp.py"), encoding="utf-8").read()
    assert '_d["n"] >= 6' in src            # 6-defer threshold
    assert "> 900" in src                   # 15-min window
    assert "TAKEOVER" in src                # loud one-shot reap
    assert "os._exit(0)" in src             # polite deferral stays the default path
    assert src.index("TAKEOVER") < src.index('os._exit(0)')   # guard runs BEFORE deferral
