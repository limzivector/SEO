"""Local voice + camera media helpers ($0). Tests the deterministic ffmpeg paths (frame +
audio extraction from a generated test video) and fail-soft on missing input. Does NOT load
the whisper model or hit the network (transcribe is tested only on its missing-file guard).
"""
from __future__ import annotations
import os
import subprocess
import tempfile
import shutil
import pytest
import iron_mind_voice as V

_HAS_FFMPEG = shutil.which("ffmpeg") is not None


def _make_test_video():
    vid = tempfile.mktemp(suffix=".mp4")
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-shortest", vid],
                   capture_output=True, timeout=60)
    return vid


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not on PATH")
def test_extract_video_frames():
    vid = _make_test_video()
    r = V.extract_video_frames(vid, max_frames=3)
    assert r["ok"] and r["count"] >= 1
    assert all(os.path.isfile(f) for f in r["frames"])


@pytest.mark.skipif(not _HAS_FFMPEG, reason="ffmpeg not on PATH")
def test_extract_audio_track():
    vid = _make_test_video()
    r = V.extract_audio_track(vid)
    assert r["ok"] and os.path.isfile(r["path"])


def test_missing_inputs_fail_soft():
    assert V.extract_video_frames("nope.mp4")["ok"] is False
    assert V.extract_audio_track("nope.mp4")["ok"] is False
    assert V.transcribe("nope.ogg")["ok"] is False   # guard path; no model load
    assert V.speak("")["ok"] is False
