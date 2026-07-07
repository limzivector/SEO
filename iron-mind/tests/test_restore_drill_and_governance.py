"""2026-06-12 -- monthly restore drill automation + sandbox-autonomy governance.

The drill: a backup that has never been decrypted is a hope, not a backup --
and a failed drill is a PAGE plus an automatic self-fix dispatch, never a log
line. The governance: Alex delegated the sandbox-approval decision; the
decision (stay autonomous) lives in doctrine WITH its revisit triggers, so it
is accountable, not vibes.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import backup_state as BK
import iron_mind_telegram as TG


def test_drill_fails_closed_on_missing_dir(tmp_path):
    r = BK.run_restore_drill(backups_dir=str(tmp_path / "nope"), passphrase="x")
    assert not r["ok"] and "no offsite" in r["error"]


def test_drill_fails_closed_on_wrong_key(tmp_path):
    (tmp_path / "state_x.tar.gz.enc").write_bytes(b"not-a-fernet-blob")
    r = BK.run_restore_drill(backups_dir=str(tmp_path), passphrase="wrong")
    assert not r["ok"], "garbage/undcryptable blob must FAIL the drill"


def test_drill_passes_on_real_roundtrip(tmp_path):
    import io
    import tarfile
    from cryptography.fernet import Fernet
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"{}"
        info = tarfile.TarInfo("data/agentic_trader_state.json")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    blob = Fernet(BK._derive_key("test-pass")).encrypt(buf.getvalue())
    (tmp_path / "state_2026-06-01_020000.tar.gz.enc").write_bytes(blob)
    r = BK.run_restore_drill(backups_dir=str(tmp_path), passphrase="test-pass")
    assert r["ok"] and r["members"] == 1 and r["critical"], r


def test_drill_fails_when_critical_members_missing(tmp_path):
    import io
    import tarfile
    from cryptography.fernet import Fernet
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"x"
        info = tarfile.TarInfo("random.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    blob = Fernet(BK._derive_key("p")).encrypt(buf.getvalue())
    (tmp_path / "a.enc").write_bytes(blob)
    r = BK.run_restore_drill(backups_dir=str(tmp_path), passphrase="p")
    assert not r["ok"] and "critical" in r["error"], \
        "an archive without the trader state is the wrong archive -- FAIL"


def test_monthly_drill_wired_with_self_fix_on_failure():
    import io
    src = io.open(os.path.join(BASE_DIR, "iron_mind_tasks.py"), encoding="utf-8").read()
    assert "run_restore_drill" in src, "monthly drill must be a direct job"
    assert "RESTORE DRILL FAILED" in src, "a failed drill must PAGE Alex"
    assert "self_fix(" in src, "a failed drill must dispatch its own repair"


def test_sandbox_autonomy_decision_in_doctrine_with_triggers():
    s = TG.IM_SYSTEM
    assert "SANDBOX AUTONOMY DECISION" in s
    assert "REVISIT TRIGGERS" in s, "an autonomy decision without triggers is vibes"
    assert "drawdown kill ever fires" in s
    assert "n>=20 shows negative edge" in s
    assert "real accounts, trading-safety-core deploys, doctrine changes" in s.replace(
        "real accounts, \"\n    \"trading-safety-core deploys, doctrine changes",
        "real accounts, trading-safety-core deploys, doctrine changes") or \
        "His approval remains absolute" in s


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
