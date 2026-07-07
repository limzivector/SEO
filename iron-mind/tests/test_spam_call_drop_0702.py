"""2026-07-02 — Alex: "all these spam calls should just be dropped and ignored — I
shouldn't get this message." lead_watch was pinging Alex for EVERY inbound call
(incl. spam) and mirroring EVERY outbound auto-text-back (incl. to spam numbers).
Now: only NAMED CRM contacts surface for calls / outbound-text mirrors. Real leads
still come through voicemail (transcript), web forms, and content-bearing texts.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


def test_spam_calls_and_autotext_dropped(monkeypatch):
    import iron_mind_lead_watch as L

    def _sb(q):
        if "direction=eq.inbound&channel=in.(call,sms)" in q:
            return [
                # spam: unknown number, bare call, no voicemail -> MUST DROP
                {"id": "1", "contact_id": None, "channel": "call", "content": "",
                 "from_address": "+19493371365", "sent_at": "2026-07-02T11:00:00", "workspace_id": "ws-bmg"},
                # real: known named contact calling back -> KEEP
                {"id": "2", "contact_id": "known1", "channel": "call", "content": "",
                 "from_address": "+15551234567", "sent_at": "2026-07-02T11:05:00", "workspace_id": "ws-bmg"},
                # inbound TEXT with content (a person typed something) -> KEEP
                {"id": "3", "contact_id": None, "channel": "sms", "content": "Hi, need a quote",
                 "from_address": "+15550009999", "sent_at": "2026-07-02T11:06:00", "workspace_id": "ws-bmg"},
                # VOICEMAIL from an unknown number (call row WITH a transcript) -> MUST KEEP
                # (regression guard: the spam-drop must NOT eat real voicemail leads)
                {"id": "4", "contact_id": None, "channel": "call",
                 "content": "Hi, this is Dave, I need a quote for an office move next month, call me back",
                 "from_address": "+15554443333", "sent_at": "2026-07-02T11:08:00", "workspace_id": "ws-bmg"},
            ]
        if "direction=eq.outbound&channel=eq.sms" in q:
            return [
                # auto-text-back to the spam caller -> MUST DROP from the mirror
                {"id": "o1", "contact_id": None, "content": "Thanks for calling, we'll reach out",
                 "from_address": "x", "to_address": "+19493371365", "sent_at": "2026-07-02T11:00:30", "workspace_id": "ws-bmg"},
                # real client text -> KEEP
                {"id": "o2", "contact_id": "known1", "content": "Your estimate is ready",
                 "from_address": "x", "to_address": "+15551234567", "sent_at": "2026-07-02T11:07:00", "workspace_id": "ws-bmg"},
            ]
        return []

    monkeypatch.setattr(L, "_sb", _sb)
    monkeypatch.setattr(L, "_contact",
                        lambda cid: {"first_name": "Jane", "last_name": "Doe"} if cid == "known1" else {})
    monkeypatch.setattr(L, "_WS_BRAND", {"ws-bmg": "bmg"})
    monkeypatch.setattr(L, "_VB_WORKSPACES", ["ws-bmg"])

    out = L._collect()
    msgs = [m for (_k, _b, m) in out]
    joined = "\n".join(msgs)

    # the spam number appears NOWHERE (neither the inbound call ping nor the outbound mirror)
    assert "19493371365" not in joined, f"spam number must be fully dropped:\n{joined}"
    # named contact calling back still pings
    assert any("call back" in m and "Jane Doe" in m for m in msgs), f"named call must ping:\n{joined}"
    # content-bearing inbound text still surfaces
    assert any("quote" in m.lower() for m in msgs), f"inbound text with content must ping:\n{joined}"
    # named client's outbound text still mirrors
    assert any("estimate is ready" in m for m in msgs), f"named client text must mirror:\n{joined}"
    # VOICEMAIL from an unknown number MUST surface (real lead — regression guard)
    assert any("voicemail" in m.lower() and "office move" in m.lower() for m in msgs), \
        f"voicemail from an unknown number must NOT be dropped:\n{joined}"
    print("PASS test_spam_calls_and_autotext_dropped")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q", "-s"]))
