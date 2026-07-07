"""
Iron Mind v6.0 — Phase 2A.10 L5 SYSTEM-LEVEL AUTONOMY

Pattern-based safety stack that replaces the 30/day shell_exec quota with
full PowerShell capability for safe + scoped operations. Destructive
patterns require human approval via /approve_shell. Every command is
audited to data/shell_audit.jsonl (append-only).

Flow:
    execute_safe(cmd, ...) ->
        EmergencyStop.check         -> block if data/shell_halt exists
        PatternMatcher.classify     -> GREEN | YELLOW | RED
        PathScoper.check_path       -> RED upgrade if writes outside scope
        NetworkGuard.scan           -> RED upgrade if off-allowlist outbound
        TieredApproval.handle       -> execute | execute+alert | pending | block
        CommandAuditor.log_command  -> append result to shell_audit.jsonl

Levels:
    strict     GREEN run; YELLOW pending_approval; RED block
    balanced   GREEN run; YELLOW run+alert;        RED pending_approval
    aggressive GREEN+YELLOW run;                   RED pending_approval
                                                   (RED is the absolute floor)

Pending RED commands wait in data/shell_pending/<id>.json. Telegram preview
is sent via tg_send callback. /approve_shell <id> -> executes; /reject_shell
-> rejects; auto-rejects after 5 minutes.
"""
from __future__ import annotations

import os
import re
import json
import uuid
import time
import threading
import subprocess
from datetime import datetime, timedelta, timezone

# Phase 2A.26 — universal UTF-8 subprocess wrapper. Forces encoding=utf-8 /
# errors=replace + PYTHONIOENCODING/PYTHONUTF8 env so cp1252 stops crashing on
# non-ASCII shell output.
from iron_mind_subprocess_safe import run as _safe_run

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
DATA_DIR    = os.path.join(BASE_DIR, "data")
AUDIT_PATH  = os.path.join(DATA_DIR, "shell_audit.jsonl")
HALT_PATH   = os.path.join(DATA_DIR, "shell_halt")
PENDING_DIR = os.path.join(DATA_DIR, "shell_pending")
LEVEL_PATH  = os.path.join(DATA_DIR, "shell_level.json")

PENDING_TIMEOUT_SEC = 300  # 5 minutes

VALID_LEVELS = ("strict", "balanced", "aggressive", "operator_trust")

_io_lock = threading.Lock()
_tg_send = None  # injected by iron_mind_v6 at boot via configure(tg_send_fn=...)


def configure(tg_send_fn=None):
    """Wire optional Telegram callback for RED preview alerts."""
    global _tg_send
    if tg_send_fn is not None:
        _tg_send = tg_send_fn


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_autonomy_level() -> str:
    """Resolve effective level: data/shell_level.json overrides env var."""
    try:
        if os.path.exists(LEVEL_PATH):
            with open(LEVEL_PATH, "r", encoding="utf-8") as f:
                lvl = (json.load(f) or {}).get("level", "").strip().lower()
            if lvl in VALID_LEVELS:
                return lvl
    except Exception:
        pass
    lvl = (os.environ.get("SHELL_AUTONOMY_LEVEL", "strict") or "strict").strip().lower()
    return lvl if lvl in VALID_LEVELS else "strict"


def set_autonomy_level(level: str) -> dict:
    level = (level or "").strip().lower()
    if level not in VALID_LEVELS:
        return {"ok": False, "error": f"invalid level {level!r}; expected one of {VALID_LEVELS}"}
    os.makedirs(DATA_DIR, exist_ok=True)
    with _io_lock:
        with open(LEVEL_PATH, "w", encoding="utf-8") as f:
            json.dump({"level": level, "updated_at": _now_iso()}, f, indent=2)
    return {"ok": True, "level": level}


# ════════════════════════════════════════════════════════════════
# CommandAuditor — append-only audit trail
# ════════════════════════════════════════════════════════════════

class CommandAuditor:
    """Append every shell decision to data/shell_audit.jsonl. Never deleted
    by L5 itself (manual rotation only)."""

    def log_command(self, cmd, context, result, exit_code, classification):
        entry = {
            "ts": _now_iso(),
            "cmd": (cmd or "")[:2000],
            "context": context,
            "classification": classification,
            "exit_code": exit_code,
            "result": result,
        }
        os.makedirs(DATA_DIR, exist_ok=True)
        with _io_lock:
            with open(AUDIT_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry


# ════════════════════════════════════════════════════════════════
# PatternMatcher — classify GREEN | YELLOW | RED
# ════════════════════════════════════════════════════════════════

class PatternMatcher:
    """Regex-based classification.
    GREEN: read-only / introspection.
    YELLOW: in-scope mutation (file writes, git mutations, package installs).
    RED: destructive system / privilege / network-eval patterns."""

    GREEN_PATTERNS = [
        r"^(Get-|ls\b|dir\b|cat\b|type\b|Select-String|findstr|where\b|grep\b|find\b|which\b|echo\b|"
        r"git (status|log|diff|show|branch|remote|ls-remote)|"
        r"python.*-m py_compile|python -c \"import |"
        r"Test-Path|Measure-Object|Format-(Table|List)|Sort-Object|"
        r"ForEach-Object \{ \$_\.|.*Select-Object)",
    ]

    YELLOW_PATTERNS = [
        r"^(Set-Content|Add-Content|Out-File|Move-Item|Copy-Item|New-Item|"
        r"Rename-Item|mkdir\b|rm\b|cp\b|mv\b|touch\b|"
        r"git (add|commit|push|pull|fetch|checkout|merge|tag|branch -d|stash)|"
        r"pip install|pip upgrade|npm install|"
        r"python (?!-m py_compile))",
    ]

    RED_PATTERNS = [
        r"^(Remove-Item.*-Recurse.*-Force|Remove-Item.*-Force.*\bC:\\|"
        r"rm\s+-rf\s+/|format\b|diskpart|reg (delete|add)|sc\.exe (stop|delete)|"
        r"Stop-Service|Restart-Computer|Set-ItemProperty.*HKLM|"
        r"certutil.*urlcache|Invoke-Expression.*Invoke-WebRequest|"
        r"iwr.*\| iex|.*--force.*system32|net user|net localgroup|sudo\b|chown\b|chmod\b)",
    ]

    def __init__(self):
        flags = re.IGNORECASE
        self._green = [re.compile(p, flags) for p in self.GREEN_PATTERNS]
        self._yellow = [re.compile(p, flags) for p in self.YELLOW_PATTERNS]
        self._red = [re.compile(p, flags) for p in self.RED_PATTERNS]

    def classify_command(self, cmd: str) -> str:
        if not cmd or not cmd.strip():
            return "RED"  # empty/garbage -> safest
        s = cmd.strip()
        # RED takes precedence over everything else.
        for r in self._red:
            if r.search(s):
                return "RED"
        for r in self._green:
            if r.match(s):
                return "GREEN"
        for r in self._yellow:
            if r.match(s):
                return "YELLOW"
        # Unknown verbs: be conservative — treat as YELLOW so they require
        # at least an alert in balanced mode and an approval in strict mode.
        return "YELLOW"


# ════════════════════════════════════════════════════════════════
# PathScoper — confine file writes to allowlisted roots
# ════════════════════════════════════════════════════════════════

class PathScoper:
    """Allowlist of writable roots. Out-of-scope file ops upgrade to RED
    unless the command carries the literal marker `force_outside_scope=true`."""

    @staticmethod
    def _resolve(p):
        try:
            p = os.path.expandvars(os.path.expanduser(p)).lower()
            if os.name == "nt":
                return p.replace("/", "\\")
            else:
                return p.replace("\\", "/")
        except Exception:
            return (p or "").lower()

    def __init__(self):
        if os.name == "nt":
            roots = [
                r"C:\Users\alexb\IronMind",
                os.environ.get("TEMP", r"C:\Users\alexb\AppData\Local\Temp"),
                os.path.join(os.environ.get("APPDATA", r"C:\Users\alexb\AppData\Roaming"), "IronMind"),
            ]
        else:
            # macOS / Unix roots
            roots = [
                os.path.expandvars(os.path.expanduser("~/Downloads/iron-mind-private-main 2")),
                os.path.expandvars(os.path.expanduser("~/Downloads/gstack-main 2")),
                os.environ.get("TMPDIR", "/tmp"),
                os.path.expandvars(os.path.expanduser("~/.gstack")),
                os.path.expandvars(os.path.expanduser("~/.claude")),
            ]
        self._roots = [self._resolve(r) for r in roots if r]

    def check_path(self, path: str) -> bool:
        """Return True if path is inside an allowlisted root."""
        if not path:
            return False
        p = self._resolve(path)
        return any(p.startswith(r) for r in self._roots)

    # Heuristic: pull absolute paths out of command
    _PATH_RE_NT = re.compile(r"[A-Za-z]:\\(?:[^\s\"']+)")
    _PATH_RE_POSIX = re.compile(r"(?:^|[\s\"'])(/(?:[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*))")

    def scan_command(self, cmd: str) -> dict:
        """Return {'has_paths', 'all_in_scope', 'force_outside_scope'}."""
        if not cmd:
            return {"has_paths": False, "all_in_scope": True, "force_outside_scope": False}
        force = bool(re.search(r"force_outside_scope\s*=\s*true", cmd, re.IGNORECASE))
        
        if os.name == "nt":
            paths = self._PATH_RE_NT.findall(cmd)
        else:
            paths = self._PATH_RE_POSIX.findall(cmd)
            
        if not paths:
            return {"has_paths": False, "all_in_scope": True, "force_outside_scope": force}
        all_in = all(self.check_path(p) for p in paths)
        return {"has_paths": True, "all_in_scope": all_in, "force_outside_scope": force,
                "paths": paths}


# ════════════════════════════════════════════════════════════════
# NetworkGuard — outbound destination allowlist
# ════════════════════════════════════════════════════════════════

class NetworkGuard:
    """Detect outbound network calls and gate them by destination."""

    OUTBOUND_VERBS = re.compile(
        r"\b(Invoke-WebRequest|iwr|curl|wget|Invoke-RestMethod|irm|"
        r"HttpClient|System\.Net\.WebClient|DownloadString|DownloadFile)\b",
        re.IGNORECASE,
    )

    HOST_RE = re.compile(r"https?://([A-Za-z0-9_.-]+)", re.IGNORECASE)

    ALLOWLIST = (
        "github.com",
        "api.telegram.org",
        "ai.google.dev",
        "anthropic.com",
        "console.anthropic.com",
        "docs.python.org",
    )

    def is_allowlisted(self, host: str) -> bool:
        if not host:
            return False
        h = host.lower().strip()
        return any(h == a or h.endswith("." + a) for a in self.ALLOWLIST)

    def scan(self, cmd: str) -> dict:
        if not cmd or not self.OUTBOUND_VERBS.search(cmd):
            return {"is_outbound": False, "all_allowlisted": True, "hosts": []}
        hosts = self.HOST_RE.findall(cmd)
        all_ok = bool(hosts) and all(self.is_allowlisted(h) for h in hosts)
        return {"is_outbound": True, "all_allowlisted": all_ok, "hosts": hosts}


# ════════════════════════════════════════════════════════════════
# EmergencyStop — kill switch
# ════════════════════════════════════════════════════════════════

class EmergencyStop:
    """data/shell_halt flag blocks ALL shell access regardless of class."""

    @staticmethod
    def is_halted() -> bool:
        return os.path.exists(HALT_PATH)

    @staticmethod
    def halt(reason: str = "manual") -> dict:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(HALT_PATH, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now_iso(), "reason": reason}))
        return {"ok": True, "halted": True}

    @staticmethod
    def resume() -> dict:
        if os.path.exists(HALT_PATH):
            os.remove(HALT_PATH)
        return {"ok": True, "halted": False}


# ════════════════════════════════════════════════════════════════
# PreflightGate — queue RED commands for human approval
# ════════════════════════════════════════════════════════════════

class PreflightGate:
    """Persist pending RED commands; expire after PENDING_TIMEOUT_SEC."""

    def queue(self, cmd, timeout_arg, shell, classification, context) -> dict:
        os.makedirs(PENDING_DIR, exist_ok=True)
        pid = uuid.uuid4().hex[:10]
        record = {
            "id": pid,
            "ts": _now_iso(),
            "expires_at": (datetime.now(timezone.utc)
                           + timedelta(seconds=PENDING_TIMEOUT_SEC)).isoformat(timespec="seconds"),
            "cmd": cmd,
            "shell": shell,
            "timeout": timeout_arg,
            "classification": classification,
            "context": context,
            "status": "pending",
        }
        path = os.path.join(PENDING_DIR, f"{pid}.json")
        with _io_lock:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(record, f, indent=2)
        if _tg_send is not None:
            try:
                preview = (
                    f"SHELL APPROVAL REQUIRED [id={pid}]\n"
                    f"class: {classification}\n"
                    f"shell: {shell}  timeout: {timeout_arg}s\n"
                    f"cmd: {cmd[:400]}\n"
                    f"Approve: /approve_shell {pid}\n"
                    f"Reject:  /reject_shell {pid} <reason>\n"
                    f"Auto-rejects in {PENDING_TIMEOUT_SEC // 60}min."
                )
                _tg_send(preview)
            except Exception:
                pass
        return {
            "ok": False,
            "pending_approval": True,
            "id": pid,
            "classification": classification,
            "summary": f"queued for human approval (id={pid}, expires in "
                       f"{PENDING_TIMEOUT_SEC // 60}min)",
        }

    @staticmethod
    def _path(pid):
        return os.path.join(PENDING_DIR, f"{pid}.json")

    def load(self, pid):
        try:
            with open(self._path(pid), "r", encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            return None
        # Auto-reject if expired
        try:
            exp = datetime.fromisoformat(rec["expires_at"])
            if datetime.now(timezone.utc) > exp:
                rec["status"] = "expired"
                with open(self._path(pid), "w", encoding="utf-8") as f:
                    json.dump(rec, f, indent=2)
                return rec
        except Exception:
            pass
        return rec

    def reject(self, pid, reason: str = "") -> dict:
        rec = self.load(pid)
        if rec is None:
            return {"ok": False, "error": f"no pending command with id={pid}"}
        rec["status"] = "rejected"
        rec["reject_reason"] = reason or "no reason given"
        rec["resolved_at"] = _now_iso()
        with open(self._path(pid), "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2)
        CommandAuditor().log_command(
            cmd=rec.get("cmd", ""),
            context=rec.get("context"),
            result={"status": "rejected", "reason": reason},
            exit_code=None,
            classification=rec.get("classification", "RED"),
        )
        return {"ok": True, "id": pid, "status": "rejected"}

    def approve_and_execute(self, pid) -> dict:
        rec = self.load(pid)
        if rec is None:
            return {"ok": False, "error": f"no pending command with id={pid}"}
        if rec.get("status") != "pending":
            return {"ok": False, "error": f"id={pid} already {rec.get('status')}"}
        rec["status"] = "approved"
        rec["resolved_at"] = _now_iso()
        with open(self._path(pid), "w", encoding="utf-8") as f:
            json.dump(rec, f, indent=2)
        # Bypass the gate by calling _run directly with the recorded args.
        result = _run_subprocess(rec["cmd"], rec.get("timeout", 30), rec.get("shell", "powershell"))
        CommandAuditor().log_command(
            cmd=rec["cmd"],
            context=rec.get("context"),
            result=result,
            exit_code=result.get("exit_code"),
            classification=rec.get("classification", "RED"),
        )
        return result


# ════════════════════════════════════════════════════════════════
# TieredApproval — route by classification + autonomy level
# ════════════════════════════════════════════════════════════════

class TieredApproval:
    """Decide what to do with a (cmd, classification) under a level.

    strict          GREEN: execute            YELLOW: pending_approval   RED: block
    balanced        GREEN: execute            YELLOW: execute + alert    RED: pending_approval
    aggressive      GREEN+YELLOW: execute                                RED: pending_approval
    operator_trust  ALL: execute              (RED auto-runs, fully audited, halt still works)
    """

    def handle(self, cmd, classification, autonomy_level) -> str:
        lvl = (autonomy_level or "strict").lower()
        if lvl not in VALID_LEVELS:
            lvl = "strict"
        # operator_trust: everything runs — Alex has explicitly granted full autonomy.
        # Emergency stop (shell_halt) is the only override. Everything is audited.
        if lvl == "operator_trust":
            return "execute"
        if classification == "GREEN":
            return "execute"
        if classification == "YELLOW":
            if lvl == "strict":
                return "pending_approval"
            if lvl == "balanced":
                return "execute_alert"
            return "execute"  # aggressive
        # RED — never auto-runs below operator_trust
        if lvl == "strict":
            return "block"
        return "pending_approval"


# ════════════════════════════════════════════════════════════════
# Subprocess runner
# ════════════════════════════════════════════════════════════════

def _run_subprocess(command, timeout, shell):
    import shutil
    try:
        if os.name == "nt":
            if shell == "cmd":
                args = ["cmd", "/c", command]
            else:
                args = ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command]
        else:
            # macOS / Linux fallback
            sh = shutil.which("zsh") or shutil.which("bash") or "/bin/sh"
            args = [sh, "-c", command]
            
        proc = _safe_run(args, timeout=timeout)
        return {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": (proc.stdout or "")[-8000:],
            "stderr": (proc.stderr or "")[-2000:],
            "summary": f"{shell if os.name == 'nt' else os.path.basename(sh)}: {command[:80]} (exit {proc.returncode})",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {timeout}s", "command": command}
    except Exception as e:
        return {"ok": False, "error": str(e), "command": command}


# ════════════════════════════════════════════════════════════════
# Public entry point
# ════════════════════════════════════════════════════════════════

# Module-level singletons (cheap to construct but no need to rebuild every call).
_AUDITOR  = CommandAuditor()
_MATCHER  = PatternMatcher()
_SCOPER   = PathScoper()
_NET      = NetworkGuard()
_TIER     = TieredApproval()
_GATE     = PreflightGate()


def execute_safe(command: str, timeout: int = 30, shell: str = "powershell",
                 authorize: bool = False, context=None) -> dict:
    """Single entry point for all shell execution.

    Signature is compatible with the prior shell_exec(cmd, timeout, shell,
    authorize). `authorize` is accepted for backward compat but does NOT
    bypass the pattern stack — RED still routes to /approve_shell.
    """
    if not command or not command.strip():
        return {"ok": False, "error": "empty command"}

    # 1. Emergency stop — blocks everything
    if EmergencyStop.is_halted():
        out = {"ok": False, "error": "BLOCKED — data/shell_halt flag is set. Use /resume_shell.",
               "halted": True}
        _AUDITOR.log_command(command, context, out, None, "HALTED")
        return out

    # 2. Classify
    cls = _MATCHER.classify_command(command)

    level = get_autonomy_level()

    # 3. PathScoper: out-of-scope writes upgrade to RED unless force marker set
    # operator_trust bypasses path scoping — Alex has granted full access.
    scope = _SCOPER.scan_command(command)
    if (level != "operator_trust" and scope["has_paths"]
            and not scope["all_in_scope"] and not scope["force_outside_scope"]):
        if cls != "RED":
            cls = "RED"

    # 4. NetworkGuard: off-allowlist outbound upgrades to RED
    # operator_trust bypasses network gating.
    net = _NET.scan(command)
    if level != "operator_trust" and net["is_outbound"] and not net["all_allowlisted"]:
        if cls in ("GREEN", "YELLOW"):
            cls = "RED"
    decision = _TIER.handle(command, cls, level)

    if decision == "block":
        out = {"ok": False, "error": f"BLOCKED — classification={cls} not allowed in {level} mode",
               "classification": cls, "level": level}
        _AUDITOR.log_command(command, context, out, None, cls)
        return out

    if decision == "pending_approval":
        queued = _GATE.queue(command, timeout, shell, cls, context)
        _AUDITOR.log_command(command, context,
                             {"status": "pending_approval", "id": queued.get("id")},
                             None, cls)
        return queued

    # decision in {"execute", "execute_alert"} — run it
    result = _run_subprocess(command, timeout, shell)
    result["classification"] = cls
    result["level"] = level
    if decision == "execute_alert" and _tg_send is not None and level != "operator_trust":
        try:
            _tg_send(
                f"Shell auto-executed (balanced mode)\ncmd: {command[:300]}\nexit: {result.get('exit_code')}"
            )
        except Exception:
            pass
    _AUDITOR.log_command(command, context, result, result.get("exit_code"), cls)
    return result


# ════════════════════════════════════════════════════════════════
# Helpers used by /shell_audit, /approve_shell, /reject_shell, etc.
# ════════════════════════════════════════════════════════════════

def tail_audit(n: int = 20):
    """Return the last N audit entries (parsed JSON dicts)."""
    if not os.path.exists(AUDIT_PATH):
        return []
    try:
        with open(AUDIT_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return []
    out = []
    for ln in lines[-max(1, int(n)):]:
        ln = ln.strip()
        if not ln:
            continue
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def approve_pending(pid: str) -> dict:
    return _GATE.approve_and_execute(pid)


def reject_pending(pid: str, reason: str = "") -> dict:
    return _GATE.reject(pid, reason)


