"""2026-07-02 — ops agent must be FLAWLESS: no ghost tools, no stale-data caches.

Two guarantees, locked so they can't silently drift:

1. NO GHOST TOOLS. iron_mind_mcp exposes only CURATED names that resolve in
   SCHEMA_IDX or TOOL_IMPLS (mcp line 92 silently drops the rest). So any name in
   OPS_TOOL_NAMES that isn't registered is a ghost: the ops brain believes it has a
   tool the MCP never exposes -> silent failure. Every allowlisted ops (and wealth)
   name must resolve to a live impl. The ONLY tool allowed to be schema-less is
   claude_engineer (intentional: a blocking engineer call mid-turn is what self_fix
   replaces; see iron_mind_v6.py ~2428).

2. NO STALE-DATA CACHE on the CRM snapshot. get_crm_snapshot must read the live CRM
   via supa_get on every call (never a persisted file) and stamp an as_of. A future
   caching layer that served yesterday's rows would fail this.

The registry boot (import iron_mind_telegram) starts brain background threads, so it
runs in an isolated subprocess; the test asserts on its JSON verdict.
"""
from __future__ import annotations
import json
import os
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

# Tools that are intentionally impl-only (no structured schema exposed to the brain).
_SCHEMALESS_OK = {"claude_engineer"}

_CHECK = r"""
import os, sys, json
sys.path.insert(0, r"{base}")
_o = sys.stdout
sys.stdout = open(os.devnull, "w")
import iron_mind_telegram as T
import iron_mind_tools as TOOLS
import iron_mind_ops_client as OC
sys.stdout = _o
schema = set(T.SCHEMA_IDX); impl = set(TOOLS.TOOL_IMPLS); reg = schema | impl
ops = list(T.OPS_TOOL_NAMES); wealth = list(T.WEALTH_TOOL_NAMES)
# reverse-ghosts: ops impls that are REGISTERED but not allowlisted -> the brain/specialists
# can't call them (the MCP CURATED set = OPS+WEALTH names). Intentional internals quarantined.
_QUARANTINE = {{"ops_smoketest", "cold_start_ops_client", "ops_log_lesson"}}
print("JSON_START" + json.dumps({{
    "ops_ghosts":    [n for n in ops    if n not in reg],
    "wealth_ghosts": [n for n in wealth if n not in reg],
    "ops_schemaless":[n for n in ops if n not in schema],
    "ops_reverse_ghosts": sorted(set(OC.OPS_TOOL_IMPLS) - set(ops) - _QUARANTINE),
    "dunning_cycle": "ops_dunning_cycle" in impl and "ops_dunning_cycle" in schema,
    "dunning_touch": "ops_dunning_record_touch" in impl and "ops_dunning_record_touch" in schema,
}}) + "JSON_END")
"""


def _run_registry_check():
    code = _CHECK.format(base=BASE_DIR)
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, timeout=240, cwd=BASE_DIR).stdout
    payload = out.split("JSON_START", 1)[1].split("JSON_END", 1)[0]
    return json.loads(payload)


def test_no_ghost_ops_tools():
    r = _run_registry_check()
    assert r["ops_ghosts"] == [], f"GHOST ops tools (allowed but MCP drops them): {r['ops_ghosts']}"
    assert r["wealth_ghosts"] == [], f"GHOST wealth tools: {r['wealth_ghosts']}"
    print("PASS test_no_ghost_ops_tools")


def test_no_reverse_ghost_ops_tools():
    """Every registered ops impl must be allowlisted OR intentionally quarantined — else the
    brain/specialists can't call a tool that exists (the 2026-07-02 BMG-portal reverse-ghost)."""
    r = _run_registry_check()
    assert r["ops_reverse_ghosts"] == [], (
        f"REVERSE-GHOST ops tools (registered but NOT allowlisted -> uncallable): "
        f"{r['ops_reverse_ghosts']}. Allowlist them in OPS_TOOL_NAMES or add to _QUARANTINE.")
    print("PASS test_no_reverse_ghost_ops_tools")


def test_only_known_schemaless_tools():
    r = _run_registry_check()
    unexpected = sorted(set(r["ops_schemaless"]) - _SCHEMALESS_OK)
    assert not unexpected, (
        f"ops tools lost their schema (brain can't see param shape): {unexpected}. "
        f"If intentional, add to _SCHEMALESS_OK.")
    print("PASS test_only_known_schemaless_tools")


def test_dunning_ladder_fully_wired():
    r = _run_registry_check()
    assert r["dunning_cycle"], "ops_dunning_cycle must have BOTH impl and schema"
    assert r["dunning_touch"], "ops_dunning_record_touch must have BOTH impl and schema"
    print("PASS test_dunning_ladder_fully_wired")


def test_crm_snapshot_reads_live_and_stamps_asof(monkeypatch):
    """get_crm_snapshot must hit supa_get live (never a cache file) and stamp as_of."""
    import iron_mind_crm_ops as C

    calls = {"supa_get": 0}

    class _StubSupa:
        def supa_get(self, table, **kw):
            calls["supa_get"] += 1
            return {"ok": True, "rows": []}

    monkeypatch.setattr(C, "_supa", lambda: _StubSupa())
    monkeypatch.setattr(C, "_workspaces", lambda brand: ["11111111-1111-4111-8111-111111111111"])

    r = C.get_crm_snapshot("all")
    assert r.get("ok") is True
    assert "as_of" in r and r["as_of"], "snapshot must stamp as_of so freshness is legible"
    # live read: three tables (jobs/invoices/estimates) fetched fresh, not from a file
    assert calls["supa_get"] >= 3, f"expected live supa_get reads, saw {calls['supa_get']}"
    print("PASS test_crm_snapshot_reads_live_and_stamps_asof")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q", "-s"]))
