# Agentic Autonomous Trading — Runbook

Iron Mind's autonomous trader (`iron_mind_trader.py`) trades the Robinhood
**Agentic sandbox account (••5833) ONLY**. Real accounts are physically
unreachable (Robinhood `agentic_allowed=false` rejects them). Design law:
**the brain proposes, deterministic code validates + executes.** The brain has
NO order tool in the decision step — it can only propose; hard code is the sole
thing that ever places an order.

## Safety architecture (all fail-safe OFF, all independent)
1. **ARM switch** — env `IRON_MIND_AGENTIC_ARMED`. Unset/anything-but-true ⇒
   DRY-RUN (proposes + logs, places NOTHING). This is the master live/safe flag.
2. **Account lock** — Agentic ••5833 only; RH rejects orders on real accounts.
3. **Risk gate** (reject-not-clamp): 60% per-name conviction ceiling (no sector
   cap — diversification caps removed 2026-06-08, commit a0b434e), no
   options/leverage/short, no overselling, 2% cash floor, ≤8 orders/cycle.
4. **Circuit breakers** — −8% daily loss pauses BUYS; **−20% total drawdown KILLS
   all trading** + alerts (off the high-water mark). Auto-halts, requires manual
   review to resume.
5. **Append-only ledger** + broker reconciliation + thesis/trigger memory.
6. **Telegram reports** on every trade, halt, and rejection (silent on no-action).

## State / control files
- `data/agentic_trader_state.json` — mode, positions, theses+triggers, decisions, P&L, high-water, halt status.
- `data/agentic_trader_ledger.jsonl` — append-only fill ledger.

---

## ARM + LAUNCH SEQUENCE (do this WITH Alex present, after funding)

**1. Fund the sandbox.** Alex, in the Robinhood app: sell VRT + CPRT + AVUV in
the Individual account, then **Account → Transfers → move the ~$23k proceeds into
the Agentic account (••5833)**. (Iron Mind has no transfer tool — this is Alex's
hands.)

**2. Confirm funding is visible:**
```
python iron_mind_trader.py status
```
Should show `agentic_account` set and (after a cycle) the funded equity.

**3. Set the report target** so it texts fills to the Iron Mind Telegram. Put
Alex's Iron Mind chat_id into the state file's `report_chat_id` (or set env
`AGENTIC_REPORT_CHAT_ID`).

**4. ARM it** — add to `C:\Users\alexb\IronMind\.env`:
```
IRON_MIND_AGENTIC_ARMED=1
```
Verify: `python iron_mind_trader.py arm-check` → should print `ARMED (LIVE)`.

**5. Launch the autonomous loop** (one trading cycle every 30 min during market
hours). Use the ecosystem config -- PM2 on Windows mis-parses `-- loop` on the
CLI, so the config file passes the `loop` arg cleanly:
```
pm2 start ecosystem.trader.config.js
pm2 save
```
It now runs autonomously and survives reboots (arm persists in `.env`).
To RESTART after a code update (e.g. loading a fix): `pm2 restart iron-mind-trader`.

**6. (Optional) kick a first cycle immediately:**
```
python iron_mind_trader.py cycle --force
```

---

## Monitoring & control
- **"How's the sandbox?"** — ask Iron Mind on Telegram; it reads the state + live account.
- **Status:** `python iron_mind_trader.py status`
- **PAUSE (instant kill-switch):** `pm2 stop iron-mind-trader` — or set
  `IRON_MIND_AGENTIC_ARMED=0` in `.env` and `pm2 restart iron-mind-trader`
  (drops to safe dry-run without stopping the loop).
- **Auto-halt:** the engine halts itself on a −20% drawdown and alerts; resuming
  requires clearing `halted` in the state file (deliberate human step).

## Graduating autonomy
Start contained (~$23k). Watch the first week of real fills. If it trades well,
increase the sandbox. The risk locks scale with the balance automatically.
