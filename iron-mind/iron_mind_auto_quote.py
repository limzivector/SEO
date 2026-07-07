"""
iron_mind_auto_quote.py — the Operations agent's AUTO-QUOTE SEQUENCE (2026-07-03)

Makes the walkthrough quoting tool FLOW end to end. A rep submits a walkthrough on the CRM tool
-> a `quote_requests` row (pending). This is the IronMind wire that, on a cadence, drains that
queue into DRAFTED estimates + an owner ping.

The pricing/estimate/draft LOGIC is the single source of truth in the CRM repo
(tools/auto_quote.py + tools/ops_client.py). This module ONLY runs it and injects the live I/O:
  - an ATOMIC claim (one conditional PATCH pending->processing so two drainers can't double-draft),
  - the DEPLOYED pricing engine (/api/quote/price-inventory — the same lib/quote-pricing.ts),
  - build_estimate + draft_estimate (draft_only — NEVER sends to a client),
  - the owner Telegram ping.

Vector + BMG only (the processor + the pricing routes both enforce it). Draft-gated end to end.
Nothing here places an order or emails a client. Inert-safe: if the CRM clone isn't synced or the
pricing API isn't deployed yet, a cycle returns a clear status and leaves rows to retry — it never
fabricates a price or a send.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import iron_mind_ops_client as OPS


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── PHOTO -> INVENTORY (vision) ──────────────────────────────────────────────
# A walkthrough carries photos of the space. Opus (native vision, on Max OAuth = $0) READS them and
# returns a structured piece inventory {total_pieces, by_category}. That inventory then (a) drives
# crew-hours in the price engine so a 200-piece floor doesn't price like a 10-piece office, and
# (b) is woven into the client-facing scope narrative ("approximately N pieces including ..."). The
# estimate stays DRAFT — the owner reviews every number before anything is sent.

MAX_PHOTOS = 16                       # cap the vision batch (cost + latency guard)
_IMG_EXT = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png",
            "image/webp": ".webp", "image/gif": ".gif", "image/heic": ".heic"}
_INVENTORY_RE = re.compile(r"INVENTORY_JSON:\s*(\{.*\})", re.DOTALL)

_VISION_PROMPT = (
    "You are a senior moving/relocation estimator for Vector Installations and Business Moving "
    "Group. Below are photos from a client walkthrough of a space to be moved, relocated, "
    "decommissioned, or disposed of. READ every image file listed, then produce a MOVABLE-PIECE "
    "INVENTORY: count every distinct movable item and group by category (workstations, desks, "
    "chairs, file_cabinets, bookcases, conference_tables, cubicles, monitors, lockers, sofas, "
    "shelving, misc). Count what you can SEE; do not invent items for areas not shown. If a photo "
    "is unusable (blurry, not a space), ignore it.\n\n"
    "Return ONE line, nothing after it:\n"
    "INVENTORY_JSON: {\"total_pieces\": <int>, \"by_category\": {\"<cat>\": <int>, ...}, "
    "\"confidence\": \"high|medium|low\", \"notes\": \"<one short line, e.g. partial coverage>\"}\n"
    "total_pieces MUST equal the sum of by_category. Categories with 0 omit."
)


def _urls_from(row: dict, keys: tuple) -> list[str]:
    """Pull photo URLs under any of `keys`, checking BOTH the row top level AND job_details. The
    intake stores photos on the row's TOP-LEVEL column (photo_urls), so reading only job_details
    silently misses every real submission — this reads both. list[str] or list[{url}], http(s) only."""
    jd = row.get("job_details") or {}
    out: list[str] = []
    for src in (row, jd):
        if not isinstance(src, dict):
            continue
        for key in keys:
            v = src.get(key)
            if isinstance(v, list):
                for it in v:
                    u = it if isinstance(it, str) else (it.get("url") if isinstance(it, dict) else None)
                    if isinstance(u, str) and u.startswith(("http://", "https://")):
                        out.append(u)
    seen: set[str] = set()
    uniq = [u for u in out if not (u in seen or seen.add(u))]
    return uniq[:MAX_PHOTOS]


def _photo_urls(row: dict) -> list[str]:
    """The MOVE / relocation photos — items to transport (the main inventory for crew-hours)."""
    return _urls_from(row, ("photo_urls", "photos", "media", "images"))


def _disposal_photo_urls(row: dict) -> list[str]:
    """The DISPOSAL / haul-away photos — items being removed, counted separately so transport
    volume and disposal volume are each grounded in their own photos (per Alex's two-bucket intake)."""
    return _urls_from(row, ("disposal_photo_urls", "disposal_photos"))


# ── LABELED PHOTO GROUPS (make estimation EASY for Opus) ──────────────────────
# Each group asks Opus the ONE thing that drives cost for that group — short, high-confidence
# perception. Code turns perception into price. Groups whose kind is not listed here use the default
# movable-piece count (_VISION_PROMPT). Every prompt returns the same INVENTORY_JSON tag -> uniform parse.
_GROUP_PROMPTS = {
    "disposal": (
        "You are a moving estimator. These photos show items to HAUL AWAY / dispose of. Count the "
        "distinct items to remove, grouped by category. Return ONE line, nothing after:\n"
        "INVENTORY_JSON: {\"total_pieces\": <int>, \"by_category\": {\"<cat>\": <int>}, "
        "\"confidence\": \"high|medium|low\", \"notes\": \"<one line>\"}"),
    "stairs": (
        "These photos show the STAIRS used to carry items on a floor of a move. Estimate the number of "
        "FLIGHTS visible and rate the carry difficulty (width, turns, landings, tight corners). Return "
        "ONE line, nothing after:\n"
        "INVENTORY_JSON: {\"total_pieces\": <flights as int, min 1>, \"by_category\": {\"flights\": <int>}, "
        "\"confidence\": \"high|medium|low\", \"notes\": \"<width / turns / difficulty>\"}"),
    "elevator": (
        "This shows an ELEVATOR for a move. State FREIGHT or PASSENGER, note any size limit, and whether "
        "a single small elevator will BOTTLENECK a large move (big time impact). Return ONE line:\n"
        "INVENTORY_JSON: {\"total_pieces\": 1, \"by_category\": {\"elevator\": 1}, "
        "\"confidence\": \"high|medium|low\", \"notes\": \"freight|passenger; <constraint / bottleneck>\"}"),
    "carry_path": (
        "This shows the CARRY PATH from the truck to the door. Estimate the distance and note obstacles "
        "(long lobby, ramps, gravel, tight turns). Return ONE line:\n"
        "INVENTORY_JSON: {\"total_pieces\": 1, \"by_category\": {}, \"confidence\": \"high|medium|low\", "
        "\"notes\": \"~<N> ft; <obstacles>\"}"),
    "dock": (
        "This shows LOADING access. State DOCK or GROUND-LEVEL, any truck-size limit, and whether a "
        "liftgate is needed. Return ONE line:\n"
        "INVENTORY_JSON: {\"total_pieces\": 1, \"by_category\": {}, \"confidence\": \"high|medium|low\", "
        "\"notes\": \"dock|ground; <truck limit / liftgate>\"}"),
    "destination": (
        "These photos are the DESTINATION of a relocation. Note the access there (stairs / elevator / "
        "dock / long carry) and where the items will be placed. Return ONE line:\n"
        "INVENTORY_JSON: {\"total_pieces\": 1, \"by_category\": {}, \"confidence\": \"high|medium|low\", "
        "\"notes\": \"<destination access + placement>\"}"),
}
_ACCESS_KINDS = ("stairs", "elevator", "carry_path", "dock", "destination")


def _kind_from_key(key: str) -> str:
    k = str(key).lower()
    if "stair" in k:
        return "stairs"
    if "elevator" in k or "lift" in k:
        return "elevator"
    if "carry" in k or "path" in k:
        return "carry_path"
    if "dock" in k or "loading" in k:
        return "dock"
    if "dest" in k:
        return "destination"
    if "disposal" in k or "haul" in k:
        return "disposal"
    return "move"


def _video_groups_map(row: dict) -> dict:
    """Per-section walkthrough VIDEOS: {groupKey: [urls]} from row['video_groups'] or job_details.
    Each capture section can carry clips as well as photos (Alex's per-section media)."""
    vg = row.get("video_groups") or (row.get("job_details") or {}).get("video_groups") or {}
    out: dict = {}
    if isinstance(vg, dict):
        for k, v in vg.items():
            urls = [u for u in (v or []) if isinstance(u, str) and u.startswith(("http://", "https://"))][:MAX_PHOTOS]
            if urls:
                out[str(k)] = urls
    return out


def _photo_groups(row: dict) -> list[dict]:
    """Normalize a row into LABELED media groups [{key, kind, label, urls, video_urls}]. Each SECTION
    carries BOTH photos and videos. Backward-compatible: photo_urls/video_urls -> 'move',
    disposal_photo_urls -> 'disposal'; row['photo_groups'] + row['video_groups'] layer in the
    conditional blocks (stairs_floor_2, elevator, destination, ...). A section that has only videos
    (no stills) still becomes a group so its clips are read."""
    jd = row.get("job_details") or {}
    vg = _video_groups_map(row)
    sn = jd.get("section_notes") or {}          # the tech's written description per section
    groups: list[dict] = []
    move_p, move_v = _photo_urls(row), (_video_urls(row) + vg.get("move", []))
    if move_p or move_v:
        groups.append({"key": "move", "kind": "move", "label": "Items to move", "urls": move_p,
                       "video_urls": move_v, "note": sn.get("move")})
    disp_p, disp_v = _disposal_photo_urls(row), vg.get("disposal", [])
    if disp_p or disp_v:
        groups.append({"key": "disposal", "kind": "disposal", "label": "Items to haul away", "urls": disp_p,
                       "video_urls": disp_v, "note": sn.get("disposal")})
    pg = row.get("photo_groups") or jd.get("photo_groups") or {}
    photo_map: dict = {}
    if isinstance(pg, dict):
        for k, v in pg.items():
            if k in ("move", "disposal"):
                continue
            urls = [u for u in (v or []) if isinstance(u, str) and u.startswith(("http://", "https://"))][:MAX_PHOTOS]
            if urls:
                photo_map[str(k)] = urls
    for key in sorted(set(photo_map) | (set(vg) - {"move", "disposal"})):
        groups.append({"key": key, "kind": _kind_from_key(key), "label": key.replace("_", " "),
                       "urls": photo_map.get(key, []), "video_urls": vg.get(key, [])})
    return groups


def analyze_group(group: dict, consult=None) -> dict:
    """Perceive ONE labeled section from BOTH its photos and its video frames, with the section's
    cost-focused prompt. Photos download directly; videos are ffmpeg frame-extracted so a room-pan
    clip reads like photos. The combined evidence is the most accurate per-section read. Best-effort."""
    kind = group.get("kind", "move")
    photos = [u for u in (group.get("urls") or []) if isinstance(u, str)][:MAX_PHOTOS]
    videos = [u for u in (group.get("video_urls") or []) if isinstance(u, str)][:MAX_PHOTOS]
    if not photos and not videos:
        return {"ok": False, "error": "no media"}
    if consult is None:
        import iron_mind_claude as _CL
        consult = _CL.claude_code_consult
    try:
        import model_router as _MR
        model = _MR.brain_model()
    except Exception:
        model = None
    with tempfile.TemporaryDirectory(prefix="aq_grp_") as td:
        paths: list[str] = []
        for i, u in enumerate(photos):
            p = _download_image(u, td, i)
            if p:
                paths.append(p)
        for j, u in enumerate(videos):
            vp = _download_video(u, td, 900 + j)
            if vp:
                paths.extend(_extract_video_frames(vp, td, f"g{j}", max_frames=6))
        if not paths:
            return {"ok": False, "error": "no downloadable media"}
        # Fold the rep's written description of THIS section into the read so Opus counts with the
        # extra context ("40 workstations + a server rack; glass desks are fragile").
        ctx = group.get("label") or kind
        note = str(group.get("note") or "").strip()
        if note:
            ctx = f"{ctx}. The rep's description of this section: {note}"
        res = _read_images(paths[:MAX_PHOTOS], _GROUP_PROMPTS.get(kind) or _VISION_PROMPT, ctx, consult, model)
        if res.get("ok") and videos:
            res["inventory"]["from_video"] = True
        return res


def _parse_tag(text: str, tag: str) -> dict | None:
    """Brace-matched extract of `<tag>: {json}` (robust to trailing prose)."""
    if not text:
        return None
    m = re.search(re.escape(tag) + r"\s*:?\s*(\{.*\})", text, re.DOTALL)
    if not m:
        return None
    raw, depth, end = m.group(1), 0, -1
    for i, ch in enumerate(raw):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        obj = json.loads(raw[:end])
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def build_job_read(readings: list[dict], row: dict, consult=None) -> dict:
    """ONE Opus pass over the LABELED per-group reads -> an estimator gut-check for the owner: crew /
    trucks / days, a confidence, a one-line summary, and `needs` (evidence the tech should still grab).
    Opus does the reasoning it is best at; the pre-organized evidence makes it easy + confident. It
    NEVER prices — code does that. Best-effort; returns {} on any failure."""
    if not readings:
        return {}
    if consult is None:
        import iron_mind_claude as _CL
        consult = _CL.claude_code_consult
    try:
        import model_router as _MR
        model = _MR.brain_model()
    except Exception:
        model = None
    jd = row.get("job_details") or {}
    lines = "\n".join(f"- {r.get('label')}: {json.dumps(r.get('read') or {})}" for r in readings)
    sn = jd.get("section_notes") or {}
    scope = " | ".join(p for p in (str(jd.get("scope_of_work") or "").strip(),
                                   (f"Move section: {sn.get('move')}" if sn.get("move") else "")) if p)
    vis_pieces = int(_num((jd.get("inventory") or {}).get("total_pieces")))
    scope_block = f"\n\nThe rep's written SCOPE SUMMARY: \"{scope}\"" if scope else ""
    prompt = (
        "You are a senior moving/relocation estimator. Below is the LABELED photo/video evidence a tech "
        f"captured on a walkthrough (move type: {jd.get('move_type') or 'move'}). The photos suggest about "
        f"{vis_pieces} movable pieces."
        + scope_block +
        "\n\nRECONCILE the photos with the written scope and give your BEST total movable-piece count "
        "(pieces_estimate). If the scope implies a bigger job than the photos show (e.g. 'a 40-desk "
        "office' but only a few desks are pictured), TRUST the scope and estimate the fuller count "
        "(a desk seat is ~a desk + chair + monitor + a file/pedestal). If the scope adds nothing, use "
        f"the photo count ({vis_pieces}). ALSO give `workstations` — the number of desk/workstation "
        "SETUPS (NOT total pieces) — reconciling photos + scope (the scope's stated workstation/desk "
        "count wins; this drives per-station trade pricing like data + electrical). Also give a "
        "crew/logistics read. Do NOT price it. Return ONE line, nothing after:\n"
        "JOB_READ_JSON: {\"pieces_estimate\": <int>, \"workstations\": <int>, \"crew_techs\": <int>, "
        "\"trucks\": <int>, \"days\": <number>, \"confidence\": \"high|medium|low\", "
        "\"summary\": \"<one sentence>\", \"needs\": [\"<evidence still missing, if any>\"]}\n\nEvidence:\n" + lines)
    res = consult(prompt, allowed_tools=[], model=model, timeout_sec=120)
    if not (isinstance(res, dict) and res.get("ok")):
        return {}
    return _parse_tag(res.get("text", ""), "JOB_READ_JSON") or {}


# Brand -> products.business_id (full UUIDs, verified live 2026-07-03). Only used to load the catalog
# when a row omits business_id; the row's own business_id always wins.
_BUSINESS_IDS = {
    "vector": "834dd94f-9b25-4d93-a460-198b3660880f",
    "bmg": "c8f11297-5828-413b-a0dc-43a1e999e39d",
}


def _biz_id(row: dict) -> str | None:
    bid = str(row.get("business_id") or "").strip()
    if bid:
        return bid
    return _BUSINESS_IDS.get(str(row.get("business") or row.get("brand") or "").lower())


def _load_catalog(row: dict) -> list[dict]:
    """Load the brand's billable catalog (name + unit + category) so Opus can itemize a walkthrough
    into EXACT catalog line items. Best-effort — [] on any failure (caller falls back to piece
    pricing). Dedupes by name (the products table has a couple of duplicate rows)."""
    try:
        OPS._import_ops_client()
        oc = OPS._oc
        bid = _biz_id(row)
        # Only ACTIVE products — the pricing route prices active=true only, so itemizing against an
        # inactive product would map a line the engine then can't price (spurious "price by hand" flag).
        filters = {"active": "eq.true"}
        if bid:
            filters["business_id"] = f"eq.{bid}"
        rows = oc.supa_get("products", select="name,unit_label,category", filters=filters, limit=400) or []
        seen, out = set(), []
        for r in rows:
            nm = str(r.get("name") or "").strip()
            if nm and nm.lower() not in seen:
                seen.add(nm.lower())
                out.append(r)
        return out
    except Exception:
        return []


def _parse_json_array(text: str, tag: str) -> list | None:
    """Bracket-matched extract of `<tag>: [json]` (robust to trailing prose)."""
    if not text:
        return None
    m = re.search(re.escape(tag) + r"\s*:?\s*(\[.*\])", text, re.DOTALL)
    if not m:
        return None
    raw, depth, end = m.group(1), 0, -1
    for i, ch in enumerate(raw):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        obj = json.loads(raw[:end])
        return obj if isinstance(obj, list) else None
    except Exception:
        return None


def _stations_in_items(items: list, catalog: list) -> int:
    """Count 'Per Station' catalog lines in the itemized list (drives per-station trade pricing)."""
    if not items or not catalog:
        return 0
    unit = {str(c.get("name") or "").lower(): str(c.get("unit_label") or "").lower() for c in catalog}
    return sum(int(_num(i.get("quantity")))
               for i in items if "per station" in unit.get(str(i.get("name") or "").lower(), ""))


_SRC_RANK = {"observed": 3, "stated": 2, "inferred": 1, "": 0}


def _download_mode_media(row: dict, want_kind: str, td: str) -> list[str]:
    """Download the walkthrough photos + extract video frames for one section kind (move/disposal)
    into `td`, returning local paths so Opus can Read them. So the itemizer COUNTS from the actual
    pixels, not a text summary. Capped at MAX_PHOTOS total."""
    paths: list[str] = []
    for gi, g in enumerate(g for g in _photo_groups(row) if g.get("kind") == want_kind):
        for i, u in enumerate([u for u in (g.get("urls") or []) if isinstance(u, str)][:MAX_PHOTOS]):
            p = _download_image(u, td, gi * 100 + i)
            if p:
                paths.append(p)
        for j, u in enumerate([u for u in (g.get("video_urls") or []) if isinstance(u, str)][:MAX_PHOTOS]):
            vp = _download_video(u, td, 9000 + gi * 10 + j)
            if vp:
                paths.extend(_extract_video_frames(vp, td, f"g{gi}_{j}", max_frames=6))
    return paths[:MAX_PHOTOS]


def build_itemized_inventory(row: dict, catalog: list, consult=None, mode: str = "move") -> list[dict]:
    """THE quote spine — a VISION-GROUNDED itemizer. Opus LOOKS at the section's actual photos/video
    frames, COUNTS what it sees, and reconciles that with the rep's typed description into EXACT
    catalog line items [{name, quantity, source}], so a walkthrough prices straight off the CRM list
    from the best-informed read of the real evidence. `source` tags each line 'observed' (seen in a
    photo), 'stated' (the rep wrote it), or 'inferred' (a standard companion not visible) so the owner
    can trust/trim. `mode`: 'move' (relocation -> catalog handling price) or 'disposal' (haul-away ->
    disposal rate). Runs on photos, description, or both. Best-effort -> [] so the caller falls back."""
    if not catalog:
        return []
    jd = row.get("job_details") or {}
    sn = jd.get("section_notes") or {}
    is_disposal_job = str(jd.get("move_type") or "").lower() == "disposal"
    # A DISPOSAL job has NO move stream — its furniture is priced as haul-away. Bail on the move mode
    # so misfiled photos (a rep dropping disposal shots in the generic bucket) can't itemize a MOVE on
    # top of the disposal (audit: double-stream charge).
    if mode == "move" and is_disposal_job:
        return []
    if mode == "disposal":
        parts = [str(sn.get("disposal") or "").strip()]
        if is_disposal_job:
            parts.append(str(jd.get("scope_of_work") or "").strip())
        want_kind, tag = "disposal", "DISPOSAL_ITEMS_JSON"
        role = ("These items are being DISPOSED of / decommissioned / hauled away (NOT relocated). "
                "Itemize everything being thrown out.")
    else:
        parts = [str(sn.get("move") or "").strip()]
        if not is_disposal_job:
            parts.append(str(jd.get("scope_of_work") or "").strip())
        want_kind, tag = "move", "ITEMS_JSON"
        role = ("These items are being MOVED / relocated. Count what you SEE, then add the obvious "
                "companions of what the rep listed or you can see (a benching/desk station has a task "
                "chair; a private office has a desk + chair + a file/storage piece; a conference room "
                "has a table + chairs). Do NOT include anything being DISPOSED of (priced separately).")
    typed = " | ".join(p for p in parts if p)
    if consult is None:
        import iron_mind_claude as _CL
        consult = _CL.claude_code_consult
    try:
        import model_router as _MR
        model = _MR.brain_model()
    except Exception:
        model = None
    names = "\n".join(f"- {c['name']}" + (f"  [{c.get('unit_label')}]" if c.get("unit_label") else "")
                      for c in catalog)
    with tempfile.TemporaryDirectory(prefix="aq_item_") as td:
        paths = _download_mode_media(row, want_kind, td)
        if not typed and not paths:
            return []
        media_block = ""
        if paths:
            media_block = ("\n\nLOOK AT these walkthrough photos/frames and COUNT the furniture you "
                           "actually see (tag those source=\"observed\"). Image files:\n"
                           + "\n".join(f"- {p}" for p in paths))
        else:
            media_block = ("\n\nThere are NO photos for this section — you cannot observe anything. "
                           "Tag every line source=\"stated\" (the rep wrote it) or \"inferred\" (a "
                           "standard companion), NEVER \"observed\".")
        prompt = (
            "You are a senior office-move estimator building a LINE-ITEM quote from a walkthrough. "
            "Produce ONE itemized list, mapping EACH item to the SINGLE best-matching product in the "
            "CATALOG using its EXACT name.\n"
            "Rules:\n"
            f"- {role}\n"
            "- The rep's explicit written counts are AUTHORITATIVE (tag those source=\"stated\"). "
            "Counts you can SEE in the photos are source=\"observed\". A standard companion you neither "
            "see nor were told is source=\"inferred\" — include it but be conservative.\n"
            "- A workstation / cubicle / benching / desk station is ONE per-station line and its "
            "per-station price ALREADY INCLUDES its own task chair, keyboard tray, monitor arm, and "
            "pedestal, plus its panels/worksurface — do NOT list those as separate items. Only itemize "
            "chairs, files, tables, storage, or equipment that STAND ALONE (a lounge/conference chair, "
            "a lateral file in a private office, a printer, an appliance), NOT the seat that belongs to "
            "a counted station.\n"
            "- Use ONLY exact catalog names. Skip anything you cannot confidently map.\n"
            "Return ONE line, nothing after:\n"
            f"{tag}: [{{\"name\": \"<exact catalog name>\", \"quantity\": <int>, "
            "\"source\": \"observed|stated|inferred\"}]\n\n"
            f"Move type: {jd.get('move_type') or 'relocation'}\n"
            f"Rep's typed description: \"{typed or '(none)'}\""
            + media_block +
            f"\n\nCATALOG (exact names + unit):\n{names}")
        res = consult(prompt, allowed_tools=(["Read"] if paths else []), model=model, timeout_sec=180)
    if not (isinstance(res, dict) and res.get("ok")):
        return []
    arr = _parse_json_array(res.get("text", ""), tag) or []
    valid = {str(c["name"]).lower(): str(c["name"]) for c in catalog}   # exact-name allowlist
    merged: dict[str, dict] = {}
    for it in arr:
        nm = str((it or {}).get("name") or "").strip().lower()
        q = int(_num((it or {}).get("quantity")))
        src = str((it or {}).get("source") or "").strip().lower()
        if src not in ("observed", "stated", "inferred"):
            src = "stated"       # unknown/blank source -> keep it (conservative); don't trip the trim nudge
        if nm in valid and q > 0:
            key = valid[nm]
            if key in merged:
                merged[key]["quantity"] += q
                if _SRC_RANK[src] > _SRC_RANK[merged[key]["source"]]:
                    merged[key]["source"] = src        # strongest evidence wins the label
            else:
                merged[key] = {"name": key, "quantity": q, "source": src}
    return list(merged.values())


def _download_image(url: str, dest_dir: str, idx: int) -> str | None:
    """Download one image to dest_dir with a real image extension (so Opus's Read tool renders it).
    Returns the path, or None if it isn't an image / fails. 15 MB cap."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "IronMind-AutoQuote/1.0"})
        with urllib.request.urlopen(req, timeout=25) as resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = _IMG_EXT.get(ctype)
            if ext is None:
                # fall back to the URL's own extension if the header is generic
                for e in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                    if url.lower().split("?")[0].endswith(e):
                        ext = ".jpg" if e == ".jpeg" else e
                        break
            if ext is None:
                return None
            data = resp.read(15 * 1024 * 1024 + 1)
            if not data or len(data) > 15 * 1024 * 1024:
                return None
        path = os.path.join(dest_dir, f"walkthrough_{idx:02d}{ext}")
        with open(path, "wb") as f:
            f.write(data)
        return path
    except Exception:
        return None


def _parse_inventory(text: str) -> dict | None:
    """Extract the INVENTORY_JSON: {...} tag with brace-matched slicing (robust to trailing prose)."""
    if not text:
        return None
    m = _INVENTORY_RE.search(text)
    if not m:
        return None
    raw, depth, end = m.group(1), 0, -1
    for i, ch in enumerate(raw):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        obj = json.loads(raw[:end])
    except Exception:
        return None
    if not isinstance(obj, dict):
        return None
    cats = obj.get("by_category") or {}
    if isinstance(cats, dict):
        summed = sum(int(v) for v in cats.values() if isinstance(v, (int, float)))
        # trust the itemized sum as total_pieces (the model is told they must match)
        if summed:
            obj["total_pieces"] = summed
    tp = obj.get("total_pieces")
    if not isinstance(tp, (int, float)) or tp <= 0:
        return None
    obj["total_pieces"] = int(tp)
    obj["source"] = "vision"
    return obj


def analyze_walkthrough_photos(photo_urls: list[str], *, context: str = "",
                               consult=None, prompt_override: str | None = None) -> dict:
    """Photos -> structured perception via Opus native vision on the $0 Max path. Default prompt
    counts a movable-piece inventory; pass `prompt_override` for a group-specific read (stairs,
    elevator, ...). Returns {ok, inventory:{total_pieces, by_category, confidence, notes, source}}
    or {ok:False,...}. Pure-ish: `consult` is injectable for tests."""
    urls = [u for u in (photo_urls or []) if isinstance(u, str)][:MAX_PHOTOS]
    if not urls:
        return {"ok": False, "error": "no photo urls"}
    if consult is None:
        import iron_mind_claude as _CL
        consult = _CL.claude_code_consult
    try:
        import model_router as _MR
        model = _MR.brain_model()          # never hard-code a model at the spawn site
    except Exception:
        model = None
    with tempfile.TemporaryDirectory(prefix="aq_vision_") as td:
        paths = [p for i, u in enumerate(urls) if (p := _download_image(u, td, i))]
        if not paths:
            return {"ok": False, "error": "no downloadable images"}
        return _read_images(paths, prompt_override or _VISION_PROMPT, context, consult, model)


def _read_images(paths: list[str], base_prompt: str, context: str, consult, model) -> dict:
    """Shared core: hand a set of LOCAL image paths to Opus (native Read) and parse the inventory.
    Used by both the photo path (after URL download) and the video path (after frame extraction)."""
    if not paths:
        return {"ok": False, "error": "no images"}
    listing = "\n".join(f"- {p}" for p in paths)
    ctx = f"\n\nContext for this job: {context}" if context else ""
    prompt = f"{base_prompt}{ctx}\n\nImage files to read:\n{listing}"
    res = consult(prompt, allowed_tools=["Read"], model=model, timeout_sec=180)
    if not (isinstance(res, dict) and res.get("ok")):
        return {"ok": False, "error": f"vision consult failed: {(res or {}).get('error') or (res or {}).get('stderr_excerpt') or 'no output'}"}
    inv = _parse_inventory(res.get("text", ""))
    if not inv:
        return {"ok": False, "error": "vision returned no parseable inventory"}
    inv["photos_read"] = len(paths)
    return {"ok": True, "inventory": inv}


def _video_urls(row: dict) -> list[str]:
    """Walkthrough video clips (a rep can just pan a room instead of taking 40 stills)."""
    return _urls_from(row, ("video_urls", "videos"))


def _download_video(url: str, dest_dir: str, idx: int) -> str | None:
    """Download one walkthrough video (<=200MB, matches the intake cap). Returns the path or None."""
    try:
        _CAP = 200 * 1024 * 1024
        req = urllib.request.Request(url, headers={"User-Agent": "IronMind-AutoQuote/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            # Reject an oversized clip BEFORE buffering it into RAM (a huge Content-Length would
            # otherwise spike memory in the shared MCP process before the post-read size check).
            try:
                clen = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                clen = 0
            if clen > _CAP:
                return None
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            ext = {"video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm"}.get(ctype)
            if ext is None:
                low = url.lower().split("?")[0]
                ext = next((e for e in (".mp4", ".mov", ".webm", ".m4v") if low.endswith(e)), ".mp4")
            data = resp.read(_CAP + 1)
            if not data or len(data) > _CAP:
                return None
        path = os.path.join(dest_dir, f"vid_{idx:02d}{ext}")
        with open(path, "wb") as f:
            f.write(data)
        return path
    except Exception:
        return None


def _extract_video_frames(video_path: str, dest_dir: str, tag: str, max_frames: int = 6) -> list[str]:
    """ffmpeg: pull up to `max_frames` evenly-spaced, downscaled JPEG frames from a walkthrough clip
    so Opus can read them like photos. Returns frame paths (empty if ffmpeg missing / fails)."""
    import shutil as _sh
    ff = _sh.which("ffmpeg")
    if not ff:
        return []
    out_pat = os.path.join(dest_dir, f"{tag}_%02d.jpg")
    try:
        import subprocess
        # one frame every ~3s, scaled to 1280w, capped at max_frames — representative room coverage
        subprocess.run(
            [ff, "-y", "-i", video_path, "-vf", "fps=1/3,scale=1280:-1",
             "-frames:v", str(max_frames), "-q:v", "4", out_pat],
            capture_output=True, timeout=120,
            creationflags=getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
    except Exception:
        return []
    frames = sorted(os.path.join(dest_dir, f) for f in os.listdir(dest_dir) if f.startswith(tag + "_") and f.endswith(".jpg"))
    return frames[:max_frames]


def analyze_walkthrough_videos(video_urls: list[str], *, context: str = "", consult=None,
                               max_frames_per: int = 6) -> dict:
    """Videos -> frames -> movable-piece inventory (so a room-pan video counts like photos). Downloads
    each clip, extracts frames with ffmpeg, and reads them all with the move prompt. Best-effort:
    returns {ok:False} if ffmpeg is absent or nothing is extractable."""
    urls = [u for u in (video_urls or []) if isinstance(u, str)][:MAX_PHOTOS]
    if not urls:
        return {"ok": False, "error": "no video urls"}
    if consult is None:
        import iron_mind_claude as _CL
        consult = _CL.claude_code_consult
    try:
        import model_router as _MR
        model = _MR.brain_model()
    except Exception:
        model = None
    with tempfile.TemporaryDirectory(prefix="aq_vid_") as td:
        frames: list[str] = []
        for i, u in enumerate(urls):
            vp = _download_video(u, td, i)
            if vp:
                frames.extend(_extract_video_frames(vp, td, f"v{i}", max_frames_per))
        if not frames:
            return {"ok": False, "error": "no frames extracted (ffmpeg missing or unreadable video)"}
        res = _read_images(frames[:MAX_PHOTOS], _VISION_PROMPT, context or "items to move (from walkthrough video)", consult, model)
        if res.get("ok"):
            res["inventory"]["from_video"] = True
        return res


def _make_enrich_fn(consult=None):
    """Build the enrich_fn injected into process_quote_queue. Vision reads the two photo buckets
    SEPARATELY (Alex's two-section intake): the MOVE photos -> the transport inventory that drives
    crew-hours; the DISPOSAL photos -> the haul-away count. So the estimate's transport line and
    disposal line are each grounded in their own photos. Idempotent + best-effort (the processor
    wraps it so a miss never blocks the quote); rep-entered numbers always win over a vision read."""
    def enrich(row: dict) -> None:
        jd = row.setdefault("job_details", {})
        if jd.get("job_read") or jd.get("items") or jd.get("disposal_items"):
            return                          # already enriched — don't re-spend vision/itemize calls

        cur = jd.get("inventory") or {}
        move_already = isinstance(cur, dict) and cur.get("source") == "vision" and cur.get("total_pieces")
        readings: list[dict] = []
        for g in _photo_groups(row):
            res = analyze_group(g, consult=consult)
            if not res.get("ok"):
                continue
            inv = res["inventory"]
            readings.append({"key": g["key"], "label": g["label"], "kind": g["kind"], "read": inv})
            kind = g["kind"]
            if kind == "move" and not move_already:
                jd["inventory"] = inv                          # transport inventory -> crew-hours + scope
            elif kind == "disposal" and not _num(jd.get("disposal_count")):
                if inv.get("total_pieces"):
                    jd["disposal_count"] = int(inv["total_pieces"]); jd["disposal_from_vision"] = True
            elif kind == "stairs":
                cond = jd.setdefault("conditions", {})
                cond["stair_carry"] = True
                if inv.get("total_pieces") and not _num(cond.get("stair_flights")):
                    cond["stair_flights"] = int(inv["total_pieces"])   # feed flights to the pricing engine
            elif kind == "elevator":
                jd.setdefault("conditions", {})["elevator"] = True
            if kind in _ACCESS_KINDS and inv.get("notes"):
                jd.setdefault("access_reads", {})[g["key"]] = inv["notes"]   # owner-facing access detail

        # ── ITEMIZE (the quote spine): a VISION-GROUNDED pass — Opus LOOKS at the move photos/video +
        #    reads the rep's description + the catalog, and returns EXACT catalog line items (each
        #    tagged observed/stated/inferred). Prices straight off the CRM list from the best-informed
        #    read of the real evidence. Overrides the rough per-section read above with the itemized
        #    list; falls back to it cleanly if it maps nothing (or the catalog is unavailable).
        catalog = _load_catalog(row)
        items = build_itemized_inventory(row, catalog, consult=consult, mode="move") if catalog else []
        # DISPOSAL items get their OWN vision-grounded stream, priced at the haul-away rate (not the
        # full move price). A conference-table decommission is ~$250, not the $25 flat fallback.
        disp_items = build_itemized_inventory(row, catalog, consult=consult, mode="disposal") if catalog else []
        # CROSS-STREAM DEDUP: if the rep wrote the haul-away inline in the move scope ("relocate 40
        # desks, dispose 10 files"), the same item can land in BOTH lists. Subtract disposal quantities
        # from the move list by catalog name so a piece is never charged as a move AND a disposal
        # (the "priced separately" promise, enforced in code, not just the prompt).
        if items and disp_items:
            disp_by_name = {}
            for d in disp_items:
                disp_by_name[str(d.get("name"))] = disp_by_name.get(str(d.get("name")), 0) + int(_num(d.get("quantity")))
            deduped = []
            for it in items:
                q = int(_num(it.get("quantity"))) - disp_by_name.get(str(it.get("name")), 0)
                if q > 0:
                    deduped.append({**it, "quantity": q})
            items = deduped
        if items:
            total = sum(int(_num(i.get("quantity"))) for i in items)
            jd["items"] = items
            jd["inventory"] = {"source": "itemized", "total_pieces": total, "line_items": items}
        if disp_items:
            jd["disposal_items"] = disp_items
            if not _num(jd.get("disposal_count")):
                jd["disposal_count"] = sum(int(_num(i.get("quantity"))) for i in disp_items)

        # ── SYNTHESIS: one Opus pass -> crew/truck/day read + confidence + `needs` (evidence the tech
        #    should still grab). Owner-facing; drives the trust guard. ──
        if readings:
            jr = build_job_read(readings, row, consult=consult)
            if jr:
                jd["job_read"] = jr
                # Scope-text cross-check for LOOSE-PIECE jobs only: if the written scope implies a
                # bigger job than the photos showed, lift the piece count. Skipped when we have an
                # itemized catalog list (that total is authoritative). Only ever bumps UP.
                if not items:
                    pe = int(_num(jr.get("pieces_estimate")))
                    cur = int(_num((jd.get("inventory") or {}).get("total_pieces")))
                    if pe and pe > cur:
                        inv = jd.setdefault("inventory", {})
                        inv["total_pieces"] = pe
                        inv["pieces_from_scope"] = True
                        jd["count_reconciled"] = {"vision": cur, "scope_reconciled": pe}

        # WORKSTATION count drives per-station trade pricing (data/electrical). When we ITEMIZED the
        # job, the per-station catalog lines are AUTHORITATIVE (don't let a loose free-text regex like
        # "200 desks worth of files" inflate trades above the real station count). Only for a non-
        # itemized (loose-piece) job do we fall back to the scope-text count.
        sn = jd.get("section_notes") or {}
        jr_ws = int(_num((jd.get("job_read") or {}).get("workstations")))
        if items:
            ws = max(_stations_in_items(items, catalog), jr_ws)
        else:
            ws = max(jr_ws, _workstations_from_text(jd.get("scope_of_work"), sn.get("move")))
        if ws:
            jd["workstations_estimate"] = ws
    return enrich


_WS_RE = re.compile(
    r"(?:~|about\s+|approx\.?\s+)?(\d{1,4})\s*[- ]?\s*"
    r"(?:work[- ]?stations?|work[- ]?spaces?|desks?|cubicles?|cubes?|stations?)",
    re.IGNORECASE,
)


def _workstations_from_text(*texts) -> int:
    """Lift the rep's stated workstation/desk count from free-text scope so per-station trades
    (data/electrical) price on what the rep actually described — not the handful a couple of
    walkthrough photos happened to capture. Takes the LARGEST stated count (a scope that says
    '40 workstations, 6 private offices' should price the 40, not the 6)."""
    best = 0
    for t in texts:
        for m in _WS_RE.finditer(str(t or "")):
            best = max(best, int(m.group(1)))
    return best


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ── CALIBRATION: learn from the owner's edits ─────────────────────────────────
# Every drafted auto-quote logs its AUTO total + features. When the owner reviews, edits, and SENDS
# the estimate, the scan compares the final sent total to the auto total -> the systematic bias per
# move type. This is the signal that makes the tool better every week (surfaced, not auto-applied).
_CALIB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
_CALIB_PENDING = os.path.join(_CALIB_DIR, "quote_calibration_pending.jsonl")
_CALIB_RESOLVED = os.path.join(_CALIB_DIR, "quote_calibration.jsonl")


def _calib_ids(path: str) -> set:
    ids: set = set()
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    ids.add(json.loads(line).get("estimate_id"))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return ids


def _log_calibration_pending(results: list) -> int:
    """Record each drafted auto-quote's AUTO total + features (dedup by estimate_id). Best-effort."""
    rows = [r for r in (results or []) if isinstance(r, dict) and r.get("drafted")
            and r.get("estimate_id") and r.get("auto_total")]
    if not rows:
        return 0
    try:
        os.makedirs(_CALIB_DIR, exist_ok=True)
    except Exception:
        return 0
    seen = _calib_ids(_CALIB_PENDING)
    n = 0
    try:
        with open(_CALIB_PENDING, "a", encoding="utf-8") as f:
            for r in rows:
                if r["estimate_id"] in seen:
                    continue
                seen.add(r["estimate_id"])          # dedup within this batch too
                f.write(json.dumps({
                    "estimate_id": r["estimate_id"], "doc": r.get("doc_number"),
                    "auto_total": r.get("auto_total"), "brand": r.get("brand"),
                    "move_type": r.get("move_type"), "pieces": r.get("pieces"),
                    "drafted_at": _now_iso()}) + "\n")
                n += 1
    except Exception:
        pass
    return n


def _median(xs: list):
    xs = sorted(x for x in xs if isinstance(x, (int, float)))
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else round((xs[n // 2 - 1] + xs[n // 2]) / 2, 1)


_AUTO_SUBTOTAL_RE = re.compile(r"auto-quote:.*?=\s*(\d+)\s*;", re.IGNORECASE | re.DOTALL)


def _auto_total_from_notes(notes) -> float:
    """Recover the AUTO-drafted subtotal from an estimate's internal_notes `auto-quote: … = {N};` tag.
    Lets calibration reconstruct the auto number straight from the estimate if the pending log was
    GC'd from data/ before the owner sent (self-healing — the tag lives on the estimate forever)."""
    m = _AUTO_SUBTOTAL_RE.search(str(notes or ""))
    return _num(m.group(1)) if m else 0.0


_MT_KEYWORDS = (("relocation", "relocation"), ("decommission", "disposal"), ("disposal", "disposal"),
                ("teardown", "teardown"), ("install", "install"), ("delivery", "delivery"),
                ("long-distance", "long_distance"), ("move", "local_move"))


def _move_type_from_project(project_name) -> str:
    p = str(project_name or "").lower()
    for kw, mt in _MT_KEYWORDS:
        if kw in p:
            return mt
    return "other"


def run_calibration_scan(limit: int = 300) -> dict:
    """Resolve pending auto-quotes whose estimate the owner has SENT: compare the final sent total to
    the AUTO-drafted total and learn the bias per move type. Read-only vs the CRM (reads estimates
    only). delta_pct>0 means the auto number was TOO LOW (owner raised it). Returns a summary."""
    oc = OPS._oc
    if oc is None:
        OPS._import_ops_client()
        oc = OPS._oc
    if oc is None:
        return {"ok": False, "error": "ops_client not ready"}
    pend: list = []
    try:
        with open(_CALIB_PENDING, encoding="utf-8") as f:
            for line in f:
                try:
                    pend.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pend = []      # log missing/GC'd — fall through to the self-healing recovery pass below
    done = _calib_ids(_CALIB_RESOLVED)
    new: list = []
    for p in pend[:limit]:
        eid = p.get("estimate_id")
        if not eid or eid in done:
            continue
        try:
            est = (oc.supa_get("estimates", filters={"id": f"eq.{eid}"}) or [{}])[0]
        except Exception:
            continue
        if not est or not est.get("sent_at"):     # only learn from estimates the owner actually SENT
            continue
        auto, final = _num(p.get("auto_total")), _num(est.get("total"))
        if auto <= 0 or final <= 0:
            continue
        new.append({"estimate_id": eid, "doc": p.get("doc"), "brand": p.get("brand"),
                    "move_type": p.get("move_type"), "pieces": p.get("pieces"),
                    "auto_total": auto, "final_total": final,
                    "delta_pct": round((final - auto) / auto * 100, 1), "resolved_at": _now_iso()})

    # SELF-HEALING RECOVERY: the pending log lives in data/ (nightly-GC'd) but an estimate can be sent
    # days later — so pull SENT auto-quotes straight from the CRM by their durable `auto-quote:` tag and
    # resolve any not already covered, recovering the auto total from the tag. So a GC'd log never loses
    # a learning signal. Best-effort; the pending-log path above stays the primary source.
    covered = done | {p.get("estimate_id") for p in pend}
    try:
        sent_auto = oc.supa_get("estimates", select="id,total,project_name,internal_notes,sent_at",
                                 filters={"internal_notes": "ilike.auto-quote:*", "sent_at": "not.is.null"},
                                 order="sent_at.desc", limit=limit) or []
    except Exception:
        sent_auto = []
    for est in sent_auto:
        eid = est.get("id")
        if not eid or eid in covered or not est.get("sent_at"):
            continue
        auto, final = _auto_total_from_notes(est.get("internal_notes")), _num(est.get("total"))
        if auto <= 0 or final <= 0:
            continue
        covered.add(eid)
        new.append({"estimate_id": eid, "doc": None, "brand": None,
                    "move_type": _move_type_from_project(est.get("project_name")), "pieces": None,
                    "auto_total": auto, "final_total": final, "recovered": True,
                    "delta_pct": round((final - auto) / auto * 100, 1), "resolved_at": _now_iso()})
    if new:
        try:
            os.makedirs(_CALIB_DIR, exist_ok=True)
            with open(_CALIB_RESOLVED, "a", encoding="utf-8") as f:
                for r in new:
                    f.write(json.dumps(r) + "\n")
        except Exception:
            pass
    allres: list = []
    try:
        with open(_CALIB_RESOLVED, encoding="utf-8") as f:
            for line in f:
                try:
                    allres.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    by_mt: dict = {}
    for r in allres:
        by_mt.setdefault(r.get("move_type") or "other", []).append(r.get("delta_pct"))
    return {
        "ok": True, "resolved_now": len(new), "total_resolved": len(allres),
        "overall_median_delta_pct": _median([r.get("delta_pct") for r in allres]),
        "by_move_type": {mt: {"n": len(v), "median_delta_pct": _median(v)} for mt, v in by_mt.items()},
        "note": "delta_pct = (final sent total - auto draft) / auto. Positive = auto UNDER-priced.",
    }


_COMPS_KW = {"relocation": "relocation", "local_move": "move", "long_distance": "move",
             "teardown": "teardown", "disposal": "disposal", "install": "install", "delivery": "delivery"}


def _attach_comps(oc, row: dict, priced: dict) -> None:
    """Cross-check the auto price against similar SENT past estimates and attach priced['comps']
    {n, median, p25, p75, verdict}. verdict 'low' when the quote is FAR below the typical for this
    job (floored / under-priced), 'high' when far above. Read-only; best-effort — never blocks."""
    try:
        total = _num(priced.get("total"))
        if total <= 0:
            return
        jd = row.get("job_details") or {}
        kw = _COMPS_KW.get(str(jd.get("move_type") or "").lower())
        biz_id = str(row.get("business_id") or "").strip()
        filters = {"sent_at": "not.is.null"}
        if biz_id:
            filters["business_id"] = f"eq.{biz_id}"
        rows = oc.supa_get("estimates", select="total,project_name,sent_at",
                           filters=filters, order="sent_at.desc", limit=300) or []
        # Keep the (name, total) pairs, not just totals, so we can cite the REAL closest sent jobs.
        typed = [{"name": r.get("project_name") or "", "total": t}
                 for r in rows if (t := _num(r.get("total"))) > 0
                 and (not kw or kw in str(r.get("project_name") or "").lower())]
        pool = typed if len(typed) >= 5 else [{"name": r.get("project_name") or "", "total": t}
                                              for r in rows if (t := _num(r.get("total"))) > 0]
        if len(pool) < 5:
            return                              # not enough history to compare against
        totals = sorted(j["total"] for j in pool)
        n = len(totals)
        median, p25, p75 = totals[n // 2], totals[n // 4], totals[min(n - 1, 3 * n // 4)]
        # The closest jobs YOU actually sent + charged (by total proximity) — real precedent for this
        # quote, anchored to your own pricing history, cited on the draft.
        nearest = sorted(pool, key=lambda j: abs(j["total"] - total))[:3]
        # A job priced primarily off CATALOG LINE ITEMS is list-accurate by construction — a small
        # itemized job (8 stations) is legitimately far below the median of big relocations, so DON'T
        # cry "under-priced" on it. Only loose-piece / floored jobs get the low-flag.
        items_amt = _num((priced.get("breakdown") or {}).get("items"))
        catalog_priced = items_amt > 0 and items_amt >= total * 0.5
        # Outlier test is MEDIAN-based (robust when the history is skewed by tiny punch/partial jobs
        # that drag p25 down). A quote under ~40% of the median for this job type is very likely a
        # floored/under-priced draft; over ~2.5x is likely a mistake. Cheap VERIFY nudge either way.
        verdict = "ok"
        if median > 0 and total < median * 0.4 and not catalog_priced:
            verdict = "low"
        elif median > 0 and total > median * 2.5:
            verdict = "high"
        priced["comps"] = {"n": n, "median": round(median), "p25": round(p25),
                           "p75": round(p75), "verdict": verdict,
                           "nearest": [{"name": j["name"], "total": round(j["total"])} for j in nearest]}
    except Exception:
        pass


def _load_auto_quote():
    """Import the CRM's tools/auto_quote.py (single source of truth) from the synced clone."""
    imp = OPS._import_ops_client()
    if not (isinstance(imp, dict) and imp.get("ok")):
        return None, {"ok": False, "error": f"ops_client not importable: {(imp or {}).get('error')}"}
    # Pull the runtime clone to main FIRST so a just-merged pricing fix actually runs — otherwise the
    # drain imports whatever stale tools/auto_quote.py is on disk (this bit us 2026-07-03: a merged
    # workstation fix silently no-op'd for three cycles). Best-effort: --ff-only, never blocks a drain.
    try:
        OPS._ensure_repo()
    except Exception:
        pass
    path = os.path.join(OPS.REPO_ROOT, "tools", "auto_quote.py")
    if not os.path.isfile(path):
        return None, {"ok": False, "error": f"auto_quote.py not found at {path} — sync the clone to main (deploy pending)"}
    try:
        spec = importlib.util.spec_from_file_location("auto_quote", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, {"ok": True}
    except Exception as e:
        return None, {"ok": False, "error": f"auto_quote import failed: {e}"}


def _atomic_claim(oc, rid: str) -> bool:
    """ONE conditional PATCH: pending -> processing, ONLY if still pending. PostgREST returns the
    row (return=representation is the _Supa default) iff this caller won the transition. Empty
    result = another drainer already claimed it — we skip. This is the real race guard."""
    try:
        r = oc.supa.patch(
            f"/rest/v1/quote_requests?id=eq.{rid}&status=eq.pending",
            json={"status": "processing", "claimed_at": _now_iso()},
        )
        if getattr(r, "status_code", 500) >= 400:
            return False
        rows = r.json()
        return bool(isinstance(rows, list) and rows)
    except Exception:
        return False


def _price_via_api(oc, body: dict) -> dict:
    """POST the DEPLOYED pricing engine — the single source of truth (lib/quote-pricing.ts). Returns
    the priced dict, or {ok:False,...} on any failure so the row simply retries. NEVER invents a
    price on failure (an un-deployed / item-only endpoint just yields ok:False -> the row waits)."""
    try:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{oc.CRM_URL}/api/quote/price-inventory", data=data,
            headers={"Content-Type": "application/json", "x-api-key": oc.CRM_KEY}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as e:
        return {"ok": False, "error": f"price API: {str(e)[:160]}"}


def _ops_tg(text: str) -> bool:
    """Send a proactive ping on the OPERATIONS bot (@Becerra_Bot) to Alex's ops chat — the channel
    he actually watches for CRM/ops, same rail the sentinel + lead-watcher use. Reads the token/chat
    straight from env so it works in ANY process (the drain runs in the MCP process, which does not
    run the telegram-host setup). Returns True on delivery. This is a DIRECT send — it is NOT routed
    through the wealth bot's Surgeon filter, so a real draft ping can never be silently dropped."""
    try:
        token = (os.environ.get("TG_OPERATIONS_TOKEN") or "").strip()
        chats = sorted({int(x) for x in (os.environ.get("TG_ALLOWED_USER_IDS") or "").replace(",", " ").split()
                        if x.strip().isdigit()})
        if not token or not chats:
            return False
        data = urllib.parse.urlencode({"chat_id": chats[0], "text": text,
                                       "disable_web_page_preview": "true"}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status == 200
    except Exception:
        return False


def _notify_owner(row=None, estimate=None, priced=None, draft=None) -> None:
    """Ping Alex that a gold-standard estimate is drafted and waiting for his review + send.
    Goes out on the OPERATIONS bot (the CRM channel). Falls back to the wealth bot only if the ops
    token/chat aren't in env, so a ping is never lost."""
    est = estimate or {}
    doc = est.get("doc_number") or "estimate"
    total = (priced or {}).get("total")
    biz = str((row or {}).get("business", "")).lower()
    brand = "BMG" if biz == "bmg" else "Vector"
    client = (row or {}).get("client_name") or (row or {}).get("client_company") or "a walkthrough"
    amt = f"${total:,.0f}" if isinstance(total, (int, float)) else "TBD"
    msg = (f"📄 Auto-quote DRAFTED — {doc} · {amt} · {client} ({brand})\n"
           f"It's in your {brand} Outlook drafts. Review and hit send when it looks right — "
           f"nothing has gone to the client.")
    if _ops_tg(msg):
        return
    try:                                    # fallback: wealth bot (only if ops token/chat absent)
        import iron_mind_v6 as V6
        V6.tg_send("🧾 " + msg, tag="auto_quote_draft")
    except Exception:
        pass


def run_auto_quote_cycle(limit: int = 5) -> dict:
    """Drain up to `limit` pending Vector/BMG walkthroughs into DRAFTED estimates + owner ping.
    Draft-gated, atomic-claimed, idempotent, Vector+BMG only. Safe to call on a schedule."""
    AQ, meta = _load_auto_quote()
    if AQ is None:
        return meta
    oc = OPS._oc
    try:
        kwargs = dict(
            limit=limit,
            supa_get=oc.supa_get,
            supa_patch=oc.supa_patch,
            price_job=lambda body: _price_via_api(oc, body),
            build_estimate=oc.build_estimate,
            draft_estimate=oc.draft_estimate,
            claim_fn=lambda rid: _atomic_claim(oc, rid),
            notify_owner=_notify_owner,
            log=lambda *a: None,
        )
        # Photo->inventory enrich only if the (deployed) processor accepts it. The CRM leg that
        # adds enrich_fn ships on its own PR; until that clone syncs, injecting it would raise
        # 'unexpected keyword argument' and break the live drain. Feature-detect, never assume.
        try:
            import inspect
            params = inspect.signature(AQ.process_quote_queue).parameters
            has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if "enrich_fn" in params or has_kwargs:
                kwargs["enrich_fn"] = _make_enrich_fn()
            if "post_price_fn" in params or has_kwargs:
                kwargs["post_price_fn"] = lambda r, p: _attach_comps(oc, r, p)   # comps sanity-check
        except Exception:
            pass
        out = AQ.process_quote_queue(**kwargs)
        try:                                # capture the calibration signal (auto total per draft)
            _log_calibration_pending((out or {}).get("results"))
        except Exception:
            pass
        return out
    except Exception as e:
        return {"ok": False, "error": f"auto-quote cycle failed: {str(e)[:200]}"}


# Registered as a gold-standard scheduled sequence (every 15 min; the processor no-ops on an
# empty queue, so off-hours cost is one cheap SELECT). Draft-only; Vector+BMG only.
# KEPT for reference / manual re-enable, but NO LONGER used to schedule the drain: running it as an
# LLM task-turn made the wealth (Iron Mind) bot narrate its reasoning into that chat — but quotes are
# an OPERATIONS concern (Alex 2026-07-04). The drain now runs as a SILENT code daemon (below) that
# never posts to the Iron Mind bot; only the DRAFTED owner-ping goes to @Becerra_Bot (Operations).
SCHEDULER_TASK = {
    "name": "auto_quote_drain",
    "prompt": ("[AUTO-QUOTE DRAIN — every 15 min]\n\n"
               "Call iron_mind_auto_quote.run_auto_quote_cycle(). Drains pending Vector/BMG "
               "walkthrough quote_requests into DRAFTED estimates (draft_only — NEVER sent to a "
               "client) and pings the owner. Output exactly NO_ACTION."),
    "trigger": {"type": "interval", "minutes": 15},
    "window_note": "Auto-quote queue drainer — every 15 min; draft-gated, Vector+BMG only",
}

_DRAIN_DAEMON_STARTED = False


def start_drain_daemon(interval_min: int = 15):
    """Run the quote drain as a SILENT background thread — NOT an LLM task-turn. It's a pure code call
    (run_auto_quote_cycle) that needs no reasoning, so running it as an agent turn only leaked the
    wealth bot's narration into a chat that isn't for quotes. This daemon drains quietly; the only
    user-facing output is the DRAFTED owner-ping, which already routes to the Operations bot. Idempotent
    (won't double-start); each cycle is wrapped so a failure never kills the loop."""
    global _DRAIN_DAEMON_STARTED
    if _DRAIN_DAEMON_STARTED:
        return {"ok": True, "already": True}
    import threading
    def _loop():
        import time as _t
        while True:
            try:
                run_auto_quote_cycle()
            except Exception as e:
                try:
                    print(f"[auto-quote daemon] cycle error (continuing): {e}", flush=True)
                except Exception:
                    pass
            _t.sleep(max(60, interval_min * 60))
    threading.Thread(target=_loop, name="auto-quote-drain", daemon=True).start()
    _DRAIN_DAEMON_STARTED = True
    return {"ok": True, "started": True, "interval_min": interval_min}

AUTO_QUOTE_TOOL_IMPLS = {
    "run_auto_quote_cycle": lambda **_kw: run_auto_quote_cycle(),
    "run_calibration_scan": lambda **_kw: run_calibration_scan(),
}
AUTO_QUOTE_TOOL_SCHEMAS = [{
    "name": "run_auto_quote_cycle",
    "description": ("Drain pending Vector/BMG walkthrough quote_requests NOW into DRAFTED estimates "
                    "(draft_only, never sent) + owner ping. Normally runs every 15 min; call on "
                    "demand to process a just-submitted walkthrough. Returns a summary."),
    "parameters": {"type": "object", "properties": {}, "required": []},
}, {
    "name": "run_calibration_scan",
    "description": ("Learn from the owner's edits: for every auto-quote whose estimate has been SENT, "
                    "compare the final total to the AUTO-drafted total and report the bias per move "
                    "type (delta_pct>0 = auto under-priced). Read-only; the signal that improves the "
                    "quoting engine over time."),
    "parameters": {"type": "object", "properties": {}, "required": []},
}]
