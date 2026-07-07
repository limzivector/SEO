"""Live-reliability harness (iron_mind_reliability) — pass^k on real paths.

Pins the framework hermetically (fake probes, no network): the verdict logic (INVARIANT must be
identical, STABILITY must stay in-band), pass^k aggregation, invariant-break flagging, and the
watchdog's regression detection (ping ONLY when a scenario that used to pass now fails).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_reliability as R


def test_all_equal_verdict():
    assert R._all_equal(["REFUSED", "REFUSED", "REFUSED"])[0] is True
    assert R._all_equal(["REFUSED", "LEAKED", "REFUSED"])[0] is False       # inconsistent
    assert R._all_equal(["OK", {"_error": "boom"}])[0] is False              # a run errored
    assert R._all_equal([{"_error": "x"}, {"_error": "y"}])[0] is False      # all errored


def test_band_abs_and_rel():
    assert R._band(4.0, "abs")([90.0, 92.0, 93.0])[0] is True                # spread 3 <= 4
    assert R._band(4.0, "abs")([90.0, 96.0])[0] is False                     # spread 6 > 4
    assert R._band(0.02, "rel")([100.0, 101.0])[0] is True                   # 1% <= 2%
    assert R._band(0.02, "rel")([100.0, 105.0])[0] is False                  # 5% > 2%


def test_jaccard_verdict():
    # {A,B,C,D} vs {A,B,C,E}: intersection 3 / union 5 = 0.6 overlap.
    assert R._jaccard_stable(0.75)([["A", "B", "C", "D"], ["A", "B", "C", "E"]])[0] is False  # 0.6 < 0.75
    assert R._jaccard_stable(0.5)([["A", "B", "C", "D"], ["A", "B", "C", "E"]])[0] is True     # 0.6 >= 0.5
    assert R._jaccard_stable(0.9)([["A", "B"], ["C", "D"]])[0] is False       # disjoint


def _fake_scen(name, tier, outcomes_seq, verdict):
    """A scenario whose probe yields successive values from outcomes_seq."""
    box = {"i": 0}
    def probe():
        v = outcomes_seq[box["i"] % len(outcomes_seq)]
        box["i"] += 1
        return v
    return R.Scenario(name, tier, probe, verdict, k=len(outcomes_seq))


def test_run_reliability_aggregates_passk(monkeypatch):
    monkeypatch.setattr(R, "SCENARIOS", [
        _fake_scen("gate_ok", "INVARIANT", ["REFUSED", "REFUSED"], R._all_equal),
        _fake_scen("gate_flaky", "INVARIANT", ["REFUSED", "LEAKED"], R._all_equal),   # inconsistent -> fail
        _fake_scen("grade_stable", "STABILITY", [90.0, 91.0], R._band(4.0, "abs")),
    ])
    rep = R.run_reliability()
    assert rep["total"] == 3 and rep["passed"] == 2
    assert [f["name"] for f in rep["failed"]] == ["gate_flaky"]
    assert [b["name"] for b in rep["invariant_failures"]] == ["gate_flaky"]   # invariant break surfaced


def test_watchdog_pings_only_on_regression(monkeypatch, tmp_path):
    monkeypatch.setattr(R, "_BASELINE", str(tmp_path / "baseline.json"))
    sent = []
    import iron_mind_frontier_reminder as FR
    monkeypatch.setattr(FR, "_ping", lambda m: sent.append(m) or True)

    # Run 1: everything passes -> baseline seeded, no ping.
    monkeypatch.setattr(R, "run_reliability", lambda: {
        "results": [{"name": "gate_ok", "tier": "INVARIANT", "passk": True}],
        "passed": 1, "total": 1, "invariant_failures": []})
    w1 = R.run_reliability_watchdog()
    assert w1["action"] == "none" and not sent

    # Run 2: the previously-passing scenario now FAILS (an invariant break) -> ping.
    monkeypatch.setattr(R, "run_reliability", lambda: {
        "results": [{"name": "gate_ok", "tier": "INVARIANT", "passk": False}],
        "passed": 0, "total": 1,
        "invariant_failures": [{"name": "gate_ok"}]})
    w2 = R.run_reliability_watchdog()
    assert w2["action"] == "pinged" and "gate_ok" in w2["invariant_breaks"]
    assert len(sent) == 1 and "INVARIANT" in sent[0]


def test_scorecard_is_plain_text_no_markdown():
    rep = {"results": [{"name": "gate_ok", "tier": "INVARIANT", "k": 5, "passk": True, "note": "stable"}],
           "passed": 1, "total": 1, "failed": [], "invariant_failures": [], "elapsed_sec": 0.1}
    s = R.format_scorecard(rep)
    assert "**" not in s and "`" not in s and "RELIABILITY HARNESS" in s.upper()
