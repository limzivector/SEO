"""
iron_mind_upgrade_scout.py — the PROACTIVE self-upgrade scout (2026-06-28).

Alex's mandate: "self update to ensure you are at the cutting edge of technology,
for me NOT to have to update you." The reactive loop already exists —
iron_mind_claude.self_fix lets the bot rewrite, test, and ship its own PLUMBING
when something breaks. This module closes the PROACTIVE half: once a week it scans
the frontier (new Anthropic models, Claude Code / Agent SDK / MCP releases),
distills "what got better that we're not using," and acts inside the SAME safety
architecture that already governs self-deploy:

  - PLUMBING upgrades (Claude Code features, MCP, SDK) -> dispatch self_fix, which
    auto-ships ONLY when SELF_DEPLOY_AUTO is armed + the full suite is green + the
    trading-safety core is untouched; otherwise it stages for Alex's 'deploy'.
  - A newer BRAIN MODEL -> NEVER auto-swapped. A green CLI probe proves the model
    RUNS, not that it reasons better on real money (the 2026-06-12 fable-5
    brain-down scar). The scout PROBES availability (rc=0) and SURFACES the
    candidate for Alex's one-word key; it never edits the model pin on its own.
    The pin also lives in iron_mind_trader.py (a _SAFETY_LOCK_FILE), so even a
    self_fix swap would be two-key ALWAYS by the existing gate — this module
    simply refuses to START that swap unattended.

Dedupe: findings are keyed and remembered in data/upgrade_scout_state.json so Alex
is pinged about a release ONCE, never every Sunday. A clean week is SILENT (no
Telegram) — no fake motion (the standing order).

Never raises; always returns a structured report. Wired into the critical-crons
thread in iron_mind_telegram (weekly, Sunday ~09:00 PT, catch-up window,
disk-stamp dedupe).
"""
from __future__ import annotations

import json
import os
import re

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATE_PATH = os.path.join(DATA_DIR, "upgrade_scout_state.json")

# Frontier scan queries — intentionally small + stable so the weekly cost is one
# brain consult + a handful of WebSearch subprocesses, nothing more.
_SCAN_QUERIES = (
    "latest Anthropic Claude model release newest model name this month",
    "Claude Code new features release notes latest version changelog",
    "Claude Agent SDK new release changelog capabilities",
    "Model Context Protocol MCP specification new release update",
)

# Hard cap on remembered dedupe keys so the state file can't grow unbounded.
_SEEN_CAP = 500

_LOG = lambda m: print(m, flush=True)
_TG_SEND = None  # callable(text) -> None — wired by configure()


def configure(log_fn=None, tg_send_fn=None):
    """Same dependency-injection idiom as the other crons (TASKS/SENTINEL/
    LEAD_WATCH): the parent telegram process hands us a logger and a send
    callable bound to Alex's wealth channel."""
    global _LOG, _TG_SEND
    if log_fn:
        _LOG = log_fn
    if tg_send_fn:
        _TG_SEND = tg_send_fn


def _notify(text: str) -> bool:
    if _TG_SEND and text:
        try:
            _TG_SEND(text)
            return True
        except Exception as e:
            _LOG(f"[SCOUT] tg send failed: {type(e).__name__}: {e}")
    return False


def _now() -> str:
    from datetime import datetime
    try:
        import iron_mind_v6 as V6
        return datetime.now(V6.PACIFIC).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1)
    except Exception as e:
        _LOG(f"[SCOUT] state write failed: {type(e).__name__}: {e}")


def _current_pin() -> str:
    try:
        import model_router as MR
        return MR.STRATEGIC_PRIMARY_MODEL
    except Exception:
        return "claude-fable-5"


def _extract_json_obj(raw: str):
    """Pull the first balanced {...} object out of a brain reply (which may wrap
    it in a code fence or prose). Returns the parsed dict or None — never raises."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.M)
    cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.M)
    start = cleaned.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(cleaned)):
        c = cleaned[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(cleaned[start:i + 1])
                except Exception:
                    return None
    return None


def _probe_model(name: str) -> bool:
    """True iff the installed `claude` CLI ACCEPTS `name` (rc=0 + non-empty reply)
    on a trivial prompt. Reuses model_router._consult_once so the auth/env path is
    byte-identical to a real brain call — the 2026-06-12 lesson: probe rc=0 before
    pinning ANY model, because a bad model string takes the whole brain down."""
    if not name or not isinstance(name, str):
        return False
    try:
        import model_router as MR
        text, sig = MR._consult_once("Reply with the single word: ok",
                                     timeout_sec=60, model=name.strip())
        return bool(text) and not sig
    except Exception as e:
        _LOG(f"[SCOUT] model probe error for {name!r}: {type(e).__name__}: {e}")
        return False


def _distill_gap_report(search_blocks: list, current_model: str):
    """Hand the raw search results to the brain and get back a STRICT-JSON gap
    report. Grounded only in the provided results — the prompt forbids fabrication.
    Returns a dict or None."""
    chunks = []
    for q, results in search_blocks:
        chunks.append(f"### QUERY: {q}")
        for r in (results or [])[:5]:
            chunks.append(f"- {r.get('title','')}\n  {r.get('url','')}\n  {r.get('snippet','')}")
    corpus = "\n".join(chunks)[:12000]
    prompt = (
        "You are the self-upgrade scout for an autonomous investing agent built on "
        "Claude Code (the `claude` CLI), MCP tools, and the Claude Agent SDK. Below "
        "are fresh web-search results about recent Anthropic / Claude / MCP releases.\n\n"
        f"The agent's brain is currently pinned to model: {current_model}\n\n"
        "From the results ONLY (do NOT invent anything not present below), identify "
        "what is GENUINELY NEW and that this agent is plausibly NOT yet using. Two "
        "buckets:\n"
        "1. model_candidates: a NEWER Anthropic model than the current pin that could "
        "be the brain. Give the model id as it would be passed to `claude --model` "
        "(e.g. 'claude-opus-4-9'); a best-guess id is fine, it will be probed before "
        "use. Only include if the results actually indicate a newer model exists.\n"
        "2. plumbing_upgrades: new Claude Code / Agent SDK / MCP capabilities worth "
        "adopting. For each, set actionable=true and a concrete_task ONLY if it is a "
        "specific, implementable change; otherwise actionable=false.\n\n"
        "Return STRICT JSON, no prose, no code fence, exactly this shape:\n"
        '{"summary":"one line","model_candidates":[{"name":"claude-...","why":"...",'
        '"source_url":"..."}],"plumbing_upgrades":[{"key":"short-stable-id","title":"...",'
        '"what_changed":"...","why_it_helps":"...","actionable":true,"concrete_task":"...",'
        '"source_url":"..."}]}\n'
        "If nothing is materially new, return the shape with empty arrays. Never "
        "fabricate a model name, URL, or feature that is not in the results.\n\n"
        f"=== SEARCH RESULTS ===\n{corpus}"
    )
    try:
        import model_router as MR
        out = MR.claude_code_consult(prompt, timeout_sec=300)
    except Exception as e:
        _LOG(f"[SCOUT] gap-report consult error: {type(e).__name__}: {e}")
        return None
    return _extract_json_obj(out or "")


def _dispatch_self_fix(item: dict) -> dict:
    """Dispatch a detached self-fix engineer on ONE plumbing upgrade. self_fix
    owns the deploy gate: auto-ship only if SELF_DEPLOY_AUTO is armed + suite green
    + safety core untouched, else staged for Alex. We never bypass it."""
    try:
        import iron_mind_claude as CL
        task = (
            "PROACTIVE UPGRADE (from the weekly self-upgrade scout). A new capability "
            "shipped that Iron Mind is not yet using. Verify it exists in the INSTALLED "
            "tool version before coding — do NOT invent APIs.\n\n"
            f"TITLE: {item.get('title','')}\n"
            f"WHAT CHANGED: {item.get('what_changed','')}\n"
            f"WHY IT HELPS: {item.get('why_it_helps','')}\n"
            f"SOURCE: {item.get('source_url','')}\n\n"
            f"CONCRETE TASK: {item.get('concrete_task','')}\n\n"
            "Implement cleanly WITH tests. If the change is risky, uncertain, or touches "
            "the trading-safety core, STAGE it for Alex rather than relying on auto-deploy."
        )
        extra = ("Dispatched by the weekly upgrade scout. The model pin and trading-safety "
                 "core are OUT OF SCOPE for this task — those are two-key always.")
        return CL.self_fix(task, extra_context=extra)
    except Exception as e:
        _LOG(f"[SCOUT] self_fix dispatch failed: {type(e).__name__}: {e}")
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _render_digest(report: dict, current_model: str) -> str:
    # Telegram-clean: no markdown, no HTML, no em-dashes, no aligned columns,
    # one idea per line (Alex's #1 aesthetic rule).
    lines = ["[upgrade scout] frontier scan. Something new to look at:"]
    if report.get("summary"):
        lines.append(report["summary"][:200])
    if report["new_models"]:
        lines.append("")
        lines.append("NEW MODEL (your key: I never swap the brain on my own):")
        for m in report["new_models"]:
            lines.append(f"{m['name']}: live and the CLI accepts it (probed rc=0). "
                         f"{(m.get('why') or '')[:160]}")
        lines.append("Current brain: " + current_model + ". Say the word and I'll stage "
                     "the swap PR for your 'deploy'. Never auto: a green probe proves it "
                     "runs, not that it reasons better on money.")
    if report["new_plumbing"]:
        lines.append("")
        lines.append("PLUMBING UPGRADES:")
        for p in report["new_plumbing"]:
            tag = " (actionable)" if p.get("actionable") and p.get("concrete_task") else ""
            lines.append(f"{(p.get('title') or '')[:120]}{tag}")
    d = report.get("dispatched")
    if d:
        lines.append("")
        if d.get("ok"):
            lines.append("I dispatched a self-fix engineer on the top actionable item: it "
                         "stages or auto-ships per your SELF_DEPLOY_AUTO arm, suite-gated.")
        else:
            lines.append("Tried to dispatch a self-fix on the top item but it failed: "
                         + str(d.get("error", ""))[:140])
    return "\n".join(lines)


def run_scout(force: bool = False, dispatch: bool = True) -> dict:
    """Weekly frontier scan. Returns a structured report; never raises.

    force=True ignores the dedupe memory (re-surfaces everything) — for manual runs.
    dispatch=False scans + notifies but never fires a self_fix — for a dry run.
    """
    report = {
        "ok": False, "ran_at": _now(), "summary": "",
        "new_models": [], "new_plumbing": [],
        "dispatched": None, "notified": False, "error": None,
    }
    try:
        from iron_mind_web import web_search
    except Exception as e:
        report["error"] = f"web_search import failed: {type(e).__name__}: {e}"
        _LOG("[SCOUT] " + report["error"])
        return report

    blocks = []
    for q in _SCAN_QUERIES:
        try:
            r = web_search(q, max_results=5)
            if r.get("ok") and r.get("results"):
                blocks.append((q, r["results"]))
        except Exception as e:
            _LOG(f"[SCOUT] search failed for {q!r}: {type(e).__name__}: {e}")
    if not blocks:
        report["error"] = "all frontier searches failed or returned nothing"
        _LOG("[SCOUT] " + report["error"])
        return report

    current_model = _current_pin()
    gap = _distill_gap_report(blocks, current_model)
    if not isinstance(gap, dict):
        report["error"] = "gap-report consult returned no parseable JSON"
        _LOG("[SCOUT] " + report["error"])
        return report
    report["summary"] = str(gap.get("summary", ""))[:200]

    state = _load_state()
    seen = set(state.get("seen", []))

    # MODEL CANDIDATES — probe-gated, dedupe, must differ from the live pin.
    for mc in (gap.get("model_candidates") or []):
        if not isinstance(mc, dict):
            continue
        name = str(mc.get("name", "")).strip()
        if not name.startswith("claude-") or name == current_model:
            continue
        key = "model:" + name
        if key in seen and not force:
            continue
        # Only surface (and only remember) a candidate the CLI ACTUALLY accepts —
        # a hallucinated model id never reaches Alex as "available" and never
        # pollutes the dedupe memory.
        if not _probe_model(name):
            _LOG(f"[SCOUT] model candidate {name!r} not accepted by CLI — skipped")
            continue
        report["new_models"].append({"name": name, "why": str(mc.get("why", ""))[:300],
                                     "source_url": str(mc.get("source_url", ""))[:500]})
        seen.add(key)

    # PLUMBING UPGRADES — dedupe by stable key (falls back to title).
    for pu in (gap.get("plumbing_upgrades") or []):
        if not isinstance(pu, dict):
            continue
        raw_key = str(pu.get("key") or pu.get("title", "")).strip().lower()[:80]
        if not raw_key:
            continue
        key = "plumb:" + raw_key
        if key in seen and not force:
            continue
        report["new_plumbing"].append({
            "key": key,
            "title": str(pu.get("title", ""))[:160],
            "what_changed": str(pu.get("what_changed", ""))[:600],
            "why_it_helps": str(pu.get("why_it_helps", ""))[:400],
            "actionable": bool(pu.get("actionable")),
            "concrete_task": str(pu.get("concrete_task", ""))[:800],
            "source_url": str(pu.get("source_url", ""))[:500],
        })
        seen.add(key)

    # ACTION — dispatch the SINGLE highest-value actionable plumbing item. The
    # model swap is intentionally NOT dispatched here: it's Alex's key, always.
    actionable = [p for p in report["new_plumbing"]
                  if p.get("actionable") and p.get("concrete_task")]
    if dispatch and actionable:
        report["dispatched"] = _dispatch_self_fix(actionable[0])

    # NOTIFY — only when there is genuinely something new (a clean week is silent).
    if report["new_models"] or report["new_plumbing"]:
        report["notified"] = _notify(_render_digest(report, current_model))

    # STAMP — persist dedupe memory + run metadata, capped so it can't grow forever.
    state["seen"] = sorted(seen)[-_SEEN_CAP:]
    state["last_run"] = report["ran_at"]
    state["model_pin_observed"] = current_model
    _save_state(state)

    report["ok"] = True
    _LOG(f"[SCOUT] ok — {len(report['new_models'])} new model(s), "
         f"{len(report['new_plumbing'])} new plumbing item(s), "
         f"dispatched={'yes' if report['dispatched'] else 'no'}, "
         f"notified={report['notified']}")
    return report


if __name__ == "__main__":
    import sys
    _force = "--force" in sys.argv
    _nodispatch = "--no-dispatch" in sys.argv
    print(json.dumps(run_scout(force=_force, dispatch=not _nodispatch), indent=2))
