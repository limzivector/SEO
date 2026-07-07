from __future__ import annotations
# tests/test_step20_video_ingestion.py
# Step 20 regression tests -- Dual-Mode Video Ingestion Skill
# 20 tests covering: module structure, URL extraction, classification,
# anti-contamination firewall, persistence, query API, Telegram formatters.
import json
import os
import sys
import tempfile
import shutil

# Add parent dir to path so we can import iron_mind_video
_REPO = os.path.join(os.path.dirname(os.path.abspath(
    globals().get("__file__", r"C:\Users\alexb\IronMind\tests\placeholder")
)), "..")
if not os.path.isdir(_REPO):
    _REPO = r"C:\Users\alexb\IronMind"
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import iron_mind_video as VID


# ── TEST 1: Module has required public API ──────────────────────────────────
def test_module_public_api():
    required = [
        "ingest_video", "ingest_video_from_text", "boot",
        "list_videos", "get_video", "search_videos",
        "importance_audit", "delete_video",
        "extract_video_id", "find_youtube_urls",
        "ingest_video_background",
    ]
    for fn in required:
        assert hasattr(VID, fn), f"Missing public API: {fn}"


# ── TEST 2: extract_video_id -- standard watch URL ──────────────────────────
def test_extract_video_id_watch():
    url = "https://www.youtube.com/watch?v=C-EyESBKImI"
    vid_id = VID.extract_video_id(url)
    assert vid_id == "C-EyESBKImI", f"Expected C-EyESBKImI, got {vid_id}"


# ── TEST 3: extract_video_id -- short URL ───────────────────────────────────
def test_extract_video_id_short():
    url = "https://youtu.be/dQw4w9WgXcQ"
    vid_id = VID.extract_video_id(url)
    assert vid_id == "dQw4w9WgXcQ", f"Expected dQw4w9WgXcQ, got {vid_id}"


# ── TEST 4: extract_video_id -- non-YouTube URL returns None ─────────────────
def test_extract_video_id_non_youtube():
    url = "https://example.com/some-page"
    assert VID.extract_video_id(url) is None


# ── TEST 5: find_youtube_urls -- finds multiple URLs in text ─────────────────
def test_find_youtube_urls_multiple():
    text = (
        "Check these out: https://www.youtube.com/watch?v=C-EyESBKImI "
        "and https://youtu.be/dQw4w9WgXcQ and some non-yt link https://example.com"
    )
    urls = VID.find_youtube_urls(text)
    assert len(urls) == 2, f"Expected 2 URLs, got {len(urls)}: {urls}"
    assert any("C-EyESBKImI" in u for u in urls)
    assert any("dQw4w9WgXcQ" in u for u in urls)


# ── TEST 6: find_youtube_urls -- empty text returns empty list ───────────────
def test_find_youtube_urls_empty():
    assert VID.find_youtube_urls("") == []
    assert VID.find_youtube_urls("No URLs here at all.") == []


# ── TEST 7: Auto-classification -- invest_edu fires for Iced Coffee Hour ─────
def test_classify_invest_edu_channel():
    url = "https://www.youtube.com/watch?v=C-EyESBKImI"
    title = "Chris Camillo Iced Coffee Hour Interview"
    mode = VID._classify_mode(url, title, "")
    assert mode == VID.MODE_INVEST_EDU, f"Expected invest_edu, got {mode}"


# ── TEST 8: Auto-classification -- signal fires for earnings content ──────────
def test_classify_signal_earnings():
    url = "https://www.youtube.com/watch?v=test123456A"
    title = "FICO Q2 Earnings Analysis -- Bull Case vs Bear Case"
    excerpt = "quarterly results showed earnings beat expectations price target upgrade"
    mode = VID._classify_mode(url, title, excerpt)
    assert mode == VID.MODE_SIGNAL, f"Expected signal, got {mode}"


# ── TEST 9: Auto-classification -- summary is default fallback ───────────────
def test_classify_summary_fallback():
    url = "https://www.youtube.com/watch?v=genericABCDE"
    title = "Random Vlog Day in My Life"
    mode = VID._classify_mode(url, title, "just some random content about daily life")
    assert mode == VID.MODE_SUMMARY, f"Expected summary fallback, got {mode}"


# ── TEST 10: invest_edu mode NEVER contains actionable_signals (firewall) ────
def test_no_actionable_signals_in_invest_edu():
    """LOAD-BEARING FIREWALL TEST. invest_edu analysis must not have actionable_signals."""
    # Simulate a poisoned LLM response that tries to sneak in actionable_signals
    poisoned_analysis = {
        "ok": True,
        "mode": VID.MODE_INVEST_EDU,
        "importance_score": 7,
        "importance_rationale": "Good framework taught",
        "frameworks_taught": [{"framework": "Social Arbitrage", "description": "...", "applicability": "..."}],
        "speaker_credibility": {"name": "Chris Camillo", "track_record": "...", "notable_calls": "..."},
        "specific_stock_mentions": [],
        "alex_action_items": ["Read Chris Camillo biography"],
        "memorable_quotes": [],
        "what_makes_this_speaker_credible_or_not": "Proven track record",
        # INJECTED POISON -- must be stripped:
        "actionable_signals": [{"signal": "BUY FICO at 1800", "domain": "investing", "urgency": "high", "evidence": "trust me"}],
        "trade_recommendation": "Buy 100 shares",
        "position_sizing": "50% of portfolio",
    }
    # Run through the persist + anti-contamination strip path via a temp dir
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        # Patch VIDEO_DIR temporarily
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            _out = VID._persist(
                video_id="test-firewall",
                url="https://youtu.be/C-EyESBKImI",
                title="Firewall Test",
                transcript="test transcript",
                transcript_method="test",
                analysis=poisoned_analysis,
                mode=VID.MODE_INVEST_EDU,
            )
            # Read the saved analysis and verify poison was stripped
            saved = json.loads((_out / "analysis.json").read_text(encoding="utf-8"))
            assert "actionable_signals" not in saved, (
                "FIREWALL BREACH: actionable_signals written to invest_edu analysis!"
            )
            assert "trade_recommendation" not in saved, (
                "FIREWALL BREACH: trade_recommendation written to invest_edu analysis!"
            )
            assert "position_sizing" not in saved, (
                "FIREWALL BREACH: position_sizing written to invest_edu analysis!"
            )
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 11: invest_edu metadata has anti_contamination flags ─────────────────
def test_invest_edu_metadata_anti_contamination_flags():
    """Metadata for invest_edu videos must declare all contamination flags as False."""
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            _out = VID._persist(
                video_id="test-edu-meta",
                url="https://youtu.be/test_edu",
                title="Edu Meta Test",
                transcript="",
                transcript_method="test",
                analysis={"ok": True, "mode": VID.MODE_INVEST_EDU, "importance_score": 5},
                mode=VID.MODE_INVEST_EDU,
            )
            meta = json.loads((_out / "metadata.json").read_text(encoding="utf-8"))
            ac = meta.get("_anti_contamination", {})
            assert ac.get("compounder_score_eligible") is False
            assert ac.get("dossier_engine_eligible") is False
            assert ac.get("kill_trigger_eligible") is False
            assert ac.get("position_sizing_eligible") is False
            assert ac.get("attribution_required") is True
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 12: signal mode has actionable_signals key ──────────────────────────
def test_signal_mode_has_actionable_signals():
    """Signal mode analysis should have actionable_signals (not stripped)."""
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        signal_analysis = {
            "ok": True,
            "mode": VID.MODE_SIGNAL,
            "importance_score": 6,
            "importance_rationale": "Market update",
            "actionable_signals": [{"signal": "Fed pivot signal", "domain": "investing", "urgency": "medium", "evidence": "FOMC minutes"}],
            "relevance_by_domain": {"investing": 7},
            "key_quotes": [],
            "concepts_worth_remembering": [],
            "what_to_ignore": "Sports scores",
        }
        try:
            _out = VID._persist(
                video_id="test-signal",
                url="https://youtu.be/test_sig",
                title="Signal Test",
                transcript="",
                transcript_method="test",
                analysis=signal_analysis,
                mode=VID.MODE_SIGNAL,
            )
            saved = json.loads((_out / "analysis.json").read_text(encoding="utf-8"))
            assert "actionable_signals" in saved, "Signal mode should retain actionable_signals"
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 13: list_videos returns sorted list ──────────────────────────────────
def test_list_videos_sorted():
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib, time
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            for i, (vid, ts) in enumerate([
                ("vid-A", "2026-05-01T10:00:00-07:00"),
                ("vid-B", "2026-05-03T10:00:00-07:00"),
                ("vid-C", "2026-05-02T10:00:00-07:00"),
            ]):
                d = VID.VIDEO_DIR / vid
                d.mkdir()
                meta = {"video_id": vid, "title": f"Test {vid}", "ingested_at": ts,
                        "mode": "summary", "importance_score": i, "deleted": False,
                        "_anti_contamination": {}}
                (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            items = VID.list_videos(n=10)
            assert len(items) == 3
            # Should be sorted newest first
            assert items[0]["video_id"] == "vid-B"
            assert items[1]["video_id"] == "vid-C"
            assert items[2]["video_id"] == "vid-A"
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 14: get_video returns correct record ─────────────────────────────────
def test_get_video_exact_match():
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            d = VID.VIDEO_DIR / "vid-XYZ"
            d.mkdir()
            meta = {"video_id": "vid-XYZ", "title": "My Test Video",
                    "ingested_at": "2026-05-25T00:00:00-07:00",
                    "mode": "invest_edu", "importance_score": 8, "deleted": False,
                    "_anti_contamination": {}}
            (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            result = VID.get_video("vid-XYZ")
            assert result is not None
            assert result["video_id"] == "vid-XYZ"
            assert result["title"] == "My Test Video"
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 15: get_video returns None for unknown ID ─────────────────────────────
def test_get_video_not_found():
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            result = VID.get_video("nonexistent-id")
            assert result is None
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 16: delete_video soft-deletes (does not remove files) ────────────────
def test_delete_video_soft():
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            d = VID.VIDEO_DIR / "del-test"
            d.mkdir()
            meta = {"video_id": "del-test", "title": "Delete Me", "deleted": False,
                    "ingested_at": "2026-05-25T00:00:00-07:00", "_anti_contamination": {}}
            (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            ok = VID.delete_video("del-test")
            assert ok is True
            # File should still exist
            assert (d / "metadata.json").exists()
            # But deleted flag should be set
            meta2 = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
            assert meta2.get("deleted") is True
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 17: search_videos finds by title keyword ─────────────────────────────
def test_search_videos_by_title():
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            for vid, title in [("v1", "Social Arbitrage Framework"), ("v2", "Morning Routine")]:
                d = VID.VIDEO_DIR / vid
                d.mkdir()
                meta = {"video_id": vid, "title": title, "url": "", "deleted": False,
                        "ingested_at": "2026-05-25T00:00:00-07:00", "_anti_contamination": {}}
                (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            results = VID.search_videos("social arbitrage")
            assert len(results) == 1
            assert results[0]["video_id"] == "v1"
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 18: importance_audit sorts by score ──────────────────────────────────
def test_importance_audit_sorted():
    with tempfile.TemporaryDirectory() as tmp:
        import pathlib
        original_dir = VID.VIDEO_DIR
        VID.VIDEO_DIR = pathlib.Path(tmp) / "video_notes"
        VID.VIDEO_DIR.mkdir(parents=True, exist_ok=True)
        try:
            scores = [3, 9, 6, 1]
            for i, score in enumerate(scores):
                vid = f"audit-{i}"
                d = VID.VIDEO_DIR / vid
                d.mkdir()
                meta = {"video_id": vid, "title": f"Video {i}", "importance_score": score,
                        "deleted": False, "ingested_at": "2026-05-25T00:00:00-07:00",
                        "_anti_contamination": {}}
                (d / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            items = VID.importance_audit(min_score=0)
            assert len(items) == 4
            # Must be sorted descending
            sorted_scores = [m["importance_score"] for m in items]
            assert sorted_scores == sorted(scores, reverse=True), f"Not sorted: {sorted_scores}"
        finally:
            VID.VIDEO_DIR = original_dir


# ── TEST 19: format_invest_edu_output never mentions trade signals ─────────────
def test_no_video_input_to_dossier_engine():
    """
    LOAD-BEARING FIREWALL TEST.
    invest_edu formatted output must NOT contain trade signal language.
    This is the structural guard against video content entering the dossier engine.
    """
    edu_analysis = {
        "ok": True,
        "mode": VID.MODE_INVEST_EDU,
        "importance_score": 8,
        "importance_rationale": "Teaches social arbitrage framework",
        "frameworks_taught": [{"framework": "Social Arbitrage", "description": "Exploiting info asymmetry in consumer trends", "applicability": "Pre-public trend identification"}],
        "speaker_credibility": {"name": "Chris Camillo", "track_record": "1000x returns in 15 years", "notable_calls": "GameStop 2020 via social signals"},
        "specific_stock_mentions": [{"ticker": "GME", "context": "Example of social arbitrage in action", "mentioned_as": "case_study"}],
        "alex_action_items": ["Research social arbitrage methodology", "Read Chris Camillo biography"],
        "memorable_quotes": ["Bet on human behavior, not financial models"],
        "what_makes_this_speaker_credible_or_not": "Documented 15-year track record with audited returns",
    }
    meta = {"video_id": "C-EyESBKImI", "title": "Iced Coffee Hour -- Chris Camillo", "url": "https://youtu.be/C-EyESBKImI"}
    output = VID.format_invest_edu_output(edu_analysis, meta)

    # Must NOT contain dossier-engine-contaminating language
    output_lower = output.lower()
    forbidden_phrases = [
        "buy signal", "sell signal", "entry price", "exit price",
        "position size", "shares to buy", "trade now",
        "actionable_signals",  # field name itself
    ]
    for phrase in forbidden_phrases:
        assert phrase not in output_lower, (
            f"FIREWALL BREACH: invest_edu output contains '{phrase}'"
        )

    # Must contain education header
    assert "education" in output_lower or "invest" in output_lower
    # Must NOT claim it has actionable signals
    assert "actionable_signals" not in output


# ── TEST 20: ingest_video_from_text handles short transcript gracefully ────────
def test_ingest_video_from_text_short_transcript_error():
    result = VID.ingest_video_from_text(
        url="https://youtu.be/C-EyESBKImI",
        transcript_text="too short",
    )
    assert result.get("ok") is False
    assert "transcript_text" in result.get("error", "") or "short" in result.get("error", "").lower()


if __name__ == "__main__":
    tests = [
        test_module_public_api,
        test_extract_video_id_watch,
        test_extract_video_id_short,
        test_extract_video_id_non_youtube,
        test_find_youtube_urls_multiple,
        test_find_youtube_urls_empty,
        test_classify_invest_edu_channel,
        test_classify_signal_earnings,
        test_classify_summary_fallback,
        test_no_actionable_signals_in_invest_edu,
        test_invest_edu_metadata_anti_contamination_flags,
        test_signal_mode_has_actionable_signals,
        test_list_videos_sorted,
        test_get_video_exact_match,
        test_get_video_not_found,
        test_delete_video_soft,
        test_search_videos_by_title,
        test_importance_audit_sorted,
        test_no_video_input_to_dossier_engine,
        test_ingest_video_from_text_short_transcript_error,
    ]
    passed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{passed}/{len(tests)} passed")
    if passed < len(tests):
        sys.exit(1)
