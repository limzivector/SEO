"""iron_mind_voice.py — local voice I/O for both agents ($0, no API).

Replaces the dead Gemini voice path. Voice-IN = faster-whisper (local, CPU int8) transcribes
a voice note -> text -> Opus brain. Voice-OUT = Windows SAPI synthesizes the reply -> ffmpeg
re-encodes to OGG/Opus -> Telegram voice note. Keyless, $0, fully local — same posture as the
Claude-Max-only stack (no metered path).

Fail-soft: a missing engine / bad audio returns {ok:False, error}, never raises into the bot
loop, and (unlike the old dead Gemini call) never silently returns empty.
"""

from __future__ import annotations
import os
import subprocess
from iron_mind_subprocess_safe import run as _safe_run
import tempfile

_MODEL = None
_MODEL_SIZE = "base"   # good quality/speed on CPU; ~140MB, downloads once on first use


def _model():
    global _MODEL
    if _MODEL is None:
        from faster_whisper import WhisperModel
        _MODEL = WhisperModel(_MODEL_SIZE, device="cpu", compute_type="int8")
    return _MODEL


def transcribe(audio_path: str) -> dict:
    """Voice note (ogg/oga/mp3/wav/m4a) -> text via local faster-whisper. {ok, text, lang}."""
    if not audio_path or not os.path.isfile(audio_path):
        return {"ok": False, "error": f"audio not found: {audio_path}"}
    try:
        segments, info = _model().transcribe(audio_path, beam_size=1, vad_filter=True)
        text = " ".join(s.text.strip() for s in segments).strip()
        return {"ok": True, "text": text, "lang": getattr(info, "language", None)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


def speak(text: str, out_ogg: str = "") -> dict:
    """Text -> a Telegram-ready OGG/Opus voice note via Windows SAPI + ffmpeg. {ok, path}."""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "empty text"}
    # Telegram voice-note cap is generous, but keep spoken replies tight.
    if len(text) > 2500:
        text = text[:2500].rsplit(" ", 1)[0] + " ... full details are in the text."
    wav = tempfile.mktemp(suffix=".wav")
    out_ogg = out_ogg or tempfile.mktemp(suffix=".ogg")
    try:
        # Pass text via STDIN so no quoting/escaping can break the synth.
        ps = ("Add-Type -AssemblyName System.Speech; "
              "$t=[Console]::In.ReadToEnd(); "
              "$s=New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"$s.SetOutputToWaveFile('{wav}'); $s.Rate=1; $s.Speak($t); $s.Dispose()")
        r = _safe_run(["powershell", "-NoProfile", "-Command", ps],
                           input=text, text=True, capture_output=True, timeout=90)
        if r.returncode != 0 or not os.path.isfile(wav):
            return {"ok": False, "error": f"SAPI synth failed: {(r.stderr or '')[:160]}"}
        # WAV -> OGG/Opus (Telegram voice-note format).
        rf = _safe_run(["ffmpeg", "-y", "-i", wav, "-c:a", "libopus", "-b:a", "32k", out_ogg],
                            capture_output=True, text=True, timeout=90)
        if rf.returncode != 0 or not os.path.isfile(out_ogg):
            return {"ok": False, "error": f"ffmpeg encode failed: {(rf.stderr or '')[:160]}"}
        return {"ok": True, "path": out_ogg, "chars": len(text)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}
    finally:
        try:
            if os.path.isfile(wav):
                os.remove(wav)
        except Exception:
            pass


def extract_video_frames(video_path: str, max_frames: int = 6) -> dict:
    """Pull up to `max_frames` still frames from a video (~1/sec) so Opus can SEE what the
    camera saw. Returns {ok, frames:[png paths]}. The 'see through my camera' path: a short
    phone video -> frames -> the brain's native vision. ffmpeg-based, local, $0."""
    if not video_path or not os.path.isfile(video_path):
        return {"ok": False, "error": f"video not found: {video_path}"}
    out_dir = tempfile.mkdtemp(prefix="frames_")
    pattern = os.path.join(out_dir, "f_%03d.png")
    try:
        r = _safe_run(["ffmpeg", "-y", "-i", video_path, "-vf", "fps=1",
                            "-frames:v", str(max(1, int(max_frames))), pattern],
                           capture_output=True, text=True, timeout=120)
        frames = sorted(os.path.join(out_dir, f) for f in os.listdir(out_dir) if f.endswith(".png"))
        if not frames:
            return {"ok": False, "error": f"no frames extracted: {(r.stderr or '')[:160]}"}
        return {"ok": True, "frames": frames, "count": len(frames)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


def extract_audio_track(video_path: str) -> dict:
    """Pull the audio track from a video to a WAV for transcription (so the agent HEARS your
    narration over the camera). Returns {ok, path} or {ok:False} if the video has no audio."""
    if not video_path or not os.path.isfile(video_path):
        return {"ok": False, "error": f"video not found: {video_path}"}
    wav = tempfile.mktemp(suffix=".wav")
    try:
        r = _safe_run(["ffmpeg", "-y", "-i", video_path, "-vn", "-ac", "1", "-ar", "16000", wav],
                           capture_output=True, text=True, timeout=120)
        if os.path.isfile(wav) and os.path.getsize(wav) > 1000:
            return {"ok": True, "path": wav}
        return {"ok": False, "error": "no audio track"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


if __name__ == "__main__":
    # Round-trip self-test: speak -> transcribe -> should recover the words.
    s = speak("Iron Mind voice check, one two three.")
    print("speak:", s.get("ok"), s.get("path"))
    if s.get("ok"):
        t = transcribe(s["path"])
        print("transcribe:", t.get("ok"), "|", repr(t.get("text")))
