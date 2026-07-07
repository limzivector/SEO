"""2026-06-16 — a dead/expired Robinhood session must not block a turn ~60s on a
doomed re-login (device-approval 429). _sync_portfolio_from_rh now fail-fasts: after
a failure it uses the cache for 15 min before re-attempting; a success clears it.
Root fix for live staying live is RH_TOTP_SECRET in .env (auto re-login); this is
the defense so a down session never eats the audit's latency.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pytest

import iron_mind_wealth as W


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """ISOLATE from real state: _sync_portfolio_from_rh WRITES PORTFOLIO_F on a
    successful sync -- a test must NEVER touch the live data/portfolio.json (a prior
    version of this test corrupted the live book down to its fake's single ticker).
    Redirect the file to a tmp path, stub the network price overlay, and reset the
    module-global cooldown timestamp so nothing leaks."""
    monkeypatch.setattr(W, "PORTFOLIO_F", str(tmp_path / "portfolio.json"))
    # also isolate the OAuth cache to a NON-existent tmp path so the robin_stocks
    # fallback path (what these tests exercise) is actually reached -- otherwise the
    # live oauth_holdings.json short-circuits the sync (OAuth is now source of truth).
    monkeypatch.setattr(W, "OAUTH_HOLDINGS_F", str(tmp_path / "oauth_holdings.json"))
    if hasattr(W, "_finviz_bulk_prices"):
        monkeypatch.setattr(W, "_finviz_bulk_prices", lambda tickers: {})
    W._RH_SYNC_FAIL_TS = 0.0
    # reset the 10s sync-dedup cache too -- else a PRIOR test file's recent successful
    # sync is reused (line ~428) and the fake robin_stocks is never called -> flaky
    # cross-file failure depending on test order / live OAuth cache freshness.
    if hasattr(W, "_LAST_SYNC_TS"):
        W._LAST_SYNC_TS = 0.0
    if hasattr(W, "_LAST_SYNC_RESULT"):
        W._LAST_SYNC_RESULT = None
    yield
    W._RH_SYNC_FAIL_TS = 0.0


class _FakeRH:
    def __init__(self, fail=True):
        self.calls = 0
        self.fail = fail

    def rh_credentials_present(self):
        return True

    def rh_holdings(self):
        self.calls += 1
        if self.fail:
            return {"ok": False, "error": "session expired"}
        return {"ok": True, "holdings": {"NVDA": {
            "shares": 1, "equity": 100.0, "avg_buy_price": 90.0,
            "accounts": [{"type": "individual", "shares": 1}]}}}


def _install(monkeypatch, fake):
    import types
    mod = types.SimpleNamespace(rh_credentials_present=fake.rh_credentials_present,
                                rh_holdings=fake.rh_holdings)
    monkeypatch.setitem(sys.modules, "iron_mind_robinhood", mod)
    W._RH_SYNC_FAIL_TS = 0.0   # reset between tests


def test_failure_then_cooldown_skips_relogin(monkeypatch):
    fake = _FakeRH(fail=True)
    _install(monkeypatch, fake)
    r1 = W._sync_portfolio_from_rh()
    assert r1["ok"] is False and fake.calls == 1
    # second call within cooldown must NOT hit RH again (no 60s re-login)
    r2 = W._sync_portfolio_from_rh()
    assert r2.get("reason") == "rh_recent_fail_cooldown" and fake.calls == 1


def test_cooldown_expires_allows_retry(monkeypatch):
    fake = _FakeRH(fail=True)
    _install(monkeypatch, fake)
    W._sync_portfolio_from_rh()
    assert fake.calls == 1
    # simulate the cooldown elapsing
    W._RH_SYNC_FAIL_TS = W._RH_SYNC_FAIL_TS - (W._RH_SYNC_FAIL_COOLDOWN + 1)
    W._sync_portfolio_from_rh()
    assert fake.calls == 2   # re-attempted after cooldown


def test_success_clears_cooldown(monkeypatch):
    fake = _FakeRH(fail=False)
    _install(monkeypatch, fake)
    r = W._sync_portfolio_from_rh()
    assert r.get("ok") and W._RH_SYNC_FAIL_TS == 0.0   # cleared on success


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
