"""Regression test for the Windows PyPDF shim in iron_mind_ops_client.

ops_draft_estimate -> _safe_call("draft_estimate") -> upstream draft_estimate
calls verify_doc_pdf_multipage, which shells out to Poppler's pdfinfo /
pdftotext. Those aren't on PATH on the Iron Mind Windows host, so the
subprocess raises FileNotFoundError and kills the whole flow.

Commit 80de70f installed a shim: try upstream first, fall back to the native
PyPDF path on FileNotFoundError only. This test locks that contract in so a
future upstream pull or refactor can't silently regress it.
"""
from __future__ import annotations
import sys
import types

import iron_mind_ops_client as oc


def _fresh_fake_mod():
    mod = types.ModuleType("fake_ops_client")

    def upstream_verify(doc_id, kind="invoice"):
        raise FileNotFoundError(2, "No such file or directory: 'pdfinfo'")

    mod.verify_doc_pdf_multipage = upstream_verify
    return mod


def test_shim_marks_function_idempotent():
    mod = _fresh_fake_mod()
    oc._install_windows_pdf_verifier_shim(mod)
    assert getattr(mod.verify_doc_pdf_multipage, "_iron_mind_shim", False) is True
    first = mod.verify_doc_pdf_multipage
    oc._install_windows_pdf_verifier_shim(mod)
    assert mod.verify_doc_pdf_multipage is first, "shim must be idempotent"


def test_shim_catches_filenotfound_and_calls_pypdf_fallback(monkeypatch):
    mod = _fresh_fake_mod()
    oc._install_windows_pdf_verifier_shim(mod)

    sentinel = {"ok": True, "pages": 2, "size_bytes": 200_000,
                "totals_marker_found": True, "fallback": "pypdf_native"}
    called = {}

    def fake_native(doc_id, kind="invoice"):
        called["doc_id"] = doc_id
        called["kind"] = kind
        return sentinel

    monkeypatch.setattr(oc, "_pypdf_verify_doc_pdf_multipage_native", fake_native)
    out = mod.verify_doc_pdf_multipage("abc-123", kind="estimate")
    assert out is sentinel
    assert called == {"doc_id": "abc-123", "kind": "estimate"}


def test_shim_propagates_runtime_error_unchanged():
    mod = types.ModuleType("fake_ops_client2")

    def upstream_verify(doc_id, kind="invoice"):
        raise RuntimeError("PDF missing required markers ['AMOUNT DUE']")

    mod.verify_doc_pdf_multipage = upstream_verify
    oc._install_windows_pdf_verifier_shim(mod)
    try:
        mod.verify_doc_pdf_multipage("abc", kind="invoice")
    except RuntimeError as e:
        assert "AMOUNT DUE" in str(e)
    else:
        raise AssertionError("RuntimeError must propagate unchanged")


def test_ensure_loaded_reasserts_shim_when_upstream_swapped_back(monkeypatch):
    """If upstream verify_doc_pdf_multipage gets replaced (hot-reload, manual
    re-import, etc.), the next _ensure_loaded() call must re-install the shim
    so the live process self-heals without a full restart."""
    r = oc.cold_start_ops_client()
    assert r.get("ok") is True, r

    def raw_upstream(doc_id, kind="invoice"):
        raise FileNotFoundError(2, "No such file or directory: 'pdfinfo'")

    monkeypatch.setattr(oc._oc, "verify_doc_pdf_multipage", raw_upstream)
    assert getattr(oc._oc.verify_doc_pdf_multipage, "_iron_mind_shim", False) is False

    e = oc._ensure_loaded()
    assert e.get("ok") is True
    assert getattr(oc._oc.verify_doc_pdf_multipage, "_iron_mind_shim", False) is True, (
        "_ensure_loaded must re-assert the shim when the live module has lost it"
    )


def test_shim_installed_on_real_ops_client_cold_start():
    r = oc.cold_start_ops_client()
    assert r.get("ok") is True, r
    real = getattr(oc._oc, "verify_doc_pdf_multipage", None)
    assert real is not None, "upstream lost verify_doc_pdf_multipage"
    assert getattr(real, "_iron_mind_shim", False) is True, (
        "cold_start_ops_client did not install the Windows PyPDF shim — "
        "draft_estimate / draft_invoice / update_doc_total will FileNotFoundError "
        "on this host"
    )


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-x", "--tb=short"]))
