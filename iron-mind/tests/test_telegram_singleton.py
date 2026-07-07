"""2026-06-12 -- cross-process update dedupe (the double-audit fix, take 2).

First attempt was a hard singleton lock; it fought pm2's autorestart into a
thrash loop (popping taskkill windows) and was reverted. The right fix is a
SOFT dedupe: an O_EXCL marker per update_id. If a duplicate poller already
claimed an update, the second skips -- no process killing, no pm2 fight.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_telegram as TG


def test_first_claim_wins_second_skips(monkeypatch, tmp_path):
    monkeypatch.setattr(TG, "_SEEN_DIR", str(tmp_path / "seen"))
    assert TG._claim_update("iron_mind", 12345) is True, "first poller claims it"
    assert TG._claim_update("iron_mind", 12345) is False, "second poller must skip"
    # a different update is independently claimable
    assert TG._claim_update("iron_mind", 12346) is True
    # same id on a DIFFERENT bot is independent (separate tokens)
    assert TG._claim_update("operations", 12345) is True


def test_claim_fails_open_on_error(monkeypatch):
    # if the marker dir can't be used, NEVER drop a real message -> claim True
    monkeypatch.setattr(TG.os, "makedirs",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    assert TG._claim_update("iron_mind", 999) is True, \
        "a marker glitch must fail OPEN (handle), never silently drop the update"


def test_prune_keeps_dir_bounded(monkeypatch, tmp_path):
    d = tmp_path / "seen"
    monkeypatch.setattr(TG, "_SEEN_DIR", str(d))
    for i in range(50):
        TG._claim_update("iron_mind", i)
    TG._prune_seen(keep=20)
    remaining = len(os.listdir(str(d)))
    assert remaining <= 20, f"prune must bound the dir, found {remaining}"


def test_reap_kills_others_not_self(monkeypatch):
    import subprocess
    me = os.getpid()
    killed = []
    calls = {"n": 0}

    def _fake_run(cmd, **kw):
        calls["n"] += 1
        if cmd[0] == "powershell":
            # report self + two orphan pids
            return type("R", (), {"stdout": f"{me}\n11111\n22222\n", "returncode": 0})()
        if cmd[0] == "taskkill":
            killed.append(cmd[cmd.index("/PID") + 1])
            return type("R", (), {"stdout": "", "returncode": 0})()
        return type("R", (), {"stdout": "", "returncode": 0})()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    TG._reap_orphan_pollers()
    assert "11111" in killed and "22222" in killed, "orphan pids must be killed"
    assert str(me) not in killed, "must NEVER kill self"


def test_reap_uses_no_window(monkeypatch):
    # the 2026-06-12 window-popping bug: every shell-out MUST hide the console
    import subprocess
    seen = []

    def _fake_run(cmd, **kw):
        seen.append(kw.get("creationflags", 0))
        return type("R", (), {"stdout": "", "returncode": 0})()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    TG._reap_orphan_pollers()
    assert seen, "reap should shell out at least once"
    assert all(f == TG._NO_WINDOW for f in seen), \
        "every subprocess must use CREATE_NO_WINDOW -- no console flashes"


def test_reap_failure_is_nonfatal(monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    TG._reap_orphan_pollers()   # must not raise


def test_clean_shutdown_installs(monkeypatch):
    import signal
    installed = {}
    monkeypatch.setattr(signal, "signal",
                        lambda s, h: installed.__setitem__(s, h))
    TG._install_clean_shutdown()
    assert signal.SIGINT in installed and signal.SIGTERM in installed, \
        "must trap SIGINT/SIGTERM so pm2 stop kills the process cleanly"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
