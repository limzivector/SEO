"""
tests/test_video_ingest_python_api.py
=====================================

Bugfix regression suite -- iron_mind_video.py was shelling out to the
yt-dlp CLI binary via subprocess.run() and failing on the operator's
Windows host because the binary was not on PATH (only the Python
package was importable). The fix replaces the subprocess calls with
the yt_dlp.YoutubeDL Python API.

No step number -- this is a focused bugfix.

Tests:
  1. test_python_api_imports_cleanly
  2. test_subprocess_call_removed
  3. test_ingest_returns_transcript_dict_format
  4. test_failure_modes_return_clear_errors
  5. test_existing_ingest_video_from_text_manual_path_works
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_video as VIDEO


# ─── Test helpers ───────────────────────────────────────────────────────────

class _MockGuard:
    """Context manager that snapshots and restores a list of module
    attributes. Used to isolate tests that monkey-patch the module."""

    def __init__(self, module, attrs: list[str]):
        self.module = module
        self.attrs = attrs
        self.saved: dict[str, object] = {}

    def __enter__(self):
        for a in self.attrs:
            self.saved[a] = getattr(self.module, a)
        return self

    def __exit__(self, *exc):
        for a, v in self.saved.items():
            setattr(self.module, a, v)


def _fake_gemini_extract(transcript, mode, title, url):
    """Mock LLM that produces a minimal valid summary analysis."""
    return {
        "ok": True,
        "importance_score": 5,
        "importance_rationale": "test-only mock analysis",
        "topic_segments": [],
        "clip_recommendations": [],
        "sponsor_segments_to_skip": [],
        "skim_time": "1 min",
        "memorable_moments": [],
        "best_quotes": [],
    }


# ═════════════════════════════════════════════════════════════════════════════
# 1. Python API imports cleanly
# ═════════════════════════════════════════════════════════════════════════════

def test_python_api_imports_cleanly():
    """yt-dlp must be importable as a Python package. If pip install
    succeeded on the Windows host, this passes. If not, the import
    error message tells the operator exactly what to install."""
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.utils import DownloadError
    except ImportError as e:
        raise AssertionError(
            f"yt-dlp Python package is not importable: {e}. "
            f"Run: pip install yt-dlp --break-system-packages"
        )
    assert YoutubeDL is not None
    assert DownloadError is not None
    print("PASS test_python_api_imports_cleanly")


# ═════════════════════════════════════════════════════════════════════════════
# 2. subprocess shell-out removed
# ═════════════════════════════════════════════════════════════════════════════

def test_subprocess_call_removed():
    """The video module must no longer shell out to the yt-dlp CLI.
    Static-source check for any `subprocess.run(... 'yt-dlp' ...)`
    pattern AND assertion that the new Python-API helper exists."""
    src = Path(VIDEO.__file__).read_text(encoding="utf-8")

    # Any subprocess.run with 'yt-dlp' as the first arg within 200 chars
    # of the call site is a regression.
    matches = re.findall(
        r"subprocess\.run\([^)]{0,300}['\"]yt-dlp['\"]",
        src, re.DOTALL,
    )
    assert not matches, (
        f"subprocess.run(['yt-dlp', ...]) calls must be removed; "
        f"found {len(matches)} occurrence(s): {matches[:2]!r}"
    )

    # The new helper must exist.
    assert hasattr(VIDEO, "_fetch_video_info"), (
        "expected _fetch_video_info() helper using the Python API"
    )
    assert hasattr(VIDEO, "_vtt_to_text_from_string"), (
        "expected _vtt_to_text_from_string() module-level parser"
    )
    assert hasattr(VIDEO, "_pick_subtitle_url"), (
        "expected _pick_subtitle_url() helper"
    )
    assert hasattr(VIDEO, "_classify_ytdlp_error"), (
        "expected _classify_ytdlp_error() helper"
    )

    # And the source should reference yt_dlp.YoutubeDL.
    assert "from yt_dlp import YoutubeDL" in src, (
        "expected explicit yt_dlp.YoutubeDL import in the module source"
    )
    print("PASS test_subprocess_call_removed")


# ═════════════════════════════════════════════════════════════════════════════
# 3. ingest_video returns the documented dict shape
# ═════════════════════════════════════════════════════════════════════════════

def test_ingest_returns_transcript_dict_format():
    """Mock _fetch_video_info to bypass the network, mock _gemini_extract
    to skip the LLM, then call ingest_video(persist=False) and verify
    the returned dict has the documented public-API shape."""
    with _MockGuard(VIDEO, ["_fetch_video_info", "_gemini_extract"]):
        VIDEO._fetch_video_info = lambda url, vid: (
            "Test Video Title",
            "This is a fake transcript fragment. " * 50,
            "auto_subs",
        )
        VIDEO._gemini_extract = _fake_gemini_extract

        result = VIDEO.ingest_video(
            "https://www.youtube.com/watch?v=AAAAAAAAAAA",
            mode="summary",
            persist=False,
        )

    assert result.get("ok") is True, f"expected ok=True, got {result!r}"
    assert result.get("video_id") == "AAAAAAAAAAA"
    assert result.get("title") == "Test Video Title"
    assert result.get("mode") == "summary"
    assert result.get("transcript_method") == "auto_subs"
    assert result.get("transcript_chars", 0) > 100, (
        f"transcript_chars too short: {result.get('transcript_chars')}"
    )
    assert "analysis" in result, "result must include analysis dict"
    assert "importance_score" in result
    print("PASS test_ingest_returns_transcript_dict_format")


# ═════════════════════════════════════════════════════════════════════════════
# 4. Failure modes map to clear errors with manual-paste fallback
# ═════════════════════════════════════════════════════════════════════════════

def test_failure_modes_return_clear_errors():
    """When _fetch_video_info returns an error tuple, ingest_video must
    surface ok=False, an error string, and fallback_instructions that
    reference ingest_video_from_text. Every documented failure mode
    must funnel through this path."""

    # Per-case fixtures: (method-string returned by _fetch_video_info,
    # substring that must appear in the resulting error)
    cases = [
        (
            "error:no English subtitles available. The creator may have "
            "disabled captions. Use ingest_video_from_text with a "
            "manually pasted transcript.",
            "no English subtitles",
        ),
        (
            "error:YouTube bot detection blocked the request. Use "
            "ingest_video_from_text with a manually pasted transcript.",
            "bot detection",
        ),
        (
            "error:network timeout reaching YouTube. Retry, or use "
            "ingest_video_from_text.",
            "timeout",
        ),
        (
            "error:yt-dlp Python package not importable: ImportError. "
            "Install with: pip install yt-dlp --break-system-packages",
            "not importable",
        ),
    ]

    with _MockGuard(VIDEO, ["_fetch_video_info"]):
        for method_str, expected_substr in cases:
            VIDEO._fetch_video_info = (
                lambda url, vid, _m=method_str: ("", "", _m)
            )
            result = VIDEO.ingest_video(
                "https://www.youtube.com/watch?v=BBBBBBBBBBB",
                mode="summary",
                persist=False,
            )

            assert result.get("ok") is False, (
                f"case={expected_substr!r}: expected ok=False, got {result!r}"
            )
            assert "error" in result, (
                f"case={expected_substr!r}: missing error key"
            )
            assert expected_substr.lower() in result["error"].lower(), (
                f"case={expected_substr!r}: error string did not include "
                f"the expected substring. Got {result['error']!r}"
            )
            assert "fallback_instructions" in result, (
                f"case={expected_substr!r}: missing fallback_instructions"
            )
            assert "ingest_video_from_text" in result["fallback_instructions"], (
                f"case={expected_substr!r}: fallback should reference the "
                f"manual paste path"
            )

    # Also test the classifier directly so future maintainers can see
    # which yt-dlp error strings map to which operator-facing messages.
    assert "private" in VIDEO._classify_ytdlp_error("This video is private").lower()
    assert "bot detection" in VIDEO._classify_ytdlp_error(
        "Sign in to confirm you're not a bot").lower()
    assert "timeout" in VIDEO._classify_ytdlp_error(
        "The read operation timed out").lower()
    assert "rate limit" in VIDEO._classify_ytdlp_error(
        "HTTP Error 429: rate limited").lower()
    print("PASS test_failure_modes_return_clear_errors")


# ═════════════════════════════════════════════════════════════════════════════
# 5. Manual-paste path still works (does NOT touch yt-dlp)
# ═════════════════════════════════════════════════════════════════════════════

def test_existing_ingest_video_from_text_manual_path_works():
    """When the operator pastes a transcript directly, the pipeline
    must run end to end without touching yt-dlp. Tempdir-isolated so
    production VIDEO_DIR is not polluted."""

    transcript_text = (
        "This is a manually pasted transcript. It contains enough "
        "characters to satisfy the 100-char minimum guard. " * 5
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        with _MockGuard(
            VIDEO,
            ["_gemini_extract", "VIDEO_DIR", "_fetch_video_title"],
        ):
            # F4 isolation: redirect persistence to a tempdir.
            VIDEO.VIDEO_DIR = Path(tmpdir)
            # Stub the LLM so the test doesn't depend on a network key.
            VIDEO._gemini_extract = _fake_gemini_extract
            # Title fetch must NOT actually call yt-dlp here.
            ytdlp_call_count = {"n": 0}

            def _stub_title(url):
                ytdlp_call_count["n"] += 1
                return "Manual Test Title"

            VIDEO._fetch_video_title = _stub_title

            result = VIDEO.ingest_video_from_text(
                "https://www.youtube.com/watch?v=CCCCCCCCCCC",
                transcript_text,
                title="Manual Test Title",   # provided -> no title fetch
                mode="summary",
            )

    assert result.get("ok") is True, (
        f"manual paste path failed: {result!r}"
    )
    assert result.get("video_id") == "CCCCCCCCCCC"
    assert result.get("title") == "Manual Test Title"
    assert result.get("transcript_method") == "user_provided"
    assert result.get("mode") == "summary"
    # Title was passed in explicitly, so _fetch_video_title MUST NOT
    # be called -- otherwise we'd be triggering a network call on the
    # manual path, defeating its purpose.
    assert ytdlp_call_count["n"] == 0, (
        f"manual path should not call _fetch_video_title when title is "
        f"provided; got {ytdlp_call_count['n']} call(s)"
    )
    print("PASS test_existing_ingest_video_from_text_manual_path_works")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_python_api_imports_cleanly,
        test_subprocess_call_removed,
        test_ingest_returns_transcript_dict_format,
        test_failure_modes_return_clear_errors,
        test_existing_ingest_video_from_text_manual_path_works,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            failed += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
            failed += 1
    print(f"\nTotal: {passed} passed, {failed} failed (of {len(tests)})")
    sys.exit(0 if failed == 0 else 1)
