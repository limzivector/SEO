"""
iron_mind_photo_estimate.py — Phase 2 showpiece: instant photo -> AI SCOPE on
CLAUDE MAX (Opus 4.8 native vision). Vector/BMG ONLY; V/B never use OpenRouter.

WHY SCOPE-ONLY (no AI price): the CRM's real pricing model is base-quote-driven —
"the base quote is Alex's number; the system trusts it" (lib/bmg-addons.ts). BMG
runs base -> after-hours x1.5 -> $50 round (the rest is deprecated); Vector has no
rate card at all. So there is NO scope->price formula to honor — fabricating one
would fight the real model. The AI's job is the SCOPE (counting workstations/
offices/oversized/access from photos — its real strength); ALEX sets the base, and
the existing draft path applies the only real formula. Money-gate intact: the
customer never gets a price.

Flow: the CRM stamps contact.custom_values.photo_estimate_pending {photos, brand,
at} when a V/B lead texts photos. A poller (in iron_mind_telegram, where the Opus
brain lives) calls process_pending(): scope the photos on the Opus brain, ping
Alex with the scope so he sets the base fast, mark done. Pure + injectable
(brain_fn / sb_get / sb_patch / tg_fn) — no OpenRouter anywhere.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.request
from typing import Callable

_LABEL = {"vector": "Vector Installation Services", "bmg": "Business Moving Group"}
_VB_WORKSPACES = (
    "11111111-1111-4111-8111-111111111111",
    "44444444-4444-4444-8444-444444444444",
    "33333333-3333-4333-8333-333333333333",
)


def _download(url: str) -> str | None:
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            data = r.read()
        base = url.lower().split("?")[0]
        ext = ".png" if base.endswith(".png") else ".webp" if base.endswith(".webp") else ".jpg"
        f = tempfile.NamedTemporaryFile(delete=False, suffix=ext)
        f.write(data)
        f.close()
        return f.name
    except Exception:
        return None


_PROMPT = (
    "You are a senior estimator for a {kind} company. From the attached photos of a "
    "customer's space, scope a commercial {what}. Count ONLY what you can see; never "
    "invent. Reply with ONE JSON object and nothing else:\n"
    '{{"workstations":int|null,"private_offices":int|null,"conference_rooms":int|null,'
    '"oversized_items":[string],"floors_or_levels":int|null,"access_notes":string,'
    '"scope_summary":string,"confidence":"high"|"medium"|"low"}}\n'
    'Set confidence "low" if the photos are too few or unclear to scope. '
    "access_notes = stairs/elevator/dock/tight access if visible."
)


def scope_photos(brand: str, photo_urls: list[str], brain_fn: Callable[[str, list[str]], str]) -> dict | None:
    """Download photos, scope them on the Opus brain. brain_fn(prompt, paths) ->
    text. brain_fn MUST be a Claude Max vision call (claude_mcp attach_paths) —
    never OpenRouter. Returns the structured scope or None."""
    paths = [p for p in (_download(u) for u in (photo_urls or [])[:6]) if p]
    if not paths:
        return None
    kind = "commercial moving" if brand == "bmg" else "commercial installation"
    what = "office MOVE" if brand == "bmg" else "furniture/equipment INSTALLATION"
    try:
        txt = brain_fn(_PROMPT.format(kind=kind, what=what), paths)
    finally:
        for p in paths:
            try:
                os.unlink(p)
            except OSError:
                pass
    if not txt:
        return None
    m = re.search(r"\{.*\}", txt, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except Exception:
        return None

    def _i(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    return {
        "workstations": _i(d.get("workstations")),
        "private_offices": _i(d.get("private_offices")),
        "conference_rooms": _i(d.get("conference_rooms")),
        "oversized_items": [str(x) for x in (d.get("oversized_items") or [])][:12],
        "floors_or_levels": _i(d.get("floors_or_levels")),
        "access_notes": str(d.get("access_notes") or ""),
        "scope_summary": str(d.get("scope_summary") or ""),
        "confidence": d.get("confidence") if d.get("confidence") in ("high", "medium", "low") else "low",
    }


def _scope_line(s: dict) -> str:
    parts = []
    if s.get("workstations"):
        parts.append(f"{s['workstations']} workstations")
    if s.get("private_offices"):
        parts.append(f"{s['private_offices']} offices")
    if s.get("conference_rooms"):
        parts.append(f"{s['conference_rooms']} conf rooms")
    if s.get("oversized_items"):
        parts.append("oversized: " + ", ".join(s["oversized_items"]))
    if (s.get("floors_or_levels") or 1) > 1:
        parts.append(f"{s['floors_or_levels']} floors")
    return " · ".join(parts) or s.get("scope_summary") or "(scope unclear)"


def format_ping(brand: str, name: str, scope: dict, band: dict | None = None) -> str:
    head = f"📸 AI-scoped {_LABEL.get(brand, brand)} photo lead — {name}"
    body = f"Scope: {_scope_line(scope)} (confidence {scope.get('confidence')})"
    if scope.get("access_notes"):
        body += f"\nAccess: {scope['access_notes']}"
    if scope.get("scope_summary"):
        body += f"\n{scope['scope_summary']}"
    if band:
        body += (f"\n📊 Your comparable {_LABEL.get(brand, brand)} jobs: median ${band['median']:,.0f}, "
                 f"typical ${band['p25']:,.0f}–${band['p75']:,.0f} (from {band['n']} sent estimates)")
    note = " BMG auto-applies after-hours +50% + the $50 round on your base." if brand == "bmg" else ""
    tail = (f"You set the number and I'll draft it to this client for your one-tap send: "
            f"\"draft {brand} estimate for {name}, $____\".{note}")
    return f"{head}\n{body}\n{tail}"


def _name(c: dict) -> str:
    return (" ".join([c.get("first_name") or "", c.get("last_name") or ""]).strip()) or c.get("company_name") or "Lead"


def comparable_band(brand: str, sb_get: Callable[[str], list]) -> dict | None:
    """LIVE comparable price band from the REAL sent estimates (Alex 2026-06-19:
    "look at all estimates we sent, get a good idea of prices"). Pulls this brand's
    historical estimate totals and returns the p25/median/p75 band so the ping
    grounds Alex's base in his OWN actual pricing — not a made-up rate card. Always
    current; never invents a number."""
    import statistics
    wss = (("11111111-1111-4111-8111-111111111111", "44444444-4444-4444-8444-444444444444")
           if brand == "vector" else ("33333333-3333-4333-8333-333333333333",))
    try:
        rows = sb_get(f"estimates?select=total&workspace_id=in.({','.join(wss)})&total=gt.0&order=created_at.desc&limit=500")
    except Exception:
        return None
    tot = sorted(float(r["total"]) for r in (rows or []) if r.get("total"))
    if len(tot) < 5:
        return None
    return {"n": len(tot), "p25": tot[len(tot) // 4], "median": statistics.median(tot), "p75": tot[3 * len(tot) // 4]}


_VM_PROMPT = (
    "A customer left a VOICEMAIL for {label} (a {kind} company) and didn't reach anyone. "
    "Transcript:\n\"\"\"\n{transcript}\n\"\"\"\n\n"
    "Reply with ONE JSON object, nothing else:\n"
    '{{"customer_text":"...","summary":"...","suggested_reply":"..."}}\n'
    "customer_text = a SHORT, warm, professional SMS to text the caller back right now. Acknowledge "
    "what they actually said, and offer the next step (a free walkthrough or a quick callback). Do NOT "
    "quote prices, promise dates, or guarantee anything. End it with 'Reply STOP to opt out.' "
    "summary = one line for the owner (who + what they want). suggested_reply = a fuller reply the owner "
    "could send if he wants to handle it personally."
)


def process_voicemail_pending(*, sb_get: Callable[[str], list], sb_patch: Callable[[str, dict], None],
                              brain_fn: Callable[[str, list[str]], str],
                              send_sms_fn: Callable[[str, str, str], object],
                              tg_fn: Callable[[str], None],
                              log_fn: Callable = lambda *_a, **_k: None) -> int:
    """Intelligent voicemail on CLAUDE MAX (Alex 2026-06-19). The CRM stamps
    contact.custom_values.voicemail_pending {transcript, from, brand, at} when a
    V/B caller leaves a voicemail. Here: Opus reads the transcript, auto-texts the
    caller a SAFE contextual reply (no prices/commitments; opt-out-guarded via the
    send rail), pings Alex a summary + suggested deeper reply, and marks done.
    NO OpenRouter. brain_fn is the Claude Max text brain (pass [] for no images)."""
    import json as _json
    wslist = ",".join(_VB_WORKSPACES)
    try:
        rows = sb_get(
            "contacts?select=id,first_name,last_name,company_name,custom_values,workspace_id"
            f"&workspace_id=in.({wslist})&custom_values->voicemail_pending=not.is.null&limit=40"
        )
    except Exception as e:
        log_fn(f"[VOICEMAIL] query failed: {e}")
        return 0
    done = 0
    for c in rows or []:
        cv = c.get("custom_values") or {}
        vm = cv.get("voicemail_pending") or {}
        at = vm.get("at") or ""
        prev = (cv.get("voicemail_done") or {}).get("at") if isinstance(cv.get("voicemail_done"), dict) else None
        if prev and prev >= at:
            continue
        brand = vm.get("brand") if vm.get("brand") in ("vector", "bmg") else "vector"
        transcript = (vm.get("transcript") or "").strip()
        frm = vm.get("from") or ""
        if not transcript or not frm:
            continue
        try:
            label = _LABEL.get(brand, brand)
            kind = "commercial moving" if brand == "bmg" else "commercial installation"
            txt = brain_fn(_VM_PROMPT.format(label=label, kind=kind, transcript=transcript[:1500]), [])
            m = re.search(r"\{.*\}", txt or "", re.S)
            d = _json.loads(m.group(0)) if m else {}
            customer_text = str(d.get("customer_text") or "").strip()
            summary = str(d.get("summary") or "").strip()
            suggested = str(d.get("suggested_reply") or "").strip()
            who = _name(c)
            sent_ok = False
            if customer_text:
                try:
                    res = send_sms_fn(brand, frm, customer_text)
                    sent_ok = bool(res and (res.get("ok") if isinstance(res, dict) else res))
                except Exception as se:
                    log_fn(f"[VOICEMAIL] send failed: {se}")
            tg_fn(f"📞 Voicemail — {label} — {who} ({frm})\n"
                  f"What they said: {summary or transcript[:140]}\n"
                  f"{'✅ Auto-texted them back: ' + chr(34) + customer_text[:140] + chr(34) if (customer_text and sent_ok) else '❗ACTION: auto-text did NOT send — text them back yourself now.'}\n"
                  f"Suggested deeper reply: {suggested or '—'}")
            sb_patch(f"contacts?id=eq.{c['id']}", {"custom_values": {
                **cv,
                "voicemail_done": {"at": at},
                "last_voicemail": {"transcript": transcript, "at": at},
            }})
            done += 1
        except Exception as e:
            log_fn(f"[VOICEMAIL] process failed for {c.get('id')}: {e}")
    if done:
        log_fn(f"[VOICEMAIL] handled {done} voicemail(s) on Claude Max")
    return done


def process_pending(*, sb_get: Callable[[str], list], sb_patch: Callable[[str, dict], None],
                    brain_fn: Callable[[str, list[str]], str], tg_fn: Callable[[str], None],
                    log_fn: Callable = lambda *_a, **_k: None) -> int:
    """Find leads with a pending photo-estimate, scope each on Claude Max, ping Alex
    with the scope (he sets the base), mark done. Returns count. Crash-proof per
    lead. Call from a background loop where the Opus brain (brain_fn) is available."""
    wslist = ",".join(_VB_WORKSPACES)
    try:
        rows = sb_get(
            "contacts?select=id,first_name,last_name,company_name,custom_values,workspace_id"
            f"&workspace_id=in.({wslist})&custom_values->photo_estimate_pending=not.is.null&limit=40"
        )
    except Exception as e:
        log_fn(f"[PHOTO-EST] query failed: {e}")
        return 0
    done = 0
    for c in rows or []:
        cv = c.get("custom_values") or {}
        pend = cv.get("photo_estimate_pending") or {}
        at = pend.get("at") or ""
        prev = (cv.get("photo_estimate_done") or {}).get("at") if isinstance(cv.get("photo_estimate_done"), dict) else None
        if prev and prev >= at:
            continue  # already scoped this batch
        brand = pend.get("brand") if pend.get("brand") in ("vector", "bmg") else "vector"
        photos = pend.get("photos") or []
        if not photos:
            continue
        try:
            scope = scope_photos(brand, photos, brain_fn)
            if not scope:
                # NEVER silently drop a real photo lead (2026-07-02): ping Alex so it's
                # visible, and stamp done(failed) so it doesn't retry-spam every 150s.
                log_fn(f"[PHOTO-EST] scope failed for {c.get('id')}")
                try:
                    tg_fn(f"📸 Photo lead — {_LABEL.get(brand, brand)} — {_name(c)} — couldn't "
                          f"auto-scope the photos. Open the lead and set the estimate manually.")
                except Exception:
                    pass
                try:
                    sb_patch(f"contacts?id=eq.{c['id']}", {"custom_values": {
                        **cv, "photo_estimate_done": {"at": at, "failed": True}}})
                except Exception:
                    pass
                done += 1
                continue
            tg_fn(format_ping(brand, _name(c), scope, comparable_band(brand, sb_get)))
            sb_patch(f"contacts?id=eq.{c['id']}", {"custom_values": {
                **cv,
                "ai_estimate": {"scope": scope, "brand": brand, "at": at},
                "photo_estimate_done": {"at": at},
            }})
            done += 1
        except Exception as e:
            log_fn(f"[PHOTO-EST] process failed for {c.get('id')}: {e}")
    if done:
        log_fn(f"[PHOTO-EST] scoped {done} photo lead(s) on Claude Max")
    return done
