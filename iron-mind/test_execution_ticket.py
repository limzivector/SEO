from __future__ import annotations
"""Offline unit tests for execution-ticket sizing math. Run: python test_execution_ticket.py"""
import iron_mind_execution_ticket as T

_fail = 0
def check(name, cond, detail=""):
    global _fail
    if not cond: _fail += 1
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))

print("compute_sizing:")
# BUY by target weight: 5k current, 100k book, $200 px, target 8% -> +3k, 15 sh, limit 201
r = T.compute_sizing("BUY", 5000, 100000, 200.0, 8.0, None)
check("BUY ok", r["ok"])
check("BUY delta = 3000", r["dollar_delta"] == 3000.0, r)
check("BUY shares = 15", r["shares"] == 15.0, r)
check("BUY marketable-limit above ref (201.0)", r["limit_price"] == 201.0, r)

# TRIM by target weight: 8k current, 100k book, target 5% -> -3k abs, limit below ref
r = T.compute_sizing("TRIM", 8000, 100000, 200.0, 5.0, None)
check("TRIM ok", r["ok"])
check("TRIM delta abs = 3000", r["dollar_delta"] == 3000.0, r)
check("TRIM limit below ref (199.0)", r["limit_price"] == 199.0, r)

# BUY by explicit dollar
r = T.compute_sizing("ADD", 1000, 50000, 100.0, None, 2500)
check("dollar_amount sizes delta", r["dollar_delta"] == 2500.0, r)
check("dollar_amount shares = 25", r["shares"] == 25.0, r)

# guards
check("BUY with target <= current -> error",
      T.compute_sizing("BUY", 9000, 100000, 200.0, 5.0, None)["ok"] is False)
check("SELL with target >= current -> error",
      T.compute_sizing("SELL", 5000, 100000, 200.0, 9.0, None)["ok"] is False)
check("no price -> shares None + note",
      T.compute_sizing("BUY", 0, 100000, None, 5.0, None).get("shares") is None)
check("bad action -> error", T.compute_sizing("YOLO", 0, 100000, 200.0, 5.0, None)["ok"] is False)
check("no size input -> error", T.compute_sizing("BUY", 0, 100000, 200.0, None, None)["ok"] is False)

print()
if _fail:
    print(f"FAILED — {_fail}"); raise SystemExit(1)
print("ALL GREEN")
