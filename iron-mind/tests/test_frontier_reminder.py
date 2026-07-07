"""Frontier gap #2 build-reminder — a MONITOR that stays silent until the ledger matures,
then pings Alex ONCE. Pins: date gate, data-maturity gate, single-ping dedup, and that it
NEVER pings on thin data (the whole point — don't build the tuner on noise)."""
from __future__ import annotations
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_frontier_reminder as R


def _mkledgers(tmp, cal_resolved=0, grade_resolved=0):
    os.makedirs(tmp, exist_ok=True)
    with open(os.path.join(tmp, "calibration.jsonl"), "w", encoding="utf-8") as f:
        for i in range(cal_resolved):
            f.write(json.dumps({"id": i, "hit": True}) + "\n")
        f.write(json.dumps({"id": 999}) + "\n")               # one unresolved (no hit/graded)
    with open(os.path.join(tmp, "grade_outcomes.jsonl"), "w", encoding="utf-8") as f:
        for i in range(grade_resolved):
            f.write(json.dumps({"id": i, "scored": True}) + "\n")
        f.write(json.dumps({"id": 999, "scored": False}) + "\n")
    with open(os.path.join(tmp, "attribution.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"id": 1, "scored": True}) + "\n")


def _point_at(monkeypatch, tmp):
    monkeypatch.setattr(R, "_DATA", str(tmp))
    monkeypatch.setattr(R, "_STATE", os.path.join(str(tmp), "state.json"))


def test_silent_before_the_check_window(monkeypatch, tmp_path):
    # Real today (2026-07) is before the 2026-09-15 window -> must be silent regardless of data.
    _point_at(monkeypatch, tmp_path)
    _mkledgers(str(tmp_path), cal_resolved=999, grade_resolved=999)
    sent = []
    monkeypatch.setattr(R, "_ping", lambda m: sent.append(m) or True)
    r = R.run_frontier_gap2_reminder()
    assert r["action"] == "none" and not sent


def test_data_gated_when_thin(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "_EARLIEST_ISO", "2020-01-01")     # pretend past the window
    _point_at(monkeypatch, tmp_path)
    _mkledgers(str(tmp_path), cal_resolved=3, grade_resolved=3)   # thin, like 2026-07-04
    sent = []
    monkeypatch.setattr(R, "_ping", lambda m: sent.append(m) or True)
    r = R.run_frontier_gap2_reminder()
    assert r["action"] == "none" and r["note"] == "still data-gated" and not sent


def test_pings_once_when_matured_then_dedups(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "_EARLIEST_ISO", "2020-01-01")
    _point_at(monkeypatch, tmp_path)
    _mkledgers(str(tmp_path), cal_resolved=60, grade_resolved=60)  # over the _MIN_RESOLVED gate
    sent = []
    monkeypatch.setattr(R, "_ping", lambda m: sent.append(m) or True)
    r1 = R.run_frontier_gap2_reminder()
    assert r1["action"] == "pinged" and len(sent) == 1 and "BUILDABLE" in sent[0]
    r2 = R.run_frontier_gap2_reminder()                       # same run -> already surfaced
    assert r2["action"] == "none" and len(sent) == 1          # never double-pings


def test_resolved_counts_ignores_unresolved(monkeypatch, tmp_path):
    _point_at(monkeypatch, tmp_path)
    _mkledgers(str(tmp_path), cal_resolved=5, grade_resolved=7)
    c = R.resolved_counts()
    assert c["calibration"] == 5 and c["grade_outcomes"] == 7   # the trailing unresolved rows excluded
