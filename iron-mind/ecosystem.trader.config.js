// PM2 launcher for the autonomous Agentic trader loop.
// Use this instead of `pm2 start ... -- loop` because PM2 on Windows
// mis-parses the `-- loop` CLI arg as a second script. The args field here
// passes "loop" cleanly so the trader runs its market-hours cycle loop.
//
//   pm2 start ecosystem.trader.config.js
//   pm2 save
//
// Arming is still gated by IRON_MIND_AGENTIC_ARMED in .env (the trader reads it
// at runtime). Dry-run if that flag is absent; live if it is "1".
module.exports = {
  apps: [
    {
      name: "iron-mind-trader",
      script: "iron_mind_trader.py",
      interpreter: "C:\\Users\\alexb\\AppData\\Local\\Python\\bin\\python.exe",
      args: "loop",
      cwd: "C:\\Users\\alexb\\IronMind",
      autorestart: true,
      exp_backoff_restart_delay: 2000,
      windowsHide: true,
      // UTF-8 stdout/stderr so LLM text (em-dash, minus sign, warning glyph) never
      // trips a cp1252 'charmap' crash. Belt-and-suspenders with the in-code
      // sys.stdout.reconfigure() in iron_mind_trader.py.
      env: { PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
    },
    {
      // Isolated heartbeat watcher: texts Alex if the trader hangs/dies during
      // market hours (PM2 can't catch a hang -- only an exit). Zero LLM.
      name: "iron-mind-trader-watchdog",
      script: "iron_mind_trader_watchdog.py",
      interpreter: "C:\\Users\\alexb\\AppData\\Local\\Python\\bin\\python.exe",
      cwd: "C:\\Users\\alexb\\IronMind",
      autorestart: true,
      exp_backoff_restart_delay: 5000,
      windowsHide: true,
      env: { PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
    },
  ],
};
