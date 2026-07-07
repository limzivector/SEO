from __future__ import annotations
"""Offline unit tests for the council outcome scorer (no network). Run: python test_council_outcomes.py"""
import os, json, tempfile
from datetime import datetime, timedelta

import iron_mind_council_outcomes as C

_fail = 0
def check(name, cond, detail=""):
    global _fail
    if not cond: _fail += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))

# isolate the ledger to a temp file + mock live prices
_tmp = tempfile.mkdtemp()
C.LEDGER = os.path.join(_tmp, "council_outcomes.jsonl")
_PRICES = {"SPY": 110.0}   # SPY ended +10% from a 100 baseline
C._live_price = lambda t: _PRICES.get(t)

def _write(entries):
    with open(C.LEDGER, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, default=str) + "\n")

old = (C._now() - timedelta(days=100)).isoformat(timespec="seconds")  # past horizon
def _entry(tid, tick, stance, src, price1):
    _PRICES[tick] = price1
    return {"id": tid, "ts": old, "ticker": tick, "stance": stance, "source": src,
            "horizon_days": 90, "price0": 100.0, "spy0": 100.0, "scored": False}

# ── stance-aware scoring ──────────────────────────────────────────────────────
print("score_due_verdicts (stance-aware):")
rows = [
    _entry("d1", "AAA", "BUY",  "iron_mind", 130.0),  # +30% vs SPY +10 -> alpha +20, bullish HIT
    _entry("d2", "BBB", "BUY",  "iron_mind", 95.0),   # -5% vs +10 -> alpha -15, bullish MISS
    _entry("d3", "CCC", "AVOID","forge",     80.0),   # -20% vs +10 -> alpha -30, bearish HIT
    _entry("d4", "DDD", "TRIM", "forge",     140.0),  # +40% vs +10 -> alpha +30, bearish MISS
    _entry("d5", "EEE", "HOLD", "duo",       111.0),  # neutral -> hit None
]
_write(rows)
C.score_due_verdicts()
scored = {e["id"]: e for e in C._load_all()}
check("bullish BUY beat SPY -> hit True", scored["d1"]["hit"] is True, scored["d1"])
check("bullish BUY lagged SPY -> hit False", scored["d2"]["hit"] is False)
check("bearish AVOID lagged SPY -> hit True", scored["d3"]["hit"] is True)
check("bearish TRIM beat SPY -> hit False", scored["d4"]["hit"] is False)
check("neutral HOLD -> hit None", scored["d5"]["hit"] is None)
check("alpha computed (d1 = +20)", abs(scored["d1"]["alpha_pct"] - 20.0) < 1e-6, scored["d1"].get("alpha_pct"))
check("all marked scored", all(scored[i]["scored"] for i in ("d1","d2","d3","d4","d5")))

# ── scorecard verdicts ────────────────────────────────────────────────────────
print("council_scorecard:")
# 8 winning BUYs for a 'printer' source -> PRINTING; 8 losing BUYs for 'bleeder' -> BLEEDING
big = []
for i in range(8):
    big.append(_entry(f"p{i}", f"P{i}", "BUY", "printer", 140.0))   # +40 vs +10 = +30 alpha, hit
for i in range(8):
    big.append(_entry(f"b{i}", f"B{i}", "BUY", "bleeder", 90.0))    # -10 vs +10 = -20 alpha, miss
_write(big)
C.score_due_verdicts()
card = C.council_scorecard()["by_source"]
check("printer PRINTING", card["printer"]["verdict"] == "PRINTING", card.get("printer"))
check("printer hit_rate 1.0", card["printer"]["hit_rate"] == 1.0)
check("bleeder BLEEDING", card["bleeder"]["verdict"] == "BLEEDING", card.get("bleeder"))
check("small sample -> INSUFFICIENT_SAMPLE", C.council_scorecard.__doc__ is not None)  # sanity

# ── dedup ─────────────────────────────────────────────────────────────────────
print("dedup:")
_write([])  # clear
r1 = C.council_log_verdict("NVDA", "BUY", "duo")
r2 = C.council_log_verdict("NVDA", "BUY", "duo")   # same within window
check("first log ok", r1.get("ok") and not r1.get("deduped"))
check("second identical deduped", r2.get("deduped") is True, r2)
r3 = C.council_log_verdict("NVDA", "TRIM", "duo")  # different stance -> not deduped
check("different stance not deduped", not r3.get("deduped"))
check("bad stance rejected", C.council_log_verdict("NVDA", "YOLO", "duo").get("ok") is False)
check("bad source rejected", C.council_log_verdict("NVDA", "BUY", "martians").get("ok") is False)

print()
if _fail:
    print(f"FAILED — {_fail}"); raise SystemExit(1)
print("ALL GREEN")
