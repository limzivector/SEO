"""2026-07-04 — the $0 LOCAL embedder that relit semantic memory (Gemini died 6/25).

Pins the contract every caller depends on: output is 1536-d (drops into the legacy
pgvector column with no migration), unit-normalized, cosine-meaningful, and FAIL-SAFE
to None so keyword+entity recall is never broken by an embedder hiccup.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_embed as E


# ── pure tests (no model needed) ──────────────────────────────────────────────

def test_pad_normalize_unit_and_dim():
    out = E._pad_normalize([3.0, 4.0])          # norm 5 -> [0.6, 0.8, 0, 0, ...]
    assert out is not None and len(out) == E.TARGET_DIM
    assert abs(out[0] - 0.6) < 1e-5 and abs(out[1] - 0.8) < 1e-5
    assert all(x == 0.0 for x in out[2:])
    ss = sum(x * x for x in out)
    assert abs(ss - 1.0) < 1e-4                  # unit norm preserved through padding


def test_pad_normalize_rejects_zero_and_nonfinite():
    assert E._pad_normalize([0.0, 0.0]) is None
    assert E._pad_normalize([float("nan"), 1.0]) is None
    assert E._pad_normalize([float("inf")]) is None
    assert E._pad_normalize([]) is None


def test_pad_truncates_when_oversized():
    out = E._pad_normalize([1.0] * (E.TARGET_DIM + 50))
    assert out is not None and len(out) == E.TARGET_DIM


def test_embed_blank_returns_none():
    assert E.embed("") is None
    assert E.embed("   ") is None
    assert E.embed(None) is None


def test_embed_fail_safe_when_model_unavailable(monkeypatch):
    # Model down -> embed/embed_batch must return None/[None...], never raise.
    monkeypatch.setattr(E, "_get_model", lambda: None)
    assert E.embed("real text") is None
    assert E.embed_batch(["a", "b"]) == [None, None]


def test_embed_batch_alignment_with_blanks(monkeypatch):
    # Even with the model down, batch output must stay index-aligned to the input.
    monkeypatch.setattr(E, "_get_model", lambda: None)
    out = E.embed_batch(["x", "", None, "y"])
    assert out == [None, None, None, None]


# ── live model tests (skip cleanly if fastembed/model unavailable) ────────────

def test_live_embed_is_1536_unit_and_discriminates():
    if not E.available():
        import pytest
        pytest.skip("local embedder unavailable in this env")
    va = E.embed("Alex trades NVDA in the Agentic cowboy account")
    vb = E.embed("the sandbox account buys semiconductor stocks")
    vc = E.embed("BMG dispatched a moving crew to Irvine")
    for v in (va, vb, vc):
        assert v is not None and len(v) == 1536
        assert abs(sum(x * x for x in v) - 1.0) < 1e-3          # unit norm
    dot = lambda p, q: sum(a * b for a, b in zip(p, q))          # unit vecs -> dot == cosine
    assert dot(va, vb) > dot(va, vc)                             # trading closer to semis than moving


def test_live_batch_matches_single(monkeypatch):
    if not E.available():
        import pytest
        pytest.skip("local embedder unavailable in this env")
    texts = ["quality compounder moat", "regime credit spread throttle"]
    single = [E.embed(t) for t in texts]
    batch = E.embed_batch(texts)
    for s, b in zip(single, batch):
        assert s is not None and b is not None
        assert max(abs(x - y) for x, y in zip(s, b)) < 1e-4      # deterministic
