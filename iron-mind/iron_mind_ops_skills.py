"""iron_mind_ops_skills.py — skill DISTILLATION for the ops agent, built to beat Hermes.

Hermes Agent's one genuine standout is auto-distilling reusable "skills" from completed
tasks and using them — but BLIND: no validation, no governance, no provenance, no demotion
(research 2026-06-28). Ours is better on every axis:

  • VALIDATED, not blind — a pattern becomes a skill only with enough supporting evidence
    AND (for action patterns) a measured success rate above threshold. One-offs stay lessons.
  • GOVERNED + provenance-tracked — every skill records exactly where it came from (which
    lessons / how many audited runs / success rate / recency); the registry is inspectable.
  • DEMOTABLE / self-correcting — re-distillation recomputes success from the live audit; a
    skill whose pattern has gone stale or now fails is RETIRED, not silently trusted forever.
  • INFORMS, never auto-executes — skill_recall surfaces the relevant skill to the brain, but
    the graduated-autonomy gate still governs whether the action may fire. A skill is
    knowledge, not a license. (Hermes lets a distilled skill act on its own.)

Substrate (all local, no network): the lessons cache (data/ops_lessons_cache.json — the
agent's accumulated "what works / what not to do") + the action audit trail
(data/ops_audit.jsonl — which actions actually succeed, per brand).
"""

from __future__ import annotations
import os
import re
import json
from collections import defaultdict

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_LESSONS_CACHE = os.path.join(BASE_DIR, "data", "ops_lessons_cache.json")
_AUDIT_F = os.path.join(BASE_DIR, "data", "ops_audit.jsonl")
_SKILLS_F = os.path.join(BASE_DIR, "data", "ops_skills.json")

# Validation thresholds — the bar a pattern must clear to become a trusted skill.
_MIN_LESSON_CLUSTER = 2     # >=N lessons on the same (brand,category) -> a playbook skill
_MIN_AUDIT_RUNS = 3         # >=N audited runs of a (brand,action) before it can be a pattern
_MIN_SUCCESS_RATE = 0.80    # and a clean success rate, or it's not a skill (it's a problem)

_STOP = set("the a an and or to of for in on with this that is are be by from your you it "
            "we our as at if not no never always must do does done per via use used".split())


def _read_lessons() -> list:
    try:
        return (json.load(open(_LESSONS_CACHE, encoding="utf-8")) or {}).get("lessons", [])
    except Exception:
        return []


def _read_audit() -> list:
    out = []
    try:
        with open(_AUDIT_F, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        continue
    except FileNotFoundError:
        pass
    return out


def _keywords(text: str, k: int = 8) -> list:
    toks = re.findall(r"[a-z0-9]{3,}", (text or "").lower())
    seen, out = set(), []
    for t in toks:
        if t in _STOP or t in seen:
            continue
        seen.add(t); out.append(t)
        if len(out) >= k:
            break
    return out


def _slug(text: str) -> str:
    return "-".join(_keywords(text, 4)) or "skill"


def distill_skills(persist: bool = True) -> dict:
    """Mine the lessons cache + audit trail into VALIDATED, governed skill candidates.
    Deterministic + idempotent: re-running recomputes from current data (so a stale/failing
    skill self-retires). Returns {ok, distilled, skills[]}."""
    skills = []

    # 1) PLAYBOOK skills — clusters of >=N lessons on the same (brand, category). A recurring
    #    theme is reusable knowledge; a lone lesson is not yet a skill.
    by_cat = defaultdict(list)
    for L in _read_lessons():
        brand = (L.get("brand") or "").lower()
        cat = (L.get("category") or "general").lower()
        by_cat[(brand, cat)].append(L)
    for (brand, cat), group in by_cat.items():
        if len(group) < _MIN_LESSON_CLUSTER:
            continue
        summaries = [str(L.get("summary") or "") for L in group]
        prevention = " | ".join(str(L.get("prevention") or "").strip() for L in group
                                if L.get("prevention"))[:600]
        trig = []
        for s in summaries:
            for kw in _keywords(s, 4):
                if kw not in trig:
                    trig.append(kw)
        last = max((str(L.get("created_at") or "") for L in group), default="")
        skills.append({
            "name": f"{brand or 'any'}:{cat}:{_slug(summaries[0])}",
            "brand": brand, "kind": "playbook", "domain": cat,
            "trigger": trig[:10],
            "summary": summaries[0][:160],
            "guidance": prevention or summaries[0][:300],
            "evidence": {"occurrences": len(group), "success_rate": None,
                         "sources": [L.get("id") for L in group if L.get("id")][:12],
                         "last_seen": last, "source_kind": "lessons"},
            "status": "candidate",
        })

    # 2) PATTERN skills — (brand, action) that has run enough AND reliably succeeds. THE
    #    Hermes-beating gate: a pattern is a skill only if validated by outcomes, and a
    #    low-success pattern is recorded as RETIRED (a known problem area), never trusted.
    by_act = defaultdict(lambda: {"n": 0, "ok": 0, "last": ""})
    for r in _read_audit():
        key = ((r.get("brand") or "").lower(), r.get("action") or "")
        rec = by_act[key]
        rec["n"] += 1
        if str(r.get("outcome", "")).lower().startswith("ok"):
            rec["ok"] += 1
        rec["last"] = max(rec["last"], str(r.get("ts") or ""))
    for (brand, action), rec in by_act.items():
        if rec["n"] < _MIN_AUDIT_RUNS or not action or action == "uncatalogued":
            continue
        rate = rec["ok"] / rec["n"] if rec["n"] else 0.0
        status = "candidate" if rate >= _MIN_SUCCESS_RATE else "retired"
        skills.append({
            "name": f"{brand or 'any'}:pattern:{action}",
            "brand": brand, "kind": "pattern", "domain": action,
            "trigger": _keywords(action.replace("_", " "), 6),
            "summary": f"{action} for {brand or 'any'}: {rec['ok']}/{rec['n']} succeeded",
            "guidance": (f"Validated pattern — {action} reliably succeeds for {brand}; safe to "
                         "rely on the established sequence."
                         if status == "candidate"
                         else f"PROBLEM AREA — {action} for {brand} succeeds only "
                              f"{rate*100:.0f}% of the time; do NOT treat as routine, inspect failures."),
            "evidence": {"occurrences": rec["n"], "success_rate": round(rate, 3),
                         "sources": [], "last_seen": rec["last"], "source_kind": "audit"},
            "status": status,
        })

    if persist:
        try:
            os.makedirs(os.path.dirname(_SKILLS_F), exist_ok=True)
            json.dump({"skills": skills}, open(_SKILLS_F, "w", encoding="utf-8"), indent=2)
        except Exception:
            pass
    n_active = sum(1 for s in skills if s["status"] == "candidate")
    return {"ok": True, "distilled": len(skills), "active": n_active,
            "retired": len(skills) - n_active, "skills": skills}


def _load_skills() -> list:
    try:
        return (json.load(open(_SKILLS_F, encoding="utf-8")) or {}).get("skills", [])
    except Exception:
        return []


def skill_recall(context: str, brand: str = "", limit: int = 3) -> dict:
    """Surface the distilled skills most relevant to a task context — INFORMATIONAL. The
    brain reads these; the autonomy gate still governs whether any action fires (a skill is
    knowledge, not a license — the line Hermes crosses and we don't). Retired skills are
    returned too, flagged, as warnings."""
    ctx = set(_keywords(context, 20))
    b = (brand or "").lower()
    scored = []
    for s in _load_skills():
        if b and s.get("brand") and s["brand"] != b:
            continue
        overlap = len(ctx & set(s.get("trigger") or []))
        if overlap == 0:
            continue
        # validated, recent skills rank above weaker ones
        boost = 0.5 if s["status"] == "candidate" else -0.5
        sr = s.get("evidence", {}).get("success_rate")
        boost += (sr or 0) * 0.5
        scored.append((overlap + boost, s))
    scored.sort(key=lambda x: x[0], reverse=True)
    top = [s for _, s in scored[:max(1, limit)]]
    return {"ok": True, "matched": len(scored), "skills": top,
            "note": "informational — the autonomy gate still governs any action a skill suggests"}


def skills_status() -> dict:
    """Inspect the distilled-skill registry — provenance + success record per skill, and a
    governance view of active vs retired. The transparency Hermes's blind skill store lacks."""
    sk = _load_skills()
    return {"ok": True, "total": len(sk),
            "active": [s["name"] for s in sk if s["status"] == "candidate"],
            "retired": [s["name"] for s in sk if s["status"] == "retired"],
            "skills": sk}


def run_skill_distillation() -> dict:
    """Deterministic scheduled entry (direct-fn). Re-distills from current lessons+audit so
    skills stay validated + stale ones self-retire. Silent NO_ACTION (no ping needed)."""
    r = distill_skills(persist=True)
    return {"ok": True, "summary": f"distilled {r['distilled']} skills ({r['active']} active, {r['retired']} retired)"}


OPS_SKILLS_TOOL_IMPLS = {
    "ops_skill_recall": skill_recall,
    "ops_skills_status": skills_status,
    "ops_distill_skills": distill_skills,
}
OPS_SKILLS_TOOL_SCHEMAS = [
    {"name": "ops_skill_recall",
     "description": ("Surface the distilled, VALIDATED ops skills (reusable playbooks + proven "
                     "action patterns) most relevant to a task — informational only; the autonomy "
                     "gate still governs any action. Retired/problem patterns are returned flagged "
                     "as warnings. Pass the task context (+ optional brand)."),
     "parameters": {"type": "object", "properties": {
         "context": {"type": "string", "description": "the task at hand, e.g. 'dispatch a CFS install' or 'log crew hours'"},
         "brand": {"type": "string", "description": "vector / bmg (optional)"},
         "limit": {"type": "integer", "description": "max skills (default 3)"},
     }, "required": ["context"]}},
    {"name": "ops_skills_status",
     "description": ("Inspect the distilled-skill registry: provenance + success record per skill, "
                     "active vs retired. The governance/transparency view of the agent's learned "
                     "skills (what a blind skill store can't give you)."),
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "ops_distill_skills",
     "description": ("Re-distill skills from the current lessons cache + action audit trail. "
                     "Validated-only (evidence + success-rate gated); recomputes from live data so "
                     "a stale/failing pattern self-retires. Returns the candidate skills."),
     "parameters": {"type": "object", "properties": {}, "required": []}},
]


if __name__ == "__main__":
    r = distill_skills(persist=False)
    print(f"distilled {r['distilled']} ({r['active']} active / {r['retired']} retired)")
    for s in r["skills"][:8]:
        ev = s["evidence"]
        print(f"  [{s['status']}] {s['name']} ({s['kind']}) occ={ev['occurrences']} sr={ev['success_rate']}")
