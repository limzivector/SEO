"""Path resolution regression test for ops_draft_estimate.

Locks in the guarantee that the tool can resolve every path it reads or writes
without raising FileNotFoundError, even when the data dir was deleted or the
system tempdir is misconfigured. Companion to
test_ops_draft_estimate_filenotfound_shim.py which covers the upstream
verify_doc_pdf_multipage subprocess shim.
"""
from __future__ import annotations
import os
import shutil
import sys
import tempfile

import iron_mind_ops_client as oc


def test_ensure_io_paths_idempotent_and_creates_dirs(tmp_path, monkeypatch):
    fake_base = tmp_path / "im_root"
    fake_data = fake_base / "data"
    fake_tmp = fake_data / "tmp"
    monkeypatch.setattr(oc, "_DATA_DIR", str(fake_data))
    monkeypatch.setattr(oc, "_TMP_FALLBACK_DIR", str(fake_tmp))
    assert not fake_data.exists()
    oc._ensure_io_paths()
    assert fake_data.is_dir()
    assert fake_tmp.is_dir()
    # idempotent
    oc._ensure_io_paths()
    assert fake_data.is_dir()


def test_lookup_thread_link_recreates_missing_data_dir(tmp_path, monkeypatch):
    fake_data = tmp_path / "data"
    fake_tmp = fake_data / "tmp"
    monkeypatch.setattr(oc, "_DATA_DIR", str(fake_data))
    monkeypatch.setattr(oc, "_TMP_FALLBACK_DIR", str(fake_tmp))
    assert not fake_data.exists()
    res = oc.ops_lookup_thread_link("does-not-exist")
    assert res == {"ok": True, "found": False}
    # Side-effect: data dir was created by _ensure_io_paths
    assert fake_data.is_dir()


def test_persist_then_lookup_roundtrip_with_clean_data_dir(tmp_path, monkeypatch):
    fake_data = tmp_path / "data"
    fake_tmp = fake_data / "tmp"
    monkeypatch.setattr(oc, "_DATA_DIR", str(fake_data))
    monkeypatch.setattr(oc, "_TMP_FALLBACK_DIR", str(fake_tmp))
    msg_id = "A" * 80
    oc._persist_thread_link("est-roundtrip-1", msg_id)
    res = oc.ops_lookup_thread_link("est-roundtrip-1")
    assert res["ok"] is True
    assert res["found"] is True
    assert res["thread_msg_id"] == msg_id


def test_safe_call_surfaces_filenotfound_with_filename(monkeypatch):
    """If upstream raises FileNotFoundError, _safe_call must return a clear
    error containing the missing path — not an opaque 'FileNotFoundError: 2'."""
    r = oc.cold_start_ops_client()
    assert r.get("ok") is True

    def boom(*a, **kw):
        raise FileNotFoundError(2, "No such file or directory", "/missing/poppler/pdfinfo")

    monkeypatch.setattr(oc._oc, "draft_estimate", boom)
    out = oc._safe_call("draft_estimate", "any-id")
    assert out["ok"] is False
    assert "FileNotFoundError" in out["error"]
    assert "/missing/poppler/pdfinfo" in out["error"]
    assert out["phase"] == "file_resolution"


def test_pypdf_fallback_uses_writable_tmpdir(tmp_path, monkeypatch):
    """When tempfile.gettempdir() returns a missing path, the PyPDF fallback
    must transparently use _TMP_FALLBACK_DIR rather than FileNotFoundError."""
    fake_data = tmp_path / "data"
    fake_tmp = fake_data / "tmp"
    monkeypatch.setattr(oc, "_DATA_DIR", str(fake_data))
    monkeypatch.setattr(oc, "_TMP_FALLBACK_DIR", str(fake_tmp))
    monkeypatch.setattr(tempfile, "gettempdir",
                        lambda: str(tmp_path / "does-not-exist"))

    # Stub the network call with a real-looking PDF byte stream.
    # We don't need pypdf to parse it — we just need to confirm the file write
    # path doesn't blow up. pypdf will raise its own non-FileNotFoundError on
    # malformed PDF, which is fine; we're only locking in path resolution.
    import requests as _rq
    fake_bytes = b"%PDF-1.4\n" + b"X" * 200_000

    class _FakeResp:
        status_code = 200
        content = fake_bytes

    monkeypatch.setattr(_rq, "get", lambda *a, **kw: _FakeResp())

    raised = None
    try:
        oc._pypdf_verify_doc_pdf_multipage_native("dummy-id", kind="estimate")
    except FileNotFoundError as e:
        raised = e
    except Exception:
        # Non-FileNotFoundError (e.g. pypdf parse error) is acceptable —
        # path resolution succeeded.
        pass
    assert raised is None, f"FileNotFoundError leaked from path resolution: {raised}"
    # And the fallback tmp dir was created.
    assert fake_tmp.is_dir()


def test_ops_draft_estimate_entry_point_ensures_io_paths(tmp_path, monkeypatch):
    """The public ops_draft_estimate entry point must call _ensure_io_paths
    before any downstream I/O. Locks in the call site at the top of
    ops_draft_estimate so a future refactor can't quietly drop it and
    reintroduce the original FileNotFoundError."""
    fake_data = tmp_path / "data"
    fake_tmp = fake_data / "tmp"
    monkeypatch.setattr(oc, "_DATA_DIR", str(fake_data))
    monkeypatch.setattr(oc, "_TMP_FALLBACK_DIR", str(fake_tmp))
    assert not fake_data.exists()

    # Stub draft_estimate so we don't actually hit the network or the
    # OutboundGate — we only care that _ensure_io_paths ran before dispatch.
    r = oc.cold_start_ops_client()
    assert r.get("ok") is True
    monkeypatch.setattr(oc._oc, "draft_estimate",
                        lambda *a, **kw: {"ok": True, "stub": True})

    # Bypass the OutboundGate (test context, not user-initiated turn).
    try:
        import iron_mind_outbound_gate as _og
        monkeypatch.setattr(_og, "require_explicit_instruction",
                            lambda *a, **kw: None)
    except ImportError:
        pass

    out = oc.ops_draft_estimate("entry-point-test-id")
    assert isinstance(out, dict)
    # Dirs were created as a side-effect of the entry-point _ensure_io_paths().
    assert fake_data.is_dir(), "ops_draft_estimate failed to create _DATA_DIR"
    assert fake_tmp.is_dir(), "ops_draft_estimate failed to create _TMP_FALLBACK_DIR"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-x", "--tb=short"]))
