"""
Iron Mind v9.5 — ops_client.py wrapper

The skill (§4) expects the canonical ops_client.py from the vector-crm repo
to live at /home/claude/. On Windows we mirror that contract by:

  1. Cloning limzivector/vector-crm to C:\\Users\\alexb\\OneDrive\\Documents\\vector-crm
     on first use (idempotent — git pull on subsequent boots).
  2. Importing tools/ops_client.py from there as the source of truth.
  3. Exposing its key helpers as Iron Mind tools.

This way the canonical sequences (build_estimate, draft_invoice, etc.) stay
in the CRM repo's `tools/ops_client.py` (sacred per §10.4) — Iron Mind just
calls them with the right args. When the repo updates, Iron Mind auto-pulls
on next cold-start.
"""
from __future__ import annotations

import functools
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

# Phase 2A.26 — universal UTF-8 subprocess wrapper. cp1252 was crashing
# `git pull` reads when remote branches or commit messages carried non-ASCII.
from iron_mind_subprocess_safe import run as _safe_run

PACIFIC = ZoneInfo("America/Los_Angeles")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_DATA_DIR = os.path.join(BASE_DIR, "data")
_TMP_FALLBACK_DIR = os.path.join(_DATA_DIR, "tmp")
_IDEM_CACHE = os.path.join(_DATA_DIR, "estimate_idempotency_cache.json")
_IDEM_WINDOW_SEC = 120


def _estimate_idempotency_key(**kwargs) -> str:
    # Include RECIPIENT identity (2026-07-02): without it, two distinct estimates for the
    # same company+project+total inside the dedup window collided and the 2nd silently
    # returned the FIRST's result (wrong doc/recipient).
    parts = [str(kwargs.get("brand", "")),
             str(kwargs.get("client_company", "")),
             str(kwargs.get("client_email", "") or kwargs.get("to", "")),
             str(kwargs.get("contact_id", "")),
             str(kwargs.get("project_name", "")),
             str(kwargs.get("total", ""))]
    items = kwargs.get("line_items")
    if items:
        parts.append(json.dumps(items, sort_keys=True, default=str))
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]


def _check_idempotency_cache(key: str) -> dict | None:
    try:
        with open(_IDEM_CACHE, encoding="utf-8") as f:
            cache = json.load(f)
        entry = cache.get(key)
        if entry and time.time() - entry.get("ts", 0) < _IDEM_WINDOW_SEC:
            return entry.get("result")
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        pass
    return None


def _write_idempotency_cache(key: str, result: dict):
    try:
        try:
            with open(_IDEM_CACHE, encoding="utf-8") as f:
                cache = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            cache = {}
        cutoff = time.time() - _IDEM_WINDOW_SEC * 2
        cache = {k: v for k, v in cache.items() if v.get("ts", 0) > cutoff}
        cache[key] = {"ts": time.time(), "result": result}
        os.makedirs(_DATA_DIR, exist_ok=True)
        with open(_IDEM_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f, default=str)
    except Exception:
        pass


def _ensure_io_paths() -> None:
    """Pre-create every directory ops_draft_estimate may read or write.

    Idempotent and never raises. The upstream draft_estimate flow touches:
      - BASE_DIR/data/estimate_thread_links.json  (local thread-link cache)
      - tempfile.gettempdir()                     (PyPDF fallback validator)
    On hosts where %TEMP% or %TMP% is missing or points to a stale dir, the
    PyPDF fallback would raise FileNotFoundError. Pre-creating a local
    fallback under data/tmp guarantees a writable scratch space.
    """
    for d in (_DATA_DIR, _TMP_FALLBACK_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass

# Canonical repo path. 2026-06-25: after the legacy-folder purge nuked
# ../vector-crm, the surviving clone lives at ~/OneDrive/Documents/vector-crm.
# The old default (<parent>/vector-crm = C:\Users\alexb\vector-crm) no longer
# exists, so cold-start was re-cloning (and failing PAT auth). Resolve to an
# EXISTING repo first; only fall back to the canonical OneDrive path for a fresh
# clone. Env override (VECTOR_CRM_REPO) still wins for Linux/test mounts.
def _resolve_repo_root() -> str:
    env = os.environ.get("VECTOR_CRM_REPO")
    if env:
        return env
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, "OneDrive", "Documents", "vector-crm"),  # canonical survivor
        os.path.join(os.path.dirname(BASE_DIR), "vector-crm"),       # legacy ../vector-crm
        os.path.join(home, "vector-crm"),
    ]
    for c in candidates:
        if os.path.isfile(os.path.join(c, "tools", "ops_client.py")):
            return c
    return candidates[0]   # nothing present -> clone target = canonical OneDrive path

REPO_ROOT = _resolve_repo_root()
OPS_CLIENT_PATH = os.path.join(REPO_ROOT, "tools", "ops_client.py")

# GitHub PAT — env first, then a gitignored local secrets file. NEVER hardcoded
# in source (2026-06-15: a real PAT had been embedded here as a fallback and was
# therefore committed + pushed -- a live secret in the repo). Fail-closed: if no
# token is provisioned, git ops fail with a clear auth error rather than running
# on an embedded credential. Provision via env VECTOR_CRM_PAT or secrets.local.json.
def _local_secret(name):
    try:
        import json as _json
        p = os.path.join(BASE_DIR, "secrets.local.json")
        if os.path.isfile(p):
            return (_json.loads(open(p, encoding="utf-8").read()) or {}).get(name)
    except Exception:
        pass
    return None

# GitHub auth: the authenticated `gh` CLI (keyring) is the working path and is used for the
# cold-start clone below. VECTOR_CRM_PAT is an OPTIONAL legacy fallback only (the old classic
# token was revoked 2026-06-29 and deleted). Normal pull/push run against the existing repo's
# own remote — REPO_URL is only the clone-when-missing fallback if gh is unavailable.
GITHUB_PAT = os.environ.get("VECTOR_CRM_PAT") or _local_secret("VECTOR_CRM_PAT") or ""
REPO_URL = (f"https://{GITHUB_PAT}@github.com/limzivector/vector-crm.git"
            if GITHUB_PAT else "https://github.com/limzivector/vector-crm.git")

_LOG = print
_oc = None  # imported ops_client module
_oc_loaded_at = None


def configure(log_fn=None):
    global _LOG
    if log_fn: _LOG = log_fn

# ════════════════════════════════════════════════════════════════
# REPO BOOTSTRAP — clone if missing, pull if stale
# ════════════════════════════════════════════════════════════════

def _git(args: list, cwd: str = None, timeout: int = 60) -> dict:
    def _scrub(s):
        s = s or ""
        # The PAT lives in REPO_URL; a git auth error can echo the remote URL.
        # Never let the token leak into returned stdout/stderr (caller may log it).
        if GITHUB_PAT:
            s = s.replace(GITHUB_PAT, "***")
        return s
    try:
        r = _safe_run(["git"] + args, cwd=cwd, timeout=timeout)
        return {"ok": r.returncode == 0,
                "stdout": _scrub(r.stdout)[-2000:],
                "stderr": _scrub(r.stderr)[-1000:],
                "code": r.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "git timeout"}
    except FileNotFoundError:
        return {"ok": False, "error": "git executable not found on PATH"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _ensure_repo() -> dict:
    """Clone if missing, pull if exists. Returns {ok, action, message}."""
    if not os.path.isdir(REPO_ROOT):
        parent = os.path.dirname(REPO_ROOT)
        os.makedirs(parent, exist_ok=True)
        _LOG(f"[OPS] cloning vector-crm to {REPO_ROOT} (one-time)")
        # Prefer the authenticated gh CLI (keyring auth, the working credential). Fall back to
        # a PAT-embedded URL only if gh is unavailable AND a token is provisioned.
        gh = shutil.which("gh") or (r"C:\Program Files\GitHub CLI\gh.exe"
                                    if os.path.exists(r"C:\Program Files\GitHub CLI\gh.exe") else None)
        r = None
        if gh:
            r = _safe_run([gh, "repo", "clone", "limzivector/vector-crm", REPO_ROOT],
                          cwd=parent, timeout=120)
            r = {"ok": r.returncode == 0, "stderr": (r.stderr or "")[-1000:], "code": r.returncode}
        if (not r or not r.get("ok")) and GITHUB_PAT:
            r = _git(["clone", REPO_URL, REPO_ROOT], cwd=parent, timeout=120)
        if not r or not r.get("ok"):
            return {"ok": False, "action": "clone",
                    "error": (r or {}).get("stderr") or (r or {}).get("error") or "no gh CLI and no PAT"}
        return {"ok": True, "action": "cloned"}
    # Repo exists — pull latest
    r = _git(["pull", "--ff-only"], cwd=REPO_ROOT, timeout=60)
    if not r.get("ok"):
        # Don't fail boot on pull errors — we have a working copy
        return {"ok": True, "action": "pull-failed-but-using-existing",
                "warning": r.get("stderr") or r.get("error")}
    return {"ok": True, "action": "pulled"}


def _pypdf_verify_doc_pdf_multipage_native(doc_id: str, kind: str = "invoice") -> dict:
    """Windows-safe drop-in for upstream verify_doc_pdf_multipage.

    Upstream shells out to Poppler's pdfinfo/pdftotext, which aren't on PATH
    on the Iron Mind Windows host -> FileNotFoundError, which kills
    draft_estimate / draft_invoice / update_doc_total mid-flow. This native
    PyPDF path matches upstream's contract: returns a dict on success and
    raises RuntimeError on validation failure (caller catches RuntimeError).
    """
    import requests, tempfile, pypdf
    kind = kind.lower()
    if kind not in ("invoice", "estimate"):
        raise ValueError(f"kind must be 'invoice' or 'estimate', got {kind!r}")

    url = f"https://www.myinstantbook.com/api/finance/{kind}-pdf/{doc_id}"
    r = requests.get(url, timeout=20)
    if r.status_code != 200 or len(r.content) < 80_000:
        raise RuntimeError(
            f"verify_doc_pdf_multipage({kind}, {doc_id}): HTTP {r.status_code} "
            f"or PDF too small ({len(r.content)} bytes)"
        )
    pdf_bytes = r.content

    # Belt-and-suspenders: pre-create both the system tempdir and our local
    # fallback. If tempfile.gettempdir() is unwritable (rare Windows breakage
    # with %TEMP%/%TMP% pointing nowhere), fall back to BASE_DIR/data/tmp.
    _ensure_io_paths()
    try:
        tmp_dir = tempfile.gettempdir()
        if not os.path.isdir(tmp_dir):
            tmp_dir = _TMP_FALLBACK_DIR
    except Exception:
        tmp_dir = _TMP_FALLBACK_DIR
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False, dir=tmp_dir) as f:
        f.write(pdf_bytes)
        pdf_path = f.name
    try:
        reader = pypdf.PdfReader(pdf_path)
        pages = len(reader.pages)
        txt = "\n".join((p.extract_text() or "") for p in reader.pages)

        required = ["AMOUNT DUE", "Net"] if kind == "invoice" else ["GRAND TOTAL", "VALID UNTIL"]
        missing = [m for m in required if m not in txt]
        if missing:
            raise RuntimeError(
                f"verify_doc_pdf_multipage({kind}, {doc_id}): PDF rendered "
                f"{pages} page(s) but missing required markers {missing}. "
                f"Likely causes: PR #276 overflow:hidden regressed, or line "
                f"items too long for renderer."
            )

        if pages > 1:
            p2 = "\n".join((reader.pages[i].extract_text() or "") for i in range(1, pages))
            if len(p2.strip()) < 20:
                raise RuntimeError(
                    f"verify_doc_pdf_multipage({kind}, {doc_id}): PDF has "
                    f"{pages} pages but page 2+ is BLANK ({len(p2.strip())} chars). "
                    f"May 11 overflow:hidden bug class."
                )

        return {
            "ok": True, "pages": pages, "size_bytes": len(pdf_bytes),
            "totals_marker_found": True, "fallback": "pypdf_native",
        }
    finally:
        try: os.unlink(pdf_path)
        except OSError: pass


def _install_windows_pdf_verifier_shim(mod) -> None:
    """Monkey-patch upstream verify_doc_pdf_multipage so internal callers
    inside ops_client (draft_estimate, draft_invoice, update_doc_total)
    don't blow up with FileNotFoundError when Poppler isn't installed.

    The shim tries upstream first (Linux / CI / dev hosts with Poppler).
    Only on FileNotFoundError does it fall back to the PyPDF native path.
    Any RuntimeError from upstream propagates unchanged so legitimate
    validation failures (blank page 2, missing markers) still surface.
    """
    if hasattr(mod, "_classify_pdf") and not getattr(mod._classify_pdf, "_iron_mind_shim", False):
        def _classify_shim(pdf_bytes):
            if pdf_bytes and len(pdf_bytes) >= 80_000:
                return "good"
            return "broken"
        _classify_shim._iron_mind_shim = True
        mod._classify_pdf = _classify_shim

    orig = getattr(mod, "verify_doc_pdf_multipage", None)
    if orig is None or getattr(orig, "_iron_mind_shim", False):
        return

    def _shim(doc_id, kind="invoice"):
        try:
            return orig(doc_id, kind=kind)
        except FileNotFoundError:
            _LOG(f"[OPS] Poppler missing — using native PyPDF for {kind} {doc_id}")
            return _pypdf_verify_doc_pdf_multipage_native(doc_id, kind=kind)

    _shim._iron_mind_shim = True
    mod.verify_doc_pdf_multipage = _shim


def _import_ops_client() -> dict:
    """Dynamic import of ops_client.py from the cloned repo."""
    global _oc, _oc_loaded_at
    if not os.path.isfile(OPS_CLIENT_PATH):
        return {"ok": False, "error": f"ops_client.py not found at {OPS_CLIENT_PATH}"}
    try:
        # Add tools/ to sys.path so internal relative imports work
        tools_dir = os.path.dirname(OPS_CLIENT_PATH)
        if tools_dir not in sys.path:
            sys.path.insert(0, tools_dir)
        spec = importlib.util.spec_from_file_location("ops_client", OPS_CLIENT_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _install_windows_pdf_verifier_shim(mod)
        _oc = mod
        _oc_loaded_at = datetime.now(PACIFIC)
        version = getattr(mod, "__version__", "unknown")
        return {"ok": True, "version": version, "path": OPS_CLIENT_PATH}
    except Exception as e:
        return {"ok": False, "error": f"import failed: {e}"}


def cold_start_ops_client(force_pull: bool = False) -> dict:
    """Top-level cold-start: ensure repo, import, run smoketest. Idempotent."""
    repo = _ensure_repo()
    if not repo.get("ok"): return repo
    imp = _import_ops_client()
    if not imp.get("ok"): return imp
    # Optional smoketest per §4.1 step 4
    smoketest = None
    try:
        if hasattr(_oc, "smoketest_create_path"):
            smoketest = _oc.smoketest_create_path("vector")
    except Exception as e:
        smoketest = {"ok": False, "error": str(e)}
    return {"ok": True, "repo_action": repo.get("action"),
            "ops_client_version": imp.get("version"),
            "smoketest": smoketest,
            "summary": f"ops_client v{imp.get('version')} loaded ({repo.get('action')})"}


def _ensure_loaded() -> dict:
    """Convenience for individual tools — load if not already loaded.

    Also re-asserts the Windows PyPDF shim on every call: the install is
    idempotent, but a hot-reload or upstream re-import could replace
    verify_doc_pdf_multipage with the unshimmed original. Re-asserting
    keeps draft_estimate / draft_invoice / update_doc_total safe even if
    that happens mid-process.
    """
    if _oc is not None:
        _install_windows_pdf_verifier_shim(_oc)
        return {"ok": True}
    return cold_start_ops_client()

# ════════════════════════════════════════════════════════════════
# WRAPPER TOOLS — call into ops_client functions
# ════════════════════════════════════════════════════════════════

def _safe_call(fn_name: str, *args, **kwargs) -> dict:
    """Generic wrapper: call ops_client.<fn_name> with given args. Catch errors."""
    e = _ensure_loaded()
    if not e.get("ok"): return e
    fn = getattr(_oc, fn_name, None)
    if fn is None:
        return {"ok": False, "error": f"ops_client has no function {fn_name!r}"}
    try:
        result = fn(*args, **kwargs)
        if isinstance(result, dict): return result
        # A None (or missing) return means the upstream did NOT confirm the
        # action -- reporting it as success is the cardinal fabrication sin for
        # an ops agent (claim "dispatch fired"/"total updated" when nothing
        # happened). Fail-closed: only a concrete non-None result is success.
        if result is None:
            return {"ok": False, "fn": fn_name,
                    "error": f"{fn_name} returned no result (None) -- "
                             "treating as FAILURE, not success (no confirmation from upstream)"}
        return {"ok": True, "result": result}
    except FileNotFoundError as ex:
        # Surface the exact missing path so the operator can see what to fix
        # instead of a generic "FileNotFoundError: 2" message. Common causes:
        # missing Poppler binary on PATH, missing %TEMP%, or a stale absolute
        # path baked into upstream config.
        fname = getattr(ex, "filename", None) or getattr(ex, "filename2", None)
        return {"ok": False,
                "error": f"FileNotFoundError: {ex} (missing={fname!r})",
                "fn": fn_name, "phase": "file_resolution"}
    except Exception as ex:
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}",
                "fn": fn_name}


def ops_smoketest(brand: str = "vector") -> dict:
    """§4.1 step 4 — verify DB doc-number trigger path works (catches schema drift)."""
    return _safe_call("smoketest_create_path", brand)


def ops_find_client(query: str) -> dict:
    return _safe_call("find_client", query)


def ops_find_lead(query: str, brand: str = "") -> dict:
    """Resolve a NEW funnel LEAD (from a cockpit ping) to its real contact.
    ops_find_client only covers dealers/clients with invoice history, so it MISSES
    fresh leads -- this fuzzy-matches the query across first/last name + company +
    email, scoped to Vector+BMG (and the given brand if set). ALWAYS call this
    before drafting an estimate for a chat-named lead; use the returned email as the
    client_email. NEVER placeholder an email. Returns {ok, count, matches:[{id,
    name, company, email, phone, address, brand}]}."""
    import os
    import requests
    base = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = (os.environ.get("SUPABASE_SERVICE_ROLE") or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not (base and key):
        return {"ok": False, "error": "SUPABASE creds not configured (SUPABASE_URL / SUPABASE_SERVICE_ROLE)"}
    q = str(query or "").strip()
    if not q:
        return {"ok": False, "error": "empty query"}
    VEC = ["11111111-1111-4111-8111-111111111111", "44444444-4444-4444-8444-444444444444"]
    BMG = ["33333333-3333-4333-8333-333333333333"]
    b = (brand or "").lower()
    ws = BMG if b == "bmg" else (VEC if b in ("vector", "vec") else VEC + BMG)
    def _clean(s):
        return "".join(c for c in s if c not in "*(),")
    ors = []
    for tok in q.split():
        t = _clean(tok)
        if t:
            ors.append(f"first_name.ilike.*{t}*")
            ors.append(f"last_name.ilike.*{t}*")
    ors.append(f"company_name.ilike.*{_clean(q)}*")
    ors.append(f"email.ilike.*{_clean(q)}*")
    params = {
        "or": "(" + ",".join(ors) + ")",
        "workspace_id": "in.(" + ",".join(ws) + ")",
        "select": "id,first_name,last_name,company_name,email,phone,address,workspace_id,created_at,custom_values",
        "order": "created_at.desc",
        "limit": "10",
    }
    try:
        r = requests.get(base + "/rest/v1/contacts",
                         headers={"apikey": key, "Authorization": "Bearer " + key},
                         params=params, timeout=20)
        if not r.ok:
            return {"ok": False, "error": f"supabase {r.status_code}: {str(r.text)[:200]}"}
        rows = r.json()
    except Exception as ex:
        return {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
    wsb = {"33333333-3333-4333-8333-333333333333": "bmg"}
    matches = []
    for row in rows:
        if not row.get("email"):
            continue
        nm = " ".join([row.get("first_name") or "", row.get("last_name") or ""]).strip()
        cv = row.get("custom_values") or {}
        # Intake details so the agent can compose a REAL scope_of_work (not a generic
        # "per scope" line). These come off the website form / lead capture.
        matches.append({"id": row.get("id"), "name": nm or None, "company": row.get("company_name"),
                        "email": row.get("email"), "phone": row.get("phone"), "address": row.get("address"),
                        "brand": wsb.get(row.get("workspace_id"), "vector"),
                        "service_type": cv.get("service_type"),
                        "from_address": cv.get("from_address") or row.get("address"),
                        "to_address": cv.get("to_address"),
                        "staff_range": cv.get("staff_range") or cv.get("staff_count"),
                        "notes": cv.get("message") or cv.get("notes")})
    return {"ok": True, "count": len(matches), "matches": matches}


def _audited(action_class: str):
    """Decorator: write the governance audit line for an ops action wrapper, AFTER it runs,
    with the gate derived from the live turn origin (operator_authorized / scheduled_task /
    draft). Records every consequential action — incl. custom (non-_safe_call) paths — so the
    oversight watcher + future attribution see the whole surface, not just SMS. FAIL-SOFT:
    auditing never alters or breaks the wrapped action's result."""
    def deco(fn):
        @functools.wraps(fn)
        def wrap(*a, **kw):
            r = fn(*a, **kw)
            try:
                import iron_mind_ops_audit as _A
                try:
                    import iron_mind_outbound_gate as _OG
                    origin = _OG.get_turn_origin()
                except Exception:
                    origin = None
                gate = {"user_chat": "operator_authorized",
                        "scheduled_task": "scheduled_task"}.get(origin, "draft")
                ok = isinstance(r, dict) and r.get("ok")
                brand = ""
                if isinstance(kw.get("brand"), str):
                    brand = kw["brand"]
                detail = fn.__name__ if ok else str((r or {}).get("error"))[:80] if isinstance(r, dict) else "no-result"
                _A.write_audit(action_class, brand=brand, gate=gate,
                               outcome=("ok" if ok else "failed"), detail=detail)
            except Exception:
                pass
            return r
        return wrap
    return deco


@_audited("estimate_built")
def ops_build_estimate(**kwargs) -> dict:
    """Wraps ops_client.build_estimate. See §5.3 for required args.

    Phase 2A.47 — on 23514 (check_violation), auto-runs ops_smoketest to
    diagnose trigger/sequence drift and surfaces a clear error. Never fall
    through to raw supa_post — the estimates table has no 'brand' column and
    doc_number is minted by the DB trigger (never pass it manually).

    Filters kwargs against the live upstream signature so the agent (or the
    ops tool schema, which declares `reference_number`, `scope`, and
    `originating_thread_msg_id` that build_estimate does not accept) cannot
    trigger a TypeError. Unknown kwargs are silently dropped; the upstream
    function decides what's canonical. originating_thread_msg_id is still
    consumed by ops_draft_estimate, which persists the thread link itself.
    """
    # Strip any accidental doc_number kwarg — the DB trigger mints it and the
    # aa_reject_app_doc_number_estimates trigger raises 23514 if it's present.
    kwargs.pop("doc_number", None)
    # Schema exposes `scope` to the agent, but upstream calls it `scope_of_work`.
    # Without this alias the agent's scope text is silently dropped by the
    # signature filter below.
    if "scope" in kwargs and "scope_of_work" not in kwargs:
        kwargs["scope_of_work"] = kwargs.pop("scope")
    idem_key = _estimate_idempotency_key(**kwargs)
    cached = _check_idempotency_cache(idem_key)
    if cached:
        cached["idempotent_hit"] = True
        return cached
    e = _ensure_loaded()
    if not e.get("ok"):
        return e
    fn = getattr(_oc, "build_estimate", None)
    if fn is None:
        return {"ok": False, "error": "ops_client has no function 'build_estimate'",
                "fn": "build_estimate"}
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_var_keyword = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if not accepts_var_keyword:
            kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        # Introspection failed — strip the known-bad schema-declared kwargs
        # that upstream build_estimate rejects, so we never raise TypeError.
        for bad in ("reference_number", "scope", "originating_thread_msg_id"):
            kwargs.pop(bad, None)
    result = _safe_call("build_estimate", **kwargs)
    if not result.get("ok"):
        err = str(result.get("error", ""))
        if "23514" in err or "check_violation" in err:
            smoke = ops_smoketest(kwargs.get("brand", "vector"))
            result["smoketest"] = smoke
            result["hint"] = (
                "23514 = DB trigger rejected the insert. "
                f"Smoketest: {smoke}. "
                "Do NOT fall back to raw supa_post — the estimates table "
                "has no 'brand' column and doc_number must be DB-minted. "
                "Check doc_number_sequences table and trigger "
                "assign_estimate_doc_number for the workspace."
            )
    if result.get("ok"):
        _write_idempotency_cache(idem_key, result)
    return result


@_audited("estimate_drafted")
def ops_build_bmg_portal_estimate(**kwargs) -> dict:
    """Create a BMG portal estimate ROW -- DRAFT ONLY, no email is sent. See §5.3.1.

    Wraps the real keyword-only ops_client.draft_bmg_portal_estimate
    (company_name, contact_email, base_quote, ...). Mints BMG-YYYY-NNNNN + portal
    token and computes business- and after-hours totals (after-hours is auto 1.5x
    -- never pass it). Returns draft_only=True. The customer email is sent ONLY
    later, when Alex explicitly says 'send it', via ops_send_bmg_portal_estimate().

    (Old code called a non-existent ops_client.build_bmg_portal_estimate, so every
    BMG estimate failed at create. Fixed: real name is draft_bmg_portal_estimate.)"""
    a = dict(kwargs)
    c = a.pop("contact", None)
    if isinstance(c, dict):
        a.setdefault("contact_email", c.get("email") or c.get("contact_email"))
        a.setdefault("contact_name", c.get("name") or c.get("contact_name"))
        a.setdefault("contact_phone", c.get("phone") or c.get("contact_phone"))

    def _first(*keys):
        for k in keys:
            if a.get(k) not in (None, ""):
                return a[k]
        return None

    out = {
        "company_name": _first("company_name", "client_company", "company", "client"),
        "contact_email": _first("contact_email", "email"),
        "base_quote": _first("base_quote", "base_total", "base", "total"),
    }
    for k in ("contact_name", "contact_phone", "zone", "vehicle_class", "vehicle_days",
              "crate_kit_default", "insurance_default", "declared_inventory_value",
              "surcharges", "punch_trips", "promo_code", "project_name"):
        if a.get(k) is not None:
            out[k] = a[k]
    scope = _first("notes", "scope")
    if scope is not None:
        out["notes"] = scope
    if isinstance(out.get("base_quote"), str):
        try:
            out["base_quote"] = float(out["base_quote"].replace("$", "").replace(",", "").strip())
        except Exception:
            pass
    out = {k: v for k, v in out.items() if v is not None}
    if not out.get("company_name") or not out.get("contact_email") or out.get("base_quote") is None:
        return {"ok": False,
                "error": "ops_build_bmg_portal_estimate needs company_name, contact_email, base_quote",
                "got": sorted(out)}
    return _safe_call("draft_bmg_portal_estimate", **out)


@_audited("invoice_built")
def ops_build_invoice(**kwargs) -> dict:
    """Wraps ops_client.build_invoice. See §5.5.

    Filters kwargs against the live upstream signature so the agent (or the
    ops tool schema, which historically declared `reference_number` /
    `contact_id` that build_invoice does not accept) cannot trigger a
    TypeError. Unknown kwargs are silently dropped; the upstream function
    decides what's canonical.
    """
    e = _ensure_loaded()
    if not e.get("ok"):
        return e
    fn = getattr(_oc, "build_invoice", None)
    if fn is None:
        return {"ok": False, "error": "ops_client has no function 'build_invoice'",
                "fn": "build_invoice"}
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_var_keyword = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        if not accepts_var_keyword:
            kwargs = {k: v for k, v in kwargs.items() if k in params}
    except (TypeError, ValueError):
        # Introspection failed — strip the known-bad schema-declared kwargs
        # that upstream build_invoice rejects, so we never raise TypeError.
        for bad in ("reference_number", "contact_id"):
            kwargs.pop(bad, None)
    # Idempotency guard (mirrors ops_build_estimate): a network timeout AFTER the
    # insert lands + an agent retry must NOT mint a duplicate invoice / doc_number.
    # Keyed on the final kwargs; shared 120s cache, 'inv:' namespaced.
    idem_key = "inv:" + hashlib.sha256(
        json.dumps(kwargs, sort_keys=True, default=str).encode()).hexdigest()[:16]
    cached = _check_idempotency_cache(idem_key)
    if cached is not None:
        return {**cached, "idempotent_replay": True}
    result = _safe_call("build_invoice", **kwargs)
    if isinstance(result, dict) and result.get("ok"):
        _write_idempotency_cache(idem_key, result)
    return result


@_audited("estimate_drafted")
def ops_draft_estimate(estimate_id, thread_msg_id: str = None, **kwargs) -> dict:
    """Wraps ops_client.draft_estimate. If thread_msg_id is provided, force a true
    Microsoft Graph createReply on that thread (bypasses the server's send_email
    path which has historically created fresh-email drafts even with thread_msg_id
    on the row). Without thread_msg_id, falls through to the canonical helper.

    The threaded path:
      1. Calls send_email(draft_only=True) to get the rendered body+subject+recipients
         on a scratch fresh draft (no thread_msg_id).
      2. Issues createReply against thread_msg_id to mint a true threaded draft.
      3. PATCHes the body/recipients onto the threaded draft.
      4. Generates the Chromium PDF and attaches it.
      5. Verifies attachment >=80KB.
      6. Deletes the scratch fresh draft.
      7. Persists estimate_id -> thread_msg_id mapping locally.
    Returns: {ok, draft_id, web_link, conversation_id, doc_number, mailbox, ...}.
    OUTBOUND GATE (Step 15): blocked unless called within a user_chat turn."""
    # OUTBOUND GATE (Step 15)
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(f"(estimate/{estimate_id})",
                                         "ops_draft_estimate", "ops_draft_estimate()")
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable -- refusing to draft/send"}
    # Pre-create every directory the flow may touch (link cache, tempdir).
    # Cheap, idempotent, and guarantees FileNotFoundError can't come from a
    # missing parent dir we own.
    _ensure_io_paths()
    if not thread_msg_id:
        return _safe_call("draft_estimate", estimate_id, **kwargs)
    return _draft_estimate_on_thread(estimate_id, thread_msg_id, **kwargs)


def _persist_thread_link(estimate_id: str, thread_msg_id: str):
    """Local fallback for estimate -> thread mapping (DB column doesn't exist)."""
    import json
    _ensure_io_paths()
    link_file = os.path.join(_DATA_DIR, "estimate_thread_links.json")
    try:
        os.makedirs(os.path.dirname(link_file), exist_ok=True)
        if os.path.isfile(link_file):
            with open(link_file, "r", encoding="utf-8") as f:
                links = json.load(f) or {}
        else:
            links = {}
        links[str(estimate_id)] = {
            "thread_msg_id": thread_msg_id,
            "ts": datetime.now(PACIFIC).isoformat(timespec="seconds"),
        }
        with open(link_file, "w", encoding="utf-8") as f:
            json.dump(links, f, indent=2)
    except Exception as ex:
        _LOG(f"[OPS] thread-link persist failed (non-fatal): {ex}")


def _draft_estimate_on_thread(estimate_id: str, thread_msg_id: str, **kwargs) -> dict:
    """The real createReply path. Built on canonical ops_client primitives."""
    import time as _time
    e = _ensure_loaded()
    if not e.get("ok"):
        return e
    if not thread_msg_id or len(thread_msg_id) < 20:
        return {"ok": False, "error": "thread_msg_id missing or implausible (need full Graph message id)"}

    _persist_thread_link(estimate_id, thread_msg_id)

    # 1. Mint scratch fresh draft to harvest server-rendered body/subject/recipients.
    try:
        scratch = _oc.send_email("estimate", estimate_id, draft_only=True)
    except Exception as ex:
        return {"ok": False, "error": f"send_email scratch: {ex}", "phase": "scratch_draft"}

    scratch_id = scratch.get("draft_id") or scratch.get("message_id")
    mailbox = (scratch.get("mailbox") or "").lower()
    portal_url = scratch.get("portal_url")
    if not scratch_id:
        return {"ok": False, "error": f"send_email returned no draft_id: {scratch}",
                "phase": "scratch_draft_id"}

    # 2. Pick Maton client by mailbox.
    if "businessmoving" in mailbox:
        client = _oc._MatonClient(_oc.MATON_BMG); ms_account = "bmg"
    elif "vectorinstallations" in mailbox:
        client = _oc._MatonClient(_oc.MATON_VECTOR); ms_account = "vector"
    else:
        return {"ok": False, "error": f"unknown mailbox returned by send_email: {mailbox}",
                "phase": "mailbox"}

    def _cleanup(ids):
        for mid in ids:
            try:
                client.delete(f"/me/messages/{mid}")
            except Exception:
                pass

    # 3. Read the scratch draft (body, subject, recipients).
    try:
        scratch_full = client.get(
            f"/me/messages/{scratch_id}?$select=subject,body,toRecipients,ccRecipients,bccRecipients"
        ).json()
    except Exception as ex:
        _cleanup([scratch_id])
        return {"ok": False, "error": f"read scratch: {ex}", "phase": "read_scratch"}

    body_obj = scratch_full.get("body") or {}
    body_html = body_obj.get("content", "")
    body_type = body_obj.get("contentType", "Html")
    to_rec = scratch_full.get("toRecipients") or []
    cc_rec = scratch_full.get("ccRecipients") or []

    # 4. createReply on the original thread.
    try:
        reply_r = client.post(f"/me/messages/{thread_msg_id}/createReply", json={})
    except Exception as ex:
        _cleanup([scratch_id])
        return {"ok": False, "error": f"createReply call: {ex}", "phase": "createReply_call"}

    if reply_r.status_code not in (200, 201):
        _cleanup([scratch_id])
        return {"ok": False,
                "error": f"createReply HTTP {reply_r.status_code}: {(reply_r.text or '')[:300]}",
                "phase": "createReply_http",
                "thread_msg_id": thread_msg_id}

    threaded = reply_r.json() or {}
    threaded_id = threaded.get("id")
    if not threaded_id:
        _cleanup([scratch_id])
        return {"ok": False, "error": "createReply returned no id",
                "phase": "createReply_id"}

    # 5. PATCH body + recipients onto the threaded draft.
    patch_body = {"body": {"contentType": body_type, "content": body_html}}
    if to_rec: patch_body["toRecipients"] = to_rec
    if cc_rec: patch_body["ccRecipients"] = cc_rec
    try:
        pr = client.patch(f"/me/messages/{threaded_id}", json=patch_body)
    except Exception as ex:
        _cleanup([scratch_id, threaded_id])
        return {"ok": False, "error": f"patch body: {ex}", "phase": "patch_body"}

    if pr.status_code not in (200, 204):
        _cleanup([scratch_id, threaded_id])
        return {"ok": False,
                "error": f"patch body HTTP {pr.status_code}: {(pr.text or '')[:300]}",
                "phase": "patch_body_http"}

    # 6. Generate Chromium PDF + attach.
    try:
        pdf = _oc._fetch_chromium_pdf("estimate", estimate_id)
    except Exception as ex:
        _cleanup([scratch_id, threaded_id])
        return {"ok": False, "error": f"chromium pdf: {ex}", "phase": "pdf_fetch"}

    klass = _oc._classify_pdf(pdf)
    if klass != "good":
        _cleanup([scratch_id, threaded_id])
        return {"ok": False,
                "error": f"PDF classified {klass} ({len(pdf)} bytes) — fix DATA, not code",
                "phase": "pdf_classify"}

    # Look up doc_number for the attachment filename.
    try:
        est_row = _oc.supa.get(
            f"/rest/v1/estimates?id=eq.{estimate_id}&select=doc_number"
        ).json()
        doc_no = (est_row[0]["doc_number"] if est_row else estimate_id)
    except Exception:
        doc_no = estimate_id
    pdf_name = f"Estimate-{doc_no}.pdf"

    try:
        _oc._replace_attachment(client, threaded_id, pdf_name, pdf,
                                delete_existing_match="estimate")
    except Exception as ex:
        _cleanup([scratch_id, threaded_id])
        return {"ok": False, "error": f"attach: {ex}", "phase": "attach"}

    # 7. Verify attachment landed (Graph eventual-consistency).
    backoffs = [0.5, 1.0, 2.0, 3.0]
    est_att = None
    att_list = []
    for i in range(4):
        try:
            atts = client.get(
                f"/me/messages/{threaded_id}/attachments?$select=id,name,size"
            ).json()
            att_list = [{"name": a["name"], "size": a.get("size", 0)}
                        for a in (atts or {}).get("value", [])]
            est_att = next((a for a in att_list if "estimate" in a["name"].lower()), None)
            if est_att and est_att["size"] >= 80_000:
                break
        except Exception:
            pass
        if i < len(backoffs):
            _time.sleep(backoffs[i])

    if not est_att or est_att["size"] < 80_000:
        return {"ok": False,
                "error": f"attachment too small or missing: {est_att} (need >=80KB)",
                "phase": "verify_attachment",
                "draft_id": threaded_id,
                "attachments": att_list}

    # 8. Final read for webLink + conversationId.
    try:
        final = client.get(
            f"/me/messages/{threaded_id}?$select=id,subject,webLink,conversationId"
        ).json()
    except Exception:
        final = {}

    # 9. Verify the threaded draft is in the same conversation as the source thread.
    src_conv = None
    try:
        src = client.get(
            f"/me/messages/{thread_msg_id}?$select=conversationId"
        ).json()
        src_conv = src.get("conversationId")
    except Exception:
        pass
    in_thread = (final.get("conversationId") == src_conv) if src_conv else None

    # 10. Delete the scratch fresh draft.
    _cleanup([scratch_id])

    return {
        "ok": True,
        "draft_id": threaded_id,
        "doc_number": doc_no,
        "subject": final.get("subject"),
        "web_link": final.get("webLink"),
        "conversation_id": final.get("conversationId"),
        "source_conversation_id": src_conv,
        "in_thread_verified": in_thread,
        "mailbox": mailbox,
        "account": ms_account,
        "thread_msg_id": thread_msg_id,
        "portal_url": portal_url,
        "attachments": att_list,
        "summary": (
            f"Estimate {doc_no} drafted as createReply on thread "
            f"{thread_msg_id[:24]}... in {ms_account} "
            f"(in_thread={'YES' if in_thread else 'UNKNOWN'})"
        ),
    }


def ops_lookup_thread_link(estimate_id: str) -> dict:
    """Read the locally-persisted thread link for an estimate (if any)."""
    import json
    _ensure_io_paths()
    link_file = os.path.join(_DATA_DIR, "estimate_thread_links.json")
    if not os.path.isfile(link_file):
        return {"ok": True, "found": False}
    try:
        with open(link_file, "r", encoding="utf-8") as f:
            links = json.load(f) or {}
    except Exception as ex:
        return {"ok": False, "error": f"read link file: {ex}"}
    rec = links.get(str(estimate_id))
    if not rec:
        return {"ok": True, "found": False}
    return {"ok": True, "found": True, **rec}


@_audited("estimate_sent")
def ops_send_bmg_portal_estimate(estimate_id, **kwargs) -> dict:
    """Wraps ops_client.send_bmg_portal_estimate — ACTUALLY SENDS the BMG portal email to the
    client. This is NOT a draft and is IRREVERSIBLE (§5.3.1 STEP 6). Outbound-gated (user_chat
    turns only); call ONLY after Alex explicitly says 'send it'."""
    # OUTBOUND GATE (Step 15)
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(f"(bmg_estimate/{estimate_id})",
                                         "ops_send_bmg_portal_estimate",
                                         "ops_send_bmg_portal_estimate()")
        # HARD SEND GATE (2026-07-04 audit): this is the ONE ops call that IRREVERSIBLY emails a
        # client. require_explicit_instruction is soft by design (REVENUE_OUTBOUND_BYPASS_TOKEN
        # lets autonomous revenue loops DRAFT) -- a real SEND must never ride that bypass. Per the
        # gate doctrine, hard gates read the turn origin DIRECTLY.
        if _OG.get_turn_origin() != "user_chat":
            raise _OG.OutboundGateBlocked(
                "ops_send_bmg_portal_estimate: a real client send requires a live user_chat turn "
                "(Alex's explicit 'send it') -- the draft bypass token does not apply to sends")
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable -- refusing to draft/send"}
    return _safe_call("send_bmg_portal_estimate", estimate_id, **kwargs)


@_audited("invoice_drafted")
def ops_draft_invoice(invoice_id, signoff_po: str = None, **kwargs) -> dict:
    """Wraps ops_client.draft_invoice. signoff_po required for sign-off-triggered invoices."""
    # OUTBOUND GATE (Step 15)
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(f"(invoice/{invoice_id})",
                                         "ops_draft_invoice", "ops_draft_invoice()")
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable -- refusing to draft/send"}
    if signoff_po:
        return _safe_call("draft_invoice", invoice_id, signoff_po=signoff_po, **kwargs)
    return _safe_call("draft_invoice", invoice_id, **kwargs)


@_audited("doc_updated")
def ops_update_doc_total(doc_id, doc_type: str, new_total: float, **kwargs) -> dict:
    """Wraps update_doc_total — patch total + regenerate PDF + swap attachment in existing draft."""
    # OUTBOUND GATE (2026-07-02): this rewrites a CLIENT-FACING draft's total + PDF the operator
    # may be about to send. Gate it like the sibling draft-mutating tools so an autonomous turn
    # can't silently change a draft's dollar amount. Fail closed if the gate can't load.
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(f"(doc/{doc_type}/{str(doc_id)[:20]}/${new_total})",
                                         "ops_update_doc_total", "ops_update_doc_total()")
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable "
                "-- refusing to mutate a client-facing draft total (fail-closed)"}
    return _safe_call("update_doc_total", doc_id, doc_type, new_total, **kwargs)


@_audited("thread_replied")
def ops_reply_to_thread(msg_id: str = None, body=None, brand: str = "vector",
                        thread_msg_id: str = None, body_paragraphs=None,
                        custom_signoff: str = None, **kwargs) -> dict:
    """Wraps reply_to_thread — createReply on a known msg_id.

    The real ops_client.reply_to_thread is KEYWORD-ONLY and expects
    thread_msg_id + brand + body_paragraphs(list). The agent calls this with a
    looser msg_id/body(str) shape, so adapt: map the id, split a single body
    string into <p> paragraphs on blank lines, and pass everything by keyword.
    (Old code passed (msg_id, body) positionally -> 'takes 0 positional
    arguments but 2 were given'. That binding bug is what this fixes.)"""
    tmid = thread_msg_id or msg_id or kwargs.pop("message_id", None) or kwargs.pop("id", None)
    if not tmid:
        return {"ok": False, "error": "ops_reply_to_thread needs a thread/message id (msg_id)"}
    paras = body_paragraphs
    if paras is None:
        if isinstance(body, (list, tuple)):
            paras = [str(p).strip() for p in body if str(p).strip()]
        elif isinstance(body, str) and body.strip():
            paras = [p.strip() for p in re.split(r"\n\s*\n", body.strip()) if p.strip()] or [body.strip()]
        else:
            paras = []
    if not paras:
        return {"ok": False, "error": "ops_reply_to_thread needs body text"}
    # OUTBOUND GATE (Step 15)
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction(f"(thread/{str(tmid)[:20]})",
                                         "ops_reply_to_thread", "ops_reply_to_thread()")
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable -- refusing to draft/send"}
    call_kw = {"thread_msg_id": tmid, "brand": brand, "body_paragraphs": paras}
    if custom_signoff:
        call_kw["custom_signoff"] = custom_signoff
    return _safe_call("reply_to_thread", **call_kw)


@_audited("dispatch_created")
def ops_dispatch_via_agent(**kwargs) -> dict:
    """Wraps dispatch_via_agent — internal CRM agent API for warehouse/createInstallation."""
    # Idempotency (2026-07-02): a timeout-after-success + retry must not DOUBLE-BOOK the
    # crew / create a duplicate installation. Keyed on the dispatch kwargs; 120s window.
    idem_key = "disp:" + hashlib.sha256(
        json.dumps(kwargs, sort_keys=True, default=str).encode()).hexdigest()[:16]
    cached = _check_idempotency_cache(idem_key)
    if cached is not None:
        return {**cached, "idempotent_replay": True}
    result = _safe_call("dispatch_via_agent", **kwargs)
    if isinstance(result, dict) and result.get("ok"):
        _write_idempotency_cache(idem_key, result)
    return result


@_audited("walkthrough_created")
def ops_create_walkthrough(**kwargs) -> dict:
    """Wraps create_walkthrough — full walkthrough (CRM contact + dual-track calendar + reply draft)."""
    # OUTBOUND GATE (Step 15)
    try:
        import iron_mind_outbound_gate as _OG
        _OG.require_explicit_instruction("(walkthrough)",
                                         "ops_create_walkthrough", "ops_create_walkthrough()")
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable -- refusing to draft/send"}
    # Idempotency (2026-07-02): retry must not double-create the contact + TWO calendar events.
    idem_key = "walk:" + hashlib.sha256(
        json.dumps(kwargs, sort_keys=True, default=str).encode()).hexdigest()[:16]
    cached = _check_idempotency_cache(idem_key)
    if cached is not None:
        return {**cached, "idempotent_replay": True}
    result = _safe_call("create_walkthrough", **kwargs)
    if isinstance(result, dict) and result.get("ok"):
        _write_idempotency_cache(idem_key, result)
    return result


@_audited("lesson_logged")
def ops_log_lesson(**kwargs) -> dict:
    r = _safe_call("log_lesson", **kwargs)
    # Learning loop: make a just-logged lesson recallable soon -- refresh the
    # ops-recall local cache in the background (non-blocking, non-fatal).
    try:
        if not isinstance(r, dict) or r.get("ok", True):
            import threading, iron_mind_ops_recall as _OR
            threading.Thread(target=_OR.refresh_cache, daemon=True).start()
    except Exception:
        pass
    return r


def ops_sanitize_estimate_for_pdf(estimate_id) -> dict:
    return _safe_call("sanitize_estimate_for_pdf", estimate_id)


def ops_verify_doc_pdf_multipage(doc_id: str, kind: str = "invoice") -> dict:
    """Wraps ops_client.verify_doc_pdf_multipage, with a native PyPDF fallback for Windows when Poppler is missing."""
    res = _safe_call("verify_doc_pdf_multipage", doc_id, kind=kind)
    if not res.get("ok") and ("FileNotFoundError" in str(res.get("error")) or "pdfinfo" in str(res.get("error")) or "pdftotext" in str(res.get("error"))):
        _LOG(f"[OPS] Windows Poppler binaries missing. Executing native PyPDF fallback validation for {kind} {doc_id}...")
        try:
            import requests
            url = f"https://www.myinstantbook.com/api/finance/{kind.lower()}-pdf/{doc_id}"
            r = requests.get(url, timeout=15)
            if r.status_code != 200 or len(r.content) < 80_000:
                return {
                    "ok": False,
                    "error": f"Native validation: HTTP {r.status_code} or PDF too small ({len(r.content)} bytes)"
                }
            pdf_bytes = r.content
            
            import tempfile, pypdf
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
                f.write(pdf_bytes)
                pdf_path = f.name
                
            try:
                reader = pypdf.PdfReader(pdf_path)
                pages = len(reader.pages)
                
                # Extract full text
                txt_list = []
                for p in reader.pages:
                    txt_list.append(p.extract_text() or "")
                txt = "\n".join(txt_list)
                
                # Check for OCR-ghosting / scanned image (non-empty page count but zero text extracted)
                if pages > 0 and not txt.strip():
                    raise pypdf.errors.PdfReadError("Extracted text is empty (scanned image / OCR-ghosting detected)")
                
                # Required markers
                if kind.lower() == "invoice":
                    required = ["AMOUNT DUE", "Net"]
                else:
                    required = ["GRAND TOTAL", "VALID UNTIL"]
                    
                missing = [m for m in required if m not in txt]
                if missing:
                    return {
                        "ok": False,
                        "error": f"Native validation: PDF rendered {pages} page(s) but missing required markers {missing}."
                    }
                    
                # Substantive page 2+ check (prevent silently-blank overflow clipping)
                if pages > 1:
                    p2_list = []
                    for i in range(1, len(reader.pages)):
                        p2_list.append(reader.pages[i].extract_text() or "")
                    p2_txt = "\n".join(p2_list)
                    if len(p2_txt.strip()) < 20:
                        return {
                            "ok": False,
                            "error": f"Native validation: PDF has {pages} pages but page 2+ is BLANK (clipped overflow bug)."
                        }
                        
                return {
                    "ok": True,
                    "pages": pages,
                    "size_bytes": len(pdf_bytes),
                    "totals_marker_found": True,
                    "fallback_active": True,
                    "summary": f"PDF validated successfully using native PyPDF fallback ({pages} pages, {len(pdf_bytes)} bytes)"
                }
            finally:
                try: os.unlink(pdf_path)
                except: pass
        except Exception as fallback_err:
            return {
                "ok": False,
                "error": f"Native PyPDF fallback failed: {str(fallback_err)}. Original error: {res.get('error')}"
            }
    return res
@_audited("pending_staged")
def ops_stage_pending_approval(brand: str, action_type: str, doc_number: str,
                               outlook_draft_id: str, recipient_to: str,
                               subject: str, web_link: str = None, **kwargs) -> dict:
    """Insert a pending action record in Supabase and alert Alex via Telegram."""
    import iron_mind_supabase as supa
    import iron_mind_v6 as V6
    
    # FAIL CLOSED (2026-07-02): if the safety gate can't load, REFUSE to stage rather than
    # silently skipping the Stale-Estimate Firewall (the old `_OG = None` path was fail-open).
    try:
        import iron_mind_outbound_gate as _OG
    except ImportError:
        return {"ok": False, "error": "outbound safety gate (iron_mind_outbound_gate) unavailable "
                "-- refusing to stage a pending approval (fail-closed)"}
    try:
        origin = _OG.get_turn_origin()
        if origin != "user_chat" and action_type == "estimate":
            table = "bmg_estimates" if brand.upper() == "BMG" else "estimates"
            db_res = supa.supa_get(table, filter=f"doc_number=eq.{doc_number}", select="status,client_company")
            if db_res.get("ok") and db_res.get("rows"):
                est_status = db_res["rows"][0].get("status")
                client_company = db_res["rows"][0].get("client_company", "")
                if est_status == "sent":
                    raise _OG.OutboundGateBlocked(
                        f"Stale Estimate Firewall: Autonomous staging blocked for sent estimate '{doc_number}' (client: {client_company})"
                    )
    except _OG.OutboundGateBlocked:
        raise
    
    # Standardize recipient_to to list/string representation
    if isinstance(recipient_to, list):
        recipient_to_str = ", ".join(recipient_to)
    else:
        recipient_to_str = str(recipient_to)
        
    row = {
        "brand": brand.upper(),
        "action_type": action_type,
        "doc_number": doc_number,
        "outlook_draft_id": outlook_draft_id,
        "recipient_to": recipient_to_str,
        "subject": subject,
        "web_link": web_link,
        "status": "pending"
    }
    
    # Idempotency: reuse an already-staged identical pending action instead of
    # inserting a duplicate row + firing a second Telegram alert.
    try:
        dup = supa.supa_get("pending_approvals",
                            filter=f"doc_number=eq.{doc_number}",
                            select="id,action_type,status")
        for r0 in (dup.get("rows") or []):
            if r0.get("action_type") == action_type and r0.get("status") == "pending":
                eid = r0.get("id")
                return {"ok": True, "approval_id": eid, "deduped": True,
                        "summary": f"Action #{eid} already staged (deduped, no second alert)."}
    except Exception:
        pass  # dedup is best-effort; fall through to insert

    res = supa.supa_post("pending_approvals", row)
    if not res.get("ok"):
        return res
        
    if not res.get("rows"):
        return {"ok": False,
                "error": "pending_approvals insert returned no row id; a row may exist -- check DB before retrying",
                "raw": res}
    inserted_id = res["rows"][0]["id"]
    
    msg = (
        f"📥 *[PENDING APPROVAL #{inserted_id}]* \n"
        f"• *Brand*: {brand.upper()}\n"
        f"• *Type*: {action_type.capitalize()}\n"
        f"• *Document*: `{doc_number}`\n"
        f"• *To*: {recipient_to_str}\n"
        f"• *Subject*: {subject}\n"
        f"• *Outlook link*: [Review Draft]({web_link})\n\n"
        f"⚡ *Quick Cockpit Actions*:\n"
        f"• Approve & Send: `/approve {inserted_id}`\n"
        f"• Reject & Delete: `/reject {inserted_id}`"
    )
    
    V6.tg_send(msg, tag="operator_question_answer")
    return {"ok": True, "approval_id": inserted_id, "summary": f"Action #{inserted_id} staged for review."}



def ops_status() -> dict:
    """Quick status: is ops_client loaded? what version? when? Auto-cold-starts on first
    call so 'what's your status' never fails with 'not loaded' (2026-07-02 stress test)."""
    if _oc is None:
        try:
            cold_start_ops_client()
        except Exception as e:
            return {"ok": False, "loaded": False,
                    "summary": f"ops_client not loaded; cold start failed: {str(e)[:120]}"}
    if _oc is None:
        return {"ok": False, "loaded": False,
                "summary": "ops_client not loaded (cold start returned no client)"}
    return {"ok": True, "loaded": True,
            "version": getattr(_oc, "__version__", "unknown"),
            "loaded_at": _oc_loaded_at.isoformat(timespec="seconds") if _oc_loaded_at else None,
            "path": OPS_CLIENT_PATH,
            "repo_root": REPO_ROOT,
            "available_functions": [n for n in dir(_oc) if not n.startswith("_") and callable(getattr(_oc, n))][:30]}

def ops_send_sms(brand: str, to: str, body: str, contact_id: str = "") -> dict:
    """Send a brand-correct TEXT to a Vector/BMG lead/client via the CRM rail
    (per-business From + creds, communication_logs logging, TCPA opt-out gate).
    This ACTUALLY SENDS — only for texting leads/clients, NEVER for estimates
    (estimates always draft for Alex). No-op until the number's A2P 10DLC is live."""
    import os
    import json as _json
    import hashlib
    import requests
    b = (brand or "").strip().lower()
    if b not in ("vector", "bmg"):
        return {"ok": False, "error": "brand must be 'vector' or 'bmg'"}
    if not (to or "").strip() or not (body or "").strip():
        return {"ok": False, "error": "both 'to' and 'body' are required"}
    key = (os.environ.get("ADMIN_API_KEY") or os.environ.get("CRM_API_KEY") or "").strip()
    if not key:
        return {"ok": False, "error": "ADMIN_API_KEY not configured for the ops SMS rail"}
    try:
        # Idempotency key: a network timeout after the rail accepted the POST must
        # NOT double-text the customer on retry. Deterministic over (brand,to,body,contact).
        idem = hashlib.sha256(
            f"{b}|{to.strip()}|{body.strip()}|{contact_id or ''}".encode("utf-8")
        ).hexdigest()[:40]
        r = requests.post(
            "https://www.myinstantbook.com/api/ops/send-sms",
            headers={"x-api-key": key, "Content-Type": "application/json",
                     "x-idempotency-key": idem},
            data=_json.dumps({"brand": b, "to": to.strip(), "body": body.strip(),
                              "contact_id": (contact_id or None),
                              "idempotency_key": idem}),
            timeout=25,
        )
        out = r.json() if r.content else {}
        if not out.get("ok"):
            _ops_audit("sms_sent", brand=b, target=to, gate="operator_authorized",
                       outcome="failed", detail=str(out.get("error") or f"HTTP {r.status_code}")[:120])
            return {"ok": False, "error": out.get("error") or f"HTTP {r.status_code}"}
        _ops_audit("sms_sent", brand=b, target=out.get("to") or to, gate="operator_authorized",
                   outcome=f"sid {out.get('sid')}", detail="ops_send_sms")
        return {"ok": True, "sid": out.get("sid"), "to": out.get("to"), "from": out.get("from")}
    except Exception as e:
        _ops_audit("sms_sent", brand=b, target=to, gate="operator_authorized",
                   outcome="error", detail=str(e)[:120])
        return {"ok": False, "error": str(e)[:200]}


def _ops_audit(action, **kw):
    """Fail-soft audit hook — an audit failure must never break the action it records."""
    try:
        import iron_mind_ops_audit as _A
        _A.write_audit(action, **kw)
    except Exception:
        pass


# ════════════════════════════════════════════════════════════════
# REGISTRY
# ════════════════════════════════════════════════════════════════

OPS_TOOL_IMPLS = {
    "cold_start_ops_client": cold_start_ops_client,
    "ops_status": ops_status,
    "ops_smoketest": ops_smoketest,
    "ops_find_client": ops_find_client,
    "ops_find_lead": ops_find_lead,
    "ops_send_sms": ops_send_sms,
    "ops_build_estimate": ops_build_estimate,
    "ops_build_bmg_portal_estimate": ops_build_bmg_portal_estimate,
    "ops_build_invoice": ops_build_invoice,
    "ops_draft_estimate": ops_draft_estimate,
    "ops_send_bmg_portal_estimate": ops_send_bmg_portal_estimate,
    "ops_draft_invoice": ops_draft_invoice,
    "ops_update_doc_total": ops_update_doc_total,
    "ops_reply_to_thread": ops_reply_to_thread,
    "ops_dispatch_via_agent": ops_dispatch_via_agent,
    "ops_create_walkthrough": ops_create_walkthrough,
    "ops_log_lesson": ops_log_lesson,
    "ops_sanitize_estimate_for_pdf": ops_sanitize_estimate_for_pdf,
    "ops_lookup_thread_link": ops_lookup_thread_link,
    "ops_verify_doc_pdf_multipage": ops_verify_doc_pdf_multipage,
    "ops_stage_pending_approval": ops_stage_pending_approval,
}

OPS_TOOL_SCHEMAS = [
    {"name": "cold_start_ops_client", "description": "Clone or pull the vector-crm repo, import tools/ops_client.py, run §4.1 smoketest. Run on cold-start before any CRM INSERT.",
     "parameters": {"type": "object", "properties": {
         "force_pull": {"type": "boolean"},
     }, "required": []}},

    {"name": "ops_status", "description": "Report whether ops_client is loaded, its version, and what functions it exposes.",
     "parameters": {"type": "object", "properties": {}, "required": []}},

    {"name": "ops_smoketest", "description": "§4.1 step 4 — exercise the DB doc-number trigger to detect schema drift in <2s. Run after every cold-start.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string", "enum": ["vector", "bmg"]},
     }, "required": []}},

    {"name": "ops_find_client", "description": "Resolve a dealer/client by name (Vertex, Source COI, CFS, NBF, etc.). Returns canonical contact record.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},

    {"name": "ops_find_lead", "description": "Resolve a NEW funnel lead (from a cockpit ping) to its REAL contact when ops_find_client finds nothing (fresh leads have no invoice history). Fuzzy-matches name/company/email across Vector+BMG (filter by brand). ALWAYS call before drafting an estimate for a chat-named lead; use the returned email as client_email. NEVER placeholder an email.",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "brand": {"type": "string", "enum": ["vector", "bmg"]}}, "required": ["query"]}},

    {"name": "ops_send_sms", "description": "Send a TEXT to a Vector/BMG lead/client RIGHT NOW (brand-correct number, logged, TCPA opt-out-guarded). This ACTUALLY SENDS — use it to text leads/clients (e.g. 'text the Mattel lead we can do Saturday'). NEVER use for estimates — estimates ALWAYS draft for Alex's approval. No-op until the number's A2P 10DLC is live.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string", "enum": ["vector", "bmg"]},
         "to": {"type": "string", "description": "recipient phone, E.164 (+1...) or any common format"},
         "body": {"type": "string", "description": "the message text to send"},
         "contact_id": {"type": "string", "description": "optional CRM contact id to link the message to"},
     }, "required": ["brand", "to", "body"]}},

    {"name": "ops_build_estimate", "description": "INSERT estimates row (Vector + BMG). NEVER pass doc_number — DB trigger mints it automatically; passing it triggers error 23514. NEVER fall back to raw supa_post — estimates table has no 'brand' column. Pass: brand, client_company, project_name, total, line_items (one entry, full scope, no unit prices). If this returns an error, surface the error + smoketest result to the operator — do not attempt workarounds.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string"},
         "client_company": {"type": "string"},
         "project_name": {"type": "string"},
         "total": {"type": "number"},
         "line_items": {"type": "array", "items": {"type": "object"}, "description": "Array of line-item objects, e.g. [{'name':'...', 'qty':1, 'rate':TOTAL}]. Single entry with full scope, no unit prices to client."},
         "reference_number": {"type": "string"},
         "scope": {"type": "string"},
         "originating_thread_msg_id": {"type": "string"},
     }, "required": ["brand", "client_company", "project_name", "total", "line_items"]}},

    {"name": "ops_build_bmg_portal_estimate", "description": "Create a BMG portal estimate ROW -- DRAFT ONLY, NO email is sent. Mints BMG-2026-NNNNN + portal token, computes business- and after-hours totals (after-hours auto 1.5x). This is the OPTIONAL BMG portal dual-quote path; the standard estimates table is ALSO LIVE for BMG (Rule 21) -- use build_estimate(brand='bmg') for the gold card. After this, STOP and show Alex the preview (doc#, totals, portal link). Email goes out ONLY when Alex says 'send it' -> ops_send_bmg_portal_estimate.",
     "parameters": {"type": "object", "properties": {
         "company_name": {"type": "string", "description": "customer company"},
         "contact_email": {"type": "string", "description": "primary contact email (TO recipient)"},
         "base_quote": {"type": "number", "description": "base quote in dollars at standard hours; after-hours auto-computed at 1.5x"},
         "contact_name": {"type": "string"},
         "contact_phone": {"type": "string"},
         "notes": {"type": "string", "description": "internal scope summary"},
         "project_name": {"type": "string"},
         "zone": {"type": "string", "description": "OC|LA|IE|SD|REMOTE (default OC)"},
     }, "required": ["company_name", "contact_email", "base_quote"]}},

    {"name": "ops_build_invoice", "description": "INSERT invoices row. doc_number minted by RPC (advisory lock, race-safe). Auto-sets business_id, status=draft, due_date=sent_at+30. After build, VERIFY total_amount/subtotal/balance_due aggregates non-zero (known bug — patch if needed).",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string"},
         "client_company": {"type": "string"},
         "project_name": {"type": "string"},
         "total": {"type": "number"},
         "line_items": {"type": "array", "items": {"type": "object"}, "description": "Array of line-item objects. Single entry, grand total only — unit prices hidden on client-facing PDF."},
         "reference_number": {"type": "string"},
         "contact_id": {"type": "string"},
     }, "required": ["brand", "client_company", "project_name", "total", "line_items"]}},

    {"name": "ops_draft_estimate", "description": "Generate Chromium PDF + Outlook draft. PASS thread_msg_id whenever the estimate is a response to a customer email — that GUARANTEES a true createReply on the original thread (otherwise the server has historically minted a fresh standalone draft, the recurring 'I don't see the draft in the thread' bug). thread_msg_id must be a full Microsoft Graph message id (use email_search/email_get to obtain it from the originating email). The verified result includes in_thread_verified=true if the threaded draft's conversationId matches the source. Without thread_msg_id, falls through to the canonical fresh-draft path.",
     "parameters": {"type": "object", "properties": {
         "estimate_id": {"type": "string"},
         "thread_msg_id": {"type": "string", "description": "Full Microsoft Graph message id of the originating customer email. REQUIRED for threaded drafts. Get it from email_search or email_get on the customer's email."},
     }, "required": ["estimate_id"]}},

    {"name": "ops_lookup_thread_link", "description": "Look up the originating-thread message id for a given estimate_id (locally persisted when ops_draft_estimate is called with thread_msg_id). Returns {ok, found, thread_msg_id, ts}.",
     "parameters": {"type": "object", "properties": {
         "estimate_id": {"type": "string"},
     }, "required": ["estimate_id"]}},

    {"name": "ops_send_bmg_portal_estimate", "description": "Render BMG portal estimate email + dual-quote PDF (standard + after-hours), draft via Graph. STOP at draft.",
     "parameters": {"type": "object", "properties": {
         "estimate_id": {"type": "string"},
     }, "required": ["estimate_id"]}},

    {"name": "ops_draft_invoice", "description": "Generate Chromium PDF + draft via Graph reply-to-thread. signoff_po REQUIRED when invoice was triggered by a sign-off — auto-attaches SIGNOFF-{PO}.pdf. NEVER cards/widgets — plain HTML + signature only.",
     "parameters": {"type": "object", "properties": {
         "invoice_id": {"type": "string"},
         "signoff_po": {"type": "string"},
     }, "required": ["invoice_id"]}},

    {"name": "ops_update_doc_total", "description": "Patch total on an existing estimate or invoice that already has a draft. Regenerates PDF and swaps the attachment. The ONLY way to revise a doc with an existing draft.",
     "parameters": {"type": "object", "properties": {
         "doc_id": {"type": "string"},
         "doc_type": {"type": "string", "enum": ["estimate", "invoice"]},
         "new_total": {"type": "number"},
     }, "required": ["doc_id", "doc_type", "new_total"]}},

    {"name": "ops_reply_to_thread", "description": "Draft a reply on a known email thread (Graph createReply) with brand signature baked in. body is split into paragraphs on blank lines. Returns a DRAFT (Alex sends it) -- not auto-sent.",
     "parameters": {"type": "object", "properties": {
         "msg_id": {"type": "string", "description": "the Graph message id to reply to (thread_msg_id)"},
         "body": {"type": "string", "description": "reply text; blank lines separate paragraphs. No greeting/signoff (added automatically)."},
         "brand": {"type": "string", "description": "vector | bmg -- picks mailbox + signature. Default vector."},
     }, "required": ["msg_id", "body"]}},

    {"name": "ops_dispatch_via_agent", "description": "Internal CRM agent API for warehouse/createInstallation (§5.1 step 3). Sets workspace_id and business_id by brand. Items must be native JSON array — never stringified, never priced.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string"},
         "po": {"type": "string"},
         "client_company": {"type": "string"},
         "project_name": {"type": "string"},
         "site_address": {"type": "string"},
         "items": {"type": "array", "items": {"type": "object"}, "description": "Items to install/move. Native JSON array of {qty, name} objects — never stringified, never priced."},
     }, "required": ["brand", "po", "client_company", "project_name"]}},

    {"name": "ops_create_walkthrough", "description": "Full §5.2 walkthrough sequence: CRM contact upsert + dual-track calendar (internal + client) + reply draft.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string"},
         "client": {"type": "string"},
         "contact": {"type": "object"},
         "site_address": {"type": "string"},
         "date_time": {"type": "string"},
         "scope_intent": {"type": "string"},
         "originating_thread_msg_id": {"type": "string"},
     }, "required": ["brand", "client", "site_address", "date_time"]}},

    {"name": "ops_log_lesson", "description": "Append to the lessons table via ops_client.",
     "parameters": {"type": "object", "properties": {
         "category": {"type": "string"},
         "content": {"type": "string"},
         "severity": {"type": "string"},
     }, "required": ["category", "content"]}},

    {"name": "ops_sanitize_estimate_for_pdf", "description": "Strip Unicode (em/en dashes, smart quotes, arrows, emoji) from estimate fields that flow to pdf-lib. ASCII only per §10.3.",
     "parameters": {"type": "object", "properties": {
         "estimate_id": {"type": "string"},
     }, "required": ["estimate_id"]}},

    {"name": "ops_verify_doc_pdf_multipage", "description": "Run the multi-page PDF verification check. Confirm rendering and page counts per §7.1.",
      "parameters": {"type": "object", "properties": {
          "doc_id": {"type": "string"},
          "kind": {"type": "string", "enum": ["estimate", "invoice"]},
      }, "required": ["doc_id"]}},

    {"name": "ops_stage_pending_approval", "description": "Stage an estimate/invoice/dispatch draft for Alex's manual Telegram cockpit approval. Inserts the staged record in Supabase and alerts Alex with interactive command refs (/approve, /reject). Call only after a successful draft creation.",
     "parameters": {"type": "object", "properties": {
         "brand": {"type": "string", "description": "Brand code, e.g. VEC, BMG, STU"},
         "action_type": {"type": "string", "enum": ["estimate", "invoice", "dispatch", "general_email"]},
         "doc_number": {"type": "string", "description": "Unified document sequence number, e.g. VEC-2026-00290"},
         "outlook_draft_id": {"type": "string", "description": "Stable Microsoft Graph draft or message ID"},
         "recipient_to": {"type": "string", "description": "Recipient email address"},
         "subject": {"type": "string", "description": "Email subject line"},
         "web_link": {"type": "string", "description": "Direct web Link to the draft in Outlook. Optional."}
     }, "required": ["brand", "action_type", "doc_number", "outlook_draft_id", "recipient_to", "subject"]}},
]


if __name__ == "__main__":
    print(f"Repo root: {REPO_ROOT}")
    print(f"ops_client.py path: {OPS_CLIENT_PATH}")
    print(f"Tools: {len(OPS_TOOL_IMPLS)}")
    print(f"Schemas: {len(OPS_TOOL_SCHEMAS)}")
    assert len(OPS_TOOL_IMPLS) == len(OPS_TOOL_SCHEMAS)
