"""Hermetic tests for iron_mind_state_backup (nightly critical-state snapshot).

Everything runs in tmp_path with subprocess.run mocked — no real git, no live data/.
Covers: inclusion of the critical glob set, secret-pattern exclusion, the hard
refusal net, the unchanged-hash commit skip, restore dry-run/newer-local guard,
and the >20MB single-file cap.
"""
from __future__ import annotations
import os
import tarfile
from types import SimpleNamespace

import pytest

import iron_mind_state_backup as sb


# ── harness ──────────────────────────────────────────────────────────────────

def _mk(base, rel, content=b"{}"):
    p = os.path.join(base, *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(content)
    return p


def _fake_git(calls, rc=0, out=""):
    def run(cmd, cwd=None, capture_output=None, text=None, timeout=None, **kw):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")
    return run


@pytest.fixture
def repo(tmp_path, monkeypatch):
    base = str(tmp_path)
    calls = []
    monkeypatch.setattr(sb.subprocess, "run", _fake_git(calls))
    monkeypatch.setattr(sb, "_LOG", lambda *a, **k: None)
    _mk(base, "data/agentic_trader_state.json", b'{"nav": 1}')
    _mk(base, "data/thesis_ledger.jsonl", b'{"t":"ASML"}\n')
    _mk(base, "data/calibration.jsonl", b'{"p":0.6}\n')
    _mk(base, "data/calibration_gate.json", b'{"gate":true}')
    _mk(base, "data/council_outcomes.jsonl", b'{"v":1}\n')
    _mk(base, "data/world_model.json", b'{"w":1}')
    return base, calls


# ── 1. critical files are included ───────────────────────────────────────────

def test_includes_critical_files(repo):
    base, calls = repo
    res = sb.run_state_backup(base_dir=base)
    assert res["ok"] is True and res["committed"] and res["pushed"]
    expected = {"data/agentic_trader_state.json", "data/thesis_ledger.jsonl",
                "data/calibration.jsonl", "data/calibration_gate.json",
                "data/council_outcomes.jsonl", "data/world_model.json"}
    assert set(res["files"]) == expected
    with tarfile.open(res["tar"], "r:gz") as tf:
        names = {m.name for m in tf.getmembers() if m.isfile()}
    assert names == expected
    # git add -> commit ([skip ci]) -> push origin main, in order
    verbs = [c[1] for c in calls]
    assert verbs == ["add", "commit", "push"]
    assert "[skip ci]" in calls[1][-1]
    assert calls[2][1:] == ["push", "origin", "main"]


# ── 2. secret-pattern files never enter the tar ──────────────────────────────

def test_excludes_secret_pattern_files(repo):
    base, _ = repo
    _mk(base, "data/facts_token.json", b'{"tok":"x"}')       # *token*
    _mk(base, "data/calibration_secret.json", b'{"s":1}')    # *secret*
    _mk(base, "data/world_model.env.json", b"X=1")           # *.env*
    res = sb.run_state_backup(base_dir=base)
    assert res["ok"] is True
    for bad in ("data/facts_token.json", "data/calibration_secret.json",
                "data/world_model.env.json"):
        assert bad not in res["files"]
        assert bad in res["excluded"]
    with tarfile.open(res["tar"], "r:gz") as tf:
        names = {m.name for m in tf.getmembers()}
    assert not any("secret" in n or "token" in n or ".env" in n for n in names)


# ── 3. hard refusal if a secret somehow reaches the final list ───────────────

def test_refuses_on_secret_match(repo, monkeypatch):
    base, calls = repo
    _mk(base, "data/secrets.local.json", b'{"key":"K"}')
    # Simulate the primary filter failing: force the forbidden file into the
    # final selection. The independent _hard_refuse net must catch it.
    monkeypatch.setattr(sb, "_select_files", lambda _b: (
        ["data/agentic_trader_state.json", "data/secrets.local.json"], [], []))
    res = sb.run_state_backup(base_dir=base)
    assert res["ok"] is False
    assert "REFUSE" in res["reason"]
    assert calls == []  # nothing added, committed, or pushed
    assert not os.path.exists(os.path.join(base, "state_backup", "state_snapshot.tar.gz"))


# ── 4. unchanged content hash skips the commit entirely ──────────────────────

def test_hash_unchanged_skips_commit(repo):
    base, calls = repo
    r1 = sb.run_state_backup(base_dir=base)
    assert r1["committed"] is True
    n_git = len(calls)
    r2 = sb.run_state_backup(base_dir=base)
    assert r2["ok"] is True and r2["unchanged"] is True
    assert r2["committed"] is False and r2["pushed"] is False
    assert len(calls) == n_git  # zero git invocations on the unchanged run
    # A real content change re-commits
    _mk(base, "data/thesis_ledger.jsonl", b'{"t":"ASML"}\n{"t":"TSM"}\n')
    r3 = sb.run_state_backup(base_dir=base)
    assert r3["unchanged"] is False and r3["committed"] is True


# ── 5. restore dry_run lists without writing ─────────────────────────────────

def test_restore_dry_run_lists_without_writing(repo):
    base, _ = repo
    sb.run_state_backup(base_dir=base)
    victim = os.path.join(base, "data", "world_model.json")
    os.remove(victim)  # a dry run must NOT bring it back
    res = sb.restore_state(dry_run=True, base_dir=base)
    assert res["ok"] is True and res["dry_run"] is True
    assert "data/world_model.json" in res["files"]
    assert res["restored"] == []
    assert not os.path.exists(victim)
    # Real restore brings the deleted file back
    res2 = sb.restore_state(dry_run=False, base_dir=base)
    assert "data/world_model.json" in res2["restored"]
    with open(victim, "rb") as f:
        assert f.read() == b'{"w":1}'


# ── 6. newer local files survive restore unless force=True ──────────────────

def test_restore_never_overwrites_newer_unless_force(repo):
    base, _ = repo
    sb.run_state_backup(base_dir=base)
    p = os.path.join(base, "data", "agentic_trader_state.json")
    with open(p, "wb") as f:
        f.write(b'{"nav": 999}')  # newer local edit after the snapshot
    os.utime(p, (os.path.getmtime(p) + 120, os.path.getmtime(p) + 120))
    res = sb.restore_state(dry_run=False, base_dir=base)
    assert "data/agentic_trader_state.json" in res["skipped_newer"]
    with open(p, "rb") as f:
        assert f.read() == b'{"nav": 999}'  # untouched
    res2 = sb.restore_state(dry_run=False, force=True, base_dir=base)
    assert "data/agentic_trader_state.json" in res2["restored"]
    with open(p, "rb") as f:
        assert f.read() == b'{"nav": 1}'  # archived copy wins under force


# ── 7. single files over 20MB are skipped, not shipped ───────────────────────

def test_large_file_skipped(repo):
    base, _ = repo
    _mk(base, "data/episodes.jsonl", b"0" * (sb.MAX_FILE_BYTES + 1))
    res = sb.run_state_backup(base_dir=base)
    assert res["ok"] is True
    assert "data/episodes.jsonl" in res["skipped_large"]
    assert "data/episodes.jsonl" not in res["files"]
    with tarfile.open(res["tar"], "r:gz") as tf:
        assert "data/episodes.jsonl" not in {m.name for m in tf.getmembers()}


# ── git fail-open: errors return ok:False, never raise, and retry next run ───

def test_git_failure_fails_open_and_retries(repo, monkeypatch):
    base, calls = repo
    monkeypatch.setattr(sb.subprocess, "run", _fake_git(calls, rc=1, out="fatal: no remote"))
    res = sb.run_state_backup(base_dir=base)
    assert res["ok"] is False and "git add failed" in res["reason"]
    # .last_hash dropped so the next run retries instead of skipping as unchanged
    assert not os.path.exists(os.path.join(base, "state_backup", ".last_hash"))
    monkeypatch.setattr(sb.subprocess, "run", _fake_git(calls))
    res2 = sb.run_state_backup(base_dir=base)
    assert res2["ok"] is True and res2["committed"] and res2["pushed"]
