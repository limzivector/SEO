"""forge_grade_broadcast — the Forge's coverage-unlock ask (grade the full board, post
to the shared 3-way ledger + a War Room digest). Locks: quality->stance mapping, the
structured GRADES line the Forge parses, and the double-gate (dry-run posts NOTHING).
Pure/stubbed — no network, no live grading.
"""
from __future__ import annotations
import iron_mind_forge as F


def test_quality_stance_bands():
    assert F._quality_stance(95) == "BUY"
    assert F._quality_stance(85) == "BUY"
    assert F._quality_stance(80) == "ADD"
    assert F._quality_stance(72) == "HOLD"
    assert F._quality_stance(64) == "TRIM"
    assert F._quality_stance(40) == "AVOID"
    assert F._quality_stance(None) == "AVOID"   # never invent a stance from missing data


def test_grade_line_format_parses():
    g = {"ticker": "MA", "composite": 86.0, "grade": "A",
         "scores": {"roic": {"value": 87.3}, "cash_conversion": {"value": 109.0},
                    "reinvestment": {"score": 85.0}, "valuation": {"score": 100.0}}}
    line = F._grade_line(g)
    assert line.startswith("MA 86 A |")
    assert "ROIC 87%" in line and "FCF/NI 109%" in line
    assert line.endswith("-- BUY [[BUY]]")   # the Forge's STANCE token


def test_grade_line_marks_stale():
    g = {"ticker": "MU", "composite": 73.0, "grade": "B", "stale": True, "scores": {}}
    assert "[STALE]" in F._grade_line(g)


def test_broadcast_dry_run_posts_nothing(monkeypatch):
    posted = {"ledger": 0, "warroom": 0}
    monkeypatch.setattr(F, "forge_post_verdict",
                        lambda *a, **k: posted.__setitem__("ledger", posted["ledger"] + 1) or {"ok": True})
    monkeypatch.setattr(F, "forge_warroom_post",
                        lambda *a, **k: posted.__setitem__("warroom", posted["warroom"] + 1) or {"posted": True})

    import iron_mind_compounder as C
    monkeypatch.setattr(C, "compounder_score_batch",
                        lambda chunk, fresh=True: {"grades": [
                            {"ticker": "AAA", "composite": 90.0, "grade": "A+"},
                            {"ticker": "BBB", "composite": 50.0, "grade": "F"}], "errors": []})
    monkeypatch.setattr(C, "compounder_score",
                        lambda tk, use_cache=True: {"scores": {"roic": {"value": 40}}})

    r = F.forge_grade_broadcast(universe=["AAA", "BBB"], confirm=False)
    assert r["ok"] and r["dry_run"] is True
    assert r["n_graded"] == 2
    assert posted["ledger"] == 0 and posted["warroom"] == 0   # dry-run => nothing posted
    assert "AAA" in r["digest"]   # the A+ name shows as an elite BUY


def test_broadcast_confirm_publishes(monkeypatch):
    posted = {"ledger": 0, "warroom": 0}
    monkeypatch.setattr(F, "forge_post_verdict",
                        lambda *a, **k: posted.__setitem__("ledger", posted["ledger"] + 1) or {"ok": True})
    monkeypatch.setattr(F, "forge_warroom_post",
                        lambda *a, **k: posted.__setitem__("warroom", posted["warroom"] + 1) or {"posted": True})
    import iron_mind_compounder as C
    monkeypatch.setattr(C, "compounder_score_batch",
                        lambda chunk, fresh=True: {"grades": [
                            {"ticker": "AAA", "composite": 90.0, "grade": "A+"}], "errors": []})
    monkeypatch.setattr(C, "compounder_score", lambda tk, use_cache=True: {"scores": {}})

    r = F.forge_grade_broadcast(universe=["AAA"], confirm=True)
    assert r["ok"] and r["dry_run"] is False
    assert posted["ledger"] == 1 and posted["warroom"] == 1   # confirm => published both channels
