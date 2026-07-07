"""2026-06-18 — Edge Discovery Engine (Law 17, feature #1 of the big build).

The wide off-path hunt: opportunistic insider clusters across a quality small/mid-cap
universe + 13F whale consensus -> ranked candidate cache the live edge-scan reads.
These tests pin the scoring (confluence > single-source), the universe fallback (never
goes blind), the cache round-trip + freshness gate, and the merge/rank in
run_edge_discovery with a stubbed SEC layer (no network).
"""
from __future__ import annotations
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_edge_engine as EE


# ── scoring ─────────────────────────────────────────────────────────────────────
def test_confluence_outranks_single_source():
    confluence = {"ticker": "AAA",
                  "insider": {"cluster_buy_detected": True, "cluster_n_insiders": 3,
                              "cluster_opp_value": 1_000_000},
                  "whale": {"n_whales": 3, "actions": ["NEW", "ADD"]}}
    insider_only = {"ticker": "BBB",
                    "insider": {"cluster_buy_detected": True, "cluster_n_insiders": 3,
                                "cluster_opp_value": 1_000_000}}
    whale_only = {"ticker": "CCC", "whale": {"n_whales": 3, "actions": ["ADD"]}}
    c, _ = EE._score_candidate(confluence)
    i, _ = EE._score_candidate(insider_only)
    w, _ = EE._score_candidate(whale_only)
    assert c > i and c > w, "a name with BOTH insider + whale must rank highest"
    assert i > w, "a hard insider cluster outweighs whale-only consensus"


def test_cluster_beats_single_insider_buy():
    cluster = {"ticker": "AAA",
               "insider": {"cluster_buy_detected": True, "cluster_n_insiders": 4,
                           "cluster_opp_value": 500_000}}
    single = {"ticker": "BBB",
              "insider": {"cluster_buy_detected": False,
                          "opportunistic_buy_value": 500_000, "opportunistic_buy_count": 1}}
    assert EE._score_candidate(cluster)[0] > EE._score_candidate(single)[0]


def test_new_initiation_bonus_and_reasons():
    score, reasons = EE._score_candidate(
        {"ticker": "AAA", "whale": {"n_whales": 2, "actions": ["NEW"]}})
    assert score > 0
    assert any("new whale initiation" in r for r in reasons)
    assert any("2-whale" in r for r in reasons)


# ── universe never goes blind ────────────────────────────────────────────────────
def test_universe_fallback_when_no_finance(monkeypatch, tmp_path):
    # isolate the 24h universe cache (cache-first now serves a cache before fallback)
    monkeypatch.setattr(EE, "_UNIVERSE_CACHE_F", str(tmp_path / "u.json"))
    monkeypatch.setattr(EE, "FIN", None)
    uni = EE._build_edge_universe(max_n=20)
    assert len(uni) == 20
    assert all(t == t.upper() for t in uni)


def test_universe_from_finviz_screen(monkeypatch, tmp_path):
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "_UNIVERSE_CACHE_F", str(tmp_path / "u.json"))  # no cache -> screen runs
    # A REAL field (clears _MIN_UNIVERSE) with a lowercase + duplicate to exercise the
    # uppercase/dedup/order logic — NOT a 2-name partial (that is now rejected as poison).
    rows = [{"Ticker": "wing"}, {"Ticker": "DECK"}, {"Ticker": "WING"}]  # dup + lowercase
    rows += [{"Ticker": f"T{i}"} for i in range(20)]  # -> 22 unique names, clears the floor
    class _FakeFin:
        @staticmethod
        def finviz_screen_universe(filters, max_results=100):
            return {"tickers": rows}
    monkeypatch.setattr(EE, "FIN", _FakeFin)
    uni = EE._build_edge_universe(max_n=50)
    assert uni[:2] == ["WING", "DECK"], "uppercased + deduped, screen order preserved"
    assert len(uni) == 22 and all(t == t.upper() for t in uni)


def test_universe_cache_served_before_screen(monkeypatch, tmp_path):
    # a fresh 24h cache (above the floor) is used WITHOUT touching Finviz (429-storm fix)
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "_UNIVERSE_CACHE_F", str(tmp_path / "u.json"))
    cached = ["XYZ", "ABC"] + [f"T{i}" for i in range(20)]  # 22 names, clears _MIN_UNIVERSE
    EE._write_universe_cache(cached)
    class _BoomFin:
        @staticmethod
        def finviz_screen_universe(*a, **k):
            raise AssertionError("must NOT screen Finviz when a fresh cache exists")
    monkeypatch.setattr(EE, "FIN", _BoomFin)
    assert EE._build_edge_universe(max_n=50) == cached


def test_tiny_screen_is_not_cached_falls_back(monkeypatch, tmp_path):
    # THE 2026-06-27 POISON GUARD: a throttled screen returning a handful of names must
    # NEVER be cached as the universe — it falls through to the curated fallback, and the
    # poison file is never written (so the next run can rebuild a real field).
    cache_f = str(tmp_path / "u.json")
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "_UNIVERSE_CACHE_F", cache_f)
    class _ThrottledFin:
        @staticmethod
        def finviz_screen_universe(filters, max_results=100):
            return {"tickers": [{"Ticker": "WING"}, {"Ticker": "DECK"}]}  # 429-truncated partial
    monkeypatch.setattr(EE, "FIN", _ThrottledFin)
    uni = EE._build_edge_universe(max_n=120)
    assert uni == list(EE._FALLBACK_EDGE_UNIVERSE)[:120], "tiny screen -> curated fallback"
    assert not os.path.exists(cache_f), "a sub-floor partial screen must NOT be cached"


def test_poisoned_small_cache_rejected_and_rebuilt(monkeypatch, tmp_path):
    # An already-poisoned fresh cache (2 names) is ignored, and a healthy live screen
    # rebuilds + re-caches the real field — the poison can't survive a single run.
    cache_f = str(tmp_path / "u.json")
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "_UNIVERSE_CACHE_F", cache_f)
    EE._write_universe_cache(["WING", "DECK"])  # the poison, freshly written (< 24h)
    healthy = [f"N{i}" for i in range(25)]
    class _HealthyFin:
        @staticmethod
        def finviz_screen_universe(filters, max_results=100):
            return {"tickers": [{"Ticker": t} for t in healthy]}
    monkeypatch.setattr(EE, "FIN", _HealthyFin)
    uni = EE._build_edge_universe(max_n=120)
    assert uni == healthy, "poisoned fresh cache rejected; healthy screen used instead"
    assert EE._read_universe_cache(max_age_h=EE._UNIVERSE_TTL_H) == healthy, "real field re-cached"


# ── cache round-trip + freshness ─────────────────────────────────────────────────
def test_cache_missing_is_not_fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(EE, "EDGE_CACHE_F", str(tmp_path / "nope.json"))
    out = EE.load_edge_candidates()
    assert out["fresh"] is False and out["candidates"] == []


def test_cache_roundtrip_fresh(monkeypatch, tmp_path):
    from datetime import datetime
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "EDGE_CACHE_F", str(tmp_path / "edge.json"))
    payload = {"ok": True, "ts": datetime.now(EE.PACIFIC).isoformat(timespec="seconds"),
               "candidates": [{"ticker": "AAA", "edge_score": 70}]}
    EE._write_cache(payload)
    out = EE.load_edge_candidates(max_age_hours=48)
    assert out["fresh"] is True
    assert out["candidates"][0]["ticker"] == "AAA"
    assert out["age_hours"] is not None and out["age_hours"] < 1


def test_cache_stale_flagged(monkeypatch, tmp_path):
    monkeypatch.setattr(EE, "EDGE_CACHE_F", str(tmp_path / "edge.json"))
    # ts from well over 48h ago
    with open(str(tmp_path / "edge.json"), "w", encoding="utf-8") as f:
        json.dump({"ok": True, "ts": "2026-06-01T00:00:00-07:00",
                   "candidates": [{"ticker": "AAA", "edge_score": 70}]}, f)
    out = EE.load_edge_candidates(max_age_hours=48)
    assert out["fresh"] is False
    assert out["candidates"], "stale cache still returns candidates (lead, not gospel)"


# ── unresolved CUSIP pseudo-tickers must never reach the field ────────────────────
def test_is_real_ticker():
    assert EE._is_real_ticker("WING")
    assert EE._is_real_ticker("BRK.B")
    assert not EE._is_real_ticker("CUSIP:81762P102")
    assert not EE._is_real_ticker("")
    assert not EE._is_real_ticker("THISISNOTATICKER")


def test_discovery_drops_cusip_pseudo_tickers(monkeypatch, tmp_path):
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "EDGE_CACHE_F", str(tmp_path / "edge.json"))
    monkeypatch.setattr(EE, "FIN", None)

    class _Sec:
        @staticmethod
        def opportunistic_insider_screen(*a, **k):
            return {"candidates": []}

        @staticmethod
        def whale_delta(*a, **k):
            return {"consensus_adds": [
                {"ticker": "WING", "n_whales": 2, "actions": ["NEW"]},
                {"ticker": "CUSIP:81762P102", "n_whales": 2, "actions": ["NEW"]},
            ]}

    monkeypatch.setattr(EE, "SEC", _Sec)
    out = EE.run_edge_discovery(max_universe=10)
    tickers = [c["ticker"] for c in out["candidates"]]
    assert tickers == ["WING"], "CUSIP pseudo-ticker must be filtered out"


# ── full discovery run with a stubbed SEC layer (no network) ──────────────────────
def test_run_discovery_merges_and_ranks(monkeypatch, tmp_path):
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "EDGE_CACHE_F", str(tmp_path / "edge.json"))
    monkeypatch.setattr(EE, "FIN", None)  # use fallback universe

    class _FakeSec:
        @staticmethod
        def opportunistic_insider_screen(tickers, lookback_days=21,
                                          min_buy_value=100_000, max_tickers=120):
            return {"candidates": [
                {"ticker": "WING", "cluster_buy_detected": True,
                 "cluster_n_insiders": 3, "cluster_opp_value": 2_000_000},
                {"ticker": "DECK", "cluster_buy_detected": False,
                 "opportunistic_buy_value": 300_000, "opportunistic_buy_count": 1},
            ]}

        @staticmethod
        def whale_delta(min_consensus=2, cluster_only=True):
            return {"consensus_adds": [
                {"ticker": "WING", "n_whales": 2, "actions": ["ADD"]},
                {"ticker": "POOL", "n_whales": 3, "actions": ["NEW"]},
            ]}

    monkeypatch.setattr(EE, "SEC", _FakeSec)
    out = EE.run_edge_discovery(max_universe=20)
    assert out["ok"] is True
    cands = out["candidates"]
    tickers = [c["ticker"] for c in cands]
    # WING has BOTH insider cluster + whale -> confluence -> must rank first
    assert tickers[0] == "WING"
    assert "POOL" in tickers and "DECK" in tickers
    # cache was written
    assert os.path.exists(str(tmp_path / "edge.json"))
    # WING carries both source blocks
    wing = next(c for c in cands if c["ticker"] == "WING")
    assert "insider" in wing and "whale" in wing
    assert any("CONFLUENCE" in r for r in wing["edge_reasons"])


def test_run_discovery_handles_sec_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(EE, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(EE, "EDGE_CACHE_F", str(tmp_path / "edge.json"))
    monkeypatch.setattr(EE, "FIN", None)

    class _BrokenSec:
        @staticmethod
        def opportunistic_insider_screen(*a, **k):
            return {"_error": "SEC HTTP 429"}

        @staticmethod
        def whale_delta(*a, **k):
            raise RuntimeError("network down")

    monkeypatch.setattr(EE, "SEC", _BrokenSec)
    out = EE.run_edge_discovery(max_universe=10)
    assert out["ok"] is True  # never raises
    assert out["candidates"] == []
    assert len(out["errors"]) >= 2


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
