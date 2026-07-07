"""Function-level dead-code finder (2026-06-09, lean pass 2).

CONSERVATIVE rule: a top-level function is a dead candidate ONLY if its name
appears exactly once (its own def) across every repo file -- .py, .md, .json,
.ps1, .js, .ts -- including inside string literals. Iron Mind dispatches tools
by STRING name (TOOLS registry, Gemini schemas, slash commands), so any string
mention counts as a live reference. What survives this filter is unreachable
by any mechanism short of getattr with a computed name.
"""
from __future__ import annotations
import ast
import io
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCAN_DEFS = [f for f in os.listdir(BASE) if f.endswith(".py")
             and not f.startswith("tests")]
REF_EXT = (".py", ".md", ".json", ".ps1", ".js", ".ts")
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "node_modules",
             "data", "logs", ".playwright-mcp", ".iron_mind_state"}

# Collect every file whose text counts as a reference source.
ref_files = []
for root, dirs, files in os.walk(BASE):
    dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
    for fn in files:
        if fn.endswith(REF_EXT):
            ref_files.append(os.path.join(root, fn))

texts = {}
for p in ref_files:
    try:
        texts[p] = io.open(p, encoding="utf-8", errors="replace").read()
    except Exception:
        pass

# Top-level defs in the live modules.
defs = {}  # name -> (file, lineno, end_lineno, n_lines)
for f in SCAN_DEFS:
    p = os.path.join(BASE, f)
    try:
        tree = ast.parse(texts.get(p) or io.open(p, encoding="utf-8").read())
    except Exception as e:
        print(f"[skip parse] {f}: {e}", file=sys.stderr)
        continue
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.decorator_list:
                continue  # decorator-registered (MCP handlers etc.) = live by framework
            n_lines = (node.end_lineno or node.lineno) - node.lineno + 1
            defs.setdefault(node.name, []).append((f, node.lineno, node.end_lineno, n_lines))

dead = []
for name, locs in defs.items():
    if len(locs) > 1:
        continue  # same name defined in multiple modules -- too ambiguous, skip
    if name.startswith("__"):
        continue
    pat = re.compile(r"\b" + re.escape(name) + r"\b")
    count = sum(len(pat.findall(t)) for t in texts.values())
    if count == 1:  # only its own def line
        f, lineno, end, n = locs[0]
        dead.append((n, f, lineno, end, name))

dead.sort(reverse=True)
total = sum(d[0] for d in dead)
print(f"{len(dead)} dead top-level functions, {total} lines total\n")
for n, f, lineno, end, name in dead:
    print(f"{n:>5} lines  {f}:{lineno}-{end}  {name}")
