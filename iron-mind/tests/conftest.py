"""Pytest config — CI hermeticity gate (2026-07-04, external CI / task #47).

The full suite runs LOCALLY on the fleet (Windows) where the live env exists: real data/
state files, Windows-only process APIs, gh auth, and optional heavy deps. A clean-room CI
runner (GitHub Actions sets CI=true) has none of those, so a curated set of NON-HERMETIC
tests is skipped there — never locally. CI still gates on the ~1556 hermetic tests, which is
what actually catches a regression on push. Anything skipped here is an integration/platform
test whose real coverage lives in the local run.

When adding a test that reads a live data/ file, shells to gh, uses a Windows-only API, or
needs an optional dep, either make it hermetic (tmp_path + monkeypatch) or add it below.
"""
from __future__ import annotations
import os

import pytest

# Whole files that are non-hermetic end to end.
_CI_SKIP_FILES = {
    "test_gemini_backend_health.py",                 # Windows: language_server.exe subprocess probe
    "test_ops_draft_estimate_filenotfound_shim.py",  # shells to `gh` clone (needs repo auth)
    "test_ops_draft_estimate_paths.py",              # shells to `gh` clone / real io paths
    "test_step12_extractor_discipline.py",           # reads the live tasks.json registry
    "test_step19_doctrine_resolution.py",            # reads live data/facts.json, preferences.json, ...
    "test_step24_holdings_reconciliation.py",        # reads live data/portfolio.json
    "test_video_ingest_python_api.py",               # optional dep yt-dlp not installed in CI
}

# Individual non-hermetic tests inside otherwise-hermetic files (skip only these, keep the rest).
_CI_SKIP_TESTS = {
    "test_taskkill_success_skips_native_reaper",     # Windows taskkill / native reaper
    "test_account_wall_refuses_wrong_account",       # reads live trader armed-state file
    "test_execute_order_refuses_wrong_account",      # reads live trader armed-state file
    "test_run_verifier_health_silent_when_healthy",  # reads live scoring-lane state
    "test_verifier_live_run_is_healthy_now",         # reads live scoring-lane state
    "test_masters_digest_task_registered_and_proposes_not_edits",  # reads live tasks.json registry
}


def pytest_collection_modifyitems(config, items):
    if not os.environ.get("CI"):
        return
    skip = pytest.mark.skip(reason="non-hermetic in CI (live data / Windows / gh / optional dep) — runs locally")
    for item in items:
        fname = os.path.basename(str(getattr(item, "fspath", "")))
        if fname in _CI_SKIP_FILES or item.name in _CI_SKIP_TESTS:
            item.add_marker(skip)
