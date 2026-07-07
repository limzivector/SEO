"""2026-06-14 -- ONE market-cap parser, no drift.

finance.py carried a second, un-hardened copy (_parse_finviz_market_cap_local)
that lacked the no-suffix millions heuristic. It fed a LIVE LLM tool
(finviz_key_metrics_ttm -> fmp_key_metrics_ttm) and the trader analysis prompt,
so a no-suffix Elite-CSV mega-cap like '5400000' parsed as $5.4M instead of
$5.4T. The compounder copy was hardened; the finance copy was not -> divergence
+ a live accuracy landmine.

Fix: finance's copy is now THE canonical hardened parser; compounder delegates
to it. These pins lock: (1) they agree across the case set, (2) the millions
heuristic is applied.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_finance as F
import iron_mind_compounder as C

CASES = ["2.05", "3.45T", "245.50B", "850M", "5400000", "2.05T",
         "-", "", "99", 2.05, 5400000, 1.2e12, None, "garbage"]


def test_finance_and_compounder_parsers_agree():
    for c in CASES:
        f = F._parse_finviz_market_cap_local(c)
        k = C._parse_finviz_market_cap(c)
        assert f == k, f"parsers diverged on {c!r}: finance={f} compounder={k}"
    print("PASS test_finance_and_compounder_parsers_agree")


def test_no_suffix_millions_heuristic_is_applied():
    # the bug: a no-suffix Elite-CSV mega-cap must scale by 1e6, not stay raw
    assert F._parse_finviz_market_cap_local("5400000") == 5.4e12
    assert F._parse_finviz_market_cap_local(5400000) == 5.4e12
    # suffixed values are unambiguous and must NOT be re-scaled
    assert F._parse_finviz_market_cap_local("3.45T") == 3.45e12
    assert F._parse_finviz_market_cap_local("850M") == 8.5e8
    # already-huge raw dollars (>1e7) are left alone
    assert F._parse_finviz_market_cap_local(1.2e12) == 1.2e12
    print("PASS test_no_suffix_millions_heuristic_is_applied")


def test_garbage_is_zero_not_crash():
    for bad in ("-", "", None, "garbage", [], {}):
        assert F._parse_finviz_market_cap_local(bad) == 0.0
    print("PASS test_garbage_is_zero_not_crash")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
