# iron_mind_video.py -- Step 20: Dual-Mode Video Ingestion Skill
# Signal + Summary + Investment Education Sub-Mode
# Phase 2A.60 -- 2026-05-25
#
# PUBLIC API
# ==========
#   ingest_video(url, *, mode="auto", persist=True) -> dict
#   ingest_video_from_text(url, transcript_text, *, title=None, mode="auto") -> dict
#   list_videos(n=10) -> list[dict]
#   get_video(video_id) -> dict | None
#   search_videos(query) -> list[dict]
#   importance_audit(min_score=0) -> list[dict]
#   delete_video(video_id) -> bool
#   boot(gemini_keys, log_fn) -- called by iron_mind_v6.main()
#
# ANTI-CONTAMINATION CONTRACT
# ============================
#   invest_edu mode NEVER writes actionable_signals.
#   No video-derived content ever enters compounder_score inputs.
#   No video-derived content ever triggers dossier engine writes.
#   No video-derived content ever changes position sizing.
#   All video-sourced claims require attribution ("video: <title>").
#   This firewall is enforced structurally: invest_edu extraction prompt
#   explicitly forbids those fields, and _persist() strips them on write.
#
# STEP 17 RECALL INTEGRATION
# ===========================
#   Videos persist under data/video_notes/<video_id>/.
#   Recall queries can use: iron_mind_recall.scoped_recall(scope="video_notes")
#   The scope classifier in iron_mind_recall.py should be updated to include
#   "video_notes" as a recognised scope (see boot() patch comment below).
#
# EXECUTION NOTE
# ==============
#   Run via IDLE: exec(open(r'C:\Users\alexb\IronMind\iron_mind_video.py', encoding='utf-8').read())
#   Or import at boot: import iron_mind_video as VIDEO; VIDEO.boot(GEMINI_KEYS, log)

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request as _ur
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
VIDEO_DIR = DATA_DIR / "video_notes"
CLASSIFICATION_LOG = DATA_DIR / "video_classification_log.jsonl"

VIDEO_DIR.mkdir(parents=True, exist_ok=True)

# Module-level slots filled by boot()
_GEMINI_KEYS: list[str] = []
_LOG = print

# Maximum transcript chars fed to the LLM (approx 125K tokens for a 3h video)
_TRANSCRIPT_CAP = 500_000

# Classification mode constants
MODE_SIGNAL = "signal"
MODE_SUMMARY = "summary"
MODE_INVEST_EDU = "invest_edu"
MODE_BOTH = "both"       # signal + summary combined
_VALID_MODES = {MODE_SIGNAL, MODE_SUMMARY, MODE_INVEST_EDU, MODE_BOTH, "auto"}


def boot(gemini_keys: list[str], log_fn=None):
    """Inject dependencies from iron_mind_v6.main()."""
    global _GEMINI_KEYS, _LOG
    _GEMINI_KEYS = [k for k in (gemini_keys or []) if k]
    if log_fn:
        _LOG = log_fn
    _LOG("[VIDEO] iron_mind_video loaded. VIDEO_DIR=" + str(VIDEO_DIR))


# ============================================================
# YOUTUBE ID + URL HELPERS
# ============================================================

_YT_PATTERNS = [
    re.compile(r"(?:youtube\.com/watch\?.*?v=)([A-Za-z0-9_-]{11})"),
    re.compile(r"(?:youtu\.be/)([A-Za-z0-9_-]{11})"),
    re.compile(r"(?:youtube\.com/embed/)([A-Za-z0-9_-]{11})"),
    re.compile(r"(?:youtube\.com/shorts/)([A-Za-z0-9_-]{11})"),
    re.compile(r"(?:youtube\.com/live/)([A-Za-z0-9_-]{11})"),
]


def extract_video_id(url: str) -> str | None:
    """Return 11-char YouTube video ID from URL, or None."""
    for pat in _YT_PATTERNS:
        m = pat.search(url)
        if m:
            return m.group(1)
    return None


def find_youtube_urls(text: str) -> list[str]:
    """Return all YouTube URLs found in a text string."""
    found = []
    pattern = re.compile(
        r"https?://(?:www\.)?(?:youtube\.com/(?:watch\?[^\s<>\"]*|shorts/[A-Za-z0-9_-]+|live/[A-Za-z0-9_-]+)|youtu\.be/[A-Za-z0-9_-]+)[^\s<>\"]*"
    )
    for m in pattern.finditer(text):
        url = m.group(0).rstrip(".,;:!?)")
        if extract_video_id(url):
            found.append(url)
    return list(dict.fromkeys(found))  # dedupe, preserve order


# ============================================================
# TRANSCRIPT EXTRACTION (yt-dlp Python API)
# ============================================================
#
# Uses the yt_dlp Python package import directly. Root cause of the
# 1:29 PT video ingest failure: the operator's Windows PATH did not
# include the yt-dlp script, so the prior CLI shell-out raised
# FileNotFoundError even though `pip install yt-dlp` had succeeded.
# The Python API avoids PATH entirely -- if the package imports, the
# API is callable.
#
# Behavior preserved:
#   - auto-generated subtitles preferred, manual subtitles as fallback
#   - VTT parsed via the same dedupe-and-strip logic
#   - Transcript capped at _TRANSCRIPT_CAP chars
#   - Title + transcript in a single network round trip (collapsed
#     from the two prior CLI calls)
#   - All failure modes return (title, "", "error:<msg>") with the
#     manual-paste fallback referenced in the ingest_video error path.


def _vtt_to_text_from_string(raw: str) -> str:
    """Strip VTT timestamps/markup, deduplicate lines, return clean text.
    Module-level so the test suite can exercise it directly and so
    multiple callers can use the same parser."""
    lines: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("WEBVTT"):
            continue
        if re.match(r"^\d{2}:\d{2}:\d{2}\.\d{3}\s+-->\s+", line):
            continue
        if re.match(r"^\d{2}:\d{2}\.\d{3}\s+-->\s+", line):
            continue
        if re.match(r"^NOTE\b", line):
            continue
        if re.match(r"^STYLE\b", line):
            continue
        # Strip HTML tags like <c.color>, </c>, <00:00:01.000>
        line = re.sub(r"<[^>]+>", "", line)
        line = line.strip()
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    return " ".join(lines)


def _pick_subtitle_url(info: dict) -> tuple[str, str]:
    """Pick the best subtitle URL from a yt-dlp info dict.

    Preference order (matches the pre-refactor behavior):
      1) automatic_captions["en"...] / vtt entry
      2) subtitles["en"...] / vtt entry

    Returns (url, method) where method is 'auto_subs' or 'manual_subs',
    or ("", "") if nothing usable is found.
    """
    en_keys = ("en", "en-US", "en-GB", "en-orig", "en-auto")

    auto = info.get("automatic_captions") or {}
    for lang in en_keys:
        entries = auto.get(lang) or []
        for entry in entries:
            if entry.get("ext") == "vtt" and entry.get("url"):
                return entry["url"], "auto_subs"

    manual = info.get("subtitles") or {}
    for lang in en_keys:
        entries = manual.get(lang) or []
        for entry in entries:
            if entry.get("ext") == "vtt" and entry.get("url"):
                return entry["url"], "manual_subs"

    return "", ""


def _classify_ytdlp_error(msg: str) -> str:
    """Map a yt-dlp DownloadError message to an operator-facing error
    string. All strings include 'ingest_video_from_text' so the
    fallback path is discoverable from the message alone."""
    low = (msg or "").lower()
    if "private video" in low or "this video is private" in low:
        return ("video is private. Use ingest_video_from_text with a "
                "manually pasted transcript.")
    if "video unavailable" in low or "removed" in low or "deleted" in low:
        return ("video unavailable or removed. Use ingest_video_from_text "
                "with a manually pasted transcript.")
    if ("sign in to confirm" in low or "captcha" in low
            or "bot" in low or "not a bot" in low):
        return ("YouTube bot detection blocked the request. Use "
                "ingest_video_from_text with a manually pasted transcript.")
    if "rate" in low and "limit" in low:
        return ("YouTube rate limit hit. Wait a few minutes and retry, "
                "or use ingest_video_from_text.")
    if "timed out" in low or "timeout" in low:
        return ("network timeout reaching YouTube. Retry, or use "
                "ingest_video_from_text.")
    if "no such" in low or "invalid url" in low or "unsupported url" in low:
        return ("URL not recognised by yt-dlp. Use ingest_video_from_text "
                "with a manually pasted transcript.")
    # Generic fall-through still surfaces the manual fallback hint.
    short = msg.strip().replace("\n", " ")[:240]
    return (f"yt-dlp error: {short}. Use ingest_video_from_text with a "
            f"manually pasted transcript.")


def _fetch_video_info(url: str, video_id: str) -> tuple[str, str, str]:
    """Single Python-API call that returns (title, transcript, method).

    method is 'auto_subs' | 'manual_subs' | 'error:<msg>'.
    Single YoutubeDL.extract_info() call -- title + subtitle URLs
    come from the same info dict, the VTT is fetched via urllib.
    """
    try:
        from yt_dlp import YoutubeDL  # type: ignore
        from yt_dlp.utils import DownloadError  # type: ignore
    except ImportError as e:
        return "", "", (
            f"error:yt-dlp Python package not importable: {e}. "
            f"Install with: pip install yt-dlp --break-system-packages"
        )

    ydl_opts = {
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["en", "en-US", "en-GB"],
        "subtitlesformat": "vtt",
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        "extractor_retries": 2,
        "noplaylist": True,
    }

    info = None
    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except DownloadError as e:
        return "", "", f"error:{_classify_ytdlp_error(str(e))}"
    except Exception as e:
        return "", "", (
            f"error:yt-dlp exception {type(e).__name__}: "
            f"{str(e)[:240]}. Use ingest_video_from_text with a "
            f"manually pasted transcript."
        )

    if not isinstance(info, dict):
        return "", "", (
            "error:yt-dlp returned no info dict. Use "
            "ingest_video_from_text with a manually pasted transcript."
        )

    title = (info.get("title") or "").strip()[:200]

    sub_url, method = _pick_subtitle_url(info)
    if not sub_url:
        return title, "", (
            "error:no English subtitles available. The creator may have "
            "disabled captions. Use ingest_video_from_text with a "
            "manually pasted transcript."
        )

    try:
        req = _ur.Request(
            sub_url,
            headers={"User-Agent": "Mozilla/5.0 (Iron Mind/video ingest)"},
        )
        with _ur.urlopen(req, timeout=60) as r:
            raw_vtt = r.read().decode("utf-8", errors="replace")
    except Exception as e:
        return title, "", (
            f"error:subtitle download failed: {type(e).__name__}: "
            f"{str(e)[:240]}. Use ingest_video_from_text with a "
            f"manually pasted transcript."
        )

    txt = _vtt_to_text_from_string(raw_vtt)
    if len(txt) < 200:
        return title, "", (
            "error:subtitle text too short after parse "
            f"({len(txt)} chars). Use ingest_video_from_text with a "
            "manually pasted transcript."
        )

    return title, txt[:_TRANSCRIPT_CAP], method


def _fetch_video_title(url: str) -> str:
    """Title-only Python-API call. Used by ingest_video_from_text when
    the operator supplies a transcript but not a title. Returns an
    empty string on any failure so the caller can fall back to a
    generated placeholder."""
    try:
        from yt_dlp import YoutubeDL  # type: ignore
    except ImportError:
        return ""

    ydl_opts = {
        "skip_download": True,
        "writesubtitles": False,
        "writeautomaticsub": False,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 20,
        "extractor_retries": 1,
        "noplaylist": True,
        "extract_flat": "in_playlist",  # title-only metadata is enough
    }
    try:
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
        if isinstance(info, dict):
            return (info.get("title") or "").strip()[:200]
    except Exception:
        return ""
    return ""


# ============================================================
# AUTO-CLASSIFICATION
# ============================================================

# Channel / creator hints -> mode
_INVEST_EDU_CHANNELS = [
    "chris camillo", "iced coffee hour", "we study billionaires",
    "motley fool", "how money works", "rule one investing",
    "andrei jikh", "graham stephan", "meet kevin", "mark meldrum",
    "valueinvestingwithsrinvestments", "sven carlin", "joseph carlson",
    "dividend bull", "rational reminder", "shawn o'malley",
    "james clear", "investor education", "buffett", "munger",
]

_INVEST_EDU_TITLE_KWORDS = [
    "how to invest", "investing tutorial", "framework", "mental model",
    "explained", "for beginners", "masterclass", "course", "lesson",
    "theory", "philosophy", "principles", "strategy explained",
    "what is", "value investing", "dcf explained", "intrinsic value",
    "book review", "interview with", "talk with",
]

_SIGNAL_CHANNELS = [
    "cnbc", "bloomberg", "yahoo finance", "unusual whales",
    "market open", "jim cramer", "fast money", "halftime report",
    "macro voices", "alhambra investments", "jeff snider",
    "doomberg", "real vision", "forward guidance",
]

_SIGNAL_TITLE_KWORDS = [
    "breaking", "earnings", "quarterly results", "q1", "q2", "q3", "q4",
    "market update", "market analysis", "bull case", "bear case",
    "price target", "upgrade", "downgrade", "buy rating", "sell rating",
    "short report", "alpha", "catalyst", "thesis",
    "macro", "fomc", "fed", "cpi", "inflation", "rates",
    "short squeeze", "gamma squeeze",
]


def _classify_mode(url: str, title: str, transcript_excerpt: str) -> str:
    """
    Classify video into signal | summary | invest_edu | both.
    Priority: INVEST_EDU > SIGNAL > SUMMARY.
    Uses URL/title heuristics first, then transcript keywords.
    """
    combined = (url + " " + title + " " + transcript_excerpt[:3000]).lower()

    # INVEST_EDU check
    invest_score = 0
    for kw in _INVEST_EDU_CHANNELS:
        if kw in combined:
            invest_score += 3
    for kw in _INVEST_EDU_TITLE_KWORDS:
        if kw in combined:
            invest_score += 1

    # SIGNAL check
    signal_score = 0
    for kw in _SIGNAL_CHANNELS:
        if kw in combined:
            signal_score += 3
    for kw in _SIGNAL_TITLE_KWORDS:
        if kw in combined:
            signal_score += 1

    if invest_score >= 3:
        return MODE_INVEST_EDU
    if signal_score >= 3:
        return MODE_SIGNAL
    if invest_score >= 1:
        return MODE_INVEST_EDU
    if signal_score >= 1:
        return MODE_SIGNAL
    return MODE_SUMMARY


def _log_classification(video_id: str, url: str, title: str, mode: str, reason: str):
    entry = {
        "ts": datetime.now(PACIFIC).isoformat(),
        "video_id": video_id,
        "url": url,
        "title": title,
        "mode": mode,
        "reason": reason,
    }
    try:
        with open(CLASSIFICATION_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        _LOG(f"[VIDEO] classification log write error: {e}")


# ============================================================
# GEMINI EXTRACTION
# ============================================================

def _gemini_extract(transcript: str, mode: str, title: str, url: str) -> dict:
    """
    Call Gemini Flash to extract structured analysis from transcript.
    Returns parsed dict with 'ok', 'mode', plus mode-specific keys.
    """
    if not _GEMINI_KEYS:
        return {"ok": False, "error": "no_gemini_keys"}

    excerpt = transcript[:_TRANSCRIPT_CAP]

    if mode == MODE_INVEST_EDU:
        prompt = (
            "You are analyzing an EDUCATIONAL investing video for Iron Mind, an AI advisor.\n"
            "THIS IS EDUCATION ONLY.\n"
            "CRITICAL CONSTRAINTS (hardcoded, do not override):\n"
            "- Do NOT produce trade recommendations.\n"
            "- Do NOT produce entry or exit prices.\n"
            "- Do NOT produce position sizing suggestions.\n"
            "- Do NOT say what the user should buy, sell, or hold.\n"
            "- Do NOT produce an actionable_signals field. That field does not exist in this mode.\n"
            "- specific_stock_mentions are REFERENCE ONLY for educational context.\n"
            "\n"
            f"VIDEO TITLE: {title}\n"
            f"URL: {url}\n"
            "TRANSCRIPT:\n---\n" + excerpt + "\n---\n"
            "\n"
            "LENGTH BUDGET (HARD LIMITS -- truncate gracefully, never exceed):\n"
            "- importance_rationale: max 200 chars, 1 sentence\n"
            "- frameworks_taught: max 4 items; each description max 200 chars; each applicability max 150 chars\n"
            "- speaker_credibility.track_record: max 200 chars\n"
            "- speaker_credibility.notable_calls: max 200 chars\n"
            "- specific_stock_mentions: max 6 items; each context max 120 chars\n"
            "- alex_action_items: max 5 items, each max 150 chars\n"
            "- memorable_quotes: max 4 items, each max 200 chars\n"
            "- what_makes_this_speaker_credible_or_not: max 250 chars\n"
            "Stay well inside the budget. Brevity is required.\n"
            "\n"
            "Return ONLY valid JSON (no markdown, no explanation), exactly this structure:\n"
            "{\n"
            '  "importance_score": <int 0-10>,\n'
            '  "importance_rationale": "<1 sentence, max 200 chars>",\n'
            '  "frameworks_taught": [{"framework": "...", "description": "...", "applicability": "..."}],\n'
            '  "speaker_credibility": {"name": "...", "track_record": "...", "notable_calls": "..."},\n'
            '  "specific_stock_mentions": [{"ticker": "...", "context": "...", "mentioned_as": "example|case_study|reference"}],\n'
            '  "alex_action_items": ["<education-only, max 150 chars each>"],\n'
            '  "memorable_quotes": ["<max 200 chars each>"],\n'
            '  "what_makes_this_speaker_credible_or_not": "<max 250 chars>"\n'
            "}\n"
            "\n"
            "IMPORTANCE SCORING (be honest -- most videos score 3-6):\n"
            "10 = Paradigm-shifting framework that rewrites how you think about a category.\n"
            "8-9 = Serious new mental model or credibility signal from a proven operator.\n"
            "6-7 = Useful educational content. Worth watching when convenient.\n"
            "4-5 = Familiar territory, minor value add.\n"
            "1-3 = Recycled generic advice. Low signal.\n"
            "0 = Misleading, dangerous, or actively harmful.\n"
        )
    elif mode == MODE_SIGNAL:
        prompt = (
            "You are analyzing a video transcript for Iron Mind, an AI advisor for Alex Becerra.\n"
            "Identify ACTIONABLE SIGNALS with ruthless honesty.\n"
            "\n"
            f"VIDEO TITLE: {title}\n"
            f"URL: {url}\n"
            "TRANSCRIPT:\n---\n" + excerpt + "\n---\n"
            "\n"
            "LENGTH BUDGET (HARD LIMITS -- truncate gracefully, never exceed):\n"
            "- importance_rationale: max 200 chars, 1 sentence\n"
            "- actionable_signals: max 5 items; each signal max 200 chars; each evidence max 150 chars\n"
            "- key_quotes: max 4 items; each quote max 200 chars; each significance max 120 chars\n"
            "- concepts_worth_remembering: max 5 items, each max 120 chars\n"
            "- what_to_ignore: max 200 chars, 1 sentence\n"
            "Stay well inside the budget. Brevity is required.\n"
            "\n"
            "Return ONLY valid JSON (no markdown, no explanation), exactly this structure:\n"
            "{\n"
            '  "importance_score": <int 0-10>,\n'
            '  "importance_rationale": "<1 sentence, max 200 chars>",\n'
            '  "actionable_signals": [{"signal": "...", "domain": "investing|business_ops|fitness|mindset", "urgency": "high|medium|low", "evidence": "..."}],\n'
            '  "relevance_by_domain": {"investing": 0, "business_ops": 0, "fitness": 0, "mindset": 0},\n'
            '  "key_quotes": [{"quote": "...", "timestamp": "...", "significance": "..."}],\n'
            '  "concepts_worth_remembering": ["<max 120 chars each>"],\n'
            '  "what_to_ignore": "<1 sentence, max 200 chars>"\n'
            "}\n"
            "\n"
            "IMPORTANCE SCORING RUBRIC (force distribution away from 7-9 cluster):\n"
            "10 = You would wake Alex at 3 AM for this. Critical, time-sensitive.\n"
            "8-9 = Significantly changes investment thesis or strategy. Act within 48h.\n"
            "6-7 = Useful context. Act within 1-2 weeks or never.\n"
            "4-5 = Mildly relevant background. No action warranted.\n"
            "1-3 = Noise. Repetitive generic content.\n"
            "0 = Actively harmful or contradicts known good doctrine.\n"
            "DOMAIN RELEVANCE: Only score 7+ if the domain is a PRIMARY topic.\n"
            "Do NOT inflate. Most signal videos score 4-7.\n"
        )
    else:  # MODE_SUMMARY or MODE_BOTH
        prompt = (
            "You are creating a structured summary for Iron Mind, an AI advisor.\n"
            "Alex wants to know: is this video worth his time? What is the TL;DR?\n"
            "\n"
            f"VIDEO TITLE: {title}\n"
            f"URL: {url}\n"
            "TRANSCRIPT:\n---\n" + excerpt + "\n---\n"
            "\n"
            "LENGTH BUDGET (HARD LIMITS -- truncate gracefully, never exceed):\n"
            "- importance_rationale: max 200 chars, 1 sentence\n"
            "- topic_segments: max 6 items; each topic max 80 chars; each brief max 120 chars\n"
            "- clip_recommendations: max 4 items; each reason max 120 chars\n"
            "- sponsor_segments_to_skip: max 3 items\n"
            "- memorable_moments: max 4 items, each max 150 chars\n"
            "- best_quotes: max 3 items, each max 180 chars\n"
            "Stay well inside the budget. Brevity is required.\n"
            "\n"
            "Return ONLY valid JSON (no markdown, no explanation), exactly this structure:\n"
            "{\n"
            '  "importance_score": <int 0-10>,\n'
            '  "importance_rationale": "<1 sentence, max 200 chars>",\n'
            '  "topic_segments": [{"timestamp": "...", "topic": "...", "brief": "..."}],\n'
            '  "clip_recommendations": [{"start": "...", "end": "...", "reason": "..."}],\n'
            '  "sponsor_segments_to_skip": [{"start": "...", "end": "..."}],\n'
            '  "skim_time": "<e.g. 8 min>",\n'
            '  "memorable_moments": ["<max 150 chars each>"],\n'
            '  "best_quotes": ["<max 180 chars each>"]\n'
            "}\n"
            "\n"
            "IMPORTANCE SCORING (be honest -- most summary videos score 2-5):\n"
            "10 = Life-altering content Alex would rewatch monthly.\n"
            "7-9 = Highly entertaining or conceptually rich. Worth full watch.\n"
            "4-6 = Decent content, skim recommended clips.\n"
            "1-3 = Low density, skip or check highlights only.\n"
            "0 = Not worth any of his time.\n"
        )

    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            # 2026-05-26 truncation fix: raised from 4000 to 8192 so the
            # structured JSON has enough room to complete even with the
            # gemini-2.5-flash thinking-token overhead. Combined with the
            # explicit length budgets in the prompts above, the model has
            # both a bigger ceiling and a tighter target.
            "maxOutputTokens": 8192,
            "temperature": 0.3,
        },
    }
    data = json.dumps(payload).encode("utf-8")
    model = "gemini-2.5-flash"
    last_err = "unknown"

    for attempt in range(2):
        if attempt > 0:
            time.sleep(4)
        for key in _GEMINI_KEYS:
            url_api = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model}:generateContent?key={key}"
            )
            try:
                import urllib.request as _ur
                req = _ur.Request(
                    url_api, data=data,
                    headers={"Content-Type": "application/json"},
                )
                with _ur.urlopen(req, timeout=120) as r:
                    resp = json.loads(r.read())
                cands = resp.get("candidates", [])
                if not cands:
                    last_err = "no candidates"
                    continue
                raw_text = ""
                for part in cands[0].get("content", {}).get("parts", []):
                    if "text" in part:
                        raw_text += part["text"]
                raw_text = raw_text.strip()
                # Strip markdown code fences if present
                if raw_text.startswith("```"):
                    raw_text = re.sub(r"^```(?:json)?\n?", "", raw_text)
                    raw_text = re.sub(r"\n?```$", "", raw_text)
                parsed = json.loads(raw_text)
                parsed["ok"] = True
                parsed["mode"] = mode
                # Anti-contamination: strip forbidden fields from invest_edu
                if mode == MODE_INVEST_EDU:
                    parsed.pop("actionable_signals", None)
                    parsed.pop("compounder_score_input", None)
                    parsed.pop("trade_recommendation", None)
                    parsed.pop("position_sizing", None)
                return parsed
            except json.JSONDecodeError as e:
                last_err = f"json_decode: {e} raw={raw_text[:200]}"
                _LOG(f"[VIDEO] LLM JSON parse error: {last_err}")
                continue
            except Exception as e:
                last_err = str(e)
                continue

    return {"ok": False, "error": f"gemini_extract failed: {last_err}", "mode": mode}


# ============================================================
# PERSISTENCE
# ============================================================

def _persist(video_id: str, url: str, title: str, transcript: str,
             transcript_method: str, analysis: dict, mode: str) -> Path:
    """
    Save transcript + analysis + metadata under data/video_notes/<video_id>/.
    Returns the directory path.
    Anti-contamination: invest_edu analysis is stripped of forbidden fields before write.
    """
    out_dir = VIDEO_DIR / video_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # Metadata
    meta = {
        "video_id": video_id,
        "url": url,
        "title": title,
        "mode": mode,
        "transcript_method": transcript_method,
        "transcript_chars": len(transcript),
        "ingested_at": datetime.now(PACIFIC).isoformat(),
        "importance_score": analysis.get("importance_score", 0),
        "deleted": False,
        # FIREWALL DECLARATION: video-sourced content is quarantined from these paths
        "_anti_contamination": {
            "compounder_score_eligible": False,
            "dossier_engine_eligible": False,
            "kill_trigger_eligible": False,
            "position_sizing_eligible": False,
            "attribution_required": True,
        },
    }
    (out_dir / "metadata.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    # Transcript text (cap at 500K)
    if transcript:
        (out_dir / "transcript.txt").write_text(
            transcript[:_TRANSCRIPT_CAP], encoding="utf-8"
        )

    # Analysis — strip forbidden fields once more before write
    safe_analysis = dict(analysis)
    if mode == MODE_INVEST_EDU:
        for bad_key in ("actionable_signals", "compounder_score_input",
                        "trade_recommendation", "position_sizing"):
            safe_analysis.pop(bad_key, None)
    (out_dir / "analysis.json").write_text(
        json.dumps(safe_analysis, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    _LOG(f"[VIDEO] persisted {video_id} mode={mode} score={meta['importance_score']} dir={out_dir}")
    return out_dir


# ============================================================
# MAIN INGESTION ENTRY POINTS
# ============================================================

def ingest_video(url: str, *, mode: str = "auto", persist: bool = True) -> dict:
    """
    Full ingestion pipeline for a YouTube URL.
    Steps: extract ID -> fetch transcript via yt-dlp -> classify -> LLM extract -> persist.

    Returns dict with:
      ok, video_id, url, title, mode, importance_score, analysis, transcript_method
      On failure: ok=False, error=<str>, fallback_instructions=<str>
    """
    if mode not in _VALID_MODES:
        return {"ok": False, "error": f"invalid mode '{mode}'. Valid: {sorted(_VALID_MODES)}"}

    video_id = extract_video_id(url)
    if not video_id:
        return {"ok": False, "error": f"could not extract YouTube video ID from URL: {url}"}

    _LOG(f"[VIDEO] ingest_video start: video_id={video_id} mode={mode}")

    # Single Python-API call returns title + transcript + method.
    title, transcript, transcript_method = _fetch_video_info(url, video_id)
    if not title:
        title = f"YouTube video {video_id}"

    if transcript_method.startswith("error:"):
        err = transcript_method[len("error:"):]
        return {
            "ok": False,
            "video_id": video_id,
            "url": url,
            "title": title,
            "error": f"transcript_fetch_failed: {err}",
            "fallback_instructions": (
                "Use ingest_video_from_text(url, transcript_text) to "
                "provide the transcript manually. Copy the transcript "
                "from youtube.com/watch?v=" + video_id + " -> '...' -> "
                "Open transcript."
            ),
        }

    return _ingest_with_transcript(
        url=url, video_id=video_id, title=title,
        transcript=transcript, transcript_method=transcript_method,
        mode=mode, persist=persist,
    )


def ingest_video_from_text(url: str, transcript_text: str, *,
                           title: str | None = None, mode: str = "auto") -> dict:
    """
    Ingest when yt-dlp can't get the transcript.
    transcript_text: raw text pasted/copied by the user.

    Returns same shape as ingest_video().
    """
    if mode not in _VALID_MODES:
        return {"ok": False, "error": f"invalid mode '{mode}'. Valid: {sorted(_VALID_MODES)}"}

    video_id = extract_video_id(url)
    if not video_id:
        # Allow non-YouTube URLs — generate a hash-based ID
        import hashlib
        video_id = "v-" + hashlib.md5(url.encode()).hexdigest()[:8]

    if not title:
        title = _fetch_video_title(url) or f"Video {video_id}"

    if not transcript_text or len(transcript_text.strip()) < 100:
        return {"ok": False, "error": "transcript_text too short (< 100 chars)"}

    return _ingest_with_transcript(
        url=url, video_id=video_id, title=title,
        transcript=transcript_text[:_TRANSCRIPT_CAP],
        transcript_method="user_provided",
        mode=mode, persist=True,
    )


def _ingest_with_transcript(*, url: str, video_id: str, title: str,
                             transcript: str, transcript_method: str,
                             mode: str, persist: bool) -> dict:
    """Shared pipeline after transcript is available."""

    # Auto-classify if requested
    if mode == "auto":
        mode = _classify_mode(url, title, transcript)
        _log_classification(video_id, url, title, mode, reason="auto_classifier")
        _LOG(f"[VIDEO] auto-classified {video_id} as mode={mode}")
    else:
        _log_classification(video_id, url, title, mode, reason="user_override")

    # LLM extraction
    _LOG(f"[VIDEO] calling Gemini for extraction: video_id={video_id} mode={mode}")
    analysis = _gemini_extract(transcript, mode, title, url)
    if not analysis.get("ok"):
        err = analysis.get("error", "unknown")
        _LOG(f"[VIDEO] LLM extraction failed: {err}")
        # Persist with empty analysis so we at least have the transcript
        if persist:
            _persist(video_id, url, title, transcript, transcript_method,
                     {"ok": False, "mode": mode, "error": err}, mode)
        return {
            "ok": False,
            "video_id": video_id,
            "url": url,
            "title": title,
            "mode": mode,
            "error": f"llm_extraction_failed: {err}",
            "transcript_method": transcript_method,
            "transcript_chars": len(transcript),
        }

    # Persist
    if persist:
        _persist(video_id, url, title, transcript, transcript_method, analysis, mode)

    score = analysis.get("importance_score", 0)
    _LOG(f"[VIDEO] ingest complete: {video_id} score={score} mode={mode}")

    return {
        "ok": True,
        "video_id": video_id,
        "url": url,
        "title": title,
        "mode": mode,
        "importance_score": score,
        "importance_rationale": analysis.get("importance_rationale", ""),
        "transcript_method": transcript_method,
        "transcript_chars": len(transcript),
        "analysis": analysis,
    }


# ============================================================
# QUERY / MANAGEMENT API
# ============================================================

def _load_metadata(video_dir: Path) -> dict | None:
    meta_path = video_dir / "metadata.json"
    if not meta_path.exists():
        return None
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _load_analysis(video_dir: Path) -> dict | None:
    ana_path = video_dir / "analysis.json"
    if not ana_path.exists():
        return None
    try:
        return json.loads(ana_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def list_videos(n: int = 10, include_deleted: bool = False) -> list[dict]:
    """Return last `n` ingested videos sorted by ingested_at desc."""
    items = []
    if not VIDEO_DIR.exists():
        return items
    for d in VIDEO_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = _load_metadata(d)
        if meta is None:
            continue
        if not include_deleted and meta.get("deleted"):
            continue
        items.append(meta)
    items.sort(key=lambda x: x.get("ingested_at", ""), reverse=True)
    return items[:n]


def get_video(video_id: str) -> dict | None:
    """Return full record (metadata + analysis) for a video_id or partial match."""
    if not VIDEO_DIR.exists():
        return None
    # Exact match
    d = VIDEO_DIR / video_id
    if d.is_dir():
        meta = _load_metadata(d)
        if meta:
            meta["analysis"] = _load_analysis(d)
            return meta
    # Partial match
    for d in VIDEO_DIR.iterdir():
        if not d.is_dir():
            continue
        if d.name.startswith(video_id) or video_id in d.name:
            meta = _load_metadata(d)
            if meta:
                meta["analysis"] = _load_analysis(d)
                return meta
    return None


def search_videos(query: str) -> list[dict]:
    """Search video titles and analysis text for query. Returns matching metadata list."""
    q = query.lower()
    results = []
    if not VIDEO_DIR.exists():
        return results
    for d in VIDEO_DIR.iterdir():
        if not d.is_dir():
            continue
        meta = _load_metadata(d)
        if meta is None or meta.get("deleted"):
            continue
        haystack = (meta.get("title", "") + " " + meta.get("url", "")).lower()
        # Also search analysis text
        ana = _load_analysis(d)
        if ana:
            haystack += " " + json.dumps(ana).lower()
        if q in haystack:
            results.append(meta)
    results.sort(key=lambda x: x.get("ingested_at", ""), reverse=True)
    return results


def importance_audit(min_score: int = 0) -> list[dict]:
    """Return all videos with importance_score >= min_score, sorted desc."""
    items = [m for m in list_videos(n=9999, include_deleted=False)
             if m.get("importance_score", 0) >= min_score]
    items.sort(key=lambda x: x.get("importance_score", 0), reverse=True)
    return items


def delete_video(video_id: str) -> bool:
    """Soft-delete a video (set deleted=True in metadata). Returns True on success."""
    d = VIDEO_DIR / video_id
    if not d.is_dir():
        return False
    meta = _load_metadata(d)
    if meta is None:
        return False
    meta["deleted"] = True
    meta["deleted_at"] = datetime.now(PACIFIC).isoformat()
    (d / "metadata.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    _LOG(f"[VIDEO] soft-deleted {video_id}")
    return True


# ============================================================
# BACKGROUND INGEST (for auto-detect in message handler)
# ============================================================

# Failure classes whose Telegram notification is SUPPRESSED because the
# conversational summary (Path A in v6.py's YouTube auto-detect) has
# already shipped the operator-facing payload. The metadata extraction
# is a side pipeline; a "[VIDEO] Ingest failed" ping arriving after a
# successful summary is noise.
#
# 2026-05-26 1:48 PT: llm_extraction_failed leaked to Telegram even
# though the operator had already received the Pabrai-video summary.
# Disk-log only for this class.
_SUPPRESSED_NOTIFY_PREFIXES = (
    "llm_extraction_failed",
)


def _notify_for_ingest_result(result: dict, notify_fn) -> str:
    """Dispatch the background-ingest notification.

    Returns one of:
      - 'sent_success'      -- success ping sent to notify_fn
      - 'sent_failure'      -- failure ping sent to notify_fn
      - 'suppressed_failure' -- failure logged to disk, NOT sent
      - 'no_notifier'       -- notify_fn was None
      - 'no_result'         -- result was falsy

    Pure-Python; safe to call synchronously from tests without
    spinning up the background thread.
    """
    if not result:
        _LOG("[VIDEO] _notify_for_ingest_result: empty result, nothing to do")
        return "no_result"

    if result.get("ok"):
        if notify_fn is None:
            return "no_notifier"
        # 2026-05-26 2:09 PT change: auto-render the FULL summary on
        # ingest rather than the brief receipt + "/videos show <id>"
        # nudge. Operator explicitly asked for "the summary all the
        # time" -- having to type /videos show after every ingest is
        # the friction the renderer fix targets. The receipt fields
        # (mode/score/id) are now inside format_video_full_summary's
        # header.
        try:
            payload = format_video_full_summary(result)
        except Exception as e:
            _LOG(f"[VIDEO] full-summary render error, falling back to "
                 f"brief receipt: {e}")
            score = result.get("importance_score", 0)
            mode_actual = result.get("mode", "?")
            title = result.get("title", result.get("url", "?"))
            vid = result.get("video_id", "?")
            payload = (
                f"[VIDEO] Ingested: {title}\n"
                f"Mode: {mode_actual} | Score: {score}/10\n"
                f"ID: {vid}\n"
                f"/videos show {vid} for details"
            )
        try:
            notify_fn(payload)
        except Exception as e:
            _LOG(f"[VIDEO] notify_fn raised on success path: {e}")
        return "sent_success"

    err = result.get("error", "unknown") or "unknown"
    vid = result.get("video_id", "?")

    # Option D: llm_extraction_failed is metadata-only. The transcript
    # has already been persisted (see _ingest_with_transcript line
    # below the LLM failure branch). The conversational summary
    # already shipped via Path A. Don't add operator-visible noise.
    if any(err.startswith(prefix) for prefix in _SUPPRESSED_NOTIFY_PREFIXES):
        _LOG(
            f"[VIDEO] suppressed-class failure (no Telegram ping): "
            f"video_id={vid} err={err[:240]!r}"
        )
        return "suppressed_failure"

    if notify_fn is None:
        _LOG(f"[VIDEO] failure without notifier: {err[:240]}")
        return "no_notifier"

    fallback = result.get("fallback_instructions", "")
    msg = f"[VIDEO] Ingest failed: {err}"
    if fallback:
        msg += f"\n{fallback}"
    try:
        notify_fn(msg)
    except Exception as e:
        _LOG(f"[VIDEO] notify_fn raised on failure path: {e}")
    return "sent_failure"


def ingest_video_background(url: str, notify_fn=None, mode: str = "auto"):
    """
    Spawn a background thread to ingest a YouTube URL.
    notify_fn(msg: str) is called when done (e.g. tg_send).

    The notification dispatch is delegated to _notify_for_ingest_result
    so the discrimination logic (which failures get a Telegram ping vs
    which log silently to disk) is unit-testable without threading.
    """
    def _worker():
        try:
            result = ingest_video(url, mode=mode)
            _notify_for_ingest_result(result, notify_fn)
        except Exception as e:
            _LOG(f"[VIDEO] background ingest error: {e}")
            if notify_fn:
                try:
                    notify_fn(f"[VIDEO] background ingest error: {e}")
                except Exception:
                    pass

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return t


# ============================================================
# TELEGRAM OUTPUT FORMATTERS
# ============================================================
#
# 2026-05-26 2:09 PT bugfix:
# format_video_full_summary is the canonical renderer used by both
# /videos show and the auto-ingest receipt. The legacy per-mode
# formatters (format_signal_output / format_invest_edu_output /
# format_summary_output) are kept for backwards compatibility but
# /videos show now uses format_video_full_summary so every captured
# field surfaces instead of just the header + score + rationale that
# operator saw on the Camillo video.


def _truncate(s, n: int) -> str:
    """Soft-truncate a string to n chars, appending an ellipsis when cut.
    None/empty returns ''. Strips trailing whitespace before measuring."""
    if not s:
        return ""
    s = str(s).strip()
    if len(s) <= n:
        return s
    return s[: max(0, n - 1)].rstrip() + "..."


def _section(name: str, body_lines: list[str]) -> list[str]:
    """Emit a section header + body if body is non-empty. Two blank
    lines between sections (Step 33 aesthetic)."""
    if not body_lines:
        return []
    return ["", name, *body_lines]


def format_video_full_summary(record: dict) -> str:
    """Canonical /videos show + auto-ingest renderer.

    Surfaces every captured field from analysis.json grouped into
    operator-readable sections. Mobile-safe: no Unicode box-drawing,
    no emoji, two blank lines between sections (matches Step 33
    audit renderer aesthetic). Empty sections are omitted so a
    sparse analysis still produces a clean output.

    Accepts the `record` dict returned by get_video(video_id):
      record = {
        "video_id": ..., "url": ..., "title": ..., "mode": ...,
        "importance_score": ..., "ingested_at": ...,
        "analysis": {...}  # the rich gemini_extract dict
      }

    Returns a single plaintext string. Aims for under 4000 chars on
    a typical video so Telegram delivers in one message.
    """
    ana = (record or {}).get("analysis") or {}
    title = (record or {}).get("title") or "Unknown"
    vid = (record or {}).get("video_id") or "?"
    url = (record or {}).get("url") or ""
    mode = (record or {}).get("mode") or ana.get("mode") or "summary"
    score = ana.get("importance_score", record.get("importance_score", "?"))
    rationale = ana.get("importance_rationale") or ""

    # Per-field renderer caps. These mirror the LENGTH BUDGET hints
    # in _gemini_extract prompts but apply ALSO to pre-fix cache
    # entries (like the Camillo ingest) which may have longer values.
    CAP_FRAMEWORK_NAME = 80
    CAP_FRAMEWORK_DESC = 200
    CAP_QUOTE = 220
    CAP_TICKER_CTX = 130
    CAP_TRACK = 220
    CAP_NOTABLE = 220
    CAP_ACTION = 160
    CAP_CONCEPT = 130
    CAP_TOPIC_BRIEF = 130
    CAP_CLIP_REASON = 130
    CAP_SIGNAL = 220
    CAP_EVIDENCE = 160
    CAP_KQ_QUOTE = 220
    CAP_KQ_SIG = 120
    CAP_MOMENT = 170
    CAP_CRED_FOOTER = 280

    out: list[str] = []

    # ── Header ──
    out.append("VIDEO SUMMARY")
    out.append(f"Title: {title}")
    out.append(f"Mode: {mode}")
    out.append(f"Score: {score}/10")
    if rationale:
        out.append(f"Rationale: {rationale}")
    out.append(f"ID: {vid}")
    if mode == MODE_INVEST_EDU:
        out.append("[EDUCATION ONLY -- no trade signals]")

    # ── MENTAL MODELS / FRAMEWORKS (invest_edu) ──
    frameworks = ana.get("frameworks_taught") or []
    if frameworks:
        body = []
        for fw in frameworks[:5]:
            name = _truncate(fw.get("framework"), CAP_FRAMEWORK_NAME)
            desc = _truncate(fw.get("description"), CAP_FRAMEWORK_DESC)
            if not name:
                continue
            body.append(f"  - {name}")
            if desc:
                body.append(f"      {desc}")
        out.extend(_section("MENTAL MODELS / FRAMEWORKS", body))

    # ── ACTIONABLE SIGNALS (signal mode only) ──
    signals = ana.get("actionable_signals") or []
    if signals:
        body = []
        for s in signals[:5]:
            sig = _truncate(s.get("signal"), CAP_SIGNAL)
            if not sig:
                continue
            urg = (s.get("urgency") or "?").upper()
            dom = s.get("domain") or "?"
            body.append(f"  [{urg}] [{dom}] {sig}")
            evid = _truncate(s.get("evidence"), CAP_EVIDENCE)
            if evid:
                body.append(f"      Evidence: {evid}")
        out.extend(_section("ACTIONABLE SIGNALS", body))

    # ── KEY QUOTES (signal mode) ──
    key_quotes = ana.get("key_quotes") or []
    if key_quotes:
        body = []
        for kq in key_quotes[:4]:
            q = _truncate(kq.get("quote"), CAP_KQ_QUOTE)
            if not q:
                continue
            body.append(f'  - "{q}"')
            sig = _truncate(kq.get("significance"), CAP_KQ_SIG)
            if sig:
                body.append(f"      Why it matters: {sig}")
        out.extend(_section("KEY QUOTES", body))

    # ── CONCEPTS WORTH REMEMBERING (signal mode) ──
    concepts = ana.get("concepts_worth_remembering") or []
    if concepts:
        body = [f"  - {_truncate(c, CAP_CONCEPT)}" for c in concepts[:5]
                if _truncate(c, CAP_CONCEPT)]
        out.extend(_section("CONCEPTS WORTH REMEMBERING", body))

    # ── MEMORABLE QUOTES (invest_edu) ──
    mq = ana.get("memorable_quotes") or []
    if mq:
        body = [f'  - "{_truncate(q, CAP_QUOTE)}"' for q in mq[:5]
                if _truncate(q, CAP_QUOTE)]
        out.extend(_section("MEMORABLE QUOTES", body))

    # ── NAMED ENTITIES / TICKERS (invest_edu, also signal if present) ──
    mentions = ana.get("specific_stock_mentions") or []
    if mentions:
        body = []
        for m in mentions[:8]:
            ticker = (m.get("ticker") or "?").strip()
            if not ticker or ticker == "?":
                continue
            as_kind = m.get("mentioned_as") or "reference"
            ctx = _truncate(m.get("context"), CAP_TICKER_CTX)
            line = f"  - {ticker} [{as_kind}]"
            if ctx:
                line += f": {ctx}"
            body.append(line)
        out.extend(_section(
            "TICKERS MENTIONED (reference only, not signals)", body
        ))

    # ── TOPIC SEGMENTS (summary mode) ──
    segs = ana.get("topic_segments") or []
    if segs:
        body = []
        for seg in segs[:6]:
            ts = seg.get("timestamp") or "?"
            topic = _truncate(seg.get("topic"), 80)
            brief = _truncate(seg.get("brief"), CAP_TOPIC_BRIEF)
            if not topic:
                continue
            body.append(f"  {ts} - {topic}")
            if brief:
                body.append(f"      {brief}")
        out.extend(_section("TOPIC SEGMENTS", body))

    # ── RECOMMENDED CLIPS (summary mode) ──
    clips = ana.get("clip_recommendations") or []
    if clips:
        body = []
        for c in clips[:4]:
            start = c.get("start") or "?"
            end = c.get("end") or "?"
            reason = _truncate(c.get("reason"), CAP_CLIP_REASON)
            body.append(f"  {start} - {end}: {reason}")
        out.extend(_section("RECOMMENDED CLIPS", body))

    # ── MEMORABLE MOMENTS (summary mode) ──
    moments = ana.get("memorable_moments") or []
    if moments:
        body = [f"  - {_truncate(m, CAP_MOMENT)}" for m in moments[:4]
                if _truncate(m, CAP_MOMENT)]
        out.extend(_section("MEMORABLE MOMENTS", body))

    # ── BEST QUOTES (summary mode) ──
    bq = ana.get("best_quotes") or []
    if bq and not mq:  # avoid duplicate with MEMORABLE QUOTES
        body = [f'  - "{_truncate(q, CAP_QUOTE)}"' for q in bq[:4]
                if _truncate(q, CAP_QUOTE)]
        out.extend(_section("BEST QUOTES", body))

    # ── SPONSOR SEGMENTS TO SKIP (summary mode) ──
    sponsors = ana.get("sponsor_segments_to_skip") or []
    if sponsors:
        body = [
            f"  {s.get('start', '?')} - {s.get('end', '?')}"
            for s in sponsors[:3]
        ]
        out.extend(_section("SKIP (sponsors)", body))

    # ── SPEAKER CREDIBILITY (invest_edu) ──
    speaker = ana.get("speaker_credibility") or {}
    if speaker:
        body = []
        sp_name = (speaker.get("name") or "").strip()
        if sp_name:
            body.append(f"  Name: {sp_name}")
        track = _truncate(speaker.get("track_record"), CAP_TRACK)
        if track:
            body.append(f"  Track record: {track}")
        notable = _truncate(speaker.get("notable_calls"), CAP_NOTABLE)
        if notable:
            body.append(f"  Notable calls: {notable}")
        if body:
            out.extend(_section("SPEAKER CREDIBILITY", body))

    # ── ACTIONABLE TAKEAWAYS (invest_edu) ──
    actions = ana.get("alex_action_items") or []
    if actions:
        body = [f"  - {_truncate(a, CAP_ACTION)}" for a in actions[:5]
                if _truncate(a, CAP_ACTION)]
        out.extend(_section("ACTIONABLE TAKEAWAYS", body))

    # ── CREDIBILITY ASSESSMENT footer (invest_edu) ──
    cred_footer = ana.get("what_makes_this_speaker_credible_or_not") or ""
    cred_footer = _truncate(cred_footer, CAP_CRED_FOOTER)
    if cred_footer:
        out.extend(_section(
            "CREDIBILITY ASSESSMENT", [f"  {cred_footer}"]
        ))

    # ── What to ignore (signal mode) ──
    what_to_ignore = _truncate(ana.get("what_to_ignore"), 220)
    if what_to_ignore:
        out.extend(_section("WHAT TO IGNORE", [f"  {what_to_ignore}"]))

    # ── URL footer ──
    if url:
        out.append("")
        out.append(f"URL: {url}")

    return "\n".join(out)


def format_signal_output(analysis: dict, meta: dict) -> str:
    """Format signal mode analysis for Telegram (phone-readable plaintext)."""
    lines = []
    title = meta.get("title", "Unknown")
    vid = meta.get("video_id", "?")
    score = analysis.get("importance_score", "?")
    rationale = analysis.get("importance_rationale", "")

    lines.append(f"VIDEO SIGNAL ANALYSIS")
    lines.append(f"Title: {title}")
    lines.append(f"Score: {score}/10 -- {rationale}")
    lines.append(f"ID: {vid}")
    lines.append("")

    signals = analysis.get("actionable_signals", [])
    if signals:
        lines.append(f"SIGNALS ({len(signals)}):")
        for s in signals[:6]:
            urg = s.get("urgency", "?")
            dom = s.get("domain", "?")
            sig = s.get("signal", "")[:120]
            lines.append(f"  [{urg.upper()}] [{dom}] {sig}")
    else:
        lines.append("SIGNALS: none found")

    lines.append("")
    rel = analysis.get("relevance_by_domain", {})
    if rel:
        rel_parts = [f"{k}={v}" for k, v in sorted(rel.items(), key=lambda x: -x[1]) if v > 0]
        if rel_parts:
            lines.append("RELEVANCE: " + " | ".join(rel_parts))

    concepts = analysis.get("concepts_worth_remembering", [])
    if concepts:
        lines.append("")
        lines.append("CONCEPTS:")
        for c in concepts[:4]:
            lines.append(f"  - {str(c)[:100]}")

    ignore = analysis.get("what_to_ignore", "")
    if ignore:
        lines.append("")
        lines.append(f"IGNORE: {ignore[:120]}")

    return "\n".join(lines)


def format_invest_edu_output(analysis: dict, meta: dict) -> str:
    """Format invest_edu mode analysis for Telegram."""
    lines = []
    title = meta.get("title", "Unknown")
    vid = meta.get("video_id", "?")
    score = analysis.get("importance_score", "?")
    rationale = analysis.get("importance_rationale", "")

    lines.append("VIDEO -- INVESTMENT EDUCATION")
    lines.append(f"Title: {title}")
    lines.append(f"Score: {score}/10 -- {rationale}")
    lines.append(f"ID: {vid}")
    lines.append("[EDUCATION ONLY -- no trade signals]")
    lines.append("")

    speaker = analysis.get("speaker_credibility", {})
    if speaker:
        name = speaker.get("name", "Unknown")
        track = speaker.get("track_record", "")[:100]
        lines.append(f"SPEAKER: {name} -- {track}")
        lines.append("")

    frameworks = analysis.get("frameworks_taught", [])
    if frameworks:
        lines.append(f"FRAMEWORKS ({len(frameworks)}):")
        for fw in frameworks[:4]:
            name = fw.get("framework", "")[:60]
            desc = fw.get("description", "")[:100]
            lines.append(f"  {name}: {desc}")
    lines.append("")

    action_items = analysis.get("alex_action_items", [])
    if action_items:
        lines.append("EDUCATION ACTIONS:")
        for item in action_items[:4]:
            lines.append(f"  - {str(item)[:120]}")
    lines.append("")

    mentions = analysis.get("specific_stock_mentions", [])
    if mentions:
        lines.append(f"TICKERS MENTIONED (reference only, not signals):")
        for m in mentions[:6]:
            ticker = m.get("ticker", "")
            ctx = m.get("context", "")[:80]
            as_ = m.get("mentioned_as", "reference")
            lines.append(f"  {ticker} [{as_}]: {ctx}")

    return "\n".join(lines)


def format_summary_output(analysis: dict, meta: dict) -> str:
    """Format summary mode analysis for Telegram."""
    lines = []
    title = meta.get("title", "Unknown")
    vid = meta.get("video_id", "?")
    score = analysis.get("importance_score", "?")
    rationale = analysis.get("importance_rationale", "")
    skim = analysis.get("skim_time", "?")

    lines.append("VIDEO SUMMARY")
    lines.append(f"Title: {title}")
    lines.append(f"Score: {score}/10 -- {rationale}")
    lines.append(f"Skim time: {skim} | ID: {vid}")
    lines.append("")

    clips = analysis.get("clip_recommendations", [])
    if clips:
        lines.append(f"RECOMMENDED CLIPS ({len(clips)}):")
        for c in clips[:4]:
            start = c.get("start", "?")
            end = c.get("end", "?")
            reason = c.get("reason", "")[:80]
            lines.append(f"  {start} - {end}: {reason}")
    lines.append("")

    sponsors = analysis.get("sponsor_segments_to_skip", [])
    if sponsors:
        lines.append("SKIP (sponsors):")
        for s in sponsors[:3]:
            lines.append(f"  {s.get('start', '?')} - {s.get('end', '?')}")
    lines.append("")

    quotes = analysis.get("best_quotes", [])
    if quotes:
        lines.append("BEST QUOTES:")
        for q in quotes[:2]:
            lines.append(f"  \"{str(q)[:120]}\"")

    return "\n".join(lines)


def format_video_output(result: dict) -> str:
    """Format ingest result for Telegram, dispatching to correct formatter."""
    if not result.get("ok"):
        return f"[VIDEO] Error: {result.get('error', 'unknown')}"

    analysis = result.get("analysis", {})
    mode = result.get("mode", "summary")
    meta = {
        "video_id": result.get("video_id", "?"),
        "title": result.get("title", "Unknown"),
        "url": result.get("url", ""),
    }

    if mode == MODE_INVEST_EDU:
        return format_invest_edu_output(analysis, meta)
    elif mode == MODE_SIGNAL:
        return format_signal_output(analysis, meta)
    else:
        return format_summary_output(analysis, meta)
