"""
Iron Mind v7.0 — Native Gemini Tools

Wraps Google's first-party agent primitives as standard function-call tools:
  - web_search_grounded   → Gemini + Google Search grounding (real-time results, citations)
  - url_read              → Gemini + URL context (fetch + reason about a page in one call)
  - code_exec             → Gemini + Python sandbox (math, plotting, data analysis)
  - text_embed            → gemini-embedding-001 (vectors for episodic memory)

These replace ad-hoc tools (manual web fetch, custom shell math, etc.) with Google's
managed equivalents. Faster, more reliable, citation-grounded.

The wrappers do NOT use Iron Mind's existing gemini_call() because that function
serializes tools as functionDeclarations. Native tools (google_search, url_context,
code_execution) live as siblings, not nested. We build the request directly here.
"""
from __future__ import annotations

import json
import time
import urllib.request
import urllib.error
import urllib.parse

# These get injected at registration time by iron_mind_v6
_GEMINI_KEYS = []
_LOG = print

def configure(keys: list, log_fn=None):
    """Inject Gemini API keys + logger from iron_mind_v6.main()."""
    global _GEMINI_KEYS, _LOG
    _GEMINI_KEYS = list(keys)
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# LOW-LEVEL: direct Gemini call with native-tool support
# ════════════════════════════════════════════════════════════════

def _native_call(prompt: str, native_tools: list, model: str = "gemini-3.5-flash",
                 system: str = "", max_tokens: int = 4000, timeout: int = 60) -> dict:
    """Single-turn Gemini call with NATIVE built-in tools.
    native_tools: list like [{"google_search": {}}, {"url_context": {}}, {"code_execution": {}}].
    Returns the raw response dict; caller extracts text/groundingMetadata."""
    if not _GEMINI_KEYS:
        return {"error": "Gemini keys not configured"}
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": native_tools,
        "generationConfig": {
            "maxOutputTokens": max_tokens,
            "temperature": 0.7,
        },
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    data = json.dumps(payload).encode("utf-8")
    rotate_codes = (429, 500, 502, 503, 504)
    last_err = "unknown"
    for round_num in range(2):
        if round_num > 0: time.sleep(3 * round_num)
        for key_idx, key in enumerate(_GEMINI_KEYS):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            try:
                req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                body = ""
                try: body = e.read().decode()[:300]
                except: pass
                last_err = f"HTTP {e.code}: {body[:200]}"
                if e.code in rotate_codes:
                    _LOG(f"[GEMINI/native] {e.code} key#{key_idx+1}, rotating")
                    continue
                return {"error": last_err}
            except Exception as e:
                last_err = str(e)
                continue
    return {"error": last_err}


def _extract_text_and_sources(resp: dict) -> dict:
    """Parse a native-tool response into {text, sources, code_results}."""
    if "error" in resp:
        return {"ok": False, "error": resp["error"]}
    cands = resp.get("candidates", [])
    if not cands:
        return {"ok": False, "error": "no candidates"}
    cand = cands[0]
    parts = cand.get("content", {}).get("parts", []) or []
    text_parts = []
    code_results = []
    for p in parts:
        if "text" in p and not p.get("thought"):
            text_parts.append(p["text"])
        elif "executableCode" in p:
            code_results.append({"type": "code", "language": p["executableCode"].get("language", ""),
                                 "code": p["executableCode"].get("code", "")})
        elif "codeExecutionResult" in p:
            code_results.append({"type": "result",
                                 "outcome": p["codeExecutionResult"].get("outcome", ""),
                                 "output": p["codeExecutionResult"].get("output", "")})
    text = "\n".join(text_parts).strip()

    # Pull grounding citations (Google Search) if present
    sources = []
    gm = cand.get("groundingMetadata", {}) or {}
    chunks = gm.get("groundingChunks", []) or []
    for c in chunks:
        web = c.get("web", {})
        if web:
            sources.append({"title": web.get("title", ""), "url": web.get("uri", "")})
    return {"ok": True, "text": text, "sources": sources, "code_results": code_results}

# ════════════════════════════════════════════════════════════════
# WRAPPER TOOLS — what the main agent sees
# ════════════════════════════════════════════════════════════════

def web_search_grounded(query: str, max_results: int = 5) -> dict:
    """Use Gemini's built-in Google Search to answer `query` with live web results
    and citations. Faster + more reliable than manual web_fetch. Returns a synthesized
    answer plus a list of source URLs."""
    prompt = (
        f"Answer the following with help from Google Search. Be concise (under 250 words). "
        f"Inline-cite key facts with their source numbers. Question: {query}"
    )
    resp = _native_call(prompt, native_tools=[{"google_search": {}}], max_tokens=2000)
    parsed = _extract_text_and_sources(resp)
    if not parsed.get("ok"): return parsed
    return {
        "ok": True,
        "answer": parsed["text"][:5000],
        "sources": parsed["sources"][:max_results],
        "summary": f"web search '{query[:60]}': {len(parsed['sources'])} sources",
    }


def url_read(url: str, question: str = None) -> dict:
    """Fetch a URL and reason about its content via Gemini's url_context tool.
    Faster + cleaner than browser_navigate + browser_extract for read-only research.
    If `question` is provided, the model answers it. Otherwise it summarizes."""
    if question:
        prompt = f"Read this URL and answer concisely (under 250 words): {url}\n\nQuestion: {question}"
    else:
        prompt = f"Read this URL and summarize it concisely (under 250 words): {url}"
    resp = _native_call(prompt, native_tools=[{"url_context": {}}, {"google_search": {}}], max_tokens=2000)
    parsed = _extract_text_and_sources(resp)
    if not parsed.get("ok"): return parsed
    return {
        "ok": True,
        "url": url,
        "answer": parsed["text"][:5000],
        "sources": parsed["sources"][:5],
        "summary": f"read {url[:80]}",
    }


def code_exec(task: str, code_hint: str = None) -> dict:
    """Run Python in Gemini's sandbox to compute a result. Use for math, data analysis,
    plotting, anything that benefits from actual execution. Returns the answer + the
    code that was run + any output. Preferred over compute() for non-trivial work."""
    if code_hint:
        prompt = (
            f"Use Python (with code execution) to complete this task. "
            f"Suggested approach: {code_hint}\n\nTask: {task}\n\n"
            f"Run the code, then state the answer concisely."
        )
    else:
        prompt = f"Use Python (with code execution) to complete this task. Run code, then state the answer concisely.\n\nTask: {task}"
    resp = _native_call(prompt, native_tools=[{"code_execution": {}}], max_tokens=3000)
    parsed = _extract_text_and_sources(resp)
    if not parsed.get("ok"): return parsed
    return {
        "ok": True,
        "answer": parsed["text"][:5000],
        "code_results": parsed["code_results"][:6],
        "summary": f"code_exec: {task[:60]}",
    }

# ════════════════════════════════════════════════════════════════
# EMBEDDINGS — for episodic memory
# ════════════════════════════════════════════════════════════════

_EMBED_MODEL = "gemini-embedding-001"
_EMBED_DIM_DEFAULT = 768  # we request a smaller dimension to keep storage tight

def text_embed(text: str, output_dim: int = _EMBED_DIM_DEFAULT) -> dict:
    """Embed a string via gemini-embedding-001. Returns {ok, vector: [float], dim}.
    Used by iron_mind_memory for episodic storage + retrieval."""
    if not _GEMINI_KEYS:
        return {"ok": False, "error": "Gemini keys not configured"}
    if not text or not text.strip():
        return {"ok": False, "error": "empty text"}
    payload = {
        "model": f"models/{_EMBED_MODEL}",
        "content": {"parts": [{"text": text[:8000]}]},
        "outputDimensionality": output_dim,
    }
    data = json.dumps(payload).encode("utf-8")
    last_err = "unknown"
    for key_idx, key in enumerate(_GEMINI_KEYS):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{_EMBED_MODEL}:embedContent?key={key}"
        try:
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.loads(r.read())
            vec = resp.get("embedding", {}).get("values", [])
            if not vec:
                last_err = "no embedding in response"
                continue
            return {"ok": True, "vector": vec, "dim": len(vec)}
        except urllib.error.HTTPError as e:
            body = ""
            try: body = e.read().decode()[:200]
            except: pass
            last_err = f"HTTP {e.code}: {body}"
            if e.code in (429, 500, 502, 503, 504):
                continue
            return {"ok": False, "error": last_err}
        except Exception as e:
            last_err = str(e)
            continue
    return {"ok": False, "error": last_err}

# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

GEMINI_TOOL_IMPLS = {
    "web_search_grounded": web_search_grounded,
    "url_read": url_read,
    "code_exec": code_exec,
}

GEMINI_TOOL_SCHEMAS = [
    {"name": "web_search_grounded", "description": "Search the live web via Gemini's built-in Google Search and synthesize an answer with citations. Use for any 'what's the latest', 'current price', 'recent news', factual lookup that needs real-time grounding. Faster and more reliable than manual fetch + parse.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string"},
         "max_results": {"type": "integer", "description": "Cap on returned source URLs. Default 5."},
     }, "required": ["query"]}},

    {"name": "url_read", "description": "Fetch a URL and reason about its content in one call. Use for read-only research (article summaries, doc lookups, page Q&A). For interactive web work that requires clicking/typing, use the browser_* tools instead.",
     "parameters": {"type": "object", "properties": {
         "url": {"type": "string"},
         "question": {"type": "string", "description": "Optional specific question. If omitted, returns a summary."},
     }, "required": ["url"]}},

    {"name": "code_exec", "description": "Run Python in Gemini's sandbox to compute a result. Use for non-trivial math, data analysis, statistics, plotting, simulation. Preferred over compute() when the problem is more than a single arithmetic expression.",
     "parameters": {"type": "object", "properties": {
         "task": {"type": "string", "description": "What you want computed, in plain English."},
         "code_hint": {"type": "string", "description": "Optional approach hint, e.g. 'use scipy.stats'."},
     }, "required": ["task"]}},
]


if __name__ == "__main__":
    # Self-test (requires API keys configured externally)
    print("Module loaded. Tools:", len(GEMINI_TOOL_IMPLS))
    assert len(GEMINI_TOOL_IMPLS) == len(GEMINI_TOOL_SCHEMAS)
