"""2026-06-12 -- event-driven freshness (filing watcher) pins.

Age-based staleness asks 'how old is this?'; the watcher asks 'did a new
filing just land?' On a new 10-K/10-Q/20-F/40-F for a held name, the facts
cache is busted so the next grade is computed on the NEW numbers, and Alex
is alerted (loudly on a band move). First sighting baselines -- no retro
storm. These pins hold the contract without touching the network.
"""
from __future__ import annotations
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_sec as SEC


class _FakeSub:
    """Stand in for the SEC submissions feed."""
    def __init__(self, mapping):
        self.mapping = mapping   # ticker -> [(form, date), ...]

    def get_json(self, url):
        # url carries CIK; we resolve via the patched _resolve_cik below
        for tk, cik in self._ciks.items():
            if cik in url:
                forms = [f for f, _ in self.mapping[tk]]
                dates = [d for _, d in self.mapping[tk]]
                return {"filings": {"recent": {"form": forms, "filingDate": dates}}}
        return {"_error": "not found"}


def _wire(monkeypatch, tmp_path, mapping):
    ciks = {tk: f"{i:010d}" for i, tk in enumerate(mapping, 1)}
    fake = _FakeSub(mapping)
    fake._ciks = ciks
    monkeypatch.setattr(SEC, "_resolve_cik", lambda t: ciks.get(t.upper()))
    monkeypatch.setattr(SEC, "_sec_get_json", lambda url, **k: fake.get_json(url))
    monkeypatch.setattr(SEC, "FILING_WATCH_PATH", tmp_path / "filing_watch.json")
    busted = []
    monkeypatch.setattr(SEC, "_xbrl_disk_path", lambda cik: tmp_path / f"{cik}.json")
    real_remove = os.remove

    def _spy_remove(p):
        busted.append(str(p))
    monkeypatch.setattr(SEC.os, "remove", _spy_remove)
    monkeypatch.setattr(SEC.os.path, "exists", lambda p: True)
    return busted


def test_first_sighting_baselines_no_alert(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, {"NVDA": [("10-K", "2025-02-26")]})
    r = SEC.check_new_fundamental_filings(["NVDA"])
    assert r["checked"] == 1 and r["new_filings"] == [], \
        "first sighting must baseline, never fire a retro alert"


def test_new_filing_detected_and_cache_busted(monkeypatch, tmp_path):
    busted = _wire(monkeypatch, tmp_path,
                   {"TSM": [("20-F", "2025-04-16")]})
    SEC.check_new_fundamental_filings(["TSM"])              # baseline
    # a newer 20-F lands
    _wire(monkeypatch, tmp_path, {"TSM": [("20-F", "2026-04-15"),
                                           ("20-F", "2025-04-16")]})
    busted = _wire(monkeypatch, tmp_path, {"TSM": [("20-F", "2026-04-15"),
                                                    ("20-F", "2025-04-16")]})
    # re-seed prior state so this run sees the OLD date as baseline
    (tmp_path / "filing_watch.json").write_text(
        json.dumps({"TSM": "2025-04-16"}), encoding="utf-8")
    r = SEC.check_new_fundamental_filings(["TSM"])
    assert any(nf["ticker"] == "TSM" and nf["filed"] == "2026-04-15"
               for nf in r["new_filings"]), r
    assert busted, "a new filing must bust the companyfacts cache unconditionally"


def test_only_fundamental_forms_count(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, {"X": [("10-K", "2025-01-01")]})
    SEC.check_new_fundamental_filings(["X"])               # baseline 10-K
    (tmp_path / "filing_watch.json").write_text(
        json.dumps({"X": "2025-01-01"}), encoding="utf-8")
    # only an 8-K and a Form 4 land afterward -- NOT fundamentals
    _wire(monkeypatch, tmp_path, {"X": [("8-K", "2026-06-01"),
                                         ("4", "2026-06-02"),
                                         ("10-K", "2025-01-01")]})
    (tmp_path / "filing_watch.json").write_text(
        json.dumps({"X": "2025-01-01"}), encoding="utf-8")
    r = SEC.check_new_fundamental_filings(["X"])
    assert r["new_filings"] == [], "8-K / Form 4 must not trigger a fundamentals regrade"


def test_amended_10ka_counts(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, {"Y": [("10-K", "2025-01-01")]})
    SEC.check_new_fundamental_filings(["Y"])
    (tmp_path / "filing_watch.json").write_text(
        json.dumps({"Y": "2025-01-01"}), encoding="utf-8")
    _wire(monkeypatch, tmp_path, {"Y": [("10-K/A", "2026-03-01"),
                                         ("10-K", "2025-01-01")]})
    (tmp_path / "filing_watch.json").write_text(
        json.dumps({"Y": "2025-01-01"}), encoding="utf-8")
    r = SEC.check_new_fundamental_filings(["Y"])
    assert any(nf["form"] == "10-K/A" for nf in r["new_filings"]), \
        "an amended annual (10-K/A) restates the numbers -- must count"


def test_empty_and_garbage_inputs_safe(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path, {})
    assert SEC.check_new_fundamental_filings([])["checked"] == 0
    assert SEC.check_new_fundamental_filings([None, "", "  "])["checked"] == 0


def test_masters_digest_task_registered_and_proposes_not_edits():
    tasks = json.load(open(os.path.join(BASE_DIR, "data", "tasks.json"),
                           encoding="utf-8"))
    md = [t for t in tasks if t["name"] == "masters_doctrine_digest"]
    assert md and md[0]["enabled"], "masters digest must be a live task"
    p = md[0]["prompt"]
    assert "do NOT edit the playbook yourself" in p, \
        "doctrine changes are Alex's to ratify -- the task PROPOSES, never self-edits"
    assert "NO_ACTION" in p, "must stay silent when no new letters this week"
    assert "browse_web" in p, "must use the real browser for primary sources"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
