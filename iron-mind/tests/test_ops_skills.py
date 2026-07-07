"""Skill distillation — better-than-Hermes: validated-only, provenance-tracked, demotable,
recall-informs-not-acts. Locks: the occurrence gate, the success-rate gate (low-success
pattern RETIRED not trusted), demotion on re-distill, and recall ranking. Pure — temp files.
"""
from __future__ import annotations
import json
import iron_mind_ops_skills as S


def _setup(tmp_path, monkeypatch, lessons=None, audit=None):
    lf = tmp_path / "lessons.json"
    af = tmp_path / "audit.jsonl"
    sf = tmp_path / "skills.json"
    lf.write_text(json.dumps({"lessons": lessons or []}), encoding="utf-8")
    af.write_text("\n".join(json.dumps(a) for a in (audit or [])), encoding="utf-8")
    monkeypatch.setattr(S, "_LESSONS_CACHE", str(lf))
    monkeypatch.setattr(S, "_AUDIT_F", str(af))
    monkeypatch.setattr(S, "_SKILLS_F", str(sf))


def test_lesson_cluster_becomes_playbook_singletons_do_not(tmp_path, monkeypatch):
    lessons = [
        {"id": 1, "brand": "vector", "category": "dispatch", "summary": "always attach one WO pdf", "prevention": "one pdf"},
        {"id": 2, "brand": "vector", "category": "dispatch", "summary": "dispatch needs site address", "prevention": "require address"},
        {"id": 3, "brand": "bmg", "category": "billing", "summary": "lone billing note", "prevention": "x"},  # singleton
    ]
    _setup(tmp_path, monkeypatch, lessons=lessons)
    r = S.distill_skills()
    names = [s["name"] for s in r["skills"]]
    assert any("vector:dispatch" in n for n in names)          # 2-lesson cluster -> skill
    assert not any("bmg:billing" in n for n in names)          # singleton -> NOT a skill
    sk = [s for s in r["skills"] if "vector:dispatch" in s["name"]][0]
    assert sk["evidence"]["occurrences"] == 2 and sk["evidence"]["sources"] == [1, 2]   # provenance


def test_audit_pattern_validated_by_success_rate(tmp_path, monkeypatch):
    audit = [{"brand": "vector", "action": "estimate_built", "outcome": "ok", "ts": f"2026-06-2{i}"} for i in range(4)]
    _setup(tmp_path, monkeypatch, audit=audit)
    r = S.distill_skills()
    p = [s for s in r["skills"] if s["kind"] == "pattern"][0]
    assert p["status"] == "candidate" and p["evidence"]["success_rate"] == 1.0


def test_low_success_pattern_is_retired_not_trusted(tmp_path, monkeypatch):
    # 1 ok of 4 -> 25% -> RETIRED (problem area), never a trusted skill (the Hermes-beating gate)
    audit = ([{"brand": "vector", "action": "dispatch_created", "outcome": "ok", "ts": "2026-06-20"}]
             + [{"brand": "vector", "action": "dispatch_created", "outcome": "failed", "ts": "2026-06-21"}] * 3)
    _setup(tmp_path, monkeypatch, audit=audit)
    r = S.distill_skills()
    p = [s for s in r["skills"] if s["kind"] == "pattern"][0]
    assert p["status"] == "retired" and "PROBLEM AREA" in p["guidance"]


def test_redistill_demotes_a_pattern_that_started_failing(tmp_path, monkeypatch):
    good = [{"brand": "vector", "action": "invoice_built", "outcome": "ok", "ts": "2026-06-20"}] * 4
    _setup(tmp_path, monkeypatch, audit=good)
    assert S.distill_skills()["skills"][0]["status"] == "candidate"
    # now the pattern has gone bad -> re-distill must RETIRE it (self-correcting)
    bad = good + [{"brand": "vector", "action": "invoice_built", "outcome": "failed", "ts": "2026-06-22"}] * 10
    _setup(tmp_path, monkeypatch, audit=bad)
    assert S.distill_skills()["skills"][0]["status"] == "retired"


def test_recall_informs_and_flags(tmp_path, monkeypatch):
    lessons = [
        {"id": 1, "brand": "vector", "category": "dispatch", "summary": "attach work order pdf", "prevention": "one pdf"},
        {"id": 2, "brand": "vector", "category": "dispatch", "summary": "work order needs address", "prevention": "address"},
    ]
    _setup(tmp_path, monkeypatch, lessons=lessons)
    S.distill_skills()
    r = S.skill_recall("how do I handle a work order dispatch", brand="vector")
    assert r["matched"] >= 1
    assert "informational" in r["note"]   # informs; does not act
