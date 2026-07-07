"""
iron_mind_web.py — Phase 2A.29.12.

Reliable web access via Anthropic's WebSearch + WebFetch tools, accessed
through the existing `claude_code_consult` subprocess. Anthropic owns
the anti-bot path on these tools — they don't hit captchas, don't 503
during Gemini storms, and return clean structured content.

Why this exists
===============
Iron Mind's existing web paths all have failure modes:
  • web_search_grounded (Gemini native) — 503s during Gemini storms
  • browser_navigate + Google — captchas, "unusual traffic" pages
  • browser_navigate + Yelp/etc — active anti-scraping
  • url_read for static URLs — fails on JS-rendered pages

Solution: spawn a Claude Code subprocess with --allowedTools
WebSearch,WebFetch and let it do the search/fetch through Anthropic's
stack. Zero marginal cost on Max plan; high reliability.

Public surface
==============
  configure(log_fn=None) -> None
  web_search(query, max_results=5) -> dict
  web_fetch(url, what_to_extract="full text") -> dict
  web_health_check() -> dict
  WEB_TOOL_IMPLS / WEB_TOOL_SCHEMAS
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

_LOG: Callable[[str], None] = print


def configure(log_fn: Callable[[str], None] | None = None) -> None:
    global _LOG
    if log_fn is not None:
        _LOG = log_fn


def _log(msg: str) -> None:
    try:
        _LOG(msg)
    except Exception:
        try:
            print(msg)
        except Exception:
            pass


def _claude_consult(prompt: str, allowed_tools: list[str],
                     timeout_sec: int = 60) -> dict:
    """Call iron_mind_claude.claude_code_consult with specific tools
    allowed. Returns the parsed result dict."""
    try:
        import iron_mind_claude as _CL
    except Exception as e:
        return {"ok": False,
                 "error": f"iron_mind_claude import failed: {e}"}
    try:
        out = _CL.claude_code_consult(
            prompt,
            timeout_sec=timeout_sec,
            allowed_tools=allowed_tools,
        )
    except Exception as e:
        return {"ok": False,
                 "error": f"claude_code_consult call failed: "
                          f"{type(e).__name__}: {e}"}
    return out if isinstance(out, dict) else {"ok": False,
                                               "error": "unexpected return",
                                               "raw": out}


def web_search(query: str, max_results: int = 5, *,
                timeout_sec: int = 60) -> dict:
    """Web search via Anthropic WebSearch.

    Spawns a Claude Code subprocess with --allowedTools WebSearch,
    asks it to search the query, returns the top results as structured
    JSON.

    Returns:
      {
        "ok": bool,
        "query": str,
        "results": [{"title": str, "url": str, "snippet": str}, ...],
        "duration_sec": float,
        "raw_text": str   # full Claude reply, in case parsing fails
      }
      or {"ok": False, "error": str}.
    """
    if not query or not isinstance(query, str):
        return {"ok": False, "error": "query must be a non-empty string"}
    q = query.strip()
    if not q:
        return {"ok": False, "error": "empty query"}
    n = max(1, min(20, int(max_results)))
    prompt = (
        f"Use your WebSearch tool to search for: {q}\n\n"
        f"Return ONLY a JSON array of the top {n} results, no prose, "
        f"no markdown fences. Shape:\n"
        f'[{{"title": "...", "url": "https://...", "snippet": "..."}}, ...]\n\n'
        f"If WebSearch returns no usable results, return an empty array "
        f"[]. Do NOT fabricate URLs or content."
    )
    started = time.time()
    out = _claude_consult(prompt, allowed_tools=["WebSearch"],
                            timeout_sec=timeout_sec)
    duration = round(time.time() - started, 2)
    if not out.get("ok"):
        return {
            "ok": False,
            "query": q,
            "duration_sec": duration,
            "error": out.get("error",
                              out.get("stderr_excerpt", "consult failed")),
            "raw_text": out.get("text", ""),
        }
    raw = out.get("text", "")
    # Extract JSON array — Claude may wrap in code fence or prose.
    results: list[dict] = []
    parsed = False
    # Strip code fences if present
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip(), flags=re.M)
    cleaned = re.sub(r"\s*```$", "", cleaned, flags=re.M)
    # Find first top-level [
    m = re.search(r"\[\s*[\{\]]", cleaned)
    if m:
        candidate = cleaned[m.start():]
        # Match balanced brackets
        depth = 0
        end = -1
        for i, ch in enumerate(candidate):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        if end > 0:
            try:
                results = json.loads(candidate[:end])
                parsed = True
            except Exception:
                pass
    if not parsed:
        # JSON parse failed — return raw text so caller can see what
        # Claude said. This is the honest "INSUFFICIENT_DATA" path.
        return {
            "ok": False,
            "query": q,
            "duration_sec": duration,
            "error": "WebSearch reply not JSON-parseable",
            "raw_text": raw[:2000],
        }
    # Sanity-trim
    trimmed = []
    for r in (results or [])[:n]:
        if not isinstance(r, dict):
            continue
        trimmed.append({
            "title": str(r.get("title", ""))[:200],
            "url": str(r.get("url", ""))[:500],
            "snippet": str(r.get("snippet", ""))[:600],
        })
    return {
        "ok": True,
        "query": q,
        "duration_sec": duration,
        "results": trimmed,
        "count": len(trimmed),
        "fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }


def web_fetch(url: str, *, what_to_extract: str = "full text",
               timeout_sec: int = 90) -> dict:
    """Fetch a URL via Anthropic WebFetch.

    Spawns a Claude Code subprocess with --allowedTools WebFetch, asks
    it to fetch the URL and extract the requested content.

    Args:
      url: the URL to fetch (any protocol — http/https)
      what_to_extract: free-text description of what to pull out. Default
        "full text" returns the readable content; pass "key facts and
        figures", "the top 3 quotes from the CEO", etc. for targeted
        extraction.

    Returns:
      {"ok": bool, "url": str, "content": str, "duration_sec": float}
      or {"ok": False, "error": str}.
    """
    if not url or not isinstance(url, str):
        return {"ok": False, "error": "url must be a non-empty string"}
    u = url.strip()
    if not (u.startswith("http://") or u.startswith("https://")):
        u = "https://" + u
    prompt = (
        f"Use your WebFetch tool to fetch:\n  {u}\n\n"
        f"Extract: {what_to_extract}\n\n"
        f"Return the extracted content as plain text. No JSON, no "
        f"markdown fences, no preamble. If WebFetch fails (404, "
        f"blocked, captcha, paywall, JS-only page), say 'WEBFETCH_FAILED' "
        f"followed by the specific failure mode. Do NOT fabricate "
        f"content."
    )
    started = time.time()
    out = _claude_consult(prompt, allowed_tools=["WebFetch"],
                            timeout_sec=timeout_sec)
    duration = round(time.time() - started, 2)
    if not out.get("ok"):
        return {
            "ok": False,
            "url": u,
            "duration_sec": duration,
            "error": out.get("error",
                              out.get("stderr_excerpt", "consult failed")),
        }
    raw = (out.get("text") or "").strip()
    if not raw:
        return {"ok": False, "url": u, "duration_sec": duration,
                 "error": "WebFetch returned empty content"}
    if raw.upper().startswith("WEBFETCH_FAILED"):
        return {"ok": False, "url": u, "duration_sec": duration,
                 "error": raw[:500]}
    return {
        "ok": True,
        "url": u,
        "duration_sec": duration,
        "content": raw[:20000],
        "content_chars": len(raw),
        "what_to_extract": what_to_extract,
        "fetched_at": datetime.now(PACIFIC).strftime("%Y-%m-%d %H:%M:%S"),
    }


def web_health_check() -> dict:
    """Probe — runs a synthetic WebSearch ('OpenAI') and reports timing.
    Used by /web_health slash command."""
    started = time.time()
    r = web_search("Anthropic Claude release notes", max_results=3,
                    timeout_sec=45)
    duration = round(time.time() - started, 2)
    return {
        "ok": r.get("ok", False),
        "duration_sec": duration,
        "result_count": r.get("count", 0),
        "first_url": ((r.get("results") or [{}])[0].get("url", "")
                       if r.get("results") else ""),
        "error": r.get("error"),
    }


WEB_TOOL_IMPLS: dict[str, Callable] = {
    "web_search": web_search,
    "web_fetch": web_fetch,
    "web_health_check": web_health_check,
}

WEB_TOOL_SCHEMAS: list[dict] = [
    {
        "name": "web_search",
        "description": (
            "Search the web via Anthropic's WebSearch (routed through "
            "claude_code_consult). High reliability — does NOT hit "
            "captchas, does NOT 503 during Gemini storms, does NOT "
            "scrape. Use this PREFERENTIALLY over browser_navigate / "
            "web_search_grounded for any web search Iron Mind needs to "
            "do (news, analyst commentary, recent events, public facts)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results": {"type": "integer",
                                  "description": "1-20, default 5"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch a specific URL via Anthropic's WebFetch. Handles JS-"
            "rendered pages, paywall detection, and structured "
            "extraction. Pass what_to_extract='full text' for a generic "
            "page read, or 'the top 3 takeaways from the analyst report' "
            "for targeted extraction. Returns WEBFETCH_FAILED on "
            "block/captcha/404 (never fabricates content)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "what_to_extract": {"type": "string",
                                      "description": "Default 'full text'"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "web_health_check",
        "description": ("Probe — synthetic WebSearch + duration. Use "
                         "to verify the web layer is operational."),
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
]

__all__ = [
    "configure",
    "web_search",
    "web_fetch",
    "web_health_check",
    "WEB_TOOL_IMPLS",
    "WEB_TOOL_SCHEMAS",
]
