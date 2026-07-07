"""
Offline unit tests for the Iron Memory Graph pure helpers (no network).
Run: python test_memory_graph.py
"""
from __future__ import annotations
from datetime import datetime, timezone, timedelta

import iron_mind_memory_graph as G

_fail = 0
def check(name, cond, detail=""):
    global _fail
    mark = "PASS" if cond else "FAIL"
    if not cond:
        _fail += 1
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))


# ── extract_entities ──────────────────────────────────────────────────────────
print("extract_entities:")
e = G.extract_entities("$NVDA and Amazon look strong vs MSFT")
check("finds $NVDA / name->AMZN / bare MSFT", {"NVDA", "AMZN", "MSFT"} <= set(e), e)
e2 = G.extract_entities("THE AI BUY is a HOLD")  # all stopwords/non-tickers
check("stopwords excluded (THE/AI/BUY/HOLD/IS)", e2 == [], e2)
e3 = G.extract_entities("watching BRK.B closely")
check("dotted ticker BRK.B kept", "BRK.B" in e3, e3)
e4 = G.extract_entities("nothing here", extra_keys=["decision:abc", "tsm"])
check("extra_keys appended + uppercased", {"DECISION:ABC", "TSM"} <= set(e4), e4)
check("empty text + no keys -> []", G.extract_entities("") == [])


# ── rrf_fuse ──────────────────────────────────────────────────────────────────
print("rrf_fuse:")
r1 = ["a", "b", "c"]
r2 = ["b", "a", "d"]
f = G.rrf_fuse([r1, r2], k=60)
# 'b': 1/(60+2)+1/(60+1)=0.016129+0.016393; 'a': 1/61+1/62
check("b ranks above c and d", f["b"] > f["c"] and f["b"] > f["d"])
check("a present in both > c in one", f["a"] > f["c"])
import math as _m
check("exact RRF value for 'a'", abs(f["a"] - (1/61 + 1/62)) < 1e-9, f.get("a"))
_skip = G.rrf_fuse([[None, "x"]])  # None at rank1 (skipped), x at rank2 -> 1/62
check("None ids skipped (not a key)", None not in _skip)
check("x after skipped None scores 1/62", abs(_skip["x"] - 1/62) < 1e-12, _skip)
check("empty -> {}", G.rrf_fuse([]) == {})


# ── recency_decay ─────────────────────────────────────────────────────────────
print("recency_decay:")
now = datetime(2026, 6, 24, tzinfo=timezone.utc)
fresh = G.recency_decay(now.isoformat(), now, half_life_days=45)
check("fresh ~ 1.0", abs(fresh - 1.0) < 1e-6, fresh)
half = G.recency_decay((now - timedelta(days=45)).isoformat(), now, 45)
check("one half-life ~ 0.5", abs(half - 0.5) < 1e-3, half)
old = G.recency_decay((now - timedelta(days=450)).isoformat(), now, 45)
check("very old -> near 0", old < 0.01, old)
check("None -> 0.3 floor", G.recency_decay(None, now) == 0.3)
check("garbage -> 0.3 floor", G.recency_decay("not-a-date", now) == 0.3)
check("Z suffix parsed", abs(G.recency_decay(now.isoformat().replace("+00:00", "Z"), now) - 1.0) < 1e-6)


# ── multi_factor_rerank ───────────────────────────────────────────────────────
print("multi_factor_rerank:")
node_map = {
    "hi":  {"content": "high rrf, fresh, important", "importance": 0.9,
            "created_at": now.isoformat(), "access_count": 8},
    "lo":  {"content": "low rrf, stale, trivial", "importance": 0.1,
            "created_at": (now - timedelta(days=400)).isoformat(), "access_count": 0},
}
rrf = {"hi": 0.03, "lo": 0.001}
# Patch 'now' indirectly: rerank uses datetime.now() internally for recency.
ranked = G.multi_factor_rerank(node_map, rrf, now)
check("two nodes ranked", len(ranked) == 2)
check("hi ranks first", ranked[0]["id"] == "hi", [r["id"] for r in ranked])
check("scores in [0,1]", all(0.0 <= r["_score"] <= 1.0 for r in ranked))
check("factors present", set(ranked[0]["_factors"]) == {"rrf", "recency", "importance", "access"})
check("top rrf factor normalized to 1.0", abs(ranked[0]["_factors"]["rrf"] - 1.0) < 1e-9)
# importance must move the needle: same rrf+recency+access, higher importance wins
nm2 = {"a": {"importance": 0.9, "created_at": now.isoformat(), "access_count": 0},
       "b": {"importance": 0.1, "created_at": now.isoformat(), "access_count": 0}}
r2 = G.multi_factor_rerank(nm2, {"a": 0.01, "b": 0.01}, now)
check("higher importance breaks a tie", r2[0]["id"] == "a")
check("empty rrf -> []", G.multi_factor_rerank({}, {}, now) == [])


print()
if _fail:
    print(f"FAILED — {_fail} check(s) failed")
    raise SystemExit(1)
print("ALL GREEN")
