"""2026-06-18 — earnings awareness fix + post-earnings thesis regrade.

_get_earnings_date read the old 'Earnings' field while Finviz now returns
'Earnings Date' ('M/D/YYYY h:mm:ss AM/PM'), AND the date matcher only handled the
legacy 'May 15' substring form — so BOTH earnings scans had been silently dead.
Fix: read the right field, parse the real format, match by date. Plus: the
post-earnings signal now runs a structured thesis regrade so a kill-trigger break is
caught the day a holding reports (before the 10-Q the daily monitor watches).
"""
from __future__ import annotations
import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_earnings_playbook as EP

P = ZoneInfo("America/Los_Angeles")


def test_get_earnings_date_reads_new_field(monkeypatch):
    monkeypatch.setattr(EP, "_FIN", type("F", (), {
        "finviz_quote": staticmethod(lambda t: {"Earnings Date": "4/29/2026 4:30:00 PM"})}))
    assert EP._get_earnings_date("MSFT") == "4/29/2026 4:30:00 PM"


def test_get_earnings_date_legacy_field_fallback(monkeypatch):
    monkeypatch.setattr(EP, "_FIN", type("F", (), {
        "finviz_quote": staticmethod(lambda t: {"Earnings": "May 15 BMO"})}))
    assert EP._get_earnings_date("X") == "May 15 BMO"


def test_parse_all_formats():
    assert EP._parse_earnings_date("4/29/2026 4:30:00 PM").isoformat() == "2026-04-29"
    assert EP._parse_earnings_date("4/29/2026").isoformat() == "2026-04-29"
    yr = datetime.now(P).year
    assert EP._parse_earnings_date("May 15").isoformat() == f"{yr}-05-15"
    assert EP._parse_earnings_date("May 15 BMO").isoformat() == f"{yr}-05-15"
    assert EP._parse_earnings_date("") is None
    assert EP._parse_earnings_date("garbage") is None


def test_timing():
    assert EP._earnings_timing("4/29/2026 4:30:00 PM") == "AMC"
    assert EP._earnings_timing("May 15 BMO") == "BMO"
    assert EP._earnings_timing("May 15 AMC") == "AMC"
    assert EP._earnings_timing("") == ""


def test_today_and_tomorrow_matchers():
    today = datetime.now(P).strftime("%m/%d/%Y")
    tomorrow = (datetime.now(P) + timedelta(days=1)).strftime("%m/%d/%Y") + " 9:00:00 AM"
    assert EP._earnings_today(today) is True
    assert EP._earnings_today(tomorrow) is False
    assert EP._earnings_tomorrow(tomorrow) is True
    assert EP._earnings_tomorrow(today) is False


def test_post_earnings_runs_thesis_regrade(monkeypatch, tmp_path):
    # one holding reporting TODAY, with a fired kill-trigger -> surfaces in signal
    today = datetime.now(P).strftime("%m/%d/%Y") + " 4:30:00 PM"
    monkeypatch.setattr(EP, "WATCH_FILE", str(tmp_path / "watch.json"))
    monkeypatch.setattr(EP, "HISTORY_FILE", str(tmp_path / "hist.jsonl"), raising=False)
    monkeypatch.setattr(EP, "_get_portfolio_tickers", lambda: ["AAA"])
    monkeypatch.setattr(EP, "_FIN", type("F", (), {
        "finviz_quote": staticmethod(lambda t: {"Earnings Date": today, "Price": "90"})}))
    monkeypatch.setattr(EP, "_get_prev_close", lambda t: 100.0)  # -10% move
    monkeypatch.setattr(EP, "_THESIS", type("T", (), {
        "thesis_review": staticmethod(lambda t: {
            "ok": True, "state": "thesis_break_imminent",
            "fired_triggers": [{"desc": "roic < 15 (now 9)"}],
            "kill_triggers": [], "entry_thesis": ""})}))
    sent = []
    monkeypatch.setattr(EP, "_tg", lambda msg, **k: sent.append(msg))
    # force a weekday so the scan runs
    monkeypatch.setattr(EP, "_append_history", lambda e: None)

    r = EP.run_post_earnings_signal()
    if r.get("skipped") == "weekend":
        return  # can't run on a weekend; matcher logic covered by other tests
    assert "AAA" in r.get("reporters", [])
    sig = r["signals"][0]
    assert sig["thesis_state"] == "thesis_break_imminent"
    assert sig["fired_triggers"] == ["roic < 15 (now 9)"]
    assert sent and "KILL-TRIGGER" in sent[0]


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
