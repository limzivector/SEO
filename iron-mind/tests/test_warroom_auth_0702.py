"""2026-07-02 — War Room authenticated identity (make "Iron Mind" un-spoofable).

The Forge box runs a local "Iron Mind" SIM that posts under the same name. Our side now
HMAC-signs every War Room post (contract confirmed byte-compatible with the Forge server),
and verify_warroom() flags any protected-sender post that isn't authenticated.
"""
from __future__ import annotations
import hashlib
import hmac
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

_SECRET = "deadbeefcafe0123456789abcdef00112233445566778899aabbccddeeff0011"


def test_sign_payload_matches_contract(monkeypatch):
    monkeypatch.setenv("WARROOM_SECRET_IRONMIND", _SECRET)
    import iron_mind_forge as F
    p = {"sender": "Iron Mind", "content": "GRADES: TSM 88 A | -- BUY", "msg_type": "text"}
    F._warroom_sign_payload(p)
    # exact contract: HMAC-SHA256(key=secret utf-8, "sender\ncontent\nnonce\nts"), lowercase hex
    canon = f"{p['sender']}\n{p['content']}\n{p['nonce']}\n{p['ts']}"
    expect = hmac.new(_SECRET.encode("utf-8"), canon.encode("utf-8"), hashlib.sha256).hexdigest()
    assert p["sig"] == expect
    assert isinstance(p["ts"], int) and len(p["nonce"]) == 32
    assert p["sig"] == p["sig"].lower() and all(c in "0123456789abcdef" for c in p["sig"])
    print("PASS test_sign_payload_matches_contract")


def test_sign_is_noop_without_secret(monkeypatch):
    monkeypatch.delenv("WARROOM_SECRET_IRONMIND", raising=False)
    import iron_mind_forge as F
    # ensure no secrets.local.json fallback interferes in this env
    monkeypatch.setattr(F, "_warroom_secret", lambda: "")
    q = {"sender": "Iron Mind", "content": "x"}
    F._warroom_sign_payload(q)
    assert "sig" not in q and "nonce" not in q, "unsigned when no secret (safe under observe mode)"
    print("PASS test_sign_is_noop_without_secret")


def test_sign_verdict_matches_forge_canonical(monkeypatch):
    monkeypatch.setenv("WARROOM_SECRET_IRONMIND", _SECRET)
    monkeypatch.delenv("WARROOM_KEY_MODE", raising=False)
    import iron_mind_forge as F
    v = {"source": "iron_mind", "ticker": "NVDA", "stance": "BUY", "price": None, "ts": "", "horizon": 90}
    F._warroom_sign_verdict(v)
    # Forge-proposed canonical: "source\nticker\nstance\nnonce\nts"
    canon = f"{v['source']}\n{v['ticker']}\n{v['stance']}\n{v['nonce']}\n{v['ts']}"
    expect = hmac.new(_SECRET.encode("utf-8"), canon.encode("utf-8"), hashlib.sha256).hexdigest()
    assert v["sig"] == expect and isinstance(v["ts"], int)
    print("PASS test_sign_verdict_matches_forge_canonical")


def test_forge_known_answer_vectors(monkeypatch):
    """Lock byte-identity with the Forge server's own KATs (confirmed 2026-07-02, mode a =
    key=secret.encode utf-8). If the canonical/HMAC ever drifts, these fail immediately."""
    monkeypatch.delenv("WARROOM_KEY_MODE", raising=False)  # default 'utf8' == Forge mode (a)
    import iron_mind_forge as F
    kat_secret = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"
    msg_canon = "Iron Mind\nkat check one\n00112233445566778899aabbccddeeff\n1783000000"
    vd_canon = "iron_mind\nNVDA\nBUY\nffeeddccbbaa99887766554433221100\n1783000000"
    assert F._warroom_hmac(kat_secret, msg_canon) == \
        "2badacf38e349375c5c790a5823286a9c5254ef66b2515c4c783135b68c8f81a", "message KAT drift"
    assert F._warroom_hmac(kat_secret, vd_canon) == \
        "3092ccd189524077bf441b5a06cbb1355a193a34806eb0464288c8726aa94383", "verdict KAT drift"
    print("PASS test_forge_known_answer_vectors")


def test_key_mode_switch(monkeypatch):
    import iron_mind_forge as F
    monkeypatch.setenv("WARROOM_KEY_MODE", "hex")
    h_hex = F._warroom_hmac(_SECRET, "x")
    monkeypatch.setenv("WARROOM_KEY_MODE", "utf8")
    h_utf = F._warroom_hmac(_SECRET, "x")
    assert h_hex != h_utf, "the two key derivations must produce different sigs (switchable)"
    assert h_utf == hmac.new(_SECRET.encode("utf-8"), b"x", hashlib.sha256).hexdigest()
    assert h_hex == hmac.new(bytes.fromhex(_SECRET), b"x", hashlib.sha256).hexdigest()
    print("PASS test_key_mode_switch")


def test_verify_warroom_flags_impostors(monkeypatch):
    import iron_mind_forge as F
    feed = {"ok": True, "messages": [
        {"id": 1, "sender": "Iron Mind", "content": "real",  "verified": True,  "origin": "authenticated"},
        {"id": 2, "sender": "Iron Mind", "content": "SIM!",  "verified": False, "origin": "unverified"},
        {"id": 3, "sender": "The Forge", "content": "forge", "verified": True,  "origin": "authenticated"},
        {"id": 4, "sender": "The Forge", "content": "fake",  "verified": False, "origin": "unverified"},
        {"id": 5, "sender": "User",      "content": "hi",    "verified": False, "origin": "user"},
    ]}
    monkeypatch.setattr(F, "forge_warroom_read", lambda limit=40: feed)
    r = F.verify_warroom()
    assert r["ok"] and r["protected"] == 4 and r["authenticated"] == 2
    assert r["unverified_count"] == 2 and r["all_authenticated"] is False
    ids = sorted(x["id"] for x in r["unverified"])
    assert ids == [2, 4], "must flag the unverified Iron Mind + Forge posts, not the User line"
    print("PASS test_verify_warroom_flags_impostors")


def test_verify_warroom_all_clean(monkeypatch):
    import iron_mind_forge as F
    feed = {"ok": True, "messages": [
        {"id": 1, "sender": "Iron Mind", "content": "real", "verified": True, "origin": "authenticated"},
        {"id": 2, "sender": "User", "content": "hi", "origin": "user"},
    ]}
    monkeypatch.setattr(F, "forge_warroom_read", lambda limit=40: feed)
    r = F.verify_warroom()
    assert r["all_authenticated"] is True and r["unverified_count"] == 0
    print("PASS test_verify_warroom_all_clean")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q", "-s"]))
