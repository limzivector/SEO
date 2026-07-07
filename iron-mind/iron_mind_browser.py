"""
Iron Mind v6.0 — Browser Tools (Phase 2)

Playwright-driven browser automation with persistent profile.
The agent gets a real Chrome that inherits your logins.

Design rules:
  - Single global browser, lazy-init on first call.
  - Persistent context at data/browser_profile/ so cookies/logins stick.
  - Headed by default (you see what it's doing) — can be headless via env.
  - Smart auth gating: clicks/typing on benign elements (links, search boxes)
    run freely; clicks on irreversible elements (submit/send/pay/post/delete)
    require authorize=true with a preview, same pattern as iron_mind_pc.py.
  - Every state-changing action writes to data/actions.jsonl.
  - All tools return {"ok": bool, ...}, never raise to the dispatcher.
"""
from __future__ import annotations

import os
import json
import threading
import re
from datetime import datetime
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
PROFILE_DIR = os.path.join(DATA_DIR, "browser_profile")
ACTIONS_LOG = os.path.join(DATA_DIR, "actions.jsonl")

# ════════════════════════════════════════════════════════════════
# IRREVERSIBLE-ELEMENT DETECTION
# ════════════════════════════════════════════════════════════════
# Click/type on text matching these patterns is treated as destructive.
# Anything else (links, search boxes, filter buttons, navigation) runs freely.

_IRREVERSIBLE_TEXT_PATTERNS = [
    r"\bsubmit\b", r"\bsend\b", r"\bpost\b", r"\bpublish\b",
    r"\bpay\b", r"\bbuy\b", r"\bcheckout\b", r"\bplace\s+order\b",
    r"\bdelete\b", r"\bremove\b", r"\bunsubscribe\b",
    r"\bconfirm\b", r"\baccept\b", r"\bagree\b",
    r"\bsign\b", r"\bregister\b", r"\bcreate\s+account\b",
    r"\bsave\b",  # save can write — borderline, opt for safety
    r"\bauthorize\b", r"\bapprove\b",
    r"\btransfer\b", r"\btrade\b", r"\bwithdraw\b", r"\bdeposit\b",
]

_IRREVERSIBLE_RE = re.compile("|".join(_IRREVERSIBLE_TEXT_PATTERNS), re.IGNORECASE)

def _is_irreversible_label(text: str) -> bool:
    """Heuristic: does this button text suggest a non-undoable action?"""
    if not text: return False
    if len(text) > 80: return False  # paragraph copy, not a button
    return bool(_IRREVERSIBLE_RE.search(text))

# ════════════════════════════════════════════════════════════════
# ACTION LOG — shared format with iron_mind_pc.py
# Routes through SAFETY.log_audit (V12 taxonomy) when available; falls back
# to a direct file write if the safety module didn't import.
# ════════════════════════════════════════════════════════════════

try:
    import iron_mind_perms as PERMS
except Exception:
    PERMS = None

try:
    import iron_mind_safety as SAFETY
except Exception:
    SAFETY = None

_log_lock = threading.Lock()

# Tool name → AUDIT_EVENTS key. Tools not in this map go through log_audit
# anyway and will land in TYPO_AUDIT, which is the desired forensic signal.
_TOOL_TO_AUDIT_EVENT = {
    "browser_click": "BROWSER_CLICK",
    "browser_type": "BROWSER_TYPE_SUBMITTED",
    "browser_run_js": "BROWSER_RUN_JS",
}

def _log_action(tool: str, args: dict, result: dict):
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
        pass

def _needs_auth(tool_name: str, args: dict, preview: str, risk: str = None) -> dict:
    """Same gate pattern as iron_mind_pc. Returns None to proceed, dict to confirm."""
    if PERMS is None:
        return {"ok": False, "needs_confirmation": True, "tool": tool_name, "preview": preview,
                "instruction": f"Show preview to user. If confirmed, re-call {tool_name} with authorize=True."}
    tier = risk or PERMS.RISK_MEDIUM
    return PERMS.gate(tool_name, args, tier, preview)

# ════════════════════════════════════════════════════════════════
# BROWSER LIFECYCLE — singleton context, lazy init
# ════════════════════════════════════════════════════════════════

_browser_lock = threading.Lock()
_pw = None      # playwright instance
_context = None # persistent browser context
_page = None    # current page

# ════════════════════════════════════════════════════════════════
# GSTACK BROWSE DAEMON CLIENT
# ════════════════════════════════════════════════════════════════

def _resolve_gstack_daemon():
    """Resolve the active gstack browse daemon port and token.
    Checks environment variables first, then looks for a local or global
    .gstack/browse.json state file."""
    # 1. Check environment variables
    env_port = os.environ.get("GSTACK_PORT")
    env_token = os.environ.get("GSTACK_SKILL_TOKEN")
    if env_port and env_token:
        try:
            return {"port": int(env_port), "token": env_token}
        except ValueError:
            pass

    # 2. Check BROWSE_STATE_FILE env or search parent dirs for .gstack/browse.json
    state_file = os.environ.get("BROWSE_STATE_FILE")
    if not state_file:
        curr = os.path.abspath(os.getcwd())
        while True:
            candidate = os.path.join(curr, ".gstack", "browse.json")
            if os.path.exists(candidate):
                state_file = candidate
                break
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent

    if state_file and os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data.get("port"), int) and isinstance(data.get("token"), str):
                    return {"port": data["port"], "token": data["token"]}
        except Exception:
            pass

    # 3. Check global fallback in user home
    home_candidate = os.path.expanduser("~/.gstack/browse.json")
    if os.path.exists(home_candidate):
        try:
            with open(home_candidate, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data.get("port"), int) and isinstance(data.get("token"), str):
                    return {"port": data["port"], "token": data["token"]}
        except Exception:
            pass

    return None


def _gstack_command(cmd: str, args: list = None):
    """Execute a command on the local gstack browse daemon.
    Returns (ok, response_str)."""
    import urllib.request
    import urllib.parse
    import urllib.error

    daemon = _resolve_gstack_daemon()
    if not daemon:
        return False, "gstack daemon not resolved"

    url = f"http://127.0.0.1:{daemon['port']}/command"
    body = {
        "command": cmd,
        "args": [str(a) for a in (args or [])]
    }
    
    # Pass BROWSE_TAB if set in environment
    tab_id = os.environ.get("BROWSE_TAB")
    if tab_id:
        try:
            body["tabId"] = int(tab_id)
        except ValueError:
            pass

    try:
        req_data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=req_data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {daemon['token']}"
            },
            method="POST"
        )
        # Timeout 30 seconds to match browse-client.ts
        with urllib.request.urlopen(req, timeout=30) as r:
            resp_str = r.read().decode("utf-8", errors="replace")
            return (r.status == 200), resp_str
    except urllib.error.HTTPError as e:
        try:
            err_text = e.read().decode("utf-8", errors="replace")
            try:
                err_json = json.loads(err_text)
                if "error" in err_json:
                    return False, err_json["error"]
            except Exception:
                pass
            return False, err_text or f"HTTP {e.code}"
        except Exception:
            return False, f"HTTP Error {e.code}"
    except Exception as e:
        return False, str(e)


def _ensure_browser(headless: bool = False):
    """Lazy-init the browser. Reuses existing instance on subsequent calls."""
    global _pw, _context, _page
    with _browser_lock:
        if _context is not None and _page is not None:
            try:
                _ = _page.url  # smoke check it's still alive
                return None
            except Exception:
                _pw = _context = _page = None  # recover from a dead handle
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return {"ok": False, "error": "playwright not installed. Run: pip install playwright && python -m playwright install chromium"}
        try:
            os.makedirs(PROFILE_DIR, exist_ok=True)
            _pw = sync_playwright().start()
            _context = _pw.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                headless=headless,
                viewport={"width": 1280, "height": 800},
                ignore_https_errors=False,
                accept_downloads=True,
            )
            # Reuse existing page or open one
            pages = _context.pages
            _page = pages[0] if pages else _context.new_page()
            return None
        except Exception as e:
            return {"ok": False, "error": f"failed to start browser: {e}"}


def browser_close() -> dict:
    """Close the browser and free resources. Read-ish — closing is reversible."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        return {"ok": True, "summary": "gstack browser session released (daemon left running)"}
        
    global _pw, _context, _page
    with _browser_lock:
        try:
            if _context: _context.close()
        except Exception: pass
        try:
            if _pw: _pw.stop()
        except Exception: pass
        _pw = _context = _page = None
        return {"ok": True, "summary": "browser closed"}

# ════════════════════════════════════════════════════════════════
# NAVIGATION + STATE (read-ish, no auth)
# ════════════════════════════════════════════════════════════════

def browser_navigate(url: str, wait_until: str = "domcontentloaded", timeout_ms: int = 30000) -> dict:
    """Navigate to a URL. Reversible — no auth required.
    wait_until: 'load', 'domcontentloaded', 'networkidle', 'commit'."""
    if not url.startswith(("http://", "https://", "file://", "about:")):
        url = "https://" + url

    daemon = _resolve_gstack_daemon()
    if daemon:
        ok, res = _gstack_command("goto", [url])
        if not ok:
            return {"ok": False, "error": res}
        title = ""
        js_ok, js_res = _gstack_command("js", ["document.title"])
        if js_ok:
            title = js_res.strip('"\'')
        result = {
            "ok": True,
            "url": url,
            "title": title,
            "summary": f"gstack: navigated to {url}",
        }
        _log_action("browser_navigate", {"url": url}, result)
        return result

    err = _ensure_browser()
    if err: return err
    try:
        _page.goto(url, wait_until=wait_until, timeout=timeout_ms)
        result = {
            "ok": True,
            "url": _page.url,
            "title": _page.title(),
            "summary": f"navigated to {_page.url}",
        }
        _log_action("browser_navigate", {"url": url}, result)
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_state(include_text: bool = True, max_text: int = 5000) -> dict:
    """Return current URL, title, optional visible text. Read-only."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        js_ok, js_res = _gstack_command("js", ["JSON.stringify([window.location.href, document.title])"])
        url, title = "unknown", ""
        if js_ok:
            try:
                parsed_str = json.loads(js_res)
                if isinstance(parsed_str, str):
                    parsed_arr = json.loads(parsed_str)
                else:
                    parsed_arr = parsed_str
                if isinstance(parsed_arr, list) and len(parsed_arr) >= 2:
                    url, title = parsed_arr[0], parsed_arr[1]
            except Exception:
                pass
        
        out = {"ok": True, "url": url, "title": title}
        if include_text:
            text_ok, text_res = _gstack_command("text")
            if text_ok:
                text = text_res
                if text and len(text) > max_text:
                    out["text"] = text[:max_text]
                    out["text_truncated"] = True
                else:
                    out["text"] = text or ""
            else:
                out["text"] = ""
        return out

    err = _ensure_browser()
    if err: return err
    try:
        out = {"ok": True, "url": _page.url, "title": _page.title()}
        if include_text:
            text = _page.evaluate("() => document.body ? document.body.innerText : ''")
            if text and len(text) > max_text:
                out["text"] = text[:max_text]
                out["text_truncated"] = True
            else:
                out["text"] = text or ""
        return out
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _capture_browser_b64() -> tuple:
    """Internal: returns (png_bytes, file_path, b64). Used by browser_analyze
    so the b64 never leaves the tool layer."""
    import base64
    png_bytes = _page.screenshot(full_page=False, type="png")
    shot_dir = os.path.join(DATA_DIR, "screenshots")
    os.makedirs(shot_dir, exist_ok=True)
    fp = os.path.join(shot_dir, f"web_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")
    with open(fp, "wb") as f:
        f.write(png_bytes)
    return png_bytes, fp, base64.b64encode(png_bytes).decode("ascii")


def browser_screenshot(full_page: bool = False) -> dict:
    """Screenshot the current page. Saves PNG to disk and returns metadata only —
    NO base64 in the response. To analyze the page visually use browser_analyze."""
    shot_dir = os.path.join(DATA_DIR, "screenshots")
    os.makedirs(shot_dir, exist_ok=True)
    saved_to = os.path.join(shot_dir, f"web_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png")

    daemon = _resolve_gstack_daemon()
    if daemon:
        args = ["--viewport"] if not full_page else []
        args.append(saved_to)
        ok, res = _gstack_command("screenshot", args)
        if not ok:
            return {"ok": False, "error": res}
        
        js_ok, js_res = _gstack_command("js", ["window.location.href"])
        url = js_res.strip('"\'') if js_ok else "unknown"
        
        size = 0
        if os.path.exists(saved_to):
            size = os.path.getsize(saved_to)

        return {"ok": True, "size_bytes": size, "saved_to": saved_to,
                "url": url,
                "summary": f"gstack: web screenshot ({size} bytes) saved to {saved_to}",
                "hint": "To analyze the page visually call browser_analyze(prompt). To extract structured data call browser_extract(selector)."}

    err = _ensure_browser()
    if err: return err
    try:
        png_bytes = _page.screenshot(full_page=full_page, type="png")
        with open(saved_to, "wb") as f:
            f.write(png_bytes)
        return {"ok": True, "size_bytes": len(png_bytes), "saved_to": saved_to,
                "url": _page.url,
                "summary": f"web screenshot ({len(png_bytes)} bytes) saved to {saved_to}",
                "hint": "To analyze the page visually call browser_analyze(prompt). To extract structured data call browser_extract(selector)."}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# Vision callback registered by iron_mind_v6.py at startup (same fn used by iron_mind_pc).
_VISION_FN = None
def set_vision_fn(fn):
    global _VISION_FN
    _VISION_FN = fn


def browser_analyze(prompt: str, full_page: bool = False) -> dict:
    """Take a browser screenshot and ask Gemini vision a question about it.
    Returns text only. Use for understanding rendered pages, reading dynamic
    content, and answering 'what does this page look like' questions."""
    if _VISION_FN is None:
        return {"ok": False, "error": "vision callback not registered"}

    daemon = _resolve_gstack_daemon()
    if daemon:
        args = ["--base64"]
        if not full_page:
            args.append("--viewport")
        ok, res = _gstack_command("screenshot", args)
        if not ok:
            return {"ok": False, "error": res}
        
        b64 = res
        if b64.startswith("data:"):
            comma = b64.find(",")
            if comma != -1:
                b64 = b64[comma+1:]
        
        js_ok, js_res = _gstack_command("js", ["window.location.href"])
        url = js_res.strip('"\'') if js_ok else "unknown"

        full_prompt = (
            f"Look at this screenshot of a webpage at {url}. "
            f"Answer concisely (under 200 words). Question: {prompt}"
        )
        try:
            text = _VISION_FN(b64, full_prompt)
            return {"ok": True, "answer": (text or "").strip()[:4000],
                    "url": url, "summary": f"gstack: analyzed page at {url}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    err = _ensure_browser()
    if err: return err
    try:
        png_bytes, fp, b64 = _capture_browser_b64()
    except Exception as e:
        return {"ok": False, "error": str(e)}
    full_prompt = (
        f"Look at this screenshot of a webpage at {_page.url}. "
        f"Answer concisely (under 200 words). Question: {prompt}"
    )
    try:
        text = _VISION_FN(b64, full_prompt)
        return {"ok": True, "answer": (text or "").strip()[:4000],
                "url": _page.url, "screenshot_path": fp,
                "summary": f"analyzed page at {_page.url}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_extract(selector: str, attribute: str = "text", limit: int = 20) -> dict:
    """Extract text or an attribute from elements matching a CSS selector. Read-only.
    attribute: 'text', 'html', or any HTML attribute name like 'href', 'value'."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        js_code = (
            f"(() => {{\n"
            f"  const els = Array.from(document.querySelectorAll({json.dumps(selector)}));\n"
            f"  const results = els.map(e => {{\n"
            f"    if ({json.dumps(attribute)} === 'text') return (e.innerText || '').trim();\n"
            f"    if ({json.dumps(attribute)} === 'html') return e.outerHTML;\n"
            f"    return e.getAttribute({json.dumps(attribute)});\n"
            f"  }});\n"
            f"  return JSON.stringify(results.slice(0, {int(limit)}));\n"
            f"}})()"
        )
        ok, res = _gstack_command("js", [js_code])
        if not ok:
            return {"ok": False, "error": res}
        
        try:
            parsed_str = json.loads(res)
            if isinstance(parsed_str, str):
                values = json.loads(parsed_str)
            else:
                values = parsed_str
            if not isinstance(values, list):
                values = []
        except Exception:
            values = []
            
        return {"ok": True, "selector": selector, "attribute": attribute,
                "count": len(values), "values": values}

    err = _ensure_browser()
    if err: return err
    try:
        if attribute == "text":
            results = _page.eval_on_selector_all(selector,
                "els => els.map(e => (e.innerText || '').trim())")
        elif attribute == "html":
            results = _page.eval_on_selector_all(selector, "els => els.map(e => e.outerHTML)")
        else:
            results = _page.eval_on_selector_all(selector,
                f"els => els.map(e => e.getAttribute({json.dumps(attribute)}))")
        results = (results or [])[:limit]
        return {"ok": True, "selector": selector, "attribute": attribute,
                "count": len(results), "values": results}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_back() -> dict:
    """Go back one step. Reversible."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        ok, res = _gstack_command("back")
        if not ok:
            return {"ok": False, "error": res}
        js_ok, js_res = _gstack_command("js", ["window.location.href"])
        url = js_res.strip('"\'') if js_ok else "unknown"
        return {"ok": True, "url": url, "summary": f"gstack: back to {url}"}

    err = _ensure_browser()
    if err: return err
    try:
        _page.go_back()
        return {"ok": True, "url": _page.url, "summary": f"back to {_page.url}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_forward() -> dict:
    """Go forward one step. Reversible."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        ok, res = _gstack_command("forward")
        if not ok:
            return {"ok": False, "error": res}
        js_ok, js_res = _gstack_command("js", ["window.location.href"])
        url = js_res.strip('"\'') if js_ok else "unknown"
        return {"ok": True, "url": url, "summary": f"gstack: forward to {url}"}

    err = _ensure_browser()
    if err: return err
    try:
        _page.go_forward()
        return {"ok": True, "url": _page.url, "summary": f"forward to {_page.url}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_wait(selector: str = None, timeout_ms: int = 10000) -> dict:
    """Wait for a selector to appear, or for `timeout_ms` if no selector. Read-only."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        if selector:
            ok, res = _gstack_command("wait", [selector, str(timeout_ms)])
            if not ok:
                return {"ok": False, "error": res}
            return {"ok": True, "selector": selector, "summary": f"gstack: waited for {selector}"}
        else:
            time_sec = float(timeout_ms) / 1000.0
            import time
            time.sleep(time_sec)
            return {"ok": True, "summary": f"waited {timeout_ms}ms"}

    err = _ensure_browser()
    if err: return err
    try:
        if selector:
            _page.wait_for_selector(selector, timeout=timeout_ms)
            return {"ok": True, "selector": selector, "summary": f"waited for {selector}"}
        else:
            _page.wait_for_timeout(timeout_ms)
            return {"ok": True, "summary": f"waited {timeout_ms}ms"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# ACTIONS — smart auth gating
# ════════════════════════════════════════════════════════════════

def browser_click(selector: str = None, text: str = None, authorize: bool = False) -> dict:
    """Click an element by CSS selector or visible text. Auto-detects irreversible
    actions (submit/send/pay/delete/post) — those require authorize=true.
    Benign clicks (links, navigation, filters) run freely."""
    if not selector and not text:
        return {"ok": False, "error": "must provide selector or text"}

    daemon = _resolve_gstack_daemon()
    if daemon:
        label = text or ""
        if not label and selector:
            js_code = f"(() => {{ const el = document.querySelector({json.dumps(selector)}); return el ? el.innerText : ''; }})()"
            js_ok, js_res = _gstack_command("js", [js_code])
            if js_ok:
                label = js_res.strip('"\'')

        if _is_irreversible_label(label):
            preview = f"CLICK irreversible-looking element: {label[:80]!r}"
            g = _needs_auth("browser_click",
                            {"selector": selector, "text": text, "authorize": authorize},
                            preview, risk=(PERMS.RISK_HIGH if PERMS else None))
            if g: return g

        target_selector = selector
        if not target_selector and text:
            target_selector = f'text={text}'

        ok, res = _gstack_command("click", [target_selector])
        if not ok:
            return {"ok": False, "error": res}
        
        js_ok, js_res = _gstack_command("js", ["window.location.href"])
        url = js_res.strip('"\'') if js_ok else "unknown"

        result = {"ok": True, "label": label[:120], "url_after": url,
                  "summary": f"gstack: clicked {label[:60] or (selector or text)}"}
        _log_action("browser_click", {"selector": selector, "text": text, "label": label}, result)
        return result

    err = _ensure_browser()
    if err: return err
    try:
        # Resolve target and read its label so we can classify it
        if text:
            # Use Playwright's text= locator (case-insensitive partial match)
            locator = _page.get_by_text(text, exact=False).first
            label = text
        else:
            locator = _page.locator(selector).first
            try: label = locator.inner_text(timeout=2000) or ""
            except Exception: label = ""

        # Irreversible labels (Submit/Pay/Delete/Send/Post/etc) -> HIGH (always confirm
        # in strict + balanced; auto only in free). Benign clicks -> LOW (always auto).
        if _is_irreversible_label(label):
            preview = f"CLICK irreversible-looking element: {label[:80]!r}"
            g = _needs_auth("browser_click",
                            {"selector": selector, "text": text, "authorize": authorize},
                            preview, risk=(PERMS.RISK_HIGH if PERMS else None))
            if g: return g

        locator.click(timeout=10000)
        result = {"ok": True, "label": label[:120], "url_after": _page.url,
                  "summary": f"clicked {label[:60] or (selector or text)}"}
        _log_action("browser_click", {"selector": selector, "text": text, "label": label}, result)
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_type(selector: str, text: str, submit: bool = False, authorize: bool = False) -> dict:
    """Type into an input. Submitting (Enter) or typing into a password field
    requires authorize=true. Plain text into a search box runs freely."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        js_code = f"(() => {{ const el = document.querySelector({json.dumps(selector)}); return el ? el.getAttribute('type') : ''; }})()"
        js_ok, js_res = _gstack_command("js", [js_code])
        input_type = js_res.strip('"\'') if js_ok else ""
        if input_type.lower() == "password":
            return {"ok": False, "error": "Refusing to type into a password field. The user must enter passwords directly."}

        if submit:
            preview = f"TYPE {len(text)} chars into {selector!r} and SUBMIT"
            g = _needs_auth("browser_type", {"selector": selector, "text": text, "submit": submit, "authorize": authorize},
                            preview, risk=(PERMS.RISK_HIGH if PERMS else None))
            if g: return g

        ok, res = _gstack_command("fill", [selector, text])
        if not ok:
            return {"ok": False, "error": res}
        if submit:
            ok_press, res_press = _gstack_command("press", ["Enter"])
            if not ok_press:
                return {"ok": False, "error": f"fill ok, but enter failed: {res_press}"}
        
        js_ok, js_res = _gstack_command("js", ["window.location.href"])
        url = js_res.strip('"\'') if js_ok else "unknown"

        result = {"ok": True, "selector": selector, "chars": len(text),
                  "submitted": submit, "url_after": url,
                  "summary": f"gstack: typed {len(text)} chars{' + Enter' if submit else ''}"}
        _log_action("browser_type", {"selector": selector, "len": len(text), "submit": submit}, result)
        return result

    err = _ensure_browser()
    if err: return err
    try:
        locator = _page.locator(selector).first
        # Detect password field — never auto-enter
        try:
            input_type = locator.get_attribute("type", timeout=1000) or ""
        except Exception:
            input_type = ""
        if input_type.lower() == "password":
            return {"ok": False, "error": "Refusing to type into a password field. The user must enter passwords directly."}
        if submit:
            preview = f"TYPE {len(text)} chars into {selector!r} and SUBMIT"
            g = _needs_auth("browser_type", {"selector": selector, "text": text, "submit": submit, "authorize": authorize},
                            preview, risk=(PERMS.RISK_HIGH if PERMS else None))
            if g: return g
        locator.fill(text, timeout=5000)
        if submit:
            locator.press("Enter")
        result = {"ok": True, "selector": selector, "chars": len(text),
                  "submitted": submit, "url_after": _page.url,
                  "summary": f"typed {len(text)} chars{' + Enter' if submit else ''}"}
        _log_action("browser_type", {"selector": selector, "len": len(text), "submit": submit}, result)
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_run_js(code: str, authorize: bool = False) -> dict:
    """Run arbitrary JavaScript in the page context. ALWAYS requires authorize=true
    (it's the maximum-power escape hatch). Returns the JSON-serializable result."""
    g = _needs_auth("browser_run_js", {"code": code[:300], "authorize": authorize},
                    f"RUN_JS in page context: {code[:200]}{'…' if len(code) > 200 else ''}",
                    risk=(PERMS.RISK_HIGH if PERMS else None))
    if g: return g

    daemon = _resolve_gstack_daemon()
    if daemon:
        ok, res = _gstack_command("js", [code])
        if not ok:
            return {"ok": False, "error": res}
        result = {"ok": True, "result": res, "summary": f"gstack: ran JS ({len(code)} chars)"}
        _log_action("browser_run_js", {"code": code[:300]}, result)
        return result

    err = _ensure_browser()
    if err: return err
    try:
        result_val = _page.evaluate(code)
        # Truncate giant returns
        try:
            s = json.dumps(result_val)
            if len(s) > 4000:
                result_val = s[:4000] + "…"
        except Exception:
            result_val = str(result_val)[:4000]
        result = {"ok": True, "result": result_val, "summary": f"ran JS ({len(code)} chars)"}
        _log_action("browser_run_js", {"code": code[:300]}, result)
        return result
    except Exception as e:
        return {"ok": False, "error": str(e)}


def browser_scroll(direction: str = "down", amount: int = 500) -> dict:
    """Scroll the page. Read-only-ish."""
    daemon = _resolve_gstack_daemon()
    if daemon:
        dy = amount if direction == "down" else -amount
        ok, res = _gstack_command("js", [f"window.scrollBy(0, {dy})"])
        if not ok:
            return {"ok": False, "error": res}
        return {"ok": True, "summary": f"gstack: scrolled {direction} {amount}px"}

    err = _ensure_browser()
    if err: return err
    try:
        dy = amount if direction == "down" else -amount
        _page.mouse.wheel(0, dy)
        return {"ok": True, "summary": f"scrolled {direction} {amount}px"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

BROWSER_TOOL_IMPLS = {
    "browser_navigate": browser_navigate,
    "browser_state": browser_state,
    "browser_screenshot": browser_screenshot,
    "browser_analyze": browser_analyze,
    "browser_extract": browser_extract,
    "browser_back": browser_back,
    "browser_forward": browser_forward,
    "browser_wait": browser_wait,
    "browser_click": browser_click,
    "browser_type": browser_type,
    "browser_run_js": browser_run_js,
    "browser_scroll": browser_scroll,
    "browser_close": browser_close,
}

BROWSER_TOOL_SCHEMAS = [
    {"name": "browser_navigate", "description": "Open a URL in the persistent Chrome instance. Reversible — no confirmation needed.",
     "parameters": {"type": "object", "properties": {
         "url": {"type": "string"},
         "wait_until": {"type": "string", "enum": ["load", "domcontentloaded", "networkidle", "commit"]},
         "timeout_ms": {"type": "integer", "description": "Default 30000."},
     }, "required": ["url"]}},

    {"name": "browser_state", "description": "Get the current page URL, title, and visible text. Read-only.",
     "parameters": {"type": "object", "properties": {
         "include_text": {"type": "boolean", "description": "Default true."},
         "max_text": {"type": "integer", "description": "Default 5000."},
     }, "required": []}},

    {"name": "browser_screenshot", "description": "Screenshot the current page. Saves PNG to disk and returns metadata only — does NOT return image bytes. To analyze visually use browser_analyze. To pull structured data use browser_extract.",
     "parameters": {"type": "object", "properties": {
         "full_page": {"type": "boolean", "description": "If true, scroll to capture the entire page. Default false."},
     }, "required": []}},

    {"name": "browser_analyze", "description": "Take a browser screenshot and ask Gemini vision a question. Returns text only. Use for understanding rendered pages, reading dynamic content, dashboard screenshots.",
     "parameters": {"type": "object", "properties": {
         "prompt": {"type": "string"},
         "full_page": {"type": "boolean", "description": "Default false."},
     }, "required": ["prompt"]}},

    {"name": "browser_extract", "description": "Extract text or an attribute from elements matching a CSS selector. attribute can be 'text', 'html', or any HTML attribute (e.g. 'href', 'value').",
     "parameters": {"type": "object", "properties": {
         "selector": {"type": "string"},
         "attribute": {"type": "string", "description": "Default 'text'."},
         "limit": {"type": "integer", "description": "Default 20."},
     }, "required": ["selector"]}},

    {"name": "browser_back", "description": "Browser history back. Reversible.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "browser_forward", "description": "Browser history forward. Reversible.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "browser_wait", "description": "Wait for an element to appear (selector) or wait a fixed time (timeout_ms only).",
     "parameters": {"type": "object", "properties": {
         "selector": {"type": "string"},
         "timeout_ms": {"type": "integer", "description": "Default 10000."},
     }, "required": []}},

    {"name": "browser_click", "description": "Click an element. Provide either selector (CSS) or text (visible text, partial match). Auto-detects irreversible elements (Submit/Send/Pay/Delete/Post) and gates them behind authorize=true. Benign clicks (links, search) run freely.",
     "parameters": {"type": "object", "properties": {
         "selector": {"type": "string"},
         "text": {"type": "string", "description": "Visible text of the element to click. Use this when you don't know the CSS selector."},
         "authorize": {"type": "boolean"},
     }, "required": []}},

    {"name": "browser_type", "description": "Type into an input by selector. Refuses password fields. submit=true presses Enter and requires authorize=true.",
     "parameters": {"type": "object", "properties": {
         "selector": {"type": "string"},
         "text": {"type": "string"},
         "submit": {"type": "boolean", "description": "If true, press Enter after typing. Requires authorize=true."},
         "authorize": {"type": "boolean"},
     }, "required": ["selector", "text"]}},

    {"name": "browser_run_js", "description": "Execute arbitrary JavaScript in the page context. Maximum-power escape hatch. ALWAYS requires authorize=true.",
     "parameters": {"type": "object", "properties": {
         "code": {"type": "string"},
         "authorize": {"type": "boolean"},
     }, "required": ["code"]}},

    {"name": "browser_scroll", "description": "Scroll the page up or down by amount pixels.",
     "parameters": {"type": "object", "properties": {
         "direction": {"type": "string", "enum": ["up", "down"]},
         "amount": {"type": "integer", "description": "Pixels. Default 500."},
     }, "required": []}},

    {"name": "browser_close", "description": "Close the browser. Releases resources but loses unsaved tab state.",
     "parameters": {"type": "object", "properties": {}, "required": []}},
]


if __name__ == "__main__":
    print("Browser tools:", len(BROWSER_TOOL_IMPLS))
    print("Schemas:", len(BROWSER_TOOL_SCHEMAS))
    assert len(BROWSER_TOOL_IMPLS) == len(BROWSER_TOOL_SCHEMAS)
    # Test irreversible detection
    cases = [
        ("Submit", True), ("Send Email", True), ("Buy Now", True), ("Delete", True),
        ("Post Tweet", True), ("Confirm Order", True),
        ("Search", False), ("Read more", False), ("Filter by date", False),
        ("Home", False), ("Settings", False),
        ("Pay $499", True), ("Sign in", True),
    ]
    for label, expected in cases:
        actual = _is_irreversible_label(label)
        print(f"  [{'PASS' if actual == expected else 'FAIL'}] {label!r}: {actual} (expected {expected})")
