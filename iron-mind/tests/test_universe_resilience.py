"""2026-06-12 -- universe resilience: a Finviz 429 must never collapse the board.

Live failure (the screen Alex ran): Finviz 429'd, compounder_universe fell back
to ~20 ADRs, and compounder_rank reported partial:false off that collapsed
field -- a green 'complete' flag on a degraded board. Two fixes:
  1. The screened universe is CACHED 24h; a transient 429 serves the last good
     field (source=screen_cache, degraded=False) instead of collapsing.
  2. If the live screen fails AND no cache exists, the field is ADRs-only and
     flagged degraded=True / source=adrs_only_degraded; compounder_rank carries
     universe_degraded forward so no caller calls it a complete board.
Network-free: FIN.finviz_screen_universe is mocked.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_compounder as CP


def _rows(tickers):
    return {"tickers": [{"Ticker": t} for t in tickers]}


def test_live_screen_caches_and_marks_clean(monkeypatch, tmp_path):
    monkeypatch.setattr(CP, "_UNIVERSE_CACHE_PATH", str(tmp_path / "universe.json"))
    monkeypatch.setattr(CP.FIN, "finviz_screen_universe",
                        lambda f, max_results=1500: _rows([f"T{i}" for i in range(300)]))
    u = CP.compounder_universe()
    assert u["source"] == "screen_live" and u["degraded"] is False
    assert u["total"] >= 300
    assert os.path.exists(str(tmp_path / "universe.json")), "good universe must be cached"


def test_429_serves_cache_not_collapse(monkeypatch, tmp_path):
    monkeypatch.setattr(CP, "_UNIVERSE_CACHE_PATH", str(tmp_path / "universe.json"))
    # 1) a good screen populates the cache
    monkeypatch.setattr(CP.FIN, "finviz_screen_universe",
                        lambda f, max_results=1500: _rows([f"T{i}" for i in range(300)]))
    CP.compounder_universe()
    # 2) now Finviz 429s -- must serve the cached 300, NOT collapse to ADRs
    monkeypatch.setattr(CP.FIN, "finviz_screen_universe",
                        lambda f, max_results=1500: {"_error": "finviz HTTP 429"})
    u = CP.compounder_universe()
    assert u["source"] == "screen_cache" and u["degraded"] is False, \
        "a transient 429 must serve the last good field, not collapse it"
    assert u["total"] >= 300, "cached universe must be the full field, not 20 ADRs"


def test_429_with_no_cache_is_degraded(monkeypatch, tmp_path):
    monkeypatch.setattr(CP, "_UNIVERSE_CACHE_PATH", str(tmp_path / "nope.json"))
    monkeypatch.setattr(CP.FIN, "finviz_screen_universe",
                        lambda f, max_results=1500: {"_error": "finviz HTTP 429"})
    u = CP.compounder_universe()
    assert u["degraded"] is True and u["source"] == "adrs_only_degraded", \
        "429 with no cache is a genuine degradation and must be flagged"
    assert "_error" in u


def test_stale_cache_not_used(monkeypatch, tmp_path):
    import json
    import time
    p = tmp_path / "universe.json"
    # a 48h-old cache must NOT rescue a 429 (older than the 24h TTL)
    p.write_text(json.dumps({"ts": time.time() - 48 * 3600,
                             "tickers": ["OLD1", "OLD2"], "screen_count": 2}),
                 encoding="utf-8")
    monkeypatch.setattr(CP, "_UNIVERSE_CACHE_PATH", str(p))
    monkeypatch.setattr(CP.FIN, "finviz_screen_universe",
                        lambda f, max_results=1500: {"_error": "finviz HTTP 429"})
    u = CP.compounder_universe()
    assert u["degraded"] is True, "a cache older than the TTL must not mask a degraded field"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
