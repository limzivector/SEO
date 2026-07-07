"""2026-06-16: the mcp memory leak (300MB -> 1.6GB/8h).

_sec_cache held the full SEC companyfacts JSON (multi-MB per ticker) with NO cap,
TTL only checked on read, for the process lifetime -> one big blob per distinct
ticker accumulated forever on the hot compounder_score grading path. Capped the
in-memory copies; the disk cache (data/xbrl_cache/) backs every eviction.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_sec as S


def test_xbrl_cache_is_capped_evicting_oldest():
    S._sec_cache.clear()
    n = S._XBRL_MEM_CAP + 10
    for i in range(n):                       # increasing ts = CIK0 oldest, CIK{n-1} newest
        S._sec_cache[("xbrl_facts", f"CIK{i}")] = (float(i), {"facts": "blob"})
    S._cap_xbrl_cache()
    xbrl = [k for k in S._sec_cache if k[0] == "xbrl_facts"]
    assert len(xbrl) == S._XBRL_MEM_CAP, "in-memory companyfacts must be hard-capped"
    assert ("xbrl_facts", "CIK0") not in S._sec_cache, "oldest blob must be evicted"
    assert ("xbrl_facts", f"CIK{n-1}") in S._sec_cache, "newest blob must be kept"
    print("PASS test_xbrl_cache_is_capped_evicting_oldest")


def test_cap_leaves_non_xbrl_entries_untouched():
    S._sec_cache.clear()
    S._sec_cache[("insider", "X")] = (1.0, {"form4": []})
    S._sec_cache[("events", "Y")] = (2.0, {"8k": []})
    for i in range(S._XBRL_MEM_CAP + 5):
        S._sec_cache[("xbrl_facts", f"C{i}")] = (float(i), {})
    S._cap_xbrl_cache()
    assert ("insider", "X") in S._sec_cache and ("events", "Y") in S._sec_cache, \
        "the cap must only touch xbrl_facts blobs, not other cache classes"
    print("PASS test_cap_leaves_non_xbrl_entries_untouched")


def test_cap_is_noop_under_limit():
    S._sec_cache.clear()
    for i in range(3):
        S._sec_cache[("xbrl_facts", f"C{i}")] = (float(i), {})
    S._cap_xbrl_cache()
    assert len([k for k in S._sec_cache if k[0] == "xbrl_facts"]) == 3
    print("PASS test_cap_is_noop_under_limit")


def test_generic_dict_cache_cap_evicts_oldest():
    c = {}
    for i in range(S._DICT_CACHE_CAP + 7):
        c[("insider", f"T{i}")] = (float(i), {"rows": []})
    S._cap_cache(c)
    assert len(c) == S._DICT_CACHE_CAP
    assert ("insider", "T0") not in c, "oldest evicted"
    print("PASS test_generic_dict_cache_cap_evicts_oldest")


def test_fmp_cache_capped():
    import iron_mind_finance as F
    F._fmp_cache.clear()
    for i in range(F._FMP_CACHE_CAP + 20):
        F._fmp_cache[("income", f"T{i}", "", 0)] = (float(i), {"stmt": "blob"})
    F._cap_fmp_cache()
    assert len(F._fmp_cache) == F._FMP_CACHE_CAP, "fmp cache must be hard-capped"
    assert ("income", "T0", "", 0) not in F._fmp_cache, "oldest fmp entry evicted"
    print("PASS test_fmp_cache_capped")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
