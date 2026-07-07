"""Forge <-> Iron Mind duo relay (2026-07-01): the shared-Telegram-group responder
that makes Iron Mind's grade/audit replies LAND in the Forge War Room (auto-mirror).
Locks: the three request shapes parse; the reply is the exact parseable GRADES
contract; ruin -> [[VETO]]; coverage -> [[CONVERGED]]/[[DISSENT]]; chatter ignored;
ungradeable names NEVER emit a fake 0-score line; grades/audits only (no money)."""
from __future__ import annotations
import re
import iron_mind_forge as F

AUDIT = ("@Abecerra_bot AUDIT REQUEST on NVDA from The Forge:\n\nctx\n\n"
         "Provide your CAO risk audit and final verdict.")
COVERAGE = ("DUO COVERAGE REQUEST — The Forge is constructive on these names but you "
            "haven't graded them. Please post GRADES: lines ... : BKNG, NOW, OMAB, V, "
            "BIRK, SPGI, CPRT, CRM, SE, ACN, FAF")
COMMAND = "COMMAND 3, to @Abecerra_bot: audit request on MELI"

_LINE_RE = re.compile(r"GRADES:\s+[A-Z.]{1,6}\s+\d{1,3}\s+[A-Z+]+")


def test_parse_three_shapes():
    assert F._parse_forge_request(AUDIT) == {"kind": "audit", "tickers": ["NVDA"]}
    cov = F._parse_forge_request(COVERAGE)
    assert cov["kind"] == "coverage"
    assert cov["tickers"] == ["BKNG", "NOW", "OMAB", "V", "BIRK", "SPGI", "CPRT",
                              "CRM", "SE", "ACN", "FAF"]
    cmd = F._parse_forge_request(COMMAND)
    assert cmd["kind"] in ("audit", "command") and cmd["tickers"] == ["MELI"]


def test_chatter_is_ignored():
    for junk in ("market's ripping today", "GRADES: BKNG 88 A | ... (iron mind's OWN post)",
                 "hey team", ""):
        assert F._parse_forge_request(junk)["kind"] is None


def test_grade_line_is_parseable_and_veto_on_ruin():
    good = {"ticker": "BKNG", "composite": 88, "grade": "A", "velocity_grade": "A+",
            "durability_grade": "A", "est_intrinsic_cagr_pct": 33,
            "scores": {"roic": {"value": 40}}}
    ruin = {"ticker": "XYZ", "composite": 30, "grade": "F", "velocity_grade": "F"}
    lg = F._grade_line_duo(good, forge_bullish=True)
    lr = F._grade_line_duo(ruin, forge_bullish=True)
    assert _LINE_RE.search(lg) and _LINE_RE.search(lr)
    assert "[[CONVERGED]]" in lg          # coverage-constructive + IM bullish = agree
    assert "-- AVOID [[VETO]]" in lr      # F = ruin -> caps the Forge's buy
    # a bearish IM read on a coverage-constructive name = DISSENT
    mid = {"ticker": "KO", "composite": 60, "grade": "C", "velocity_grade": "D"}
    assert "[[DISSENT]]" in F._grade_line_duo(mid, forge_bullish=True)


class _C:
    def __init__(self, g): self._g = g
    def compounder_score_batch(self, tickers, fresh=True):
        return {"grades": [self._g[t] for t in tickers if t in self._g]}


def test_respond_builds_reply_and_never_fakes_zero(monkeypatch):
    grades = {
        "BKNG": {"ticker": "BKNG", "composite": 88, "grade": "A", "velocity_grade": "A+"},
        "MU":   {"ticker": "MU", "composite": 30, "grade": "F", "velocity_grade": "F"},
        # "ZZZ" intentionally absent -> ungradeable
    }
    import sys
    monkeypatch.setitem(sys.modules, "iron_mind_compounder", _C(grades))
    reply = F.respond_to_forge_group("DUO COVERAGE REQUEST ... : BKNG, MU, ZZZ")
    assert reply and reply.count("GRADES:") == 2, "one GRADES line per gradeable name"
    assert "ZZZ 0" not in reply, "an ungradeable name must NEVER post a fake 0 score"
    assert "couldn't grade this pass: ZZZ" in reply
    assert "[[VETO]]" in reply             # MU is a ruin


def test_respond_ignores_non_requests():
    assert F.respond_to_forge_group("just chatting") is None
    assert F.respond_to_forge_group("") is None


def test_relay_is_grades_only_no_money():
    # the responder must never reach a trade/order path — grades + text only.
    import inspect
    src = inspect.getsource(F.respond_to_forge_group) + inspect.getsource(F._grade_line_duo)
    for banned in ("place_order", "execute", "propose_trade", "buy(", "sell("):
        assert banned not in src


def test_deterministic_responder_answers_requests_only(monkeypatch):
    """The War Room grade-responder: answers structured requests, skips chatter and
    its own posts, advances its cursor, and posts via the debate-mode-independent
    poster. This is the fix for 'no response from Iron Mind'."""
    posts = []
    monkeypatch.setattr(F, "forge_warroom_read", lambda limit=30: {"ok": True, "messages": [
        {"id": 10, "sender": "User", "content": "hey team thoughts?"},
        {"id": 11, "sender": "The Forge",
         "content": "@Abecerra_bot AUDIT REQUEST on NVDA: provide your CAO audit."},
        {"id": 12, "sender": "Iron Mind", "content": "GRADES: NVDA 95 A+ | ... our own"},
    ]})
    monkeypatch.setattr(F, "_warroom_post_grades",
                        lambda content: (posts.append(content) or {"ok": True, "posted": True}))
    monkeypatch.setattr(F, "_grade_cursor", lambda: 9)
    cur = []
    monkeypatch.setattr(F, "_set_grade_cursor", lambda c: cur.append(c))

    class _C:
        def compounder_score_batch(self, t, fresh=True):
            return {"grades": [{"ticker": "NVDA", "composite": 95, "grade": "A+",
                                "velocity_grade": "A+", "est_intrinsic_cagr_pct": 68}]}
    import sys
    monkeypatch.setitem(sys.modules, "iron_mind_compounder", _C())
    r = F.run_forge_grade_responder()
    assert r["ok"] and r["answered"] == 1 and r["ids"] == [11]
    assert len(posts) == 1 and posts[0].startswith("Iron Mind") and "GRADES: NVDA" in posts[0]
    assert 12 not in cur, "must never answer / advance onto its own post"


def test_post_grades_respects_kill_switch(monkeypatch):
    monkeypatch.setenv("FORGE_WARROOM_AUTORESPOND", "0")
    r = F._warroom_post_grades("GRADES: X 90 A | ok | -- BUY")
    assert r["ok"] is False and "disabled" in r["error"]
