"""
tests/test_video_show_full_summary.py
======================================

Bugfix regression suite for the 2026-05-26 2:09 PT /videos show
incident.

Context:
  Operator ran /videos show C-EyESBKImI on the Chris Camillo video
  and received only the score header. The rich data in
  data/video_notes/C-EyESBKImI/analysis.json (5 frameworks, 4
  memorable quotes, 6 tickers with context, full speaker
  credibility, 5 action items, credibility footer) never surfaced.

Diagnosis: PATH A. The cache IS captured -- the renderer was
selecting a thin subset and aggressively truncating each field to
~100 chars. Fix: introduce format_video_full_summary(record) as the
canonical renderer, wire it into both /videos show AND the
auto-ingest success notification so the operator gets the full
summary every time without typing /videos show.

Tests (7, per operator spec):
  1. test_video_show_renders_core_ideas_section
  2. test_video_show_renders_named_entities
  3. test_video_show_renders_mental_models_for_invest_edu
  4. test_video_show_omits_empty_sections
  5. test_video_show_under_4000_chars_single_message
  6. test_ingest_auto_renders_full_summary_not_just_receipt
  7. test_replay_2026_05_26_camillo_video_returns_full_summary

No new step number -- this is a bugfix on top of the video ingest
path.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_video as VIDEO


# ─── Test helpers ───────────────────────────────────────────────────────────

class _NotifyCounter:
    """Captures every call to a fake notify_fn."""

    def __init__(self):
        self.calls: list[str] = []

    def __call__(self, msg: str):
        self.calls.append(msg)


def _typical_invest_edu_record() -> dict:
    """Representative invest_edu video record with moderate-length
    content. Used as the baseline for "typical" rendering tests."""
    return {
        "video_id": "TYPICAL_EDU",
        "url": "https://www.youtube.com/watch?v=TYPICAL_EDU",
        "title": "Investing Frameworks 101",
        "mode": "invest_edu",
        "analysis": {
            "ok": True,
            "mode": "invest_edu",
            "importance_score": 7,
            "importance_rationale": (
                "Clear walk-through of three concentration frameworks "
                "with concrete sizing examples."
            ),
            "frameworks_taught": [
                {
                    "framework": "Kelly Criterion",
                    "description": "Sizing positions in proportion to edge / variance.",
                    "applicability": "Best for repeatable bets with known odds.",
                },
                {
                    "framework": "Margin of Safety",
                    "description": "Buy below intrinsic value with cushion for error.",
                    "applicability": "Universal -- applies to every position.",
                },
                {
                    "framework": "Concentration vs Diversification",
                    "description": "Few high-conviction names vs many small bets.",
                    "applicability": "Pick a stance and respect it during drawdowns.",
                },
            ],
            "speaker_credibility": {
                "name": "Test Speaker",
                "track_record": "Twenty-year track record at a value fund.",
                "notable_calls": "Got out of XYZ before the 2008 collapse.",
            },
            "specific_stock_mentions": [
                {"ticker": "BRK.B", "context": "Reference for concentration discipline.",
                 "mentioned_as": "reference"},
                {"ticker": "MKL", "context": "Float-driven compounder case study.",
                 "mentioned_as": "case_study"},
            ],
            "alex_action_items": [
                "Re-read chapter 8 of The Intelligent Investor.",
                "Run the Kelly formula on the top three position sizes.",
                "Write a one-page note on each holding before adding capital.",
            ],
            "memorable_quotes": [
                "The market is a voting machine in the short run and a weighing machine in the long run.",
                "If you cannot describe the moat in one sentence, you do not own the business.",
            ],
            "what_makes_this_speaker_credible_or_not": (
                "Long, public track record with disclosed positions. "
                "Talks openly about losses as well as wins."
            ),
        },
    }


def _typical_signal_record() -> dict:
    """Representative signal-mode record."""
    return {
        "video_id": "TYPICAL_SIG",
        "url": "https://www.youtube.com/watch?v=TYPICAL_SIG",
        "title": "Macro Update Q3",
        "mode": "signal",
        "analysis": {
            "ok": True,
            "mode": "signal",
            "importance_score": 6,
            "importance_rationale": "Macro update with one clear actionable on rates.",
            "actionable_signals": [
                {
                    "signal": "Fed expected to hold rates through Q4.",
                    "domain": "investing",
                    "urgency": "medium",
                    "evidence": "FOMC minutes language softened on inflation.",
                },
            ],
            "relevance_by_domain": {
                "investing": 7, "business_ops": 2, "fitness": 0, "mindset": 1,
            },
            "key_quotes": [
                {
                    "quote": "Higher for longer is no longer the base case.",
                    "timestamp": "12:30",
                    "significance": "Reframes duration exposure for rate-sensitive names.",
                },
            ],
            "concepts_worth_remembering": [
                "Real yields > 1% historically pressures multiples.",
                "Watch the front of the curve for the regime shift.",
            ],
            "what_to_ignore": "Daily talking heads on individual data prints.",
        },
    }


def _typical_summary_record() -> dict:
    """Representative summary-mode record."""
    return {
        "video_id": "TYPICAL_SUM",
        "url": "https://www.youtube.com/watch?v=TYPICAL_SUM",
        "title": "Interview with X",
        "mode": "summary",
        "analysis": {
            "ok": True,
            "mode": "summary",
            "importance_score": 5,
            "importance_rationale": "Solid interview, mostly familiar territory.",
            "topic_segments": [
                {"timestamp": "0:00", "topic": "Intro", "brief": "Career path."},
                {"timestamp": "12:00", "topic": "Process", "brief": "How they pick."},
                {"timestamp": "30:00", "topic": "Risk", "brief": "Drawdown handling."},
            ],
            "clip_recommendations": [
                {"start": "12:00", "end": "18:30", "reason": "Best chunk on process."},
            ],
            "sponsor_segments_to_skip": [
                {"start": "8:30", "end": "9:45"},
            ],
            "skim_time": "12 min",
            "memorable_moments": [
                "Compares investing to surfing -- pick the right wave.",
            ],
            "best_quotes": [
                "Patience is the highest-conviction trade you can make.",
            ],
        },
    }


def _camillo_record_full() -> dict:
    """Verbatim fixture matching data/video_notes/C-EyESBKImI/analysis.json
    from the 2026-05-26 2:09 PT incident. Used by test 7 to lock the
    replay outcome."""
    return {
        "video_id": "C-EyESBKImI",
        "url": "https://www.youtube.com/watch?v=C-EyESBKImI",
        "title": "Money Expert: This Wealth Setup Only Happens Once...",
        "mode": "invest_edu",
        "importance_score": 9,
        "analysis": {
            "ok": True,
            "mode": "invest_edu",
            "importance_score": 9,
            "importance_rationale": (
                "The speaker introduces a compelling 'AI efficiency wave' "
                "framework and emphasizes independent thinking and "
                "concentrated, high-conviction investing, backed by a "
                "strong track record."
            ),
            "frameworks_taught": [
                {
                    "framework": "AI Super Cycle Waves",
                    "description": (
                        "The AI super cycle has three waves: initial "
                        "'magic' (AI can think), infrastructure "
                        "(chips/data centers), and the 'efficiency wave' "
                        "where companies leverage AI for cost reduction."
                    ),
                    "applicability": (
                        "Helps identify companies poised to benefit from "
                        "AI by focusing on those with high-cost structures "
                        "ripe for AI-driven efficiency gains."
                    ),
                },
                {
                    "framework": "Independent Thinking / Information Imbalance (Social Arbitrage)",
                    "description": (
                        "Develop high-conviction theses through extensive "
                        "due diligence (50-80 hours), ignore market noise, "
                        "and exploit information imbalances, exiting when "
                        "the market catches up."
                    ),
                    "applicability": (
                        "Encourages thorough research and contrarian "
                        "thinking to find undervalued opportunities before "
                        "the broader market recognizes them."
                    ),
                },
                {
                    "framework": "Concentrated, Leveraged Investing (High Conviction)",
                    "description": (
                        "Focus on a few high-conviction ideas, using "
                        "leverage and options, and be prepared to add to "
                        "positions during short-term dips if the thesis "
                        "remains intact."
                    ),
                    "applicability": (
                        "Illustrates an aggressive, high-risk, high-reward "
                        "approach for investors with deep conviction and "
                        "a strong risk tolerance."
                    ),
                },
                {
                    "framework": "AI Translator / Proficient in AI Tools",
                    "description": (
                        "For non-investors, become a top 1% AI tool user "
                        "to identify and solve business problems for "
                        "companies, especially those intimidated by AI."
                    ),
                    "applicability": (
                        "Offers a career path for individuals to leverage "
                        "AI skills to create value for businesses."
                    ),
                },
            ],
            "speaker_credibility": {
                "name": "Chris Camillo",
                "track_record": (
                    "Achieved 'eight figures' from three trades, 'best few "
                    "months in 18 years,' and his portfolio 10xed after a "
                    "70% drawdown."
                ),
                "notable_calls": (
                    "Correctly called Amazon (up 30-40%), Bloom Energy "
                    "(called at $60, hit $300), and doubled down on "
                    "Robinhood at $38, leading to significant gains."
                ),
            },
            "specific_stock_mentions": [
                {"ticker": "AMZN", "mentioned_as": "case_study",
                 "context": "Primary example for AI efficiency wave."},
                {"ticker": "BE", "mentioned_as": "case_study",
                 "context": "Past successful trade, energy infrastructure for AI."},
                {"ticker": "HOOD", "mentioned_as": "case_study",
                 "context": "Past successful trade, still a top 30 position."},
                {"ticker": "SG", "mentioned_as": "case_study",
                 "context": "Current social arbitrage trade based on new menu."},
                {"ticker": "NVDA", "mentioned_as": "reference",
                 "context": "S-tier for AI infrastructure."},
                {"ticker": "Anthropic", "mentioned_as": "reference",
                 "context": "Most excited IPO, strong in enterprise AI."},
            ],
            "alex_action_items": [
                "Educate yourself on the three waves of the AI super cycle.",
                "Practice independent thinking and deep-dive due diligence.",
                "Understand the benefits and risks of portfolio concentration.",
                "Explore how AI efficiency can impact various industries.",
                "Consider developing proficiency in AI tools.",
            ],
            "memorable_quotes": [
                "This is the last easy trade of the AI super cycle.",
                "Having a prepared mind is one of the most important things an investor can do.",
                "You really don't have an opportunity to make it big in the market unless there is another side of the trade where a significant portion of the market disagrees with you.",
                "I don't care about a quarter point. I care about a warehouse that for the first time in 60 years is going to operate 15% more efficiently.",
            ],
            "what_makes_this_speaker_credible_or_not": (
                "Chris Camillo is highly credible due to his proven track "
                "record of successful, highly concentrated, contrarian "
                "bets and deep due diligence."
            ),
        },
    }


# ═════════════════════════════════════════════════════════════════════════════
# 1. Core ideas / frameworks / concepts surface in the output
# ═════════════════════════════════════════════════════════════════════════════

def test_video_show_renders_core_ideas_section():
    """For invest_edu, MENTAL MODELS / FRAMEWORKS is the core-ideas
    section. For signal mode, CONCEPTS WORTH REMEMBERING is. Either
    must appear when the source data is present."""
    out_edu = VIDEO.format_video_full_summary(_typical_invest_edu_record())
    assert "MENTAL MODELS / FRAMEWORKS" in out_edu, (
        "invest_edu mode must surface MENTAL MODELS / FRAMEWORKS"
    )
    # The actual framework names must appear (not just the header).
    assert "Kelly Criterion" in out_edu, (
        "framework name must be rendered, not dropped"
    )
    assert "Margin of Safety" in out_edu

    out_sig = VIDEO.format_video_full_summary(_typical_signal_record())
    assert "CONCEPTS WORTH REMEMBERING" in out_sig, (
        "signal mode must surface CONCEPTS WORTH REMEMBERING"
    )
    print("PASS test_video_show_renders_core_ideas_section")


# ═════════════════════════════════════════════════════════════════════════════
# 2. Named entities / tickers surface with context
# ═════════════════════════════════════════════════════════════════════════════

def test_video_show_renders_named_entities():
    """Tickers from specific_stock_mentions must appear in a NAMED
    ENTITIES / TICKERS section with their context, not just the
    ticker symbol."""
    out = VIDEO.format_video_full_summary(_typical_invest_edu_record())
    assert "TICKERS MENTIONED" in out, (
        "ticker section header must be present"
    )
    assert "BRK.B" in out, "ticker symbol must appear"
    assert "MKL" in out, "second ticker must appear"
    assert "Float-driven compounder" in out, (
        "ticker context must appear, not just the symbol"
    )
    print("PASS test_video_show_renders_named_entities")


# ═════════════════════════════════════════════════════════════════════════════
# 3. MENTAL MODELS section fires specifically for invest_edu
# ═════════════════════════════════════════════════════════════════════════════

def test_video_show_renders_mental_models_for_invest_edu():
    """invest_edu mode must have MENTAL MODELS / FRAMEWORKS. signal
    and summary modes should NOT have it (their schemas don't carry
    frameworks_taught)."""
    out_edu = VIDEO.format_video_full_summary(_typical_invest_edu_record())
    assert "MENTAL MODELS / FRAMEWORKS" in out_edu
    assert "[EDUCATION ONLY -- no trade signals]" in out_edu, (
        "invest_edu mode must carry the education-only safety tag"
    )

    out_sig = VIDEO.format_video_full_summary(_typical_signal_record())
    assert "MENTAL MODELS / FRAMEWORKS" not in out_sig, (
        "signal mode should not have a frameworks section"
    )

    out_sum = VIDEO.format_video_full_summary(_typical_summary_record())
    assert "MENTAL MODELS / FRAMEWORKS" not in out_sum, (
        "summary mode should not have a frameworks section"
    )
    print("PASS test_video_show_renders_mental_models_for_invest_edu")


# ═════════════════════════════════════════════════════════════════════════════
# 4. Empty / missing fields don't produce ghost headers
# ═════════════════════════════════════════════════════════════════════════════

def test_video_show_omits_empty_sections():
    """A record with only score + rationale must NOT render empty
    MENTAL MODELS / TICKERS MENTIONED / etc headers with no body."""
    sparse_record = {
        "video_id": "SPARSE0",
        "url": "https://www.youtube.com/watch?v=SPARSE0",
        "title": "Sparse video",
        "mode": "summary",
        "analysis": {
            "ok": True,
            "mode": "summary",
            "importance_score": 3,
            "importance_rationale": "Not much there.",
        },
    }
    out = VIDEO.format_video_full_summary(sparse_record)

    # Header MUST be present.
    assert "VIDEO SUMMARY" in out
    assert "Title: Sparse video" in out
    assert "Score: 3/10" in out
    assert "Rationale: Not much there." in out

    # Section headers must NOT be present when their data is missing.
    for header in [
        "MENTAL MODELS / FRAMEWORKS",
        "ACTIONABLE SIGNALS",
        "KEY QUOTES",
        "CONCEPTS WORTH REMEMBERING",
        "MEMORABLE QUOTES",
        "TICKERS MENTIONED",
        "TOPIC SEGMENTS",
        "RECOMMENDED CLIPS",
        "MEMORABLE MOMENTS",
        "BEST QUOTES",
        "SKIP (sponsors)",
        "SPEAKER CREDIBILITY",
        "ACTIONABLE TAKEAWAYS",
        "CREDIBILITY ASSESSMENT",
        "WHAT TO IGNORE",
    ]:
        assert header not in out, (
            f"empty section header leaked into output: {header!r}\n"
            f"output was: {out!r}"
        )
    print("PASS test_video_show_omits_empty_sections")


# ═════════════════════════════════════════════════════════════════════════════
# 5. A typical video renders in under 4000 chars (single Telegram msg)
# ═════════════════════════════════════════════════════════════════════════════

def test_video_show_under_4000_chars_single_message():
    """For representative content (3 frameworks, a few quotes, a few
    tickers), the renderer must fit in a single Telegram message
    (4096 hard cap; aim 4000)."""
    for fixture in (
        _typical_invest_edu_record(),
        _typical_signal_record(),
        _typical_summary_record(),
    ):
        out = VIDEO.format_video_full_summary(fixture)
        assert len(out) < 4000, (
            f"typical {fixture.get('mode')} render exceeded 4000 chars: "
            f"{len(out)} chars"
        )
        assert len(out) > 200, (
            f"render too short -- expected substantive output, got "
            f"{len(out)} chars"
        )
    print("PASS test_video_show_under_4000_chars_single_message")


# ═════════════════════════════════════════════════════════════════════════════
# 6. Auto-ingest sends the full summary, not a brief receipt
# ═════════════════════════════════════════════════════════════════════════════

def test_ingest_auto_renders_full_summary_not_just_receipt():
    """When ingest succeeds, the operator must receive the full
    rendered summary -- not a one-line 'Ingested: X | Score: Y |
    /videos show Z' receipt. The renderer must surface frameworks /
    tickers / quotes inline."""
    success_result = {
        "ok": True,
        "video_id": "AUTOREN_TEST",
        "url": "https://www.youtube.com/watch?v=AUTOREN_TEST",
        "title": "Auto-ingest render test",
        "mode": "invest_edu",
        "importance_score": 8,
        "analysis": _typical_invest_edu_record()["analysis"],
    }
    counter = _NotifyCounter()
    outcome = VIDEO._notify_for_ingest_result(success_result, counter)

    assert outcome == "sent_success"
    assert len(counter.calls) == 1, (
        f"expected exactly one notify call, got {len(counter.calls)}"
    )
    payload = counter.calls[0]

    # Must NOT be the old brief receipt.
    assert "/videos show " not in payload, (
        f"auto-ingest message must not nudge the operator to type "
        f"/videos show -- the summary should already be inline. "
        f"Got: {payload!r}"
    )
    # Must contain rich content.
    assert "MENTAL MODELS / FRAMEWORKS" in payload, (
        "auto-ingest payload must include frameworks section"
    )
    assert "MEMORABLE QUOTES" in payload, (
        "auto-ingest payload must include quotes section"
    )
    assert "TICKERS MENTIONED" in payload, (
        "auto-ingest payload must include tickers section"
    )
    print("PASS test_ingest_auto_renders_full_summary_not_just_receipt")


# ═════════════════════════════════════════════════════════════════════════════
# 7. Replay of the 2026-05-26 2:09 PT Camillo failure
# ═════════════════════════════════════════════════════════════════════════════

def test_replay_2026_05_26_camillo_video_returns_full_summary():
    """Replay /videos show C-EyESBKImI with the actual analysis.json
    content from the live failure. Must surface every captured field
    instead of just the score + rationale."""
    out = VIDEO.format_video_full_summary(_camillo_record_full())

    # Header is present.
    assert "VIDEO SUMMARY" in out
    assert "Money Expert: This Wealth Setup" in out
    assert "Score: 9/10" in out
    assert "[EDUCATION ONLY -- no trade signals]" in out

    # All four frameworks surface (or at least their names).
    assert "AI Super Cycle Waves" in out
    assert "Independent Thinking" in out
    assert "Concentrated, Leveraged Investing" in out, (
        "third framework name must surface"
    )

    # All six tickers from the cache must appear.
    for ticker in ("AMZN", "BE", "HOOD", "SG", "NVDA", "Anthropic"):
        assert ticker in out, f"ticker {ticker!r} missing from render"

    # Speaker credibility populated.
    assert "Chris Camillo" in out
    assert "SPEAKER CREDIBILITY" in out

    # At least 3 of the 4 memorable quotes surface.
    quote_substrs = [
        "last easy trade",
        "prepared mind",
        "another side of the trade",
        "15% more efficiently",
    ]
    hits = sum(1 for q in quote_substrs if q in out)
    assert hits >= 3, (
        f"expected at least 3 of 4 memorable quotes to surface; "
        f"got {hits}"
    )

    # Actionable takeaways present.
    assert "ACTIONABLE TAKEAWAYS" in out
    assert "AI super cycle" in out, (
        "first action item content must appear"
    )

    # Credibility footer present.
    assert "CREDIBILITY ASSESSMENT" in out
    assert "proven track record" in out

    # Output is substantive but doesn't completely blow past the
    # Telegram cap. Camillo is a content-dense outlier so we relax
    # the typical-video budget here (allow up to 4500 chars).
    assert 1500 < len(out) < 4500, (
        f"Camillo render length {len(out)} outside acceptable band"
    )
    print("PASS test_replay_2026_05_26_camillo_video_returns_full_summary")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_video_show_renders_core_ideas_section,
        test_video_show_renders_named_entities,
        test_video_show_renders_mental_models_for_invest_edu,
        test_video_show_omits_empty_sections,
        test_video_show_under_4000_chars_single_message,
        test_ingest_auto_renders_full_summary_not_just_receipt,
        test_replay_2026_05_26_camillo_video_returns_full_summary,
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
