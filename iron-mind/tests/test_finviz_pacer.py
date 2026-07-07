"""2026-06-17 -- Finviz Elite anti-burst pacer.

Live 429s (MU during a portfolio scan colliding with a compounder sweep) came
from OUR OWN burstiness: the Semaphore(4) let 4 cold fetches fire at once, and
the wealth bulk pull ran concurrently with finance's per-name grade sweep. The
pacer guarantees >= _FINVIZ_MIN_INTERVAL between ANY two Finviz HTTP calls
process-wide (across both modules), so a self-inflicted 429 is structurally
impossible. These pin the spacing + the cross-module shared lock.
"""
from __future__ import annotations
import os
import sys
import time
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as F
import iron_mind_wealth as W


def _with_interval(seconds):
    """Context-ish helper: set the pacer interval, reset the clock."""
    F._FINVIZ_MIN_INTERVAL = seconds
    F._FINVIZ_LAST_CALL[0] = 0.0


def test_sequential_calls_are_spaced():
    _with_interval(0.05)
    t0 = time.time()
    n = 5
    for _ in range(n):
        F._finviz_pace()
    elapsed = time.time() - t0
    # (n-1) gaps of >= interval (first call after a 0.0 clock is immediate-ish)
    assert elapsed >= (n - 1) * 0.05 * 0.9, elapsed


def test_concurrent_calls_are_serialized():
    _with_interval(0.05)
    F._FINVIZ_LAST_CALL[0] = 0.0
    stamps = []
    lock = threading.Lock()

    def worker():
        F._finviz_pace()
        with lock:
            stamps.append(time.time())

    threads = [threading.Thread(target=worker) for _ in range(6)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stamps.sort()
    # consecutive returns are spaced ~>= interval (allow scheduler slop)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert all(g >= 0.05 * 0.7 for g in gaps), gaps


def test_wealth_shares_the_same_pacer():
    # The wealth wrapper must drive the SAME lock/clock as finance (process-wide),
    # not a private copy -- otherwise the two modules can still burst together.
    _with_interval(0.08)
    F._FINVIZ_LAST_CALL[0] = 0.0
    t0 = time.time()
    F._finviz_pace()      # finance leg
    W._finviz_pace()      # wealth leg -> delegates into finance's pacer
    elapsed = time.time() - t0
    assert elapsed >= 0.08 * 0.9, elapsed


def test_defaults_are_elite_safe():
    # Default cadence must be a steady stream, not a burst, and not glacial.
    # (re-import-fresh value lives on the module; just sanity-check the constant)
    import importlib
    importlib.reload(F)
    assert 0.3 <= F._FINVIZ_MIN_INTERVAL <= 1.5


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
