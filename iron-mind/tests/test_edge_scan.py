"""2026-06-18 -- the EDGE-SCAN hybrid (Law 17): the structural small-account edge.

"Research the edge" used to free-style a 25-min web grind and WEDGE at the wall. Now
code runs the Law-17 screens (13F whale consensus + opportunistic insider clusters)
in ~2 min and the brain RANKS real candidates. These pin the intent routing + the
code-scan seeding (the screens are mocked; the live tools are timed separately).
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as T


def test_edge_intent_routes():
    for q in ("go with the edge", "research the edge and update Iron Mind",
              "find me special situations", "any insider clusters or 13F whale buys",
              "where is the edge", "hunt for new setups", "microcap edge plays"):
        assert T._is_edge_research(q) is True, q


def test_non_edge_intent_does_not_route():
    for q in ("should I sell MU", "audit my book", "grade NVDA",
              "should I buy more NVDA", "how are you"):
        assert T._is_edge_research(q) is False, q


def _stub_empty_cache(monkeypatch):
    """No wide-discovery cache -> _scan_edge exercises the live whale-screen
    supplement path in isolation."""
    import iron_mind_edge_engine as EE
    monkeypatch.setattr(EE, "load_edge_candidates",
                        lambda **k: {"ok": False, "fresh": False, "candidates": []})


def test_scan_edge_gathers_and_seeds(monkeypatch):
    _stub_empty_cache(monkeypatch)
    import iron_mind_sec as S
    monkeypatch.setattr(S, "whale_watchlist_candidates", lambda **k: {
        "candidates": [{"ticker": "CPNG", "value_usd": 8e8, "whales": 3},
                       {"ticker": "RKLB", "value_usd": 2e8, "whales": 2}],
        "errors": [], "whale_count": 12})
    monkeypatch.setattr(S, "whale_delta", lambda **k: {
        "consensus_adds": [{"ticker": "CPNG", "added_by": 3}], "consensus_exits": []})
    monkeypatch.setattr(S, "opportunistic_insider_screen", lambda tk, **k: {
        "scanned": len(tk), "candidates": [{"ticker": "CPNG", "buy_value": 250000,
                                            "officers": 2, "opportunistic": True}], "hits": []})
    res = T._scan_edge()
    assert res is not None
    seed_calls, block = res
    names = {c["name"] for c in seed_calls}
    assert {"whale_watchlist_candidates", "whale_delta", "opportunistic_insider_screen"} <= names
    # the strongest signal (CPNG: whale consensus + insider cluster) is in the block
    assert "CPNG" in block and "WHALE" in block and "INSIDER" in block


def test_scan_edge_none_when_screens_empty(monkeypatch):
    _stub_empty_cache(monkeypatch)
    import iron_mind_sec as S
    monkeypatch.setattr(S, "whale_watchlist_candidates", lambda **k: {"candidates": []})
    monkeypatch.setattr(S, "whale_delta", lambda **k: {"consensus_adds": []})
    # no cache, no whale tickers -> insider screen not run; nothing to show -> None
    res = T._scan_edge()
    assert res is None


def test_scan_edge_leads_with_discovery_cache(monkeypatch):
    """When the wide-discovery cache has candidates, the live edge-scan leads with
    that field and SKIPS the slow live insider re-screen (cache already carries it)."""
    import iron_mind_edge_engine as EE
    import iron_mind_sec as S
    monkeypatch.setattr(EE, "load_edge_candidates", lambda **k: {
        "ok": True, "fresh": True, "age_hours": 3.0,
        "candidates": [
            {"ticker": "WING", "edge_score": 70.0,
             "edge_reasons": ["CONFLUENCE: insider + whale", "insider CLUSTER buy (3 insiders)"]},
            {"ticker": "POOL", "edge_score": 24.0, "edge_reasons": ["3-whale 13F consensus"]},
        ]})
    monkeypatch.setattr(S, "whale_watchlist_candidates", lambda **k: {"candidates": []})
    monkeypatch.setattr(S, "whale_delta", lambda **k: {"consensus_adds": []})
    # If the live insider screen were called it would raise -> proves it's skipped.
    def _boom(*a, **k):
        raise AssertionError("live insider screen must be skipped when cache is present")
    monkeypatch.setattr(S, "opportunistic_insider_screen", _boom)
    res = T._scan_edge()
    assert res is not None
    seed_calls, block = res
    assert any(c["name"] == "edge_discovery_cache" for c in seed_calls)
    assert "WING" in block and "WIDE EDGE FIELD" in block


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
