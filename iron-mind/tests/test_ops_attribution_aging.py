"""Ops self-reporting scorecard (#3, 2026-07-02): aging buckets + drift + self-alert.
The 'system surfaces its own leaks' layer — invoices/quotes rotting past 30 days,
DSO creep, and collection drift vs the last run, so cash doesn't depend on Alex
catching it by hand."""
from __future__ import annotations
from datetime import datetime, timezone, timedelta
import iron_mind_ops_attribution as A


def _row(days_ago):
    return {"created_at": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()}


def test_aging_buckets():
    rows = [_row(3), _row(10), _row(20), _row(45), _row(70), _row(70)]
    ag = A._aging(rows)
    assert ag["buckets"] == {"d0_7": 1, "d8_14": 1, "d15_30": 1, "d31_60": 1, "d60_plus": 2}
    assert ag["aged_31plus"] == 3 and ag["oldest_days"] >= 69


def test_aging_tolerates_junk_dates():
    ag = A._aging([{"created_at": None}, {"created_at": "not-a-date"}, _row(40)])
    assert ag["aged_31plus"] == 1


def _stub_io(monkeypatch):
    # run_ops_attribution_scoring does `import os, json` locally -> patch the real
    # modules so the persisted-snapshot file I/O never touches the live data dir.
    import os as _os, json as _json, builtins, io
    monkeypatch.setattr(_os, "makedirs", lambda *a, **k: None)
    monkeypatch.setattr(_json, "load", lambda *a, **k: {})    # no prior -> no drift alerts
    monkeypatch.setattr(_json, "dump", lambda *a, **k: None)
    monkeypatch.setattr(builtins, "open", lambda *a, **k: io.StringIO())


def test_scoring_alerts_on_aged_invoices(monkeypatch):
    # 19 aged-31+ invoices + AR slipping -> pings; estimate aging is DATA ONLY (Alex:
    # no estimate follow-up) so it must NEVER appear in the alert.
    monkeypatch.setattr(A, "ops_attribution", lambda *a, **k: {
        "ok": True, "summary": "x",
        "estimates": {"won": 9, "lost": 7, "approval_rate_of_decided": 0.56,
                      "open_aging": {"aged_31plus": 4, "oldest_days": 89}},
        "invoices": {"paid": 20, "open": 24, "collection_rate": 0.46, "avg_days_to_pay": 24,
                     "open_aging": {"aged_31plus": 19, "oldest_days": 82}}})
    _stub_io(monkeypatch)
    pinged = []
    import sys, types
    monkeypatch.setitem(sys.modules, "iron_mind_v6",
                        types.SimpleNamespace(tg_send=lambda msg, tag=None: pinged.append(msg)))
    r = A.run_ops_attribution_scoring()
    # a real AR-slip alert is a BUSINESS signal (ok:True + alerted), NOT a code error — Alex
    # is pinged once, and the scheduler must NOT re-surface it as a system [ERROR] (2026-07-02).
    assert r["ok"] is True and r.get("alerted") is True and pinged
    msg = pinged[0]
    assert "aged 31+ days" in msg and "AR is slipping" in msg
    assert "estimate" not in msg.lower() and "quote" not in msg.lower(),         "no estimate follow-up: aged quotes must never trigger a ping"


def test_scoring_silent_when_healthy(monkeypatch):
    monkeypatch.setattr(A, "ops_attribution", lambda *a, **k: {
        "ok": True, "summary": "healthy",
        "estimates": {"won": 9, "lost": 2, "approval_rate_of_decided": 0.82,
                      "open_aging": {"aged_31plus": 0, "oldest_days": 5}},
        "invoices": {"paid": 40, "open": 4, "collection_rate": 0.91, "avg_days_to_pay": 12,
                     "open_aging": {"aged_31plus": 0, "oldest_days": 6}}})
    _stub_io(monkeypatch)
    r = A.run_ops_attribution_scoring()
    assert r["ok"] is True and "healthy" in r["summary"]
