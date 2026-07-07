"""Event-driven War Room announce — Iron Mind proactively posts real signals.

Locks: composes a clean signal line, dedups same kind+ticker+headline within the
window, fail-opens on a post error, and is registered as a tool (impls==schemas).
"""
from __future__ import annotations
import os
import tempfile
import iron_mind_forge as F


def _fresh_dedup(monkeypatch):
    p = os.path.join(tempfile.gettempdir(), "ann_seen_pytest.json")
    if os.path.exists(p):
        os.remove(p)
    monkeypatch.setattr(F, "_ANNOUNCE_SEEN_F", p)


def test_announce_posts_then_dedups(monkeypatch):
    _fresh_dedup(monkeypatch)
    posts = []
    monkeypatch.setattr(F, "forge_warroom_post",
                        lambda content, respond_lqu=False, confirm=False:
                        (posts.append(content) or {"ok": True, "posted": True}))
    r1 = F.forge_warroom_announce("add", "DECK -18% off high, A+ 92", "DECK")
    r2 = F.forge_warroom_announce("add", "DECK -18% off high, A+ 92", "DECK")
    assert r1.get("posted") is True
    assert r2.get("skipped") == "deduped"
    assert len(posts) == 1
    assert "DECK" in posts[0] and "Iron Mind signal" in posts[0]


def test_distinct_events_both_post(monkeypatch):
    _fresh_dedup(monkeypatch)
    posts = []
    monkeypatch.setattr(F, "forge_warroom_post",
                        lambda content, respond_lqu=False, confirm=False:
                        (posts.append(content) or {"ok": True, "posted": True}))
    F.forge_warroom_announce("add", "DECK dip", "DECK")
    F.forge_warroom_announce("thesis_break", "MU break", "MU")
    assert len(posts) == 2


def test_failopen_on_post_error(monkeypatch):
    _fresh_dedup(monkeypatch)
    def boom(content, respond_lqu=False, confirm=False):
        raise RuntimeError("forge down")
    monkeypatch.setattr(F, "forge_warroom_post", boom)
    r = F.forge_warroom_announce("edge", "IBP edge 32", "IBP")
    assert r["ok"] is False and "error" in r            # never raises into the caller


def test_blocked_gate_not_marked_seen(monkeypatch):
    # if the gate blocks (posted falsy), the event must NOT be recorded as seen, so a
    # later allowed turn can still announce it.
    _fresh_dedup(monkeypatch)
    monkeypatch.setattr(F, "forge_warroom_post",
                        lambda content, respond_lqu=False, confirm=False:
                        {"ok": False, "posted": False, "error": "gate blocked"})
    r1 = F.forge_warroom_announce("add", "X dip", "X")
    assert not r1.get("posted")
    posts = []
    monkeypatch.setattr(F, "forge_warroom_post",
                        lambda content, respond_lqu=False, confirm=False:
                        (posts.append(content) or {"ok": True, "posted": True}))
    r2 = F.forge_warroom_announce("add", "X dip", "X")   # not deduped -> posts
    assert r2.get("posted") is True and len(posts) == 1


def test_tool_registered():
    assert "forge_warroom_announce" in F.FORGE_TOOL_IMPLS
    assert set(F.FORGE_TOOL_IMPLS) == {s["name"] for s in F.FORGE_TOOL_SCHEMAS}
