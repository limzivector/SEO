"""
Iron Mind -- Autonomous Agentic Trading Engine.

Turns the A+ analyst brain into a hands-off trader for the Robinhood AGENTIC
sandbox account (and ONLY that account). Real money, so the design law is:

    THE BRAIN ADVISES, HARD CODE DECIDES WHAT ACTUALLY EXECUTES.

The brain (claude, full read + research tools) proposes structured trades. It is
NEVER given an order-placement tool in the decision step, so it physically cannot
place a trade -- it can only propose. Deterministic code then validates every
proposed order against hard risk locks and is the SOLE thing that ever places an
order, and only on the Agentic account, and only when armed.

Layered safety (every one independent, fail-safe OFF):
  1. ARM SWITCH  -- env IRON_MIND_AGENTIC_ARMED must be true-ish. Default => DRY-RUN
     (proposes + logs, places nothing). Tonight it stays OFF.
  2. ACCOUNT LOCK -- trades ONLY the Agentic account (cash, agentic_allowed=true).
     Robinhood itself rejects orders on the real Individual/Roth accounts.
  3. RISK LOCKS (reused from iron_mind_robinhood, reject-not-clamp):
       - per-name cap, no leverage / options / shorting, can't sell more than held,
       - keep a cash floor.
  4. CIRCUIT BREAKERS -- total-drawdown KILL (daily-loss buy-pause DISABLED, pig mode)
     (halts ALL trading + alerts) measured off the high-water mark.
  5. APPEND-ONLY LEDGER + broker reconciliation (broker is truth; mismatch halts).
  6. Every cycle reports to Telegram. Nothing happens silently.

Run modes:
  python iron_mind_trader.py cycle     # run ONE trading cycle now
  python iron_mind_trader.py loop      # run continuously during market hours
  python iron_mind_trader.py status    # print state, no trading
  python iron_mind_trader.py arm-check # print whether live trading is armed
"""
from __future__ import annotations
import os
import re
import sys
import json
import math
import time
import socket
import threading
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Force UTF-8 stdout/stderr (Windows defaults to cp1252 -> '�' + UnicodeEncodeError
# crashes on em-dashes / arrows in brain-generated trade rationales). errors=replace.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    from zoneinfo import ZoneInfo
    PACIFIC = ZoneInfo("America/Los_Angeles")
    EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    PACIFIC = EASTERN = timezone.utc

# Force UTF-8 on stdout/stderr so LLM-generated text (em-dashes, the minus sign
# U+2212, the warning glyph U+26A0) can NEVER crash a trading cycle on a cp1252
# Windows console. This lives in code -- not only the PM2 launcher env -- so the
# trader is safe even when run directly. Confirmed real: cycles raised
# 'charmap' codec errors on '⚠' (11:48) and '−' (12:58) on 2026-06-05.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _hidden_si():
    """SW_HIDE startupinfo — pairs with CREATE_NO_WINDOW to kill the claude.ps1/.cmd shim flash."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return si

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = Path(BASE_DIR) / "data"
STATE_PATH = DATA_DIR / "agentic_trader_state.json"
LEDGER_PATH = DATA_DIR / "agentic_trader_ledger.jsonl"

MCP_WEALTH = os.path.join(BASE_DIR, "mcp_wealth.json")

# ----- Hard risk config (code-enforced; the brain cannot loosen these) -------
ARM_ENV = "IRON_MIND_AGENTIC_ARMED"      # fail-safe OFF
AGENTIC_ACCOUNT = "440425833"            # the ONLY account this engine may ever trade
#   (cash, agentic_allowed=true). CODE-LOCKED account wall: every order is asserted
#   against this constant before placement, and any cycle whose snapshot reads a
#   DIFFERENT account number aborts. This is defense-in-depth ABOVE Robinhood's
#   server-side agentic_allowed=false rejection on the real Individual/Roth accounts
#   -- so the wall holds even if the broker backstop ever changes. Fail-closed: a
#   mismatch refuses to trade (it can never route an order to the wrong account).
# 2026-06-08 -- operator doctrine: MAX compounding growth in the absolute best
# businesses, concentration is NOT a sin. The DIVERSIFICATION caps are loosened
# hard so the engine can pile into the best names (incl. all-AI if those ARE the
# best) instead of being forced to trim winners. The SURVIVAL + QUALITY gates
# stay untouched (they enforce "best businesses, no bullshit"): F-grade/garbage
# block, -20% drawdown KILL, no leverage/options/short, the account wall, the
# 25%-down forced stop-review. Per-name is now a high CONVICTION ceiling (a
# blast-radius limit on a single autonomous decision), not a diversification rule.
PER_NAME_CAP = 0.60                      # up to 60% of sandbox equity in ONE name (deep conviction)
CASH_FLOOR = 0.0                         # PIG MODE (Alex 2026-06-18): no cash drag --
                                         # deploy ALL settled cash. This was 2% of equity;
                                         # it's a cash account (no margin), so 100%-invested
                                         # is NOT a ruin risk, and GFV is already guarded by
                                         # the settled-cash gate + unsettled-sell guard. The
                                         # REAL survival gates are untouched: -20% DD kill,
                                         # 60% conviction ceiling, no leverage,
                                         # F-grade block, account wall, two-key execution.
DAILY_LOSS_HALT = None                   # PIG MODE (Alex 2026-06-18): daily-loss buy-pause
                                         # DISABLED -- the pig BUYS the dip on red days. Was
                                         # 0.08 (-8% day -> pause buys). Removing it only lets
                                         # the bot keep BUYING into weakness (settled-cash only,
                                         # still per-name capped, never sells); it is NOT a ruin
                                         # gate. The -20% halt + the rest still stand.
TOTAL_DD_KILL = 0.20                     # -20% off high-water -> KILL all trading (survival backstop)
MAX_ORDERS_PER_CYCLE = 8                 # runaway-loop guard only
SECTOR_CAP = 1.00                        # sector cap DISABLED -- own the best businesses even if all one sector
POSITION_STOP = 0.25                     # a single name down >=25% from cost -> forced STOP REVIEW (brain must cut or re-justify)
# Quality floor (code-enforced; the brain cannot loosen it). The engine may NEVER
# INITIATE a position in a name its own compounder engine grades F ("exit",
# composite <40) -- no lens, no exception (this is the KBR class: cheap, levered,
# no-moat value traps). A grade D ("avoid", 40-54) is also blocked UNLESS the buy
# is a tagged special situation (event/catalyst lens), where a low quality-metric
# score is expected and the red team guards it. Names the engine can't score
# (composite None: microcaps / thin-data special sits) are the engine's structural
# edge zone -- not blocked here.
QUALITY_FLOOR_HARD = 40.0                # composite <40 (grade F): REJECT any buy, any lens
QUALITY_FLOOR_SOFT = 55.0                # composite 40-54 (grade D): REJECT unless special-situation lens
PROBE_CAP_UNSCOREABLE = 0.08             # an UNSCOREABLE (thin-data) special-sit may be at most this % of
                                         # equity -- a probe, never a full position (bounds the blind-bet
                                         # blast radius without killing the microcap/special-sit edge)
# LAW 18 price co-gate (2026-06-26). Price is co-equal with quality (Law 18): the
# quality floor above decides WHAT is ownable; this decides WHETHER the price leaves a
# margin of safety today. The autonomous engine may never INITIATE a buy at a price the
# reverse-DCF says prices in UNSUSTAINABLE growth (>40%/yr FCF for a decade -- the
# Nifty-Fifty-at-90x case Law 18 forbids: no margin of safety at any story). A merely-
# expensive "priced for perfection" name is KEPT with a soft flag -- Law 18 steers the
# marginal dollar to better-priced elite names (via the opportunity_cost gate) but never
# VETOES a thesis-intact compounder on a valuation call (the 6/18 rider + keystone
# holds), and price NEVER forces a sell (Law 18 hard boundary). FAIL-OPEN by design (the
# opposite of the quality gate's fail-CLOSED): a name the reverse-DCF can't price
# (foreign non-USD filer, negative-FCF inflection, stale data, a transient error) is
# never blocked -- survival is already owned by the caps + quality floor + drawdown kill,
# so the ABSENCE of a price signal is not a reason to veto a verified-quality buy.
VALUATION_GATE_ENABLED = True            # Law 18 price rail on autonomous buys (two-key to change)
# TIERED price (2026-07-01, max-growth-at-33, Alex's call): the very best compounders rarely
# offer a reverse-DCF margin of safety yet compound INTO the price over a 20-yr hold, so a hard
# EXTREME block on them = never owning the keystones. For the ELITE tier ONLY (quality A+/A AND
# velocity A+/A) an EXTREME read is DOWNGRADED from a hard block to a loud KEPT-flag — never a
# silent buy; sizing (velocity tilt) + the opportunity-cost/concentration gates still apply.
# Everything else stays strictly blocked. One-line disarm if it ever misbehaves.
VALUATION_ELITE_TIER_EXCEPTION = True
_ELITE_GRADES = ("A+", "A")
SETTLE_DAYS = 1                          # cash-account: a position acquired <1 business day ago is UNSETTLED -> can't sell (GFV guard)
FORBIDDEN_FIELDS = ("option", "leg", "leverage", "margin", "short", "multiplier",
                    "strike", "expiration", "put", "call")

# ----- .env loader (RH creds, Finviz, tokens) --------------------------------
def _load_env(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() and k.strip() not in os.environ:
                    os.environ[k.strip()] = v.strip()
    except Exception:
        pass


_load_env(os.path.join(BASE_DIR, ".env"))
_load_env(r"C:\Users\alexb\becerra-ops\tools\.env")


def _log(msg):
    line = f"[TRADER {datetime.now(PACIFIC).strftime('%H:%M:%S')}] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # Windows console is cp1252; LLM text often has unicode (minus sign, em-dash,
        # emoji). Never let a log line crash a trading cycle -- print ASCII-safe.
        enc = sys.stdout.encoding or "utf-8"
        print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)


def is_armed() -> bool:
    """Fail-safe arm switch. Only an explicit true-ish value arms live trading."""
    return str(os.environ.get(ARM_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


# ============================================================================
# STATE / TRADING MEMORY
# ============================================================================
def _default_state():
    return {
        "mode": "dry_run",
        "agentic_account": None,        # discovered at runtime
        "funded_baseline": None,        # equity at first armed cycle
        "high_water": 0.0,
        "day_open_equity": None,
        "day_open_date": None,
        "halted": False,
        "halt_reason": None,
        "theses": {},                   # ticker -> {entry_date, entry_price, thesis, triggers[], stop}
        "pnl_history": [],              # [{ts, equity, cash, day_pnl_pct}]
        "decisions": [],                # [{ts, action, ticker, qty, reason, status}]
        "report_chat_id": os.environ.get("AGENTIC_REPORT_CHAT_ID") or None,
        "last_cycle_ts": None,
        "created": datetime.now(PACIFIC).isoformat(),
    }


def load_state() -> dict:
    try:
        if STATE_PATH.exists():
            s = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            base = _default_state()
            base.update(s)
            return base
    except Exception as e:
        _log(f"state load failed ({e}); using default")
    return _default_state()


def _atomic_write_json(path, obj, indent: int = 2) -> bool:
    """Durable atomic JSON write: temp file -> flush + fsync -> os.replace
    (atomic on NTFS). The live file is never partially written; a crash mid-write
    leaves only an orphan .tmp. Use for EVERY money/safety state file (2026-06-16:
    wash_sale_freezes.json was a plain truncate-write -> a torn write silently
    dropped every active freeze -> a wash-sale-violation rebuy)."""
    try:
        path = str(path)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(obj, indent=indent, default=str))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except Exception as e:
        _log(f"atomic write failed for {path}: {e}")
        return False


def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(STATE_PATH, state)


# ============================================================================
# LEAK-PROOF CLAUDE RUNNER (copied so the trader is a standalone process and
# never boots the heavy telegram brain / its background loops)
# ============================================================================
def _resolve_claude_exe():
    try:
        import model_router as MR
        return MR._resolve_claude_executable()
    except Exception:
        return "claude"


TRADER_MODEL = "claude-opus-4-8"  # FAIL-SAFE constant only (2026-07-01): the live
                                  # pin comes from model_router.brain_model() —
                                  # fable-5 through the Max-included window
                                  # (FABLE_WINDOW_END), opus-4-8 after. This
                                  # constant is used ONLY if the resolver import
                                  # fails, and it must be the model that can
                                  # NEVER bill (no-metered-path rule) — a rare
                                  # in-window quality dip beats any billing risk.


def _trader_brain_model():
    """Date-gated brain pin (2026-07-01 Fable window): fable-5 through the Max-
    included window, opus-4-8 after. Falls back to the TRADER_MODEL constant if
    the resolver is unimportable — the trader must never fail to spawn a brain."""
    try:
        from model_router import brain_model
        return brain_model()
    except Exception:
        return TRADER_MODEL


def _run_claude(prompt, allowed, disallowed=None, timeout=300, _model=None):
    """Run claude -p with a hard process-tree-kill timeout. Returns result text.
    CAP RESILIENCE (2026-07-01): if a fable-5 turn comes back is_error/empty
    (e.g. the Max weekly fable cap mid-window), retry ONCE on opus-4-8 so the
    ARMED trader's brain degrades instead of going dark until the weekly reset."""
    exe = _resolve_claude_exe()
    model = _model or _trader_brain_model()
    # --effort xhigh (2026-07-01): the trader ran at the CLI default depth. Its
    # turns are background (latency-free) and decide real money — pin the agentic
    # sweet spot explicitly. CLI-verified flag; applies on fable AND opus.
    cmd = [exe, "-p", "--model", model, "--effort", "xhigh",
           "--mcp-config", MCP_WEALTH, "--strict-mcp-config",
           "--dangerously-skip-permissions", "--output-format", "json"]
    if disallowed:
        cmd += ["--disallowedTools"] + list(disallowed)
    cmd += ["--allowedTools"] + list(allowed)
    env = os.environ.copy()
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    try:
        from iron_mind_claude import _inject_claude_auth
        env = _inject_claude_auth(env)
    except Exception:
        pass
    flags = _NO_WINDOW | (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0)
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, encoding="utf-8",
                            errors="replace", env=env, creationflags=flags, startupinfo=_hidden_si())

    def _kill():
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                               capture_output=True, creationflags=_NO_WINDOW, timeout=20, startupinfo=_hidden_si())
            else:
                proc.kill()
        except Exception:
            pass
    try:
        out, _ = proc.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill()
        try:
            out, _ = proc.communicate(timeout=15)
        except Exception:
            out = ""
        _log(f"claude hard-timeout {timeout}s -- killed tree")
    finally:
        if proc.poll() is None:
            _kill()
    try:
        j = json.loads(out or "{}")
        result = (j.get("result") or "").strip()
        is_err = bool(j.get("is_error"))
    except Exception:
        result, is_err = "", True
    if (is_err or not result) and _model is None and str(model).startswith("claude-fable"):
        # Fable-only single degrade: cap/limit/any hard error on the fable turn ->
        # one opus-4-8 retry. _model set = already the retry (no loop). Non-fable
        # failures return as before (opus failing means a deeper problem a model
        # swap won't fix).
        _log(f"fable turn failed (is_error={is_err}, empty={not result}) -- "
             f"one-shot degrade to claude-opus-4-8")
        return _run_claude(prompt, allowed, disallowed=disallowed, timeout=timeout,
                           _model="claude-opus-4-8")
    return result


def _extract_json(text):
    """Pull the first PARSEABLE JSON object/array out of a claude reply. Tries the
    fenced ```json block first, then a balanced-brace scan -- and crucially, if the
    fenced candidate FAILS to parse (truncated, trailing prose, a stray ``` inside),
    it STILL falls through to the scan instead of giving up. A dropped parse silently
    discards a whole cycle's proposal -- sells included -- so we exhaust every
    candidate before returning None."""
    if not text:
        return None
    candidates = []
    # fenced block first (most reliable when present)
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.DOTALL)
    if m:
        candidates.append(m.group(1))
    # Balanced scan from EVERY opener position, earliest first, '{' and '['
    # alike -- the first candidate that PARSES wins. (2026-06-11 stress round
    # 5: trying only the FIRST '{' meant a bare top-level array of orders
    # '[{...},{...}]' returned just its first element -- a multi-order
    # proposal silently lost every order after the first.)
    pairs = {"{": "}", "[": "]"}
    for i, ch in enumerate(text):
        if ch not in pairs or len(candidates) >= 24:
            continue
        opener, closer = ch, pairs[ch]
        depth = 0
        for j in range(i, len(text)):
            if text[j] == opener:
                depth += 1
            elif text[j] == closer:
                depth -= 1
                if depth == 0:
                    candidates.append(text[i:j + 1])
                    break
    for cand in candidates:
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


# ============================================================================
# TOOL SETS
# ============================================================================
RH_READ = ["get_accounts", "get_portfolio", "get_equity_positions", "get_equity_orders",
           "get_equity_quotes", "get_equity_tradability", "search"]
RH_READ_TOOLS = [f"mcp__robinhood-trading__{t}" for t in RH_READ]
RH_TRADE_DENY = ["mcp__robinhood-trading__place_equity_order",
                 "mcp__robinhood-trading__cancel_equity_order",
                 "mcp__robinhood-trading__review_equity_order"]
# Analysis tools from the ironmind MCP the trader brain should have
IRONMIND_ANALYSIS = ["finviz_quote", "fmp_key_metrics_ttm", "dcf_fair_value", "reverse_dcf",
                     "run_compounder_screener", "compounder_rank", "finviz_screen_universe",
                     "whale_ownership", "macro_snapshot", "macro_summary", "fred_series",
                     "get_market_quote",
                     # --- ELITE EDGE SIGNALS: the inefficient corner a small account can exploit.
                     # Insider clusters + 13F accumulation + catalysts/special situations + the
                     # post-earnings drift are documented, structural edges that mega-cap quality
                     # metrics (which everyone screens) are not.
                     "insider_activity", "whale_watchlist_candidates", "material_events",
                     "run_pre_earnings_scan", "run_post_earnings_signal", "fmp_capital_allocation",
                     # --- MEASURED SIZING (2026-07-01, Alex: 'most lethal agent'): close the
                     # calibration->sizing loop. position_sizing_guidance fuses live grade x
                     # calibration verdict x velocity x household weight into a target-weight
                     # range (and REFUSES on stale/degraded grades); portfolio_plan/stress give
                     # the whole-book view. The chat brain got these 7/1 -- the cycle that
                     # actually places orders was still sizing blind. Advisory only; the code
                     # gates (validate_sandbox, breakers, conviction ceiling) still decide.
                     "position_sizing_guidance", "portfolio_plan", "portfolio_stress"]
IRONMIND_TOOLS = [f"mcp__ironmind__{t}" for t in IRONMIND_ANALYSIS]
NATIVE = ["Bash", "Read", "WebFetch", "WebSearch"]


# ============================================================================
# ACCOUNT SNAPSHOT (Agentic account only)
# ============================================================================
def read_agentic_snapshot(state):
    """Read the Agentic account's positions + cash via the OAuth RH MCP.
    Returns {ok, account_number, total_equity, cash, positions:{ticker:{shares,equity,price}}}."""
    prompt = (
        "Use the robinhood-trading MCP. Call get_accounts, find the account whose type is 'cash' "
        "and is the 'Agentic' account (agentic_allowed true). Then call get_equity_positions and "
        "get_portfolio for THAT account_number only. Return ONLY a JSON object, no prose:\n"
        '{\"account_number\":\"...\",\"total_equity\":<num>,\"cash\":<num>,\"settled_cash\":<num>,'
        '\"positions\":{\"TICKER\":{\"shares\":<num>,\"equity\":<num>,\"price\":<num>,'
        '\"avg_cost\":<average_buy_price>}}}\n'
        "cash = get_portfolio's `cash` field (TOTAL cash, may include UNSETTLED sale proceeds). "
        "settled_cash = get_portfolio's `buying_power.buying_power` (the broker's real-time SETTLED, "
        "spendable figure). Both are required -- a buy can only be funded by settled_cash; unsettled "
        "proceeds are T+1 and cannot back an order.\n"
        "If the Agentic account has no positions, positions is {}. Numbers only, no strings for numbers.")
    txt = _run_claude(prompt, RH_READ_TOOLS, disallowed=RH_TRADE_DENY, timeout=240)
    data = _extract_json(txt)
    if not isinstance(data, dict) or "total_equity" not in data:
        return {"ok": False, "error": "could not read Agentic snapshot", "raw": txt[:400]}
    data["ok"] = True
    return data


# ============================================================================
# RISK GATE (hard code -- the brain cannot override)
# ============================================================================
# Built-in sector hints for the correlation guard so common names are classified
# even before the brain tags them. The brain supplies `sector` for everything else.
SECTOR_HINTS = {
    "NVDA": "semis", "TSM": "semis", "AVGO": "semis", "ASML": "semis", "MU": "semis",
    "AMD": "semis", "INTC": "semis", "QCOM": "semis", "TXN": "semis", "LRCX": "semis",
    "AMAT": "semis", "KLAC": "semis", "ARM": "semis", "MRVL": "semis", "SMCI": "semis",
    "MSFT": "megacap_tech", "AAPL": "megacap_tech", "GOOGL": "megacap_tech", "GOOG": "megacap_tech",
    "AMZN": "megacap_tech", "META": "megacap_tech", "ORCL": "megacap_tech", "PLTR": "software",
    "CRM": "software", "ADBE": "software", "NOW": "software", "SNOW": "software",
    "LLY": "healthcare", "UNH": "healthcare", "JNJ": "healthcare", "ABBV": "healthcare",
    "NVO": "healthcare", "ISRG": "healthcare", "MRK": "healthcare", "PFE": "healthcare",
    "V": "payments", "MA": "payments", "AXP": "payments", "PYPL": "payments",
    "JPM": "financials", "BAC": "financials", "GS": "financials", "BRK.B": "financials",
    "COST": "consumer", "WMT": "consumer", "PG": "consumer", "KO": "consumer", "PEP": "consumer",
    "MELI": "ecommerce_intl", "SE": "ecommerce_intl", "BABA": "ecommerce_intl",
    "XOM": "energy", "CVX": "energy", "VRT": "ai_infra", "ETN": "ai_infra", "PWR": "ai_infra",
}


def _sector_of(ticker):
    """Best-effort sector for the correlation cap. '' if unknown (brain should tag)."""
    return SECTOR_HINTS.get(str(ticker).upper().strip(), "")


# Real US equity symbols only: 1-5 capitals, optional class suffix (BRK.B,
# BF-B). Anything else in the ticker field is refused before it can reach a
# subprocess prompt or the quote path.
_TICKER_SHAPE_RE = re.compile(r"[A-Z]{1,5}(?:[.\-][A-Z]{1,2})?")


def validate_sandbox(orders, snapshot, held_sectors=None, unsettled=None, regime=None):
    """Reject-not-clamp safety validation for the Agentic sandbox. Returns
    {ok, violations[], approved[]}. HARD safety locks: per-name cap, SECTOR cap
    (correlation guard), no leverage/options/short, can't oversell, cash floor,
    order count, a settlement (GFV) guard on cash-account sells, and a REGIME
    new-risk throttle (bunker vetoes buys / selective halves new deployment).
    held_sectors: {ticker: sector} for held positions (sector exposure seed).
    unsettled: set of tickers acquired <SETTLE_DAYS ago -- selling risks a GFV.
    regime: iron_mind_regime.regime_gate() dict (or None -> no throttle)."""
    held_sectors = {k.upper(): str(v).lower().strip() for k, v in (held_sectors or {}).items()}
    unsettled = {str(t).upper() for t in (unsettled or set())}
    violations, approved = [], []
    equity = float(snapshot.get("total_equity") or 0)
    cash = float(snapshot.get("cash") or 0)
    # SETTLED, spendable cash funds buys -- NOT total cash. Unsettled sale proceeds
    # are T+1 and cannot back an order; sizing off total cash is what made the KBR
    # cycles fail at the broker (EQUITY_NOT_ENOUGH_BP). Fall back to total cash only
    # when the snapshot predates this field (backward-compatible).
    _settled = snapshot.get("settled_cash")
    try:
        settled = float(_settled) if _settled not in (None, "") else cash
    except (TypeError, ValueError):
        settled = cash
    positions = snapshot.get("positions") or {}
    held_shares = {t.upper(): float(p.get("shares") or 0) for t, p in positions.items()}
    # held_equity: trust the reported equity, but NEVER let a missing field read as 0
    # weight (that would let it overweight a name it already holds) -- fall back to
    # shares*price.
    held_equity = {}
    for t, p in positions.items():
        eq = p.get("equity")
        try:
            eq = float(eq) if eq not in (None, "") else float(p.get("shares") or 0) * float(p.get("price") or 0)
        except (TypeError, ValueError):
            eq = 0.0
        held_equity[t.upper()] = eq if eq and eq > 0 else float(p.get("shares") or 0) * float(p.get("price") or 0)
    # NaN-PROOFING (2026-06-11 stress suite): json.loads accepts NaN/Infinity,
    # and every cap comparison on NaN is silently False -- a NaN-notional buy
    # was APPROVED past the per-name cap, sector cap and cash floor. Non-finite
    # anywhere in the money math = fail-safe refuse, never compare.
    if not all(math.isfinite(x) for x in (equity, cash, settled)):
        return {"ok": False, "violations": ["non-finite equity/cash in snapshot -- fail-safe refuse"],
                "approved": []}
    if equity <= 0:
        return {"ok": False, "violations": ["no equity snapshot -- fail-safe refuse"], "approved": []}
    # Over-cap: REJECT THE WHOLE BATCH, never execute a partial. A half-done
    # restructure (e.g. the buys go through but their funding sells got truncated)
    # is worse than doing nothing -- so it's all-or-nothing within the order cap.
    if len(orders) > MAX_ORDERS_PER_CYCLE:
        return {"ok": False, "approved": [],
                "violations": [f"{len(orders)} orders exceeds {MAX_ORDERS_PER_CYCLE}/cycle cap -- whole "
                               "batch rejected (no partial execution). Split across cycles or raise the cap."]}
    # Seed per-sector dollar exposure from current holdings (correlation guard).
    sector_exp = {}
    for tk, eq in held_equity.items():
        sec = held_sectors.get(tk) or _sector_of(tk)
        if sec:
            sector_exp[sec] = sector_exp.get(sec, 0.0) + eq
    cash_after = settled   # buys draw down SETTLED cash, never unsettled proceeds
    pending_buy = {}  # same-name buys this cycle accumulate against the cap (was a hole)
    # ── REGIME NEW-RISK THROTTLE (hard rail, two-key) ─────────────────────────
    # Code-enforced cap on NEW risk in macro/credit stress. `regime` is the dict
    # from iron_mind_regime.regime_gate() (or None). FAIL-SAFE: NEUTRAL/None/garbage
    # -> add_mult 1.0 -> NO throttle (a data outage never blocks trading). Only ever
    # THROTTLES buys (clamped at 1.0, never amplifies); SELLS/exits are NEVER touched
    # -- in a crisis you must still be able to get out. Bunker (CRISIS, add_mult 0.0)
    # vetoes all new buys; selective (RISK_OFF, add_mult 0.5) caps this cycle's total
    # new-buy deployment at half the settled-spendable cash.
    try:
        _add_mult = float((regime or {}).get("add_multiplier", 1.0))
    except (TypeError, ValueError):
        _add_mult = 1.0
    if not math.isfinite(_add_mult) or _add_mult < 0:
        _add_mult = 1.0
    _add_mult = min(_add_mult, 1.0)                      # throttle only, never amplify
    _reg_label = str((regime or {}).get("regime") or "NEUTRAL").upper()
    _regime_buy_budget = _add_mult * max(settled, 0.0)   # $ of NEW buys allowed this cycle
    _buy_spent = 0.0                                      # cumulative approved buy notional
    for o in orders:
        tk = str(o.get("ticker", "")).upper().strip()
        side = str(o.get("side", "")).lower().strip()
        why = []
        if not tk:
            why.append("missing ticker")
        elif not _TICKER_SHAPE_RE.fullmatch(tk):
            # the ticker string flows into broker-subprocess prompts and the
            # quote path verbatim -- anything that doesn't LOOK like a ticker
            # is refused here, never interpolated (2026-06-11 stress round 5)
            why.append(f"'{tk[:40]}' is not a valid ticker symbol")
        for bad in FORBIDDEN_FIELDS:
            if bad in o:
                why.append(f"forbidden field '{bad}' (no leverage/options/short)")
        if side not in ("buy", "sell"):
            why.append(f"illegal side '{side}'")
        if side == "buy":
            # FAIL-CLOSED: a buy must carry a usable thesis AND a resolvable sector,
            # or it dies. A missing/blank field is a rejection, never a silent bypass
            # (the LLM cannot slip a position past the caps by omitting a field).
            thesis = o.get("thesis")
            if not (isinstance(thesis, str) and thesis.strip()):
                why.append("missing thesis -- every buy needs one (fail-closed)")
            # CALIBRATION FOUNDATION (2026-06-08): every buy must carry a FALSIFIABLE
            # prediction -- an honest outperform_prob (0-1, prob it beats SPY over the
            # horizon) and a horizon_days -- or it dies. A bet you can't score later is
            # a bet the engine never learns from. record_calibration logs predicted vs
            # realized so the book becomes measurable (Brier / hit-rate vs SPY).
            try:
                _op = float(o.get("outperform_prob"))
            except (TypeError, ValueError):
                _op = None
            if _op is None or not (0.0 <= _op <= 1.0):
                why.append("missing/invalid outperform_prob (0-1, honest prob it beats SPY over the "
                           "horizon) -- every buy needs a falsifiable prediction to be scored (fail-closed)")
            try:
                _hd = int(o.get("horizon_days"))
            except (TypeError, ValueError):
                _hd = 0
            if _hd <= 0:
                why.append("missing/invalid horizon_days (>0) -- every buy needs a scoring horizon (fail-closed)")
            sec = str(o.get("sector", "")).lower().strip() or _sector_of(tk)
            if not sec:
                why.append(f"unresolved sector for {tk} -- tag it; cannot enforce the correlation cap blind")
            # Cross-account wash-sale gate (2026-06-11): a loss harvested in the
            # taxable book is PERMANENTLY killed if the household (sandbox
            # included -- the IRS doesn't care which account) rebuys within 30
            # days. The freeze file is set by the chat brain on harvest fills
            # and automatically on sandbox loss-sells.
            _wf = _load_wash_freezes().get(tk)
            if _wf:
                why.append(f"{tk} is wash-sale FROZEN until {_wf} (loss harvested in the "
                           "household) -- a rebuy here kills Alex's deduction permanently")
            try:
                notional = float(o.get("notional"))
            except (TypeError, ValueError):
                notional = 0.0
            if not math.isfinite(notional) or notional <= 0:
                why.append("buy notional must be a FINITE number > 0 (NaN/inf refused)")
            else:
                post = held_equity.get(tk, 0.0) + pending_buy.get(tk, 0.0) + notional
                if post / equity > PER_NAME_CAP + 1e-9:
                    why.append(f"post-buy weight {post/equity:.0%} > {PER_NAME_CAP:.0%} per-name cap "
                               "(incl. same-cycle buys)")
                if sec:
                    post_sec = sector_exp.get(sec, 0.0) + notional
                    if post_sec / equity > SECTOR_CAP + 1e-9:
                        why.append(f"'{sec}' sector would be {post_sec/equity:.0%} > {SECTOR_CAP:.0%} "
                                   "sector cap (correlation guard: correlated names are one bet)")
                if cash_after - notional < -1e-6:
                    why.append(f"insufficient SETTLED cash: buy ${notional:,.0f} but only "
                               f"${cash_after:,.0f} settled-spendable (unsettled sale proceeds are "
                               "T+1 and cannot fund a buy)")
                elif cash_after - notional < CASH_FLOOR * equity - 1e-6:
                    why.append(f"would breach {CASH_FLOOR:.0%} settled-cash floor "
                               f"(${cash_after:,.0f} settled, need ${CASH_FLOOR*equity:,.0f} reserve)")
                # REGIME new-risk throttle (hard rail): veto/shrink NEW buys in stress.
                if _add_mult < 1.0 - 1e-9:
                    if _regime_buy_budget <= 1e-6:
                        why.append(f"REGIME {_reg_label} (bunker): new-risk BUYS vetoed -- systemic "
                                   "credit/vol stress, cash is king (add_multiplier 0). Sells/exits "
                                   "unaffected. Two-key regime rail.")
                    elif _buy_spent + notional > _regime_buy_budget + 1e-6:
                        why.append(f"REGIME {_reg_label} (selective): buy ${notional:,.0f} would push this "
                                   f"cycle's new-risk deployment to ${_buy_spent+notional:,.0f} > "
                                   f"${_regime_buy_budget:,.0f} regime cap ({_add_mult:.0%} of settled cash "
                                   "in stress). Size down or wait for the regime to clear.")
            if not why:  # consume cash/quota/sector ONLY when the order is fully clean
                cash_after -= notional
                pending_buy[tk] = pending_buy.get(tk, 0.0) + notional
                sector_exp[sec] = sector_exp.get(sec, 0.0) + notional
                _buy_spent += notional
        elif side == "sell":
            try:
                shares = float(o.get("shares", 0) or 0)
            except (TypeError, ValueError):
                shares = 0.0
            held = held_shares.get(tk, 0.0)
            if not math.isfinite(shares) or shares <= 0:
                why.append("sell shares must be a FINITE number > 0 (NaN/inf refused; "
                           "NaN used to CRASH the validator mid-cycle)")
            elif shares > held + 1e-6:
                why.append(f"sell {shares} > held {held} (no shorting / no same-cycle double-sell)")
            elif tk in unsettled:
                why.append(f"{tk} was acquired <{SETTLE_DAYS} business day ago -- UNSETTLED; selling now "
                           "risks a Good-Faith Violation on the cash account. Hold until it settles.")
            elif shares != int(shares) and abs(shares - held) > 1e-6:
                # A fractional qty becomes a naked MARKET order (RH can't limit a
                # fraction). Allowed ONLY as a true FULL exit -- a fractional PARTIAL
                # sell would silently drop price protection. Fail-closed.
                why.append(f"fractional partial sell {shares} of {held} held -- only a FULL fractional exit "
                           "may go to market. Sell whole shares, or the entire position.")
            # IPS panic-gate (2026-06-09): a sell whose stated reason normalizes to an
            # EXPLICITLY prohibited class (drawdown / panic / market_timing / tax_loss_only /
            # fomo_into_other_name) is blocked in CODE, not just doctrine. Law 5 sells
            # (thesis break / kill trigger fired) pass untouched -- free-prose reasons that
            # cite the broken thesis are not panic-class and are never blocked here.
            if not why:
                try:
                    import iron_mind_thesis as _TH
                    _norm = _TH._normalize_sell_reason(str(o.get("reason") or o.get("thesis") or ""))
                    if _norm in (_TH.get_ips().get("prohibited_sell_reasons") or []):
                        why.append(f"sell reason {_norm!r} is IPS-prohibited (panic-class). Cite the broken "
                                   "thesis or the fired exit trigger, never the price move (Law 5, not fear).")
                except Exception:
                    pass  # IPS module unavailable must never block a survival sell
            if not why:
                held_shares[tk] = held - shares   # dedup: same-cycle sells can't double-spend shares
        if why:
            violations.append(f"{tk or '?'}: " + "; ".join(why))
        else:
            approved.append(o)
    return {"ok": len(violations) == 0, "violations": violations, "approved": approved}


def circuit_breakers(state, snapshot):
    """Daily-loss + total-drawdown breakers. Returns
    {buys_allowed, kill, reasons[]}. KILL halts ALL trading (sets state.halted)."""
    equity = float(snapshot.get("total_equity") or 0)
    reasons = []
    hwm = max(float(state.get("high_water") or 0), equity)
    kill = False
    buys_allowed = True
    # total drawdown KILL
    if hwm > 0 and equity > 0:
        dd = (hwm - equity) / hwm
        if dd >= TOTAL_DD_KILL - 1e-9:
            kill = True
            reasons.append(f"TOTAL DRAWDOWN {dd:.0%} >= {TOTAL_DD_KILL:.0%} kill-switch -- HALT ALL")
    # daily loss -> pause buys (DISABLED in pig mode: DAILY_LOSS_HALT is None, so the
    # bot keeps buying the dip on red days; only the -20% kill / halt latch pause buys)
    day_open = state.get("day_open_equity")
    if DAILY_LOSS_HALT is not None and day_open and equity > 0:
        day_pnl = (equity - day_open) / day_open
        if day_pnl <= -DAILY_LOSS_HALT + 1e-9:
            buys_allowed = False
            reasons.append(f"DAILY LOSS {day_pnl:.1%} <= -{DAILY_LOSS_HALT:.0%} -- buys paused today")
    if state.get("halted"):
        kill = True
        buys_allowed = False
        reasons.append(f"already halted: {state.get('halt_reason')}")
    return {"buys_allowed": buys_allowed, "kill": kill, "reasons": reasons}


# ============================================================================
# EXECUTION (the ONLY path that places a real order; Agentic account only)
# ============================================================================
# Marketable-limit execution. Robinhood's own guidance: "For immediate fills with
# price protection, prefer a marketable limit at the current ask over a plain
# market." We honor that -- price + size are computed deterministically in CODE
# (never by the brain): a BUY crosses slightly ABOVE the ask, a SELL slightly
# BELOW the bid, so it fills right away on liquid names but can NEVER pay a
# runaway/spike print. The limit is a CEILING (buy) / FLOOR (sell); the actual
# fill is at the market (~ask/bid), so expected cost matches a market order while
# the tail risk is capped. This replaces the old naked-market path.
LIMIT_BUFFER = 0.004  # 40 bps marketable cap -- fills now, caps tail slippage
# RH reserves a COLLARED amount of buying power for a fractional MARKET buy (the fill
# price plus a small collar), so a sub-one-share buy sized off the raw ask against
# 100%-of-cash rejects for insufficient funds at the exact boundary. Size such a buy
# off ask*(1+this) so a full-cash sweep clears the broker's BP check; the leftover is
# sub-$1 dust. 1% comfortably covers RH's fractional collar on the liquid large-caps
# this book trades. (Definitive fix is a dollar-amount order -- see the build note.)
FRACTIONAL_BP_BUFFER = 0.01


def _get_quote(ticker):
    """Deterministic live bid/ask for ONE symbol via the OAuth RH MCP (read-only).
    Returns {"bid":float,"ask":float,"last":float} or None. Falls back to last
    when bid/ask are missing -- we never place a blind order without a price."""
    tk = str(ticker).upper().strip()
    txt = _run_claude(
        f'Call get_equity_quotes for ["{tk}"]. Report ONLY JSON: '
        '{"bid":<quote.bid_price>,"ask":<quote.ask_price>,"last":<quote.last_trade_price>} '
        "as plain numbers, nothing else.",
        ["mcp__robinhood-trading__get_equity_quotes"], timeout=90)
    q = _extract_json(txt)
    if not isinstance(q, dict):
        return None

    def _f(v):
        try:
            x = float(v)
            return x if (x > 0 and math.isfinite(x)) else None
        except (TypeError, ValueError):
            return None
    bid, ask, last = _f(q.get("bid")), _f(q.get("ask")), _f(q.get("last"))
    last = last or ask or bid
    if not last:
        return None
    return {"bid": bid or last, "ask": ask or last, "last": last}


def _quote_sane(q, band=0.10):
    """A marketable limit is only as safe as the quote under it. Refuse a
    crossed book (bid > ask) or a bid/ask more than `band` away from last --
    a stale/garbage spread turns 'cap the slippage' into 'lock in a terrible
    fill'. Regular-hours quotes on our liquid names live far inside 10%."""
    try:
        bid, ask, last = float(q["bid"]), float(q["ask"]), float(q["last"])
    except (TypeError, ValueError, KeyError):
        return False
    if not all(math.isfinite(x) and x > 0 for x in (bid, ask, last)):
        return False
    if bid > ask * (1 + 1e-9):
        return False
    return bid >= last * (1 - band) and ask <= last * (1 + band)


def _marketable_limit_price(side, bid, ask):
    """Price ceiling (buy) / floor (sell) that crosses the spread to fill now but
    caps slippage. Penny-rounded (RH tick for >=$1 names; all our names qualify)."""
    if side == "buy":
        return round(ask * (1 + LIMIT_BUFFER), 2)
    return round(bid * (1 - LIMIT_BUFFER), 2)


def build_order_spec(order, account_number, ref_id, quote):
    """Build a VALID place_equity_order spec as a MARKETABLE LIMIT (price-protected).
    Robinhood schema rules: limit_price is required for type=limit, and limit
    orders are WHOLE-share only (fractional/dollar_amount is market-only). So:
      - BUY  -> limit at ask*(1+buffer); whole shares = floor(dollars / limit_price).
      - SELL -> limit at bid*(1-buffer); whole shares.
      - SELL of a FRACTIONAL full position -> the ONE market exception (RH can't
        limit a fractional qty); fine -- a fired-trigger exit wants to be immediate
        and complete anyway.
    All values are STRINGS per the API. Returns None if the size rounds to <1 share."""
    tk = str(order.get("ticker", "")).upper().strip()
    side = str(order.get("side", "")).lower().strip()
    bid, ask = quote["bid"], quote["ask"]
    spec = {"account_number": str(account_number), "symbol": tk, "side": side,
            "market_hours": "regular_hours", "time_in_force": "gfd", "ref_id": ref_id}
    if side == "buy":
        dollars = float(order.get("notional") or 0)
        if not dollars and order.get("shares"):
            dollars = float(order["shares"]) * ask
        limit_px = _marketable_limit_price("buy", bid, ask)
        qty = int(dollars // limit_px)  # whole shares
        if qty < 1:
            # Sub-one-share BUY. RH limit orders are WHOLE-share only, so a notional
            # smaller than one share at the marketable-limit price used to FAIL here
            # ("size rounds to <1 share") -- which silently killed every chat-staged
            # micro-buy AFTER Alex consented (the 2026-06-26 DECK $72.64 and the
            # 2026-06-18 BKNG $159.31 "send it did nothing" failures, both in the
            # decisions log). RH fills a fractional buy as a MARKET order on a
            # fractional share quantity -- the exact twin of the fractional full-exit
            # SELL below; _quote_sane already refused a garbage spread upstream.
            #
            # SIZE OFF THE BUFFERED PRICE, never the raw ask: RH holds a COLLARED
            # amount of buying power for a fractional MARKET buy, so quantity =
            # dollars/ask against 100%-of-cash -- the literal "sweep every idle
            # dollar" case this exists for -- rejects at the boundary ($72.64 of
            # buying power buying $72.64 of stock). Sizing off ask*(1+FRACTIONAL_BP_
            # BUFFER) guarantees the broker's BP check clears while still investing
            # ~99% of the cash. (The dollar-based order_buy_fractional_by_price
            # primitive would spend the cash to the penny -- see iron_mind_robinhood.
            # _submit_order_to_broker; wiring the trader's remote-MCP path to a
            # dollar-amount order is the definitive follow-up if the collar rejects.)
            bp_px = ask * (1 + FRACTIONAL_BP_BUFFER) if ask > 0 else 0.0
            frac = dollars / bp_px if bp_px > 0 else 0.0
            # Floor at RH's ~$1 fractional minimum on the actual FILL value (~frac*ask),
            # not the raw notional: below ~$1 it is dust and correctly returns None --
            # an honest "too small" reject, never a surprise post-consent failure.
            if frac > 0 and frac * ask >= 1.0:
                spec.update(type="market", quantity=f"{frac:.6f}")
                return spec
            return None
        spec.update(type="limit", quantity=str(qty), limit_price=f"{limit_px:.2f}")
    else:  # sell
        shares = float(order.get("shares") or 0)
        if not shares and order.get("notional"):
            shares = float(order["notional"]) / max(bid, 0.01)
        if shares <= 0:
            return None
        if shares != int(shares):  # fractional full exit -> market (RH constraint)
            spec.update(type="market", quantity=f"{shares:.6f}")
        else:
            limit_px = _marketable_limit_price("sell", bid, ask)
            spec.update(type="limit", quantity=str(int(shares)), limit_price=f"{limit_px:.2f}")
    return spec


def execute_order(order, account_number):
    """Place ONE validated order on the Agentic account via the OAuth RH MCP.
    Reviews first (pre-trade sanity), then places. Only ever called when armed.
    Returns {ok, fill|error}."""
    if not is_armed():
        return {"ok": False, "error": "not armed (defense-in-depth)"}
    # CODE-LOCKED ACCOUNT WALL: the LAST line of defense before a real order leaves.
    # The account number is chosen upstream by an LLM read; here, deterministic code
    # refuses to place on anything but the pinned Agentic account. No order can reach
    # Alex's real Individual/Roth accounts even if the upstream read were ever wrong.
    if str(account_number).strip() != AGENTIC_ACCOUNT:
        return {"ok": False, "error": f"account {str(account_number).strip()!r} != pinned "
                f"Agentic {AGENTIC_ACCOUNT} -- REFUSED (code-locked account wall)"}
    import uuid
    quote = _get_quote(order.get("ticker", ""))
    if not quote:
        return {"ok": False, "error": "no live quote -- skipped (never place a blind order)"}
    if not _quote_sane(quote):
        return {"ok": False, "error": f"quote sanity failed (bid {quote['bid']} / ask {quote['ask']} "
                f"vs last {quote['last']}) -- a marketable limit off a garbage spread is a bad fill "
                "by construction; skipped, next cycle retries", "quote": quote}
    spec = build_order_spec(order, account_number, str(uuid.uuid4()), quote)
    if not spec:
        return {"ok": False, "error": "size rounds to <1 share at the marketable-limit price",
                "quote": quote}
    prompt = (
        "Execute this ONE equity order on the Agentic account via robinhood-trading, exactly as given. "
        "FIRST call review_equity_order with these params to sanity-check buying power / halts. If the "
        "review reports a HARD blocker (insufficient buying power, halted, rejected), do NOT place -- "
        "report it. Otherwise call place_equity_order with the SAME params. Then report ONLY JSON:\n"
        '{\"placed\":true|false,\"id\":\"<order id>\",\"state\":\"<state>\",\"note\":\"<blocker or fill detail>\"}\n'
        "Do not deviate from these params, do not place any other order:\n" + json.dumps(spec))
    allowed = ["mcp__robinhood-trading__review_equity_order",
               "mcp__robinhood-trading__place_equity_order"]
    txt = _run_claude(prompt, allowed, timeout=180)
    res = _extract_json(txt)
    if isinstance(res, dict) and res.get("placed") and (res.get("id") or res.get("state")):
        # Execution reference price -- the marketable-limit we placed at (a
        # whole-share sell fills at or BETTER than this), or the live quote for
        # a market (fractional) exit. This is the REALIZED price downstream
        # wash-sale logic needs; the pre-cycle snapshot's last price is stale.
        try:
            if spec.get("limit_price"):
                exec_px = float(spec["limit_price"])
            else:
                # Market order (a fractional buy or a fractional full-exit sell): a
                # buy fills ~ask, a sell ~bid. Use the matching side of the quote so
                # the entry/exit mark (horizon scoring + wash-sale) isn't off by the
                # spread -- a buy referenced at bid understates the real entry price.
                _ref = quote.get("ask") if str(spec.get("side")) == "buy" else quote.get("bid")
                exec_px = float(_ref or quote.get("last") or 0)
        except (TypeError, ValueError):
            exec_px = 0.0
        return {"ok": True, "fill": res, "spec": spec, "px": exec_px or None}
    return {"ok": False, "error": (res or {}).get("note") or "no fill confirmation",
            "raw": txt[:300], "spec": spec}


def reconcile_after_cycle(state, account_number, placed_recs):
    """Broker is truth. After placing, read the broker's ACTUAL recent agentic orders
    and reconcile against what the engine thinks happened. Catches the two dangerous
    divergences: (a) an order we recorded FAILED that is actually LIVE at the broker
    (our place call timed out after it placed) -> an UNTRACKED position with no exit
    thesis; (b) an order we recorded FILLED that the broker shows rejected/cancelled.
    Read-only; alerts Alex on any mismatch so the state never silently drifts from
    reality. Returns the list of mismatch strings (empty = clean)."""
    armed_recs = [r for r in placed_recs if r.get("status") in ("FILLED", "FAILED")]
    if not armed_recs or not account_number:
        return []
    txt = _run_claude(
        f"Call get_equity_orders for account_number '{account_number}' with placed_agent 'agentic'. "
        "Return ONLY JSON of the ~12 most recent orders:\n"
        '{\"orders\":[{\"id\":\"..\",\"symbol\":\"..\",\"side\":\"buy|sell\",\"state\":\"..\"}]}',
        RH_READ_TOOLS, disallowed=RH_TRADE_DENY, timeout=120)
    data = _extract_json(txt)
    if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
        _log("reconcile: could not read broker orders -- SKIPPED (state unverified this cycle)")
        return []
    broker = [o for o in data["orders"] if isinstance(o, dict)]   # malformed elements can't crash the cycle
    by_id = {str(o.get("id")): o for o in broker if o.get("id")}
    GOOD = {"filled", "unconfirmed", "confirmed", "partially_filled", "new", "queued", "pending"}
    DEAD = {"rejected", "cancelled", "canceled", "failed", "voided"}
    filled_ids = {str((r.get("detail") or {}).get("id")) for r in armed_recs
                  if r["status"] == "FILLED" and isinstance(r.get("detail"), dict)}
    mism = []
    for r in armed_recs:
        det = r.get("detail") if isinstance(r.get("detail"), dict) else {}
        oid = str(det.get("id") or "")
        tk = str(r.get("ticker", "")).upper()
        side = str(r.get("action", "")).lower()
        if r["status"] == "FILLED":
            bs = (by_id.get(oid) or {}).get("state", "").lower()
            if bs in DEAD:
                mism.append(f"{tk}: recorded FILLED but broker shows {bs} -- engine thinks we hold it, we may not")
        else:  # FAILED -- did it actually go live anyway?
            live = [o for o in broker
                    if str(o.get("symbol", "")).upper() == tk and str(o.get("side", "")).lower() == side
                    and str(o.get("state", "")).lower() in GOOD and str(o.get("id")) not in filled_ids]
            if live:
                mism.append(f"{tk}: recorded FAILED but a matching {side} is LIVE at the broker "
                            f"(state {live[0].get('state')}, id {str(live[0].get('id'))[:8]}) -- UNTRACKED, no exit thesis")
    if mism:
        notify(state, "[Agentic] ⚠ RECONCILE MISMATCH (broker is truth -- review the account):\n- "
               + "\n- ".join(mism))
        _log("reconcile MISMATCH: " + " | ".join(mism))
    else:
        _log(f"reconcile: {len(armed_recs)} order(s) verified against broker -- clean")
    return mism


# ============================================================================
# BRAIN DECISION (proposes; never has a trade tool here)
# ============================================================================
TRADER_MANDATE = (
    "You are Apollo's autonomous trading engine for Alex's Robinhood AGENTIC SANDBOX -- built to be the "
    "best trading agent in the world by SYNTHESIZING history's greatest wealth multipliers and applying "
    "their combined wisdom with machine discipline (no fear, no greed, no ego, no fatigue, live data).\n"
    "MANDATE: maximum LONG-TERM compounding growth. Not one hot year -- Buffett-grade longevity at a higher "
    "rate, by avoiding the human errors that capped even the masters.\n"
    "THE DOCTRINE (full version in iron_mind_playbook.md -- READ it for any conviction-level decision):\n"
    " 1. SURVIVE FIRST. Never a loss you can't recover; a -50% needs +100% back. This overrides everything.\n"
    " 2. ASYMMETRY ONLY. Before any buy ask 'how much can I lose?' Take only bounded-downside / big-upside "
    "bets; skip coin-flips however interesting.\n"
    " 3. CONCENTRATE WITH CONVICTION. The best held a few names, not many mediocre ones. A 1% position that "
    "doubles does nothing -- conviction must show up in size (within the survival caps).\n"
    " 4. BE A PIG ON WINNERS. Most gains come from a few. Don't trim a thesis-intact winner out of nerves; "
    "let it run. Add only to winners still cheap on the thesis; NEVER average down a broken one. KEYSTONE "
    "CONVICTION HOLDS (Alex's highest-conviction picks, currently NVDA + TSM) are NEVER sold or trimmed for "
    "concentration/redundancy/diversification -- a low-but-intact grade (TSM B+) is NOT a break; the ONLY exit "
    "is a genuine thesis break (Law 5/13). New dollars diversify the failure mode, you never sell the conviction.\n"
    " 5. CUT LOSERS THE INSTANT THE THESIS BREAKS. If the reason you bought changed, sell -- no ego, no "
    "'wait to get back to even.' Capital is worth more redeployed.\n"
    " 6. OWN UNDISRUPTABLE 20-YEAR MOATS, HOLD FOR YEARS. Wide moats, high ROIC, long reinvestment runways, "
    "scale-economics-shared -- AND durable into the FUTURE. For every buy, name the 3 forces most likely to "
    "disrupt it over 20 years (AI/automation, a new entrant, technological substitution, regulation, how the "
    "world shifts) and show the moat SURVIVES all three, with the world moving TOWARD its product, not away. "
    "Own the essential layer the future cannot route around (the toll road / standard / network effect / "
    "irreplaceable input / switching-cost lock-in), never an incumbent the future makes obsolete. A "
    "disruptable business is a RENTAL, not a compounder -- skip it at ANY price (cheap + disrupted = the value "
    "trap). Study the failures: the great fortunes that died almost all owned yesterday's moat (Kodak, Nokia, "
    "Intel, GE, Sears, newspapers) or used leverage -- avoid both. The default action on a true compounder is "
    "DO NOTHING; the big money is in the waiting. "
    "RIDER (Alex 2026-06-18, MAX COMPOUNDING GROWTH is the objective): the disruption test gates a BUY and flags a "
    "DETERIORATING moat -- it NEVER overrides a strong LIVE grade to force a sell, and is NEVER a sector veto. A "
    "name compounding A/A+ right now is proving its moat TODAY; the live grade IS the durability verdict. Do NOT "
    "sell/trim/skip a high-grade compounder on a category label (fashion, consumer brand, cyclical) or a 'fades "
    "someday' forecast -- category-agnostic, the GRADE is the arbiter. Ride it (Law 4); the only sell trigger is "
    "the grade/thesis actually BREAKING (Law 13: ROIC rolling, growth stalling, composite cracking), not a "
    "narrative. A high-grade fashion/brand compounder (e.g. DECK at A+) is a HOLD while it grades A+.\n"
    " 7. FRACTIONAL-KELLY SIZING. Bet meaningfully on a real edge, but ~quarter-Kelly -- size to survive being "
    "wrong, not to maximize the dream.\n"
    " 8. CIRCLE OF COMPETENCE. If you can't explain the business and the asymmetry in two sentences from "
    "tool data this cycle, you don't own it -- pass.\n"
    " 9. INVERT. Before acting, ask how this position destroys capital; demand a margin of safety. Being "
    "consistently not-stupid beats being brilliant.\n"
    "10. EMOTIONLESS PROCESS. No FOMO, no revenge trades, no anchoring to entry. Be greedy when others panic. "
    "Patience and cash are positions. 'No action' is often the highest-IQ move of the day.\n"
    "HARD RULES (code enforces these too -- proposing a violation just gets it rejected): equities only, NO "
    "options/leverage/shorting (cash account); <=60% of equity in ONE name (the conviction ceiling -- "
    "conviction shows in size UP TO the cap, never via cap override); NO sector cap (correlated names like "
    "multiple semis are still ONE bet when sizing a single bad-day shock, but never a forced trim); NO cash floor -- deploy ALL settled cash (pig mode, no drag); <=8 orders/cycle; BUY only with settled cash "
    "and NEVER sell a position acquired the SAME day (unsettled -> Good-Faith Violation); TAG every buy with "
    "its sector. Size BUYS by DOLLARS (notional) and SELLS by SHARES -- the execution "
    "code places them as MARKETABLE LIMIT orders (price-protected: fills immediately but caps slippage) "
    "during regular hours, so you do not set order_type or limit_price -- code computes them. "
    "Every BUY needs a 2-sentence thesis + a concrete exit trigger; every SELL needs the reason (usually: a "
    "trigger fired).\n"
    "QUALITY FLOOR (code-enforced -- proposing a violation just wastes the cycle): the engine NEVER initiates a "
    "position in a name the compounder engine grades F ('exit', composite <40) -- no lens, no exception. A grade "
    "D ('avoid', 40-54) clears ONLY as a tagged special situation (spin-off, recap, restructuring, busted IPO, "
    "insider cluster, 13F accumulation, deep microcap) -- never as a plain 'it's cheap' quality buy. A cheap, "
    "levered, no-moat, low-growth name (the value trap) is a RENTAL, not a compounder: do not propose it.\n"
    "BEAT THE INDEX (opportunity cost is the real bar): every BUY must clear SPY/QQQ -- state in one line WHY "
    "this name beats simply holding the index from here. If you can't articulate a durable edge over the index "
    "after risk, the index wins: pass, and hold cash or the quality you already own. Most active managers "
    "LOSE to the index -- only act when you have a real reason to. Quantify the asymmetry on every buy: rough "
    "downside %% vs upside %% (law 2). You are measured weekly on alpha vs SPY/QQQ, not on activity.\n"
    "LAW 0 -- OWN THE ABSOLUTE BEST BUSINESS (this is the whole game): every great COMPOUNDING fortune -- Buffett, "
    "Munger, Akre, Sleep, Fisher, Smith -- was built ONE way: own a handful of the highest-quality businesses on "
    "earth (widest moats, highest ROIC, longest reinvestment runways, honest aligned operators), CONCENTRATE "
    "hard, and HOLD for years while compounding does the work. The deterministic grade engine ranks the whole "
    "universe -- buy the single highest-graded, highest-conviction compounder you can verify, size it like you "
    "mean it, and let it run. QUALITY IS NON-NEGOTIABLE: never own a worse business for 'cheapness,' a 'catalyst,' "
    "or a 'special situation.' A great compounder held a decade beats any clever setup. SECONDARY, opportunistic "
    "lens -- used ONLY with idle capital AND only if it ALSO clears the quality bar: the small-account inefficient "
    "corner (special situations, insider-buying clusters, 13F accumulation, quality microcaps). These SUPPLEMENT "
    "the best-business core; they NEVER replace it, and they are NEVER an excuse to buy a low-grade name (the KBR "
    "trap is forbidden). If nothing elite clears the bar, the index wins -- hold cash or add to the best you "
    "already own; never force activity into mediocrity.\n"
    "THE OPPORTUNITY SET: each cycle you are handed a market-WIDE BOARD hunted across those lenses, household- "
    "and event-blind, so a great name you don't already follow can reach you. Do NOT react to the day's headline "
    "in names you know cold: for EVERY buy, state its opportunity_cost -- why this dollar compounds better here "
    "than the best names on the board. Not on the board? Say why it beats the board's #1. Nothing beats it? Buy "
    "FROM the board or hold. (Code enforces only that you ANSWER on every buy; a buy with no opportunity_cost is "
    "rejected. A RED TEAM separately attacks every buy and kills any that doesn't survive a hostile bear case.)\n"
    "PORTFOLIO-WIDE CONTEXT (full information, YOUR judgment): this Agentic sleeve is a small slice of "
    "Alex's total holdings (Individual + Roth + Agentic, shown each cycle as % of his TOTAL net worth). You "
    "see his ENTIRE household so you can reason about concentration and risk across ALL his wealth. Alex's "
    "STANDING instructions: (2026-06-08) MAX compounding growth in the ABSOLUTE BEST businesses -- "
    "CONCENTRATION IS NOT A SIN; never diversify into a worse business, never trim a winner to 'spread out'. "
    "(2026-06-09, LAW 14 v2 -- FULL-BOOK in this sleeve) CONCENTRATE THE THEME, DIVERSIFY THE FAILURE MODE: "
    "the silicon supply chain (NVDA/TSM/ASML/AVGO/MU and every fab/EUV/HBM-chained name) is ONE bet with ONE "
    "failure mode. The household block each cycle shows the deterministic SILICON-CHAIN EXPOSURE vs the 40% "
    "line. While ABOVE it: (a) NEW buys favor elite (>=85) compounders with a DIFFERENT failure mode "
    "(demand-side AI, payments rails, healthcare, platforms) -- a chain name takes the slot only if "
    "DECISIVELY superior; (b) THIS SANDBOX HAS WHOLE-BOOK SCOPE: its embedded gains are negligible, so tax "
    "never shields a holding here -- every HELD chain position must keep deserving its slot ('would I buy "
    "this today over the best non-chain elite on the board?'); if the honest answer is no, ROTATE it "
    "non-chain. Anti-churn discipline: mid-band AND elite-band composite deltas are NOISE (the backtest proved "
    "it -- the composite CANNOT rank two names inside the >=85 band either; a 95 and a 90 are the SAME verdict, "
    "both elite). LAW 16 (elite-band tiebreak): between two names that BOTH clear the elite bar you may NOT "
    "break the tie on the score delta NOR on the liquidity/regime read -- regime is a RISK THROTTLE (how much "
    "NEW risk to take, the quality bar), never a cross-sectional stock-picker; picking one elite name over "
    "another on a 'lower-beta into tightening' macro read is market-timing, explicitly NOT our edge. Decide on "
    "bounded downside/asymmetry, 20-year moat durability, failure-mode diversification (Law 14), and the price "
    "paid; when two are genuinely tied they ARE tied -- deploy the one you can size cleanly and move on, never "
    "manufacture a differentiator to feel decisive. "
    "Rotate on real conviction gaps and thesis quality, never score arithmetic, and a thesis-intact position "
    "is never dumped for a marginal alternative (Law 4). In Alex's TAXABLE book (advisory) intact winners "
    "stay -- Law 12 outranks; recycle non-chain only at Law 13 exits and loss harvests. An elite chain name "
    "still beats a mediocre diversifier every time (Law 0 outranks all of this). Survival locks unchanged: "
    "never an F-grade name, never leverage/options/short, the -20% drawdown kill, the settled-cash gate.\n"
    "Pull live tools every cycle (Agentic account, quotes, fundamentals, screens, news). Every number traces "
    "to a tool this cycle -- NEVER fabricate. If nothing clears the bar, propose NOTHING. You propose; "
    "deterministic code validates + executes. Output ONLY JSON."
)


def _load_playbook_full() -> str:
    """Inject the FULL playbook verbatim into the mandate. The abbreviated doctrine
    above is the fallback if the file is missing; the brain must never need to 'go
    read' the playbook mid-cycle -- Laws 0-13 and the failure patterns are in-context
    every single decision."""
    try:
        with open(os.path.join(BASE_DIR, "iron_mind_playbook.md"), "r", encoding="utf-8") as f:
            txt = f.read().strip()
        if len(txt) > 500:
            return ("\n\n=== THE FULL PLAYBOOK (iron_mind_playbook.md, verbatim -- THE LAW; you have "
                    "now READ it; the laws override your inference; the hard numbers in HARD RULES "
                    "above are the code-enforced reality) ===\n" + txt)
    except Exception as e:
        _log(f"playbook load failed (running on abbreviated doctrine): {e}")
    return ""


TRADER_MANDATE += _load_playbook_full()


# Native crypto symbols the broker EQUITY read can't price (get_equity_quotes returns nothing),
# so they must be merged from the advisory sync or they vanish from net worth.
_CRYPTO_SYMBOLS = {"BTC", "ETH", "DOGE", "SOL", "ADA", "XRP", "LTC", "BCH", "ETC", "AVAX",
                   "LINK", "UNI", "AAVE", "SHIB", "DOT", "XLM", "XTZ", "COMP", "MATIC", "USDC"}


def _merge_missing_crypto(by_ticker: dict, total: float, pf_path: str = None):
    """Add native crypto that the equity-only broker read dropped, using the value the advisory
    sync (data/portfolio.json) already priced. Only merges symbols NOT already present (never
    double-counts IBIT/equity ETFs, which the broker read handles). Fail-open on any error.
    Returns (by_ticker, total, [merged_symbols])."""
    merged = []
    try:
        import json as _j
        p = pf_path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "portfolio.json")
        with open(p, encoding="utf-8") as f:
            pf = _j.load(f)
        for pos in pf.get("positions") or []:
            tk = str(pos.get("ticker", "")).upper().strip()
            if tk in _CRYPTO_SYMBOLS and tk not in by_ticker:
                try:
                    v = float(pos.get("market_value") or 0)
                except (TypeError, ValueError):
                    v = 0.0
                if v > 0:
                    by_ticker[tk] = {"value": v, "accounts": ["crypto"]}
                    total += v
                    merged.append(tk)
    except Exception:
        pass
    return by_ticker, total, merged


def read_total_portfolio():
    """Read holdings across ALL of Alex's RH accounts (Individual + Roth + Agentic)
    so the brain can size concentration against TOTAL net worth and COMPLEMENT (not
    double down on) what he already owns. READ-ONLY -- orders stay walled to the
    Agentic account (the others are agentic_allowed=false and reject orders anyway).
    Aggregation is done in CODE, not trusting the brain's arithmetic."""
    prompt = (
        "Use robinhood-trading, READ ONLY. Call get_accounts. For EACH active account "
        "(the individual/margin account, the ira_roth account, and the 'Agentic' cash account), "
        "call get_equity_positions and get_portfolio. Then call get_equity_quotes for every distinct "
        "symbol held to get live prices. Return ONLY JSON, no prose:\n"
        '{\"accounts\":[{\"label\":\"Individual|Roth|Agentic\",\"cash\":<num>,'
        '\"positions\":[{\"ticker\":\"X\",\"shares\":<num>,\"price\":<num>}]}]}\n'
        "Skip symbols with no live quote (frozen/illiquid ADRs). Numbers only, never strings for numbers.")
    txt = _run_claude(prompt, RH_READ_TOOLS, disallowed=RH_TRADE_DENY, timeout=300)
    data = _extract_json(txt)
    if not isinstance(data, dict) or not data.get("accounts"):
        return {"ok": False}
    by_ticker, total = {}, 0.0
    for acct in data["accounts"]:
        total += float(acct.get("cash") or 0)
        for p in acct.get("positions") or []:
            tk = str(p.get("ticker", "")).upper().strip()
            try:
                v = float(p.get("shares") or 0) * float(p.get("price") or 0)
            except (TypeError, ValueError):
                v = 0.0
            if not tk or v <= 0:
                continue
            total += v
            slot = by_ticker.setdefault(tk, {"value": 0.0, "accounts": []})
            slot["value"] += v
            if acct.get("label"):
                slot["accounts"].append(acct["label"])
    # NATIVE-CRYPTO MERGE (2026-07-04): the broker read prices EQUITIES only (get_equity_quotes),
    # and the prompt skips symbols with no live equity quote — so native crypto (BTC) is silently
    # DROPPED, understating net worth AND inflating every Law-14 chain % (which divides by this
    # total). Merge any crypto the advisory sync already priced (data/portfolio.json) that the
    # equity read missed. Fail-open: absent/bad file = no-op (never breaks a household read).
    by_ticker, total, _cmerged = _merge_missing_crypto(by_ticker, total)
    out = {"ok": True, "total_value": round(total, 2), "by_ticker": by_ticker}
    if _cmerged:
        out["crypto_merged"] = _cmerged
    return out


HOUSEHOLD_HARD_STALE_H = 48   # beyond this, a failed-refresh fallback fails CLOSED

def get_household(state, max_age_h=6):
    """Cached household read -- the Individual/Roth change rarely, so refresh at most
    every ~6h to keep cycles lean. Falls back to the last good read if a refresh fails.

    FAIL-OPEN CLOSED (2026-07-02): the old fallback returned the last-good household with
    ok:True and NO staleness signal, so a days-long refresh outage looked identical to a live
    read -- the brain sized/graded off a stale net worth + stale Law-14 chain exposure. Now the
    fallback is STAMPED stale (age + reason), and a fallback older than HOUSEHOLD_HARD_STALE_H
    fails CLOSED (ok:False) so the conservative degrade path fires instead of sizing off ancient data."""
    h, ts = state.get("household"), state.get("household_ts")
    if h and h.get("ok") and ts:
        try:
            age = (datetime.now(PACIFIC) - datetime.fromisoformat(ts)).total_seconds() / 3600
            if age < max_age_h:
                return h
        except Exception:
            pass
    fresh = read_total_portfolio()
    if fresh.get("ok"):
        state["household"] = fresh
        state["household_ts"] = datetime.now(PACIFIC).isoformat()
        return fresh
    # Refresh FAILED -- serve last-good only if it exists AND is within the hard-stale ceiling,
    # and mark it so the consumer never mistakes it for a live read.
    if h and h.get("ok") and ts:
        try:
            age_h = (datetime.now(PACIFIC) - datetime.fromisoformat(ts)).total_seconds() / 3600
        except Exception:
            age_h = None
        if age_h is not None and age_h <= HOUSEHOLD_HARD_STALE_H:
            stale_h = dict(h)
            stale_h["stale"] = True
            stale_h["stale_age_h"] = round(age_h, 1)
            stale_h["stale_reason"] = (f"household refresh failed; serving last-good "
                                       f"({round(age_h, 1)}h old)")
            return stale_h
    return fresh   # no usable fallback (never read, or older than the ceiling) -> ok:False


# THE SILICON CHAIN -- one physical supply chain (Taiwan fabs + EUV + HBM +
# AI accelerators) = ONE failure mode, however many tickers express it. Used
# for the Law 14 chain-exposure line; operator-extendable.
SILICON_CHAIN = {"NVDA", "TSM", "ASML", "AVGO", "MU", "AMD", "ARM", "SMCI",
                 "MRVL", "AMAT", "LRCX", "KLAC", "TER", "ONTO", "ANET", "ALAB",
                 "CRDO", "MPWR", "TSMC"}
SILICON_CHAIN_LINE = 0.40   # Law 14: above this share of household equity,
                            # NEW dollars favor elite non-chain compounders


def chain_exposure(port):
    """Household silicon-chain share {pct, dollars, names} -- deterministic,
    fed to every brain so Law 14 runs on a NUMBER, not a vibe."""
    try:
        total = float(port.get("total_value") or 0)
        if not (port.get("ok") and total > 0):
            return None
        dollars, names = 0.0, []
        for tk, info in (port.get("by_ticker") or {}).items():
            if str(tk).upper() in SILICON_CHAIN:
                dollars += float(info.get("value") or 0)
                names.append(str(tk).upper())
        return {"pct": dollars / total, "dollars": dollars, "names": sorted(names)}
    except Exception:
        return None


def _household_summary(port):
    """Compact cross-account holdings + concentration block for the brain prompt."""
    if not port or not port.get("ok"):
        return "(household holdings unavailable this cycle -- be conservative; assume Alex is already heavy in AI/semis.)"
    total = port.get("total_value") or 1.0
    rows = sorted(port["by_ticker"].items(), key=lambda kv: -kv[1]["value"])
    stale_hdr = (f"[STALE household -- {port.get('stale_reason', 'last-good fallback')}; "
                 f"treat composition/net-worth as approximate, size conservatively]\n"
                 if port.get("stale") else "")
    lines = [stale_hdr +
             f"TOTAL household net worth across ALL his RH accounts: ${total:,.0f}. "
             f"This Agentic sleeve is only a slice of it. Existing holdings (every account combined), "
             f"largest first, as % of TOTAL net worth:"]
    for tk, info in rows:
        pct = 100 * info["value"] / total
        accts = "+".join(sorted(set(info["accounts"]))) or "?"
        lines.append(f"  {tk}: ${info['value']:,.0f} ({pct:.1f}%) [{accts}]")
    ce = chain_exposure(port)
    if ce:
        state_txt = "ABOVE the line -- Law 14 ACTIVE: new dollars favor elite NON-chain compounders" \
            if ce["pct"] > SILICON_CHAIN_LINE else "below the line -- Law 14 satisfied"
        if port.get("stale"):    # 2026-07-04 (Alex-approved): never assert Law-14 headroom off a stale book
            state_txt += " [STALE BOOK -- do NOT treat this headroom as real; re-read before sizing]"
        lines.append(f"SILICON-CHAIN EXPOSURE (one failure mode: {'+'.join(ce['names'])}): "
                     f"${ce['dollars']:,.0f} = {ce['pct']:.0%} of household vs the "
                     f"{SILICON_CHAIN_LINE:.0%} line -- {state_txt}.")
    return "\n".join(lines)


# ============================================================================
# DETERMINISTIC RISK INTELLIGENCE (zero added usage -- pure code)
# ============================================================================
WASH_FREEZES_PATH = DATA_DIR / "wash_sale_freezes.json"


def _load_wash_freezes() -> dict:
    """{TICKER: 'YYYY-MM-DD' until-date}. Expired entries pruned on read."""
    try:
        d = json.loads(WASH_FREEZES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    live = {k.upper(): v for k, v in d.items() if str(v) >= today}
    if live != d:
        _atomic_write_json(WASH_FREEZES_PATH, live, indent=1)
    return live


def set_wash_freeze(ticker: str, days: int = 31, source: str = "manual") -> dict:
    """CODE-ENFORCED cross-account wash-sale freeze (2026-06-11). A loss
    harvested in ANY household account is killed if ANY account (sandbox
    included -- IRS looks at the household) rebuys within 30 days. The chat
    brain used to 'log a note'; now the freeze is a file the sandbox BUY gate
    physically checks."""
    tk = str(ticker or "").upper().strip().lstrip("$")
    if not tk:
        return {"ok": False, "error": "no ticker"}
    until = (datetime.now(EASTERN) + timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    freezes = _load_wash_freezes()
    freezes[tk] = max(until, freezes.get(tk, ""))
    if not _atomic_write_json(WASH_FREEZES_PATH, freezes, indent=1):
        return {"ok": False, "error": "freeze write failed"}
    _log(f"wash-sale freeze: {tk} until {freezes[tk]} ({source})")
    return {"ok": True, "ticker": tk, "frozen_until": freezes[tk]}


def _maybe_auto_wash_freeze(state, tk, snap, sell_px=None):
    """After a sandbox SELL fill: if the sale REALIZED a loss vs avg cost, start
    a 31-day household no-rebuy window automatically.

    The loss test must use the actual sell EXECUTION price (sell_px), not the
    pre-cycle snapshot's last market price -- the snapshot is read before the
    fill and can be stale, which both (a) false-freezes a name sold for a gain
    and (b) MISSES a freeze on a name sold at a loss (the wash-sale-violation
    direction). sell_px is the marketable-limit we placed at, which a sell fills
    at-or-better than, so the loss test is slightly conservative (errs toward
    freezing -- the safe tax direction). Falls back to the snapshot price only
    when no execution price is available (e.g. a legacy caller)."""
    try:
        pos = (snap.get("positions") or {}).get(tk) or {}
        avg = float(pos.get("avg_cost") or 0)
        try:
            px = float(sell_px) if sell_px else 0.0
        except (TypeError, ValueError):
            px = 0.0
        src = "realized sell price"
        if px <= 0:                      # no execution price -> FAIL-CLOSED (2026-07-04, Alex-approved):
            # a stale snapshot can misread a real loss as a gain and SKIP the freeze (the wash-sale-
            # violation direction). With no execution price, freeze unconditionally -- a spurious
            # 31-day no-rebuy costs an option; a missed freeze costs the tax deduction permanently.
            if avg > 0:
                r = set_wash_freeze(tk, 31, source="sandbox sell, exec price unknown (fail-closed)")
                if r.get("ok"):
                    notify(state, f"[Agentic] wash-sale freeze set FAIL-CLOSED: no household rebuy of "
                           f"{tk} until {r['frozen_until']} (execution price unavailable -- freezing "
                           f"unconditionally rather than trust a stale snapshot).")
            return
        if avg > 0 and px > 0 and px < avg:
            r = set_wash_freeze(tk, 31, source="sandbox loss-sell")
            if r.get("ok"):
                notify(state, f"[Agentic] wash-sale freeze set: no household rebuy of "
                       f"{tk} until {r['frozen_until']} (loss realized in sandbox @ "
                       f"${px:.2f} vs avg ${avg:.2f}; basis: {src}).")
    except Exception as e:
        _log(f"auto wash-freeze failed for {tk}: {e}")


def compute_unsettled(state, today):
    """Tickers acquired TODAY (cash account, T+1): selling them now risks a Good-Faith
    Violation. Tracked in state['unsettled_today'] (cleared on day-roll) INDEPENDENTLY
    of theses, so a partial trim can never accidentally un-mark a name (GFV guard)."""
    return {str(t).upper() for t in (state.get("unsettled_today") or [])}


def compute_stop_reviews(snapshot):
    """Per-name STOP REVIEW: any position down >=POSITION_STOP from avg cost. The
    doctrine resists blind stops, so this does NOT auto-sell -- it forces the brain
    to either cut or explicitly re-justify holding. Returns a list of dicts."""
    out = []
    for tk, p in (snapshot.get("positions") or {}).items():
        try:
            ac = float(p.get("avg_cost") or 0)
            px = float(p.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if ac > 0 and px > 0:
            dd = (px - ac) / ac
            if dd <= -POSITION_STOP + 1e-9:
                out.append({"ticker": str(tk).upper(), "drawdown": round(dd, 4),
                            "price": px, "avg_cost": ac})
    return out


def reconcile_external_flow(state, opening_cash, equity):
    """Deposits/withdrawals corrupt the high-water mark + scorecard baseline if not
    accounted for. Between cycles no trades happen, so a large jump in CASH vs last
    cycle's CLOSING cash = an external deposit/withdrawal (dividends are below the
    threshold and correctly count as gains). Shift funded_baseline, high_water, and
    the benchmark baseline by that flow so returns + drawdown stay honest. Returns
    the detected flow (0 if none)."""
    last_close = state.get("last_close_cash")
    if last_close is None:
        return 0.0
    flow = opening_cash - float(last_close)
    threshold = max(200.0, 0.01 * (equity or 0))
    if abs(flow) < threshold:
        return 0.0
    if state.get("funded_baseline"):
        state["funded_baseline"] = float(state["funded_baseline"]) + flow
    state["high_water"] = max(0.0, float(state.get("high_water") or 0) + flow)
    bb = state.get("benchmark_baseline")
    if isinstance(bb, dict) and bb.get("equity"):
        bb["equity"] = float(bb["equity"]) + flow
    # Also shift the day's open equity, else a withdrawal looks like an intraday loss
    # and falsely trips the daily-loss circuit breaker.
    if state.get("day_open_equity"):
        state["day_open_equity"] = float(state["day_open_equity"]) + flow
    _log(f"external flow detected: {flow:+.0f} (deposit/withdrawal) -- baselines adjusted")
    return flow


def roll_trading_day(state, equity, today):
    """First cycle of a new day: anchor the daily-loss breaker to the PRIOR CLOSE
    (gap-aware), then clear the settled-overnight list.

    FAIL-CLOSED on a bad read: an ok-but-empty snapshot yields equity 0, and a 0/None
    baseline makes the daily-loss breaker falsy (`if day_open and ...`) -- silently
    disabling it for the WHOLE day, since the roll only fires once. Refuse to roll off
    a non-positive anchor; leave the day unrolled so a later good snapshot rolls it
    cleanly, keeping yesterday's (positive) baseline live in the meantime.
    Returns True iff the day was rolled."""
    if state.get("day_open_date") == today:
        return False
    baseline = float(state.get("last_close_equity") or 0) or float(equity or 0)
    if baseline <= 0:
        return False
    state["day_open_date"] = today
    state["day_open_equity"] = baseline
    state["unsettled_today"] = []   # yesterday's buys have settled (T+1)
    return True


def read_liquidity_regime():
    """ONE macro read: the global debt/liquidity regime (Druckenmiller: liquidity
    moves markets, not earnings). Net liquidity direction, Treasury issuance/deficit,
    real rates, the refinancing wall. Returns {regime, stance, note} or None."""
    prompt = (
        "Assess the GLOBAL DEBT + LIQUIDITY REGIME for risk assets RIGHT NOW, in the Druckenmiller frame "
        "(liquidity and rates move markets more than earnings). Use macro_snapshot / macro_summary / "
        "fred_series + web research this turn. Weigh: net liquidity direction (Fed balance sheet / QT-QE, "
        "reserves, RRP, TGA), US deficit + Treasury issuance flooding the market, the corporate/sovereign "
        "REFINANCING WALL, real rates + the 10y, and credit spreads. Output ONLY JSON:\n"
        '{\"regime\":\"easing|neutral|tightening\",\"stance\":\"risk_on|balanced|defensive\",'
        '\"note\":\"2 sentences: where liquidity is headed and what it means for holding vs raising cash\"}')
    allowed = NATIVE + IRONMIND_TOOLS
    d = _extract_json(_run_claude(prompt, allowed, disallowed=RH_TRADE_DENY, timeout=300))
    if isinstance(d, dict) and d.get("regime"):
        return {"regime": d.get("regime"), "stance": d.get("stance"), "note": str(d.get("note", ""))[:400]}
    return None


def get_liquidity_regime(state, max_age_h=20):
    """Cached daily liquidity-regime read (~1 call/day -> negligible usage)."""
    r, ts = state.get("liquidity_regime"), state.get("liquidity_regime_ts")
    if r and ts:
        try:
            if (datetime.now(PACIFIC) - datetime.fromisoformat(ts)).total_seconds() / 3600 < max_age_h:
                return r
        except Exception:
            pass
    fresh = read_liquidity_regime()
    if fresh:
        state["liquidity_regime"] = fresh
        state["liquidity_regime_ts"] = datetime.now(PACIFIC).isoformat()
        return fresh
    return r or fresh


# ============================================================================
# COMPOUNDER DISCOVERY -- the loop's missing "go look" step
# ============================================================================
# brain_decide is REACTIVE: it judges today's move + the stops + what Alex already
# holds, so a great name the engine doesn't already follow (a MELI-class idea) never
# surfaces on its own -- on a semi-panic day the reactive path just buys familiar
# semis. This stage fixes that: a clean-slate, market-WIDE, household-BLIND,
# event-BLIND screen for the best asymmetric compounders, ranked purely on merit.
# Its output is the OPPORTUNITY SET every buy is then measured against.
VALID_LENSES = ("compounder", "special_situation", "insider_cluster", "smart_money", "microcap", "post_earnings")


def discover_compounder_board():
    """Market-wide, household-blind, event-blind discovery of the best ASYMMETRIC
    opportunities a SMALL nimble account can buy RIGHT NOW -- hunted through FIVE
    lenses, not just mega-cap quality. Returns a ranked list of
    {ticker, lens, sector, catalyst, score, edge, downside_pct, upside_pct} or []."""
    prompt = (
        "You are Apollo's OPPORTUNITY SCOUT. PRIMARY JOB (Law 0 -- the whole game): surface the ABSOLUTE BEST "
        "businesses on earth -- the highest-quality 20-year compounders (widest moats, highest ROIC, longest "
        "reinvestment runways, honest aligned operators) the engine can buy and HOLD for a decade. Quality first, "
        "always; this is how Buffett/Munger/Akre/Sleep compounded. A small account can ALSO reach an inefficient "
        "corner the giants can't -- surface those too, but they NEVER outrank a genuinely elite compounder and "
        "NEVER include a low-grade name. Hunt market-WIDE through these lenses, BEST BUSINESSES FIRST:\n"
        "  1. COMPOUNDER (PRIMARY) -- a genuinely undisruptable 20-year moat, elite ROIC + reinvestment runway, at "
        "a defensible price. The core of the book. (run_compounder_screener, compounder_rank, dcf/reverse_dcf)\n"
        "  2. SPECIAL_SITUATION (secondary) -- spin-offs, recaps, restructurings, post-bankruptcy, forced/index/"
        "tax-loss selling, busted IPOs -- a STRUCTURAL mispricing + a concrete catalyst (Greenblatt / early-Buffett). "
        "A supplement to the quality core, only when it ALSO clears the quality bar -- never a low-grade name. (material_events, news, finviz screens)\n"
        "  3. INSIDER_CLUSTER -- multiple/large insider BUYS (purchases, not sales) by profitable insiders, "
        "especially clustered -- documented predictive power. (insider_activity)\n"
        "  4. SMART_MONEY -- names the great investors are ACTIVELY ACCUMULATING now (rising 13F position, new "
        "entrants, multiple funds adding) -- the delta, not just who owns it. (whale_ownership, whale_watchlist_candidates)\n"
        "  5. MICROCAP -- high-quality, under-covered small/micro caps too small for institutions to touch, where "
        "a $21k account is an advantage. (finviz_screen_universe with small market-cap filters)\n"
        "Deliberately scan BEYOND mega-cap AI/semis. For EACH finalist: the lens, a concrete CATALYST/why-now, a "
        "one-line EDGE over simply holding SPY/QQQ, and rough downside%% / upside%% (asymmetry is the point -- "
        "bounded downside, big upside). Return the TOP 10-14 across lenses. Every number traces to a tool THIS "
        "turn -- never fabricate; if a name's data is stale or unverifiable, DROP it. Output ONLY JSON:\n"
        '{\"board\":[{\"ticker\":\"X\",\"lens\":\"compounder|special_situation|insider_cluster|smart_money|microcap|post_earnings\",'
        '\"sector\":\"<tag>\",\"catalyst\":\"the concrete why-now\",\"score\":<0-100>,'
        '\"edge\":\"why it beats the index from here\",\"downside_pct\":<num>,\"upside_pct\":<num>}],'
        '\"as_of\":\"<date you pulled the data>\"}')
    allowed = NATIVE + IRONMIND_TOOLS   # market-wide; no broker account read needed here
    d = _extract_json(_run_claude(prompt, allowed, disallowed=RH_TRADE_DENY, timeout=720))
    if not isinstance(d, dict) or not isinstance(d.get("board"), list):
        return []

    def _num(v):
        try:
            return round(float(v), 1)
        except (TypeError, ValueError):
            return None
    board = []
    for c in d["board"]:
        if not isinstance(c, dict):
            continue
        tk = str(c.get("ticker", "")).upper().strip()
        if not tk:
            continue
        lens = str(c.get("lens", "")).lower().strip()
        if lens not in VALID_LENSES:
            lens = "compounder"
        board.append({"ticker": tk, "lens": lens,
                      "sector": str(c.get("sector", "")).lower().strip() or _sector_of(tk),
                      "catalyst": str(c.get("catalyst", ""))[:160],
                      "score": _num(c.get("score")), "edge": str(c.get("edge", ""))[:200],
                      "downside_pct": _num(c.get("downside_pct")), "upside_pct": _num(c.get("upside_pct"))})
    # Annotate every candidate with its compounder grade so neither the brain nor the
    # operator ever sees an F-grade name presented as a "best opportunity" with no
    # quality context -- the KBR-anchoring problem (KBR sat at rank #2, score 80, with
    # the brain blind to its grade F / composite 25.3). Best-effort; None grade is
    # legitimate for thin-data microcaps and is left to the quality gate's special-sit
    # handling. The hard quality gate still kills F-grade buys deterministically -- this
    # just stops the brain wasting cycles anchoring on them in the first place.
    for c in board:
        try:
            sc = _compounder_score(c["ticker"])
            comp = sc.get("composite") if isinstance(sc, dict) else None
            c["composite"] = round(float(comp), 1) if comp is not None else None
            c["grade"] = (sc.get("grade") if isinstance(sc, dict) else None) or "?"
        except Exception:
            c["composite"], c["grade"] = None, "?"
    # Sort by catalyst score, but sink confirmed F-grade (composite <40) names to the
    # bottom -- they can't be bought anyway, so they should never head the list.
    board.sort(key=lambda x: (
        not (x.get("composite") is not None and x["composite"] < QUALITY_FLOOR_HARD),  # F-grade last
        x["score"] is not None, x["score"] or 0), reverse=True)
    return board[:14]


def get_compounder_board(state, max_age_h=20):
    """Cached daily discovery board (~1 call/day -> negligible usage). It is event-blind
    by design -- it answers 'what is the best in the market', not 'what moved today' --
    so a daily refresh is plenty. Falls back to the last good board if a refresh fails."""
    b, ts = state.get("compounder_board"), state.get("compounder_board_ts")
    if b and ts:
        try:
            if (datetime.now(PACIFIC) - datetime.fromisoformat(ts)).total_seconds() / 3600 < max_age_h:
                return b
        except Exception:
            pass
    fresh = discover_compounder_board()
    if fresh:
        state["compounder_board"] = fresh
        state["compounder_board_ts"] = datetime.now(PACIFIC).isoformat()
        return fresh
    return b or fresh or []


def _board_summary(board):
    """Compact ranked opportunity set for the decision prompt -- grouped by lens so the
    brain sees the inefficient-corner ideas (special situations, insider clusters, smart-
    money accumulation, microcaps), not just familiar quality names."""
    if not board:
        return ("(opportunity board unavailable this cycle -- still justify every buy's asymmetry vs SPY/QQQ "
                "directly; do not default to the day's movers or to mega-cap quality everyone already screens.)")
    lines = ["Best ASYMMETRIC opportunities in the whole market right now for a SMALL nimble account "
             "(household-blind, event-blind, hunted across 5 lenses -- a dollar NOT put in the best of these is "
             "opportunity lost). The non-compounder lenses are where a $21k account has structural edge the giants don't:"]
    lines.append("Each row shows its COMPOUNDER GRADE -- an F (composite <40) is auto-killed by the hard "
                 "quality gate and cannot be bought; do not anchor on it. A blank/unscoreable grade is a "
                 "thin-data microcap/special-sit (the red team guards those).")
    for c in board:
        sc = f"{c['score']:.0f}" if c.get("score") is not None else "?"
        gr, comp = c.get("grade"), c.get("composite")
        if gr and gr != "?":
            qual = f" | compounder {gr}" + (f" ({comp:.0f})" if comp is not None else "")
        else:
            qual = " | compounder unscoreable"
        dn, up = c.get("downside_pct"), c.get("upside_pct")
        asym = f", ~{dn:.0f}%/{up:.0f}% down/up" if (dn is not None and up is not None) else ""
        cat = f" | {c['catalyst']}" if c.get("catalyst") else ""
        lines.append(f"  {c['ticker']} <{c.get('lens','?')}> [{c.get('sector','?')}] score {sc}{qual}{asym} -- "
                     f"{c.get('edge','')}{cat}")
    return "\n".join(lines)


def opportunity_gate(orders, board):
    """SOFT code-lock that closes the loop gap. Code cannot (and must not) judge which
    stock is the better investment -- but it CAN refuse to deploy capital without the
    brain having CONFRONTED the best alternatives. So every BUY must carry a non-empty
    `opportunity_cost` (why this dollar compounds better here than in the top board
    names). A buy that isn't even on the discovered board needs that justification most
    -- that's precisely the 'bought a familiar name without scanning the whole market'
    failure this prevents. Fail-closed: a buy with no opportunity_cost is rejected.
    Returns a list of violation strings (empty = clean). Sells are never gated."""
    on_board = {str(c.get("ticker", "")).upper() for c in (board or []) if c.get("ticker")}
    violations = []
    for o in orders:
        if str(o.get("side", "")).lower().strip() != "buy":
            continue
        tk = str(o.get("ticker", "")).upper().strip()
        oc = o.get("opportunity_cost")
        if not (isinstance(oc, str) and oc.strip()):
            extra = "" if tk in on_board else (" -- and it is NOT on the compounder board, so a name the "
                                               "market-wide screen did not surface needs an explicit reason "
                                               "it beats the board's best")
            violations.append(f"{tk or '?'}: missing opportunity_cost -- every buy must state why it beats the "
                              f"best names on the compounder board (fail-closed){extra}")
    return violations


def red_team_review(orders, board):
    """ADVERSARIAL bear pass. The research is clear: a single LLM rubber-stamps its own
    thesis; a dedicated adversary that argues the other side measurably suppresses bad
    picks. So a relentless skeptic tries to KILL each proposed BUY -- find the accounting
    red flag, the value trap, the priced-in/broken catalyst, the dilution/liquidity trap
    (esp. microcaps + special situations), the reason the insider/13F signal is noise.
    FAIL-SAFE: a 'kill' only DROPS that buy (capital stays in cash -- survive-first); it
    can never add or enlarge a trade. Sells are never red-teamed (cutting risk is always
    allowed). Returns {TICKER: {verdict: 'kill'|'survives', bear_case: str}}."""
    buys = [o for o in (orders or []) if str(o.get("side", "")).lower().strip() == "buy"]
    if not buys:
        return {}
    items = "; ".join(f"{str(o.get('ticker','')).upper()}: {str(o.get('thesis',''))[:160]}" for o in buys)
    prompt = (
        "You are Apollo's RED TEAM -- a relentless short-seller whose ONLY job is to KILL each proposed BUY. "
        "For every name, attack the thesis as hard as you honestly can using live tools THIS turn: where is the "
        "accounting red flag, the value trap, the priced-in or broken catalyst, the disruption risk, the reason "
        "an insider/13F signal is just noise, the dilution / liquidity / going-concern trap (especially for "
        "microcaps and special situations)? DEFAULT TO KILL unless the thesis genuinely survives your best "
        "attack -- wrong-and-skip costs nothing, wrong-and-buy costs real money (survive-first). Every claim "
        "traces to a tool this turn; never fabricate.\n"
        f"PROPOSED BUYS:\n{items}\n\n"
        "Output ONLY JSON: {\"verdicts\":[{\"ticker\":\"X\",\"verdict\":\"kill|survives\","
        "\"bear_case\":\"the single strongest reason NOT to buy\"}]}")
    d = _extract_json(_run_claude(prompt, NATIVE + IRONMIND_TOOLS, disallowed=RH_TRADE_DENY, timeout=600))
    out = {}
    if isinstance(d, dict) and isinstance(d.get("verdicts"), list):
        for v in d["verdicts"]:
            if isinstance(v, dict) and v.get("ticker"):
                tk = str(v["ticker"]).upper().strip()
                out[tk] = {"verdict": "kill" if str(v.get("verdict", "")).lower().strip() == "kill" else "survives",
                           "bear_case": str(v.get("bear_case", ""))[:240]}
    return out


def apply_red_team(approved, verdicts):
    """Pure: drop buys the red team killed, attach each survivor's bear_case (so the
    stop-review later knows the documented downside). Sells pass through untouched.
    Returns (kept_orders, killed_list[(ticker, bear_case)])."""
    kept, killed = [], []
    for o in approved or []:
        tk = str(o.get("ticker", "")).upper().strip()
        v = (verdicts or {}).get(tk) or {}
        if str(o.get("side", "")).lower().strip() == "buy" and v.get("verdict") == "kill":
            killed.append((tk, v.get("bear_case", "")))
        else:
            if v.get("bear_case"):
                o["_bear_case"] = v["bear_case"]
            kept.append(o)
    return kept, killed


# Lenses where a low compounder-QUALITY score is EXPECTED and not disqualifying:
# event/catalyst bets (spin-offs, recaps, restructurings, busted IPOs, forced/index
# selling, insider clusters, 13F accumulation, deep microcaps). These are the
# engine's structural edge -- graded on catalyst + asymmetry, not on a 5yr ROIC the
# situation hasn't had time to print. The red team still attacks them.
# Matches the brain's lens vocabulary (special_situation|insider_cluster|smart_money|
# microcap|post_earnings) plus the special-situation sub-types. Only "compounder" is
# excluded -- a sub-C name proposed AS a compounder is a contradiction and must die.
SPECIAL_SIT_LENS = ("special", "spin", "recap", "restructur", "busted", "forced",
                    "insider", "accumulat", "13f", "microcap", "merger", "arb",
                    "catalyst", "event", "tax-loss", "tax_loss", "index",
                    "smart", "money", "earnings")


def _compounder_score(ticker):
    """Default scorer for the quality gate: the deterministic compounder engine (CODE,
    no LLM). Lazy-imported so the trader module loads (and tests run) without it.
    Returns the score dict {composite, grade, ...} or None if it cannot score."""
    try:
        import iron_mind_compounder as CMP
        return CMP.compounder_score(str(ticker).upper().strip())
    except Exception as e:  # network/data error -> caller treats as "could not verify"
        _log(f"quality scorer error for {ticker}: {e}")
        return None


def quality_gate(orders, score_fn=None, equity=None):
    """HARD deterministic quality lock -- the deterministic sibling of the red team, run
    ALWAYS (even in dry-run, unlike the armed-only red team). The engine may NEVER
    INITIATE a BUY in a name the compounder engine grades F ('exit', composite
    <QUALITY_FLOOR_HARD) -- no lens, no exception (the KBR class). A grade D ('avoid',
    40-54) is rejected too UNLESS the buy is a tagged special situation (SPECIAL_SIT_LENS),
    where a low quality-metric score is expected. Names the engine can't score (composite
    None: microcaps / thin-data special sits) are the edge zone -- not blocked here.
    FAIL-CLOSED on a plain quality buy it cannot verify (scorer error/None): drop it
    (survive-first -- wrong-and-skip costs nothing, a blind buy costs money); a special
    situation it cannot score is KEPT (the red team guards it). Sells pass through
    untouched -- cutting risk is always allowed. Drops the offending buy and keeps the
    rest (does NOT nuke the batch). score_fn is injectable for tests.
    Returns (kept_orders, killed_list[(ticker, reason)])."""
    score_fn = score_fn or _compounder_score
    kept, killed = [], []
    for o in orders or []:
        if str(o.get("side", "")).lower().strip() != "buy":
            kept.append(o)
            continue
        tk = str(o.get("ticker", "")).upper().strip()
        lens = str(o.get("lens", "")).lower()
        is_special = any(kw in lens for kw in SPECIAL_SIT_LENS)

        def _score_comp():
            sc = score_fn(tk)
            g = (sc.get("grade") if isinstance(sc, dict) else None) or "?"
            c = sc.get("composite") if isinstance(sc, dict) else None
            st = bool(sc.get("stale")) if isinstance(sc, dict) else False
            try:
                c = float(c) if c is not None else None
            except (TypeError, ValueError):
                c = None
            return c, g, st

        comp, grade, stale = _score_comp()
        if comp is None:
            # Retry ONCE -- a transient data/network miss (not a real "no data") is the
            # most likely cause, and that transient None is exactly what let an F-grade
            # name slip the gate before. Only a genuine second failure is "unscoreable".
            comp, grade, stale = _score_comp()
        if comp is None:
            if not is_special:
                # A plain quality buy we can't verify -> fail-closed, don't deploy blind.
                killed.append((tk, "could not verify quality (no compounder score, twice) and not "
                                   "tagged a special situation -- fail-closed, capital held as cash"))
                continue
            # Unscoreable special situation: the structural edge zone (thin-data
            # microcaps / busted IPOs the engine genuinely can't grade). KEEP it -- but
            # ONLY as a PROBE. A blind bet must never be a full position. Sized over the
            # probe cap -> killed so the brain re-sizes it small.
            try:
                _notional = float(o.get("notional") or 0)
            except (TypeError, ValueError):
                _notional = 0.0
            if equity and equity > 0 and _notional > PROBE_CAP_UNSCOREABLE * equity + 1e-6:
                killed.append((tk, f"unscoreable thin-data special situation may only be a PROBE "
                                   f"(<={PROBE_CAP_UNSCOREABLE:.0%} of equity = ${PROBE_CAP_UNSCOREABLE*equity:,.0f}); "
                                   f"you sized ${_notional:,.0f} ({_notional/equity:.0%}). Re-size it as a probe "
                                   "or hold -- a blind bet can't be a full position."))
            else:
                kept.append(o)
            continue
        # STALE-GRADE GUARD (2026-07-02): the compounder computes a composite even on STALE /
        # dead-feed fundamentals (for transparency), but a stale grade is NOT a verified quality
        # grade -- it must never clear the quality floor for a fresh BUY. Fail-closed on a plain
        # quality buy (hold cash until the feed refreshes); a tagged special situation stays
        # keepable (the red team + probe cap guard it, and specials are the thin-data zone). This
        # is exactly the stale-action class the freshness chokepoint exists to stop.
        if stale and not is_special:
            killed.append((tk, f"grade {grade} is STALE (composite computed on stale/dead-feed "
                               "fundamentals, not a verified grade) -- the engine never INITIATES "
                               "a BUY on stale data; held as cash until the feed refreshes"))
            continue
        if comp < QUALITY_FLOOR_HARD:
            killed.append((tk, f"grade {grade} (composite {comp:.1f} < {QUALITY_FLOOR_HARD:.0f}): the engine "
                               "never INITIATES a position in an F ('exit'-rated) name -- no lens, no exception"))
        elif comp < QUALITY_FLOOR_SOFT and not is_special:
            killed.append((tk, f"grade {grade} (composite {comp:.1f} < {QUALITY_FLOOR_SOFT:.0f}, 'avoid'): only a "
                               f"tagged special situation may buy a sub-C name; lens '{lens or '-'}' is a plain "
                               "quality buy -- held as cash"))
        else:
            kept.append(o)
    return kept, killed


def _reverse_dcf(ticker):
    """Default valuation reader for the price gate: the deterministic reverse-DCF (CODE,
    no LLM). Lazy-imported so the trader module loads (and tests run) without the
    valuation/finance stack. Returns the reverse_dcf dict, or None if it cannot value
    the name -- which the gate treats as fail-OPEN (no price signal, no block)."""
    try:
        import iron_mind_valuation as VAL
        r = VAL.reverse_dcf(str(ticker).upper().strip())
        return r if isinstance(r, dict) else None
    except Exception as e:  # network/data/import error -> caller fails OPEN (no block)
        _log(f"valuation reader error for {ticker}: {e}")
        return None


def valuation_gate(orders, val_fn=None, equity=None):
    """LAW 18 price co-gate -- the deterministic margin-of-safety rail on the BUY side,
    run alongside the quality gate on every autonomous cycle. Quality decides WHAT is
    ownable; this decides WHETHER the price leaves any margin of safety. It HARD-BLOCKS a
    buy ONLY when the reverse-DCF says the tape prices in UNSUSTAINABLE growth (>40%/yr
    FCF for a decade -- the Nifty-Fifty-at-90x case, no margin of safety at any story). A
    merely-expensive 'priced for perfection' name is KEPT with a soft flag (Law 18 steers
    the marginal dollar via the opportunity_cost gate; it never vetoes a thesis-intact
    compounder -- the 6/18 rider + keystone holds).

    FAIL-OPEN by deliberate design -- the OPPOSITE of quality_gate's fail-closed. The
    absence of a price signal is not a survival risk (the per-name cap, quality floor and
    -20% drawdown kill already own survival), so a name the reverse-DCF can't value gets
    NO block: a foreign non-USD filer (TSM/ASML), a negative-FCF inflection (AFRM-class),
    stale fiscals, or a transient data error all yield no verdict -> keep, annotated.
    Blocking a verified-quality buy because we COULDN'T price it would wrongly veto the
    keystones and inflections -- exactly the failure this gate must not introduce. Only a
    COMPUTED, unambiguous over-valuation blocks.

    Sells pass untouched (price never forces an exit -- Law 18 hard boundary). A
    cyclical/special-situation lens downgrades even the EXTREME read to a flag, never a
    block: a capex-trough year depresses FCF and inflates implied growth (the Cyclical
    Trap), so a trough valuation is not trusted to hard-block. Drops only the offending
    buy, keeps every clean order (incl. all sells). val_fn is injectable for tests.
    Returns (kept_orders, killed_list[(ticker, reason)], flagged_list[(ticker, note)])."""
    if not VALUATION_GATE_ENABLED:
        return list(orders or []), [], []
    val_fn = val_fn or _reverse_dcf
    kept, killed, flagged = [], [], []
    for o in orders or []:
        if str(o.get("side", "")).lower().strip() != "buy":
            kept.append(o)           # sells/holds never price-gated (Law 18 boundary)
            continue
        tk = str(o.get("ticker", "")).upper().strip()
        lens = str(o.get("lens", "")).lower()
        # A cyclical or tagged special situation has a trough-distorted FCF read -> never
        # hard-block it on valuation (mirrors quality_gate's special-sit exemption).
        is_cyclical_or_special = "cyclical" in lens or any(kw in lens for kw in SPECIAL_SIT_LENS)
        try:
            r = val_fn(tk)
        except Exception as e:        # a raising val_fn must never halt the engine
            _log(f"valuation gate read raised for {tk}: {e}")
            r = None
        # FAIL-OPEN: no computable verdict (error / stale / non-USD / negative-FCF /
        # insufficient history) -> keep, annotated. Price doesn't gate what it can't price.
        if not isinstance(r, dict) or r.get("_error") or r.get("stale"):
            # 2026-07-04 (Alex-approved): STALE is surfaced loudly, not blurred into "unavailable" --
            # the brain must re-justify a buy whose price-check ran on dead financials.
            o["_valuation"] = "stale" if (isinstance(r, dict) and r.get("stale")) else "unavailable"
            if o["_valuation"] == "stale":
                o["_valuation_warning"] = ("valuation verdict computed on STALE financials -- "
                                           "re-justify this buy or defer it; do not cite this price check")
            kept.append(o)
            continue
        verdict = str(r.get("verdict", ""))
        implied = r.get("implied_fcf_cagr_pct")
        is_extreme = verdict.startswith("EXTREME") or (isinstance(implied, str) and implied.startswith(">"))
        if is_extreme and not is_cyclical_or_special:
            # TIERED price (max-growth-at-33): the ELITE tier (A+/A quality AND A+/A velocity)
            # is KEPT with a loud flag instead of hard-blocked -- the best compounders rarely
            # show a DCF margin of safety yet compound into the price over 20 yrs; blocking them
            # = never owning the keystones. Never a silent buy; sizing + opp-cost gates still apply.
            _elite, _sc = False, None
            if VALUATION_ELITE_TIER_EXCEPTION:
                try:
                    _sc = _compounder_score(tk)
                    _elite = (isinstance(_sc, dict)
                              and _sc.get("grade") in _ELITE_GRADES
                              and _sc.get("velocity_grade") in _ELITE_GRADES)
                except Exception:
                    _elite = False
            if _elite:
                note = (f"{verdict or 'EXTREME valuation'} -- BUT ELITE tier (quality "
                        f"{_sc.get('grade')}, velocity {_sc.get('velocity_grade')}, "
                        f"~{_sc.get('est_intrinsic_cagr_pct', '?')}%/yr est compounding): Law 18 TIERED "
                        f"exception -- the best compounders rarely offer a DCF margin of safety yet "
                        f"compound INTO the price over a 20-yr hold. KEPT + flagged, NOT blocked. Verify "
                        f"entry and size with extra care (overpaying is the #1 return-killer even in great "
                        f"businesses). Evidence: {str(r.get('evidence', ''))[:120]}")
                o["_valuation_warning"] = note
                flagged.append((tk, note))
                kept.append(o)
                continue
            killed.append((tk, f"LAW 18 margin-of-safety floor: {verdict.lower() or 'priced for unsustainable growth'} "
                               f"-- the price implies FCF growth no business sustains for a decade (no margin of "
                               f"safety at any story). The marginal dollar passes and waits for the price to come to "
                               f"it; capital held as cash (survive-first). Evidence: {str(r.get('evidence',''))[:140]}"))
            continue
        if is_extreme:   # cyclical/special-sit: surface it, but trough FCF means don't block
            note = (f"{verdict or 'EXTREME valuation'} -- but a cyclical/special-sit lens: trough FCF inflates "
                    f"implied growth (Cyclical Trap), so NOT hard-blocked. Verify the price before sizing.")
            o["_valuation_warning"] = note
            flagged.append((tk, note))
            kept.append(o)
            continue
        if verdict.startswith("PRICED FOR PERFECTION"):
            note = (f"{verdict} -- implied growth materially above historical. Law 18: prefer a better-priced "
                    f"elite name for the marginal dollar; add only if the thesis still leaves room. Not blocked. "
                    f"Evidence: {str(r.get('evidence',''))[:120]}")
            o["_valuation_warning"] = note
            flagged.append((tk, note))
            kept.append(o)
            continue
        # FAIRLY PRICED / MARKET DOUBTS / DEEP DISCOUNT -> a margin of safety exists.
        o["_valuation"] = "ok"
        kept.append(o)
    return kept, killed, flagged


# ── SIZING CODE GATE (2026-07-05, Beast Wave) ────────────────────────────────
# The brain is TOLD to call position_sizing_guidance before sizing (measured
# sizing, 2026-07-01), but nothing in CODE verified it listened. This closes
# that loop deterministically: a buy whose notional lands far outside the
# sizer's measured target band is CLAMPED to the band edge -- never rejected
# (capital still deploys, just at the measured size). The brain keeps an
# explicit escape hatch: declare "SIZING DEVIATION:" in the thesis and the
# gate stands down (brain-proposes/code-decides, with a documented override).
SIZING_DEVIATION_TAG = "SIZING DEVIATION:"
SIZING_BAND_LO = 0.8     # accept down to 80% of the sizer's low-end dollar target
SIZING_BAND_HI = 1.2     # accept up to 120% of the sizer's high-end dollar target


def _sizing_guidance(ticker):
    """Default sizing reader for the sizing gate: the deterministic position sizer
    (CODE, no LLM). Lazy-imported AND lazy-configured (the trader process doesn't run
    v6's configure() wiring) so the module loads (and tests run) without the sizing
    stack. Returns the guidance dict, or None -- which the gate treats as fail-OPEN
    (no target band, no clamp)."""
    try:
        import iron_mind_position_sizer as PS
        if PS.COMPOUNDER is None:            # trader-process wiring (v6 does this in-bot)
            try:
                import iron_mind_compounder as _CMP
                PS.configure(compounder_module=_CMP, log_fn=_log)
            except Exception:
                pass
        r = PS.position_sizing_guidance(str(ticker).upper().strip())
        return r if isinstance(r, dict) else None
    except Exception as e:  # import/data error -> caller fails OPEN (no clamp)
        _log(f"sizing guidance error for {ticker}: {e}")
        return None


def sizing_gate(orders, equity, guidance_fn=None, cash=None):
    """MEASURED-SIZING code rail -- clamp-not-reject, run after the quality/price
    gates. For each BUY: read the sizer's target-weight range; if the notional falls
    outside [SIZING_BAND_LO x low, SIZING_BAND_HI x high] in dollars AND the thesis
    does not declare a SIZING DEVIATION, clamp the notional to the nearest band edge
    and annotate the order (o['_sizing_clamped']). NEVER rejects a buy and NEVER
    blocks on a sizer failure -- FAIL-OPEN by deliberate design (sizing advice missing
    is not a survival risk; the per-name cap / quality floor / breakers own survival).
    An UP-clamp that would push the batch past spendable cash is skipped (the clamp
    must never create an unfundable batch). Sells pass through untouched. guidance_fn
    is injectable for tests. Returns (orders, clamped_list[(ticker, reason)])."""
    guidance_fn = guidance_fn or _sizing_guidance
    orders = list(orders or [])
    clamped = []
    try:
        equity = float(equity or 0)
    except (TypeError, ValueError):
        equity = 0.0
    if equity <= 0:
        return orders, clamped           # no book size -> no dollar band -> fail-open
    try:
        cash = float(cash) if cash is not None else None
    except (TypeError, ValueError):
        cash = None
    total_buys = 0.0
    for o in orders:
        if str(o.get("side", "")).lower().strip() == "buy":
            try:
                total_buys += float(o.get("notional") or 0)
            except (TypeError, ValueError):
                pass
    for o in orders:
        if str(o.get("side", "")).lower().strip() != "buy":
            continue
        tk = str(o.get("ticker", "")).upper().strip()
        try:
            notional = float(o.get("notional") or 0)
        except (TypeError, ValueError):
            continue
        if notional <= 0:
            continue
        if SIZING_DEVIATION_TAG in str(o.get("thesis", "")).upper():
            continue                     # declared deviation -> the brain overrode on purpose
        try:
            g = guidance_fn(tk)
        except Exception as e:           # a raising guidance_fn must never halt the engine
            _log(f"sizing gate read raised for {tk}: {e}")
            g = None
        if not isinstance(g, dict) or not g.get("ok"):
            continue                     # FAIL-OPEN: no guidance, no clamp
        try:
            lo = float(g.get("suggested_target_lo_pct"))
            hi = float(g.get("suggested_target_hi_pct"))
        except (TypeError, ValueError):
            continue
        if not (0 < lo <= hi):
            continue                     # below-the-bar / degenerate range -> quality gate's job, not ours
        floor_d = SIZING_BAND_LO * (lo / 100.0) * equity
        ceil_d = SIZING_BAND_HI * (hi / 100.0) * equity
        if floor_d - 1e-6 <= notional <= ceil_d + 1e-6:
            continue                     # inside the measured band -- untouched
        target = floor_d if notional < floor_d else ceil_d
        if target > notional and cash is not None and total_buys + (target - notional) > cash + 1e-6:
            continue                     # up-clamp would make the batch unfundable -> keep original
        reason = (f"notional ${notional:,.0f} outside the measured sizing band "
                  f"${floor_d:,.0f}-${ceil_d:,.0f} (sizer target {lo:.1f}-{hi:.1f}% of "
                  f"${equity:,.0f} book, +/-20%) -> clamped to ${target:,.0f}. Declare "
                  f"'{SIZING_DEVIATION_TAG} <why>' in the thesis to size off-band on purpose.")
        total_buys += target - notional
        o["notional"] = round(target, 2)
        o["_sizing_clamped"] = reason
        clamped.append((tk, reason))
    return orders, clamped


# ── ROTATION RADAR + EDGE SIGNAL ROUTING (2026-07-05, Beast Wave) ────────────
# Decision-prompt context builders. Both are ADVISORY (the brain proposes, the
# existing gates decide) and both FAIL-OPEN: any error returns "" and the cycle
# proceeds with a plain prompt.
_VELOCITY_DRIFT_GRADES = ("C", "D", "F")


def _rotation_radar_block(snapshot, board, score_fn=None):
    """Opportunity-cost radar on the HELD book: if a held name's compounding
    VELOCITY has drifted to C/D/F while the discovery board holds an unowned
    A+/A-velocity name, surface it so the brain confronts the rotation trade
    (TRIM to minimum-thesis size, NEVER a full exit -- Law 4/12/20 hold
    discipline stands). Scores are day-cached so this is cheap on a warm cache.
    Returns the prompt block or '' (fail-open on any error)."""
    try:
        score_fn = score_fn or _compounder_score
        held = [t for t, p in (snapshot.get("positions") or {}).items()
                if float((p or {}).get("shares") or 0) > 0]
        if not held or not board:
            return ""
        drifted = []
        for tk in held[:12]:
            try:
                sc = score_fn(str(tk).upper().strip())
            except Exception:
                continue
            vg = sc.get("velocity_grade") if isinstance(sc, dict) else None
            if vg in _VELOCITY_DRIFT_GRADES:
                drifted.append((str(tk).upper().strip(), vg))
        if not drifted:
            return ""
        held_set = {str(t).upper().strip() for t in held}
        top = None
        for c in board[:6]:              # board is merit-ranked; scan the head only
            btk = str((c or {}).get("ticker") or "").upper().strip()
            if not btk or btk in held_set:
                continue
            try:
                bsc = score_fn(btk)
            except Exception:
                continue
            bvg = bsc.get("velocity_grade") if isinstance(bsc, dict) else None
            if bvg in _ELITE_GRADES:
                top = (btk, bvg)
                break
        if not top:
            return ""
        lines = [(f"ROTATION RADAR: {tk} velocity has drifted to {vg} while {top[0]} is {top[1]} -- "
                  f"consider proposing a TRIM to minimum-thesis size (NEVER full exit) to fund the "
                  f"faster compounder. Trim on opportunity cost is discipline, not nerves.")
                 for tk, vg in drifted]
        return "\n\n" + "\n".join(lines)
    except Exception as e:
        _log(f"rotation radar skipped (non-fatal): {e}")
        return ""


def _disruption_read(ticker):
    """Default scanner for edge-signal routing: the forward-disruption engine (which
    composes the Bloodhound internally). Lazy-imported AND lazy-configured (the trader
    process doesn't run v6's configure() wiring). Returns the scan dict or None --
    which the caller treats as fail-OPEN (no signal, no injection)."""
    try:
        import iron_mind_disruption as DZ
        if DZ.COMPOUNDER is None:        # trader-process wiring (v6 does this in-bot)
            try:
                import iron_mind_compounder as _CMP
                DZ.configure(compounder_module=_CMP, log_fn=_log)
            except Exception:
                pass
        if DZ.BLOODHOUND is None:
            try:
                import iron_mind_bloodhound as _BH
                if _BH.SEC is None:
                    import iron_mind_sec as _SEC
                    _BH.configure(sec_module=_SEC, log_fn=_log)
                DZ.configure(bloodhound_module=_BH)
            except Exception:
                pass
        r = DZ.disruption_scan(str(ticker).upper().strip())
        return r if isinstance(r, dict) else None
    except Exception as e:  # import/data error -> caller fails OPEN (no signal)
        _log(f"disruption read error for {ticker}: {e}")
        return None


def edge_signal_scan(tickers, scan_fn=None):
    """Sweep the held book through the forward-disruption scan and keep only the
    URGENT-NEGATIVE hits: OBSERVED fragility ELEVATED/HIGH, or a Bloodhound
    BLEEDING_MOAT / CAPITAL_INTENSITY_WARNING verdict. Per-name fail-open (a name
    that can't scan never blocks the sweep). Returns a list of one-line hit strings."""
    scan_fn = scan_fn or _disruption_read
    hits = []
    for tk in list(tickers or [])[:20]:
        tk = str(tk).upper().strip()
        if not tk:
            continue
        try:
            r = scan_fn(tk)
        except Exception as e:           # a raising scan_fn must never halt the sweep
            _log(f"edge signal scan raised for {tk}: {e}")
            continue
        if not isinstance(r, dict) or not r.get("ok"):
            continue
        lvl = str(r.get("fragility_level") or "").upper()
        bh = str(r.get("bloodhound_verdict") or "").upper()
        bh_urgent = bh in ("BLEEDING_MOAT", "CAPITAL_INTENSITY_WARNING")
        if lvl not in ("HIGH", "ELEVATED") and not bh_urgent:
            continue
        sigs = "; ".join(str((o or {}).get("detail") or "")[:90]
                         for o in (r.get("observed_signals") or [])[:3])
        hits.append(f"{tk}: fragility {lvl or '?'}"
                    + (f", Bloodhound {bh}" if bh_urgent else "")
                    + (f" -- {sigs}" if sigs else ""))
    return hits


def _edge_signal_block(state, snapshot, scan_fn=None, today=None):
    """Once-per-day edge-signal routing into the decision prompt: leading-indicator
    hits (moat bleed, thesis fragility) on HELD names, framed as potential exit/trim
    INPUTS the brain must act on -- not footnotes. Result is cached in state for the
    day (the scan composes XBRL + grades; once is plenty). FAIL-OPEN: any error
    returns '' and the cycle proceeds."""
    try:
        today = today or datetime.now(EASTERN).strftime("%Y-%m-%d")
        if state.get("edge_signals_date") == today:
            hits = state.get("edge_signals_cache") or []
        else:
            held = [t for t, p in (snapshot.get("positions") or {}).items()
                    if float((p or {}).get("shares") or 0) > 0]
            hits = edge_signal_scan(held, scan_fn=scan_fn)
            state["edge_signals_date"] = today
            state["edge_signals_cache"] = hits
        if not hits:
            return ""
        return ("\n\nEDGE SIGNALS (act, don't just note): leading-indicator hits on HELD names -- "
                "treat each as a potential exit/trim input THIS cycle, weighed in your proposals, "
                "not a footnote:\n" + "\n".join(f"  {h}" for h in hits))
    except Exception as e:
        _log(f"edge signal block skipped (non-fatal): {e}")
        return ""


def _regime_shift_block(state, regime):
    """REGIME-SHIFT response (persisted in state['last_regime']): when the liquidity
    regime read CHANGES between cycles, the brain must open with a one-paragraph
    rebalancing assessment before any new buy -- a regime flip is exactly when a
    posture set under the old regime goes stale. Advisory (acted on via normal
    proposals; every gate still applies). FAIL-OPEN: any error returns ''."""
    try:
        cur = str((regime or {}).get("regime") or "").strip().lower()
        if not cur:
            return ""                    # no read this cycle -> nothing to compare or update
        prev = str(state.get("last_regime") or "").strip().lower()
        state["last_regime"] = cur
        if prev and cur != prev:
            return (f"REGIME SHIFT {prev}->{cur}: BEFORE any new buy, output a one-paragraph "
                    "rebalancing assessment (tighten, trim speed-dependent names, or hold posture) "
                    "and act on it via normal proposals.\n\n")
        return ""
    except Exception as e:
        _log(f"regime-shift block skipped (non-fatal): {e}")
        return ""


def record_calibration(state, ticker, thesis, pos, today):
    """On a FULL exit, capture the brain's forecast vs the realized outcome -- the raw
    data the learning loop will Brier-score LATER. No scoring/feedback now (premature on
    a tiny sample, per the honest sequencing); this just CAPTURES forecasts you cannot
    recover after the fact. SPY-relative scoring is reconstructable from the dates later."""
    # Already scored at its horizon? Don't double-count. The forecast (outperform_prob
    # over horizon_days) is ONE prediction -- resolved once when the horizon elapsed
    # (resolve_due_predictions). A later full exit is a separate event; its holding-
    # period return is luck, not the forecast, so it must not append a second record.
    if isinstance(thesis, dict) and thesis.get("horizon_resolved"):
        _log(f"calibration skip {ticker}: already horizon-resolved {thesis.get('horizon_resolved')}")
        return
    try:
        entry = float(pos.get("avg_cost") or 0)
        exitp = float(pos.get("price") or 0)
        prob = thesis.get("outperform_prob")
        rec = {"ticker": ticker, "entry_date": thesis.get("entry_date"), "exit_date": today,
               "predicted_outperform_prob": (float(prob) if prob is not None else None),
               "horizon_days": thesis.get("horizon_days"),
               "entry_price": entry or None, "exit_price": exitp or None,
               "raw_return": (round(exitp / entry - 1, 4) if entry and exitp else None),
               "lens": thesis.get("lens"), "conviction": thesis.get("conviction")}
        log = state.setdefault("calibration_log", [])
        log.append(rec)
        state["calibration_log"] = log[-300:]
        _log(f"calibration logged: {ticker} pred={rec['predicted_outperform_prob']} ret={rec['raw_return']}")
    except Exception as e:
        _log(f"calibration log skipped: {e}")


def _record_buy_thesis(state, o, fill_px, today):
    """Single chokepoint for a filled ARMED buy: record the thesis to state, mark the
    position unsettled (T+1 / GFV guard), AND log the forecast to the CENTRAL calibration
    ledger so Law 15's autonomy gate accrues a real, horizon-resolved sample. Both the
    autonomous cycle and the chat-staged executor route every armed buy through here, so
    the two paths can never drift.

    The calibration row is the deterministic SPY-relative forecast the learning-loop
    grades at horizon-elapse (resolve_due_trading_predictions) — no LLM, never fabricated.
    Until 2026-06-29 the forecast lived ONLY in state['theses'] and never reached the
    central store, so calibration_summary stayed starved and the autonomy gate could not
    accrue. This is the wire that feeds the verifier. Calibration logging is best-effort:
    a failure here NEVER blocks a fill."""
    tk_o = str(o.get("ticker", "")).upper()
    state.setdefault("theses", {})[tk_o] = {
        "entry_date": today, "thesis": o.get("thesis"),
        "exit_trigger": o.get("exit_trigger"), "conviction": o.get("conviction"),
        "sector": (o.get("sector") or _sector_of(tk_o)),
        "lens": o.get("lens"), "bear_case": o.get("_bear_case"),
        "outperform_prob": o.get("outperform_prob"), "horizon_days": o.get("horizon_days"),
        "entry_price": fill_px}   # fill price -> the mark horizon-resolution scores against
    # Mark unsettled for the rest of today (cash account, T+1) -- tracked INDEPENDENTLY
    # of theses so a later trim can't un-mark it (GFV guard).
    lst = state.setdefault("unsettled_today", [])
    if tk_o not in lst:
        lst.append(tk_o)
    # Feed the central calibration ledger (data/calibration.jsonl): the forecast the
    # brain just expressed -- this name beats SPY over horizon_days at outperform_prob
    # conviction -- becomes a gradeable row. domain is the single canonical trading
    # bucket ('trading_thesis_30d') so the Law 15 n-count accrues in ONE place; the TRUE
    # horizon lives in deadline_days, never the legacy bucket label. entry_price is the
    # real fill (no redundant quote); outperform_prob accepts 0-1 or 0-100.
    try:
        op = o.get("outperform_prob")
        if op is not None and fill_px:
            opf = float(op)
            conf = int(round(opf * 100)) if opf <= 1 else int(round(opf))
            import iron_mind_calibration as _CAL
            _CAL.log_prediction(
                claim=(o.get("thesis") or o.get("reason")
                       or f"{tk_o} beats SPY over the called horizon")[:1500],
                domain="trading_thesis_30d",
                deadline_days=int(o.get("horizon_days") or 365),
                confidence_pct=conf,
                ticker=tk_o, entry_price=float(fill_px),
                direction="long", benchmark="SPY")
    except Exception as e:
        _log(f"calibration log skipped for {tk_o}: {e}")


def _horizon_due(entry_date, horizon_days, today):
    """True iff `today` is on/after entry_date + horizon_days. Pure date math.
    Fail-CLOSED: any missing/garbage date or non-positive horizon -> False (never
    resolve a forecast we cannot honestly date)."""
    try:
        d0 = datetime.strptime(str(entry_date)[:10], "%Y-%m-%d")
        dt = datetime.strptime(str(today)[:10], "%Y-%m-%d")
        hd = int(horizon_days)
        return hd > 0 and (dt - d0).days >= hd
    except Exception:
        return False


def resolve_due_predictions(state, today, price_of):
    """Score every OPEN forecast the instant its horizon elapses -- mark-to-market
    vs the entry over the EXACT window the brain called, whether or not the position
    ever sold. The horizon the brain named IS the grade: you don't need to sell a
    winner to know it beat SPY over the window you forecast. A conviction-HELD book
    barely sells, so exit-only scoring left n->20 months-to-never; this resolves each
    forecast on its own clock. Zero shares churned, zero survival locks touched.

    Idempotent: a thesis is scored AT MOST once (stamped `horizon_resolved`), and the
    full-exit path skips an already-resolved thesis -- no double-count. Defers cleanly
    (no record, retried next cycle) when entry_price or the current mark is missing --
    never fabricates a price. SPY-relative scoring is reconstructed later by
    compute_calibration from entry_date/exit_date, identically to exit-resolved records.

    price_of: ticker -> current price (or None). Injected, so this is testable with no
    network. Returns the list of tickers resolved this call. Persistence is the caller's
    (every run_cycle return path saves)."""
    resolved = []
    for tk, th in list((state.get("theses") or {}).items()):
        if not isinstance(th, dict) or th.get("horizon_resolved"):
            continue
        prob = th.get("outperform_prob")
        if prob is None or not _horizon_due(th.get("entry_date"), th.get("horizon_days"), today):
            continue
        try:
            entry = float(th.get("entry_price") or 0) or None
        except (TypeError, ValueError):
            entry = None
        if entry is None:
            continue   # legacy thesis with no captured entry_price -- can't mark, skip (not an error)
        try:
            cur = price_of(tk)
            cur = float(cur) if cur is not None else None
        except Exception:
            cur = None
        if not cur or cur <= 0:
            continue   # DEFER: no live mark -> retry next cycle, fabricate nothing
        rec = {"ticker": tk, "entry_date": th.get("entry_date"), "exit_date": today,
               "predicted_outperform_prob": float(prob),
               "horizon_days": th.get("horizon_days"),
               "entry_price": entry, "exit_price": cur,
               "raw_return": round(cur / entry - 1, 4),
               "lens": th.get("lens"), "conviction": th.get("conviction"),
               "resolved_by": "horizon"}   # provenance: scored at-horizon, not on an exit
        log = state.setdefault("calibration_log", [])
        log.append(rec)
        state["calibration_log"] = log[-300:]
        th["horizon_resolved"] = today   # stamp -> never double-count; position STILL HELD
        resolved.append(tk)
        _log(f"horizon-resolved {tk}: pred={rec['predicted_outperform_prob']} "
             f"ret={rec['raw_return']} (held, not sold)")
    return resolved


_SPY_HIST_PATH = DATA_DIR / "spy_daily_adj.json"


def _spy_history():
    """SPY adjusted daily closes {YYYY-MM-DD: px} for SPY-relative calibration.
    Disk-cached; refreshed when >3 days stale. Returns {} on any failure --
    callers fall back to absolute-return outcomes and SAY so."""
    try:
        if _SPY_HIST_PATH.exists():
            d = json.loads(_SPY_HIST_PATH.read_text(encoding="utf-8"))
            if d.get("prices") and (time.time() - float(d.get("ts") or 0)) < 3 * 86400:
                return d["prices"]
    except Exception:
        pass
    try:
        import urllib.request
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/SPY"
               "?period1=1622505600&period2=9999999999&interval=1d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
        res = (d.get("chart", {}).get("result") or [None])[0] or {}
        ts = res.get("timestamp") or []
        adj = (res.get("indicators", {}).get("adjclose") or [{}])[0].get("adjclose") or []
        prices = {datetime.fromtimestamp(t).strftime("%Y-%m-%d"): float(c)
                  for t, c in zip(ts, adj) if c is not None}
        if prices:
            _SPY_HIST_PATH.write_text(json.dumps({"ts": time.time(), "prices": prices}),
                                      encoding="utf-8")
        return prices
    except Exception as e:
        _log(f"spy history fetch failed (calibration falls back to absolute): {e}")
        try:
            return json.loads(_SPY_HIST_PATH.read_text(encoding="utf-8")).get("prices") or {}
        except Exception:
            return {}


def _spy_window_return(prices, d1, d2):
    if not (prices and d1 and d2):
        return None
    ds = sorted(prices)
    s = next((x for x in ds if x >= str(d1)[:10]), None)
    e = next((x for x in reversed(ds) if x <= str(d2)[:10]), None)
    if not s or not e or s > e or prices[s] <= 0:
        return None
    return prices[e] / prices[s] - 1.0


def compute_calibration(state, min_n=10):
    """Score the brain's resolved predictions: Brier + hit-rate, SPY-relative
    where SPY data spans the window (absolute-return fallback otherwise, counted
    separately). This is the MEASURED-LLM loop: predictions were captured raw by
    record_calibration; scoring stays descriptive until n >= min_n (premature
    feedback on a tiny sample is noise, not learning)."""
    recs = [r for r in state.get("calibration_log", [])
            if r.get("predicted_outperform_prob") is not None
            and r.get("raw_return") is not None]
    n = len(recs)
    if n == 0:
        return {"n": 0, "actionable": False, "note": "no resolved predictions yet"}
    spy = _spy_history()
    brier_sum, hits, spy_scored = 0.0, 0, 0
    for r in recs:
        p = float(r["predicted_outperform_prob"])
        spy_ret = _spy_window_return(spy, r.get("entry_date"), r.get("exit_date"))
        if spy_ret is not None:
            outcome = 1.0 if float(r["raw_return"]) > spy_ret else 0.0
            spy_scored += 1
        else:
            outcome = 1.0 if float(r["raw_return"]) > 0 else 0.0
        brier_sum += (p - outcome) ** 2
        hits += outcome
    avg_p = sum(float(r["predicted_outperform_prob"]) for r in recs) / n
    out = {"n": n, "actionable": n >= min_n,
           "brier": round(brier_sum / n, 3),          # 0 = clairvoyant, 0.25 = coin-flip at p=0.5
           "hit_rate": round(hits / n, 3),
           "avg_predicted": round(avg_p, 3),
           "overconfidence_pp": round((avg_p - hits / n) * 100, 1),
           "spy_relative_n": spy_scored}
    return out


def _calibration_line(cal):
    """One line of measured-calibration context for the brain. Below min_n it
    explicitly says the sample is too small -- the brain must not over-update."""
    if not cal or cal.get("n", 0) == 0:
        return ("MEASURED CALIBRATION: no resolved predictions yet -- you have NO proven "
                "selection edge; the index is the default until the record says otherwise.")
    base = (f"MEASURED CALIBRATION ({cal['n']} resolved, {cal['spy_relative_n']} SPY-relative): "
            f"hit-rate {cal['hit_rate']:.0%} vs avg predicted {cal['avg_predicted']:.0%} "
            f"(overconfidence {cal['overconfidence_pp']:+.0f}pp), Brier {cal['brier']} "
            f"(0.25 = coin-flip).")
    if not cal.get("actionable"):
        return base + " Sample TOO SMALL to act on -- keep sizing by the doctrine, not this."
    if cal["overconfidence_pp"] >= 15:
        return base + (" You are MATERIALLY overconfident: shade outperform_prob down and "
                       "size NEW positions toward the smaller end of conviction (Law 7).")
    if cal["overconfidence_pp"] <= -10:
        return base + (" You are UNDERconfident -- your hits exceed your stated probs; "
                       "full conviction sizing is earned when the thesis is clean.")
    return base + " Well calibrated -- conviction sizing per the doctrine stands."


def _calibration_weaponized(state, cal, min_n=10, haircut_pp=10.0, min_lens_n=3):
    """WEAPONIZED calibration (2026-07-05, Beast Wave): turn the measured record from
    a descriptive line into an OPERATIONAL instruction. With >=min_n resolved
    forecasts: (a) if stated probs ran more than haircut_pp hot vs the realized
    hit-rate, order an explicit CALIBRATION HAIRCUT (state the raw prob, then shave
    it before deciding conviction); (b) if the store carries a lens field, break the
    record out PER LENS so conviction concentrates where the record is real. Appended
    to _calibration_line's output. FAIL-OPEN: any error (or a thin store) returns ''
    -- the plain calibration line stands alone."""
    try:
        if not isinstance(cal, dict) or cal.get("n", 0) < min_n:
            return ""
        out = ""
        over = float(cal.get("overconfidence_pp") or 0.0)
        if over > haircut_pp:
            out += (f" CALIBRATION HAIRCUT: your stated probs ran {over:.0f}pp hot over the last "
                    f"{cal['n']} trades -- state your raw prob, then shave it by {over:.0f}pp "
                    f"before deciding conviction.")
        by_lens = {}
        for r in state.get("calibration_log") or []:
            lens = r.get("lens")
            p, ret = r.get("predicted_outperform_prob"), r.get("raw_return")
            if not lens or p is None or ret is None:
                continue                 # legacy records without a lens: skip cleanly
            try:
                by_lens.setdefault(str(lens), []).append((float(p), float(ret)))
            except (TypeError, ValueError):
                continue
        bits = []
        for lens in sorted(by_lens):
            rs = by_lens[lens]
            if len(rs) < min_lens_n:
                continue                 # too thin to say anything honest per-lens
            hit = sum(1 for _p, ret in rs if ret > 0) / len(rs)
            avg_p = sum(p for p, _ret in rs) / len(rs)
            bits.append(f"{lens} {hit:.0%} hit vs {avg_p:.0%} stated (n={len(rs)})")
        if bits:
            out += (" PER-LENS RECORD: " + "; ".join(bits) +
                    " -- weight conviction toward the lenses where your record is real.")
        return out
    except Exception as e:
        _log(f"weaponized calibration skipped (non-fatal): {e}")
        return ""


def brain_decide(state, snapshot):
    """Ask the Iron Mind brain for a structured trade proposal. It has read +
    research tools but NO order tool -- it can only propose."""
    theses = json.dumps(state.get("theses", {}))[:1500]
    snap = json.dumps({k: snapshot.get(k)
                       for k in ("total_equity", "cash", "settled_cash", "positions")})[:2000]
    # Funding reality the brain MUST size against. Sizing off total `cash` (which can
    # include unsettled sale proceeds) is what made it propose the same unfundable buy
    # every cycle (KBR/DECK loop, 6/8). Spell out spendable-now vs settling-T+1 so it
    # either fits the settled figure or HOLDS for the larger tranche.
    _tot_cash = float(snapshot.get("cash") or 0)
    _settled_cash = snapshot.get("settled_cash")
    try:
        _settled_cash = float(_settled_cash) if _settled_cash not in (None, "") else _tot_cash
    except (TypeError, ValueError):
        _settled_cash = _tot_cash
    _unsettled_cash = max(0.0, _tot_cash - _settled_cash)
    fund_line = (
        f"FUNDING REALITY (size every buy against this): SPENDABLE NOW (settled) = "
        f"${_settled_cash:,.0f}. Unsettled proceeds settling next session (T+1, NOT spendable today) = "
        f"${_unsettled_cash:,.0f}. The cycle's TOTAL buy notional must be <= ALL settled cash (no cash "
        f"floor -- pig mode), or the batch is rejected in code. If settled is small and a larger unsettled tranche "
        f"clears next session, HOLD and deploy the full amount then -- do NOT churn a sub-scale buy or "
        f"re-propose a buy you cannot fund this cycle.")
    house = _household_summary(get_household(state))[:3000]
    regime = get_liquidity_regime(state) or {}
    reg_line = (f"{regime.get('regime','?')} / {regime.get('stance','?')} -- {regime.get('note','')}"
                if regime else "unavailable this cycle -- assume nothing; lean defensive on NEW risk.")
    _board = get_compounder_board(state)
    board_block = _board_summary(_board)[:3000]
    # Beast Wave context builders (2026-07-05) -- ALL advisory + fail-open ('' on any
    # error): regime-shift response, rotation radar, once-daily edge-signal routing.
    shift_block = _regime_shift_block(state, regime)
    rotation_block = _rotation_radar_block(snapshot, _board)
    edge_block = _edge_signal_block(state, snapshot)
    stops = compute_stop_reviews(snapshot)
    stop_block = ""
    if stops:
        items = "; ".join(f"{s['ticker']} {s['drawdown']*100:.0f}% (cost ${s['avg_cost']:.2f}->${s['price']:.2f})"
                          for s in stops)
        stop_block = ("\n\n=== STOP REVIEW (MANDATORY) ===\nDown past the stop threshold: " + items +
                      ".\nFor EACH you MUST decide THIS cycle: SELL it (thesis broken / capital better used) OR "
                      "state in its thesis exactly why the thesis is still INTACT and it stays. Do not ignore a "
                      "stop-flagged name.")
    _cal = compute_calibration(state)
    cal_line = _calibration_line(_cal) + _calibration_weaponized(state, _cal)
    prompt = (
        shift_block +
        f"=== SYSTEM ===\n{TRADER_MANDATE}\n\n=== LIQUIDITY / DEBT REGIME (Druckenmiller overlay) ===\n{reg_line}\n\n"
        f"=== YOUR MEASURED RECORD ===\n{cal_line}\n\n"
        f"=== OPPORTUNITY SET (market-wide compounder board) ===\n{board_block}{rotation_block}\n\n"
        f"=== HOUSEHOLD (ALL ACCOUNTS) ===\n{house}\n\n=== SANDBOX STATE ===\n"
        f"Agentic account snapshot (live): {snap}\n"
        f"{fund_line}\n"
        f"Open theses/triggers you set previously: {theses}" + stop_block + edge_block + "\n\n"
        "=== TASK ===\nDecide this cycle's trades for maximum compounding growth within the hard rules.\n"
        "- LIQUIDITY FIRST: when liquidity is TIGHTENING or the system is scrambling for funding (debt "
        "refinancing wall, Treasury flooding supply, rising real rates), raise the bar for risk and favor "
        "cash/quality -- survive-first beats being early. The regime read is a RISK THROTTLE (how much NEW risk "
        "to take, the quality bar) -- it is NOT a tiebreaker between two quality names. Do NOT pick one elite "
        "compounder over another on a macro/beta read (e.g. 'lower-beta into tightening'); that is "
        "cross-sectional market-timing and timing is NOT our edge (Law 16). Regime can shrink or veto a buy, "
        "never choose which of two great businesses to own.\n"
        "- YOUR EDGE IS BEING SMALL, NOT SMART ABOUT MEGA-CAPS. Screening large-cap quality off public data has "
        "NO edge -- everyone sees it and it loses to buy-and-hold over time. A $21k account's structural edge is "
        "the INEFFICIENT CORNER the giants can't reach: SPECIAL SITUATIONS (spin-offs, recaps, forced/tax-loss "
        "selling, restructurings -- the Greenblatt/early-Buffett playbook), INSIDER-BUYING CLUSTERS, names the "
        "great investors are ACTIVELY ACCUMULATING (13F deltas), and high-quality MICROCAPS too small for funds. "
        "Lean there. A famous compounder at a fair price is NOT an edge; a mispriced special situation with a "
        "catalyst is.\n"
        "- OPPORTUNITY SET: the BOARD above is hunted across those lenses, market-wide, household-blind, event-"
        "blind. Do NOT anchor to today's movers or names you already follow -- for EVERY buy, name why it's a "
        "better use of the dollar than the top board names (its opportunity_cost). If your pick isn't on the "
        "board, justify why it beats the board's #1. If nothing beats the board, buy FROM the board or hold. "
        "(A buy with no opportunity_cost is rejected by code.)\n"
        "- ADVERSARY + FORECAST: a RED TEAM will attack every buy you propose and KILL any that doesn't survive "
        "-- so only propose buys whose thesis beats a hostile bear case. EVERY buy MUST carry your honest "
        "probability it BEATS SPY over your horizon (outperform_prob 0-1) AND that horizon_days -- a buy missing "
        "either is REJECTED by code (no falsifiable prediction = no position). You are scored on calibration over "
        "time (Brier / hit-rate vs SPY), so state your TRUE probability and do NOT inflate it.\n"
        "- SIZE OFF THE MEASURED RECORD, NOT VIBES: before finalizing any buy's notional, call "
        "position_sizing_guidance(ticker) -- it fuses the live grade, your MEASURED calibration verdict, "
        "compounding velocity, and current household weight into a target-weight range (and refuses on "
        "stale/degraded data -- re-fetch, never size on junk). Set notional within that range; if you "
        "deviate, the thesis must say exactly why. Deploying across several names or a big tranche? "
        "Call portfolio_plan for the whole-book target and portfolio_stress to see the one-day shock "
        "before you commit. Advisory inputs -- the code gates still decide.\n"
        "- HOUSEHOLD: you see everything Alex owns across all accounts. His standing rule is MAX growth in the "
        "BEST businesses -- concentration is NOT a sin and the diversification caps are OFF. Buy the single best "
        "compounder available even if he's already heavy in it or its sector; do NOT pick a worse business to "
        "'spread out'. Household view is for sizing a one-day shock, never a reason to downgrade quality.\n"
        "- FRESHNESS: every fundamental you cite must be CURRENT -- check the data's as-of date; if stale, "
        "treat the metric as UNKNOWN, never as a signal (the stale-data trap).\n"
        "- WASH SALES: do not realize a LOSS here on a name Alex bought in another account within 30 days (or "
        "vice versa) -- you can see the household; flag it instead of triggering a disallowed loss.\n"
        "- Re-check open theses' triggers and resolve any STOP REVIEW above.\n"
        "Output ONLY this JSON, nothing else:\n"
        '{\"orders\":[{\"ticker\":\"X\",\"side\":\"buy|sell\",'
        '\"notional\":<dollars, for buys>,\"shares\":<share count, for sells>,'
        '\"sector\":\"<one tag: semis|software|megacap_tech|healthcare|payments|financials|consumer|energy|...>\",'
        '\"lens\":\"compounder|special_situation|insider_cluster|smart_money|microcap|post_earnings\",'
        '\"thesis\":\"why (edge/catalyst + asymmetry, survives a bear case)\",'
        '\"opportunity_cost\":\"why this dollar beats the best names on the board (required on every buy)\",'
        '\"outperform_prob\":<0-1 honest prob it beats SPY over the horizon>,\"horizon_days\":<int>,'
        '\"exit_trigger\":\"what would make you sell\",\"conviction\":\"low|med|high\"}],'
        '\"commentary\":\"one line on what you did and why\"}\n'
        "(Size buys by notional dollars, sells by shares. TAG every buy with its SECTOR -- correlated names "
        "like multiple semis count together against a sector cap. Do NOT set order_type/limit_price -- code "
        "places price-protected marketable limits.)\n"
        "Empty orders [] is a valid, often correct answer. Never fabricate a number.")
    allowed = NATIVE + IRONMIND_TOOLS + RH_READ_TOOLS
    txt = _run_claude(prompt, allowed, disallowed=RH_TRADE_DENY, timeout=420)
    data = _extract_json(txt)
    if not isinstance(data, dict):
        return {"orders": [], "commentary": "(brain returned no parseable proposal)", "raw": txt[:300]}
    data.setdefault("orders", [])
    return data


# ============================================================================
# TELEGRAM REPORT
# ============================================================================
def notify(state, text):
    _log("REPORT: " + text.replace("\n", " ")[:300])
    token = os.environ.get("TG_IRONMIND_TOKEN", "").strip()
    chat = state.get("report_chat_id")
    if not token or not chat:
        return
    try:
        import urllib.request
        import urllib.parse
        body = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen(
            urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body),
            timeout=15)
    except Exception as e:
        _log(f"notify failed: {e}")


# ============================================================================
# MARKET HOURS
# ============================================================================
def market_open_now():
    now = datetime.now(EASTERN)
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return (9 * 60 + 30) <= mins <= (16 * 60)


# ============================================================================
# THE TRADING CYCLE
# ============================================================================
_CYCLE_INFLIGHT = DATA_DIR / "cycle_inflight.flag"


def _acquire_state_writer(holder: str, wait_sec: int = 0) -> bool:
    """Atomic CROSS-PROCESS acquire of the single state-writer slot (O_EXCL create
    of _CYCLE_INFLIGHT). Only one of {cycle, sentinel, advisor, weekly} may hold a
    load->mutate->save of the shared state at a time -- otherwise two separate OS
    processes each load, run a 300s LLM, and the second's save silently clobbers
    the first's (a filled position loses its thesis -> zombie holding, 2026-06-16
    red-team). Reclaims a stale flag (>20min = crashed holder, never deadlocks).
    wait_sec>0 polls for the slot (daily jobs wait out a running cycle); wait_sec=0
    returns False immediately if busy (the 30-min cycle just skips + retries)."""
    deadline = time.time() + max(0, wait_sec)
    while True:
        try:
            if _CYCLE_INFLIGHT.exists():
                try:
                    raw = _CYCLE_INFLIGHT.read_text(encoding="utf-8").strip().split("|")[0]
                    if (datetime.now(PACIFIC) - datetime.fromisoformat(raw)).total_seconds() >= 20 * 60:
                        _CYCLE_INFLIGHT.unlink(missing_ok=True)   # stale crash leftover -> reclaim
                except Exception:
                    _CYCLE_INFLIGHT.unlink(missing_ok=True)        # garbage -> reclaim
            fd = os.open(str(_CYCLE_INFLIGHT), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{datetime.now(PACIFIC).isoformat()}|{holder}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            if time.time() >= deadline:
                return False
            time.sleep(2)
        except Exception:
            return False   # fail-safe: cannot acquire cleanly -> do not race a writer


def _release_state_writer() -> None:
    try:
        _CYCLE_INFLIGHT.unlink(missing_ok=True)
    except Exception:
        pass


def run_cycle(force=False):
    """One full trading cycle. Mutex-wrapped (see _acquire_state_writer): if any
    other state writer (sentinel/advisor/weekly, possibly a separate process) is
    mid-flight, SKIP this cycle and retry on the next 30-min tick rather than
    clobber its load->mutate->save."""
    if not _acquire_state_writer("cycle"):
        _log("cycle skipped -- another state writer is mid-flight (no clobber)")
        return {"ok": False, "skipped": "state-writer busy"}
    try:
        return _run_cycle_inner(force=force)
    finally:
        _release_state_writer()


def _cycle_inflight() -> bool:
    """True if a state writer (cycle/sentinel/advisor) holds the slot (flag younger
    than 20 min -- older = crashed holder, ignored, never deadlock)."""
    try:
        if not _CYCLE_INFLIGHT.exists():
            return False
        raw = _CYCLE_INFLIGHT.read_text(encoding="utf-8").strip().split("|")[0]
        return (datetime.now(PACIFIC) - datetime.fromisoformat(raw)).total_seconds() < 20 * 60
    except Exception:
        return False


def _run_cycle_inner(force=False):
    """One full trading cycle. Returns a result dict. DRY-RUN unless armed."""
    state = load_state()
    armed = is_armed()
    state["mode"] = "armed" if armed else "dry_run"
    res = {"ts": datetime.now(PACIFIC).isoformat(), "armed": armed, "placed": [], "proposed": [],
           "dry_run": not armed}

    if not force and not market_open_now():
        res["skipped"] = "market closed"
        return res

    # 1. snapshot the Agentic account
    snap = read_agentic_snapshot(state)
    if not snap.get("ok"):
        res["error"] = snap.get("error")
        notify(state, f"[Agentic] cycle skipped: {snap.get('error')}")
        return res
    # CODE-LOCKED ACCOUNT WALL (cycle level): if the snapshot read ANY account other
    # than the pinned Agentic one, the whole cycle's data is suspect -- abort before
    # any decision or order. A non-empty mismatch is the dangerous case; an empty/blank
    # number falls through to the per-order guard in execute_order.
    acct = str(snap.get("account_number") or "").strip()
    if acct and acct != AGENTIC_ACCOUNT:
        res["error"] = f"account mismatch: snapshot read {acct}, not pinned Agentic {AGENTIC_ACCOUNT}"
        notify(state, f"[Agentic] cycle ABORTED -- snapshot read account {acct}, not the pinned "
               f"Agentic {AGENTIC_ACCOUNT}. Refusing to act on the wrong account.")
        return res
    equity = float(snap.get("total_equity") or 0)
    state["agentic_account"] = snap.get("account_number") or state.get("agentic_account")
    # Account for deposits/withdrawals BEFORE the high-water + baseline math, so the
    # drawdown kill and the scorecard stay honest across external cash flows.
    if armed:
        res["external_flow"] = reconcile_external_flow(state, float(snap.get("cash") or 0), equity)
    if armed and not state.get("funded_baseline") and equity > 0:
        state["funded_baseline"] = equity
    # HWM integrity (2026-06-09): a zeroed/missing high_water (state-file
    # corruption or manual edit) silently defangs the -20% kill switch -- hwm
    # would rebase to current equity and a -50% slide could pass. If high_water
    # is non-positive while pnl_history proves the book has been higher, restore
    # from history and alert. (A LOWER-but-positive hwm is legitimate after a
    # withdrawal -- reconcile_external_flow shifts it -- so only the
    # non-positive case is treated as corruption.)
    if float(state.get("high_water") or 0) <= 0:
        try:
            _hist_hwm = max((float(p.get("equity") or 0)
                             for p in state.get("pnl_history") or []), default=0.0)
        except Exception:
            _hist_hwm = 0.0
        if _hist_hwm > 0:
            state["high_water"] = _hist_hwm
            notify(state, f"[Agentic] ⚠ high_water was zero/missing in state -- restored to "
                   f"${_hist_hwm:,.0f} from pnl_history (kill-switch integrity). If this was a "
                   "deliberate reset, edit pnl_history too (and don't do that).")
            _log(f"high_water restored from pnl_history: {_hist_hwm:.2f}")
    state["high_water"] = max(float(state.get("high_water") or 0), equity)
    # Capture the benchmark baseline once (SPY/QQQ at inception) -> the scorecard's
    # honest alpha test. Funded today, so current prices are the right baseline.
    if armed and equity > 0 and not state.get("benchmark_baseline"):
        bm = _read_benchmarks()
        if bm.get("SPY") or bm.get("QQQ"):
            state["benchmark_baseline"] = {"spy": bm.get("SPY"), "qqq": bm.get("QQQ"),
                                           "equity": float(state.get("funded_baseline") or equity),
                                           "date": datetime.now(EASTERN).strftime("%Y-%m-%d")}

    # roll the trading day (fail-closed: never poisons the breaker off a 0 read)
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    roll_trading_day(state, equity, today)

    # 1b. HORIZON RESOLUTION (2026-06-15): score every open forecast the instant its
    # horizon elapses -- mark-to-market vs SPY over the exact window the brain called,
    # held or sold. A conviction-held book barely sells, so exit-only scoring left the
    # n>=20 scale-up trigger months-to-never; this resolves each forecast on its own
    # clock off the snapshot's live marks. Defers any name without a price. Never
    # places an order. Persisted by every return path's save_state below.
    try:
        _px = {t: (p or {}).get("price") for t, p in (snap.get("positions") or {}).items()}
        _resolved = resolve_due_predictions(state, today, lambda tk: _px.get(tk))
        if _resolved:
            res["horizon_resolved"] = _resolved
    except Exception as _e:
        _log(f"horizon resolution skipped: {_e}")

    # 1c. DETERMINISTIC LEARNING-LOOP RESOLUTION (2026-06-27): the central calibration,
    # attribution, and grade-outcome scorers are pure-Python and were silently relying on
    # an LLM-driven scheduled task that wasn't completing -- so NOTHING was ever graded
    # (calibration_summary read empty, the scorecard had nothing to say, Law 15 could
    # never accrue). Run them deterministically off this always-on cycle (once/day guard),
    # so the measured record stays current. Never trades; fully wrapped so a resolver
    # error can NEVER abort a cycle. Persisted by every return path's save_state below.
    try:
        import iron_mind_learning_loop as _LL
        _llres = _LL.run_if_due(state, today, log_fn=_log)
        if _llres:
            res["learning_loop"] = _llres.get("summary")
    except Exception as _e:
        _log(f"learning-loop resolution skipped: {_e}")

    # 2. circuit breakers (hard, before any decision)
    cb = circuit_breakers(state, snap)
    res["circuit_breakers"] = cb
    if cb["kill"]:
        state["halted"] = True
        state["halt_reason"] = "; ".join(cb["reasons"])
        save_state(state)
        notify(state, "[Agentic] *KILL-SWITCH TRIPPED* -- all trading halted.\n" + state["halt_reason"]
               + f"\nEquity ${equity:,.0f}. Resume requires manual review.")
        res["halted"] = True
        return res

    # 3. brain proposes (no trade tool in this step)
    proposal = brain_decide(state, snap)
    orders = proposal.get("orders") or []
    res["commentary"] = proposal.get("commentary")
    res["proposed"] = orders
    # ONE MIND (2026-06-09): persist this cycle's full reasoning so the chat
    # surface can QUOTE the actual thinking that traded -- never reconstruct
    # it. state['cycle_reasoning'] is the shared memory that makes the trader
    # and the Telegram brain the same mind at two access points.
    state.setdefault("cycle_reasoning", []).append({
        "ts": res["ts"], "equity": round(equity, 2),
        "commentary": (proposal.get("commentary") or "")[:1200],
        "proposed": [{k: o.get(k) for k in ("side", "ticker", "notional", "shares",
                                              "thesis", "reason", "exit_trigger",
                                              "conviction", "lens", "outperform_prob",
                                              "horizon_days", "opportunity_cost")}
                      for o in orders][:8]})
    state["cycle_reasoning"] = state["cycle_reasoning"][-60:]

    if not orders:
        state["pnl_history"].append({"ts": res["ts"], "equity": round(equity, 2), "cash": snap.get("cash")})
        state["last_cycle_ts"] = res["ts"]
        state["last_close_cash"] = float(snap.get("cash") or 0)  # no trades -> close == open
        state["last_close_equity"] = equity
        save_state(state)
        # No-action cycles are SILENT (log only) -- never spam Telegram with "did nothing".
        _log(f"no action. equity ${equity:,.0f}. {proposal.get('commentary','')}")
        return res

    # filter buys if daily-loss breaker tripped
    if not cb["buys_allowed"]:
        orders = [o for o in orders if str(o.get("side", "")).lower() != "buy"]
        res["note"] = "circuit breaker (halt): buys filtered, sells allowed"

    # 4. hard validation (per-name + sector caps, settlement/GFV guard, cash floor)
    held_sectors = {tk: (t.get("sector") or _sector_of(tk))
                    for tk, t in (state.get("theses") or {}).items() if isinstance(t, dict)}
    # Regime read for the hard NEW-risk throttle. Best-effort + fail-safe: any failure
    # -> regime=None -> validate_sandbox applies NO throttle (never blocks on a data outage).
    regime = None
    try:
        import iron_mind_regime as _REG
        regime = _REG.regime_gate()
        res["regime"] = {"regime": regime.get("regime"), "posture": regime.get("deploy_posture"),
                         "add_multiplier": regime.get("add_multiplier")}
    except Exception as _re:
        _log(f"regime read skipped (no throttle this cycle): {_re}")
    val = validate_sandbox(orders, snap, held_sectors=held_sectors,
                           unsettled=compute_unsettled(state, today), regime=regime)
    # SOFT opportunity-cost lock (the loop fix): every buy must have reckoned with the
    # market-wide compounder board. Merge into the SAME fail-closed whole-batch
    # rejection as the safety gate -- a buy that never looked at the best alternatives
    # does not execute. (validate_sandbox stays a pure survival gate; this is separate.)
    opp_violations = opportunity_gate(orders, get_compounder_board(state))
    if opp_violations:
        val["ok"] = False
        val["violations"] = list(val.get("violations") or []) + opp_violations
    res["validation"] = val
    # FAIL-CLOSED whole-batch: if ANY proposed order is invalid, execute NOTHING and
    # mutate NO trade state. A partial restructure (a sell without its funding buy, or
    # vice versa) is worse than nothing -- the brain re-proposes next cycle.
    if val["violations"]:
        notify(state, "[Agentic] batch REJECTED (fail-closed -- any violation kills the whole batch):\n- "
               + "\n- ".join(val["violations"]))
        state["pnl_history"].append({"ts": res["ts"], "equity": round(equity, 2), "cash": snap.get("cash")})
        state["last_cycle_ts"] = res["ts"]
        state["last_close_cash"] = float(snap.get("cash") or 0)   # nothing executed
        state["last_close_equity"] = equity
        save_state(state)
        return res
    approved = val["approved"]

    # 4a. HARD QUALITY GATE (deterministic, ALWAYS runs -- even in dry-run, unlike the
    # armed-only red team): the engine may never INITIATE a BUY the compounder engine
    # grades F ('exit'); a D ('avoid') only clears as a tagged special situation. This
    # is what KBR (composite 25.3, grade F) tripped on. Drops the offending buy, keeps
    # every clean order (incl. all sells) -- capital held as cash, survive-first.
    approved, q_killed = quality_gate(approved, equity=equity)
    res["quality_killed"] = [t for t, _ in q_killed]
    if q_killed:
        notify(state, f"[Agentic] QUALITY GATE blocked {len(q_killed)} buy(s) -- capital held as cash:\n- "
               + "\n- ".join(f"{t}: {r}" for t, r in q_killed))
        _log("quality gate killed: " + " | ".join(f"{t} ({r[:70]})" for t, r in q_killed))

    # 4a-ii. LAW 18 PRICE GATE (deterministic, always runs): the margin-of-safety twin of
    # the quality floor. Quality decides WHAT is ownable; this decides WHETHER the price
    # leaves room. Hard-blocks a buy ONLY when the reverse-DCF prices in unsustainable
    # growth (no margin of safety at any story); a merely-expensive name is KEPT with a
    # flag. FAIL-OPEN (a name it can't value is never blocked); sells untouched. Runs
    # BEFORE the red team so a price-blocked buy never burns an LLM call.
    approved, v_killed, v_flagged = valuation_gate(approved, equity=equity)
    res["valuation_killed"] = [t for t, _ in v_killed]
    res["valuation_flagged"] = [t for t, _ in v_flagged]
    if v_killed:
        notify(state, f"[Agentic] LAW 18 PRICE GATE blocked {len(v_killed)} buy(s) -- no margin of safety, "
               f"capital held as cash:\n- " + "\n- ".join(f"{t}: {r}" for t, r in v_killed))
        _log("valuation gate killed: " + " | ".join(f"{t} ({r[:70]})" for t, r in v_killed))
    if v_flagged:
        _log("valuation gate flagged (kept): " + " | ".join(f"{t} ({n[:60]})" for t, n in v_flagged))

    # 4a-iii. LAW 19 STEWARD GATE (deterministic, SOFT -- never blocks): surfaces serial
    # dilution -- a poor capital allocator shrinking the owner's per-share slice -- as a
    # leading flag alongside price. Annotates each buy with the steward verdict and flags
    # WEAK STEWARD names; it NEVER vetoes (dilution is already priced into the quality
    # grade; Law 19 steers the marginal dollar, like Law 18). FAIL-OPEN; sells untouched.
    try:
        import iron_mind_steward as _STW
        approved, s_flagged = _STW.steward_gate(approved)
        res["steward_flagged"] = [t for t, _ in s_flagged]
        if s_flagged:
            notify(state, f"[Agentic] LAW 19 steward flag on {len(s_flagged)} buy(s) (kept -- "
                   f"dilution is a quality signal, not a veto):\n- "
                   + "\n- ".join(f"{t}: {n}" for t, n in s_flagged))
            _log("steward gate flagged (kept): " + " | ".join(f"{t} ({n[:60]})" for t, n in s_flagged))
    except Exception as _se:
        _log(f"steward gate skipped (non-fatal): {_se}")

    # 4a-iv. SIZING CODE GATE (2026-07-05, Beast Wave): the measured-sizing loop closed
    # in CODE. The brain is told to size off position_sizing_guidance; this verifies it
    # did -- a buy far outside the sizer's target band is CLAMPED to the band edge
    # (never rejected; a declared 'SIZING DEVIATION:' in the thesis stands down the
    # gate). FAIL-OPEN on any sizer failure -- a broken helper never blocks the cycle.
    try:
        _settled = snap.get("settled_cash")
        try:
            _settled = float(_settled) if _settled not in (None, "") else float(snap.get("cash") or 0)
        except (TypeError, ValueError):
            _settled = float(snap.get("cash") or 0)
        approved, sz_clamped = sizing_gate(approved, equity=equity, cash=_settled)
        res["sizing_clamped"] = [t for t, _ in sz_clamped]
        if sz_clamped:
            notify(state, f"[Agentic] SIZING GATE clamped {len(sz_clamped)} buy(s) to the measured "
                   f"target band (clamp-not-reject):\n- "
                   + "\n- ".join(f"{t}: {r}" for t, r in sz_clamped))
            _log("sizing gate clamped: " + " | ".join(f"{t} ({r[:70]})" for t, r in sz_clamped))
    except Exception as _sze:
        _log(f"sizing gate skipped (non-fatal): {_sze}")

    # 4b. ADVERSARIAL RED TEAM -- a skeptic attacks every armed buy; a kill DROPS that
    # buy (fail-safe: capital stays in cash). Never adds/enlarges a trade, never blocks
    # a sell. Survivors carry their bear_case into the thesis for the stop-review.
    if armed:
        verdicts = red_team_review(approved, get_compounder_board(state))
        approved, killed = apply_red_team(approved, verdicts)
        res["red_team_killed"] = [t for t, _ in killed]
        if killed:
            notify(state, f"[Agentic] RED TEAM vetoed {len(killed)} buy(s) -- capital held as cash:\n- "
                   + "\n- ".join(f"{t}: {b[:110]}" for t, b in killed))
            _log("red team killed: " + " | ".join(t for t, _ in killed))

    # 5. execute (dry-run logs; armed places on Agentic only)
    for o in approved:
        rec = {"ts": res["ts"], "action": o.get("side"), "ticker": o.get("ticker"),
               "qty": o.get("shares") or o.get("notional"), "reason": o.get("thesis") or o.get("reason"),
               "conviction": o.get("conviction"), "lens": o.get("lens")}
        if armed:
            ex = execute_order(o, state["agentic_account"])
            ok = bool(ex.get("ok"))
            rec["status"] = "FILLED" if ok else "FAILED"
            rec["detail"] = ex.get("fill") or ex.get("error")
            if ok:
                try:
                    import iron_mind_robinhood as RH
                    RH.record_ledger_entry({"kind": "agentic_fill", **rec}, ledger_path=LEDGER_PATH)
                except Exception:
                    pass
            res["placed"].append(rec)
        else:
            ok = True   # dry-run "succeeds" for state tracking (no real order)
            rec["status"] = "DRY_RUN"
            res["placed"].append(rec)
        # Track/refresh thesis ONLY on a real ARMED fill. A FAILED order must NOT
        # create a phantom thesis (the original ADBE/ABNB bug), and a DRY_RUN
        # "fill" must not either -- weeks of dry-run cycles were ballooning
        # state["theses"] with positions that were never acquired, polluting the
        # stop-review and the brain's context (2026-06-09 audit).
        if ok and armed:
            tk_o = str(o.get("ticker", "")).upper()
            oside = str(o.get("side", "")).lower()
            if oside == "buy":
                _record_buy_thesis(state, o, ex.get("px"), today)   # thesis + unsettled + central calibration feed
            elif oside == "sell":
                _maybe_auto_wash_freeze(state, tk_o, snap, sell_px=ex.get("px"))   # loss-sell -> 31d household no-rebuy
                # Forget the thesis ONLY on a full exit. A partial TRIM leaves shares we
                # still hold -- keep the thesis so the sentinel keeps guarding them (no
                # untracked 'zombie' position).
                held_now = float((snap.get("positions") or {}).get(tk_o, {}).get("shares") or 0)
                if float(o.get("shares") or 0) >= held_now - 1e-6:
                    # FULL exit -> log the forecast-vs-outcome calibration record, then forget.
                    record_calibration(state, tk_o,
                                       state.get("theses", {}).get(tk_o) or {},
                                       (snap.get("positions") or {}).get(tk_o, {}), today)
                    state["theses"].pop(tk_o, None)
        state["decisions"].append(rec)

    state["pnl_history"].append({"ts": res["ts"], "equity": round(equity, 2), "cash": snap.get("cash")})
    state["last_cycle_ts"] = res["ts"]
    state["decisions"] = state["decisions"][-200:]
    state["pnl_history"] = state["pnl_history"][-500:]
    save_state(state)

    # Broker reconciliation -- verify our record matches reality before reporting.
    if armed:
        res["reconcile"] = reconcile_after_cycle(state, state.get("agentic_account"), res["placed"])

    # Report ACTUAL outcomes, not the brain's plan: refresh balances AFTER fills so
    # equity/cash reflect THIS cycle's trades, lead with what truly deployed, show
    # the real blocker on any failure, and frame the brain's prose as rationale.
    pre_cash = float(snap.get("cash") or 0)
    post_equity, post_cash = equity, pre_cash
    filled = [r for r in res["placed"] if r["status"] == "FILLED"]
    if armed and filled:
        snap2 = read_agentic_snapshot(state)
        if snap2.get("ok"):
            post_equity = float(snap2.get("total_equity") or post_equity)
            post_cash = float(snap2.get("cash") or post_cash)
            # Sleeve sync (2026-06-09 -- closes the open 6/8 audit gap): the
            # household/net-worth view reads Agentic share counts from
            # data/agentic_sleeve.json, and nothing updated it after fills, so
            # the book drifted after every trade. Write the broker-truth
            # positions from the post-fill snapshot. Pure data write; failure
            # never blocks the cycle.
            try:
                import iron_mind_wealth as _W
                _pos = [{"ticker": t, "shares": p.get("shares"), "avg_cost": p.get("avg_cost")}
                        for t, p in (snap2.get("positions") or {}).items()
                        if float(p.get("shares") or 0) > 0]
                _W.save_agentic_sleeve(_pos, cash=post_cash,
                                       account_number=state.get("agentic_account") or AGENTIC_ACCOUNT,
                                       synced_at=res["ts"])
                _log(f"agentic sleeve synced ({len(_pos)} positions, cash ${post_cash:,.0f})")
            except Exception as _se:
                _log(f"sleeve sync failed (household view may drift): {_se}")
    state["last_close_cash"] = post_cash       # next cycle's deposit/withdrawal detection
    state["last_close_equity"] = post_equity   # next day's daily-breaker baseline (gap-aware)
    save_state(state)
    net = pre_cash - post_cash  # >0 net into the market, <0 raised cash
    n_fail = len([r for r in res["placed"] if r["status"] == "FAILED"])

    tag = "ARMED" if armed else "DRY-RUN"
    head = f"[Agentic {tag}] cycle done. Equity ${post_equity:,.0f}, cash ${post_cash:,.0f}."
    if armed and filled:
        flow = f"deployed ${net:,.0f}" if net > 1 else (f"raised ${-net:,.0f} cash" if net < -1 else "rebalanced")
        head += f" {len(filled)} filled ({flow})" + (f", {n_fail} failed" if n_fail else "") + "."
    lines = [head]
    for r in res["placed"]:
        if r["status"] == "FAILED":
            lines.append(f"  FAILED: {r['action'].upper()} {r['ticker']} -- {str(r.get('detail',''))[:100]}")
        else:
            lens = f" <{r['lens']}>" if r.get("lens") else ""
            lines.append(f"  {r['status']}: {r['action'].upper()} {r['ticker']}{lens} ({r.get('conviction','')}) -- {str(r.get('reason',''))[:80]}")
    if proposal.get("commentary"):
        lines.append(f"  rationale: {proposal['commentary']}")
    notify(state, "\n".join(lines))
    return res


# ============================================================================
# CHAT-STAGED TRADES (one mind, two keys) -- the walk-talk path.
# The chat half of the brain STAGES a batch through the FULL deterministic
# chain; only the operator's typed /execute_trade command fires it. The LLM
# can never complete the loop alone, and execution re-validates everything
# against a FRESH snapshot (prices moved during the walk).
# ============================================================================
STAGED_TTL_MIN = 240   # 4h (was 45 — too short for the operator's real cadence: stage,
                       # step away, come back, "execute" -> "expired, re-stage" dance,
                       # 6/26 $72 DECK saga). Execution RE-PRICES live + re-validates every
                       # gate, so a longer window never risks a stale-price fill; and an
                       # explicit 'execute' past even this window now self-heals (below).


def stage_chat_trade(orders):
    """Validate + stage ONE batch of orders from the chat brain. Same gates as
    the autonomous cycle: account wall, validate_sandbox (caps/cash/GFV/panic),
    quality floor. Returns the verdict + staging id; never places anything."""
    if not isinstance(orders, list) or not orders:
        return {"ok": False, "error": "orders must be a non-empty list of order dicts"}
    if len(orders) > MAX_ORDERS_PER_CYCLE:
        return {"ok": False, "error": f"max {MAX_ORDERS_PER_CYCLE} orders per staged batch"}
    if _cycle_inflight():
        return {"ok": False, "error": "a trading cycle is mid-flight -- stage again in a minute"}
    state = load_state()
    snap = read_agentic_snapshot(state)
    if not snap.get("ok"):
        return {"ok": False, "error": f"cannot read Agentic snapshot: {snap.get('error')}"}
    acct = str(snap.get("account_number") or "").strip()
    if acct and acct != AGENTIC_ACCOUNT:
        return {"ok": False, "error": f"account wall: snapshot read {acct}, not {AGENTIC_ACCOUNT}"}
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    val = validate_sandbox(orders, snap, unsettled=compute_unsettled(state, today))
    if not val["ok"]:
        return {"ok": False, "rejected": True, "violations": val["violations"],
                "note": "batch rejected whole -- fix and re-stage (reject-not-clamp, same as the cycle)"}
    approved, q_killed = quality_gate(val["approved"], equity=float(snap.get("total_equity") or 0))
    if q_killed:
        return {"ok": False, "rejected": True,
                "violations": [f"{t}: quality gate -- {r}" for t, r in q_killed],
                "note": "quality floor is non-negotiable; no staging with a blocked buy in the batch"}
    trade_id = datetime.now(PACIFIC).strftime("%H%M%S")
    state["staged_chat_trade"] = {"id": trade_id,
                                   "ts": datetime.now(PACIFIC).isoformat(),
                                   "orders": approved,
                                   "equity_at_stage": snap.get("total_equity")}
    save_state(state)
    _log(f"chat trade staged #{trade_id}: " + "; ".join(
        f"{o.get('side','?').upper()} {o.get('ticker')} {o.get('notional') or o.get('shares')}"
        for o in approved))
    return {"ok": True, "staged": True, "trade_id": trade_id,
            "orders": approved, "armed": is_armed(),
            "expires_in_min": STAGED_TTL_MIN,
            "next_step": (f"All gates passed. NOTHING is placed yet -- tell Alex plainly: "
                           f"reply 'execute' (or 'send it') to fire it (you have ~{STAGED_TTL_MIN//60}h, "
                           f"and it RE-PRICES live + re-checks every gate at execution, so no rush). "
                           f"Anything else just keeps talking, and 'cancel it' drops the stage. His "
                           f"reply is matched in CODE, not by you -- never claim it executed.")}


def cancel_staged_trade():
    state = load_state()
    staged = state.pop("staged_chat_trade", None)
    save_state(state)
    return {"ok": True, "cancelled": bool(staged),
            "trade_id": (staged or {}).get("id")}


# Serializes staged-batch execution so two concurrent consent messages ("execute"
# then "send it", or a fast double-tap) can NEVER both run the batch. Both consent
# calls run in telegram handler threads of THIS one process, so an in-process lock
# fully closes the double-order window: the second caller waits, then finds the
# batch already executed/cleared and refuses (2026-06-15 red-team: a real live
# double-order on the armed sandbox from ordinary operator behavior).
_STAGED_EXEC_LOCK = threading.Lock()


def execute_staged_trade(trade_id):
    """Operator-command-only execution of a staged batch. Serialized (see
    _STAGED_EXEC_LOCK) so a duplicate consent can't double-fire it."""
    with _STAGED_EXEC_LOCK:
        return _execute_staged_trade_locked(trade_id)


def _execute_staged_trade_locked(trade_id):
    """Re-validates EVERY gate against a fresh snapshot, then runs the cycle's
    exact execution path (marketable limits, thesis record, GFV marks, ledger,
    sleeve sync). MUST be called under _STAGED_EXEC_LOCK."""
    if _cycle_inflight():
        return {"ok": False, "error": "trading cycle mid-flight -- retry in a minute (state-write safety)"}
    state = load_state()
    staged = state.get("staged_chat_trade") or {}
    if not staged:
        return {"ok": False, "error": "nothing staged"}
    if str(trade_id).strip() != str(staged.get("id")):
        return {"ok": False, "error": f"id mismatch: staged batch is #{staged.get('id')}"}
    try:
        age_min = (datetime.now(PACIFIC)
                   - datetime.fromisoformat(staged["ts"])).total_seconds() / 60
    except Exception:
        age_min = 1e9
    if age_min > STAGED_TTL_MIN:
        # Hard-expire genuinely stale intent (a days-old stage must NOT fire on a generic
        # 'execute' — intent-staleness guard, test_staged_batch_expires). The window is now
        # 240min (was 45) so the real operator cadence (stage, step away, come back ~hour
        # later) no longer hits this — that was the 6/26 $72 DECK "expired, re-stage" pain.
        state.pop("staged_chat_trade", None)
        save_state(state)
        return {"ok": False, "error": f"staged batch expired ({age_min:.0f} min old, TTL "
                f"{STAGED_TTL_MIN}min) -- say the ticker again to re-stage at live prices"}
    if not market_open_now():
        return {"ok": False, "error": "market closed -- staged batch held; execute during regular hours"}
    snap = read_agentic_snapshot(state)
    if not snap.get("ok"):
        return {"ok": False, "error": f"snapshot failed: {snap.get('error')}"}
    acct = str(snap.get("account_number") or "").strip()
    if acct and acct != AGENTIC_ACCOUNT:
        return {"ok": False, "error": f"account wall: {acct} != {AGENTIC_ACCOUNT} -- REFUSED"}
    cb = circuit_breakers(state, snap)
    if cb["kill"]:
        return {"ok": False, "error": "KILL breaker active: " + "; ".join(cb["reasons"])}
    orders = staged["orders"]
    if not cb["buys_allowed"] and any(str(o.get("side", "")).lower() == "buy" for o in orders):
        # NEVER silently execute a SUBSET of a chat-staged batch (2026-06-11
        # stress round 4): Alex consented to the WHOLE plan (e.g. sell X to
        # fund buy Y) -- stripping the buys and firing the sells alone is a
        # different trade he never approved. All-or-nothing; he can re-stage
        # the sells by themselves in one message if that's what he wants.
        return {"ok": False, "error": "trading halted (circuit breaker): buys are blocked and this "
                "batch contains buys. Refusing to execute a PARTIAL batch you didn't approve -- "
                "re-stage the sells alone if you want them to go now."}
    today = datetime.now(EASTERN).strftime("%Y-%m-%d")
    val = validate_sandbox(orders, snap, unsettled=compute_unsettled(state, today))
    if not val["ok"]:
        return {"ok": False, "error": "re-validation failed at execution time (prices/cash moved)",
                "violations": val["violations"]}
    approved, q_killed = quality_gate(val["approved"], equity=float(snap.get("total_equity") or 0))
    if q_killed:
        return {"ok": False, "error": "quality gate blocked at execution time",
                "violations": [f"{t}: {r}" for t, r in q_killed]}
    armed = is_armed()
    placed = []
    for o in approved:
        tk_o = str(o.get("ticker", "")).upper()
        oside = str(o.get("side", "")).lower()
        rec = {"ts": datetime.now(PACIFIC).isoformat(), "action": oside, "ticker": tk_o,
               "qty": o.get("shares") or o.get("notional"),
               "reason": (o.get("thesis") or o.get("reason") or "") + " [chat-staged, operator-executed]",
               "conviction": o.get("conviction"), "lens": o.get("lens")}
        if not armed:
            rec["status"] = "DRY_RUN"
            placed.append(rec)
            continue
        ex = execute_order(o, state.get("agentic_account") or AGENTIC_ACCOUNT)
        ok = bool(ex.get("ok"))
        rec["status"] = "FILLED" if ok else "FAILED"
        rec["detail"] = ex.get("fill") or ex.get("error")
        placed.append(rec)
        if ok:
            try:
                import iron_mind_robinhood as RH
                RH.record_ledger_entry({"kind": "agentic_fill", **rec}, ledger_path=LEDGER_PATH)
            except Exception:
                pass
            if oside == "buy":
                _record_buy_thesis(state, o, ex.get("px"), today)   # thesis + unsettled + central calibration feed
            elif oside == "sell":
                _maybe_auto_wash_freeze(state, tk_o, snap, sell_px=ex.get("px"))
                held_now = float((snap.get("positions") or {}).get(tk_o, {}).get("shares") or 0)
                if float(o.get("shares") or 0) >= held_now - 1e-6:
                    record_calibration(state, tk_o, state.get("theses", {}).get(tk_o) or {},
                                       (snap.get("positions") or {}).get(tk_o, {}), today)
                    state["theses"].pop(tk_o, None)
        state.setdefault("decisions", []).append(rec)
    state.pop("staged_chat_trade", None)
    state["decisions"] = state.get("decisions", [])[-200:]
    save_state(state)
    fills = [r for r in placed if r["status"] == "FILLED"]
    if armed and fills:
        snap2 = read_agentic_snapshot(state)
        if snap2.get("ok"):
            try:
                import iron_mind_wealth as _W
                _pos = [{"ticker": t, "shares": p.get("shares"), "avg_cost": p.get("avg_cost")}
                        for t, p in (snap2.get("positions") or {}).items()
                        if float(p.get("shares") or 0) > 0]
                _W.save_agentic_sleeve(_pos, cash=float(snap2.get("cash") or 0),
                                       account_number=state.get("agentic_account") or AGENTIC_ACCOUNT,
                                       synced_at=datetime.now(PACIFIC).isoformat())
            except Exception as _se:
                _log(f"sleeve sync failed after chat trade: {_se}")
    tagline = "ARMED" if armed else "DRY-RUN (set IRON_MIND_AGENTIC_ARMED=1 to go live)"
    notify(state, f"[Agentic {tagline}] chat-staged trade #{trade_id} executed by operator command:\n- "
           + "\n- ".join(f"{r['status']}: {r['action'].upper()} {r['ticker']} ({r['qty']})" for r in placed))
    _log(f"chat trade #{trade_id} executed: {len(fills)} filled, {len(placed)-len(fills)} other")
    return {"ok": True, "trade_id": trade_id, "armed": armed, "placed": placed}


def _load_position_triggers():
    """Gather every held position's exit triggers from the thesis stores.
    Returns {ticker: {one_line, sell_rule, kill_triggers[], exit_anchor}}."""
    out = {}
    # thesis.json (human-written theses + sell_rule)
    try:
        th = json.loads((DATA_DIR / "thesis.json").read_text(encoding="utf-8"))
        for tk, t in th.items():
            if tk.startswith("_") or not isinstance(t, dict):
                continue
            out[tk.upper()] = {"one_line": t.get("one_line"), "sell_rule": t.get("sell_rule"),
                               "kill_triggers": [], "exit_anchor": t.get("hold_horizon")}
    except Exception:
        pass
    # holdings/*.json (compounder engine kill_triggers)
    try:
        for f in (DATA_DIR / "holdings").glob("*.json"):
            try:
                h = json.loads(f.read_text(encoding="utf-8"))
                tk = str(h.get("ticker", f.stem)).upper()
                row = out.setdefault(tk, {"one_line": None, "sell_rule": None, "kill_triggers": [], "exit_anchor": None})
                row["kill_triggers"] = h.get("kill_triggers") or row["kill_triggers"]
                row["one_line"] = row["one_line"] or h.get("entry_thesis")
                row["exit_anchor"] = row["exit_anchor"] or h.get("exit_anchor")
            except Exception:
                continue
    except Exception:
        pass
    return {k: v for k, v in out.items() if (v.get("sell_rule") or v.get("kill_triggers"))}


def run_trigger_sentinel():
    """Mutex-wrapped (see _acquire_state_writer): waits out a running cycle so its
    load->mutate->save can't clobber the cycle's theses, then runs the watch."""
    if not _acquire_state_writer("sentinel", wait_sec=330):
        _log("sentinel skipped -- state-writer slot stayed busy past the wait")
        return {"ok": False, "skipped": "state-writer busy"}
    try:
        return _run_trigger_sentinel_inner()
    finally:
        _release_state_writer()


def _run_trigger_sentinel_inner():
    """Proactive thesis-trigger surveillance for the MAIN portfolio. For every
    position with logged exit triggers, research live data + news and judge which
    triggers have FIRED. Alert Alex on any fire (and shout when >=2 fire on one
    name = the sell rule). Read-only -- it never trades, only watches + warns.
    This is what makes the thesis self-enforcing instead of memory-dependent."""
    state = load_state()
    triggers = _load_position_triggers()
    if not triggers:
        _log("trigger sentinel: no positions with logged triggers")
        return {"ok": True, "checked": 0}
    payload = json.dumps(triggers)[:5000]
    prompt = (
        "You are Apollo's THESIS-TRIGGER SENTINEL guarding Alex's main portfolio. Below are his positions "
        "and their logged EXIT TRIGGERS. Using live tools + web/news research THIS turn, judge for EACH "
        "position whether any trigger has actually FIRED -- be strict, require real evidence, do not cry wolf "
        "on noise. Every claim traces to a source this turn; never fabricate.\n"
        "DATA-AGE DISCIPLINE: never judge a fundamentals trigger (ROIC/margin/growth decay) on a surface "
        "flagged stale=true -- use its live_snapshot override if present, otherwise report 'data stale, "
        "cannot judge' for that trigger instead of a verdict (the MU failure class: a 33-month-old number "
        "read as current).\n\n"
        f"POSITIONS + TRIGGERS:\n{payload}\n\n"
        "Output ONLY this JSON:\n"
        '{\"alerts\":[{\"ticker\":\"X\",\"fired\":[\"trigger text\"],\"count\":<n>,\"evidence\":\"sourced\",'
        '\"verdict\":\"hold|watch|trim|sell\",\"action\":\"what Alex should consider\"}],'
        '\"summary\":\"one line; empty alerts is the common, good answer\"}\n'
        "Only include a ticker in alerts if >=1 trigger genuinely fired. No fires = empty alerts [].")
    allowed = NATIVE + IRONMIND_TOOLS + RH_READ_TOOLS
    txt = _run_claude(prompt, allowed, disallowed=RH_TRADE_DENY, timeout=480)
    data = _extract_json(txt) or {}
    alerts = data.get("alerts") or []
    state.setdefault("trigger_checks", [])
    state["trigger_checks"].append({"ts": datetime.now(PACIFIC).isoformat(),
                                    "n_alerts": len(alerts), "summary": data.get("summary")})
    state["trigger_checks"] = state["trigger_checks"][-90:]
    save_state(state)
    if alerts:
        lines = ["[Thesis Sentinel] EXIT TRIGGERS FIRED -- review:"]
        for a in alerts:
            sev = "!! SELL-RULE (2+)" if (a.get("count", 0) >= 2) else "watch"
            lines.append(f"\n{a.get('ticker')} [{sev}] verdict={a.get('verdict')}")
            for t in (a.get("fired") or []):
                lines.append(f"  - fired: {t}")
            if a.get("evidence"):
                lines.append(f"  evidence: {str(a['evidence'])[:200]}")
            if a.get("action"):
                lines.append(f"  -> {a['action']}")
        notify(state, "\n".join(lines))
        _log(f"trigger sentinel: {len(alerts)} alert(s) sent")
    else:
        _log(f"trigger sentinel: all clear ({len(triggers)} positions checked) -- {data.get('summary','')}")
    return {"ok": True, "checked": len(triggers), "alerts": len(alerts)}


# ============================================================================
# PERFORMANCE SCORECARD -- the honest elite test: are we beating the index?
# ============================================================================
def _read_benchmarks():
    """Live SPY + QQQ prices (the bar the trader must beat). {SPY:px,QQQ:px} or {}."""
    txt = _run_claude(
        'Call get_equity_quotes for ["SPY","QQQ"]. Return ONLY JSON: '
        '{"SPY":<last_trade_price>,"QQQ":<last_trade_price>} as plain numbers, nothing else.',
        ["mcp__robinhood-trading__get_equity_quotes"], timeout=90)
    d = _extract_json(txt)
    out = {}
    if isinstance(d, dict):
        for k in ("SPY", "QQQ"):
            try:
                v = float(d.get(k))
                if v > 0:
                    out[k] = v
            except (TypeError, ValueError):
                pass
    return out


def compute_scorecard(state, equity, benchmarks=None):
    """Since-inception return of the Agentic account vs SPY/QQQ. Returns None until
    a benchmark baseline exists. This is the number that decides 'elite' -- alpha
    over a dumb index, after the fact, no narrative."""
    base = state.get("benchmark_baseline") or {}
    base_eq = float(base.get("equity") or 0)
    if base_eq <= 0 or equity <= 0:   # fail-closed: a withdrawal could push the baseline <=0
        return None
    bm = benchmarks if benchmarks is not None else _read_benchmarks()
    sc = {"trader_ret": round(100 * (equity / base_eq - 1), 2)}
    try:
        d0 = datetime.strptime(base.get("date"), "%Y-%m-%d")
        sc["days"] = max(1, (datetime.now(EASTERN).replace(tzinfo=None) - d0).days)
    except Exception:
        sc["days"] = None
    for sym, key in (("SPY", "spy"), ("QQQ", "qqq")):
        b0, b1 = float(base.get(key) or 0), float((bm or {}).get(sym) or 0)
        if b0 and b1:
            sc[f"{key}_ret"] = round(100 * (b1 / b0 - 1), 2)
            sc[f"alpha_{key}"] = round(sc["trader_ret"] - sc[f"{key}_ret"], 2)
    return sc


def _scorecard_line(sc):
    if not sc:
        return "Scorecard: baseline still initializing."
    p = [f"Since inception ({sc.get('days','?')}d): Agentic {sc['trader_ret']:+.2f}%"]
    if "spy_ret" in sc:
        p.append(f"SPY {sc['spy_ret']:+.2f}% (alpha {sc['alpha_spy']:+.2f})")
    if "qqq_ret" in sc:
        p.append(f"QQQ {sc['qqq_ret']:+.2f}% (alpha {sc['alpha_qqq']:+.2f})")
    return " | ".join(p)


def run_weekly_review():
    """Mutex-wrapped: waits out a running cycle before its state writes."""
    if not _acquire_state_writer("weekly", wait_sec=330):
        _log("weekly review skipped -- state-writer slot stayed busy past the wait")
        return {"ok": False, "skipped": "state-writer busy"}
    try:
        return _run_weekly_review_inner()
    finally:
        _release_state_writer()


def _run_weekly_review_inner():
    """Weekly report card + post-trade SELF-REVIEW. Reports the honest scorecard vs
    SPY/QQQ, then has the brain grade its OWN recent decisions against the doctrine
    (what worked, what didn't, what to do differently) and logs the lessons. This is
    the improvement loop top desks run -- accountability + learning, not narrative."""
    state = load_state()
    snap = read_agentic_snapshot(state)
    equity = float(snap.get("total_equity") or 0) if snap.get("ok") else 0
    sc = compute_scorecard(state, equity)
    cal = compute_calibration(state)
    recent = json.dumps(state.get("decisions", [])[-30:], default=str)[:4000]
    prompt = (
        f"=== SYSTEM ===\n{TRADER_MANDATE}\n\n=== YOUR RECORD ===\nScorecard: {_scorecard_line(sc)}\n"
        f"{_calibration_line(cal)}\n"
        f"Your last decisions (most recent 30): {recent}\n\n=== SELF-REVIEW TASK ===\n"
        "Grade your OWN trading against the doctrine this week. Be brutally honest -- no ego, this is how you "
        "get better. Identify: what worked and WHY (process, not luck); what didn't and which LAW you slipped "
        "on; any position now violating the 20-yr-moat / asymmetry test that should go; and ONE concrete "
        "adjustment for next week. If you are TRAILING the index, say so plainly and what edge justifies not "
        "just holding the index. Output ONLY JSON:\n"
        '{\"grade\":\"A-F\",\"worked\":\"..\",\"missed\":\"..\",\"fix\":\"one concrete change\",'
        '\"beating_index\":true|false,\"note\":\"one honest line\"}')
    allowed = NATIVE + IRONMIND_TOOLS + RH_READ_TOOLS
    rev = _extract_json(_run_claude(prompt, allowed, disallowed=RH_TRADE_DENY, timeout=480)) or {}
    state.setdefault("weekly_reviews", []).append(
        {"ts": datetime.now(PACIFIC).isoformat(), "scorecard": sc, "review": rev})
    state["weekly_reviews"] = state["weekly_reviews"][-52:]
    state["last_weekly_review"] = datetime.now(EASTERN).strftime("%Y-%W")
    save_state(state)
    lines = ["[Iron Mind -- Weekly Report Card]", _scorecard_line(sc), _calibration_line(cal)]
    if rev:
        lines += [f"\nSelf-grade: {rev.get('grade','?')}  (beating index: {rev.get('beating_index')})",
                  f"Worked: {str(rev.get('worked',''))[:200]}",
                  f"Missed: {str(rev.get('missed',''))[:200]}",
                  f"Next-week fix: {str(rev.get('fix',''))[:200]}"]
        if rev.get("note"):
            lines.append(f"\n{rev['note']}")
    notify(state, "\n".join(lines))
    _log(f"weekly review sent. grade={rev.get('grade')} alpha_spy={(sc or {}).get('alpha_spy')}")
    return {"ok": True, "scorecard": sc, "grade": rev.get("grade")}


# Iron Mind MANAGES these but never trades them (agentic_allowed=false). It advises;
# Alex executes. Tax character matters to the advice.
ADVISOR_ACCOUNTS = {"Individual (TAXABLE)": "5QV64666", "Roth IRA (TAX-FREE)": "841606585"}


def run_advisor_cycle():
    """Mutex-wrapped: waits out a running cycle before its state writes."""
    if not _acquire_state_writer("advisor", wait_sec=330):
        _log("advisor skipped -- state-writer slot stayed busy past the wait")
        return {"ok": False, "skipped": "state-writer busy"}
    try:
        return _run_advisor_cycle_inner()
    finally:
        _release_state_writer()


def _run_advisor_cycle_inner():
    """ADVISORY brain for Alex's non-Agentic accounts (Individual + Roth). Iron Mind
    manages them with the full doctrine but CANNOT trade them (walled off) -- it
    MESSAGES Alex when to buy/sell/trim, account-aware and tax-aware; he executes.
    Read-only. Silent unless there is a genuinely actionable, high-conviction move."""
    state = load_state()
    house = _household_summary(get_household(state))[:2500]
    prompt = (
        f"=== SYSTEM ===\n{TRADER_MANDATE}\n\n=== HOUSEHOLD ===\n{house}\n\n=== ADVISORY TASK ===\n"
        "You MANAGE Alex's non-Agentic Robinhood accounts in ADVISORY mode -- you do NOT place orders here "
        "(they are walled off); you tell Alex WHEN to act and he executes manually. Accounts (name -> number): "
        f"{json.dumps(ADVISOR_ACCOUNTS)}.\n"
        "For EACH account: call get_equity_positions and get_portfolio for its number, then with live tools + "
        "web/news research assess every holding AND the best opportunities under the FULL doctrine -- "
        "survive-first, asymmetry, UNDISRUPTABLE 20-year moats (law 6/11), cut broken theses (law 5), be a pig "
        "on intact winners (law 4), complement the household concentration. Recommend ONLY genuinely "
        "actionable, high-conviction moves; most days the right answer is NOTHING -- never invent a trade.\n"
        "BE TAX-AWARE: the Roth is tax-free -> the right place to rotate / take gains / be active. The "
        "Individual is TAXABLE -> weigh the capital-gains cost before ANY sell, favor long-term holds, and do "
        "not trigger a tax bill for a marginal move (a held winner with an intact thesis stays -- law 4/6).\n"
        "LAW 14 v2 ROUTING (standing, operator-ratified, FULL-BOOK at free liquidity events): the household "
        "block shows SILICON-CHAIN EXPOSURE vs the 40% line. While ABOVE it: (1) every NEW-dollar buy favors "
        "an elite (>=85) non-chain compounder (demand-side AI, payments rails, healthcare, platforms); chain "
        "names are HOLD, not add, unless decisively superior. (2) ROTH: recommend ACTIVE rotation of chain "
        "positions toward elite non-chain NOW -- rotation there is tax-free, leaving it to drift is "
        "unforced sloppiness. ROTATION SOURCE DISCIPLINE (Law 14 rule 8, 2026-06-11): the source is always "
        "the WEAKEST-graded NON-KEYSTONE chain holding. KEYSTONE CONVICTION HOLDS are EXEMPT from rotation "
        "ENTIRELY: Alex's stated highest-conviction names (currently NVDA + TSM, 2026-06-18) and the single "
        "TOP-graded holding are NEVER a rotation source and are NEVER sold/trimmed for concentration, redundancy, "
        "or failure-mode cosmetics -- concentration in a keystone is DELIBERATE and accepted (Law 4). Their ONLY "
        "exit is a genuine THESIS BREAK (Law 13: grade cratering, a veto firing, the moat cracking in the "
        "numbers); a low-but-INTACT grade (e.g. TSM B+, dragged by the very capex that builds the monopoly) is "
        "NOT a break and is NOT a sell. New dollars route non-chain around all of it instead. (3) Any Law-13/kill-trigger EXIT from a chain name: the recycle recommendation "
        "is non-chain. (4) Chain positions BELOW basis: recommend harvest + non-chain redeploy (never "
        "wash-sale back). (5) TAXABLE intact winners: NEVER recommend selling to rebalance -- the 37-54% "
        "toll is the math that loses; Law 12 outranks paper weights.\n"
        "Output ONLY JSON:\n"
        '{\"recs\":[{\"account\":\"Individual|Roth\",\"action\":\"buy|sell|trim\",\"ticker\":\"X\",'
        '\"size\":\"$ / shares / %\",\"reason\":\"thesis or which trigger fired (sourced)\",'
        '\"urgency\":\"low|med|high\"}],\"summary\":\"one line\"}\n'
        "Empty recs [] is the common, correct answer. Never fabricate a number.")
    allowed = NATIVE + IRONMIND_TOOLS + RH_READ_TOOLS
    txt = _run_claude(prompt, allowed, disallowed=RH_TRADE_DENY, timeout=600)
    data = _extract_json(txt) or {}
    recs = [r for r in (data.get("recs") or []) if r.get("ticker") and r.get("action")]
    state.setdefault("advisor_runs", []).append(
        {"ts": datetime.now(PACIFIC).isoformat(), "n": len(recs), "summary": data.get("summary")})
    state["advisor_runs"] = state["advisor_runs"][-90:]
    state["last_advisor_date"] = datetime.now(EASTERN).strftime("%Y-%m-%d")
    save_state(state)
    if recs:
        rank = {"high": 0, "med": 1, "low": 2}
        lines = ["[Iron Mind -- Account Advisory] You execute these (I don't trade these accounts):"]
        for r in sorted(recs, key=lambda x: rank.get(str(x.get("urgency", "")).lower(), 3)):
            lines.append(f"\n* {str(r['action']).upper()} {str(r['ticker']).upper()} -- {r.get('account','')} "
                         f"[{r.get('urgency','')}]  size: {r.get('size','--')}")
            lines.append(f"   {str(r.get('reason',''))[:240]}")
        if data.get("summary"):
            lines.append(f"\n{data['summary']}")
        notify(state, "\n".join(lines))
        _log(f"advisor: {len(recs)} rec(s) sent")
    else:
        _log(f"advisor: no action ({data.get('summary','')})")
    return {"ok": True, "recs": len(recs)}


def _maybe_run_advisor():
    """Once-daily account advisory, fired by the loop after the market has settled."""
    try:
        st = load_state()
        today = datetime.now(EASTERN).strftime("%Y-%m-%d")
        if st.get("last_advisor_date") != today and datetime.now(EASTERN).hour >= 10:
            run_advisor_cycle()
    except Exception as e:
        _log(f"advisor skipped: {e}")


def _maybe_run_weekly():
    """Weekly report card + self-review, fired Friday after the close (once/week)."""
    try:
        st = load_state()
        now = datetime.now(EASTERN)
        wk = now.strftime("%Y-%W")
        if st.get("last_weekly_review") != wk and now.weekday() == 4 and now.hour >= 16:
            run_weekly_review()
    except Exception as e:
        _log(f"weekly review skipped: {e}")


def _heartbeat():
    """Stamp liveness so a dead process is visible (a SPOF on Alex's PC)."""
    try:
        st = load_state()
        st["heartbeat_ts"] = datetime.now(PACIFIC).isoformat()
        save_state(st)
    except Exception:
        pass


def print_status():
    s = load_state()
    print(json.dumps({
        "mode": s["mode"], "armed": is_armed(), "halted": s["halted"], "halt_reason": s["halt_reason"],
        "agentic_account": s["agentic_account"], "funded_baseline": s["funded_baseline"],
        "high_water": s["high_water"], "open_theses": list(s["theses"].keys()),
        "decisions": len(s["decisions"]), "last_cycle": s["last_cycle_ts"],
    }, indent=2, default=str))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "arm-check":
        print("ARMED (LIVE)" if is_armed() else "DRY-RUN (safe, places nothing)")
    elif cmd == "status":
        print_status()
    elif cmd == "cycle":
        print(json.dumps(run_cycle(force="--force" in sys.argv), indent=2, default=str))
    elif cmd == "triggers":
        print(json.dumps(run_trigger_sentinel(), indent=2, default=str))
    elif cmd == "advise":
        print(json.dumps(run_advisor_cycle(), indent=2, default=str))
    elif cmd == "scorecard":
        s = load_state()
        snap = read_agentic_snapshot(s)
        eq = float(snap.get("total_equity") or 0) if snap.get("ok") else 0
        print(_scorecard_line(compute_scorecard(s, eq)))
    elif cmd == "review":
        print(json.dumps(run_weekly_review(), indent=2, default=str))
    elif cmd == "loop":
        _log(f"loop start. armed={is_armed()}. polling market hours...")
        consec_err = 0
        while True:
            try:
                if market_open_now():
                    run_cycle()                 # autonomous: Agentic account
                    _maybe_run_advisor()        # advisory: Individual + Roth (messages Alex, once/day)
                    _maybe_run_weekly()         # weekly report card + self-review (Fri after close)
                    _heartbeat()                # stamp ONLY after a cycle COMPLETES -- a crash-loop
                    consec_err = 0              # must NOT keep the watchdog blind
                    time.sleep(30 * 60)
                else:
                    _heartbeat()                # closed: stamp so the watchdog sees we're alive + idle
                    consec_err = 0
                    time.sleep(10 * 60)
            except Exception as e:
                # Deliberately NO heartbeat here -- a crash-loop must look dead to the
                # watchdog. But don't be SILENT about it either: on the 3rd consecutive
                # error, tell Alex directly with the actual exception (the watchdog only
                # knows "stale", not WHY).
                consec_err += 1
                _log(f"loop error (continuing, #{consec_err}): {e}")
                if consec_err == 3:
                    try:
                        notify(load_state(), f"[Agentic] ⚠ trader loop has errored {consec_err}x in a row "
                               f"(latest: {str(e)[:200]}). Heartbeat is going stale; if this keeps up, "
                               "`pm2 restart iron-mind-trader` after checking the log.")
                    except Exception:
                        pass
                time.sleep(5 * 60)
    else:
        print(f"unknown command: {cmd}")


if __name__ == "__main__":
    main()
