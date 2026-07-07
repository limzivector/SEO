from __future__ import annotations
# -*- coding: utf-8 -*-
"""
Iron Mind v6.0 — Research / Grounding Tools

Real-world data sources the bot can reach into via function calls:
- USDA FoodData Central — exact macro lookups for foods
- NCBI E-utilities (PubMed) — peer-reviewed research search + abstracts
- wger — free exercise database (form cues, muscles, equipment)
- web_search via DuckDuckGo HTML — fallback general search
- web_fetch — urllib-based URL content retrieval

All implementations are network-aware with timeouts and graceful failure.
Results are cached on disk (data/research_cache.json) to avoid repeat API hits
and to work offline once a query has been seen.

API keys: USDA accepts DEMO_KEY (low limits, fine for dev). For production
volume, set USDA_API_KEY env var with a real key from api.data.gov.
"""

import json
import os
import re
import urllib.parse
import urllib.request
import urllib.error
import hashlib
from datetime import datetime
from zoneinfo import ZoneInfo

from iron_mind_web import (
    web_search as _web_search_impl,
    web_fetch as _web_fetch_impl,
    web_health_check as _web_health_check_impl,
    WEB_TOOL_SCHEMAS as _WEB_SCHEMAS
)

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_F = os.path.join(DATA_DIR, "research_cache.json")

USDA_API_KEY = os.environ.get("USDA_API_KEY", "DEMO_KEY")
HTTP_TIMEOUT = 12

# ════════════════════════════════════════════════════════════════
# RESPONSE CACHE — keep API hits down + work offline on repeats
# ════════════════════════════════════════════════════════════════

def _cache_key(source, query):
    h = hashlib.md5(f"{source}::{query}".encode("utf-8")).hexdigest()[:16]
    return f"{source}_{h}"

def _cache_get(source, query, max_age_hours=168):  # 1 week default
    try:
        if not os.path.exists(CACHE_F):
            return None
        with open(CACHE_F, "r", encoding="utf-8") as f:
            cache = json.load(f)
    except Exception:
        return None
    key = _cache_key(source, query)
    entry = cache.get(key)
    if not entry:
        return None
    try:
        ts = datetime.fromisoformat(entry["ts"])
        if (datetime.now(PACIFIC) - ts).total_seconds() / 3600 > max_age_hours:
            return None
    except Exception:
        return None
    return entry["result"]

def _cache_put(source, query, result):
    try:
        cache = {}
        if os.path.exists(CACHE_F):
            with open(CACHE_F, "r", encoding="utf-8") as f:
                cache = json.load(f)
    except Exception:
        cache = {}
    key = _cache_key(source, query)
    cache[key] = {
        "source": source,
        "query": query[:200],
        "ts": datetime.now(PACIFIC).isoformat(),
        "result": result,
    }
    # Evict oldest if over 500 entries
    if len(cache) > 500:
        sorted_keys = sorted(cache.keys(), key=lambda k: cache[k].get("ts", ""))
        for k in sorted_keys[:50]:
            del cache[k]
    try:
        tmp = CACHE_F + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CACHE_F)
    except Exception as e:
        print(f"[research/_cache_put] {e}", flush=True)

def _http_get_json(url, headers=None, timeout=HTTP_TIMEOUT):
    """GET URL, return parsed JSON. Returns dict with 'error' key on failure."""
    try:
        req = urllib.request.Request(url, headers=headers or {"User-Agent": "Iron-Mind/6.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}", "url": url}
    except urllib.error.URLError as e:
        return {"error": f"URL error: {e.reason}", "url": url}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "url": url}

def _http_get_text(url, headers=None, timeout=HTTP_TIMEOUT, max_chars=100000):
    """GET URL, return text. Returns dict with 'error' key on failure, or {'text': str, 'url': str}."""
    try:
        req = urllib.request.Request(url, headers=headers or {"User-Agent": "Iron-Mind/6.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            charset = "utf-8"
            ct = r.headers.get("Content-Type", "")
            m = re.search(r"charset=([\w-]+)", ct)
            if m: charset = m.group(1)
            try:
                text = raw.decode(charset, errors="replace")
            except Exception:
                text = raw.decode("utf-8", errors="replace")
            return {"text": text[:max_chars], "url": url, "truncated": len(text) > max_chars}
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}", "url": url}
    except urllib.error.URLError as e:
        return {"error": f"URL error: {e.reason}", "url": url}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}", "url": url}

# ════════════════════════════════════════════════════════════════
# USDA — exact food macros from the official US government database
# ════════════════════════════════════════════════════════════════

def usda_food_lookup(query: str, serving_grams: float = 100.0) -> dict:
    """Look up food macros in USDA FoodData Central. Returns top match's macros
    scaled to the requested serving size in grams. No more 'approximately' macro
    estimation — these are USDA-published values.

    Returns: {
        food_name, fdc_id, serving_grams,
        calories, protein_g, carbs_g, fat_g, fiber_g,
        per_100g: {...}, source_url
    }
    """
    cached = _cache_get("usda", f"{query}|{serving_grams}")
    if cached:
        cached["from_cache"] = True
        return cached

    base = "https://api.nal.usda.gov/fdc/v1/foods/search"
    params = urllib.parse.urlencode({
        "query": query,
        "pageSize": 5,
        "api_key": USDA_API_KEY,
    })
    data = _http_get_json(f"{base}?{params}")
    if "error" in data:
        return data
    foods = data.get("foods", [])
    if not foods:
        return {"error": f"no USDA results for '{query}'", "query": query}

    # Prefer Foundation > SR Legacy > Survey > Branded — Foundation has the best data
    type_priority = {"Foundation": 0, "SR Legacy": 1, "Survey (FNDDS)": 2, "Branded": 3}
    foods.sort(key=lambda f: type_priority.get(f.get("dataType", ""), 9))
    food = foods[0]

    # Pull nutrient values (per 100g standard)
    nutrients = {n.get("nutrientName", "").lower(): n.get("value") for n in food.get("foodNutrients", [])}
    cal = nutrients.get("energy", nutrients.get("energy (atwater general factors)", 0))
    pro = nutrients.get("protein", 0)
    carb = nutrients.get("carbohydrate, by difference", nutrients.get("carbohydrates", 0))
    fat = nutrients.get("total lipid (fat)", nutrients.get("total fat", 0))
    fiber = nutrients.get("fiber, total dietary", 0)

    scale = float(serving_grams) / 100.0
    result = {
        "food_name": food.get("description", "?"),
        "fdc_id": food.get("fdcId"),
        "data_type": food.get("dataType"),
        "serving_grams": serving_grams,
        "calories": round((cal or 0) * scale, 1),
        "protein_g": round((pro or 0) * scale, 1),
        "carbs_g": round((carb or 0) * scale, 1),
        "fat_g": round((fat or 0) * scale, 1),
        "fiber_g": round((fiber or 0) * scale, 1),
        "per_100g": {
            "calories": cal, "protein_g": pro, "carbs_g": carb, "fat_g": fat, "fiber_g": fiber
        },
        "source_url": f"https://fdc.nal.usda.gov/fdc-app.html#/food-details/{food.get('fdcId')}",
        "alternatives": [
            {"name": f.get("description"), "fdc_id": f.get("fdcId"), "type": f.get("dataType")}
            for f in foods[1:4]
        ],
    }
    _cache_put("usda", f"{query}|{serving_grams}", result)
    return result

def usda_food_compose(items: list) -> dict:
    """Compose a multi-ingredient meal from USDA lookups.
    items = [{"food": "chicken breast", "grams": 454}, {"food": "japanese squash", "grams": 800}]
    Returns the summed macros + per-item breakdown.
    """
    total = {"calories": 0.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 0.0, "fiber_g": 0.0}
    breakdown = []
    for item in items:
        r = usda_food_lookup(item.get("food", ""), item.get("grams", 100))
        if "error" in r:
            breakdown.append({"food": item.get("food"), "error": r["error"]})
            continue
        for k in total:
            total[k] += r.get(k, 0) or 0
        breakdown.append({
            "food": r["food_name"],
            "grams": item.get("grams", 100),
            "calories": r["calories"],
            "protein_g": r["protein_g"],
            "carbs_g": r["carbs_g"],
            "fat_g": r["fat_g"],
        })
    return {
        "total": {k: round(v, 1) for k, v in total.items()},
        "breakdown": breakdown,
    }

# ════════════════════════════════════════════════════════════════
# PUBMED — peer-reviewed research search
# ════════════════════════════════════════════════════════════════

def pubmed_search(query: str, max_results: int = 5) -> dict:
    """Search PubMed via NCBI E-utilities. Returns titles, abstracts, and links
    for top results. Use for grounding scientific claims (HRV, satiety,
    macronutrient timing, etc.).

    Two-step: esearch returns IDs, esummary returns metadata.
    """
    cached = _cache_get("pubmed", f"{query}|{max_results}")
    if cached:
        cached["from_cache"] = True
        return cached

    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    # Step 1: get PMIDs
    search_url = f"{base}/esearch.fcgi?" + urllib.parse.urlencode({
        "db": "pubmed",
        "term": query,
        "retmode": "json",
        "retmax": max_results,
        "sort": "relevance",
    })
    s = _http_get_json(search_url)
    if "error" in s:
        return s
    ids = s.get("esearchresult", {}).get("idlist", [])
    if not ids:
        return {"query": query, "results": [], "count": 0, "note": "no results — try broader keywords"}

    # Step 2: get summaries
    summary_url = f"{base}/esummary.fcgi?" + urllib.parse.urlencode({
        "db": "pubmed",
        "id": ",".join(ids),
        "retmode": "json",
    })
    sm = _http_get_json(summary_url)
    if "error" in sm:
        return sm
    results = []
    for pmid in ids:
        rec = sm.get("result", {}).get(pmid, {})
        if not rec: continue
        authors = [a.get("name") for a in rec.get("authors", [])[:3]]
        results.append({
            "pmid": pmid,
            "title": rec.get("title", ""),
            "authors": authors,
            "journal": rec.get("source", ""),
            "pub_date": rec.get("pubdate", ""),
            "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
        })
    out = {"query": query, "results": results, "count": len(results)}
    _cache_put("pubmed", f"{query}|{max_results}", out)
    return out

def pubmed_abstract(pmid: str) -> dict:
    """Fetch the full abstract for a PubMed ID."""
    cached = _cache_get("pubmed_abstract", pmid)
    if cached:
        cached["from_cache"] = True
        return cached

    url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id={pmid}&rettype=abstract&retmode=text"
    r = _http_get_text(url, max_chars=8000)
    if "error" in r:
        return r
    out = {"pmid": pmid, "abstract": r["text"], "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"}
    _cache_put("pubmed_abstract", pmid, out)
    return out

# ════════════════════════════════════════════════════════════════
# WGER — free exercise database (form cues, muscles, equipment)
# ════════════════════════════════════════════════════════════════

def exercise_lookup(name: str) -> dict:
    """Look up an exercise in wger's open database. Returns description,
    targeted muscles, equipment, and form notes. Use this to ground exercise
    selection or form coaching.
    """
    cached = _cache_get("wger", name)
    if cached:
        cached["from_cache"] = True
        return cached

    # wger search endpoint
    url = f"https://wger.de/api/v2/exercise/?language=2&search={urllib.parse.quote(name)}&limit=5"
    data = _http_get_json(url)
    if "error" in data:
        return data
    results = data.get("results", [])
    if not results:
        return {"error": f"no exercise results for '{name}'", "query": name}

    # Best match is usually first
    # If first result has empty description, search alternatives for a better one
    e = results[0]
    description = re.sub(r"<[^>]+>", "", e.get("description", "")).strip()
    if len(description) < 30:
        for alt in results[1:]:
            alt_desc = re.sub(r"<[^>]+>", "", alt.get("description", "")).strip()
            if len(alt_desc) >= 30:
                e = alt
                description = alt_desc
                break
    out = {
        "name": e.get("name", name),
        "description": description[:1000],
        "category_id": e.get("category"),
        "muscles": e.get("muscles", []),
        "muscles_secondary": e.get("muscles_secondary", []),
        "equipment": e.get("equipment", []),
        "url": f"https://wger.de/en/exercise/{e.get('id')}/view",
        "alternatives": [{"name": x.get("name"), "id": x.get("id")} for x in results[1:4]],
    }
    _cache_put("wger", name, out)
    return out

# ════════════════════════════════════════════════════════════════
# WEB SEARCH / FETCH — routed through Anthropic's stack for robustness
# ════════════════════════════════════════════════════════════════

def web_search(query: str, max_results: int = 5) -> dict:
    return _web_search_impl(query, max_results)

def web_fetch(url: str) -> dict:
    return _web_fetch_impl(url)

def web_health_check() -> dict:
    return _web_health_check_impl()

# ════════════════════════════════════════════════════════════════
# GBRAIN SEMANTIC SEARCH — CLI integration
# ════════════════════════════════════════════════════════════════

def gbrain_search(query: str, limit: int = 5) -> dict:
    """Search global semantic memory using the gbrain CLI.
    Returns matching code blocks, architectural decisions, and memory pages.
    """
    import subprocess
    import shutil
    if not shutil.which("gbrain"):
        return {"ok": False, "error": "gbrain CLI is not installed on the host system."}
    
    try:
        cmd = ["gbrain", "search", "--limit", str(limit), query]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            return {"ok": False, "error": res.stderr.strip() or f"gbrain exited with code {res.returncode}"}
        return {"ok": True, "results": res.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "gbrain search timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

def gbrain_code_def(symbol: str) -> dict:
    """Find the definition of a specific code symbol (class, function, or method)
    using the gbrain code-def CLI command.
    """
    import subprocess
    import shutil
    if not shutil.which("gbrain"):
        return {"ok": False, "error": "gbrain CLI is not installed on the host system."}
        
    try:
        cmd = ["gbrain", "code-def", symbol]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            return {"ok": False, "error": res.stderr.strip() or f"gbrain exited with code {res.returncode}"}
        return {"ok": True, "definition": res.stdout.strip()}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "gbrain code-def timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}

# ════════════════════════════════════════════════════════════════
# REGISTRY EXPORTS — used by iron_mind_tools.py to register Phase 2 tools
# ════════════════════════════════════════════════════════════════

RESEARCH_IMPLS = {
    "usda_food_lookup": usda_food_lookup,
    "usda_food_compose": usda_food_compose,
    "pubmed_search": pubmed_search,
    "pubmed_abstract": pubmed_abstract,
    "exercise_lookup": exercise_lookup,
    "web_search": web_search,
    "web_fetch": web_fetch,
    "web_health_check": web_health_check,
    "gbrain_search": gbrain_search,
    "gbrain_code_def": gbrain_code_def,
}

RESEARCH_SCHEMAS = [
    {"name": "usda_food_lookup",
     "description": "Look up exact macros for a food in the USDA FoodData Central database. ALWAYS use this when estimating meal macros instead of guessing. Returns calories, protein, carbs, fat, fiber for the requested serving size in grams.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Food name, e.g. 'chicken breast', 'japanese squash', 'jasmine rice cooked'"},
         "serving_grams": {"type": "number", "description": "Serving size in grams (default 100)"}
     }, "required": ["query"]}},
    {"name": "usda_food_compose",
     "description": "Compose a multi-ingredient meal by looking up each item in USDA. Returns total macros and per-item breakdown. Use this to log a meal accurately.",
     "parameters": {"type": "object", "properties": {
         "items": {"type": "array", "items": {"type": "object", "properties": {
             "food": {"type": "string"}, "grams": {"type": "number"}
         }, "required": ["food", "grams"]}}
     }, "required": ["items"]}},
    {"name": "pubmed_search",
     "description": "Search PubMed for peer-reviewed research. Returns top results with titles, authors, journals, links. Use when grounding scientific claims (HRV, satiety, macronutrient timing, recovery, sleep, etc.).",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string"},
         "max_results": {"type": "integer", "description": "Default 5"}
     }, "required": ["query"]}},
    {"name": "pubmed_abstract",
     "description": "Get full abstract text for a specific PubMed paper by PMID.",
     "parameters": {"type": "object", "properties": {
         "pmid": {"type": "string"}
     }, "required": ["pmid"]}},
    {"name": "exercise_lookup",
     "description": "Look up an exercise in the wger open database. Returns description, targeted muscles, equipment, form notes. Use to ground exercise selection or form coaching.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Exercise name, e.g. 'chest supported row', 'leg curl', 'bulgarian split squat'"}
     }, "required": ["name"]}},
    {"name": "gbrain_search",
     "description": "Search global semantic memory using the gbrain CLI. Returns ranked matching code blocks, past architectural decisions, and design notes. Use for semantic code queries and retrieving cross-session context.",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Semantic query or terms to search, e.g. 'circuit breaker' or 'how is Robinhood API initialized'"},
         "limit": {"type": "integer", "description": "Maximum number of search results (default 5)"}
     }, "required": ["query"]}},
    {"name": "gbrain_code_def",
     "description": "Find the definition of a specific code symbol (class, function, or method) in the workspace semantic index using gbrain code-def.",
     "parameters": {"type": "object", "properties": {
         "symbol": {"type": "string", "description": "Name of the symbol (class, function, method) to resolve"}
     }, "required": ["symbol"]}},
] + _WEB_SCHEMAS

__all__ = ["RESEARCH_IMPLS", "RESEARCH_SCHEMAS"]
