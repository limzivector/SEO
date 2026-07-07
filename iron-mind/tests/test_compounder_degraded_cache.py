"""Degraded-grade cache guard (2026-07-01). A grade computed while Finviz was 429/down has
its Finviz dims degraded -> a wrongly-low composite that still has enough SEC/XBRL dims to
look 'complete'. It must NOT be cached (that poisoned TSM->C for a whole day during the 429
storm). Pure unit test of _score_cache_complete.
"""
from __future__ import annotations
import iron_mind_compounder as C


def _base(**integ):
    ig = {"n_available": 8}
    ig.update(integ)
    return {"composite": 82.0, "scoreable": True, "grade": "A", "integrity": ig}


def test_finviz_degraded_grade_is_not_cacheable():
    assert C._score_cache_complete(_base(finviz_degraded=True)) is False


def test_healthy_full_grade_is_cacheable():
    assert C._score_cache_complete(_base()) is True


def test_low_dims_still_refused():
    assert C._score_cache_complete(_base(n_available=3)) is False


def test_missing_roic_still_refused():
    assert C._score_cache_complete(_base(insufficient_dimensions=["roic"])) is False


def test_error_result_not_cacheable():
    assert C._score_cache_complete({"_error": "boom"}) is False


def test_no_composite_not_cacheable():
    assert C._score_cache_complete({"composite": None, "integrity": {"n_available": 8}}) is False
