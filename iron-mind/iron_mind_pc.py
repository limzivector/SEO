"""
Iron Mind v6.0 — PC Control Tools

Phase 1: file system, shell, screenshot, click/type/key, window management.
All Gemini-driven (vision via gemini-3-flash-preview, no other model deps).

Design rules:
  - Every tool returns a dict {"ok": bool, ...}. Never raises to the dispatcher.
  - Read-only tools run unconditionally.
  - Destructive tools (write, move, delete, shell, click, type, key) require
    `authorize=True` in the call args. Without it they return a PREVIEW with
    a hint string the agent surfaces to the user for confirmation.
  - Path blocklist guards system folders. Shell allowlist guards verbs.
  - Every state-changing call writes to data/actions.jsonl (append-only).
  - Imports of pyautogui/PIL/psutil are LAZY — module loads even if those
    packages aren't installed yet, so the agent can still import this and
    surface a clear error instead of dying at import time.
"""
from __future__ import annotations

import os
import json
import shutil
import subprocess
import threading
import time
import base64
import re
from datetime import datetime
from zoneinfo import ZoneInfo

# Phase 2A.26 — universal UTF-8 subprocess wrapper. Forces encoding=utf-8 /
# errors=replace + PYTHONIOENCODING/PYTHONUTF8 env so cp1252 stops crashing on
# non-ASCII shell output (em-dashes, smart quotes, emoji, accented filenames).
from iron_mind_subprocess_safe import run as _safe_run

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
ACTIONS_LOG = os.path.join(DATA_DIR, "actions.jsonl")

# ════════════════════════════════════════════════════════════════
# SAFETY: PATH BLOCKLIST + SHELL ALLOWLIST
# ════════════════════════════════════════════════════════════════

# Paths that are NEVER touched by destructive tools (write/move/delete).
# Reads are allowed but writes are not.
_PATH_BLOCKLIST = [
    r"c:\windows",
    r"c:\program files",
    r"c:\program files (x86)",
    r"c:\programdata\microsoft",
    r"c:\$recycle.bin",
    r"c:\system volume information",
]

# Shell verbs that are read-only and run without confirmation.
_SHELL_READ_ONLY_PREFIXES = [
    "dir", "ls", "type", "cat", "where", "which",
    "echo", "get-process", "get-service", "get-childitem",
    "get-content", "test-path", "get-location", "pwd",
    "get-date", "hostname", "whoami", "ipconfig", "ping",
    "nslookup", "tracert", "netstat", "tasklist",
]

# Verbs that CAN be useful but are destructive — always require authorize=True.
# Anything not in either list is also gated as destructive.
_SHELL_DESTRUCTIVE_PREFIXES = [
    "del", "rm", "remove-item", "rmdir", "rd",
    "move", "mv", "move-item", "copy", "cp", "copy-item",
    "ren", "rename", "rename-item",
    "new-item", "mkdir", "md",
    "set-content", "add-content", "out-file",
    "stop-process", "kill", "taskkill", "start-process",
    "invoke-webrequest", "iwr", "curl", "wget",
    "reg", "schtasks", "sc",
]

def _is_path_blocked(path: str) -> bool:
    """Return True if this path falls inside a system folder we won't touch."""
    if not path: return True
    p = os.path.abspath(path).lower().replace("/", "\\")
    for bad in _PATH_BLOCKLIST:
        if p.startswith(bad):
            return True
    return False

def _shell_classify(command: str) -> str:
    """Return 'read-only', 'destructive', or 'unknown' based on the leading verb."""
    if not command: return "unknown"
    # Get the first whitespace-delimited token, lowercased
    first = command.strip().split()[0].lower() if command.strip() else ""
    # Strip PowerShell `& 'cmd'` invocations to the inner verb
    first = first.strip("&'\"")
    for verb in _SHELL_READ_ONLY_PREFIXES:
        if first == verb or first.endswith("\\" + verb):
            return "read-only"
    for verb in _SHELL_DESTRUCTIVE_PREFIXES:
        if first == verb or first.endswith("\\" + verb):
            return "destructive"
    return "unknown"

# ════════════════════════════════════════════════════════════════
# AUTHORIZATION — destructive tools must be explicitly authorized
# ════════════════════════════════════════════════════════════════

try:
    import iron_mind_perms as PERMS
except Exception:
    PERMS = None  # tools fall back to "always confirm" if perms module is missing

try:
    import iron_mind_safety as SAFETY
except Exception:
    SAFETY = None

# ════════════════════════════════════════════════════════════════
# ACTION LOG — append-only, one JSON line per state-change
# Routes through SAFETY.log_audit (V12 taxonomy) when available; falls back
# to a direct file write only if the safety module didn't import.
# ════════════════════════════════════════════════════════════════

_log_lock = threading.Lock()

# Tool name → AUDIT_EVENTS key. Tools not in this map go through log_audit
# anyway and will land in TYPO_AUDIT, which is the desired forensic signal.
_TOOL_TO_AUDIT_EVENT = {
    "fs_write": "FS_WRITE",
    "fs_move": "FS_MOVE",
    "fs_copy": "FS_COPY",
    "fs_recycle": "FS_RECYCLE",
    "shell_exec": "SHELL_EXEC",
    "click": "PC_CLICK",
    "type_text": "PC_TYPE",
    "key_press": "PC_KEY_PRESS",
}

def _log_action(tool: str, args: dict, result: dict):
    """Append a state-change to data/actions.jsonl. Used for audit + undo planning."""
    safe_args = {k: (v if not isinstance(v, str) or len(v) < 500 else v[:500] + "…")
                 for k, v in (args or {}).items()}
    ok = bool(result.get("ok", False))
    summary = result.get("summary", "")
    event = _TOOL_TO_AUDIT_EVENT.get(tool)
    if SAFETY is not None and event is not None:
        try:
            SAFETY.log_audit(event, tool=tool, args=safe_args, ok=ok, summary=summary)
            return
        except Exception:
            pass  # fall through to legacy writer
    # Legacy / fallback path — preserves audit-trail continuity if SAFETY
    # didn't import or the tool isn't yet in the taxonomy map.
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        entry = {
            "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
            "tool": tool,
            "args": safe_args,
            "ok": ok,
            "summary": summary,
        }
        with _log_lock:
            with open(ACTIONS_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass  # never let logging failure block the actual action

def _needs_auth(tool_name: str, args: dict, preview: str, risk: str = None) -> dict:
    """Decide auto vs confirm. Falls back to 'always confirm' if perms is missing
    or no risk passed (preserves original strict behavior).

    `risk` should be one of perms.RISK_LOW/MEDIUM/HIGH. Tools that don't pass
    a risk are treated as MEDIUM (the default conservative choice)."""
    if PERMS is None:
        return {
            "ok": False, "needs_confirmation": True,
            "tool": tool_name, "preview": preview,
            "instruction": f"Show preview to user. If they confirm, re-call {tool_name} with authorize=True.",
        }
    tier = risk or PERMS.RISK_MEDIUM
    g = PERMS.gate(tool_name, args, tier, preview)
    return g  # None means proceed; dict means confirm

# ════════════════════════════════════════════════════════════════
# FILE SYSTEM TOOLS
# ════════════════════════════════════════════════════════════════

def fs_list(path: str = None, pattern: str = None, recursive: bool = False, max_items: int = 200) -> dict:
    """List directory contents. Read-only, no auth needed.
    pattern: optional glob-like substring filter (case-insensitive contains).
    recursive: walks subdirectories (capped at max_items)."""
    try:
        if not path:
            path = os.path.expanduser("~")
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            return {"ok": False, "error": f"Not a directory: {path}"}
        items = []
        if recursive:
            for root, dirs, files in os.walk(path):
                for name in dirs + files:
                    if pattern and pattern.lower() not in name.lower():
                        continue
                    full = os.path.join(root, name)
                    items.append({
                        "path": full,
                        "name": name,
                        "is_dir": os.path.isdir(full),
                        "size": os.path.getsize(full) if os.path.isfile(full) else None,
                    })
                    if len(items) >= max_items:
                        return {"ok": True, "path": path, "items": items, "truncated": True}
        else:
            for name in sorted(os.listdir(path)):
                if pattern and pattern.lower() not in name.lower():
                    continue
                full = os.path.join(path, name)
                items.append({
                    "path": full,
                    "name": name,
                    "is_dir": os.path.isdir(full),
                    "size": os.path.getsize(full) if os.path.isfile(full) else None,
                })
                if len(items) >= max_items:
                    return {"ok": True, "path": path, "items": items, "truncated": True}
        return {"ok": True, "path": path, "items": items, "count": len(items)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_read(path: str, max_bytes: int = 20000) -> dict:
    """Read a text file. Read-only. Returns up to max_bytes of UTF-8 text.
    For binary files, returns base64-encoded preview of the first 4KB."""
    try:
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            return {"ok": False, "error": f"Not a file: {path}"}
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            raw = f.read(max_bytes)
        try:
            text = raw.decode("utf-8")
            return {"ok": True, "path": path, "size": size, "text": text, "truncated": size > max_bytes}
        except UnicodeDecodeError:
            return {"ok": True, "path": path, "size": size, "binary": True,
                    "preview_b64": base64.b64encode(raw[:4096]).decode("ascii")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_search(root: str, pattern: str, content_pattern: str = None, max_results: int = 50) -> dict:
    """Find files under `root` whose name contains `pattern` (case-insensitive).
    Optionally filter by `content_pattern` (regex against file content, text only).
    Read-only."""
    try:
        root = os.path.abspath(root)
        if not os.path.isdir(root):
            return {"ok": False, "error": f"Not a directory: {root}"}
        pattern_l = (pattern or "").lower()
        content_re = re.compile(content_pattern) if content_pattern else None
        hits = []
        for r, _, files in os.walk(root):
            for fn in files:
                if pattern_l and pattern_l not in fn.lower():
                    continue
                full = os.path.join(r, fn)
                if content_re:
                    try:
                        with open(full, "r", encoding="utf-8", errors="ignore") as f:
                            text = f.read(200_000)
                        if not content_re.search(text):
                            continue
                    except Exception:
                        continue
                hits.append({"path": full, "size": os.path.getsize(full)})
                if len(hits) >= max_results:
                    return {"ok": True, "matches": hits, "truncated": True}
        return {"ok": True, "matches": hits, "count": len(hits)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_stat(path: str) -> dict:
    """Get file/dir metadata. Read-only."""
    try:
        path = os.path.abspath(path)
        if not os.path.exists(path):
            return {"ok": False, "error": f"Does not exist: {path}"}
        st = os.stat(path)
        return {
            "ok": True,
            "path": path,
            "is_dir": os.path.isdir(path),
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime, PACIFIC).isoformat(timespec="seconds"),
            "ctime": datetime.fromtimestamp(st.st_ctime, PACIFIC).isoformat(timespec="seconds"),
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_write(path: str, content: str, mode: str = "overwrite", authorize: bool = False) -> dict:
    """Write content to a file. Destructive — risk tier depends on path.
    Writes to data/ are LOW (always auto). Writes elsewhere are MEDIUM."""
    try:
        path = os.path.abspath(path)
        if _is_path_blocked(path):
            return {"ok": False, "error": f"Path is in system blocklist: {path}"}
        existed = os.path.exists(path)
        preview = f"WRITE {len(content)} chars to {path} (mode={mode}, file_exists={existed})"
        risk = PERMS.classify_path_risk(path) if PERMS else "medium"
        g = _needs_auth("fs_write", {"path": path, "content": content[:200] + "…", "mode": mode, "authorize": authorize}, preview, risk=risk)
        if g: return g
        # Blast radius check
        if SAFETY:
            br = SAFETY.check_blast_radius("fs_write")
            if not br.get("ok"): return br
        # Capture prior content for undo BEFORE we overwrite
        prior_content = ""
        prior_existed = os.path.exists(path)
        if prior_existed and mode == "overwrite":
            try:
                with open(path, "rb") as f:
                    raw = f.read(1_000_000)  # cap stored undo to 1MB
                try: prior_content = raw.decode("utf-8")
                except UnicodeDecodeError: prior_content = ""
            except Exception:
                pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        flag = "w" if mode == "overwrite" else "a"
        with open(path, flag, encoding="utf-8") as f:
            f.write(content)
        result = {"ok": True, "path": path, "bytes_written": len(content.encode("utf-8")),
                  "summary": f"{mode} {len(content)} chars to {path}"}
        _log_action("fs_write", {"path": path, "mode": mode, "len": len(content)}, result)
        if SAFETY:
            SAFETY.increment_blast_radius("fs_write")
            SAFETY.record_undo("fs_write", {
                "path": path, "prior_existed": prior_existed,
                "prior_content": prior_content if mode == "overwrite" else None,
                "summary": result["summary"],
            })
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_move(src: str, dst: str, authorize: bool = False) -> dict:
    """Move/rename a file or directory. DESTRUCTIVE — requires authorize=True."""
    try:
        src = os.path.abspath(src)
        dst = os.path.abspath(dst)
        if _is_path_blocked(src) or _is_path_blocked(dst):
            return {"ok": False, "error": "Source or destination is in system blocklist"}
        if not os.path.exists(src):
            return {"ok": False, "error": f"Source does not exist: {src}"}
        preview = f"MOVE {src} -> {dst}"
        # MEDIUM: move is recoverable (we know where it went); auto in balanced/free
        g = _needs_auth("fs_move", {"src": src, "dst": dst, "authorize": authorize}, preview, risk=(PERMS.RISK_MEDIUM if PERMS else None))
        if g: return g
        if SAFETY:
            br = SAFETY.check_blast_radius("fs_move")
            if not br.get("ok"): return br
        shutil.move(src, dst)
        result = {"ok": True, "src": src, "dst": dst, "summary": f"moved {src} -> {dst}"}
        _log_action("fs_move", {"src": src, "dst": dst}, result)
        if SAFETY:
            SAFETY.increment_blast_radius("fs_move")
            SAFETY.record_undo("fs_move", {"src": src, "dst": dst, "summary": result["summary"]})
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_copy(src: str, dst: str, authorize: bool = False) -> dict:
    """Copy a file or directory. DESTRUCTIVE on dst — requires authorize=True."""
    try:
        src = os.path.abspath(src)
        dst = os.path.abspath(dst)
        if _is_path_blocked(dst):
            return {"ok": False, "error": f"Destination is in system blocklist: {dst}"}
        if not os.path.exists(src):
            return {"ok": False, "error": f"Source does not exist: {src}"}
        preview = f"COPY {src} -> {dst}"
        # COPY risk based on destination — into data/ is LOW; elsewhere MEDIUM
        risk = PERMS.classify_path_risk(dst) if PERMS else "medium"
        g = _needs_auth("fs_copy", {"src": src, "dst": dst, "authorize": authorize}, preview, risk=risk)
        if g: return g
        if SAFETY:
            br = SAFETY.check_blast_radius("fs_copy")
            if not br.get("ok"): return br
        if os.path.isdir(src):
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        result = {"ok": True, "src": src, "dst": dst, "summary": f"copied {src} -> {dst}"}
        _log_action("fs_copy", {"src": src, "dst": dst}, result)
        if SAFETY:
            SAFETY.increment_blast_radius("fs_copy")
            SAFETY.record_undo("fs_copy", {"src": src, "dst": dst, "summary": result["summary"]})
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fs_recycle(path: str, authorize: bool = False) -> dict:
    """Send a file/dir to the Windows Recycle Bin (recoverable). DESTRUCTIVE.
    Falls back to a managed quarantine folder if send2trash isn't installed."""
    try:
        path = os.path.abspath(path)
        if _is_path_blocked(path):
            return {"ok": False, "error": f"Path is in system blocklist: {path}"}
        if not os.path.exists(path):
            return {"ok": False, "error": f"Does not exist: {path}"}
        preview = f"RECYCLE {path} (recoverable from Recycle Bin)"
        # Recycle is recoverable, so MEDIUM — auto in balanced/free
        g = _needs_auth("fs_recycle", {"path": path, "authorize": authorize}, preview, risk=(PERMS.RISK_MEDIUM if PERMS else None))
        if g: return g
        try:
            from send2trash import send2trash
            send2trash(path)
            method = "recycle bin"
        except ImportError:
            quarantine = os.path.join(DATA_DIR, "quarantine", datetime.now().strftime("%Y-%m-%d_%H%M%S"))
            os.makedirs(quarantine, exist_ok=True)
            shutil.move(path, os.path.join(quarantine, os.path.basename(path)))
            method = f"quarantine ({quarantine})"
        result = {"ok": True, "path": path, "summary": f"recycled {path} via {method}"}
        _log_action("fs_recycle", {"path": path, "method": method}, result)
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# SHELL EXEC
# ════════════════════════════════════════════════════════════════

def shell_exec(command: str, timeout: int = 30, shell: str = "powershell", authorize: bool = False) -> dict:
    """Run a shell command. Read-only verbs (dir, ls, get-*, etc.) run freely.
    Anything else requires authorize=True.
    shell: 'powershell' | 'cmd'."""
    try:
        if not command or not command.strip():
            return {"ok": False, "error": "empty command"}
        kind = _shell_classify(command)
        # Trip-wires apply to ALL shell commands (including read-only) — defense in depth
        if SAFETY:
            tw = SAFETY.check_tripwires(command, scope="shell")
            if tw.get("triggered"):
                return {"ok": False, "error": f"BLOCKED by safety trip-wire: {tw['reason']}",
                        "command": command, "trip_wire": tw}
        if kind != "read-only":
            preview = f"SHELL ({shell}, classified as {kind}): {command}"
            risk = PERMS.classify_shell_risk(command) if PERMS else "medium"
            g = _needs_auth("shell_exec", {"command": command, "shell": shell, "authorize": authorize}, preview, risk=risk)
            if g: return g
            if SAFETY:
                br = SAFETY.check_blast_radius("shell_destructive")
                if not br.get("ok"): return br
                SAFETY.increment_blast_radius("shell_destructive")
        if shell == "powershell":
            args = ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", command]
        else:
            args = ["cmd", "/c", command]
        proc = _safe_run(args, timeout=timeout)
        result = {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": proc.stdout[-8000:],
            "stderr": proc.stderr[-2000:],
            "summary": f"{shell}: {command[:80]} (exit {proc.returncode})",
        }
        if kind != "read-only":
            _log_action("shell_exec", {"command": command, "shell": shell}, result)
        return result
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {timeout}s", "command": command}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# SCREEN + COMPUTER USE
# ════════════════════════════════════════════════════════════════

_SCREENSHOT_DIR = os.path.join(DATA_DIR, "screenshots")

# Vision callback registered by iron_mind_v6.py at startup.
# Signature: callable(image_b64: str, prompt: str) -> str (raw model output).
# When set, find_on_screen calls Gemini directly and returns coordinates in
# one turn instead of deferring the lookup to the next agent iteration.
_VISION_FN = None

def set_vision_fn(fn):
    """Register the vision-capable model callback. Called by iron_mind_v6 at boot."""
    global _VISION_FN
    _VISION_FN = fn

def _capture_screen_b64(region: str = None) -> tuple:
    """Internal: capture screen and return (img_size, file_path, b64).
    Used by find_on_screen and analyze_screenshot. NEVER expose b64 to the
    agent's message history — it's ~1.5MB per shot and blows up context."""
    from PIL import ImageGrab
    os.makedirs(_SCREENSHOT_DIR, exist_ok=True)
    if region and region != "full":
        x, y, w, h = [int(v) for v in region.split(",")]
        img = ImageGrab.grab(bbox=(x, y, x + w, y + h))
    else:
        img = ImageGrab.grab(all_screens=False)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    fp = os.path.join(_SCREENSHOT_DIR, f"shot_{ts}.png")
    img.save(fp, "PNG", optimize=True)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return img.size, fp, b64


def screenshot(region: str = None) -> dict:
    """Take a screenshot. Saves PNG to disk and returns ONLY metadata — no
    base64 in the response (huge images would blow up the agent context).
    To inspect what's on screen, use analyze_screenshot(prompt). To locate
    a specific UI element, use find_on_screen(query)."""
    try:
        size, fp, _b64 = _capture_screen_b64(region)
        return {
            "ok": True,
            "size": size,
            "saved_to": fp,
            "summary": f"screenshot {size[0]}x{size[1]} saved to {fp}",
            "hint": "To analyze what's on screen call analyze_screenshot(prompt). To find an element call find_on_screen(query).",
        }
    except ImportError:
        return {"ok": False, "error": "Pillow not installed. Run: pip install pillow"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def analyze_screenshot(prompt: str) -> dict:
    """Take a screenshot and ask Gemini vision a question about it. Returns
    text-only. Use for general scene description, reading text on screen,
    figuring out what app is in focus, etc.
    For pixel-precise element location use find_on_screen instead."""
    fn = _VISION_FN
    if fn is None:
        return {"ok": False, "error": "vision callback not registered (Iron Mind not fully booted?)"}
    try:
        size, fp, b64 = _capture_screen_b64()
    except ImportError:
        return {"ok": False, "error": "Pillow not installed."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    full_prompt = (
        f"Look at this screenshot of the user's desktop ({size[0]}x{size[1]}). "
        f"Answer concisely (under 200 words). Question: {prompt}"
    )
    try:
        text = fn(b64, full_prompt)
        return {
            "ok": True,
            "answer": (text or "").strip()[:4000],
            "screenshot_path": fp,
            "size": size,
            "summary": f"analyzed screenshot ({len(text or '')} chars reply)",
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def find_on_screen(query: str, gemini_vision_fn=None) -> dict:
    """Take a screenshot and ask Gemini vision to locate `query`.
    Returns coordinates of the center of the matched element.
    Uses the globally registered _VISION_FN if no override is passed.
    NEVER returns image_b64 in the response — only coordinates and metadata."""
    fn = gemini_vision_fn or _VISION_FN
    try:
        size, fp, b64 = _capture_screen_b64()
    except ImportError:
        return {"ok": False, "error": "Pillow not installed."}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    if fn is None:
        return {"ok": False, "error": "vision callback not registered (Iron Mind not fully booted?)"}
    prompt = (
        f"You are a UI grounding model. The user wants to find: {query}\n"
        f"Look at the screenshot. If you can see this element, return ONLY a "
        f"JSON object: {{\"found\": true, \"x\": <int>, \"y\": <int>, \"label\": \"<short desc>\"}}. "
        f"x,y are pixel coordinates of the element's CENTER, measured from the top-left "
        f"of the screenshot (not the screen). If you can't see it clearly, return "
        f"{{\"found\": false, \"reason\": \"<why>\"}}. JSON only, no prose."
    )
    try:
        raw = fn(b64, prompt)
        s, e = raw.find("{"), raw.rfind("}") + 1
        if s < 0:
            return {"ok": False, "error": "vision model returned no JSON", "raw": raw[:200]}
        verdict = json.loads(raw[s:e])
        if not verdict.get("found"):
            return {"ok": False, "found": False, "reason": verdict.get("reason", "")}
        return {
            "ok": True,
            "found": True,
            "x": int(verdict["x"]),
            "y": int(verdict["y"]),
            "label": verdict.get("label", ""),
            "screen_size": size,
            "screenshot_path": fp,
            "summary": f"found '{query}' at ({verdict['x']}, {verdict['y']})",
        }
    except Exception as e:
        return {"ok": False, "error": str(e)}


def click(x: int, y: int, button: str = "left", double: bool = False, authorize: bool = False) -> dict:
    """Click at screen coordinates. MEDIUM risk."""
    preview = f"{'DOUBLE-' if double else ''}{button.upper()}-CLICK at ({x}, {y})"
    g = _needs_auth("click", {"x": x, "y": y, "button": button, "double": double, "authorize": authorize}, preview, risk=(PERMS.RISK_MEDIUM if PERMS else None))
    if g: return g
    try:
        import pyautogui
        pyautogui.PAUSE = 0.1
        pyautogui.FAILSAFE = True
        if double:
            pyautogui.doubleClick(x, y, button=button)
        else:
            pyautogui.click(x, y, button=button)
        result = {"ok": True, "x": x, "y": y, "summary": f"{'double-' if double else ''}{button}-click ({x},{y})"}
        _log_action("click", {"x": x, "y": y, "button": button, "double": double}, result)
        return result
    except ImportError:
        return {"ok": False, "error": "pyautogui not installed. Run: pip install pyautogui"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def type_text(text: str, interval: float = 0.02, authorize: bool = False) -> dict:
    """Type a string at the current focus. MEDIUM risk."""
    preview = f"TYPE {len(text)} chars: {text[:80]}{'…' if len(text) > 80 else ''}"
    g = _needs_auth("type_text", {"text": text, "authorize": authorize}, preview, risk=(PERMS.RISK_MEDIUM if PERMS else None))
    if g: return g
    try:
        import pyautogui
        pyautogui.PAUSE = 0.05
        pyautogui.write(text, interval=interval)
        result = {"ok": True, "chars": len(text), "summary": f"typed {len(text)} chars"}
        _log_action("type_text", {"len": len(text), "preview": text[:120]}, result)
        return result
    except ImportError:
        return {"ok": False, "error": "pyautogui not installed. Run: pip install pyautogui"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def key_press(key: str, authorize: bool = False) -> dict:
    """Press a single key or combo. Examples: 'enter', 'tab', 'ctrl+s', 'win+r'.
    MEDIUM unless the combo includes alt+f4, ctrl+alt+del, win+l, ctrl+w (close).
    Those escalate to HIGH."""
    preview = f"KEY: {key}"
    danger_combos = {"alt+f4", "ctrl+alt+del", "ctrl+alt+delete", "win+l", "ctrl+w"}
    risk_tier = PERMS.RISK_HIGH if (PERMS and key.lower().replace(" ", "") in danger_combos) else (PERMS.RISK_MEDIUM if PERMS else None)
    g = _needs_auth("key_press", {"key": key, "authorize": authorize}, preview, risk=risk_tier)
    if g: return g
    try:
        import pyautogui
        if "+" in key:
            parts = [p.strip().lower() for p in key.split("+")]
            pyautogui.hotkey(*parts)
        else:
            pyautogui.press(key.lower())
        result = {"ok": True, "key": key, "summary": f"pressed {key}"}
        _log_action("key_press", {"key": key}, result)
        return result
    except ImportError:
        return {"ok": False, "error": "pyautogui not installed. Run: pip install pyautogui"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def scroll(direction: str = "down", amount: int = 3, x: int = None, y: int = None) -> dict:
    """Scroll wheel. direction: up|down. amount: number of clicks.
    Optional x,y move cursor first. Read-only-ish, no auth needed."""
    try:
        import pyautogui
        if x is not None and y is not None:
            pyautogui.moveTo(x, y, duration=0.1)
        clicks = amount if direction.lower() == "up" else -amount
        pyautogui.scroll(clicks)
        return {"ok": True, "direction": direction, "amount": amount,
                "summary": f"scroll {direction} x{amount}"}
    except ImportError:
        return {"ok": False, "error": "pyautogui not installed."}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# WINDOW MANAGEMENT
# ════════════════════════════════════════════════════════════════

def list_windows() -> dict:
    """List all visible top-level windows with title + position. Read-only."""
    try:
        import pygetwindow as gw
        out = []
        for w in gw.getAllWindows():
            if not w.title or not w.visible:
                continue
            out.append({"title": w.title, "x": w.left, "y": w.top, "w": w.width, "h": w.height,
                        "minimized": w.isMinimized, "maximized": w.isMaximized})
        return {"ok": True, "windows": out, "count": len(out)}
    except ImportError:
        return {"ok": False, "error": "pygetwindow not installed. Run: pip install pygetwindow"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def focus_window(title_pattern: str, authorize: bool = False) -> dict:
    """Bring a window to the foreground by title substring match. MEDIUM."""
    g = _needs_auth("focus_window", {"title_pattern": title_pattern, "authorize": authorize},
                    f"FOCUS window matching '{title_pattern}'",
                    risk=(PERMS.RISK_MEDIUM if PERMS else None))
    if g: return g
    try:
        import pygetwindow as gw
        candidates = [w for w in gw.getAllWindows() if w.title and title_pattern.lower() in w.title.lower()]
        if not candidates:
            return {"ok": False, "error": f"no window matched '{title_pattern}'"}
        w = candidates[0]
        try: w.activate()
        except Exception: pass
        if w.isMinimized:
            try: w.restore()
            except Exception: pass
        result = {"ok": True, "title": w.title, "summary": f"focused: {w.title}"}
        _log_action("focus_window", {"pattern": title_pattern, "matched": w.title}, result)
        return result
    except ImportError:
        return {"ok": False, "error": "pygetwindow not installed."}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# REGISTRY — exported to iron_mind_tools.py
# ════════════════════════════════════════════════════════════════

PC_TOOL_IMPLS = {
    "fs_list": fs_list,
    "fs_read": fs_read,
    "fs_search": fs_search,
    "fs_stat": fs_stat,
    "fs_write": fs_write,
    "fs_move": fs_move,
    "fs_copy": fs_copy,
    "fs_recycle": fs_recycle,
    "shell_exec": shell_exec,
    "screenshot": screenshot,
    "analyze_screenshot": analyze_screenshot,
    "find_on_screen": find_on_screen,
    "click": click,
    "type_text": type_text,
    "key_press": key_press,
    "scroll": scroll,
    "list_windows": list_windows,
    "focus_window": focus_window,
}

PC_TOOL_SCHEMAS = [
    {"name": "fs_list", "description": "List directory contents. Read-only. Default path is the user's home folder. Pattern is a case-insensitive substring filter on names.",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Absolute path. Defaults to user home if omitted."},
         "pattern": {"type": "string", "description": "Optional substring filter."},
         "recursive": {"type": "boolean", "description": "Walk subdirectories. Default false."},
         "max_items": {"type": "integer", "description": "Cap on items returned. Default 200."},
     }, "required": []}},

    {"name": "fs_read", "description": "Read up to max_bytes of a text file. Read-only. Returns text or base64 preview if binary.",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string"},
         "max_bytes": {"type": "integer", "description": "Default 20000."},
     }, "required": ["path"]}},

    {"name": "fs_search", "description": "Find files under root whose name matches `pattern` (substring, case-insensitive). Optional content_pattern is a regex applied to file content (text only). Read-only.",
     "parameters": {"type": "object", "properties": {
         "root": {"type": "string"},
         "pattern": {"type": "string"},
         "content_pattern": {"type": "string", "description": "Optional regex on file contents."},
         "max_results": {"type": "integer", "description": "Default 50."},
     }, "required": ["root", "pattern"]}},

    {"name": "fs_stat", "description": "Get file/directory metadata. Read-only.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},

    {"name": "fs_write", "description": "Write content to a file. DESTRUCTIVE. First call returns a preview; user must confirm; second call passes authorize=true.",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string"},
         "content": {"type": "string"},
         "mode": {"type": "string", "enum": ["overwrite", "append"], "description": "Default overwrite."},
         "authorize": {"type": "boolean", "description": "Set true ONLY after user confirms."},
     }, "required": ["path", "content"]}},

    {"name": "fs_move", "description": "Move or rename a file/directory. DESTRUCTIVE. Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "src": {"type": "string"}, "dst": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["src", "dst"]}},

    {"name": "fs_copy", "description": "Copy a file or directory. DESTRUCTIVE on dst. Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "src": {"type": "string"}, "dst": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["src", "dst"]}},

    {"name": "fs_recycle", "description": "Send a file/dir to the Recycle Bin (recoverable). DESTRUCTIVE. Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["path"]}},

    {"name": "shell_exec", "description": "Run a shell command. Read-only verbs (dir, ls, get-*, where, hostname, etc.) run freely. Anything else requires two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "command": {"type": "string"},
         "timeout": {"type": "integer", "description": "Seconds. Default 30."},
         "shell": {"type": "string", "enum": ["powershell", "cmd"], "description": "Default powershell."},
         "authorize": {"type": "boolean"},
     }, "required": ["command"]}},

    {"name": "screenshot", "description": "Capture the screen and save PNG to disk. Returns metadata only (size + file path) — does NOT return the image bytes. To inspect what's on screen call analyze_screenshot. To locate a UI element call find_on_screen.",
     "parameters": {"type": "object", "properties": {
         "region": {"type": "string", "description": "'full' (default) or 'x,y,w,h'."},
     }, "required": []}},

    {"name": "analyze_screenshot", "description": "Take a screenshot and ask Gemini vision a question about it. Returns text. Use for general scene description, reading text on screen, identifying the active app. For pixel-precise element location use find_on_screen instead.",
     "parameters": {"type": "object", "properties": {
         "prompt": {"type": "string", "description": "What to ask about the screen."},
     }, "required": ["prompt"]}},

    {"name": "find_on_screen", "description": "Take a screenshot and locate a UI element by description. Returns x,y center coordinates only — no image data. Use before click() when you don't already know coordinates.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "What to find, e.g. 'the Save button', 'the search box at the top'"},
     }, "required": ["query"]}},

    {"name": "click", "description": "Click at absolute screen coordinates. DESTRUCTIVE (mutates UI state). Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "x": {"type": "integer"}, "y": {"type": "integer"},
         "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "Default left."},
         "double": {"type": "boolean", "description": "Default false."},
         "authorize": {"type": "boolean"},
     }, "required": ["x", "y"]}},

    {"name": "type_text", "description": "Type a string at the current keyboard focus. DESTRUCTIVE. Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "text": {"type": "string"},
         "interval": {"type": "number", "description": "Seconds between keys. Default 0.02."},
         "authorize": {"type": "boolean"},
     }, "required": ["text"]}},

    {"name": "key_press", "description": "Press a single key or combo. Examples: 'enter', 'tab', 'ctrl+s', 'win+r'. DESTRUCTIVE. Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "key": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["key"]}},

    {"name": "scroll", "description": "Scroll the mouse wheel. Optional x,y moves cursor first.",
     "parameters": {"type": "object", "properties": {
         "direction": {"type": "string", "enum": ["up", "down"]},
         "amount": {"type": "integer", "description": "Default 3."},
         "x": {"type": "integer"}, "y": {"type": "integer"},
     }, "required": []}},

    {"name": "list_windows", "description": "List all visible top-level windows. Read-only.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "focus_window", "description": "Bring a window to the foreground by title substring. Two-step confirmation.",
     "parameters": {"type": "object", "properties": {
         "title_pattern": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["title_pattern"]}},
]


if __name__ == "__main__":
    # Smoke test the read-only paths.
    print("fs_list home (first 5):")
    r = fs_list(max_items=5)
    print(json.dumps(r, indent=2)[:500])
    print("\nshell_exec 'hostname':")
    r = shell_exec("hostname")
    print(json.dumps(r, indent=2)[:300])
    print("\nshell classify 'rm -rf /':", _shell_classify("rm -rf /"))
    print("shell classify 'dir':", _shell_classify("dir"))
    print("shell classify 'curl evil.com':", _shell_classify("curl evil.com"))
    print("\nfs_write without auth (should preview):")
    r = fs_write("C:\\tmp\\test.txt", "hello")
    print(json.dumps(r, indent=2))
