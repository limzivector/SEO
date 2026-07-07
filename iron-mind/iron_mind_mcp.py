"""
Iron Mind MCP server (persistent, streamable-http).

Exposes the curated ops + wealth tools to Claude Code so `claude -p` (FREE on
the Claude Max subscription) can call them natively with VERIFIED data --
making tool-calling keyless ($0) instead of the metered Gemini API.

Brain is imported ONCE at startup (no per-call reboot). Brand is forced to
Vector+BMG on every brand-aware tool (Stucco physically unreachable).
Run as a long-lived PM2 service; the Telegram bots point `claude -p` at it.
"""
from __future__ import annotations
import os
import sys
import json
import asyncio
import socket
import subprocess


# ---------------------------------------------------------------------------
# FAST SINGLETON DEFER -- runs BEFORE the heavy brain import below (which
# triggers a world-model DB refresh on every boot). PM2 fork-mode on Windows
# perpetually respawns a TRACKED twin even while the real server is stable
# (supervision can't hold the served pid). Pre-fix, each twin paid a full brain
# import + world-model DB refresh (~every 15s) before bowing out, and its multi-
# second lifetime looked "stable" to PM2 so it respawned tightly. Deferring HERE,
# before any import, makes a redundant twin exit sub-second: zero DB work, and
# fast enough to trip PM2 min_uptime so exp-backoff ramps and respawns space out.
# Zero downtime -- the healthy incumbent keeps serving. The full health-aware
# boot (incl. reaping a genuinely STUCK/unresponsive holder) still runs in
# __main__ for the port-held-but-dead case and the free-port normal boot.
# ---------------------------------------------------------------------------
def _fast_defer_if_incumbent_healthy(host: str = "127.0.0.1", port: int = 8765) -> None:
    if os.environ.get("MCP_NO_DEFER"):          # escape hatch
        return
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))                    # port FREE -> we are the singleton
        s.close()
        return
    except OSError:
        try:
            s.close()
        except Exception:
            pass
    import http.client                          # port HELD -> is the holder a LIVE MCP?
    try:
        c = http.client.HTTPConnection(host, port, timeout=4.0)
        try:
            c.request("GET", "/mcp")
            c.getresponse()                     # any HTTP response == alive incumbent
        finally:
            c.close()
    except Exception:
        return                                  # held but UNRESPONSIVE -> __main__ reaps it
    # BOUNDED TAKEOVER (2026-07-05): endless polite deferral is itself a failure mode.
    # If PM2 keeps spawning us, PM2 owns NOTHING serving -- the healthy incumbent is an
    # ORPHAN (the 915-restart churn: supervised twins bowed out forever while an
    # unsupervised server held the port). 6+ defers inside 15 min = persistent orphan:
    # reap it ONCE and take the port, so supervision converges on the serving process.
    # One-shot per window (counter clears on takeover) -- no kill war.
    try:
        import json as _j, time as _t
        _df = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "cache",
                           "mcp_defer_count.json")
        try:
            _d = _j.load(open(_df, encoding="utf-8"))
        except Exception:
            _d = {"n": 0, "t0": _t.time()}
        if _t.time() - _d.get("t0", 0) > 900:
            _d = {"n": 0, "t0": _t.time()}
        _d["n"] = _d.get("n", 0) + 1
        if _d["n"] >= 6:
            import subprocess as _sp
            _r = _sp.run(["netstat", "-ano"], capture_output=True, text=True, timeout=10,
                         creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
            _pid = None
            for _ln in (_r.stdout or "").splitlines():
                if f":{port}" in _ln and "LISTENING" in _ln:
                    _pid = _ln.split()[-1]
                    break
            if _pid and _pid.isdigit() and int(_pid) != os.getpid():
                print(f"[MCP] TAKEOVER: {_d['n']} consecutive defers in <15min -- the healthy "
                      f"incumbent (pid {_pid}) is an unsupervised ORPHAN. Reaping it once so "
                      f"supervision converges on the serving process.", flush=True)
                _sp.run(["taskkill", "/PID", _pid, "/F"], capture_output=True, timeout=10,
                        creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
                _j.dump({"n": 0, "t0": _t.time()}, open(_df, "w", encoding="utf-8"))
                _t.sleep(1.5)
                return          # port now free -> proceed to boot as the supervised server
        _j.dump(_d, open(_df, "w", encoding="utf-8"))
    except Exception:
        pass                    # guard is best-effort; deferral below stays the safe default
    print("[MCP] a HEALTHY instance already serves 8765 -- fast-deferring pre-import "
          "(exit 0): no DB work, no tight respawn.", flush=True)
    os._exit(0)


if __name__ == "__main__":
    _fast_defer_if_incumbent_healthy()

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _wait_for_port(host, port, timeout_s=12):
    """Preflight: a normal PM2 restart briefly overlaps with the dying old
    instance, so the port can stay in use for a second or two. WAIT for it to
    free -- do NOT kill the holder.

    (The previous version taskkill'd whatever held the port. That caused a
    self-sustaining restart loop: each new instance killed the previous
    PM2-managed one, PM2 respawned, the new one killed the next, forever --
    flooding the desktop with console windows. Killing is gone for good.)

    If the port never frees, return anyway; the real bind will then fail and
    PM2 retries with exponential backoff (so a stuck port can never flood)."""
    import time
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind((host, port))
            s.close()
            return  # free
        except OSError:
            try:
                s.close()
            except Exception:
                pass
            time.sleep(0.5)
    print(f"[MCP] port {port} still busy after {timeout_s}s; binding anyway (PM2 will back off if it fails)", flush=True)

# Boot the brain silently (banners -> devnull), reuse the telegram service's
# curated tool lists + schema index so the two never drift.
_o = sys.stdout
sys.stdout = open(os.devnull, "w")
import iron_mind_telegram as T  # boots iron_mind_v6, builds SCHEMA_IDX + tool lists
import iron_mind_tools as TOOLS
sys.stdout = _o

from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp import types  # noqa: E402

SCHEMA_IDX = T.SCHEMA_IDX
CURATED = list(dict.fromkeys(list(T.OPS_TOOL_NAMES) + list(T.WEALTH_TOOL_NAMES)))
HOST = "127.0.0.1"
PORT = 8765


def _to_jsonschema(sch):
    """Gemini-style parameters -> JSON Schema (lowercase types)."""
    def conv(node):
        if not isinstance(node, dict):
            return node
        out = {}
        for k, v in node.items():
            if k == "type" and isinstance(v, str):
                out["type"] = v.lower()
            elif k == "properties" and isinstance(v, dict):
                out["properties"] = {kk: conv(vv) for kk, vv in v.items()}
            elif k == "items":
                out["items"] = conv(v)
            else:
                out[k] = v
        return out
    p = sch.get("parameters") or {}
    js = conv(p) if p else {}
    if not isinstance(js, dict):
        js = {}
    js.setdefault("type", "object")
    js.setdefault("properties", {})
    return js


_TOOLS = [n for n in CURATED if (n in SCHEMA_IDX or n in TOOLS.TOOL_IMPLS)]

mcp = FastMCP("ironmind", host=HOST, port=PORT)


@mcp._mcp_server.list_tools()
async def _list_tools():
    out = []
    for n in _TOOLS:
        sch = SCHEMA_IDX.get(n)
        if sch:
            desc = (sch.get("description") or n)[:400]
            inp = _to_jsonschema(sch)
        else:
            # schema-less tool (e.g. propose_trade): expose via its docstring + permissive args.
            impl = TOOLS.TOOL_IMPLS.get(n)
            desc = ((getattr(impl, "__doc__", None) or n).strip())[:700]
            inp = {"type": "object", "properties": {}, "additionalProperties": True}
        out.append(types.Tool(name=n, description=desc, inputSchema=inp))
    return out


# Tools where 'brand' is an AGGREGATE SCOPE selector (not a single-business
# discriminator). For these we force 'vecbmg' so an 'all' scope can never leak
# Stucco rows. Every OTHER brand-bearing tool (ops_build_estimate, ops_build_invoice,
# ops_dispatch_via_agent, ops_create_walkthrough, ops_stage_pending_approval,
# ops_smoketest, ...) uses 'brand' as a WRITE discriminator that must resolve to ONE
# business -- there we MUST preserve the caller's vector|bmg and only block Stucco.
_SCOPE_BRAND_TOOLS = {
    "get_pending_estimates",
    # 2026-07-02 stress test: get_crm_snapshot + get_ar_aging leaked Stucco rows on
    # brand='all' because only get_pending_estimates was force-scoped. Every AGGREGATE
    # read (brand = a scope selector, not a write discriminator) must force vecbmg so
    # 'all' can never surface Stucco.
    "get_crm_snapshot", "get_ar_aging", "get_jobs_schedule",
    "get_dealer_scorecard",
    "ops_attribution",
    # NOTE: get_dealer_health is intentionally NOT here — it takes dealer_name (no brand),
    # reads the already-Vector+BMG world model, and force-injecting brand crashed it.
}
_STUCCO_ALIASES = {"stu", "stucco", "stucco champions", "stuccochampions"}


def _is_stucco(v):
    s = str(v or "").lower().strip()
    return s in _STUCCO_ALIASES or "stucco" in s


_MAX_TOOL_CHARS = 24000  # was a naive 9000-char slice that CORRUPTED JSON and dropped the
                         # trailing 'totals' of get_crm_snapshot (2026-07-02 stress test).


def _fit_payload(res, limit=_MAX_TOOL_CHARS) -> str:
    """Serialize a tool result under `limit` chars WITHOUT emitting invalid JSON and
    WITHOUT dropping summary fields. Trims the largest LIST-valued keys first (replacing
    the dropped tail with a count notice); scalar/dict fields (ok, totals, summary, as_of)
    always survive. Only falls back to a hard slice if trimming can't get there."""
    full = json.dumps(res, default=str)
    if len(full) <= limit or not isinstance(res, dict):
        return full if len(full) <= limit else full[:limit]
    trimmed = dict(res)
    list_keys = sorted([k for k, v in trimmed.items() if isinstance(v, list)],
                       key=lambda k: len(json.dumps(trimmed[k], default=str)), reverse=True)
    for k in list_keys:
        if len(json.dumps(trimmed, default=str)) <= limit:
            break
        orig_n = len(res[k])
        arr = trimmed[k]
        while arr and len(json.dumps(trimmed, default=str)) > limit:
            arr = arr[:max(0, len(arr) // 2)]
            trimmed[k] = arr
            trimmed[k + "_truncated"] = f"{orig_n} total; {len(arr)} shown (MCP payload cap)"
    out = json.dumps(trimmed, default=str)
    return out if len(out) <= limit else out[:limit]


@mcp._mcp_server.call_tool()
async def _call_tool(name, arguments):
    args = dict(arguments or {})
    sch = SCHEMA_IDX.get(name) or {}
    props = (sch.get("parameters") or {}).get("properties") or {}
    # Stucco firewall (Vector + BMG only). Two rules, in order:
    #  1) ANY explicit Stucco brand -> hard block (Stucco stays physically unreachable).
    #  2) For AGGREGATE-SCOPE tools that TAKE a brand: coerce only an aggregate/empty brand
    #     ('all'/'') to vecbmg so it can't leak Stucco -- but PRESERVE an explicit
    #     vector|bmg so the filter still works (the 2026-07-02 'brand is a no-op' fix).
    # Only touch 'brand' on tools whose schema declares one -- injecting it into a
    # no-brand tool (get_dealer_health) crashed every call.
    if _is_stucco(args.get("brand")):
        res = {"error": "Stucco is out of scope for Operations -- Vector and BMG only."}
        return [types.TextContent(type="text", text=json.dumps(res))]
    if name in _SCOPE_BRAND_TOOLS and "brand" in props:
        _b = str(args.get("brand") or "").lower().strip()
        if _b in ("", "all"):
            args["brand"] = "vecbmg"
        # else: explicit 'vector' | 'bmg' is preserved verbatim.
    #
    # Mark this as a user-initiated turn for the outbound gates. This MCP server
    # only ever handles operator-driven tool calls (request/response over
    # streamable-http); it never runs the autonomous loops (proactive/sentinel/
    # L6/inbox_brain), which live in separate processes that set their own
    # turn_origin. Without this, turn_origin stays None here and the Step-15
    # gate, the central-billing Domain Firewall, and the Stale-Estimate Firewall
    # all treat legitimate operator drafts as autonomous and block them
    # (e.g. every estimate/reply to Source COI, CFS, Vertex, NBF, UI, Emerald
    # Blue, and any reply that references a sent estimate). Cleared in finally so
    # the thread-local never leaks across calls.
    def _dispatch():
        # turn_origin is a THREAD-LOCAL, so it must be set in the same thread that
        # runs dispatch. asyncio.to_thread runs this on a worker thread (not the
        # event-loop thread), so set/clear it here -- not in the coroutine -- or
        # the outbound gates would see turn_origin=None and block operator drafts.
        _OG = None
        try:
            import iron_mind_outbound_gate as _OG
            _OG.set_turn_origin("user_chat")
        except Exception:
            _OG = None
        try:
            return TOOLS.dispatch(name, args)
        except Exception as e:
            return {"error": f"tool {name} crashed: {e}"}
        finally:
            if _OG is not None:
                try:
                    _OG.set_turn_origin(None)
                except Exception:
                    pass

    # Run the synchronous dispatch OFF the event loop. Tools can be slow
    # (get_portfolio does a Robinhood login + Finviz fetch; estimate/PDF tools
    # drive Chromium), and a blocking call here freezes the whole streamable-http
    # server -- so a second agent turn's `claude -p` cannot complete its MCP
    # handshake and the entire ironmind tool surface "fails to load" for that
    # turn. Offloading keeps the server responsive to new connections + concurrent
    # tool calls. This was the root cause of the intermittent "tools not connected".
    res = await asyncio.to_thread(_dispatch)
    return [types.TextContent(type="text", text=_fit_payload(res))]


def _reap_port_holder(port: int = PORT):
    """If `port` is STILL held after the grace wait, the holder is a stuck
    iron_mind_mcp.py orphan -- kill it so this instance can bind.

    History: _hard_exit (os._exit on SIGTERM) is supposed to free the port on a
    pm2 restart, but pm2's Windows signal delivery is flaky and the old instance
    sometimes lingers. The first fix reaped by ABSOLUTE AGE (>90s) -- but a young
    orphan from a rapid re-restart (84s old) slipped under that floor and the
    swarm came back (2026-06-14). The correct staleness signal for a singleton-
    PORT service is "still bound after we already waited out a clean handoff",
    NOT how old the process is: _wait_for_port already gave the old instance its
    grace window, so anything still on the port now is stuck. We only ever kill a
    process whose command line is iron_mind_mcp.py and isn't us. pm2 runs exactly
    ONE mcp app, so that process is the abandoned prior instance, never a live
    competitor -> no kill war (the failure mode of the old unconditional kill).
    Best-effort, non-fatal, no console flash."""
    import subprocess as _sp
    ps_cmd = (
        "$h=(Get-NetTCPConnection -LocalPort %d -State Listen "
        "-ErrorAction SilentlyContinue).OwningProcess; "
        "if ($h) { Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
        "Where-Object { $_.ProcessId -in $h -and "
        "$_.CommandLine -like '*iron_mind_mcp.py*' } | "
        "Select-Object -ExpandProperty ProcessId }"
    ) % int(port)
    try:
        me = os.getpid()
        ps = _sp.run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_cmd],
                     capture_output=True, text=True, timeout=20,
                     creationflags=_NO_WINDOW)
        pids = [int(x) for x in (ps.stdout or "").split() if x.strip().isdigit()]
        for pid in pids:
            if pid != me:
                _sp.run(["taskkill", "/F", "/PID", str(pid)],
                        capture_output=True, creationflags=_NO_WINDOW)
                print(f"[MCP] reaped stuck port-{port} holder pid {pid} "
                      "(still bound after grace wait)", flush=True)
    except Exception as e:
        print(f"[MCP] port-holder reap skipped (non-fatal): {e}", flush=True)


def _port_is_held(host: str = HOST, port: int = PORT) -> bool:
    """True if something is bound to (host, port) right now."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        s.close()
        return False
    except OSError:
        try:
            s.close()
        except Exception:
            pass
        return True


def _port_holder_healthy(host: str = HOST, port: int = PORT, timeout: float = 4.0) -> bool:
    """Is the process ALREADY on `port` a LIVE, serving MCP? Quick HTTP probe:
    ANY HTTP status line back (even 400/405/406) => a healthy incumbent we must
    NOT kill. A hang/refusal => a stuck holder, safe to reap. This is the signal
    that lets a fresh boot DEFER to a healthy incumbent instead of murdering it
    -- the fix for the self-sustaining reaper war (2026-07-05), where PM2's flaky
    Windows signal delivery left two live instances that taskkill'd each other
    forever (exactly the regression _wait_for_port's docstring said was 'gone')."""
    import http.client
    try:
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            c.request("GET", "/mcp")
            c.getresponse()          # any HTTP response == alive
            return True
        finally:
            c.close()
    except Exception:
        return False


def _hard_exit(*_a):
    """Force immediate process death on any stop signal. The brain (v6) spawns
    many non-daemon threads, so a graceful shutdown can hang in mcp.run() and
    leave an orphan holding port 8765 -- which is what caused the recurring PM2
    restart divergence (PM2 respawns a new instance that can't bind). os._exit
    bypasses thread cleanup so the OLD instance always dies on restart -> the new
    one binds cleanly. No more orphans."""
    try:
        print("[MCP] stop signal -> hard exit (releasing port)", flush=True)
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    import signal as _signal
    for _signame in ("SIGTERM", "SIGINT", "SIGBREAK"):
        try:
            _signal.signal(getattr(_signal, _signame), _hard_exit)
        except Exception:
            pass
    # FAST DEFER: if a HEALTHY instance is already serving 8765, bow out NOW --
    # before the 12s grace wait. A sub-second exit trips PM2's min_uptime so its
    # exp-backoff ramps and the doomed twin stops respawning tightly (otherwise a
    # 12s-then-exit twin looks "stable" to PM2 and it respawns on a tight loop,
    # inflating the restart count for no reason). Zero downtime: the incumbent
    # keeps serving; only the redundant twin goes away. (Root of the twin itself
    # is the PyManager bin\python.exe shim -> PM2 tracks the shim, not the real
    # server; deferring makes that harmless.)
    if _port_is_held(HOST, PORT) and _port_holder_healthy(HOST, PORT):
        print("[MCP] a HEALTHY instance already serves 8765 -- deferring immediately "
              "(exit 0). No reaper war, no tight respawn.", flush=True)
        os._exit(0)
    _wait_for_port(HOST, PORT)        # grace: a clean handoff releases the port here
    if _port_is_held(HOST, PORT):
        # Port STILL held after the grace wait. The old path unconditionally
        # taskkill'd the holder -- but when PM2's flaky Windows signals leave TWO
        # live instances, that becomes a self-sustaining kill war (each boot
        # murders the other, PM2 respawns, forever -- observed 2026-07-05). So:
        # DEFER to a HEALTHY incumbent (it's already serving -> we exit, zero
        # downtime, no war) and only reap a genuinely STUCK/unresponsive holder.
        if _port_holder_healthy(HOST, PORT):
            print("[MCP] port 8765 already served by a HEALTHY instance -- deferring "
                  "(exit 0), NOT killing it. Singleton stays up; no reaper war.", flush=True)
            os._exit(0)
        print("[MCP] port 8765 held by an UNRESPONSIVE holder -- reaping the stuck orphan.", flush=True)
        _reap_port_holder(PORT)           # stuck orphan (hung, not serving) -> kill it
        _wait_for_port(HOST, PORT, timeout_s=6)  # let the freed port settle before bind
    # (Order-history pre-warm removed: the OAuth get_equity_orders(symbol,state)
    # filter is the primary tax-lot path now -- fast + reliable -- so warming the
    # robin_stocks fallback cache on every boot just hammered RH into 429s for no
    # benefit. rh_position_lots still works on demand as the fallback.)
    print(f"[MCP] ironmind serving {len(_TOOLS)} tools on http://{HOST}:{PORT}/mcp", flush=True)
    mcp.run(transport="streamable-http")
