from __future__ import annotations
"""One-shot forensic dump: dimension scores + raw years for grade verification."""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iron_mind_compounder as CP
import iron_mind_sec as S

for tk in sys.argv[1:] or ("MU", "AMZN", "MSFT"):
    r = CP.compounder_score(tk)
    print("=" * 14, tk, r.get("grade"), r.get("composite"),
          "| basis:", r.get("grade_basis"), "| as_of:", r.get("data_as_of"))
    for k, v in (r.get("scores") or {}).items():
        if isinstance(v, dict):
            print("  %-18s %6s  %-24s %s" % (k, v.get("score"),
                  str(v.get("value"))[:24], str(v.get("evidence"))[:90]))
    cap = S.xbrl_capital_allocation(tk, years=6)
    print("  raw years (rev/NI/OCF/capex/FCF/ROIC):")
    for y in (cap.get("years") or [])[:6]:
        print("   FY%s rev=%.1fB ni=%.1fB ocf=%.1fB capex=%.1fB fcf=%.1fB roic=%.1f" % (
            y["fiscal_year"], y["revenue"] / 1e9, y["net_income"] / 1e9,
            y["operating_cash_flow"] / 1e9, y["capex"] / 1e9,
            y["fcf"] / 1e9, y["roic"]))
