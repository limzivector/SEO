"""Tests for iron_mind_dunning.py — AR self-collection ladder.

Verifies: touch scheduling by invoice age, cancel-on-paid, idempotent
record_touch, smoketest exclusion, and state GC."""
from __future__ import annotations
import json
import os
import types
from datetime import datetime, timezone, timedelta

import iron_mind_dunning as D


def _inv(days_ago, status="sent", doc="INV-001", email="client@example.com",
         company="Acme", inv_id="inv-1", total=5000):
    return {
        "id": inv_id,
        "doc_number": doc,
        "client_company": company,
        "client_email": email,
        "total_amount": total,
        "balance_due": total,
        "due_date": "2026-06-01",
        "created_at": (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat(),
        "status": status,
        "workspace_id": "ws-1",
    }


def _patch_crm(monkeypatch, invoices, state_file):
    """Patch CRM + Supabase + state file so assess_dunning runs offline."""
    crm = types.SimpleNamespace(
        _workspaces=lambda b: ["ws-1"],
        WS_LABEL=types.SimpleNamespace(get=lambda k, d="?": "vector"),
    )
    supa = types.SimpleNamespace(
        supa_get=lambda table, **kw: {"ok": True, "rows": invoices},
    )
    monkeypatch.setattr(D, "_STATE_FILE", state_file)
    import sys
    monkeypatch.setitem(sys.modules, "iron_mind_crm_ops", crm)
    monkeypatch.setitem(sys.modules, "iron_mind_supabase", supa)


def test_soft_touch_at_day_7(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(8)], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 1
    assert r["actions"][0]["touch_level"] == "soft"
    assert r["actions"][0]["touch_day"] == 7


def test_firm_touch_at_day_14(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    # Pre-seed state with soft already sent
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {"inv-1": {"touches": [{"level": "soft", "queued_at": "t"}], "cancelled": False}}, "last_cycle": None},
              open(sf, "w"))
    _patch_crm(monkeypatch, [_inv(15)], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 1
    assert r["actions"][0]["touch_level"] == "firm"


def test_final_touch_at_day_30(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {"inv-1": {
        "touches": [{"level": "soft", "queued_at": "t"}, {"level": "firm", "queued_at": "t"}],
        "cancelled": False}}, "last_cycle": None}, open(sf, "w"))
    _patch_crm(monkeypatch, [_inv(35)], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 1
    assert r["actions"][0]["touch_level"] == "final"


def test_no_touch_before_day_7(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(5)], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 0


def test_cancel_on_paid(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {"inv-1": {"touches": [{"level": "soft", "queued_at": "t"}], "cancelled": False}}, "last_cycle": None},
              open(sf, "w"))
    _patch_crm(monkeypatch, [_inv(20, status="paid")], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 0
    assert len(r["cancelled"]) == 1
    assert r["cancelled"][0]["reason"] == "paid"


def test_smoketest_excluded(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    inv = _inv(10, email="smoketest@example.invalid")
    _patch_crm(monkeypatch, [inv], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 0


def test_record_touch_idempotent(tmp_path):
    sf = str(tmp_path / "dunning.json")
    D._STATE_FILE = sf
    D.record_touch("inv-x", "soft")
    D.record_touch("inv-x", "soft")  # second call should not duplicate
    state = json.load(open(sf))
    assert len(state["sequences"]["inv-x"]["touches"]) == 1


def test_all_touches_exhausted_no_action(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {"inv-1": {
        "touches": [
            {"level": "soft", "queued_at": "t"},
            {"level": "firm", "queued_at": "t"},
            {"level": "final", "queued_at": "t"},
        ],
        "cancelled": False}}, "last_cycle": None}, open(sf, "w"))
    _patch_crm(monkeypatch, [_inv(60)], sf)
    r = D.assess_dunning()
    assert r["ok"]
    assert len(r["actions"]) == 0


def test_cold_start_old_invoice_starts_at_final(monkeypatch, tmp_path):
    """2026-07-02 stress-test regression: a long-overdue invoice with NO prior touch
    must surface at its age-appropriate rung (final), not restart at 'soft'."""
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(111)], sf)   # 111 days, never touched
    r = D.assess_dunning()
    assert r["ok"] and len(r["actions"]) == 1
    assert r["actions"][0]["touch_level"] == "final", "old untouched invoice must jump to final, not soft"


def test_cold_start_midage_invoice_starts_at_firm(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(20)], sf)    # 20 days, never touched -> firm (>=14, <30)
    r = D.assess_dunning()
    assert r["ok"] and len(r["actions"]) == 1
    assert r["actions"][0]["touch_level"] == "firm"


def test_never_steps_back_after_final(monkeypatch, tmp_path):
    """Once final is sent, we do NOT regress to firm/soft on the next cycle."""
    sf = str(tmp_path / "dunning.json")
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {"inv-1": {"touches": [{"level": "final", "queued_at": "t"}],
              "cancelled": False}}, "last_cycle": None}, open(sf, "w"))
    _patch_crm(monkeypatch, [_inv(120)], sf)
    r = D.assess_dunning()
    assert r["ok"] and len(r["actions"]) == 0


def test_viewed_status_is_dunned(monkeypatch, tmp_path):
    """'viewed' invoices are open/owed and MUST be chased (were silently skipped)."""
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(10, status="viewed")], sf)
    r = D.assess_dunning()
    assert r["ok"] and len(r["actions"]) == 1
    assert r["actions"][0]["touch_level"] == "soft"


def test_settled_invoice_not_dunned(monkeypatch, tmp_path):
    """A paid-but-not-yet-flipped invoice (status open, balance_due=0) must NOT be chased —
    the old `balance_due or total_amount` dunned the full original total (2026-07-02 fix)."""
    sf = str(tmp_path / "dunning.json")
    inv = _inv(30, status="sent")
    inv["balance_due"] = 0
    _patch_crm(monkeypatch, [inv], sf)
    r = D.assess_dunning()
    assert r["ok"] and len(r["actions"]) == 0, "a settled (balance_due=0) invoice must not be dunned"


def test_voided_cancels_sequence(monkeypatch, tmp_path):
    """A 'voided' invoice (a _TERMINAL status the query now fetches) must cancel its sequence."""
    sf = str(tmp_path / "dunning.json")
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {"inv-1": {"touches": [{"level": "soft", "queued_at": "t"}],
              "cancelled": False}}, "last_cycle": None}, open(sf, "w"))
    _patch_crm(monkeypatch, [_inv(20, status="voided")], sf)
    r = D.assess_dunning()
    assert len(r["cancelled"]) == 1 and r["cancelled"][0]["reason"] == "voided"


def test_aging_uses_sent_at_not_created(monkeypatch, tmp_path):
    """The ladder counts from sent_at, not created_at — an invoice created 40d ago but SENT
    8d ago must land at soft (D+7), not final (D+30)."""
    sf = str(tmp_path / "dunning.json")
    inv = _inv(40, status="sent")   # created 40 days ago
    inv["sent_at"] = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()  # sent 8 days ago
    _patch_crm(monkeypatch, [inv], sf)
    r = D.assess_dunning()
    assert len(r["actions"]) == 1 and r["actions"][0]["touch_level"] == "soft", \
        "the D+7/14/30 clock must run from sent_at (8d=soft), not created_at (40d=final)"


def test_muted_client_not_dunned(monkeypatch, tmp_path):
    """A muted client's overdue invoices stop surfacing — the debt still tracks, it just
    goes silent. Alex: 'I know Source owes, stop pinging me.'"""
    sf = str(tmp_path / "dunning.json")
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {}, "last_cycle": None, "suppressed_clients": ["source"]},
              open(sf, "w"))
    _patch_crm(monkeypatch, [
        _inv(40, company="Source Refrigeration", inv_id="s1", doc="INV-S1"),
        _inv(40, company="Acme", inv_id="a1", doc="INV-A1"),
    ], sf)
    r = D.assess_dunning()
    assert r["ok"] and r["suppressed"] == 1
    docs = {a["doc_number"] for a in r["actions"]}
    assert docs == {"INV-A1"}, "Source must be muted, Acme must still surface"


def test_suppress_client_toggle(tmp_path):
    sf = str(tmp_path / "dunning.json")
    D._STATE_FILE = sf
    assert D.suppress_client("Source")["suppressed_clients"] == ["Source"]
    D.suppress_client("Source")  # idempotent — no duplicate
    assert json.load(open(sf))["suppressed_clients"] == ["Source"]
    out = D.suppress_client("Source", mute=False)
    assert out["suppressed_clients"] == []


def test_gc_removes_old_cancelled(tmp_path):
    sf = str(tmp_path / "dunning.json")
    old_ts = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    os.makedirs(os.path.dirname(sf), exist_ok=True)
    json.dump({"sequences": {
        "old": {"touches": [], "cancelled": True, "cancelled_at": old_ts},
        "recent": {"touches": [], "cancelled": True, "cancelled_at": datetime.now(timezone.utc).isoformat()},
    }, "last_cycle": None}, open(sf, "w"))
    D._STATE_FILE = sf
    state = D._load_state()
    D._gc_old_sequences(state)
    assert "old" not in state["sequences"]
    assert "recent" in state["sequences"]


# ── Autonomous daily surfacing (run_dunning_surface) ───────────────────────────

def test_surface_pings_due_worklist(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(8, doc="INV-77", company="Tremila", total=8950)], sf)
    sent = []
    r = D.run_dunning_surface(tg_fn=lambda m: sent.append(m) or True)
    assert r["ok"] and r["surfaced"] == 1 and r["delivered"] is True
    assert sent and "INV-77" in sent[0] and "COLLECTIONS WORKLIST" in sent[0].upper()
    assert "Tremila" in sent[0]


def test_surface_dedups_same_rung_within_window(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(8)], sf)
    sent = []
    tg = lambda m: sent.append(m) or True
    first = D.run_dunning_surface(tg_fn=tg)
    second = D.run_dunning_surface(tg_fn=tg)   # same rung, still within resurface window
    assert first["surfaced"] == 1
    assert second["surfaced"] == 0 and second["delivered"] is False
    assert len(sent) == 1                        # only one ping


def test_surface_resurfaces_after_window(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(8, inv_id="inv-9")], sf)
    sent = []
    tg = lambda m: sent.append(m) or True
    D.run_dunning_surface(tg_fn=tg)
    # age the surfaced timestamp past the resurface window
    st = D._load_state()
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    st["surfaced"] = {k: old for k in st["surfaced"]}
    D._save_state(st)
    again = D.run_dunning_surface(tg_fn=tg, resurface_days=3)
    assert again["surfaced"] == 1 and len(sent) == 2


def test_surface_silent_when_nothing_due(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(2)], sf)          # only 2 days old — no rung due
    sent = []
    r = D.run_dunning_surface(tg_fn=lambda m: sent.append(m) or True)
    assert r["surfaced"] == 0 and r["delivered"] is False and not sent


def test_worklist_msg_has_no_raw_markdown(monkeypatch, tmp_path):
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(8), _inv(20, inv_id="inv-2", doc="INV-2")], sf)
    r = D.assess_dunning()
    msg = D._build_worklist_msg(r["actions"])
    assert "**" not in msg and "`" not in msg      # plain-text aesthetic rail
    assert "COLLECTIONS WORKLIST" in msg.upper()


# ── Telegram delivery: chunk over the 4096 cap + deliver-before-dedup ───────────
# (2026-07-05 regression: a 126-invoice, 8.7k-char worklist was rejected by Telegram
#  yet still marked "surfaced", silently dropping the whole collections list for 3 days.)

def test_tg_chunks_splits_over_limit_losslessly():
    text = "\n".join(f"   • INV-{i:04d} · $5,000 · Acme ({'vector'}) · 30d" for i in range(300))
    assert len(text) > 4096
    chunks = D._tg_chunks(text)
    assert len(chunks) >= 2
    assert all(len(c) <= D._TG_LIMIT for c in chunks)
    assert "\n".join(chunks) == text               # boundaries fall between lines — nothing lost


def test_tg_chunks_hard_splits_pathological_long_line():
    line = "x" * (D._TG_LIMIT * 2 + 50)            # a single line far over the cap
    chunks = D._tg_chunks(line)
    assert all(len(c) <= D._TG_LIMIT for c in chunks)
    assert "".join(chunks) == line


def test_ops_tg_chunks_large_message(monkeypatch):
    """A worklist over Telegram's 4096 cap is split and every chunk POSTed (all-or-nothing)."""
    sends = []

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _fake_urlopen(req, timeout=15):
        sends.append(req.data)
        return _Resp()

    import urllib.request
    monkeypatch.setenv("TG_OPERATIONS_TOKEN", "x")
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "123")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    big = "\n".join(f"line {i} ............................." for i in range(300))
    assert len(big) > 4096
    assert D._ops_tg(big) is True
    assert len(sends) >= 2                          # actually chunked into multiple messages


def test_ops_tg_all_or_nothing_on_chunk_failure(monkeypatch):
    """If any chunk is rejected, _ops_tg returns False so the caller re-tries next cycle."""
    calls = {"n": 0}

    class _Resp:
        def __init__(self, status): self.status = status
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def _fake_urlopen(req, timeout=15):
        calls["n"] += 1
        return _Resp(200 if calls["n"] == 1 else 400)   # first ok, second rejected

    import urllib.request
    monkeypatch.setenv("TG_OPERATIONS_TOKEN", "x")
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "123")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    big = "\n".join(f"line {i} ............................." for i in range(300))
    assert D._ops_tg(big) is False


def test_surface_failed_delivery_retries_next_cycle(monkeypatch, tmp_path):
    """A push that fails to deliver must NOT be dedup-recorded — else the worklist is
    silently dropped for `resurface_days` (the exact 2026-07-05 126-invoice failure)."""
    sf = str(tmp_path / "dunning.json")
    _patch_crm(monkeypatch, [_inv(8, doc="INV-77")], sf)
    sent = []
    r1 = D.run_dunning_surface(tg_fn=lambda m: sent.append(m) or False)   # delivery fails
    assert r1["due"] == 1 and r1["delivered"] is False and r1["surfaced"] == 0
    # nothing should be recorded as surfaced
    assert not D._load_state().get("surfaced")
    # next cycle must RE-attempt, not silently skip
    r2 = D.run_dunning_surface(tg_fn=lambda m: sent.append(m) or True)    # delivery succeeds
    assert r2["delivered"] is True and r2["surfaced"] == 1
    assert len(sent) == 2                            # attempted both cycles, never dropped
