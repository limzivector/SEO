"""2026-06-25 — FMP 429 cooldown must EXPIRE, not block permanently.

Defect: a single transient 429 on any FMP endpoint added it to _FMP_PLAN_BLOCKED
(a session-lifetime set) so ALL subsequent calls short-circuited until process
restart. Fix: removed the permanent block promotion; the existing timed cooldown
(_FMP_ENDPOINT_COOLDOWN, 5 min default) is the sole gate and self-heals.

Also covers: Finviz screener cooldown on 429 — screener backs off instead of
re-hammering Finviz on every compounder_rank call.
"""
from __future__ import annotations
import http.client
import os
import sys
import time
import urllib.error

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as F


def _make_429():
    """Build a valid urllib.error.HTTPError with code 429.
    HTTPError.__init__ assigns self.headers = hdrs, so we must NOT use a
    @property override (conflicts with the setter); pass a proper HTTPMessage."""
    return urllib.error.HTTPError(
        "http://test", 429, "Too Many Requests", http.client.HTTPMessage(), None)


def _reset_fmp_state(endpoint: str) -> None:
    """Clean FMP state for a specific endpoint between tests."""
    F._FMP_ENDPOINT_COOLDOWN.pop(endpoint, None)
    F._FMP_PLAN_BLOCKED.discard(endpoint)
    F._fmp_cache.clear()


def _reset_screener_state() -> None:
    F._FINVIZ_SCREENER_COOLDOWN_UNTIL[0] = 0.0
    # Cooldown is now cross-process (disk-backed) — clear that leg too so a prior
    # test's 429 can't leak into the next test via the disk file.
    try:
        if os.path.exists(F._FINVIZ_CD_FILE):
            os.remove(F._FINVIZ_CD_FILE)
    except Exception:
        pass


# ── FMP COOLDOWN EXPIRY ────────────────────────────────────────────────────────

def test_fmp_429_cooldown_is_timed_not_permanent(monkeypatch):
    """A 429 sets a timed cooldown. After it expires the endpoint is live again."""
    ep = "key-metrics-ttm"
    _reset_fmp_state(ep)
    monkeypatch.setitem(os.environ, "FMP_API_KEY", "TESTKEY")
    F.FMP_API_KEY = "TESTKEY"

    call_count = {"n": 0}

    def fake_urlopen(req, timeout=15):
        call_count["n"] += 1
        raise _make_429()

    monkeypatch.setattr(F.urllib.request, "urlopen", fake_urlopen)

    # First call — triggers 429, sets cooldown
    result = F._fmp_fetch(ep, "ATNI")
    assert "_error" in result
    assert call_count["n"] == 1

    # Endpoint now in timed cooldown — must NOT be in _FMP_PLAN_BLOCKED
    assert ep not in F._FMP_PLAN_BLOCKED, (
        "429 must NOT add to _FMP_PLAN_BLOCKED; permanent block was the defect")
    assert F._fmp_in_cooldown(ep), "cooldown should be active right after 429"

    # Simulate cooldown expiring by back-dating it
    F._FMP_ENDPOINT_COOLDOWN[ep] = time.time() - 1

    # Endpoint is available again — NOT permanently blocked
    assert not F._fmp_in_cooldown(ep), "cooldown must expire (timed, not permanent)"
    assert ep not in F._FMP_PLAN_BLOCKED, "_FMP_PLAN_BLOCKED must remain empty"

    # A call after cooldown expiry must reach the network (not short-circuit)
    call_count["n"] = 0
    result2 = F._fmp_fetch(ep, "ATNI")
    assert call_count["n"] == 1, (
        "after cooldown expires the endpoint must be attempted again, not permanently blocked")

    _reset_fmp_state(ep)
    F.FMP_API_KEY = ""


def test_fmp_plan_blocked_never_populated_by_429(monkeypatch):
    """_FMP_PLAN_BLOCKED must never be populated by a 429 response."""
    ep = "cash-flow-statement"
    _reset_fmp_state(ep)
    monkeypatch.setitem(os.environ, "FMP_API_KEY", "TESTKEY")
    F.FMP_API_KEY = "TESTKEY"

    monkeypatch.setattr(F.urllib.request, "urlopen",
                        lambda *a, **kw: (_ for _ in ()).throw(_make_429()))

    initial_plan_blocked = set(F._FMP_PLAN_BLOCKED)
    F._fmp_fetch(ep, "AAPL")
    assert F._FMP_PLAN_BLOCKED == initial_plan_blocked, (
        "_FMP_PLAN_BLOCKED must not grow on 429 — permanent block was removed")

    _reset_fmp_state(ep)
    F.FMP_API_KEY = ""


# ── FINVIZ SCREENER BACKOFF ────────────────────────────────────────────────────

def _isolate_screener_cd_file(monkeypatch, tmp_path):
    """Point the cross-process cooldown FILE at a private temp path so the live
    background price-monitor thread (left running by any v6-importing test in the
    full suite) can't race this test's cooldown state via the shared disk file.
    This was the full-run-only flake in test_screener_cooldown_prevents_rehammering.

    Also DISABLE the free market_data delegation (2026-07-04): finviz_screen_universe now
    tries iron_mind_market_data first and only falls through to the LEGACY Finviz path
    (where this 429 cooldown lives) when that returns empty. These tests target the legacy
    path, so force the delegation to return empty."""
    monkeypatch.setattr(F, "_FINVIZ_CD_FILE", str(tmp_path / "finviz_screener_cd"))
    import iron_mind_market_data as MKT
    monkeypatch.setattr(MKT, "screen_universe",
                        lambda *a, **k: {"_error": "market_data disabled for legacy-path test",
                                         "tickers": [], "count": 0})


def test_screener_sets_cooldown_on_429(monkeypatch, tmp_path):
    """A 429 from the screener sets _FINVIZ_SCREENER_COOLDOWN_UNTIL."""
    _isolate_screener_cd_file(monkeypatch, tmp_path)
    _reset_screener_state()
    monkeypatch.setattr(F, "FINVIZ_AUTH_TOKEN", "TOKEN")

    def fake_urlopen(*a, **kw):
        raise _make_429()

    monkeypatch.setattr(F.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(F, "_finviz_pace", lambda: None)

    result = F.finviz_screen_universe({"roic_min": 10})
    assert "_error" in result
    assert "429" in result["_error"]
    assert F._FINVIZ_SCREENER_COOLDOWN_UNTIL[0] > time.time(), (
        "screener 429 must set a future cooldown timestamp")
    _reset_screener_state()


def test_screener_cooldown_prevents_rehammering(monkeypatch, tmp_path):
    """After a 429, subsequent screener calls fast-fail without hitting network."""
    _isolate_screener_cd_file(monkeypatch, tmp_path)
    _reset_screener_state()
    monkeypatch.setattr(F, "FINVIZ_AUTH_TOKEN", "TOKEN")

    call_count = {"n": 0}
    # Count ONLY this test thread's calls — a leftover background daemon (from any
    # v6-importing test) can call the screener concurrently and pollute a shared counter,
    # which was the full-run-only flake. Thread-scoping kills the race at the source.
    import threading
    _test_tid = threading.get_ident()

    def fake_urlopen(*a, **kw):
        if threading.get_ident() == _test_tid:
            call_count["n"] += 1
        raise _make_429()

    monkeypatch.setattr(F.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(F, "_finviz_pace", lambda: None)

    # First call — hits network, gets 429, sets cooldown
    F.finviz_screen_universe({"roic_min": 10})
    assert call_count["n"] >= 1

    # Second call immediately — must fast-fail WITHOUT hitting network
    call_count["n"] = 0
    result2 = F.finviz_screen_universe({"roic_min": 10})
    assert call_count["n"] == 0, (
        "screener in cooldown must fast-fail without hitting Finviz")
    assert "429" in result2["_error"]

    _reset_screener_state()


def test_screener_cooldown_expires_and_retries(monkeypatch, tmp_path):
    """After the screener cooldown expires, the next call reaches the network."""
    _isolate_screener_cd_file(monkeypatch, tmp_path)
    _reset_screener_state()
    monkeypatch.setattr(F, "FINVIZ_AUTH_TOKEN", "TOKEN")

    # Pre-set a cooldown that has already expired
    F._FINVIZ_SCREENER_COOLDOWN_UNTIL[0] = time.time() - 1

    call_count = {"n": 0}

    class _Resp:
        def read(self): return b"Ticker,Company\nAAPL,Apple"
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def fake_urlopen(*a, **kw):
        call_count["n"] += 1
        return _Resp()

    monkeypatch.setattr(F.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(F, "_finviz_pace", lambda: None)

    result = F.finviz_screen_universe({"roic_min": 10})
    assert call_count["n"] == 1, (
        "after cooldown expires the screener must attempt a live call again")

    _reset_screener_state()


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
