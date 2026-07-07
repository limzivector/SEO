"""
iron_mind_garbage_collector.py — automatic disk-retention GC (2026-06-24).

Keeps the bot LEAN so the host never runs out of disk again. Runs nightly at 02:00 PT
(wired into the critical-crons thread in iron_mind_telegram), AFTER the state backup so
it prunes the freshly-written backup set. This is deterministic CODE — never an LLM
decision about what to delete.

Retention policies (per Alex 2026-06-24):
  data/xbrl_cache/       keep the 50 most-recent files (by mtime); force-delete the rest
                         (~500MB cap on downloaded SEC filings).
  data/screenshots/      delete any file older than 72h (Playwright scrape images).
  data/browser_profile/  purge the ENTIRE dir every SUNDAY (Chromium cache rot), then
                         recreate it empty. No-op on other days.
  data/backups/          keep the 3 most-recent .tar.gz backups; force-delete older ones.

SAFETY (this module deletes files on the live host):
  - Every target is resolved and confirmed to live STRICTLY under data/ (realpath check,
    no symlink escape, no ..). Anything outside data/ is refused.
  - A missing target dir is a clean no-op, never an error.
  - Each policy is independently guarded — one failure can't abort the others.
  - Every deletion is logged; run_gc() returns a structured report (freed bytes per dir).
"""
from __future__ import annotations

import os
import shutil
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")

# Retention knobs (kept module-level so they're easy to audit/tune).
XBRL_KEEP = 50
SCREENSHOT_MAX_AGE_H = 72
BACKUPS_KEEP = 3

_LOG = lambda m: print(m, flush=True)


def _under_data(path: str) -> bool:
    """True iff `path` resolves to STRICTLY inside DATA_DIR (no symlink escape, no .. )."""
    try:
        rp = os.path.realpath(path)
        base = os.path.realpath(DATA_DIR)
        return rp == base or rp.startswith(base + os.sep)
    except Exception:
        return False


def _rm_file(path: str) -> int:
    """Delete one file that lives under data/. Returns bytes freed (0 on refusal/failure)."""
    if not _under_data(path) or not os.path.isfile(path):
        return 0
    try:
        sz = os.path.getsize(path)
        os.remove(path)
        return sz
    except Exception as e:
        _LOG(f"[GC] could not delete {path}: {type(e).__name__}: {e}")
        return 0


def _keep_newest(subdir: str, keep: int, suffix: str | None = None) -> dict:
    """Keep the `keep` most-recent files (by mtime) in data/<subdir>; delete the rest.
    If `suffix` is given, only files ending with it are considered/pruned (others left)."""
    d = os.path.join(DATA_DIR, subdir)
    if not os.path.isdir(d):
        return {"dir": subdir, "status": "missing", "deleted": 0, "freed": 0}
    files = []
    for f in os.listdir(d):
        p = os.path.join(d, f)
        if os.path.isfile(p) and (suffix is None or f.endswith(suffix)):
            files.append(p)
    files.sort(key=lambda p: os.path.getmtime(p), reverse=True)   # newest first
    victims = files[keep:]
    freed = sum(_rm_file(p) for p in victims)
    kept = min(keep, len(files))
    if victims:
        _LOG(f"[GC] {subdir}: kept {kept}, deleted {len(victims)} ({freed/1e6:.1f}MB freed)")
    return {"dir": subdir, "status": "ok", "kept": kept, "deleted": len(victims), "freed": freed}


def _delete_older_than(subdir: str, max_age_h: float) -> dict:
    """Delete files in data/<subdir> older than max_age_h (by mtime)."""
    d = os.path.join(DATA_DIR, subdir)
    if not os.path.isdir(d):
        return {"dir": subdir, "status": "missing", "deleted": 0, "freed": 0}
    cutoff = time.time() - max_age_h * 3600.0
    deleted, freed = 0, 0
    for f in os.listdir(d):
        p = os.path.join(d, f)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                sz = _rm_file(p)
                if sz or not os.path.exists(p):
                    deleted += 1
                    freed += sz
        except Exception as e:
            _LOG(f"[GC] {subdir}: skip {f}: {type(e).__name__}: {e}")
    if deleted:
        _LOG(f"[GC] {subdir}: deleted {deleted} files older than {max_age_h:.0f}h ({freed/1e6:.1f}MB freed)")
    return {"dir": subdir, "status": "ok", "deleted": deleted, "freed": freed}


def _purge_dir(subdir: str) -> dict:
    """Remove the ENTIRE data/<subdir> tree, then recreate it empty (so the path stays
    valid for the next run). Used for the weekly Chromium-profile reset."""
    d = os.path.join(DATA_DIR, subdir)
    if not _under_data(d):
        return {"dir": subdir, "status": "refused (outside data/)"}
    if not os.path.isdir(d):
        return {"dir": subdir, "status": "missing", "deleted": 0, "freed": 0}
    try:
        freed = sum(os.path.getsize(os.path.join(r, f))
                    for r, _, fs in os.walk(d) for f in fs
                    if os.path.isfile(os.path.join(r, f)))
    except Exception:
        freed = 0
    try:
        shutil.rmtree(d, ignore_errors=True)   # ignore_errors: locked Chromium files are skipped, not fatal
        os.makedirs(d, exist_ok=True)
        _LOG(f"[GC] {subdir}: PURGED entire dir ({freed/1e6:.1f}MB freed), recreated empty")
        return {"dir": subdir, "status": "purged", "freed": freed}
    except Exception as e:
        _LOG(f"[GC] {subdir}: purge failed: {type(e).__name__}: {e}")
        return {"dir": subdir, "status": "error", "freed": 0, "error": str(e)[:160]}


def run_gc(now=None) -> dict:
    """Run all retention policies once. `now` (a time.struct_time) overrides 'today' so the
    Sunday browser_profile gate is testable. Returns a structured report; never raises."""
    lt = now or time.localtime()
    is_sunday = (lt.tm_wday == 6)   # Mon=0 … Sun=6
    report = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", lt), "is_sunday": is_sunday, "policies": []}

    def _safe(fn, label):
        try:
            return fn()
        except Exception as e:
            _LOG(f"[GC] policy {label} errored: {type(e).__name__}: {e}")
            return {"dir": label, "status": "error", "freed": 0, "error": str(e)[:160]}

    report["policies"].append(_safe(lambda: _keep_newest("xbrl_cache", XBRL_KEEP), "xbrl_cache"))
    report["policies"].append(_safe(lambda: _delete_older_than("screenshots", SCREENSHOT_MAX_AGE_H), "screenshots"))
    report["policies"].append(_safe(lambda: _keep_newest("backups", BACKUPS_KEEP, suffix=".tar.gz"), "backups"))
    if is_sunday:
        report["policies"].append(_safe(lambda: _purge_dir("browser_profile"), "browser_profile"))
    else:
        report["policies"].append({"dir": "browser_profile", "status": "skipped (not Sunday)", "freed": 0})

    report["total_freed_mb"] = round(sum(p.get("freed", 0) for p in report["policies"]) / 1e6, 1)
    _LOG(f"[GC] nightly run complete — freed {report['total_freed_mb']}MB"
         + (" (incl. Sunday browser_profile purge)" if is_sunday else ""))
    return report


if __name__ == "__main__":
    import json
    print(json.dumps(run_gc(), indent=2))
