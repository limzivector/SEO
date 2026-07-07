"""2026-06-14 -- real subprocess-backend health probe.

Replaces the deleted _GeminiCircuitBreaker (which guarded HTTP 503s that no
longer happen now the Gemini backend is a language_server.exe subprocess, and so
sat permanently "nominal" -- a fake-green signal). gemini_backend_health() reads
REAL dispatch outcomes (recorded by _record_gemini_outcome, zero extra compute)
plus a cheap exe-exists check.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import model_router as MR


def _reset():
    MR._GEMINI_HEALTH["last_ok_ts"] = 0.0
    MR._GEMINI_HEALTH["last_fail_ts"] = 0.0
    MR._GEMINI_HEALTH["last_err"] = ""


def test_no_dispatch_is_unknown_not_alarm():
    _reset()
    h = MR.gemini_backend_health()
    assert h["ok"] is None and h["exe_exists"] is True
    print("PASS test_no_dispatch_is_unknown_not_alarm")


def test_success_then_health_ok():
    _reset()
    MR._record_gemini_outcome(True)
    h = MR.gemini_backend_health()
    assert h["ok"] is True
    print("PASS test_success_then_health_ok")


def test_latest_failure_flips_unhealthy():
    _reset()
    MR._record_gemini_outcome(True)
    MR._GEMINI_HEALTH["last_fail_ts"] = MR._GEMINI_HEALTH["last_ok_ts"] + 1
    MR._GEMINI_HEALTH["last_err"] = "polling timeout"
    h = MR.gemini_backend_health()
    assert h["ok"] is False and "polling timeout" in h["reason"]
    print("PASS test_latest_failure_flips_unhealthy")


def test_recovery_success_after_failure_is_ok():
    _reset()
    MR._GEMINI_HEALTH["last_fail_ts"] = 100.0
    MR._record_gemini_outcome(True)   # success now > fail -> healthy again
    h = MR.gemini_backend_health()
    assert h["ok"] is True
    print("PASS test_recovery_success_after_failure_is_ok")


def test_missing_exe_is_unhealthy(monkeypatch=None):
    _reset()
    MR._record_gemini_outcome(True)   # even with a recent success...
    saved = os.path.exists
    try:
        os.path.exists = lambda p: False   # ...a missing exe means it can't run
        h = MR.gemini_backend_health()
    finally:
        os.path.exists = saved
    assert h["ok"] is False and h["exe_exists"] is False
    print("PASS test_missing_exe_is_unhealthy")


def test_exe_resolver_returns_a_path():
    assert MR._antigravity_exe_path()   # non-empty (existing or last fallback)
    print("PASS test_exe_resolver_returns_a_path")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
