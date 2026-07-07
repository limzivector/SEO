"""Restart-safety auto-resume (2026-07-01). A deploy must not cost Alex a re-send on
read-only turns, and must NEVER silently replay a send/trade/dispatch/self-modify."""
from __future__ import annotations
import iron_mind_telegram as TG


def test_readonly_turns_resume():
    for t in ("grade my whole book on all three tracks",
              "what could break NVDA in 5 years",
              "review both agents", "stress test the portfolio",
              "show me the discovery leaders", "rank the universe by growth"):
        assert TG._is_readonly_resumable(t), f"should auto-resume: {t!r}"


def test_mutating_turns_never_autorun():
    for t in ("send the invoice to the dealer", "execute the NVDA buy",
              "approve the estimate", "dispatch the VTX job",
              "draft response and enrich crew app",   # the real ops turn that was hit
              "upgrade yourself to be the most lethal agent",  # the real IM turn
              "buy 500 of TSM", "sell MU", "email the client back",
              "deploy the fix", "merge the PR", "wire the deposit"):
        assert not TG._is_readonly_resumable(t), f"must NOT auto-run: {t!r}"


def test_empty_and_ambiguous_do_not_autorun():
    for t in ("", "   ", "the thing we discussed", "handle it", "go", "yes do it"):
        assert not TG._is_readonly_resumable(t)


def test_marker_stores_full_text_and_uid():
    import inspect
    src = inspect.getsource(TG._inflight_mark)
    assert '"text"' in src and '"uid"' in src, "marker must persist full text + uid to resume"
