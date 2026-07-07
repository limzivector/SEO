"""
iron_mind_apply_migration.py — one-shot SQL migration applier (2026-06-24).

Pushes a .sql file straight to the Becerra Supabase Postgres via the Supabase
Management API (`/v1/projects/{ref}/database/query`), so schema changes never
require a manual trip to the dashboard SQL editor.

Why the Management API and not PostgREST: the service-role key only authorizes
PostgREST table/RPC traffic — it CANNOT run DDL. The Management API runs SQL as
the `postgres` role, which can. Auth = SUPABASE_PAT (a personal access token,
sbp_…). A browser-style User-Agent is required or Cloudflare 403s (code 1010).

Usage:
    python iron_mind_apply_migration.py sql/iron_memory_graph.sql
    python iron_mind_apply_migration.py --query "select 1"          # ad-hoc
    python iron_mind_apply_migration.py sql/foo.sql --verify "im_mem_nodes,im_mem_edges"

Idempotent by convention: the .sql files use CREATE … IF NOT EXISTS / CREATE OR
REPLACE, so re-running is safe. This module NEVER drops or deletes anything.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
import urllib.error

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_UA = "IronMind-Migrator/1.0 (+https://supabase.com)"


def _load_env() -> dict:
    """Merge process env with .env (process env wins). Never logs values."""
    env = dict(os.environ)
    envfile = os.path.join(BASE_DIR, ".env")
    if os.path.exists(envfile):
        for line in open(envfile, encoding="utf-8"):
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if k not in env:                       # process env takes priority
                env[k] = v.strip().strip('"').strip("'")
    return env


def _project_ref(env: dict) -> str:
    url = env.get("SUPABASE_URL", "")
    if not url:
        raise RuntimeError("SUPABASE_URL not set — cannot derive project ref")
    return url.split("//", 1)[-1].split(".", 1)[0]


def run_sql(sql: str, env: dict | None = None) -> dict:
    """Execute SQL via the Management API. Returns {ok, status, data|error}."""
    env = env or _load_env()
    pat = env.get("SUPABASE_PAT", "").strip()
    if not pat:
        return {"ok": False, "error": "SUPABASE_PAT not set"}
    ref = _project_ref(env)
    api = f"https://api.supabase.com/v1/projects/{ref}/database/query"
    body = json.dumps({"query": sql}).encode("utf-8")
    req = urllib.request.Request(api, data=body, method="POST", headers={
        "Authorization": f"Bearer {pat}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": _UA,
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            txt = r.read().decode()
            return {"ok": True, "status": r.status,
                    "data": json.loads(txt) if txt.strip() else None}
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code, "error": e.read().decode()[:1000]}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def apply_file(path: str, env: dict | None = None) -> dict:
    if not os.path.isabs(path):
        path = os.path.join(BASE_DIR, path)
    if not os.path.isfile(path):
        return {"ok": False, "error": f"file not found: {path}"}
    with open(path, encoding="utf-8") as f:
        sql = f.read()
    print(f"[MIGRATE] applying {os.path.relpath(path, BASE_DIR)} ({len(sql)} bytes) …")
    return run_sql(sql, env)


def verify_objects(names: list[str], env: dict | None = None) -> dict:
    """Confirm each relation/function name exists. Tables via pg_class, funcs via pg_proc."""
    out = {}
    for name in names:
        q = (f"select exists(select 1 from pg_class where relname='{name}') "
             f"or exists(select 1 from pg_proc where proname='{name}') as present;")
        r = run_sql(q, env)
        present = bool(r.get("ok") and r.get("data") and r["data"][0].get("present"))
        out[name] = present
    return out


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)

    env = _load_env()
    verify_csv = None
    if "--verify" in args:
        i = args.index("--verify")
        verify_csv = args[i + 1]
        args = args[:i] + args[i + 2:]

    if args and args[0] == "--query":
        r = run_sql(args[1], env)
    elif args:
        r = apply_file(args[0], env)
    else:
        r = {"ok": False, "error": "nothing to do"}

    print(json.dumps(r, indent=2)[:2000])

    if verify_csv:
        names = [n.strip() for n in verify_csv.split(",") if n.strip()]
        v = verify_objects(names, env)
        print("[VERIFY]", json.dumps(v))
        if not all(v.values()):
            sys.exit(2)
    sys.exit(0 if r.get("ok") else 1)
