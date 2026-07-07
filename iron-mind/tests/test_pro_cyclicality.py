"""pro_cyclicality_report — the Forge's self-audit: does the grade BUY STRENGTH?
Locks the direction logic (upgrades-near-highs => leak) and the insufficient-data gate.
Pure: stubs the snapshot log, no network.
"""
from __future__ import annotations
import iron_mind_grade_tracker as GT


def _entry(tk, ts, comp, pct):
    return {"ticker": tk, "ts": ts, "composite": comp, "px_pctile_52w": pct}


def test_pro_cyclical_leak_detected(monkeypatch):
    # Every upgrade happens when price is near the 52w HIGH -> leak.
    log = []
    for tk in ("A", "B", "C", "D", "E", "F", "G"):
        log.append(_entry(tk, "2026-01-01", 70, 20))   # base, low in range
        log.append(_entry(tk, "2026-02-01", 85, 92))   # upgraded AFTER it ran (high)
    monkeypatch.setattr(GT, "_load_all", lambda: log)
    r = GT.pro_cyclicality_report()
    assert r["verdict"] == "pro_cyclical_leak"
    assert r["upgrade_median_52w_pctile"] == 92


def test_anti_cyclical(monkeypatch):
    # Upgrades happen when price is near the LOW (cheap) -> anti-cyclical, the good kind.
    log = []
    for tk in ("A", "B", "C", "D", "E", "F", "G"):
        log.append(_entry(tk, "2026-01-01", 70, 80))
        log.append(_entry(tk, "2026-02-01", 85, 15))
    monkeypatch.setattr(GT, "_load_all", lambda: log)
    r = GT.pro_cyclicality_report()
    assert r["verdict"] == "anti_cyclical"


def test_insufficient_data(monkeypatch):
    monkeypatch.setattr(GT, "_load_all", lambda: [
        _entry("A", "2026-01-01", 70, 50), _entry("A", "2026-02-01", 85, 60)])
    r = GT.pro_cyclicality_report()
    assert r["verdict"] == "insufficient_data"


def test_small_moves_ignored(monkeypatch):
    # composite drift < min_move is not a "change" -> not counted.
    log = [_entry("A", "2026-01-01", 80, 50), _entry("A", "2026-02-01", 81, 95)]
    monkeypatch.setattr(GT, "_load_all", lambda: log)
    r = GT.pro_cyclicality_report(min_move=3.0)
    assert r["n_changes"] == 0
