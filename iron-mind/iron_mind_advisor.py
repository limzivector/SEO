"""
Iron Mind 11.1 — Advisor / Decision Memo Bridge

When Alex faces a real "should I" question — pricing call, vendor decision,
expand/cut, take/decline — Iron Mind's Gemini-quick reply isn't enough. The
right move is to dispatch Claude (Opus 4.7) with the full operational context
and have it write a one-page decision memo: framing, options, EV reasoning,
dissenting case, recommendation.

This module exposes:

  claude_advise(decision, constraints=None, options=None,
                context_sources=None, depth='deep') -> dict
      Spawns Claude in read-only advisory mode. Returns a structured memo.

  list_advisor_memos(limit=20) -> list[dict]
      Browse past memos.

  get_advisor_memo(memo_id) -> dict
      Read a single memo's full content.

ARCHITECTURE
============
Same spawn pattern as claude_engineer — uses the user's Anthropic Max
subscription via headless `claude --print`, no API billing. But:

  - Different system prompt: decision support, not engineering.
  - Different allowed_tools: Read + Grep + Bash + WebFetch only (no edits).
  - Different output contract: structured JSON memo, not a PR.
  - No git operations. No file edits.
  - Same audit log for transparency.
  - Same bridge token so Claude can pull live data via iron_mind_cli.py.

The memo Claude returns has this shape:
  {
    "framing": str,                   # 1-2 sentence restatement of the decision
    "key_facts": [str, ...],          # bullet list of relevant data points
    "options": [
       {"name": str, "ev_reasoning": str,
        "upside": str, "downside": str,
        "fit_with_constraints": str},
       ...
    ],
    "recommendation": str,            # which option + why
    "dissenting_case": str,           # what would change Alex's mind
    "open_questions": [str, ...],     # what we still don't know
    "data_pulled": [str, ...]         # which sources Claude consulted
  }

USAGE EXAMPLE
=============
    from iron_mind_advisor import claude_advise

    r = claude_advise(
        decision="Should I take the Vertex job at $180K (28% margin) or "
                 "hold the line at standard pricing $215K (38% margin)?",
        constraints=[
            "AR concentration is already 42% Vertex — taking another large "
            "job pushes us to 55%.",
            "Crew capacity is tight — would need to push other dealers "
            "back by 2 weeks.",
        ],
        options=["Accept $180K", "Counter at $200K", "Walk away at $215K"],
        context_sources=["vector-crm:vertex_history",
                          "vector-crm:ar_aging",
                          "memory:vertex_negotiation_patterns"],
    )
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid

# Windows: hide the console window the claude shell-out would otherwise flash.
_ADV_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _hidden_si():
    """SW_HIDE startupinfo — pairs with CREATE_NO_WINDOW to kill the claude.ps1/.cmd shim flash."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si


def _advisor_brain_model() -> str:
    """Date-gated brain pin (2026-07-01 Fable window); fail-safe to the model
    that can never bill."""
    try:
        from model_router import brain_model
        return brain_model()
    except Exception:
        return "claude-opus-4-8"

from datetime import datetime
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = BASE_DIR / "data"
MEMO_DIR = DATA_DIR / "advisor_memos"
INDEX_FILE = DATA_DIR / "advisor_memos.jsonl"

# Allowed tools for Claude in advisor mode -- read-only.
ADVISOR_ALLOWED_TOOLS = ["Read", "Grep", "Glob", "Bash", "WebFetch", "TodoWrite"]

# Phase 2A.29 — redundant-dispatch window. Two advisor calls within this
# window on materially the same decision short-circuit to "you already
# got an answer 47 min ago — what changed?" instead of paying for a fresh
# 4-5 min Claude consult. Window is generous (4h) because Claude advisors
# don't change their mind in 90 minutes; if Alex disagrees with the
# recommendation, the right action is to challenge it, not re-dispatch.
REDUNDANT_DISPATCH_WINDOW_SEC = 4 * 3600  # 4 hours
_STOPWORDS_FOR_DECISION_NORMALIZE = frozenset({
    "a", "an", "and", "the", "to", "of", "for", "on", "in", "at", "is",
    "are", "or", "be", "should", "i", "we", "my", "our", "should",
    "into", "by", "with", "from", "this", "that", "these", "those",
    "do", "does", "what", "how", "when", "where", "why",
})

_LOG = print
_TG_SEND = None


def configure(log_fn: Callable | None = None, tg_send_fn: Callable | None = None):
    global _LOG, _TG_SEND
    if log_fn:
        _LOG = log_fn
    if tg_send_fn:
        _TG_SEND = tg_send_fn


def _send_tg(text: str, *, tag: str = "advisor_memo") -> None:
    """Phase 2A.29 — single tagged send helper so every advisor outbound
    routes through CRITICAL_MESSAGE_TAGS bypass. The default tag is
    'advisor_memo' which is in CRITICAL_MESSAGE_TAGS (skips throttle,
    preamble strip, shadow). Caller can pass tag='advisor_redundant_dispatch'
    or 'decision_lock' to differentiate inside the surgeon decision log.
    Tries tag-aware signature first; falls back to positional if the
    configured _TG_SEND doesn't accept kwargs."""
    if not _TG_SEND or not text:
        return
    try:
        _TG_SEND(text, tag=tag)
        return
    except TypeError:
        # tg_send_fn doesn't accept tag kwarg — fall back to positional.
        try:
            _TG_SEND(text)
        except Exception as e:
            try:
                _LOG(f"[advisor] _send_tg fallback failed: {e}")
            except Exception:
                pass
    except Exception as e:
        try:
            _LOG(f"[advisor] _send_tg failed: {e}")
        except Exception:
            pass


def _now_pt() -> datetime:
    return datetime.now(PACIFIC)


# ════════════════════════════════════════════════════════════════
# PROMPT BUILDER — frame Claude as the senior advisor, not coder
# ════════════════════════════════════════════════════════════════

def _build_advisor_prompt(decision: str,
                           constraints: list,
                           options: list,
                           context_sources: list,
                           depth: str,
                           bridge_token: str | None) -> str:
    """Assemble the prompt. Make it adversarial in a useful way -- Claude
    should think like a CFO + ops VP + lawyer hybrid, not like a yes-man."""

    constraints_block = ""
    if constraints:
        bullets = "\n".join(f"  - {c}" for c in constraints[:20])
        constraints_block = f"\n═══ CONSTRAINTS ═══\n{bullets}\n"

    options_block = ""
    if options:
        bullets = "\n".join(f"  - {o}" for o in options[:10])
        options_block = (
            f"\n═══ OPTIONS TO EVALUATE ═══\n{bullets}\n"
            "Evaluate each option. Reject any that don't fit the constraints. "
            "Add new options if Alex missed an obvious one (mark them as "
            "'(your suggestion)').\n"
        )

    sources_block = ""
    if context_sources:
        bullets = "\n".join(f"  - {s}" for s in context_sources[:30])
        sources_block = (
            f"\n═══ CONTEXT SOURCES TO PULL ═══\n{bullets}\n"
            "Use the bridge CLI below to pull from these. Pull what you need, "
            "skip what's irrelevant.\n"
        )

    bridge_block = ""
    cli_path = str(BASE_DIR / "iron_mind_cli.py")
    if bridge_token:
        bridge_block = (
            f"\n═══ IRON MIND BRIDGE -- LIVE DATA ACCESS ═══\n"
            f"Pull from Iron Mind's live system to ground your reasoning:\n"
            f'  python "{cli_path}" <tool_name> --args \'<json>\' --token {bridge_token}\n\n'
            f"Useful tools for advisory work:\n"
            f"  supa_get  -- pull rows from any Supabase table (estimates, invoices, contacts, jobs, etc.)\n"
            f"  email_search  -- find recent threads with a customer\n"
            f"  email_get  -- read full email body\n"
            f"  recall_episodes  -- semantic search over past conversations Alex had with Iron Mind\n"
            f"  get_fact  -- look up a stored fact (preferences, AR thresholds, etc.)\n"
            f"  list_facts  -- browse the fact store\n"
            f"  cockpit_summary  -- recent ops state\n"
            f"  get_recent_log_lines  -- last N lines of Iron Mind's runtime log\n"
            f"  list_tools  -- discover everything available\n"
            f"Pull data BEFORE reasoning. Cite the source for each key claim.\n"
        )

    depth_guidance = {
        "quick":  "Be concise. 5 minute read. Single recommendation, brief reasoning.",
        "deep":   "Be thorough. 10-15 minute read OK. Steelman each option, surface non-obvious tradeoffs.",
        "war_game": "Be paranoid. Run through what could go wrong with each option. Pre-mortem the recommended path.",
    }
    depth_inst = depth_guidance.get(depth, depth_guidance["deep"])

    return f"""You are the senior advisor Iron Mind dispatched to give Alex Becerra a
real decision memo. Iron Mind (the Gemini-powered orchestrator) handles the
fast operational stuff. You are here because this question needs Opus-grade
reasoning and a real second opinion.

Alex runs two businesses (Vector Installation Services, Business Moving
Group) plus personal optimization. He has a CRM, an
inbox, a calendar, and operational data you can read via the bridge below.

═══ THE DECISION ═══
{decision}
{constraints_block}{options_block}{sources_block}{bridge_block}
═══ HOW TO THINK ═══
{depth_inst}

You are NOT a yes-man. Your job is to make Alex SHARPER, not happier.
- If the decision is over-framed, reframe it.
- If a "constraint" is actually a preference, say so.
- If the options miss a better option, propose it.
- Steelman each option before knocking it down.
- Quantify wherever possible. EV math beats vibes.
- SELL/EXIT RULE: Before recommending selling or exiting any equity position on valuation grounds, you MUST state the live P/E, forward P/E, and PEG you verified (via finviz_quote or equivalent). If you have not pulled live multiples for the ticker, you cannot make a valuation-based sell call -- say so explicitly and pull them first.
- Surface the dissenting case -- what would change the recommendation?

You have full Read access (no Edit, no Write, no git). You can run Bash for
lookups (grep / curl / python -c) but do NOT modify anything.

═══ FINAL OUTPUT (REQUIRED) ═══
End with a single JSON object on its own line, prefixed exactly:

IRON_MIND_RESULT: {{"ok": true, "memo": {{...}} }}

The memo MUST have these keys:
  framing (string): 1-2 sentences restating the decision sharply.
  key_facts (list[string]): the data points Alex needs to hold in mind.
                             Cite source for each fact (e.g. "(supa: estimates)").
  options (list[dict]): each option must have:
      name (string), ev_reasoning (string),
      upside (string), downside (string),
      fit_with_constraints (string)
  recommendation (string): which option + why, in one paragraph.
  dissenting_case (string): what evidence would make you change your mind.
  open_questions (list[string]): unknowns worth resolving before deciding.
  data_pulled (list[string]): which bridge tools you called.

If you can't give a confident recommendation because data is missing, set
ok=false and put the blocker in framing. Do not invent data.

GO. Be precise. Be honest. Make Alex a better operator with this memo."""


# ════════════════════════════════════════════════════════════════
# RESOLVE CLAUDE EXECUTABLE (shared with iron_mind_claude)
# ════════════════════════════════════════════════════════════════

def _resolve_claude_executable() -> str:
    """Same logic as iron_mind_claude. Duplicated here to avoid circular import."""
    import shutil
    full = shutil.which("claude")
    if full:
        return full
    candidates = [
        os.path.expandvars(r"%APPDATA%\npm\claude.cmd"),
        os.path.expandvars(r"%APPDATA%\npm\claude.ps1"),
        os.path.expandvars(r"%APPDATA%\npm\claude"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return "claude"


def _bridge_token() -> str | None:
    """Read the bridge token from the engineering config file."""
    cfg_file = DATA_DIR / "engineering_config.json"
    if not cfg_file.exists():
        return None
    try:
        cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
        tok = cfg.get("iron_mind_cli_token", "")
        if tok and tok != "set-by-launcher-or-leave-empty":
            return tok
    except Exception:
        pass
    return os.environ.get("ENG_BRIDGE_TOKEN")


# ════════════════════════════════════════════════════════════════
# MAIN ENTRY POINT
# ════════════════════════════════════════════════════════════════

def _normalize_decision(decision: str) -> set:
    """Phase 2A.29 — return a canonical token-set used to detect a
    redundant dispatch. Strips punctuation, lowercases, drops stopwords,
    keeps tokens >=4 chars. Two decisions with substantial token overlap
    are considered "the same decision" for short-circuit purposes."""
    if not decision:
        return set()
    raw = re.sub(r"[^a-zA-Z0-9 ]", " ", decision.lower())
    return {tok for tok in raw.split()
            if len(tok) >= 4 and tok not in _STOPWORDS_FOR_DECISION_NORMALIZE}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def _recent_matching_memo(decision: str,
                          window_sec: int = REDUNDANT_DISPATCH_WINDOW_SEC,
                          similarity_threshold: float = 0.45
                          ) -> dict | None:
    """Phase 2A.29 — scan the advisor index for a recent ok=True memo on
    materially the same decision. Returns the memo record (with memo body
    loaded) when matched, None otherwise.

    Match criteria: started_at within the window AND jaccard similarity
    of normalized decision tokens >= similarity_threshold. The threshold
    is intentionally generous; the cost of a false positive (asking Alex
    'this looks like the same decision') is much smaller than the cost of
    a false negative (paying $$ for a duplicate dispatch)."""
    if not INDEX_FILE.exists():
        return None
    now = time.time()
    target = _normalize_decision(decision)
    if len(target) < 2:
        # Decision too generic to match — skip the guard.
        return None
    candidates: list[tuple[float, dict]] = []
    try:
        with INDEX_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                if rec.get("status") == "running" or not rec.get("ok"):
                    continue
                started = rec.get("started_at")
                if not started:
                    continue
                try:
                    ts = datetime.fromisoformat(started).timestamp()
                except Exception:
                    continue
                if (now - ts) > window_sec:
                    continue
                other = _normalize_decision(rec.get("decision", ""))
                sim = _jaccard(target, other)
                if sim >= similarity_threshold:
                    candidates.append((sim, rec))
    except Exception:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    best_sim, best_rec = candidates[0]
    # Load the full memo body from the detail file.
    memo_id = best_rec.get("id")
    if memo_id:
        memo_path = MEMO_DIR / f"{memo_id}.json"
        if memo_path.exists():
            try:
                full = json.loads(memo_path.read_text(encoding="utf-8"))
                full["_match_similarity"] = round(best_sim, 2)
                return full
            except Exception:
                pass
    best_rec["_match_similarity"] = round(best_sim, 2)
    return best_rec


def claude_advise(decision: str, *,
                   constraints: list = None,
                   options: list = None,
                   context_sources: list = None,
                   depth: str = "deep",
                   timeout_sec: int = 600,
                   telegram_progress: bool = False,
                   dry_run: bool = False,
                   force: bool = False) -> dict:
    """Dispatch Claude as a decision-support advisor. Returns a structured
    memo. See module docstring for shape and example.

    Phase 2A.29 — when `force=False` (default) and a recent memo on
    materially the same decision exists within 4 hours, short-circuit
    with the prior memo's recommendation instead of paying for a fresh
    dispatch. Pass `force=True` to bypass and dispatch anyway."""

    if not decision or len(decision.strip()) < 10:
        return {"ok": False,
                "error": "decision must be a clear question (>=10 chars). "
                         "E.g. 'Should I take the Vertex job at $180K?'"}

    # Phase 2A.29 — redundant-dispatch guard. The 2026-05-11 failure had
    # three advisor dispatches inside two hours on the same $400k decision.
    # Each cost ~4 min and produced the same answer. Surface the prior
    # memo and stop instead.
    if not force and not dry_run:
        prior = _recent_matching_memo(decision)
        if prior:
            sim = prior.get("_match_similarity")
            prior_id = prior.get("id") or "?"
            prior_decision = prior.get("decision", "")[:200]
            prior_memo = prior.get("memo") or {}
            prior_rec = (prior_memo.get("recommendation") or "")[:600]
            prior_started = prior.get("started_at") or "?"
            msg = (
                f"[ADVISOR REDUNDANT DISPATCH BLOCKED]\n"
                f"This decision matches memo {prior_id} dispatched at "
                f"{prior_started} (similarity={sim}). Re-running would "
                f"cost ~4 min for the same answer.\n\n"
                f"Prior decision: {prior_decision}\n\n"
                f"Prior recommendation:\n{prior_rec}\n\n"
                f"If you disagree with the prior verdict, challenge it "
                f"directly. If conditions materially changed, dispatch "
                f"with force=True. Full memo: "
                f"{MEMO_DIR / (prior_id + '.json')}"
            )
            _send_tg(msg, tag="advisor_redundant_dispatch")
            _LOG(f"[advisor] redundant dispatch blocked. "
                 f"id={prior_id} sim={sim}")
            return {
                "ok": True,
                "redundant": True,
                "matched_memo_id": prior_id,
                "match_similarity": sim,
                "memo": prior_memo,
                "memo_path": str(MEMO_DIR / f"{prior_id}.json"),
                "duration_sec": 0.0,
                "tool_uses_count": 0,
                "note": ("Redundant dispatch suppressed. Pass force=True "
                         "to override."),
            }

    invocation_id = uuid.uuid4().hex[:12]
    started_at = _now_pt()
    constraints = constraints or []
    options = options or []
    context_sources = context_sources or []

    bridge_token = _bridge_token()
    prompt = _build_advisor_prompt(decision, constraints, options,
                                    context_sources, depth, bridge_token)

    cmd = [
        _resolve_claude_executable(), "--print",
        "--model", _advisor_brain_model(),  # date-gated: fable-5 in the Max window, opus-4-8 after
        "--output-format", "stream-json", "--verbose", "--input-format", "text",
        "--dangerously-skip-permissions",
        "--allowedTools", ",".join(ADVISOR_ALLOWED_TOOLS),
    ]

    MEMO_DIR.mkdir(parents=True, exist_ok=True)

    # Pre-write index entry (so we have a record on crash).
    index_record = {
        "id": invocation_id,
        "started_at": started_at.isoformat(),
        "decision": decision[:500],
        "depth": depth,
        "status": "running",
    }
    try:
        with INDEX_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(index_record) + "\n")
    except Exception:
        pass

    if dry_run:
        return {"ok": True, "dry_run": True,
                "id": invocation_id,
                "prompt_chars": len(prompt),
                "command_preview": cmd[:6] + ["...<prompt-via-stdin>"],
                "would_spawn": True}

    # Dispatch heads-up. Stays on "advisor_memo" tag so it routes through
    # CRITICAL bypass like the final TLDR; if Alex is paying attention to
    # one, he should be paying attention to the other.
    _send_tg(f"[advisor] dispatching Claude on decision: {decision[:80]}",
              tag="advisor_memo")

    env = os.environ.copy()
    if bridge_token:
        env["ENG_BRIDGE_TOKEN"] = bridge_token
    env["IRON_MIND_INVOCATION_ID"] = invocation_id

    spawn_started = time.time()
    try:
        proc = subprocess.Popen(
            cmd, cwd=str(BASE_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            bufsize=1, env=env, creationflags=_ADV_NO_WINDOW, startupinfo=_hidden_si(),
        )
    except FileNotFoundError as e:
        return {"ok": False, "error": f"claude CLI not invocable: {e}",
                "phase": "spawn"}
    except Exception as e:
        return {"ok": False, "error": f"subprocess.Popen failed: {e}",
                "phase": "spawn"}

    try:
        proc.stdin.write(prompt)
        proc.stdin.flush()
        proc.stdin.close()
    except Exception as e:
        try:
            proc.kill()
        except Exception:
            pass
        return {"ok": False, "error": f"stdin write failed: {e}",
                "phase": "stdin_write"}

    # Stream + collect.
    stdout_chunks: list = []
    stderr_chunks: list = []
    tool_uses: list = []
    final_text_parts: list = []

    def reader_stdout(pipe):
        for line in iter(pipe.readline, ""):
            if not line:
                break
            stdout_chunks.append(line)
            line = line.strip()
            if line.startswith("{"):
                try:
                    ev = json.loads(line)
                    et = ev.get("type")
                    if et == "assistant":
                        msg = ev.get("message") or {}
                        for blk in msg.get("content", []) or []:
                            if blk.get("type") == "text":
                                final_text_parts.append(blk.get("text", ""))
                            elif blk.get("type") == "tool_use":
                                tool_uses.append(blk.get("name"))
                    elif et == "result":
                        if ev.get("result"):
                            final_text_parts.append(ev["result"])
                except Exception:
                    pass

    def reader_stderr(pipe):
        for line in iter(pipe.readline, ""):
            if not line:
                break
            stderr_chunks.append(line[:600])

    t_out = threading.Thread(target=reader_stdout, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=reader_stderr, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()

    try:
        proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        return {"ok": False, "error": f"timeout after {timeout_sec}s",
                "id": invocation_id,
                "duration_sec": round(time.time() - spawn_started, 1)}
    finally:
        t_out.join(timeout=5)
        t_err.join(timeout=5)

    duration_sec = time.time() - spawn_started
    final_text = "\n".join(final_text_parts)
    stderr_excerpt = "\n".join(stderr_chunks[-30:])[-2000:]

    # Parse the IRON_MIND_RESULT block.
    parsed = _parse_iron_mind_result(final_text)
    memo = (parsed or {}).get("memo")

    record = {
        "id": invocation_id,
        "started_at": started_at.isoformat(),
        "ended_at": _now_pt().isoformat(),
        "duration_sec": round(duration_sec, 1),
        "decision": decision,
        "constraints": constraints,
        "options": options,
        "context_sources": context_sources,
        "depth": depth,
        "exit_code": proc.returncode,
        "tool_uses_count": len(tool_uses),
        "tool_uses": tool_uses[:50],
        "ok": bool((parsed or {}).get("ok", proc.returncode == 0 and memo is not None)),
        "memo": memo,
        "final_text_excerpt": final_text[-4000:],
        "stderr_excerpt": stderr_excerpt,
    }

    detail_path = MEMO_DIR / f"{invocation_id}.json"
    try:
        detail_path.write_text(json.dumps(record, indent=2, ensure_ascii=False),
                                encoding="utf-8")
    except Exception as e:
        _LOG(f"[ADVISOR] detail write failed: {e}")

    # Update index summary.
    try:
        index_summary = {
            "id": invocation_id,
            "started_at": started_at.isoformat(),
            "ended_at": _now_pt().isoformat(),
            "duration_sec": round(duration_sec, 1),
            "decision": decision[:300],
            "depth": depth,
            "ok": record["ok"],
            "exit_code": proc.returncode,
            "tool_uses_count": len(tool_uses),
            "memo_path": str(detail_path),
        }
        with INDEX_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(index_summary) + "\n")
    except Exception:
        pass

    result = {
        "ok": record["ok"],
        "id": invocation_id,
        "duration_sec": round(duration_sec, 1),
        "memo": memo,
        "tool_uses_count": len(tool_uses),
        "exit_code": proc.returncode,
        "memo_path": str(detail_path),
    }
    if not result["ok"]:
        result["error"] = "advisor produced no parseable memo"
        result["stderr_excerpt"] = stderr_excerpt[:600]

    # Phase 2A.29 — final TLDR delivery on the CRITICAL bypass path. The
    # memo file lives at memo_path; the Telegram payload includes the
    # framing + recommendation + dissent + decision-lock notice. This is
    # the single most important advisor outbound — silent drop here is
    # the failure mode that almost lost the 2026-05-11 SGOV memo.
    tldr = _format_memo_for_telegram(result, decision)
    memo_rec = (result.get("memo") or {}).get("recommendation") or ""
    final_tag = "advisor_memo"
    if _detect_decision_lock(memo_rec):
        final_tag = "decision_lock"
        # Persist a sidecar so iron_mind_v6 can refuse to act on the
        # decision until the lock is cleared.
        _persist_decision_lock(result.get("id") or "?", decision, memo_rec)
    _send_tg(tldr, tag=final_tag)
    _LOG(f"[advisor] TLDR shipped id={result.get('id')} "
         f"tag={final_tag} chars={len(tldr)}")

    return result


def _persist_decision_lock(memo_id: str, decision: str, rec: str) -> None:
    """Phase 2A.29 — write a decision-lock sidecar so future operator turns
    can check whether they're trying to execute a locked decision. Stored
    alongside the memo. Manual clear: /clear_lock <memo_id>.
    Failure tolerated — locking is advisory; missing lock file does not
    block any other code path."""
    try:
        lock_path = MEMO_DIR / "decision_locks.jsonl"
        rec_excerpt = (rec or "")[:600]
        entry = {
            "memo_id": memo_id,
            "decision": decision[:200],
            "locked_at": _now_pt().isoformat(),
            "recommendation_excerpt": rec_excerpt,
            "cleared_at": None,
        }
        with lock_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception as e:
        try:
            _LOG(f"[advisor] decision-lock persist failed: {e}")
        except Exception:
            pass






def _parse_iron_mind_result(text: str) -> dict | None:
    if not text:
        return None
    m = re.search(r"IRON_MIND_RESULT:\s*(\{.*\})", text, re.DOTALL)
    if not m:
        return None
    raw = m.group(1)
    depth = 0
    end = -1
    for i, ch in enumerate(raw):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        return json.loads(raw[:end])
    except Exception:
        return None


_DECISION_LOCK_TRIGGERS = (
    "do not decide",
    "don't decide",
    "decide later",
    "park ",
    "park $",
    "park the",
    "wait ",
    "30 day",
    "no rush",
    "more data",
    "pre-commit",
    "ips",
    "establish",
    "before deciding",
    "before you decide",
)


def _detect_decision_lock(rec: str) -> bool:
    """Phase 2A.29 — Returns True if the recommendation contains a clear
    'do not decide tonight / wait N days / park' instruction. We surface
    this as a DECISION LOCK line so Iron Mind doesn't immediately try to
    execute the decision on the next operator turn."""
    if not rec:
        return False
    low = rec.lower()
    return any(t in low for t in _DECISION_LOCK_TRIGGERS)


def _format_memo_for_telegram(result: dict, decision: str) -> str:
    if not result.get("ok"):
        return (f"[advisor FAIL] after {result.get('duration_sec','?')}s "
                f"-- {result.get('error','no detail')} "
                f"(exit_code={result.get('exit_code')})")
    memo = result.get("memo") or {}
    memo_id = result.get("id") or "?"
    duration = result.get("duration_sec", "?")
    tool_count = result.get("tool_uses_count", 0)
    head = (f"[ADVISOR MEMO {memo_id}] {duration}s, {tool_count} tool calls\n"
            f"DECISION: {decision[:160]}")
    framing = (memo.get("framing") or "")[:300]
    rec = (memo.get("recommendation") or "")[:800]
    dissent = (memo.get("dissenting_case") or "")[:400]

    # Phase 2A.29 — DECISION LOCK detection. If the advisor says "park",
    # "wait N days", "do not decide", surface it as a hard line so Iron
    # Mind doesn't try to execute the decision on the next turn.
    lock_line = ""
    if _detect_decision_lock(rec):
        lock_line = ("\n\n*** DECISION LOCK ACTIVE *** — advisor recommends "
                     "deferral. Iron Mind will refuse to execute this "
                     "decision until you clear the lock with /clear_lock "
                     f"{memo_id} or the named conditions resolve.")

    body = (f"\nFraming:\n{framing}"
            f"\n\nRecommendation:\n{rec}"
            f"\n\nDissenting case (when this advice is wrong):\n{dissent}"
            f"{lock_line}")
    return f"{head}{body}\n\nFull memo: {result.get('memo_path')}"


# ════════════════════════════════════════════════════════════════
# AUDIT / BROWSING
# ════════════════════════════════════════════════════════════════

def list_advisor_memos(limit: int = 25) -> list[dict]:
    if not INDEX_FILE.exists():
        return []
    out: list[dict] = []
    try:
        with INDEX_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    if rec.get("status") == "running":
                        continue
                    out.append(rec)
                except Exception:
                    continue
    except Exception:
        return []
    out.sort(key=lambda r: r.get("started_at", ""), reverse=True)
    return out[:limit]


def get_advisor_memo(memo_id: str) -> dict:
    p = MEMO_DIR / f"{memo_id}.json"
    if not p.exists():
        return {"ok": False, "error": "memo not found"}
    try:
        return {"ok": True, **json.loads(p.read_text(encoding="utf-8"))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ════════════════════════════════════════════════════════════════
# TOOL REGISTRATION (consumed by iron_mind_v6 boot)
# ════════════════════════════════════════════════════════════════

ADVISOR_TOOL_IMPLS = {
    "claude_advise": claude_advise,
    "list_advisor_memos": list_advisor_memos,
    "get_advisor_memo": get_advisor_memo,
}

ADVISOR_TOOL_SCHEMAS = [
    {"name": "claude_advise",
     "description": (
        "Dispatch Claude (Opus 4.7) as a senior decision-support advisor "
        "for a real 'should I' question. Use this for high-stakes calls: "
        "pricing decisions, vendor choices, take/decline jobs, expand/cut, "
        "strategic moves. Iron Mind's Gemini-quick reply is wrong for these "
        "-- the memo Claude returns will be sharper, more grounded, and "
        "include the dissenting case. Takes 5-10 minutes. Returns a "
        "structured memo with framing, key_facts, options analysis, "
        "recommendation, dissenting case, open questions. Different from "
        "claude_engineer: read-only, no PR, no code changes, just deep "
        "thinking."),
     "parameters": {"type": "object", "properties": {
         "decision": {"type": "string", "description": "The decision question, sharply phrased. e.g. 'Should I take the Vertex job at $180K?'"},
         "constraints": {"type": "array", "items": {"type": "string"}, "description": "Hard constraints Alex faces (capacity, AR concentration, cash flow, etc.)."},
         "options": {"type": "array", "items": {"type": "string"}, "description": "Specific options to evaluate. Claude can add new ones."},
         "context_sources": {"type": "array", "items": {"type": "string"}, "description": "Hints about which data sources to pull (e.g. 'vector-crm:vertex_history', 'memory:negotiation_patterns')."},
         "depth": {"type": "string", "enum": ["quick", "deep", "war_game"], "description": "quick=5min memo, deep=15min steelmanning (default), war_game=pre-mortem each option."},
         "timeout_sec": {"type": "integer"},
     }, "required": ["decision"]}},

    {"name": "list_advisor_memos",
     "description": "Browse past advisor memos. Returns most-recent-first.",
     "parameters": {"type": "object", "properties": {
         "limit": {"type": "integer"},
     }, "required": []}},

    {"name": "get_advisor_memo",
     "description": "Read the full record for a single advisor memo by id.",
     "parameters": {"type": "object", "properties": {
         "memo_id": {"type": "string"},
     }, "required": ["memo_id"]}},
]
