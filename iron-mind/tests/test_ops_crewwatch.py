"""Crew-issue watch — catch + cluster crew problem texts. Locks: issue detection, the
key cluster signal (2+ distinct crew, same feature = likely BUG = CRITICAL), one-off not
clustered, normal chatter ignored, fail-closed on read error. Pure — supa_get stubbed.
"""
from __future__ import annotations
import iron_mind_ops_crewwatch as W


def _stub(monkeypatch, rows):
    class _S:
        @staticmethod
        def supa_get(table, filter="", select="*"):
            return {"ok": True, "rows": rows}
    monkeypatch.setattr(W, "_supa", lambda: _S)


def test_cluster_of_same_feature_is_critical_bug(monkeypatch):
    # 3 different crew all report timecard problems -> systemic, likely a bug
    _stub(monkeypatch, [
        {"id": 1, "from_number": "+1700", "body": "can't open my timecard", "created_at": "2999-01-01"},
        {"id": 2, "from_number": "+1701", "body": "timecard won't load", "created_at": "2999-01-01"},
        {"id": 3, "from_number": "+1702", "body": "hours page is blank, error", "created_at": "2999-01-01"},
    ])
    r = W.ops_crew_issue_scan(24)
    assert r["total_issues"] == 3
    cl = [c for c in r["clusters"] if c["feature"] == "timecard"]
    assert cl and cl[0]["crew_count"] == 3 and cl[0]["severity"] == "CRITICAL"


def test_single_report_is_not_clustered(monkeypatch):
    _stub(monkeypatch, [{"id": 1, "from_number": "+1700", "body": "can't open timecard", "created_at": "2999-01-01"}])
    r = W.ops_crew_issue_scan(24)
    assert r["total_issues"] == 1 and r["clusters"] == []   # one-off: surfaced, not a bug-cluster


def test_normal_chatter_ignored(monkeypatch):
    _stub(monkeypatch, [
        {"id": 1, "from_number": "+1700", "body": "running 20 min late to the Mattel job", "created_at": "2999-01-01"},
        {"id": 2, "from_number": "+1701", "body": "done with the install, heading out", "created_at": "2999-01-01"},
    ])
    r = W.ops_crew_issue_scan(24)
    assert r["total_issues"] == 0 and not r["clusters"]


def test_two_crew_different_features_no_false_cluster(monkeypatch):
    _stub(monkeypatch, [
        {"id": 1, "from_number": "+1700", "body": "can't log in", "created_at": "2999-01-01"},
        {"id": 2, "from_number": "+1701", "body": "photo upload broken", "created_at": "2999-01-01"},
    ])
    r = W.ops_crew_issue_scan(24)
    assert r["total_issues"] == 2 and r["clusters"] == []   # different features -> not a cluster


def test_fail_closed_on_read_error(monkeypatch):
    class _S:
        @staticmethod
        def supa_get(table, filter="", select="*"):
            raise RuntimeError("db down")
    monkeypatch.setattr(W, "_supa", lambda: _S)
    r = W.ops_crew_issue_scan(24)
    assert r["ok"] is False


def _stub_errors(monkeypatch, rows):
    class _S:
        @staticmethod
        def supa_get(table, filter="", select="*"):
            return {"ok": True, "rows": rows}
    monkeypatch.setattr(W, "_supa", lambda: _S)


def test_client_error_clusters_by_signature(monkeypatch):
    # same crash (different line numbers) recurring 3x -> one cluster (a live bug)
    _stub_errors(monkeypatch, [
        {"id": 1, "message": "TypeError: cannot read x of undefined at app.js:42", "url": "/crew"},
        {"id": 2, "message": "TypeError: cannot read x of undefined at app.js:88", "url": "/crew"},
        {"id": 3, "message": "TypeError: cannot read x of undefined at app.js:91", "url": "/crew"},
    ])
    r = W.ops_crew_error_scan(24, min_cluster=3)
    assert r["ok"] and len(r["clusters"]) == 1 and r["clusters"][0]["count"] == 3


def test_client_error_below_threshold_not_clustered(monkeypatch):
    _stub_errors(monkeypatch, [
        {"id": 1, "message": "TypeError: foo at a:1"},
        {"id": 2, "message": "TypeError: foo at a:2"},   # only 2 -> below default min 3
    ])
    assert W.ops_crew_error_scan(24, min_cluster=3)["clusters"] == []


def test_client_error_table_missing_is_soft(monkeypatch):
    class _S:
        @staticmethod
        def supa_get(table, filter="", select="*"):
            raise RuntimeError("relation crew_client_errors does not exist")
    monkeypatch.setattr(W, "_supa", lambda: _S)
    r = W.ops_crew_error_scan(24)
    assert r["ok"] is True and r["clusters"] == []   # pre-migration: no data, not an error


def test_err_sig_normalizes():
    a = W._err_sig("TypeError x at app.js:42 https://site/a")
    b = W._err_sig("TypeError x at app.js:99 https://site/b")
    assert a == b   # same crash, different line/url -> same signature
