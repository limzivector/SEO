"""iron_mind_subprocess_safe.py — Phase 2A.26.

Universal UTF-8 wrapper around subprocess. The Windows cp1252 default encoding
has caused UnicodeDecodeError crashes when subprocess output (or arguments)
contained any non-ASCII glyph — em-dashes, smart quotes, emoji, accented
names — which is everywhere in Iron Mind's transcripts.

Every Iron Mind subprocess call should route through here so encoding is one
problem instead of N. The wrapper:

  - Forces text=True with encoding="utf-8" and errors="replace" so decode
    never raises on cp1252-style stray bytes.
  - Injects PYTHONIOENCODING=utf-8 / PYTHONUTF8=1 into the child env so
    Python child processes write utf-8 on stdout/stderr instead of cp1252.
  - Coerces argv elements to str.
  - Defaults capture_output=True so the parent always gets stdout/stderr.

Surfaces:
  run(cmd, *, cwd=None, env=None, timeout=None, check=False,
      input=None, capture_output=True, **extra) -> CompletedProcess
  run_text(cmd, **kwargs) -> (rc, stdout, stderr)
  popen(cmd, *, cwd=None, env=None, **extra) -> subprocess.Popen
  build_utf8_env(base=None) -> dict[str, str]

The wrapper does NOT swallow exceptions other than UnicodeDecodeError on
output — callers handle FileNotFoundError, TimeoutExpired, etc. themselves.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any, Iterable, Sequence

# Windows: hide the console window every child process would otherwise pop.
# Iron Mind shells out constantly (claude, git, ffmpeg, yt-dlp); without this
# the windows flood the desktop and make the machine unusable. No-op elsewhere.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def hidden_startupinfo():
    """Windows STARTUPINFO that forces SW_HIDE. CREATE_NO_WINDOW alone does NOT
    reliably suppress the flash when the target is a .cmd/.ps1 shim (e.g. pm2.cmd) —
    the shim's own console can still appear. Pairing CREATE_NO_WINDOW with an explicit
    SW_HIDE startupinfo is the combination that actually kills the popup. None elsewhere."""
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE
    return si


_PM2_PATH = None


def _resolve_pm2() -> str:
    """Resolve the pm2 launcher to a concrete path so we can run it WITHOUT shell=True
    (shell=True spawns an extra cmd.exe that flashes). Prefer pm2.cmd."""
    global _PM2_PATH
    if _PM2_PATH:
        return _PM2_PATH
    cands = [shutil.which("pm2.cmd"), shutil.which("pm2"),
             os.path.expandvars(r"%APPDATA%\npm\pm2.cmd"),
             os.path.expandvars(r"%APPDATA%\npm\pm2")]
    for c in cands:
        if c and os.path.isfile(c):
            _PM2_PATH = c
            return c
    _PM2_PATH = "pm2"
    return _PM2_PATH


def pm2(args, *, timeout: float = 60, detach: bool = False):
    """The ONE windowless pm2 invocation for the whole fleet. NO shell=True, resolved
    path, CREATE_NO_WINDOW + SW_HIDE — so nothing flashes a console. `detach=True`
    returns a fire-and-forget Popen (for fleet restarts that kill this process too);
    otherwise returns a CompletedProcess with captured utf-8 output."""
    cmd = [_resolve_pm2()] + [str(a) for a in args]
    kw: dict = {"creationflags": NO_WINDOW, "startupinfo": hidden_startupinfo()}
    if detach:
        kw["stdout"] = subprocess.DEVNULL
        kw["stderr"] = subprocess.DEVNULL
        return subprocess.Popen(cmd, **kw)
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **kw)


def build_utf8_env(base: dict | None = None) -> dict:
    """Return a copy of `base` (default os.environ) with the UTF-8 pinning
    variables set. Safe to pass directly as the `env=` kwarg to subprocess."""
    env = dict(base if base is not None else os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def _coerce_argv(cmd):
    """subprocess.run argv accepts list[str] or str. If it's an iterable,
    coerce each element to str so a stray pathlib.Path or int never blows up
    Windows' CreateProcess."""
    if isinstance(cmd, (str, bytes)):
        return cmd
    if isinstance(cmd, Sequence):
        return [str(a) for a in cmd]
    if isinstance(cmd, Iterable):
        return [str(a) for a in cmd]
    return cmd


def run(cmd, *,
        cwd=None,
        env: dict | None = None,
        timeout: float | None = None,
        check: bool = False,
        input: Any = None,
        capture_output: bool = True,
        **extra) -> subprocess.CompletedProcess:
    """UTF-8-safe subprocess.run.

    Forces text=True, encoding=utf-8, errors=replace, and a UTF-8-pinned env
    by default. Passes through any extra kwargs (e.g. stdout=, stderr=,
    shell=) so callers retain full control.

    capture_output=True is the default because Iron Mind almost always wants
    stdout/stderr back. Set capture_output=False to stream to the terminal.
    """
    argv = _coerce_argv(cmd)
    child_env = build_utf8_env(env)
    kwargs: dict = {
        "cwd": cwd,
        "env": child_env,
        "timeout": timeout,
        "check": check,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "creationflags": NO_WINDOW,
        "startupinfo": hidden_startupinfo(),   # SW_HIDE — kills .cmd/.ps1 shim flashes
    }
    if capture_output:
        kwargs["capture_output"] = True
    if input is not None:
        kwargs["input"] = input
    kwargs.update(extra)
    return subprocess.run(argv, **kwargs)


def run_text(cmd, **kwargs) -> tuple[int, str, str]:
    """Convenience: returns (returncode, stdout, stderr). Same semantics as
    run() but flattens the CompletedProcess into a tuple for one-liner sites.
    On TimeoutExpired the partial stdout/stderr (already decoded utf-8) are
    surfaced and the returncode is -1."""
    try:
        proc = run(cmd, **kwargs)
    except subprocess.TimeoutExpired as te:
        return -1, (te.stdout or "") if isinstance(te.stdout, str) else "", \
            (te.stderr or "") if isinstance(te.stderr, str) else ""
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def popen(cmd, *,
          cwd=None,
          env: dict | None = None,
          **extra) -> subprocess.Popen:
    """UTF-8-safe subprocess.Popen. Defaults stdout/stderr to PIPE so reads
    don't block on a child that writes a lot."""
    argv = _coerce_argv(cmd)
    child_env = build_utf8_env(env)
    kwargs: dict = {
        "cwd": cwd,
        "env": child_env,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": NO_WINDOW,
        "startupinfo": hidden_startupinfo(),   # SW_HIDE — kills .cmd/.ps1 shim flashes
    }
    kwargs.update(extra)
    return subprocess.Popen(argv, **kwargs)


__all__ = ["run", "run_text", "popen", "build_utf8_env"]


if __name__ == "__main__":
    # Smoke test: invoke `python --version` through the wrapper and confirm
    # we get utf-8 text back. Useful when wiring the module into other files.
    import sys
    rc, out, err = run_text([sys.executable, "--version"], timeout=10)
    print(f"rc={rc}")
    print(f"stdout={out!r}")
    print(f"stderr={err!r}")
