"""PR-health watchdog — the net that stops a red PR passing as 'done'. Locks: a failing
gating check = red, Trigger.dev noise is NOT red, a still-running check = pending (never
green), all-pass = green, single-PR self-check, watchdog dedups by PR#+sha. Pure: _gh stubbed.
"""
from __future__ import annotations
import iron_mind_ops_prhealth as P


def _stub_gh(monkeypatch, pulls, checks_by_sha):
    def fake(path):
        if "/pulls/" in path:  # single PR
            num = int(path.rsplit("/", 1)[-1])
            for pr in pulls:
                if pr["number"] == num:
                    return {"number": num, "title": pr["title"],
                            "head": {"sha": pr["sha"]}, "html_url": pr["url"], "draft": False}
            return {"number": num, "title": "?", "head": {"sha": "deadbeef"}, "html_url": "", "draft": False}
        if path.endswith("/pulls?state=open&sort=updated&direction=desc&per_page=40") or "/pulls?state=open" in path:
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).isoformat()
            return [{"number": pr["number"], "title": pr["title"], "head": {"sha": pr["sha"]},
                     "html_url": pr["url"], "draft": False, "updated_at": now} for pr in pulls]
        if "/check-runs" in path:
            sha = path.split("/commits/", 1)[1].split("/check-runs")[0]
            return {"check_runs": checks_by_sha.get(sha, [])}
        return None
    monkeypatch.setattr(P, "_gh", fake)
    monkeypatch.setattr(P, "_pat", lambda: "sbp_test")


def _run(name, conclusion, status="completed", title=""):
    return {"name": name, "status": status, "conclusion": conclusion,
            "output": {"title": title}, "html_url": "u"}


def test_failing_build_is_red(monkeypatch):
    _stub_gh(monkeypatch,
             [{"number": 1368, "title": "crew UX", "sha": "aaa", "url": "url1368"}],
             {"aaa": [_run("build", "failure", title="Parsing error: } expected"),
                      _run("Vercel – vector-crm", "failure")]})
    r = P.ops_pr_health(pr=1368)
    assert r["ok"] and len(r["red"]) == 1 and r["red"][0]["number"] == 1368
    assert any("build" == f["name"] for f in r["red"][0]["failures"])


def test_trigger_dev_failure_is_not_red(monkeypatch):
    # the known pre-existing noise check must NOT mark a PR red on its own
    _stub_gh(monkeypatch,
             [{"number": 1367, "title": "clean PR", "sha": "bbb", "url": "url1367"}],
             {"bbb": [_run("build", "success"),
                      _run("Vercel – vector-crm", "success"),
                      _run("Trigger.dev deployment (proj:prod)", "failure", title="Config file not found")]})
    r = P.ops_pr_health(pr=1367)
    assert r["ok"] and r["red"] == [] and len(r["green"]) == 1


def test_pending_check_is_not_green(monkeypatch):
    _stub_gh(monkeypatch,
             [{"number": 9, "title": "building", "sha": "ccc", "url": "u9"}],
             {"ccc": [_run("build", None, status="in_progress")]})
    r = P.ops_pr_health(pr=9)
    assert r["ok"] and r["red"] == [] and r["green"] == [] and len(r["pending"]) == 1


def test_all_green(monkeypatch):
    _stub_gh(monkeypatch,
             [{"number": 7, "title": "good", "sha": "ddd", "url": "u7"}],
             {"ddd": [_run("build", "success"), _run("Vercel – vector-crm", "success")]})
    r = P.ops_pr_health(pr=7)
    assert r["ok"] and len(r["green"]) == 1 and not r["red"] and not r["pending"]


def test_scan_separates_red_from_green(monkeypatch):
    _stub_gh(monkeypatch,
             [{"number": 1, "title": "bad", "sha": "s1", "url": "u1"},
              {"number": 2, "title": "ok", "sha": "s2", "url": "u2"}],
             {"s1": [_run("build", "failure")], "s2": [_run("build", "success")]})
    r = P.ops_pr_health()
    assert {x["number"] for x in r["red"]} == {1} and {x["number"] for x in r["green"]} == {2}


def test_watchdog_dedups_by_pr_and_sha(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "_SEEN_F", str(tmp_path / "seen.json"))
    _stub_gh(monkeypatch,
             [{"number": 1368, "title": "crew UX", "sha": "aaaaaaaaaaaa", "url": "url"}],
             {"aaaaaaaaaaaa": [_run("build", "failure", title="boom")]})
    sent = []
    import iron_mind_v6 as V6
    monkeypatch.setattr(V6, "tg_send", lambda *a, **k: sent.append(a))
    r1 = P.run_ops_pr_health_watchdog()    # first sighting -> surfaces
    assert r1["ok"] is False and len(sent) == 1
    r2 = P.run_ops_pr_health_watchdog()    # same PR+sha -> no re-alert
    assert r2["ok"] is True and len(sent) == 1


def test_instant_checks_without_build_are_pending_not_green(monkeypatch):
    # regression (2026-06-29 dogfood): right after PR create only the instant checks exist;
    # the authoritative `build` check hasn't registered yet. Must be PENDING, never a false green.
    _stub_gh(monkeypatch,
             [{"number": 1369, "title": "cleanup", "sha": "eee", "url": "u"}],
             {"eee": [_run("Vercel Preview Comments", "success"),
                      _run("Vercel – iron-mind-command-center", "success")]})  # no `build` yet
    r = P.ops_pr_health(pr=1369)
    assert r["ok"] and r["green"] == [] and r["red"] == [] and len(r["pending"]) == 1


def test_read_failure_is_soft(monkeypatch):
    def boom(path): raise RuntimeError("github down")
    monkeypatch.setattr(P, "_gh", boom)
    monkeypatch.setattr(P, "_pat", lambda: "sbp_test")
    r = P.ops_pr_health()
    assert r["ok"] is False and "github read failed" in r["error"]


def test_blind_monitor_alerts_loudly_and_dedups(monkeypatch, tmp_path):
    # When the monitor itself can't read GitHub (dead auth), it must PING Alex once/day —
    # a watchdog that fails silently every cycle is the worst case (every push unguarded).
    import sys
    import types
    def boom(path): raise RuntimeError("gh api failed: bad credentials")
    monkeypatch.setattr(P, "_gh", boom)
    monkeypatch.setattr(P, "_SEEN_F", str(tmp_path / "seen.json"))
    sent = []
    fake_v6 = types.SimpleNamespace(tg_send=lambda msg, **kw: sent.append((msg, kw)))
    monkeypatch.setitem(sys.modules, "iron_mind_v6", fake_v6)
    first = P.run_ops_pr_health_watchdog()
    second = P.run_ops_pr_health_watchdog()   # same calendar day -> deduped, no re-ping
    assert first["ok"] is False and second["ok"] is False
    assert len(sent) == 1                       # loud once, not every cycle
    assert "BLIND" in sent[0][0] and sent[0][1].get("tag") == "ops_pr_blind"
