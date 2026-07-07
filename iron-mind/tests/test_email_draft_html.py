"""email_draft must send an HTML body as contentType HTML (so a gold-standard
branded draft RENDERS instead of showing raw <td> markup — the 6/27 bug), while a
plain-text body stays Text.
"""
from __future__ import annotations
import iron_mind_msgraph as G
import iron_mind_outbound_gate as OG


def _capture(monkeypatch):
    cap = {}
    def fake_req(account, method, path, body=None):
        cap["body"] = body
        return {"ok": True, "data": {"id": "draft1", "webLink": "http://x", "subject": (body or {}).get("subject")}}
    monkeypatch.setattr(G, "_graph_request", fake_req)
    OG.set_turn_origin("user_chat")   # operator turn so the draft gate passes
    return cap


def test_html_body_sets_html_contenttype(monkeypatch):
    cap = _capture(monkeypatch)
    r = G.email_draft(account="vector", to=["a@b.com"], subject="s",
                      body='<div><table><tr><td>x</td></tr></table></div>')
    assert r["ok"]
    assert cap["body"]["body"]["contentType"] == "HTML"


def test_plain_body_stays_text(monkeypatch):
    cap = _capture(monkeypatch)
    r = G.email_draft(account="vector", to=["a@b.com"], subject="s",
                      body="just a plain text note, no markup")
    assert r["ok"]
    assert cap["body"]["body"]["contentType"] == "Text"
