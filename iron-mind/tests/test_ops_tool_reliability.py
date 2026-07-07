"""2026-06-15 -- ops tool wrappers must never report success they can't confirm.

_safe_call wrapped EVERY non-dict upstream return as {"ok": True, "result": ...}
-- including None. So a thin-wrapper ops tool (dispatch_via_agent,
update_doc_total) whose upstream silently returned None reported "ok: true" with
no confirmation: the cardinal fabrication sin for a business agent. Fixed so a
None return is a FAILURE; a concrete non-None result is still success.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_ops_client as O


class _Stub:
    def dispatch(self, *a, **k):
        return None                       # silent failure -- no confirmation
    def update(self, *a, **k):
        return {"ok": True, "id": "doc1"}  # proper dict result
    def count(self, *a, **k):
        return 5                           # legit non-None scalar
    def boom(self, *a, **k):
        raise RuntimeError("upstream blew up")


def _wire(monkeypatch):
    monkeypatch.setattr(O, "_ensure_loaded", lambda: {"ok": True})
    monkeypatch.setattr(O, "_oc", _Stub())


def test_none_return_is_failure_not_fabricated_success(monkeypatch):
    _wire(monkeypatch)
    r = O._safe_call("dispatch")
    assert r.get("ok") is False, "a None upstream return must be reported as FAILURE, never ok:true"
    assert "None" in r.get("error", "")
    print("PASS test_none_return_is_failure_not_fabricated_success")


def test_dict_result_passes_through(monkeypatch):
    _wire(monkeypatch)
    assert O._safe_call("update") == {"ok": True, "id": "doc1"}
    print("PASS test_dict_result_passes_through")


def test_concrete_scalar_is_still_success(monkeypatch):
    _wire(monkeypatch)
    r = O._safe_call("count")
    assert r.get("ok") is True and r.get("result") == 5
    print("PASS test_concrete_scalar_is_still_success")


def test_exception_is_failure(monkeypatch):
    _wire(monkeypatch)
    assert O._safe_call("boom").get("ok") is False
    print("PASS test_exception_is_failure")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
