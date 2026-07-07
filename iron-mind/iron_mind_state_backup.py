"""
iron_mind_state_backup.py — NIGHTLY STATE SNAPSHOT -> PRIVATE REPO (2026-07-05)

The compounder's irreplaceable STATE (calibration record, theses, ledgers, learning)
lives only on one disk. Code survives hardware death via git; the state does not —
data/ is bulk-gitignored. This module makes the CRITICAL state files survive by
snapshotting them into a single rotating tarball committed to the already-private
GitHub repo (origin = iron-mind-private).

Design:
  * run_state_backup() gathers the critical files (glob list below, only-if-exist),
    writes state_backup/state_snapshot.tar.gz, and commits+pushes it. One rotating
    file — git history IS the retention policy.
  * HARD SAFETY: secrets never ride along. Selection excludes *secret*, *token*,
    *.env*, cache/, *.log; after selection the final file list is re-scanned against
    the same exclusions by an INDEPENDENT check, and the run REFUSES (ok:False, no
    tar committed) if anything slipped through — including secrets.local.json or
    .env by basename, unconditionally.
  * Content-hash gate: if the included files' content hash matches the last run's
    (state_backup/.last_hash, itself committed), the whole git dance is skipped —
    quiet nights produce zero commits.
  * Fail-open on git: any git error returns ok:False + reason, never raises (the
    02:40 direct task must not crash the scheduler).
  * restore_state(dry_run=True) lists / extracts the tar back into data/ after
    hardware death. Never overwrites a newer local file unless force=True.

Public API
==========
  run_state_backup(base_dir=None) -> dict     # direct-task entry
  restore_state(dry_run=True, force=False, base_dir=None) -> dict
  configure(log_fn=None)
  SCHEDULER_TASK
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import subprocess

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # hidden spawn (Windows console-flash guard)
import tarfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

BACKUP_DIRNAME = "state_backup"
TAR_NAME = "state_snapshot.tar.gz"
HASH_NAME = ".last_hash"
COMMIT_MSG = "chore(state-backup): nightly state snapshot [skip ci]"

# Single-file size cap — the snapshot protects small irreplaceable state, not bulk
# artifacts. Anything over this is skipped (and logged), never silently ballooning
# the repo.
MAX_FILE_BYTES = 20 * 1024 * 1024  # 20 MB

# ── CRITICAL state — the exact irreplaceable-learning surface ──────────────────
# Globs are relative to the repo root, forward slashes. Only files that exist are
# included; absence is normal (a young lane simply hasn't written yet).
INCLUDE_GLOBS = [
    "data/agentic_trader_state.json",
    "data/thesis_ledger.jsonl",
    "data/portfolio.json",
    "data/tasks.json",
    "data/calibration*.json*",
    "data/attribution*.json*",
    "data/council*.jsonl*",
    "data/decision*.json*",
    "data/episodes*.jsonl",
    "data/facts*.json*",
    "data/world_model*.json*",
    "data/pending_deploy.json",
    "data/wash_freezes*.json*",
    "data/self_heal_watchdog.json",
    # ── OPS AGENT state (2026-07-05, "need both immortal") — the business agent's
    # irreplaceable local learning/audit surface. CRM data itself lives in Supabase
    # (cloud-durable); these are the LOCAL records that would die with the disk.
    "data/ops_audit.jsonl",
    "data/ops_skills.json",
    "data/ops_lessons_cache.json",
    "data/ops_attribution_latest.json",
    "data/ops_autonomy_armed.json",
    "data/autonomy.json",
    "data/dunning_state.json",
    "data/quote_calibration*.jsonl",
    "data/crew_registry.json",
    "data/outbound_gate_log.jsonl",
    "data/claimed_pending_ids.json",
]

# ── Exclusions — secrets NEVER ride along, even if a glob would match one ──────
EXCLUDE_PATTERNS = ["*secret*", "*token*", "*.env*", "*.log"]
FORBIDDEN_BASENAMES = {"secrets.local.json", ".env"}

_LOG = print


def configure(log_fn=None):
    global _LOG
    if log_fn:
        _LOG = log_fn


# ════════════════════════════════════════════════════════════════
# Selection + safety (pure-ish, testable)
# ════════════════════════════════════════════════════════════════

def _posix(rel):
    return rel.replace(os.sep, "/")


def _excluded(relpath):
    """True if this relative path must never enter the snapshot."""
    p = _posix(relpath).lower()
    base = os.path.basename(p)
    if base in FORBIDDEN_BASENAMES:
        return True
    for pat in EXCLUDE_PATTERNS:
        if fnmatch.fnmatch(base, pat) or fnmatch.fnmatch(p, pat):
            return True
    # Anything living under a cache/ directory segment.
    parts = p.split("/")
    if "cache" in parts[:-1]:
        return True
    return False


def _select_files(base_dir):
    """Resolve INCLUDE_GLOBS -> (included, excluded, skipped_large). Relative
    posix paths, sorted, deduped. Selection already applies the exclusion list;
    the hard re-scan in run_state_backup() is an independent second net."""
    import glob as _glob
    included, excluded, skipped_large = [], [], []
    seen = set()
    for pattern in INCLUDE_GLOBS:
        for hit in _glob.glob(os.path.join(base_dir, *pattern.split("/"))):
            if not os.path.isfile(hit):
                continue
            rel = _posix(os.path.relpath(hit, base_dir))
            if rel in seen:
                continue
            seen.add(rel)
            if _excluded(rel):
                excluded.append(rel)
                continue
            try:
                size = os.path.getsize(hit)
            except OSError:
                continue
            if size > MAX_FILE_BYTES:
                skipped_large.append(rel)
                _LOG(f"[STATE-BACKUP] SKIP >20MB: {rel} ({size} bytes)")
                continue
            included.append(rel)
    return sorted(included), sorted(excluded), sorted(skipped_large)


def _hard_refuse(files):
    """INDEPENDENT post-selection safety net (do not merge with _excluded — the
    point is a second pass over the FINAL list). Returns a reason string if any
    file must not be committed, else None."""
    for rel in files:
        p = _posix(rel).lower()
        base = os.path.basename(p)
        if base in FORBIDDEN_BASENAMES:
            return f"HARD REFUSE: forbidden secret file matched: {rel}"
        for pat in EXCLUDE_PATTERNS:
            if fnmatch.fnmatch(base, pat) or fnmatch.fnmatch(p, pat):
                return f"HARD REFUSE: exclusion pattern {pat!r} matched included file: {rel}"
        if "cache" in p.split("/")[:-1]:
            return f"HARD REFUSE: cache/ path matched included file: {rel}"
    return None


def _content_hash(base_dir, files):
    """Deterministic hash of the snapshot CONTENT (paths + bytes). We hash the
    inputs, not the .tar.gz — gzip embeds a timestamp, so the archive bytes
    change every run even when nothing did."""
    h = hashlib.sha256()
    for rel in files:
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        with open(os.path.join(base_dir, *rel.split("/")), "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        h.update(b"\x01")
    return h.hexdigest()


# ════════════════════════════════════════════════════════════════
# Git (fail-open: errors -> ok:False reason, never raises)
# ════════════════════════════════════════════════════════════════

def _git(args, cwd):
    """Run a git command. Returns (rc, combined_output). rc=-1 on spawn failure."""
    try:
        p = subprocess.run(["git"] + list(args), cwd=cwd, capture_output=True, creationflags=_NO_WINDOW,
                           text=True, timeout=180)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return -1, f"git spawn failed: {e}"


# ════════════════════════════════════════════════════════════════
# Backup
# ════════════════════════════════════════════════════════════════

def run_state_backup(base_dir=None) -> dict:
    """Snapshot the critical state files into state_backup/state_snapshot.tar.gz
    and commit+push to origin main. Never raises; any failure returns ok:False
    with a reason. Unchanged content (vs .last_hash) skips everything."""
    try:
        base = base_dir or BASE_DIR
        backup_dir = os.path.join(base, BACKUP_DIRNAME)
        tar_path = os.path.join(backup_dir, TAR_NAME)
        hash_path = os.path.join(backup_dir, HASH_NAME)

        files, excluded, skipped_large = _select_files(base)
        result = {"ok": True, "files": files, "excluded": excluded,
                  "skipped_large": skipped_large, "tar": tar_path,
                  "unchanged": False, "committed": False, "pushed": False}

        if not files:
            result["reason"] = "no critical state files found — nothing to back up"
            _LOG(f"[STATE-BACKUP] {result['reason']}")
            return result

        # HARD SAFETY: independent re-scan of the final list. A secret in the
        # snapshot would be pushed to GitHub — refuse outright, commit nothing.
        refuse = _hard_refuse(files)
        if refuse:
            _LOG(f"[STATE-BACKUP] {refuse}")
            return {"ok": False, "reason": refuse, "files": files,
                    "committed": False, "pushed": False}

        snap_hash = _content_hash(base, files)
        result["hash"] = snap_hash
        last = None
        if os.path.exists(hash_path):
            try:
                with open(hash_path, "r", encoding="utf-8") as f:
                    last = f.read().strip()
            except OSError:
                last = None
        if last == snap_hash:
            result["unchanged"] = True
            _LOG(f"[STATE-BACKUP] content unchanged ({len(files)} files) — no commit")
            return result

        # Build the tar (arcnames are repo-relative posix paths, so restore lands
        # back in data/).
        os.makedirs(backup_dir, exist_ok=True)
        with tarfile.open(tar_path, "w:gz") as tf:
            for rel in files:
                tf.add(os.path.join(base, *rel.split("/")), arcname=rel)
        with open(hash_path, "w", encoding="utf-8") as f:
            f.write(snap_hash + "\n")

        # Commit + push (fail-open). On any git failure we drop .last_hash so the
        # next run retries the full add/commit/push instead of "unchanged"-skipping
        # forever on an unpushed snapshot.
        rel_tar = f"{BACKUP_DIRNAME}/{TAR_NAME}"
        rel_hash = f"{BACKUP_DIRNAME}/{HASH_NAME}"
        rc, out = _git(["add", rel_tar, rel_hash], cwd=base)
        if rc != 0:
            _drop_hash(hash_path)
            return {**result, "ok": False, "reason": f"git add failed: {out.strip()}"}
        rc, out = _git(["commit", "-m", COMMIT_MSG], cwd=base)
        if rc != 0:
            if "nothing to commit" in out.lower():
                _LOG("[STATE-BACKUP] git reports nothing to commit — treating as current")
                return result
            _drop_hash(hash_path)
            return {**result, "ok": False, "reason": f"git commit failed: {out.strip()}"}
        result["committed"] = True
        rc, out = _git(["push", "origin", "main"], cwd=base)
        if rc != 0:
            _drop_hash(hash_path)
            return {**result, "ok": False,
                    "reason": f"git push failed (snapshot committed locally): {out.strip()}"}
        result["pushed"] = True
        _LOG(f"[STATE-BACKUP] snapshot pushed: {len(files)} files, hash {snap_hash[:12]}")
        return result
    except Exception as e:
        _LOG(f"[STATE-BACKUP] failed: {e}")
        return {"ok": False, "reason": f"state backup failed: {e}",
                "committed": False, "pushed": False}


def _drop_hash(hash_path):
    try:
        if os.path.exists(hash_path):
            os.remove(hash_path)
    except OSError:
        pass


# ════════════════════════════════════════════════════════════════
# Restore (post hardware death)
# ════════════════════════════════════════════════════════════════

def restore_state(dry_run: bool = True, force: bool = False, base_dir=None) -> dict:
    """Extract the snapshot back into data/. dry_run lists members only. Never
    overwrites a local file that is NEWER than the archived copy unless
    force=True (a fresh clone has no local state, so the normal restore path is
    untouched by the guard). Refuses unsafe members (absolute / .. / non-data/)."""
    try:
        base = base_dir or BASE_DIR
        tar_path = os.path.join(base, BACKUP_DIRNAME, TAR_NAME)
        if not os.path.exists(tar_path):
            return {"ok": False, "reason": f"snapshot not found: {tar_path}",
                    "dry_run": dry_run}
        listed, restored, skipped_newer, skipped_unsafe = [], [], [], []
        with tarfile.open(tar_path, "r:gz") as tf:
            for m in tf.getmembers():
                if not m.isfile():
                    continue
                name = _posix(m.name)
                listed.append(name)
                unsafe = (name.startswith("/") or ".." in name.split("/")
                          or ":" in name.split("/")[0]
                          or not name.startswith("data/"))
                if unsafe:
                    skipped_unsafe.append(name)
                    continue
                if dry_run:
                    continue
                dest = os.path.join(base, *name.split("/"))
                if os.path.exists(dest) and not force:
                    try:
                        if os.path.getmtime(dest) > m.mtime:
                            skipped_newer.append(name)
                            continue
                    except OSError:
                        pass
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                src = tf.extractfile(m)
                if src is None:
                    continue
                with src, open(dest, "wb") as out:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
                restored.append(name)
        res = {"ok": True, "dry_run": dry_run, "files": listed,
               "restored": restored, "skipped_newer": skipped_newer,
               "skipped_unsafe": skipped_unsafe}
        _LOG(f"[STATE-BACKUP] restore dry_run={dry_run}: {len(listed)} in tar, "
             f"{len(restored)} written, {len(skipped_newer)} newer-local kept")
        return res
    except Exception as e:
        _LOG(f"[STATE-BACKUP] restore failed: {e}")
        return {"ok": False, "reason": f"restore failed: {e}", "dry_run": dry_run}


# ════════════════════════════════════════════════════════════════
# Scheduler wiring (direct code task — no LLM, no MCP allowlist)
# ════════════════════════════════════════════════════════════════

SCHEDULER_TASK = {
    "name": "state_backup_nightly",
    "prompt": (
        "[STATE BACKUP — nightly 02:40 AM PT]\n\n"
        "Call iron_mind_state_backup.run_state_backup() directly (deterministic code "
        "path, registered as a direct task). Snapshots the critical state files "
        "(trader state, thesis ledger, calibration, ledgers, learning) into "
        "state_backup/state_snapshot.tar.gz and commits+pushes to the private repo "
        "with [skip ci]. Silent unless it fails; output exactly NO_ACTION otherwise."
    ),
    "trigger": {"type": "daily", "at": "02:40"},
    "window_note": "Nightly critical-state snapshot -> private repo — 02:40 AM PT (after the 02:00 GC)",
}


if __name__ == "__main__":
    import json as _json
    print(_json.dumps(run_state_backup(), indent=2, default=str))
