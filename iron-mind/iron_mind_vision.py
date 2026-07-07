"""
iron_mind_vision.py — Phase 2A.51: Visual Intelligence Engine

THE GAP: Iron Mind has browser tools and can take screenshots, but vision is
wired with a UI-grounding system prompt capped at 512 tokens — useless for
charts, dashboards, and financial data.

THE FIX: Two-model chain.
  Step 1 — Gemini Flash (vision): sees the raw image. Extracts what's visible:
             price levels, trend direction, indicators, candlestick patterns,
             key numbers on dashboards, text in screenshots.
  Step 2 — Claude subprocess (depth): gets the Gemini extraction as text.
             Reasons about what it means in context. Is this a buy signal?
             A warning sign? What should Iron Mind do with this?

Neither model can do this alone:
  - Gemini sees images natively but reasoning depth is limited.
  - Claude has deep reasoning but cannot see images via subprocess.
  Together they unlock a full see-and-think pipeline at zero new API cost.

Tools:
  analyze_chart(ticker, question)        stock/crypto chart via Yahoo Finance
  analyze_image_file(path, question)     analyze any saved screenshot or image
  analyze_screen_deep(question)          take screenshot -> dual-model analysis
  visual_research(url, question)         browse URL -> screenshot -> dual analysis
"""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime

# ── Dependency injection (set at boot by iron_mind_v6) ────────────────────────
_log_fn = print
_gemini_keys: list = []
_browser_mod = None     # iron_mind_browser module (if loaded)
_pc_mod = None          # iron_mind_pc module (if loaded)
_claude_consult_fn = None  # model_router.claude_code_consult

GEMINI_VISION_MODEL = "gemini-3.5-flash"

# ── Financial vision system prompt ─────────────────────────────────────────────
FINANCIAL_VISION_SYSTEM = """You are an expert financial analyst and technical analysis specialist.
When shown a chart, financial dashboard, or market data screenshot, you extract:

1. PRICE ACTION: current price, recent highs/lows, trend direction (up/down/sideways)
2. TECHNICAL INDICATORS: RSI levels, MACD signal, moving average positions (above/below 50MA, 200MA), Bollinger Bands
3. VOLUME: above/below average, divergence from price
4. PATTERNS: head-and-shoulders, double top/bottom, bull/bear flags, wedges, triangles
5. KEY LEVELS: support and resistance zones, recent breakouts or breakdowns
6. TIMEFRAME: what period the chart covers (1D, 1W, 1M, etc.)
7. OVERALL ASSESSMENT: concise read on what this chart is telling you

Be specific about numbers when visible. If the image is not a financial chart, describe it accurately instead.
Output structured text, not JSON."""

GENERAL_VISION_SYSTEM = """You are a precise and thorough visual analyst.
Describe what you see in the image with accuracy. Extract all visible text, numbers,
names, and data. Note layout, charts, graphs, tables. Be specific about quantities and
values. Focus on information relevant to: {question}"""


def boot(log_fn=None, gemini_keys=None, browser_mod=None, pc_mod=None,
         claude_consult_fn=None):
    """Called by iron_mind_v6 at startup to inject dependencies."""
    global _log_fn, _gemini_keys, _browser_mod, _pc_mod, _claude_consult_fn
    if log_fn:
        _log_fn = log_fn
    if gemini_keys:
        _gemini_keys = gemini_keys
    if browser_mod:
        _browser_mod = browser_mod
    if pc_mod:
        _pc_mod = pc_mod
    if claude_consult_fn:
        _claude_consult_fn = claude_consult_fn


def _log(msg: str):
    try:
        _log_fn(f"[VISION] {msg}")
    except Exception:
        print(f"[VISION] {msg}", flush=True)


# ── Core: Gemini vision call (financial-tuned) ─────────────────────────────────

def _gemini_vision_call(image_b64: str, question: str,
                        system: str = FINANCIAL_VISION_SYSTEM,
                        max_tokens: int = 2048) -> str:
    """Call Gemini vision with the financial analysis system prompt.
    Returns the model's text analysis. Falls back across all GEMINI_KEYS."""
    if not _gemini_keys:
        # Lazy-load keys from env if boot() wasn't called yet
        _reload_keys()
    if not _gemini_keys:
        return "[vision] No Gemini API keys available."

    payload = {
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{
            "role": "user",
            "parts": [
                {"inline_data": {"mime_type": "image/png", "data": image_b64}},
                {"text": question},
            ],
        }],
        "generationConfig": {
            "maxOutputTokens": max_tokens,
            "temperature": 0.1,
            "thinkingConfig": {"thinkingBudget": 4096},  # light thinking for vision
        },
    }
    data = json.dumps(payload).encode("utf-8")

    for key in _gemini_keys:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{GEMINI_VISION_MODEL}:generateContent?key={key}"
        )
        try:
            req = urllib.request.Request(
                url, data=data,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                resp = json.loads(r.read())
                cands = resp.get("candidates", [])
                if cands:
                    parts = cands[0].get("content", {}).get("parts", [])
                    text = " ".join(p.get("text", "") for p in parts if "text" in p)
                    if text.strip():
                        return text.strip()
        except urllib.error.HTTPError as e:
            _log(f"Gemini vision HTTP {e.code} on key ...{key[-6:]}")
            if e.code in (400, 401, 403):
                break  # payload error, don't rotate
            continue
        except Exception as e:
            _log(f"Gemini vision error: {e}")
            continue

    return "[vision] Gemini vision call failed across all keys."


def _reload_keys():
    """Pull GEMINI_KEYS from environment if not yet injected."""
    global _gemini_keys
    keys = []
    for i in range(1, 10):
        k = os.environ.get("GEMINI_KEY" if i == 1 else f"GEMINI_KEY_{i}", "")
        if k:
            keys.append(k)
    _gemini_keys = keys


# ── Core: Claude synthesis pass ────────────────────────────────────────────────

def _claude_synthesize(gemini_extraction: str, question: str,
                       context: str = "") -> str:
    """Given Gemini's visual extraction, run Claude subprocess for deep reasoning.
    Returns Claude's interpretation. Falls back gracefully if subprocess unavailable."""
    if not _claude_consult_fn:
        # Try importing directly
        try:
            from model_router import claude_code_consult as _cc
            fn = _cc
        except Exception:
            return ""
    else:
        fn = _claude_consult_fn

    system = """You are Apollo's strategic reasoning engine. You receive visual data
extracted by Gemini (which can see images) and provide deep analysis.

Your role: take raw chart/visual data and turn it into actionable insight.
Be direct. Be specific. If you see a setup, name it. If there's a risk, flag it.
Connect what you see to the investment thesis and business context."""

    prompt = f"""Gemini vision extracted this from an image:

--- VISUAL EXTRACTION ---
{gemini_extraction}
--- END EXTRACTION ---

{f"Context: {context}" if context else ""}

Question: {question}

Provide your deep analysis. What does this data mean? What's the signal?
What should Iron Mind do with this information?"""

    try:
        result = fn(prompt, system=system, timeout_sec=120)
        return result.strip() if result else ""
    except Exception as e:
        _log(f"Claude synthesis failed: {e}")
        return ""


# ── Image utilities ────────────────────────────────────────────────────────────

def _file_to_b64(path: str) -> str:
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("utf-8")


def _screenshot_browser_to_file(url: str = None) -> str:
    """Navigate to URL (if given) and take a browser screenshot. Returns file path."""
    if not _browser_mod:
        return ""
    try:
        if url:
            nav = _browser_mod.browser_navigate(url, timeout_ms=15000)
            if not nav.get("ok"):
                _log(f"Navigation failed: {nav.get('error', '')}")
                return ""
            time.sleep(2.5)  # let charts render

        result = _browser_mod.browser_screenshot(full_page=False)
        if result.get("ok") and result.get("saved_to"):
            return result["saved_to"]
    except Exception as e:
        _log(f"Browser screenshot failed: {e}")
    return ""


def _screenshot_screen_to_file() -> str:
    """Take a desktop screenshot. Returns file path."""
    if not _pc_mod:
        return ""
    try:
        result = _pc_mod.screenshot()
        if result.get("ok") and result.get("saved_to"):
            return result["saved_to"]
    except Exception as e:
        _log(f"Desktop screenshot failed: {e}")
    return ""


# ── Image classification (fast) ────────────────────────────────────────────

_CLASSIFY_SYSTEM = (
    "You are an image classifier. Respond with EXACTLY ONE word — no punctuation, "
    "no explanation. Choose from: chart, job_site, document, food, receipt, whiteboard, other.\n"
    "chart = financial/trading charts, stock graphs, technical analysis screens\n"
    "job_site = construction sites, furniture installation, work in progress, warehouse, crew\n"
    "document = contracts, estimates, invoices, forms, permits, text documents, PDFs, business papers\n"
    "food = meals, food items, ingredients, restaurant plates\n"
    "receipt = store receipts, expense receipts, purchase confirmations\n"
    "whiteboard = whiteboards, planning boards, sticky note walls, hand-drawn diagrams\n"
    "other = everything else"
)

_CLASSIFY_VALID = {"chart", "job_site", "document", "food", "receipt", "whiteboard", "other"}


def classify_image(image_b64: str) -> str:
    """Fast Gemini classification of image type.

    Returns one of: chart | job_site | document | food | receipt | whiteboard | other
    Uses a minimal 10-token response to keep latency under 1.5 seconds.
    Falls back to 'other' on any error.
    """
    try:
        result = _gemini_vision_call(
            image_b64,
            "What is this image? Reply with exactly one word from the list.",
            system=_CLASSIFY_SYSTEM,
            max_tokens=10,
        )
        word = result.strip().lower().split()[0] if result.strip() else "other"
        # Strip any punctuation Gemini might sneak in
        word = word.rstrip(".,;:!?")
        return word if word in _CLASSIFY_VALID else "other"
    except Exception as e:
        _log(f"classify_image error (defaulting to 'other'): {e}")
        return "other"


# ── Public tools ───────────────────────────────────────────────────────────────

def analyze_chart(ticker: str, question: str = "",
                  timeframe: str = "6mo", deep: bool = True) -> dict:
    """Navigate to a stock/crypto chart, take a screenshot, and run the
    two-model chain (Gemini vision -> Claude reasoning) on it.

    Args:
        ticker:    stock ticker or crypto symbol (e.g. "AAPL", "BTC-USD")
        question:  specific question about the chart (optional)
        timeframe: chart period — 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y (default: 6mo)
        deep:      if True, pipe Gemini output through Claude for deeper analysis

    Returns dict with gemini_analysis, claude_synthesis, combined_insight
    """
    if not _browser_mod:
        return {"ok": False, "error": "Browser module not available. Start Iron Mind with browser tools."}

    ticker = ticker.upper().strip()
    q = question or f"Analyze this chart for {ticker}. What is the trend? Any notable patterns or signals?"

    # Yahoo Finance chart URL — no login required, loads chart data cleanly
    url = f"https://finance.yahoo.com/chart/{ticker}?period1=0&period2=9999999999&interval=1d&range={timeframe}"
    _log(f"Navigating to chart: {ticker} ({timeframe})")

    path = _screenshot_browser_to_file(url)
    if not path:
        return {"ok": False, "error": f"Could not take screenshot of {ticker} chart."}

    try:
        b64 = _file_to_b64(path)
    except Exception as e:
        return {"ok": False, "error": f"Could not read screenshot: {e}"}

    _log(f"Running Gemini vision on {ticker} chart...")
    gemini_out = _gemini_vision_call(
        b64, q,
        system=FINANCIAL_VISION_SYSTEM,
        max_tokens=2048
    )

    claude_out = ""
    if deep and gemini_out and not gemini_out.startswith("[vision]"):
        _log(f"Running Claude synthesis on {ticker} chart data...")
        claude_out = _claude_synthesize(
            gemini_out, q,
            context=f"Ticker: {ticker}, Timeframe: {timeframe}"
        )

    combined = ""
    if claude_out:
        combined = f"GEMINI (what it sees):\n{gemini_out}\n\nCLAUDE (what it means):\n{claude_out}"
    else:
        combined = gemini_out

    return {
        "ok": True,
        "ticker": ticker,
        "timeframe": timeframe,
        "screenshot_path": path,
        "gemini_analysis": gemini_out,
        "claude_synthesis": claude_out,
        "analysis": combined,
        "timestamp": datetime.now().isoformat(),
    }


def analyze_image_file(path: str, question: str,
                       deep: bool = True, context: str = "") -> dict:
    """Analyze any saved image file using the two-model chain.

    Args:
        path:     absolute path to PNG, JPG, or similar image file
        question: what you want to know about the image
        deep:     if True, pipe Gemini output through Claude synthesis
        context:  optional business context to give Claude

    Returns dict with gemini_analysis, claude_synthesis, analysis
    """
    if not os.path.exists(path):
        return {"ok": False, "error": f"File not found: {path}"}

    # DEPRECATED PATH (2026-06-28): this routed to dead Gemini (call_gemini_vision). Vision is
    # NATIVE now — Opus on Max VIEWS images directly via the brain's Read tool (incoming media
    # is attached to the turn). Redirect instead of hitting a dead key, so this is never a
    # silent-failure landmine.
    return {"ok": False, "deprecated": True, "path": path,
            "error": ("analyze_image_file is retired (Gemini removed). Vision is native now: "
                      "READ the image file directly — Opus sees it. Attached photos/PDFs are "
                      "already viewable in the turn.")}

    try:  # noqa: unreachable — kept for reference, never executed
        b64 = _file_to_b64(path)
    except Exception as e:
        return {"ok": False, "error": f"Could not read image: {e}"}

    # Choose system prompt based on question keywords
    financial_keywords = {"chart", "stock", "price", "rsi", "macd", "trend",
                           "indicator", "candle", "support", "resistance",
                           "crypto", "bitcoin", "revenue", "graph", "dashboard"}
    q_lower = question.lower()
    use_financial = any(kw in q_lower for kw in financial_keywords)
    system = FINANCIAL_VISION_SYSTEM if use_financial else GENERAL_VISION_SYSTEM.format(question=question)

    _log(f"Analyzing image: {os.path.basename(path)}")
    gemini_out = _gemini_vision_call(b64, question, system=system, max_tokens=2048)

    claude_out = ""
    if deep and gemini_out and not gemini_out.startswith("[vision]"):
        claude_out = _claude_synthesize(gemini_out, question, context=context)

    combined = f"GEMINI:\n{gemini_out}\n\nCLAUDE:\n{claude_out}" if claude_out else gemini_out

    return {
        "ok": True,
        "path": path,
        "gemini_analysis": gemini_out,
        "claude_synthesis": claude_out,
        "analysis": combined,
    }


def analyze_screen_deep(question: str, deep: bool = True) -> dict:
    """Take a screenshot of the current screen and run dual-model analysis.

    Better than analyze_screenshot — uses the financial system prompt,
    2048 token output, and optionally Claude synthesis.

    Args:
        question: what you want to know about what's on screen
        deep:     if True, run Claude synthesis after Gemini extraction
    """
    path = _screenshot_screen_to_file()
    if not path:
        return {"ok": False, "error": "Could not take desktop screenshot. Is iron_mind_pc loaded?"}

    return analyze_image_file(path, question, deep=deep)


def visual_research(url: str, question: str, deep: bool = True) -> dict:
    """Navigate to a URL, take a screenshot, and run dual-model analysis.

    Useful for: dashboards, news sites, competitor pages, financial reports,
    any web content where the visual layout matters.

    Args:
        url:      full URL to navigate to
        question: what you want to extract or understand
        deep:     if True, run Claude synthesis after Gemini extraction
    """
    if not _browser_mod:
        return {"ok": False, "error": "Browser module not available."}

    _log(f"Visual research: {url}")
    path = _screenshot_browser_to_file(url)
    if not path:
        return {"ok": False, "error": f"Could not screenshot: {url}"}

    return analyze_image_file(path, question, deep=deep, context=f"URL: {url}")


# ── Tool schemas for iron_mind_v6 ──────────────────────────────────────────────

VISION_TOOL_IMPLS = {
    "analyze_chart":       analyze_chart,
    "analyze_image_file":  analyze_image_file,
    "analyze_screen_deep": analyze_screen_deep,
    "visual_research":     visual_research,
}

VISION_TOOL_SCHEMAS = [
    {
        "name": "analyze_chart",
        "description": (
            "Navigate to a stock or crypto chart, take a screenshot, and run full "
            "two-model visual analysis: Gemini Flash extracts what it sees (price, "
            "trend, indicators, patterns), then Claude reasons about what it means "
            "(signal strength, thesis alignment, risk flags). Use this whenever asked "
            "about a ticker's chart, technical setup, or price action. ALWAYS use this "
            "instead of trying to describe charts from memory."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "ticker":    {"type": "string", "description": "Stock or crypto ticker (e.g. 'AAPL', 'BTC-USD', 'SPY')"},
                "question":  {"type": "string", "description": "Specific question about the chart. Defaults to trend/pattern analysis."},
                "timeframe": {"type": "string", "description": "Chart period: 1d, 5d, 1mo, 3mo, 6mo, 1y, 2y, 5y. Default: 6mo"},
                "deep":      {"type": "boolean", "description": "Run Claude synthesis after Gemini extraction (default True)"},
            },
            "required": ["ticker"],
        },
    },
    {
        "name": "analyze_image_file",
        "description": (
            "Analyze any saved image file using the two-model chain. Use for screenshots "
            "of dashboards, PDFs, financial reports, CRM data, or any image saved to disk. "
            "Gemini sees the image and extracts data; Claude reasons about what it means."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path":     {"type": "string", "description": "Absolute path to the image file (PNG, JPG, etc.)"},
                "question": {"type": "string", "description": "What you want to know about the image"},
                "deep":     {"type": "boolean", "description": "Run Claude synthesis (default True)"},
                "context":  {"type": "string", "description": "Optional business context for Claude"},
            },
            "required": ["path", "question"],
        },
    },
    {
        "name": "analyze_screen_deep",
        "description": (
            "Take a screenshot of the current screen and run dual-model analysis. "
            "Smarter than analyze_screenshot — uses the financial system prompt, "
            "4x more output tokens, and Claude synthesis. Use when you need to understand "
            "what's on screen in depth: charts, dashboards, trade interfaces, documents."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "What you want to understand about what's on screen"},
                "deep":     {"type": "boolean", "description": "Run Claude synthesis (default True)"},
            },
            "required": ["question"],
        },
    },
    {
        "name": "visual_research",
        "description": (
            "Navigate to any URL, take a screenshot, and run dual-model analysis. "
            "Use for visual research on competitor sites, news articles with charts, "
            "financial dashboards, Robinhood/broker pages, or any web content where "
            "the visual layout matters as much as the text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url":      {"type": "string", "description": "Full URL to navigate to and analyze"},
                "question": {"type": "string", "description": "What you want to extract or understand"},
                "deep":     {"type": "boolean", "description": "Run Claude synthesis (default True)"},
            },
            "required": ["url", "question"],
        },
    },
]
