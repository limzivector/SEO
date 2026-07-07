"""iron_mind_embed.py — $0 LOCAL embeddings (relit 2026-07-04).

Replaces the dead Gemini embedder (ripped 2026-06-25, which left the semantic recall
pass dark) with a fully-local, $0, offline ONNX model via fastembed
(BAAI/bge-small-en-v1.5, 384-d). No metered API and no network at inference — the model
is cached on disk after first download.

DROP-IN to the EXISTING schema, no migration: the 384-d output is L2-normalized and
zero-padded to 1536-d, the width of the legacy Gemini pgvector column. Zero-padding a
unit vector preserves both its norm AND every pairwise cosine similarity exactly, so
cosine search over padded vectors is mathematically identical to the native 384-d space.
(The one rule that follows from this: query and stored vectors must be produced by the
SAME model — never mix these local vectors with the old Gemini-space vectors; the backfill
re-embeds the legacy rows into this space.)

FAIL-SAFE: any failure — fastembed not installed, model load error, bad input — returns
None, so every caller degrades EXACTLY as it does today (keyword + entity recall still
run; only the fuzzy vector pass is affected).
"""
from __future__ import annotations

import threading
from typing import Optional

MODEL_NAME = "BAAI/bge-large-en-v1.5"   # ONNX, ~1.2GB, CPU (Alex's call: best local recall)
NATIVE_DIM = 1024
TARGET_DIM = 1536                        # existing pgvector column width (Gemini legacy)

_model = None
_load_failed = False
_lock = threading.Lock()


def _get_model():
    """Lazy singleton. Loads once; on failure latches _load_failed so we never re-try
    per call (a missing lib must be cheap, not a per-embed exception storm)."""
    global _model, _load_failed
    if _model is not None or _load_failed:
        return _model
    with _lock:
        if _model is None and not _load_failed:
            try:
                from fastembed import TextEmbedding
                _model = TextEmbedding(model_name=MODEL_NAME)
            except Exception:
                _load_failed = True
                _model = None
    return _model


def _pad_normalize(vec) -> Optional[list]:
    """Unit-normalize then zero-pad/truncate to TARGET_DIM. None on non-finite/zero input."""
    try:
        import numpy as np
        a = np.asarray(vec, dtype="float32").ravel()
        if a.size == 0 or not np.all(np.isfinite(a)):
            return None
        norm = float(np.linalg.norm(a))
        if norm <= 1e-9:
            return None
        a = a / norm                                     # unit norm -> cosine == dot product
        if a.size < TARGET_DIM:
            a = np.concatenate([a, np.zeros(TARGET_DIM - a.size, dtype="float32")])
        elif a.size > TARGET_DIM:
            a = a[:TARGET_DIM]
        return a.tolist()
    except Exception:
        return None


def available() -> bool:
    """True iff the local embedder is usable (model present + loads)."""
    return _get_model() is not None


def embed(text: str) -> Optional[list]:
    """Embed one string -> 1536-d unit vector (list[float]) or None (fail-safe)."""
    if not text or not str(text).strip():
        return None
    m = _get_model()
    if m is None:
        return None
    try:
        vecs = list(m.embed([str(text)]))
        return _pad_normalize(vecs[0]) if vecs else None
    except Exception:
        return None


def embed_batch(texts) -> list:
    """Embed many strings -> list of (1536-d vector | None), aligned to input order.
    Blank/None inputs map to None without calling the model."""
    items = [str(t) if (t is not None and str(t).strip()) else None for t in (texts or [])]
    out = [None] * len(items)
    m = _get_model()
    if m is None:
        return out
    idx = [i for i, t in enumerate(items) if t is not None]
    if not idx:
        return out
    try:
        vecs = list(m.embed([items[i] for i in idx]))
        for j, i in enumerate(idx):
            out[i] = _pad_normalize(vecs[j]) if j < len(vecs) else None
    except Exception:
        pass
    return out
