"""iron_mind_ops_prhealth.py — PR-health watchdog for the ops agent.

Root cause it fixes (2026-06-29): the ops agent pushed a crew-app PR (#1368) whose
CI build was RED and effectively treated it as shipped — it wedged on the turn wall
before it ever verified its own build. The parse error sat in an open PR.

This is the independent net so that can NEVER silently happen again:
  • run_ops_pr_health_watchdog() polls open PRs on the CRM repo on a schedule and
    surfaces any whose GATING build check is failing — even if the agent died
    mid-turn. A red PR cannot pass unnoticed.
  • ops_pr_health(pr=N) is the INLINE self-check: after `gh pr create`, the brain
    calls it to confirm the build is green before declaring the PR done. The ops
    skill now requires this (a pushed PR is not 'shipped' until CI is green).

Read-only over the GitHub API via the authenticated `gh` CLI (keyring auth, available
to the fleet on PATH; the legacy VECTOR_CRM_PAT is revoked so it's only a fallback). It
never merges, never pushes, never writes — pure verification + alerting.

Noise control: the Trigger.dev cloud check is a known pre-existing failure unrelated
to the app build (a removed integration whose GitHub App is still connected). It is
ignored here so it can't drown out real build breaks; every OTHER check gates
(fail-closed — an unknown new check is treated as gating until proven noise).
"""
from __future__ import annotations

import os
import json
import shutil
import subprocess
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

_REPO = "limzivector/vector-crm"
_API = "https://api.github.com"
_UA = "IronMind-PRHealth/1.0"
_SEEN_F = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ops_pr_health_seen.json")

# Checks that are known noise (NOT a signal the code fails to build). Substring match,
# case-insensitive. Everything else gates — a real build/lint/type/deploy check failing
# means the PR is red.
_IGNORE_SUBSTR = ("trigger.dev",)

# Conclusions that mean a completed check FAILED.
_FAIL_CONCL = ("failure", "timed_out", "cancelled", "action_required", "stale")

# The authoritative gate that must be PRESENT and PASSED before a PR is called green.
# The `build` GitHub Actions check runs lint + typecheck + next build — it's what would
# have caught #1368's syntax error. Checks register over time after a push, so until this
# one is present+green we stay pending (never a false green from the instant checks alone).
_REQUIRED_PASS = ("build",)


def _pat() -> str:
    try:
        import iron_mind_ops_client as OC
        if getattr(OC, "GITHUB_PAT", ""):
            return OC.GITHUB_PAT.strip()
    except Exception:
        pass
    return (os.environ.get("VECTOR_CRM_PAT") or "").strip()


def _gh(path: str):
    """GET the GitHub API. Primary: the authenticated `gh` CLI (keyring auth, on PATH for
    the fleet). Fallback: PAT-over-REST (only if a live VECTOR_CRM_PAT is ever provisioned —
    the current one is revoked). Returns parsed JSON. Raises if neither path works."""
    gh = shutil.which("gh") or (r"C:\Program Files\GitHub CLI\gh.exe"
                                if os.path.exists(r"C:\Program Files\GitHub CLI\gh.exe") else None)
    if gh:
        # windowless via the fleet-wide safe wrapper (2026-07-01: this raw spawn was
        # flashing a console every 30-min watchdog cycle on Alex's desktop)
        from iron_mind_subprocess_safe import run as _safe_run
        r = _safe_run([gh, "api", path.lstrip("/"), "-H", "Accept: application/vnd.github+json"],
                      timeout=40)
        if r.returncode == 0:
            txt = (r.stdout or "").strip()
            return json.loads(txt) if txt else None
        gh_err = (r.stderr or r.stdout or "").strip()[:160]
    else:
        gh_err = "gh CLI not found"

    pat = _pat()
    if pat:
        try:
            req = urllib.request.Request(_API + path, headers={
                "Authorization": f"Bearer {pat}",
                "Accept": "application/vnd.github+json",
                "User-Agent": _UA,
                "X-GitHub-Api-Version": "2022-11-28",
            })
            with urllib.request.urlopen(req, timeout=30) as resp:
                txt = resp.read().decode()
                return json.loads(txt) if txt.strip() else None
        except Exception as e:
            raise RuntimeError(f"gh api failed ({gh_err}); PAT fallback also failed: {str(e)[:80]}")
    raise RuntimeError(f"gh api failed: {gh_err}")


def _is_noise(name: str) -> bool:
    n = (name or "").lower()
    return any(s in n for s in _IGNORE_SUBSTR)


def _combined_state(sha: str) -> dict:
    """Roll up check-runs for a commit SHA into {state, failures[]}.
    failure  = a gating check failed.
    pending  = a gating check is still running, OR the authoritative build gate hasn't
               appeared/passed yet (checks register over time — never call green early).
    success  = no failures, nothing pending, AND the build gate is present + passed.
    Trigger.dev-style noise is excluded from the verdict."""
    failures = []
    saw_pending = False
    saw_any = False
    build_passed = False
    for run in (_gh(f"/repos/{_REPO}/commits/{sha}/check-runs") or {}).get("check_runs") or []:
        name = run.get("name", "")
        if _is_noise(name):
            continue
        saw_any = True
        status = run.get("status")
        concl = run.get("conclusion")
        if status != "completed":
            saw_pending = True
        elif concl in _FAIL_CONCL:
            failures.append({
                "name": name,
                "conclusion": concl,
                "detail": ((run.get("output") or {}).get("title") or "")[:160],
                "url": run.get("html_url") or run.get("details_url") or "",
            })
        elif any(req in name.lower() for req in _REQUIRED_PASS):
            build_passed = True
    if failures:
        state = "failure"
    elif saw_pending:
        state = "pending"
    elif build_passed:
        state = "success"
    elif saw_any:
        # checks exist but the authoritative build gate hasn't registered/passed yet —
        # CI is still spinning up. Never green until build is proven. Fail toward pending.
        state = "pending"
    else:
        state = "no_checks"
    return {"state": state, "failures": failures}


def _list_open_prs(hours: int):
    """Open PRs updated within the window, newest first."""
    prs = _gh(f"/repos/{_REPO}/pulls?state=open&sort=updated&direction=desc&per_page=40") or []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
    out = []
    for p in prs:
        upd = p.get("updated_at")
        try:
            when = datetime.fromisoformat(upd.replace("Z", "+00:00")) if upd else None
        except Exception:
            when = None
        if when and when < cutoff:
            continue
        out.append({"number": p.get("number"), "title": p.get("title"),
                    "sha": (p.get("head") or {}).get("sha"),
                    "url": p.get("html_url"), "draft": p.get("draft", False)})
    return out


def ops_pr_health(hours: int = 48, pr: int | None = None) -> dict:
    """Verify CI health of CRM pull requests. Pass pr=N to check ONE PR (the inline
    self-check after opening it); omit pr to scan all open PRs updated in the window.
    Returns {ok, red[], pending[], green[], summary}. A PR is 'red' when a gating build
    check fails (Trigger.dev noise excluded). Read-only."""
    try:
        if pr is not None:
            info = _gh(f"/repos/{_REPO}/pulls/{int(pr)}")
            prs = [{"number": info.get("number"), "title": info.get("title"),
                    "sha": (info.get("head") or {}).get("sha"),
                    "url": info.get("html_url"), "draft": info.get("draft", False)}]
        else:
            prs = _list_open_prs(hours)
    except Exception as e:
        return {"ok": False, "error": f"github read failed: {str(e)[:140]}"}

    red, pending, green = [], [], []
    for p in prs:
        sha = p.get("sha")
        if not sha:
            continue
        try:
            cs = _combined_state(sha)
        except Exception as e:
            # can't determine -> treat as pending, never as green (fail-closed)
            pending.append({**p, "note": f"state unknown: {str(e)[:80]}"})
            continue
        row = {"number": p["number"], "title": p["title"], "url": p["url"],
               "sha": sha, "failures": cs["failures"]}
        if cs["state"] == "failure":
            red.append(row)
        elif cs["state"] == "pending":
            pending.append(row)
        elif cs["state"] == "success":
            green.append(row)
        # no_checks -> ignore (nothing to gate on)
    summary = (f"{len(red)} red, {len(pending)} pending, {len(green)} green"
               if (red or pending or green) else "no open PRs in window")
    return {"ok": True, "red": red, "pending": pending, "green": green, "summary": summary}


def _load_seen() -> set:
    try:
        return set(json.loads(open(_SEEN_F, encoding="utf-8").read())) if os.path.isfile(_SEEN_F) else set()
    except Exception:
        return set()


def _save_seen(ids: set) -> None:
    try:
        os.makedirs(os.path.dirname(_SEEN_F), exist_ok=True)
        json.dump(sorted(ids)[-400:], open(_SEEN_F, "w", encoding="utf-8"))
    except Exception:
        pass


def run_ops_pr_health_watchdog() -> dict:
    """Deterministic direct-fn (scheduled). Surfaces NEW red PRs (gating build failing)
    to Alex so a broken PR can't sit unnoticed — even if the agent wedged before
    verifying it. Dedup by PR#+head SHA (a fresh push re-alerts). Silent when clean."""
    rep = ops_pr_health(hours=72)
    if not rep.get("ok"):
        # The MONITOR itself went blind (dead gh-CLI/PAT auth, or GitHub unreachable). A watchdog
        # that fails silently every cycle is worse than a red PR — every push is unguarded and no
        # one knows. Surface it LOUDLY, deduped to once per calendar day so it can't spam.
        try:
            marker = "__prhealth_blind__:" + datetime.now(timezone.utc).strftime("%Y-%m-%d")
            seen = _load_seen()
            if marker not in seen:
                import iron_mind_v6 as _V6
                _V6.tg_send(
                    f"⚠️ PR-health monitor is BLIND — can't read GitHub CI: {rep.get('error')}\n"
                    "Open PRs are NOT being watched until this clears (likely gh-CLI / PAT auth). "
                    "Every push is unguarded meanwhile.",
                    tag="ops_pr_blind")
                _save_seen(seen | {marker})
        except Exception:
            pass
        return {"ok": False, "error": f"pr-health read failed: {rep.get('error')}"}
    red = rep.get("red") or []
    if not red:
        return {"ok": True, "summary": rep.get("summary", "no red PRs")}
    seen = _load_seen()
    new = [r for r in red if f"{r['number']}:{r['sha'][:12]}" not in seen]
    if not new:
        return {"ok": True, "summary": f"{len(red)} red PR(s), all already surfaced"}
    try:
        import iron_mind_v6 as _V6
        lines = []
        for r in new[:6]:
            fl = "; ".join(f"{f['name']}: {f['detail'] or f['conclusion']}" for f in r["failures"][:2])
            lines.append(f"• PR #{r['number']} \"{r['title'][:60]}\" — RED: {fl}\n  {r['url']}")
        body = "\n".join(lines)
        _V6.tg_send(
            f"🚧 PR health — {len(new)} open PR(s) with a FAILING build:\n{body}\n"
            f"(A red PR is not shipped. Want me to diagnose + fix the build?)",
            tag="ops_pr_red")
    except Exception:
        pass
    _save_seen(seen | {f"{r['number']}:{r['sha'][:12]}" for r in new})
    return {"ok": False, "error": f"{len(new)} red PR(s) surfaced"}


OPS_PRHEALTH_TOOL_IMPLS = {"ops_pr_health": ops_pr_health}
OPS_PRHEALTH_TOOL_SCHEMAS = [{
    "name": "ops_pr_health",
    "description": ("Verify the CI build health of vector-crm pull requests. After you open "
                    "a PR with `gh pr create`, call this with pr=<number> to confirm the build "
                    "is GREEN before you tell Alex it's shipped — a pushed PR is NOT done until "
                    "CI passes. Omit pr to scan all recent open PRs for red builds. Returns "
                    "red[]/pending[]/green[]; each red entry names the failing check + error. "
                    "Read-only (never merges). Trigger.dev cloud noise is excluded."),
    "parameters": {"type": "object", "properties": {
        "hours": {"type": "integer", "description": "scan window for open PRs (default 48; ignored when pr is set)"},
        "pr": {"type": "integer", "description": "check a single PR number (the inline self-check after opening it)"},
    }, "required": []}}]


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1:
        print(json.dumps(ops_pr_health(pr=int(sys.argv[1])), indent=2, default=str))
    else:
        print(json.dumps(ops_pr_health(), indent=2, default=str))
