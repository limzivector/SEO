"""
Calendar -> installations sync.

Vector jobs live on the Outlook calendar but were never materialized into the
`installations` table, so the crew app (which reads installations) showed nothing
but the one job that happened to be in the table. This pulls job events from the
Vector Outlook calendar and upserts them as installation rows so the crew can see
and log against them. Idempotent: dedups on remote_calendar_event_id and on
(scheduled_date + a shared name token) so it never double-creates a job.

Run as a backfill now, and on a daily schedule going forward.
"""
from __future__ import annotations
import re
from datetime import datetime
from zoneinfo import ZoneInfo
import iron_mind_msgraph as mg
import iron_mind_supabase as sb

VEC = "11111111-1111-4111-8111-111111111111"
VEC_BUSINESS = "834dd94f-9b25-4d93-a460-198b3660880f"
# Dealer-invite jobs are materialized into their own workspace by the
# dealer-invite sync (with real POs and correct Pacific times). The calendar
# pulls the SAME events, so we must dedup against this workspace too -- otherwise
# every dealer job gets a second, PO-less, time-shifted copy in VEC (the ghosts).
DEALER = "44444444-4444-4444-8444-444444444444"

_UTC = ZoneInfo("UTC")
_PACIFIC = ZoneInfo("America/Los_Angeles")


def _to_pacific(iso_utc):
    """Outlook calendar_list_events returns naive ISO strings in UTC (tz='UTC').
    Convert to Pacific and return (date 'YYYY-MM-DD', time 'HH:MM'). Storing the
    raw UTC string was the 7-hour-late-ghost bug: 15:00Z became a literal 3:00pm
    instead of 8:00am PDT. DST-correct via zoneinfo. Returns (None, None) on junk."""
    s = (iso_utc or "")[:19]  # drop fractional seconds: 2026-06-08T15:00:00
    if len(s) < 16:
        return None, None
    try:
        dt = datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=_UTC)
    except ValueError:
        return None, None
    local = dt.astimezone(_PACIFIC)
    return local.strftime("%Y-%m-%d"), local.strftime("%H:%M")

# Events that are NOT jobs -- skip these subjects.
_SKIP = re.compile(r"(?i)(lunch|meeting|call with|1:1|review|holiday|pto|vacation|dentist|doctor|birthday)")
# A subject looks like a job if it has a job signal.
_JOB = re.compile(r"(?i)(install|deliver|decommission|pickup|pick up|will call|pull|survey|drop|order|PO\s*\d|DT\s*\d|VEC-|QL\d|reconfig|removal|receive|assembl)")


def _norm_tokens(s):
    return set(re.findall(r"[A-Za-z0-9]{4,}", (s or "").upper()))


_PHONE = re.compile(r"(\d{3})[.\-\s]?(\d{3})[.\-\s]?(\d{4})")
_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_STATE = re.compile(r",\s*([A-Z]{2})\b")


def _parse_phone(text):
    m = _PHONE.search(text or "")
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


def _parse_location(loc):
    """Best-effort split of an Outlook location string into (city, state, zip).
    e.g. '123 Main St, Irvine, CA 92618' -> ('Irvine','CA','92618'). Returns
    (None,None,None) when it can't tell -- site_address still carries the full
    string so nothing is lost."""
    loc = (loc or "").strip()
    if not loc:
        return None, None, None
    zip_ = (_ZIP.search(loc).group(1) if _ZIP.search(loc) else None)
    state = (_STATE.search(loc).group(1) if _STATE.search(loc) else None)
    city = None
    parts = [p.strip() for p in loc.split(",") if p.strip()]
    if state:
        # city is the comma-segment immediately before the 'STATE zip' segment
        for i, p in enumerate(parts):
            if re.match(rf"^{state}\b", p) and i >= 1:
                city = parts[i - 1]
                break
    return city, state, zip_


def sync(days_back=10, days_ahead=21, dry_run=False):
    cal = mg.calendar_list_events(account="vec", days_ahead=days_ahead, days_back=days_back)
    if not cal.get("ok"):
        return {"ok": False, "error": cal.get("error")}
    events = cal.get("events") or []

    # existing installations in the window: by event-id and by (date, name-tokens).
    # Query BOTH the Vector workspace and the dealer-invite workspace so a job
    # already materialized by the dealer-invite sync dedups against the calendar
    # copy instead of spawning a ghost twin.
    existing = sb.supa_get("installations", filter=f"workspace_id=in.({VEC},{DEALER})",
                           select=("id,project_name,scheduled_date,remote_calendar_event_id,"
                                   "dispatch_id,scheduled_end_time,site_phone,notes"),
                           order="created_at.desc", limit=400).get("rows") or []
    seen_event_ids = {e.get("remote_calendar_event_id") for e in existing if e.get("remote_calendar_event_id")}
    by_evid = {e.get("remote_calendar_event_id"): e for e in existing if e.get("remote_calendar_event_id")}
    by_date = {}
    for e in existing:
        by_date.setdefault(e.get("scheduled_date"), []).append(_norm_tokens(e.get("project_name")))

    def _enrich(ev, subj, date, time_, evid):
        """Build the enrichment payload from a calendar event. dispatch_id =
        the Outlook event id is the key field: the crew app treats an install
        whose dispatch_id looks like an Outlook event id as a 'dealer invite'
        and fetches its calendar attachments (POs / floor plans / scope docs).
        Without it, synced jobs showed up but their PDFs never loaded."""
        _, end_time = _to_pacific(ev.get("end"))
        loc = ev.get("location") or ""
        city, state, zip_ = _parse_location(loc)
        preview = (ev.get("preview") or "").strip()
        phone = _parse_phone(preview) or _parse_phone(loc)
        return {
            "dispatch_id": evid,                 # <- lights up PDF/attachment fetch
            "scheduled_end_time": end_time,
            "site_city": city, "site_state": state, "site_zip": zip_,
            "site_phone": phone,
            "notes": (preview[:1000] or None),
        }

    created, updated, skipped, errors = [], [], [], []
    for ev in events:
        subj = (ev.get("subject") or "").strip()
        start = ev.get("start") or ""
        if ev.get("all_day") or not start or not subj:
            skipped.append((subj, "all-day/blank")); continue
        if _SKIP.search(subj) or not _JOB.search(subj):
            skipped.append((subj, "not a job")); continue
        date, time_ = _to_pacific(start)       # UTC -> Pacific (date can roll back a day)
        if not date:
            skipped.append((subj, "unparseable start")); continue
        evid = ev.get("id")
        enrich = _enrich(ev, subj, date, time_, evid)

        # already linked -> BACKFILL enrichment on empty fields only (never clobber
        # manual edits): set dispatch_id/end-time/site/notes where currently blank.
        if evid in seen_event_ids:
            cur = by_evid.get(evid) or {}
            patch = {}
            if not cur.get("dispatch_id"):        patch["dispatch_id"] = enrich["dispatch_id"]
            if not cur.get("scheduled_end_time") and enrich["scheduled_end_time"]:
                patch["scheduled_end_time"] = enrich["scheduled_end_time"]
            if not cur.get("site_phone") and enrich["site_phone"]:
                patch["site_phone"] = enrich["site_phone"]
            if not cur.get("notes") and enrich["notes"]:
                patch["notes"] = enrich["notes"]
            if patch and not dry_run:
                u = sb.supa_patch("installations", filter=f"id=eq.{cur.get('id')}",
                                  updates=patch, authorize=True)
                if u.get("ok"): updated.append((subj, list(patch.keys())))
                else: errors.append((subj, u.get("error")))
            elif patch:
                updated.append((subj, list(patch.keys()), "DRY"))
            else:
                skipped.append((subj, "already enriched"))
            continue

        # dedup: an installation same date sharing a strong name token (e.g. ZURICH / PO#)
        toks = _norm_tokens(subj)
        if any(len(toks & ex) >= 1 and (toks & ex) for ex in by_date.get(date, [])):
            # require a meaningful shared token (>=5 chars or a digit run) to avoid false dedup
            strong = {t for t in toks if len(t) >= 5 or t.isdigit()}
            if any(strong & ex for ex in by_date.get(date, [])):
                skipped.append((subj, "matches existing job")); continue
        row = {
            "workspace_id": VEC, "business_id": VEC_BUSINESS,
            "project_name": subj[:200],
            "client_company": (subj.split("|")[-1].strip()[:120] if "|" in subj else None),
            "status": "scheduled",
            "scheduled_date": date,
            "scheduled_time": time_,
            "site_address": (ev.get("location") or None),
            "remote_calendar_event_id": evid,
            "remote_calendar_mailbox": "vec",
            "crew": [], "linked_pos": [],
            **{k: v for k, v in enrich.items() if v is not None},
        }
        if dry_run:
            created.append((subj, date, "DRY")); continue
        r = sb.supa_post("installations", row)
        if r.get("ok"):
            created.append((subj, date))
            by_date.setdefault(date, []).append(toks)
            seen_event_ids.add(evid)
        else:
            errors.append((subj, r.get("error")))
    return {"ok": True, "created": created, "updated": updated,
            "skipped_count": len(skipped), "skipped": skipped, "errors": errors}


if __name__ == "__main__":
    import sys
    dry = "--dry" in sys.argv
    out = sync(dry_run=dry)
    print("ok:", out.get("ok"), "| created:", len(out.get("created") or []),
          "| updated:", len(out.get("updated") or []),
          "| skipped:", out.get("skipped_count"), "| errors:", len(out.get("errors") or []))
    for c in (out.get("created") or []):
        print("  CREATE", c)
    for u in (out.get("updated") or []):
        print("  UPDATE", u)
    for e in (out.get("errors") or []):
        print("  ERROR", e)
