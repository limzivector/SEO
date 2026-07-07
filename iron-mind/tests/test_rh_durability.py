"""2026-06-19 — Robinhood session durability: never need a manual re-auth again.

Root cause of the tax-lot tool failing: RH_TOTP_SECRET absent -> when the stored
session expired, robin_stocks couldn't auto-MFA, so re-login needed a phone tap and
failed autonomously. The durable fix: secrets.local.json is read for the TOTP seed,
rh_login(force=True) re-establishes a dead session, the data path SELF-HEALS (force
re-login + retry once on an auth failure), a keep-alive renews proactively, and the
health surface flags the one-time human step (the TOTP seed).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_robinhood as R


class _FakeRH:
    """Minimal robin_stocks stand-in. alive toggles whether the session is live;
    login() flips it True (simulates a successful auto-MFA login)."""
    def __init__(self, alive=True, login_ok=True):
        self._alive = alive
        self._login_ok = login_ok
        self.login_calls = 0

        class _Prof:
            def load_account_profile(_s):
                if not self._alive:
                    raise Exception("not logged in")
                return {"account": "x"}
        class _Auth:
            def logout(_s):
                self._alive = False
        class _Orders:
            def get_all_stock_orders(_s):
                if not self._alive:
                    raise Exception("get_all_stock_orders can only be called when logged in")
                return [{"id": "o1"}]
        self.profiles = _Prof()
        self.authentication = _Auth()
        self.orders = _Orders()

    def login(self, **kw):
        self.login_calls += 1
        if self._login_ok:
            self._alive = True
            return {"access_token": "tok"}
        return None


def _wire(monkeypatch, rh, creds=True, totp=True):
    monkeypatch.setattr(R, "_lazy_import_robin_stocks", lambda: rh)
    monkeypatch.setattr(R, "rh_credentials_present", lambda: creds)
    monkeypatch.setattr(R, "RH_TOTP_SECRET", "BASE32SEED" if totp else "")
    monkeypatch.setattr(R, "_logged_in", False, raising=False)
    monkeypatch.setattr(R, "_compute_totp_code", lambda s: "123456")


# ── secrets.local.json is read ────────────────────────────────────────────────────
def test_load_env_reads_secrets_json(monkeypatch):
    monkeypatch.setattr(R, "_secrets_cache", {"RH_TOTP_SECRET": "FROMSECRETS"})
    monkeypatch.delenv("RH_TOTP_SECRET", raising=False)
    assert R._load_env_value("RH_TOTP_SECRET") == "FROMSECRETS"


# ── health surface flags the one-time human step ──────────────────────────────────
def test_health_no_totp_is_not_degraded(monkeypatch):
    # Without TOTP the session is NOT degraded -- the refresh token + screenshot
    # fallback cover it. Live session -> healthy; lapsed -> reauth_pending, never an alarm.
    rh = _FakeRH(alive=True)
    _wire(monkeypatch, rh, creds=True, totp=False)
    monkeypatch.setattr(R, "_logged_in", True, raising=False)
    h = R.rh_session_health()
    assert h["status"] == "healthy" and h["totp_configured"] is False
    assert "no totp needed" in h["note"].lower()


def test_health_lapsed_session_recovers_via_refresh(monkeypatch):
    rh = _FakeRH(alive=False)
    _wire(monkeypatch, rh, creds=True, totp=False)
    h = R.rh_session_health()
    assert h["status"] == "reauth_pending"
    assert "refresh token" in h["note"].lower()


def test_health_no_credentials(monkeypatch):
    _wire(monkeypatch, _FakeRH(), creds=False, totp=False)
    assert R.rh_session_health()["status"] == "no_credentials"


# ── force re-login re-establishes a dead session ──────────────────────────────────
def test_force_relogin(monkeypatch):
    rh = _FakeRH(alive=False, login_ok=True)
    _wire(monkeypatch, rh)
    r = R.rh_login(force=True)
    assert r["ok"] and r["authenticated"] and rh.login_calls == 1


# ── the data path SELF-HEALS on an auth failure ───────────────────────────────────
def test_orders_self_heal_on_dead_session(monkeypatch, tmp_path):
    # session is dead; first fetch raises, force-relogin revives it, retry succeeds
    rh = _FakeRH(alive=False, login_ok=True)
    _wire(monkeypatch, rh)
    monkeypatch.setattr(R, "_logged_in", True, raising=False)  # stale belief -> rh_login short-circuits
    monkeypatch.setattr(R, "_orders_cache", {"ts": 0, "data": None}, raising=False)
    monkeypatch.setattr(R, "_ORDERS_DISK_CACHE", tmp_path / "nope.json", raising=False)
    orders = R._get_all_orders_cached(force=True)
    assert orders == [{"id": "o1"}]
    assert rh.login_calls >= 1  # it forced a re-login to recover


def test_orders_self_heal_gives_up_gracefully(monkeypatch, tmp_path):
    # session dead AND re-login fails -> return cached/empty, never raise
    rh = _FakeRH(alive=False, login_ok=False)
    _wire(monkeypatch, rh)
    monkeypatch.setattr(R, "_logged_in", True, raising=False)
    monkeypatch.setattr(R, "_orders_cache", {"ts": 0, "data": None}, raising=False)
    monkeypatch.setattr(R, "_ORDERS_DISK_CACHE", tmp_path / "nope.json", raising=False)
    assert R._get_all_orders_cached(force=True) == []  # graceful, no exception


# ── keep-alive ────────────────────────────────────────────────────────────────────
def test_keepalive_relogins_dead_session(monkeypatch):
    rh = _FakeRH(alive=False, login_ok=True)
    _wire(monkeypatch, rh)
    r = R.rh_session_keepalive()
    assert r["ok"] and r["action"] == "relogin_ok"


def test_position_lots_browser_fallback_when_api_down(monkeypatch):
    # API session dead + can't re-login -> the tool must NOT dead-end; it directs the
    # agent to read the lots from the always-logged-in desktop RH via screenshot.
    monkeypatch.setattr(R, "rh_login", lambda *a, **k: {"ok": False, "message": "session expired"})
    r = R.rh_position_lots("MELI")
    assert r["ok"] is False
    assert r["browser_fallback"] is True
    assert "screenshot" in r["fallback_hint"].lower() and "MELI" in r["fallback_hint"]


def test_keepalive_noop_when_alive(monkeypatch):
    rh = _FakeRH(alive=True, login_ok=True)
    _wire(monkeypatch, rh)
    monkeypatch.setattr(R, "_logged_in", True, raising=False)
    r = R.rh_session_keepalive()
    assert r["action"] == "alive" and rh.login_calls == 0


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
