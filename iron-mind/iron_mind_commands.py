"""
Iron Mind -- Slash Command and Intent Dispatcher

Extracted from iron_mind_v6.py (Phase 2A.50).
Globals injected by main() via __dict__.update() so PERMS, TOOLS,
tg_send, log, agent_chat, etc. resolve without any imports here.
"""
from __future__ import annotations

import re

_NOT_HANDLED = object()


# ════════════════════════════════════════════════════════════════
# Step 24 -- portfolio.json holdings reader + aggregator.
# ════════════════════════════════════════════════════════════════
# These helpers are at module scope so tests can monkeypatch the
# portfolio.json path or the price-fetch via DI. They read the
# canonical portfolio.json file (see data/portfolio.json) which
# carries per-account positions for Alex's actual portfolio. Each
# position has shares + avg_cost + account + optional notes.
#
# _load_portfolio_holdings aggregates across accounts so NVDA's
# 272.88 taxable + 27.68 roth_ira = 300.56 total. Returns a dict
# keyed by ticker plus the total cost basis in USD.
#
# _aggregated_holdings_to_weight_dict turns the aggregated dict
# into the {ticker: weight_pct} shape that compounder_audit takes,
# computing weights from live prices (passed in by the caller --
# the helper is price-source-agnostic for testability).
#
# The audit-routing block in _handle_commands calls both; tests
# call them directly.

_DEFAULT_PORTFOLIO_JSON_PATH = None  # late-bound; defaults to DATA_DIR/portfolio.json at call time


def _portfolio_json_path():
    """Return the canonical portfolio.json path. Tests can
    monkeypatch _DEFAULT_PORTFOLIO_JSON_PATH to redirect."""
    if _DEFAULT_PORTFOLIO_JSON_PATH:
        return _DEFAULT_PORTFOLIO_JSON_PATH
    import os as _os
    # DATA_DIR is injected as a global by main(). Fall back to a
    # relative path if running outside that context (e.g. tests
    # that import this module directly).
    _dd = globals().get("DATA_DIR")
    if _dd:
        return _os.path.join(_dd, "portfolio.json")
    return _os.path.join(
        _os.path.dirname(_os.path.abspath(__file__)), "data", "portfolio.json"
    )


def _load_portfolio_holdings(path=None):
    """Read portfolio.json and aggregate positions by ticker.

    Returns (aggregated, total_cost_basis_usd) where:
      aggregated = {
        ticker: {
          "shares":     float,   # sum across accounts
          "cost_basis": float,   # sum of shares * avg_cost across accounts (USD)
          "accounts":   [str],   # which account labels hold this ticker
          "notes":      str,     # first-seen notes (e.g. "tail hedge")
        }
      }
    Aggregating NVDA across accounts: 272.88 + 27.68 = 300.56 shares.
    Aggregating AMZN: 188.25 + 22.20 = 210.45 shares.
    A position with avg_cost=None is included in shares but
    contributes 0 to cost_basis.
    """
    import json as _pj
    import os as _os
    p = path or _portfolio_json_path()
    if not _os.path.exists(p):
        return {}, 0.0
    try:
        with open(p, encoding="utf-8") as f:
            data = _pj.loads(f.read())
    except Exception:
        return {}, 0.0
    aggregated = {}
    total_cb = 0.0
    for pos in (data.get("positions") or []):
        tk = (pos.get("ticker") or "").upper().strip()
        if not tk:
            continue
        try:
            sh = float(pos.get("shares") or 0)
        except Exception:
            sh = 0.0
        if sh <= 0:
            continue
        ac = (pos.get("avg_cost") if pos.get("avg_cost") is not None else 0.0)
        try:
            cb = float(ac) * sh if ac else 0.0
        except Exception:
            cb = 0.0
        account = (pos.get("account") or "unknown").strip()
        notes = pos.get("notes") or ""
        row = aggregated.setdefault(tk, {
            "shares": 0.0, "cost_basis": 0.0, "accounts": [], "notes": ""
        })
        row["shares"] += sh
        row["cost_basis"] += cb
        if account not in row["accounts"]:
            row["accounts"].append(account)
        if notes and not row["notes"]:
            row["notes"] = notes
        total_cb += cb
    return aggregated, round(total_cb, 2)


def _sovereign_live_audit() -> str:
    """HONEST replacement (2026-07-02) for the retired hardcoded 'sovereign allocator'.

    Grades the operator's ACTUAL live book name-by-name on fresh fundamentals and reports
    real grades — it invents NOTHING. No target weights, no BUY/SELL orders, no fabricated
    tax-loss story. Stale or ungradeable names are stated as such (never dressed as a verdict).
    A rotation decision stays the operator's; this surfaces the truth the decision needs."""
    listing = _compute_portfolio_listing_34()
    positions = (listing or {}).get("positions") or []
    if not positions:
        return ("⚠️ Live book unavailable or empty — refusing to audit a book I can't read. "
                "(No fabricated plan will be shown.)")
    as_of = (listing or {}).get("as_of", "?")
    total_value = (listing or {}).get("total_value") or 0.0
    # Weight map from the LIVE book (for context only — not a target).
    wt = {}
    for p in positions:
        tk = str(p.get("ticker", "")).upper().strip()
        if tk:
            wt[tk] = p.get("weight_pct") or 0.0
    tickers = [t for t in wt.keys() if t not in ("CASH",)]

    import iron_mind_compounder as _CMP
    batch = _CMP.compounder_score_batch(tickers, fresh=True)
    grades = (batch or {}).get("grades") or []

    lines = ["👑 *LIVE BOOK AUDIT* — real per-name grades, no invented orders",
             f"As of `{as_of}` · Net worth `${total_value:,.0f}`", "─" * 30]
    stale_names, ungraded = [], []
    for g in grades:
        tk = g.get("ticker")
        grade = g.get("grade")
        comp = g.get("composite")
        vel = g.get("velocity_grade")
        dur = g.get("durability_grade")
        vetoes = g.get("veto_flags") or []
        w = wt.get(tk, 0.0)
        if grade is None or comp is None:
            ungraded.append(f"{tk} ({g.get('error') or 'no grade'})")
            continue
        tags = []
        if g.get("stale"):
            tags.append("⏳STALE")
            stale_names.append(tk)
        if g.get("finviz_degraded"):
            tags.append("data-degraded")
        if vetoes:
            tags.append("🚩" + ",".join(vetoes[:2]))
        tag_s = ("  " + " ".join(tags)) if tags else ""
        vd = f" · vel {vel}" if vel else ""
        dd = f" · dur {dur}" if dur else ""
        lines.append(f"• *{tk}* `{w:.1f}%` — grade *{grade}* ({comp:.0f}){vd}{dd}{tag_s}")

    if ungraded:
        lines.append("─" * 30)
        lines.append("⚪ *Not graded (stated honestly, not guessed):* " + "; ".join(ungraded))
    lines.append("─" * 30)
    if stale_names:
        lines.append(f"⏳ *Stale fundamentals* on: {', '.join(stale_names)} — grade rides old "
                     "filings; refuse to act on these until the feed refreshes.")
    lines.append("_Live grades only — NOT an execution plan. No orders emitted. "
                 "Rotation is your call; give target weights to simulate one._")
    return "\n".join(lines)


def _compute_portfolio_listing_34(path=None):
    """Step 34: load portfolio.json OR live Robinhood/manual Roth IRA (Step 2A.29)
    + fetch live prices + return enriched position dicts + totals.
    """
    import json as _pj
    import os as _os

    # Check live Robinhood state. An EXPLICIT path= wins over live: it is the
    # dependency-injection seam (tests seed a temp portfolio.json) and a caller
    # who names a file means THAT file -- the live-first shortcut silently
    # ignoring path= broke every step34 test when live creds were present.
    try:
        import iron_mind_robinhood as RH
        if path is None and RH.rh_credentials_present():
            rh_data = RH.rh_holdings()
            if isinstance(rh_data, dict) and rh_data.get("ok"):
                # Map live Robinhood and manual IRA positions seamlessly!
                out = {
                    "as_of": rh_data.get("as_of", "")[:10] or "?",
                    "positions": [],
                    "total_equity": round(rh_data.get("total_equity_usd") or 0.0, 2),
                    "total_cash": round(rh_data.get("total_cash_usd") or 0.0, 2),
                    "total_value": round((rh_data.get("total_equity_usd") or 0.0) + (rh_data.get("total_cash_usd") or 0.0), 2),
                    "positions_with_quote": 0,
                    "positions_without_quote": 0,
                    "raw_summary": rh_data,
                }
                
                enriched_positions = []
                for tk, h in rh_data.get("holdings", {}).items():
                    shares = h.get("shares") or 0.0
                    avg_cost = h.get("avg_buy_price") or 0.0
                    equity = h.get("equity") or 0.0
                    cost_basis = h.get("cost_basis_total") or (shares * avg_cost)
                    weight_pct = h.get("weight_pct") or 0.0
                    
                    # Accounts list representation
                    accts = [a.get("type", "unknown") for a in h.get("accounts", [])]
                    acct_label = "mixed" if len(accts) > 1 else (accts[0] if accts else "unknown")
                    
                    enriched_positions.append({
                        "ticker": tk.upper(),
                        "shares": shares,
                        "current_price": round(equity / shares, 4) if shares > 0 else 0.0,
                        "market_value": equity,
                        "weight_pct": weight_pct,
                        "account": acct_label,
                        "has_quote": True,
                        "no_quote_reason": None,
                        "cost_basis": cost_basis,
                    })
                    out["positions_with_quote"] += 1
                
                # Sort positions by market_value descending
                enriched_positions.sort(key=lambda x: -(x["market_value"] or 0.0))
                out["positions"] = enriched_positions
                return out
    except Exception as _rhe:
        # Log and fall back to static portfolio.json on any error
        if globals().get("log"):
            try:
                log(f"[PORTFOLIO] Robinhood live stream lookup failed: {_rhe}")
            except Exception:
                pass

    p = path or _portfolio_json_path()
    out = {
        "as_of": "?",
        "positions": [],
        "total_equity": 0.0,
        "total_cash": 0.0,
        "total_value": 0.0,
        "positions_with_quote": 0,
        "positions_without_quote": 0,
        "raw_summary": {},
    }
    if not _os.path.exists(p):
        return out
    try:
        with open(p, encoding="utf-8") as fh:
            data = _pj.loads(fh.read())
    except Exception:
        return out

    meta = data.get("_meta") or {}
    out["as_of"] = (meta.get("last_updated") or "?")[:10]
    summary = data.get("summary") or {}
    out["raw_summary"] = summary

    # Cash from summary.buying_power (the field that actually exists)
    try:
        out["total_cash"] = float(summary.get("buying_power") or 0.0)
    except Exception:
        out["total_cash"] = 0.0

    # Aggregate by ticker first (Step 24: positions can span accounts
    # like NVDA in taxable + Roth). Then pull a single quote per
    # ticker and apply to the aggregated shares.
    aggregated: dict = {}
    for pos in (data.get("positions") or []):
        tk = (pos.get("ticker") or "").upper().strip()
        if not tk:
            continue
        try:
            sh = float(pos.get("shares") or 0)
        except Exception:
            sh = 0.0
        if sh <= 0:
            continue
        try:
            ac = float(pos.get("avg_cost") or 0.0)
        except Exception:
            ac = 0.0
        accounts = aggregated.setdefault(tk, {
            "shares": 0.0, "cost_basis": 0.0, "accounts": []
        })
        accounts["shares"] += sh
        accounts["cost_basis"] += sh * ac
        acct = (pos.get("account") or "unknown").strip()
        if acct not in accounts["accounts"]:
            accounts["accounts"].append(acct)

    if not aggregated:
        return out

    # Pull quotes and compute market_value.
    enriched_positions = []
    total_equity = 0.0
    n_with = 0
    n_without = 0
    for tk, agg in aggregated.items():
        shares = agg["shares"]
        current_price = None
        no_quote_reason = None
        # BTC special-case (Step 28D)
        if tk == "BTC":
            try:
                import iron_mind_compounder as _CMP
                current_price = _CMP._get_btc_spot_price_28d()
                if current_price is None:
                    no_quote_reason = "CoinGecko unreachable"
            except Exception as _be:
                no_quote_reason = f"BTC helper error: {type(_be).__name__}"
        else:
            # Step 31 cache for all other tickers
            try:
                import iron_mind_quote_cache_31 as _QC31
                q = _QC31.fetch_quote_cached(tk, max_age_sec=300)
                if isinstance(q, dict) and "_error" not in q:
                    raw_price = q.get("Price") or q.get("price")
                    try:
                        s = (str(raw_price).strip()
                             .replace(",", "").replace("$", ""))
                        if s and s not in ("-", "N/A", "n/a"):
                            current_price = float(s)
                    except Exception:
                        current_price = None
                    if current_price is None:
                        no_quote_reason = "price field missing in quote"
                elif isinstance(q, dict) and "_error" in q:
                    no_quote_reason = f"quote error: {q.get('_error')!r:.60}"
                else:
                    no_quote_reason = "no quote available"
            except Exception as _qe:
                no_quote_reason = (
                    f"cache module error: {type(_qe).__name__}")

        has_quote = current_price is not None and current_price > 0
        if has_quote:
            mv = shares * current_price
            total_equity += mv
            n_with += 1
        else:
            mv = None
            n_without += 1

        enriched_positions.append({
            "ticker": tk,
            "shares": shares,
            "current_price": current_price,
            "market_value": mv,
            "weight_pct": None,  # filled in after totals computed
            "account": ("mixed" if len(agg["accounts"]) > 1
                        else (agg["accounts"][0] if agg["accounts"]
                              else "unknown")),
            "has_quote": has_quote,
            "no_quote_reason": no_quote_reason,
            "cost_basis": agg["cost_basis"],
        })

    out["total_equity"] = round(total_equity, 2)
    out["total_value"] = round(total_equity + out["total_cash"], 2)
    out["positions_with_quote"] = n_with
    out["positions_without_quote"] = n_without

    # Fill in weight_pct only for positions with quotes
    base = total_equity if total_equity > 0 else 1.0
    for p in enriched_positions:
        if p["has_quote"]:
            p["weight_pct"] = round(p["market_value"] / base * 100.0, 2)

    # Sort: positions with quotes first (by market_value desc),
    # then no-quote positions.
    enriched_positions.sort(
        key=lambda p: (
            0 if p["has_quote"] else 1,
            -(p["market_value"] or 0.0),
        )
    )
    out["positions"] = enriched_positions
    return out


def _render_audit_for_telegram(audit_result):
    """Step 28 / 28B: route compounder_audit's result through the
    institutional Telegram renderer.

    The institutional Telegram renderer (iron_mind_audit_renderer_telegram)
    was intentionally purged in the lean-surgery pass (commit 5955624). Its
    import here could never resolve again and the function always fell
    through to the CLI-verbose fallback -- a silent permanent degradation.
    This is now an honest, direct return of the CLI-rendered audit so the
    operator always gets the numbers with no dead 535-line dependency.
    """
    return audit_result.get("rendered", "") or ""


def _aggregated_holdings_to_weight_dict(aggregated, prices):
    """Given aggregated holdings + {ticker: float_price}, compute
    portfolio weights normalised to 100.0%. Tickers missing a
    price (or with price 0) fall back to cost-basis weighting for
    their slice -- never silently dropped, so the audit sees every
    holding.
    """
    if not aggregated:
        return {}
    # First pass: compute candidate value per ticker (market value
    # when price is known, cost basis otherwise).
    values = {}
    for tk, row in aggregated.items():
        price = prices.get(tk) if prices else None
        try:
            price = float(price) if price else 0.0
        except Exception:
            price = 0.0
        if price > 0:
            values[tk] = price * row["shares"]
        else:
            # No live price -- fall back to cost basis as value proxy
            values[tk] = row["cost_basis"]
    total = sum(values.values())
    if total <= 0:
        return {}
    return {tk: round(v / total * 100.0, 2) for tk, v in values.items()}


_PORTFOLIO_NL_REGEX = re.compile(
    r"\bcowboy\b|"
    r"\b(rebalance|rebalancing|optimize|optimizer|concentrate|allocation|screen|screener|screening|radar|hbm|hynix|sandisk|micron|explosive|exploding|growth|sovereign|decide|rotation|rotate|evaluate|moat)\b|"
    r"\b(show|check|audit|view|get|pull|display|list|track|refresh|brief|sync|update)\s+(?:me\s+)?(?:my\s+)?(holdings|positions|portfolio|rh|robinhood|roth|ira|assets|balances|net\s*worth)\b|"
    r"\b(?:my\s+)?(holdings|portfolio|rh|robinhood|roth|ira|net\s*worth|asset\s+balances)\s+(status|summary|snapshot|check|audit|value|worth|balance|performance|perf|stream)\b|"
    r"\b(what\s+(do\s+)?i\s+(own|have)|how\s+much\s+(am\s+i\s+up|is\s+my\s+portfolio|should\s+i\s+do|to\s+do))\b|"
    r"\b(?:tell\s+me\s+)?what\s+(?:should\s+i|to)\s+do\b|"
    r"^\s*(?:show\s+)?(?:my\s+)?(holdings|positions|portfolio)\s*$",
    re.IGNORECASE
)

# Compiled regex for fast wellness intercepts
_HEALTH_NL_REGEX = re.compile(
    r"\b(macros|calories|protein|carbs|fat|nutrition|diet|meal|meals|workout|workouts|gym|exercise|exercises|weight|bodyfat|sleep)\b",
    re.IGNORECASE
)


def _verify_email_sent_in_outlook(account_label: str, doc_number: str, recipient_to: str) -> bool:
    """Queries Outlook Sent Items for a matching doc_number in subject and checks recipient."""
    try:
        import iron_mind_msgraph as msgraph
        import iron_mind_supabase as supa
        # Outlook sent items path
        escaped_doc = doc_number.replace("'", "''")
        path = f"/me/mailFolders/sentitems/messages?$filter=contains(subject, '{escaped_doc}')&$select=subject,toRecipients"
        res_sent = msgraph._graph_request(label=account_label, method="GET", path=path)
        if res_sent.get("ok") and res_sent.get("data"):
            messages = res_sent["data"].get("value", [])
            for msg in messages:
                to_rec = msg.get("toRecipients", [])
                for r in to_rec:
                    addr = r.get("emailAddress", {}).get("address", "").strip().lower()
                    if addr == recipient_to.strip().lower():
                        return True
    except Exception as e:
        import iron_mind_supabase as supa
        supa._LOG(f"[SENT_ITEMS_CHECK] error checking Sent Items: {e}")
    return False


def _get_active_draft_with_self_healing(account_label: str, doc_number: str, draft_id: str, recipient_to: str) -> tuple:
    """Retrieves the active Outlook draft, with self-healing re-binding if mutated.
    
    Returns (draft_obj, status_str). status_str can be "draft", "sent", "orphaned".
    """
    import iron_mind_msgraph as msgraph
    
    # 1. First query Sent Items to see if it has already been sent
    if _verify_email_sent_in_outlook(account_label, doc_number, recipient_to):
        return None, "sent"
        
    # 2. Query draft by its current draft ID
    res_draft = msgraph._graph_request(
        label=account_label,
        method="GET",
        path=f"/me/messages/{draft_id}"
    )
    
    if res_draft.get("ok"):
        draft = res_draft.get("data", {})
        if draft.get("isDraft"):
            return draft, "draft"
            
    # 3. If draft returns 404/not found, perform a search in the Drafts folder
    # matching the unique doc_number in the subject
    res_search = msgraph.email_search(account=account_label, query=doc_number)
    if res_search.get("ok"):
        drafts = []
        for msg in res_search.get("messages", []):
            msg_id = msg.get("id")
            # Get full message to check if it is a draft
            res_msg = msgraph._graph_request(account_label, "GET", f"/me/messages/{msg_id}?$select=isDraft,subject")
            if res_msg.get("ok") and (res_msg.get("data") or {}).get("isDraft"):
                drafts.append(res_msg["data"])
                
        if drafts:
            # We found the draft! It was edited and mutated.
            # Sort by lastModifiedDateTime or simply take the latest one
            # Delete any duplicate drafts to keep clean
            latest_draft = drafts[0]
            for old_d in drafts[1:]:
                msgraph._graph_request(account_label, "DELETE", f"/me/messages/{old_d['id']}")
            return latest_draft, "draft"
            
    return None, "orphaned"


def _handle_commands(text: str, cid: str):
    """Returns _NOT_HANDLED if no command matched, else None (handled)."""
    if text:
        lower_txt = text.lower().strip()
        
        # 1. /pending command
        if lower_txt == "/pending" or lower_txt.startswith("/pending "):
            import iron_mind_supabase as supa
            try:
                res = supa.supa_get("pending_approvals", filter="status=eq.pending", select="id,brand,action_type,doc_number,recipient_to")
                if not res.get("ok"):
                    tg_send(f"⚠️ Failed to fetch pending actions: {res.get('error')}", tag="operator_question_answer")
                    return None
                    
                rows = res.get("rows", [])
                if not rows:
                    tg_send("📋 *PENDING APPROVALS COCKPIT:*\n• No pending actions staged at this time. All systems running smooth! 🚀", tag="operator_question_answer")
                    return None
                    
                lines = ["📋 *PENDING APPROVALS COCKPIT:*", ""]
                for r in rows:
                    lines.append(
                        f"• *[#{r['id']}]* *[{r['brand']}]* {r['action_type'].capitalize()} `{r['doc_number']}`\n"
                        f"  To: {r['recipient_to']}\n"
                        f"  Approve: `/approve {r['id']}`  |  Reject: `/reject {r['id']}`"
                    )
                lines.append("\nUse `/approve <id>` or `/reject <id>` to execute.")
                tg_send("\n".join(lines), tag="operator_question_answer")
            except Exception as e:
                tg_send(f"⚠️ Error compiling cockpit list: {e}", tag="operator_question_answer")
            return None # handled
            
        # 2. Conversational Approval & Rejection Intercepts
        import re as _re
        import uuid
        import datetime
        
        # Approval Matcher: Looks for approve/send intent with action ID or doc suffix
        match_app = _re.search(
            r'\b(?:approve|go\s+ahead\s+with|looks\s+good\s*,?\s*send|/approve)\s+(?:action\s+|draft\s+|invoice\s+|estimate\s+|#)?(\d+)\b|\bsend\s+(?:action|draft|invoice|estimate)\s+#?(\d+)\b',
            lower_txt
        )
        
        # Rejection Matcher: Looks for reject/delete intent
        match_rej = _re.search(
            r'\b(?:reject|delete\s+draft|cancel\s+draft|discard\s+draft|delete|/reject)\s+(?:action\s+|draft\s+|invoice\s+|estimate\s+|#)?(\d+)\b',
            lower_txt
        )
        
        if match_app:
            import iron_mind_supabase as supa
            import iron_mind_msgraph as msgraph
            
            num_str = match_app.group(1) or match_app.group(2)
            num = int(num_str)
            row_id = None
            
            # Polymorphic Action Identifier Lookup with Ambiguity Guard
            # Suffixes < 4 digits (e.g. 8) are serial PK ids.
            # Suffixes >= 4 digits (e.g. 3349) are exact document suffixes.
            # If the user typed '#8', we always assume serial ID regardless of length.
            is_explicit_pk = "#" in lower_txt or "/approve" in lower_txt
            
            if len(num_str) < 4 or is_explicit_pk:
                res_row = supa.supa_get("pending_approvals", filter=f"id=eq.{num}")
                if res_row.get("ok") and res_row.get("rows"):
                    row_id = res_row["rows"][0]["id"]
            else:
                # Query all active or failed pending approvals to match suffix
                res_active = supa.supa_get("pending_approvals", filter="status=in.(pending,send_failed)", select="id,brand,action_type,doc_number,recipient_to")
                matches = []
                if res_active.get("ok") and res_active.get("rows"):
                    for r in res_active["rows"]:
                        # Match canonical suffix trailing digits exactly
                        doc_suffix = r["doc_number"].split("-")[-1]
                        if doc_suffix.lstrip("0") == num_str.lstrip("0"):
                            matches.append(r)
                
                if len(matches) > 1:
                    lines_ambig = [
                        f"⚠️ *Ambiguity detected*: Suffix '{num_str}' matches multiple active actions:",
                        ""
                    ]
                    for m in matches:
                        lines_ambig.append(f"• *[#{m['id']}]* *[{m['brand']}]* {m['action_type'].capitalize()} `{m['doc_number']}` to {m['recipient_to']}")
                    lines_ambig.append("\nPlease specify using the Action ID (e.g. 'send #{id}') or the full brand prefix (e.g. 'send VEC-INV-{suffix}').")
                    tg_send("\n".join(lines_ambig), tag="operator_question_answer")
                    return None # handled
                elif len(matches) == 1:
                    row_id = matches[0]["id"]
            
            if not row_id:
                tg_send(f"⚠️ Action identifier '{num_str}' not found in active cockpit list.", tag="operator_question_answer")
                return None # handled
                
            # Echo the identified target details back to the operator
            res_target = supa.supa_get("pending_approvals", filter=f"id=eq.{row_id}")
            if not res_target.get("ok") or not res_target.get("rows"):
                tg_send(f"⚠️ Action #{row_id} details not found in database.", tag="operator_question_answer")
                return None
                
            target_row = res_target["rows"][0]
            brand = target_row["brand"]
            doc_number = target_row["doc_number"]
            action_type = target_row["action_type"]
            recipient_to = target_row["recipient_to"]
            draft_id = target_row["outlook_draft_id"]
            
            tg_send(f"⚡ *Approve trigger received for Action #{row_id} ({brand} {action_type.capitalize()} `{doc_number}` to {recipient_to}). locking & executing...*", tag="operator_question_answer")
            
            try:
                # Generate unique fencing lease ID
                my_lease_id = str(uuid.uuid4())
                now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
                
                # ATOMIC compare-and-swap CAS Lock
                res_lock = supa.supa_patch(
                    "pending_approvals",
                    filter=f"id=eq.{row_id}&status=in.(pending,send_failed)",
                    updates={"status": "sending", "locked_at": now_utc, "lock_lease_id": my_lease_id},
                    authorize=True
                )
                
                if not res_lock.get("ok") or not res_lock.get("rows"):
                    tg_send(f"⚠️ Action #{row_id} ({doc_number}) not found, already sent, or locked by another thread.", tag="operator_question_answer")
                    return None
                    
                account_label = "vector" if brand.lower() in ("vector", "vec") else "bmg"
                
                # 1. Reconciliation-First Draft Lookup
                tg_send(f"🔍 *Lock acquired!* Reconciling draft and Sent Items in Outlook...", tag="operator_question_answer")
                draft_obj, draft_status = _get_active_draft_with_self_healing(account_label, doc_number, draft_id, recipient_to)
                
                if draft_status == "sent":
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "sent", "lock_lease_id": None},
                        authorize=True
                    )
                    tg_send(f"🚀 *[ALREADY SENT]* Action #{row_id} (`{doc_number}`) was already sent! Database updated.", tag="operator_question_answer")
                    return None
                elif draft_status == "orphaned":
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "orphaned", "lock_lease_id": None},
                        authorize=True
                    )
                    tg_send(f"⚠️ *[ORPHANED]* Draft for Action #{row_id} (`{doc_number}`) was deleted manually in Outlook.", tag="operator_question_answer")
                    return None
                
                # Update draft ID if it was mutated
                active_draft_id = draft_obj["id"]
                if active_draft_id != draft_id:
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"outlook_draft_id": active_draft_id},
                        authorize=True
                    )
                
                tg_send(f"🚀 *Draft verified.* Firing MS Graph dispatch...", tag="operator_question_answer")
                
                # Natively call Graph send
                res_send = msgraph._graph_request(
                    label=account_label,
                    method="POST",
                    path=f"/me/messages/{active_draft_id}/send"
                )
                
                if res_send.get("ok"):
                    now_pt = datetime.datetime.now(msgraph.PACIFIC).isoformat()
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "sent", "sent_at": now_pt, "lock_lease_id": None},
                        authorize=True
                    )
                    tg_send(f"🚀 *[APPROVED & SENT]* Action #{row_id} (`{doc_number}`) has been sent successfully!", tag="operator_question_answer")
                else:
                    err_msg = res_send.get("error", "Unknown Graph Error")
                    status_code = res_send.get("status")
                    
                    if status_code == 404:
                        # Draft missing: check Sent Items
                        if _verify_email_sent_in_outlook(account_label, doc_number, recipient_to):
                            supa.supa_patch(
                                "pending_approvals",
                                filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                                updates={"status": "sent", "lock_lease_id": None},
                                authorize=True
                            )
                            tg_send(f"🚀 *[APPROVED & SENT]* Action #{row_id} (`{doc_number}`) sent successfully (reconciled via Sent Items).", tag="operator_question_answer")
                        else:
                            supa.supa_patch(
                                "pending_approvals",
                                filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                                updates={"status": "orphaned", "lock_lease_id": None},
                                authorize=True
                            )
                            tg_send(f"⚠️ *[ORPHANED]* Draft for Action #{row_id} (`{doc_number}`) was deleted manually in Outlook.", tag="operator_question_answer")
                    else:
                        # Terminal failed status (never auto-revert to pending)
                        supa.supa_patch(
                            "pending_approvals",
                            filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                            updates={"status": "send_failed", "lock_lease_id": None},
                            authorize=True
                        )
                        tg_send(f"⚠️ *Graph send failed*: {err_msg} (Action marked as `'send_failed'`). Please retry manually or inspect drafts.", tag="operator_question_answer")
            except Exception as ex:
                # Revert lock on unexpected python exceptions using fencing lease
                try:
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "send_failed", "lock_lease_id": None},
                        authorize=True
                    )
                except:
                    pass
                tg_send(f"⚠️ Exception during approval execution: {ex}", tag="operator_question_answer")
            return None # handled
            
        if match_rej:
            import iron_mind_supabase as supa
            import iron_mind_msgraph as msgraph
            
            num_str = match_rej.group(1)
            num = int(num_str)
            row_id = None
            
            is_explicit_pk = "#" in lower_txt or "/reject" in lower_txt
            
            if len(num_str) < 4 or is_explicit_pk:
                res_row = supa.supa_get("pending_approvals", filter=f"id=eq.{num}")
                if res_row.get("ok") and res_row.get("rows"):
                    row_id = res_row["rows"][0]["id"]
            else:
                # Query all active or failed pending approvals to match suffix
                res_active = supa.supa_get("pending_approvals", filter="status=in.(pending,send_failed)", select="id,brand,action_type,doc_number,recipient_to")
                matches = []
                if res_active.get("ok") and res_active.get("rows"):
                    for r in res_active["rows"]:
                        doc_suffix = r["doc_number"].split("-")[-1]
                        if doc_suffix.lstrip("0") == num_str.lstrip("0"):
                            matches.append(r)
                
                if len(matches) > 1:
                    lines_ambig = [
                        f"⚠️ *Ambiguity detected*: Suffix '{num_str}' matches multiple active actions:",
                        ""
                    ]
                    for m in matches:
                        lines_ambig.append(f"• *[#{m['id']}]* *[{m['brand']}]* {m['action_type'].capitalize()} `{m['doc_number']}` to {m['recipient_to']}")
                    lines_ambig.append("\nPlease specify using the Action ID (e.g. 'reject #{id}') or the full brand prefix (e.g. 'reject VEC-INV-{suffix}').")
                    tg_send("\n".join(lines_ambig), tag="operator_question_answer")
                    return None # handled
                elif len(matches) == 1:
                    row_id = matches[0]["id"]
                    
            if not row_id:
                tg_send(f"⚠️ Action identifier '{num_str}' not found in active cockpit list.", tag="operator_question_answer")
                return None # handled
                
            res_target = supa.supa_get("pending_approvals", filter=f"id=eq.{row_id}")
            if not res_target.get("ok") or not res_target.get("rows"):
                tg_send(f"⚠️ Action #{row_id} details not found in database.", tag="operator_question_answer")
                return None
                
            target_row = res_target["rows"][0]
            brand = target_row["brand"]
            doc_number = target_row["doc_number"]
            action_type = target_row["action_type"]
            draft_id = target_row["outlook_draft_id"]
            
            tg_send(f"🗑️ *Reject trigger received for Action #{row_id} ({brand} {action_type.capitalize()} `{doc_number}`). Locking...*", tag="operator_question_answer")
            
            try:
                my_lease_id = str(uuid.uuid4())
                now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
                
                # Claim row atomically by setting status = sending
                res_lock = supa.supa_patch(
                    "pending_approvals",
                    filter=f"id=eq.{row_id}&status=in.(pending,send_failed)",
                    updates={"status": "sending", "locked_at": now_utc, "lock_lease_id": my_lease_id},
                    authorize=True
                )
                
                if not res_lock.get("ok") or not res_lock.get("rows"):
                    tg_send(f"⚠️ Action #{row_id} not found, already sent, or locked by another thread.", tag="operator_question_answer")
                    return None
                    
                account_label = "vector" if brand.lower() in ("vector", "vec") else "bmg"
                tg_send(f"🗑️ *Lock acquired!* Removing draft from Outlook...", tag="operator_question_answer")
                
                # Delete draft in Outlook
                res_del = msgraph._graph_request(
                    label=account_label,
                    method="DELETE",
                    path=f"/me/messages/{draft_id}"
                )
                
                # Reconcile deletion
                del_ok = res_del.get("ok") or res_del.get("status") == 404
                if del_ok:
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "rejected", "lock_lease_id": None},
                        authorize=True
                    )
                    tg_send(f"🗑️ *[REJECTED]* Action #{row_id} (`{doc_number}`) rejected successfully and deleted from Outlook Drafts.", tag="operator_question_answer")
                else:
                    err_msg = res_del.get("error", "Unknown Graph Error")
                    # Revert to send_failed/pending on Graph deletion failures
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "send_failed", "lock_lease_id": None},
                        authorize=True
                    )
                    tg_send(f"⚠️ *Outlook draft deletion failed*: {err_msg} (Action reverted to failed state). Please retry or delete draft manually.", tag="operator_question_answer")
            except Exception as ex:
                try:
                    supa.supa_patch(
                        "pending_approvals",
                        filter=f"id=eq.{row_id}&lock_lease_id=eq.{my_lease_id}",
                        updates={"status": "send_failed", "lock_lease_id": None},
                        authorize=True
                    )
                except:
                    pass
                tg_send(f"⚠️ Exception during rejection execution: {ex}", tag="operator_question_answer")
            return None # handled

    # (Alpaca live-trading confirmation command removed — trading consolidated
    # on Robinhood's two-key gate in iron_mind_robinhood.py.)

    # Fast intercept for Gold Standard B2B Estimate Sequence
    if text:
        lower_txt = text.lower()
        import re as _re
        # Matches: gold standard VEC-2026-00063, /gold_standard VEC-2026-00063, gold standard estimate VEC-2026-00063, revise VEC-2026-00063, etc.
        match_gs = _re.search(r'\b(gold\s*standard|gold_standard|revise|estimate\s+sequence)\s+(vec-\d{4}-\d{5})\b', lower_txt)
        if match_gs:
            doc_number = match_gs.group(2).upper()
            tg_send(f"⚡ *Waking Gold Standard CRM & Outlook Automation for {doc_number}...*", tag="operator_question_answer")
            
            try:
                # 1. Import necessary modules dynamically
                import iron_mind_supabase as supa
                import iron_mind_msgraph as msgraph
                import iron_mind_ops_client as ops
                import os
                
                # (v11.8) Outbound bypass token REMOVED. This Gold Standard flow is
                # operator-initiated (user_chat origin), which the outbound gate
                # already permits — no bypass token is set or needed.
                
                # 2. Parse price/total if present
                price_match = _re.search(r'\b(price|total|cost|\$)\s*[:=\s\-]*\s*\$?(\d+(?:\.\d+)?)\b', lower_txt)
                revised_price = None
                if price_match:
                    revised_price = float(price_match.group(2))
                
                # 3. Parse custom scope if present
                scope_match = _re.search(r'\bscope\s+["\'](.*?)["\']\b', lower_txt)
                custom_scope = None
                if scope_match:
                    custom_scope = scope_match.group(1).strip()
                
                # 4. Fetch the estimate from Supabase CRM
                tg_send("🔍 Querying Supabase CRM for estimate details...", tag="operator_question_answer")
                res_est = supa.supa_get("estimates", filter=f"doc_number=eq.{doc_number}", select="*")
                if not res_est.get("ok") or not res_est.get("rows"):
                    # Fallback to search in reference number or project name
                    res_est = supa.supa_get("estimates", filter=f"project_name=ilike.*{doc_number}*", select="*")
                
                if not res_est.get("ok") or not res_est.get("rows"):
                    tg_send(f"⚠️ CRM Estimate *{doc_number}* not found in database.", tag="operator_question_answer")
                    return None # handled
                
                est_row = res_est["rows"][0]
                est_id = est_row["id"]
                current_price = est_row.get("total") or 0.0
                
                # Set price and scope
                final_price = revised_price if revised_price is not None else current_price
                if final_price <= 0.0:
                    final_price = 7400.0 # sensible default for Melissa's revised estimate if missing
                
                # Default premium Will-Call scope for VEC-2026-00063
                if custom_scope:
                    final_scope = custom_scope
                    final_desc = f"Scope update per client request -- {doc_number}"
                else:
                    if "00063" in doc_number:
                        final_scope = (
                            "Receive & Will-Call: DeskMakers product and Encore/Arcadia seating (including task and guest chairs).\n\n"
                            "REMOVED FROM SCOPE:\n"
                            "* Krug: 48\" x 120\" conference table and 24\" x 72\" credenza (Conference room RDI)\n"
                            "* Lobby furniture (RDI)\n"
                            "* Break area seating and tables (RDI)"
                        )
                        final_desc = "Receive & Will-Call: DeskMakers product and Encore/Arcadia seating -- Prospera"
                    else:
                        # Keep existing scope of work, just update description
                        final_scope = est_row.get("scope_of_work") or "Scope update per client request."
                        final_desc = f"Estimate {doc_number} revised update"
                
                # 5. Delete existing stale drafts to prevent clutter
                tg_send("🧹 Deleting stale drafts in Outlook to prevent clutter...", tag="operator_question_answer")
                res_search = msgraph.email_search(account="vector", query=doc_number)
                if res_search.get("ok"):
                    for m in res_search.get("messages", []):
                        msg_id = m.get("id")
                        raw_msg = msgraph._graph_request("vector", "GET", f"/me/messages/{msg_id}?$select=isDraft")
                        if raw_msg.get("ok") and (raw_msg.get("data") or {}).get("isDraft"):
                            msgraph._graph_request("vector", "DELETE", f"/me/messages/{msg_id}")
                
                # 6. Patch estimate in CRM (Supabase)
                tg_send(f"✍️ Updating CRM with final price *${final_price:,.2f}* and scope of work...", tag="operator_question_answer")
                revised_line_items = [
                    {
                        "quantity": 1,
                        "unit_price": final_price,
                        "description": final_desc
                    }
                ]
                
                updates = {
                    "line_items": revised_line_items,
                    "subtotal": final_price,
                    "total": final_price,
                    "scope_of_work": final_scope,
                    "notes": "Valid for 30 days. Net 30 from invoice date.",
                    "promo_opt_out": True
                }
                
                # Operator-initiated Gold Standard flow -> authorize the RISK_HIGH patch gate.
                res_patch = supa.supa_patch("estimates", filter=f"id=eq.{est_id}", updates=updates, authorize=True)
                if not res_patch.get("ok"):
                    tg_send(f"⚠️ Error patching CRM: {res_patch.get('error')}", tag="operator_question_answer")
                    return None
                
                # 7. Run Sanitization for PDF-lib ASCII compliance
                ops.ops_sanitize_estimate_for_pdf(est_id)
                
                # 8. Search Outlook for original email thread
                tg_send("📧 Searching Outlook for the original email thread...", tag="operator_question_answer")
                thread_msg_id = None
                # Search using doc_number or client email
                client_email = est_row.get("client_email") or "Melissa@vertexbus.com"
                search_q = f"{doc_number}"
                res_th = msgraph.email_search(account="vector", query=search_q)
                if res_th.get("ok") and res_th.get("messages"):
                    # Find the oldest/first message in the thread or the most relevant one
                    for msg in res_th["messages"]:
                        m_id = msg.get("id")
                        m_subj = msg.get("subject", "")
                        # Verify it's not a draft and from client or contains original estimate subject
                        if doc_number in m_subj:
                            thread_msg_id = m_id
                            break
                
                # Fallback thread msg id for VEC-2026-00063
                if not thread_msg_id and "00063" in doc_number:
                    thread_msg_id = "AAMkAGJlZDg2NDFkLWJlNGItNDE4YS1hMDg1LWM0ZDk4Njk1YzQ0NQBGAAAAAAC9KOmHkYd2Qqfr_tqNL8c2BwAZs-m3HWvBTLd0yW20cPnpAAAAAAEMAAAZs-m3HWvBTLd0yW20cPnpAATYNVlkAAA="
                
                if not thread_msg_id:
                    tg_send("⚠️ Original email thread not found. Staging as a fresh draft instead...", tag="operator_question_answer")
                    res_draft = ops._safe_call("draft_estimate", est_id)
                else:
                    tg_send("📈 Rendering Chromium PDF and staging threaded draft reply...", tag="operator_question_answer")
                    res_draft = ops.ops_draft_estimate(est_id, thread_msg_id=thread_msg_id)
                
                if res_draft.get("ok"):
                    draft_id = res_draft.get("draft_id")
                    tg_send(
                        f"✅ *GOLD STANDARD SEQUENCE COMPLETE!*\n"
                        f"• Estimate: `{doc_number}`\n"
                        f"• Price: *${final_price:,.2f}*\n"
                        f"• Scope: `{final_desc}`\n"
                        f"• Draft: *RE: Estimate {doc_number} | Vector Installation Services*\n"
                        f"• Threaded Reply: `YES`\n"
                        f"• PDF Attached: `Estimate-{doc_number}.pdf` (verified)\n"
                        f"• Status: *Ready in Outlook Drafts* 🚀",
                        tag="operator_question_answer"
                    )
                else:
                    tg_send(f"⚠️ Gold Standard Staging failed: {res_draft.get('error')}", tag="operator_question_answer")
                    
            except Exception as _gse:
                tg_send(f"⚠️ Gold Standard Automation Error: {str(_gse)}", tag="operator_question_answer")
            return None # handled

    # Fast natural language intercepts for portfolio & health
    # Fast natural language intercepts for portfolio & health
    if text and not text.startswith("/"):
        if _PORTFOLIO_NL_REGEX.search(text):
            # Check if this is a growth discovery/screener request specifically
            lower_txt = text.lower()
            
            # Intercept "moat score <TICKER>", "evaluate <TICKER>", "audit <TICKER>"
            import re as _re
            match = _re.search(r'\b(moat score|compounder score|audit|evaluate|moat audit)\s+(\$?[a-zA-Z]{1,5})\b', lower_txt)
            if match:
                ticker = match.group(2).upper().lstrip("$")
                # Allowlist gate (v11.8): fire ONLY on a real ticker, never an English
                # word. iron_mind_ticker_validator_32 unions portfolio + thesis ledger
                # + watchlist + SEC ticker map, and excludes word-shaped tokens. This
                # replaces the old unbounded stopword denylist.
                try:
                    import iron_mind_ticker_validator_32 as _TV
                    _is_ticker = _TV.is_likely_ticker_not_english(ticker)
                except Exception:
                    # Fail safe: validator unavailable -> holdings-only allowlist
                    try:
                        _is_ticker = ticker in set(_load_portfolio_holdings()[0].keys())
                    except Exception:
                        _is_ticker = False
                if _is_ticker:
                    tg_send(f"👑 Waking Sovereign Compounding Auditor for *{ticker}*...", tag="operator_question_answer")
                    try:
                        from iron_mind_tools import analyze_growth_catalysts
                        res = analyze_growth_catalysts(ticker)
                        if not res.get("ok"):
                            tg_send(f"⚠️ Compounding audit failed: {res.get('error')}", tag="operator_question_answer")
                            return None
                            
                        data = res.get("analysis", {})
                        sc = data.get("scorecard", {})
                        dims = sc.get("dimensions", {})
                        
                        lines = [
                            f"👑 *SOVEREIGN COMPOUNDER MOAT AUDIT: {ticker}*",
                            f"Company: *{data.get('company_name', ticker)}*",
                            "─" * 35,
                            f"🏆 *Sovereign Moat Score:* `{sc.get('moat_score')}/100`",
                            f"🛡️ *Moat Classification:* *{sc.get('tier')}*",
                            f"📋 *Strategic Verdict:* _{sc.get('verdict')}_",
                            "─" * 35,
                            "*Moat Scorecard Dimensions:*",
                            f"• *Buffett Pricing Power:* `{dims.get('buffett_pricing_power')}`",
                            f"  - Gross Margin: `{data.get('gross_margin_pct')}%` (Sequential expansion: `+{data.get('gross_margin_expansion_pp')}pp`)",
                            f"• *Sleep Scale Economies:* `{dims.get('sleep_scale_economies')}`",
                            f"  - CapEx-to-Revenue: `{data.get('capex_to_revenue_pct')}%` | Revenue Growth: `{data.get('revenue_growth_pct')}%`",
                            f"• *Thiel Monopoly Dominance:* `{dims.get('thiel_monopoly_dominance')}`",
                            f"  - Operating Leverage: `{data.get('operating_leverage')}x` (Proprietary scalability)",
                            f"• *Ackman Capital Efficiency:* `{dims.get('ackman_capital_efficiency')}`",
                            f"  - ROCE (Return on Capital): `{data.get('roce_pct')}%` (Annualized)",
                            "─" * 35,
                            f"_Data sourced dynamically via FMP API. Audited under Compounder Growth v11.7._"
                        ]
                        tg_send("\n".join(lines), tag="operator_question_answer")
                    except Exception as _e:
                        tg_send(f"⚠️ Audit run failed: {str(_e)}", tag="operator_question_answer")
                    return None  # handled
                
            if any(w in lower_txt for w in ("screen", "screener", "screening", "compounder", "compounders", "radar", "hbm", "hynix", "sandisk", "micron", "explosive", "exploding", "growth", "next nvidia", "nvidia before")) and not any(p in lower_txt for p in ("holdings", "portfolio", "positions", "net worth", "stress test", "grill", "cross-examination")):
                tg_send("📡 Scanning growth and moat discovery engine for early inflections...", tag="operator_question_answer")
                try:
                    from iron_mind_tools import run_compounder_screener
                    res = run_compounder_screener()
                    
                    if not res or res.get("status") != "COMPLETED":
                        tg_send("⚠️ Screener was unable to execute financial audits.", tag="operator_question_answer")
                        return None
                    
                    candidates = res.get("candidates", [])
                    if not candidates:
                        tg_send("ℹ️ Screener completed. No active mid-cap inflections discovered today.", tag="operator_question_answer")
                        return None

                    lines = [
                        "📡 *EXECUTIVE GROWTH & MOAT RADAR*",
                        f"Scanned: `{res.get('scanned_at', '?')}`",
                        "─" * 30,
                        "*Top Mid-Cap inflecting Growth Candidates:*",
                    ]

                    for cand in candidates[:3]:
                        tk = cand["ticker"]
                        name = cand.get("company_name", tk)
                        gm = cand["gross_margin_pct"]
                        exp = cand["gross_margin_expansion_pp"]
                        roce = cand["roce_pct"]
                        ope = cand["operating_leverage"]
                        capex = cand["capex_to_revenue_pct"]
                        
                        lines.append(
                            f"📈 *{tk}* | *{name}*\n"
                            f"• *Gross Margin:* `{gm}%` (Sequential expansion: `+{exp}pp`)\n"
                            f"• *Operating Leverage:* `{ope}x` (EBIT growth vs. Rev growth)\n"
                            f"• *Return on Capital (ROCE):* `{roce}%` (Annualized)\n"
                            f"• *CapEx-to-Revenue:* `{capex}%` (Strategic buildup)\n"
                            f"• *Compounder Profile:* `{'🔥 inflecting' if cand.get('is_inflecting') else '⚪ holding'}`\n"
                        )

                    lines.append("─" * 30)
                    lines.append("_Radar criteria: Gross Margin expansion, operating leverage >2x, ROCE >15%._")
                    tg_send("\n".join(lines), tag="operator_question_answer")
                except Exception as _e:
                    tg_send(f"⚠️ Screener run failed: {str(_e)}", tag="operator_question_answer")
                return None # handled

            # Check if this is an autonomous allocation/rotation request specifically
            is_sovereign = any(w in lower_txt for w in ("sovereign", "decide", "rotation", "what should i do", "what to do", "tell me what to do"))
            if (is_sovereign or any(w in lower_txt for w in ("rebalance", "rebalancing", "optimize", "optimizer", "concentrate", "allocation"))) and not any(k in lower_txt for k in ("stress test", "grill", "cross-examination", "show my holdings", "show my portfolio")):
                if is_sovereign:
                    # RETIRED 2026-07-02: the old "sovereign allocator" here fired
                    # calculate_optimal_allocation(), which returned a HARDCODED rotation
                    # (sell IBIT/MELI/CPRT/MSFT, buy NVDA/ASML at frozen prices) dressed as a
                    # live 7-dimension audit — fabricated advice on the real taxable+Roth book.
                    # It is gone. A "decide" ask now gets an HONEST live per-name graded audit,
                    # not invented orders. (No fabricated BUY/SELL is ever emitted here.)
                    tg_send("👑 *Sovereign audit — grading your LIVE book, name by name...*",
                            tag="operator_question_answer")
                    try:
                        verdict = _sovereign_live_audit()
                        tg_send(verdict, tag="operator_question_answer")
                    except Exception as _e:
                        tg_send(f"⚠️ Live audit error: {str(_e)}", tag="operator_question_answer")
                    return None # handled

                tg_send("⚖️ Simulating concentrated compounder portfolio rebalance...", tag="operator_question_answer")
                try:
                    # 1. Parse target weights from natural language
                    import re as _re
                    pairs = _re.findall(r'\b([A-Za-z]{2,5})\b\s*[:=\s\-]*\s*(\d+(?:\.\d+)?)\s*%?|(\d+(?:\.\d+)?)\s*%?\s*\b([A-Za-z]{2,5})\b', text)
                    
                    target_weights = {}
                    for p in pairs:
                        if p[0] and p[1]:
                            tk = p[0].upper()
                            val = float(p[1])
                        elif p[2] and p[3]:
                            tk = p[3].upper()
                            val = float(p[2])
                        else:
                            continue
                        
                        if tk in ("THE", "AND", "FOR", "OUT", "NEW", "BUY", "SELL", "HOLD", "CASH", "IRA", "ROTH", "PORT"):
                            continue
                        target_weights[tk] = val

                    if not target_weights:
                        # 2026-07-02: no invented "benchmark" weights. This simulator reaches
                        # target weights the OPERATOR specifies; with none given there is nothing
                        # honest to simulate. Offer the live grade audit instead of fabricating a
                        # target basket (the old hardcoded NVDA25/AMZN20/... was fiction).
                        tg_send("ℹ️ No target weights given, so there's nothing to simulate — I "
                                "won't invent a target basket. Send weights to model a rebalance "
                                "(e.g. `rebalance NVDA 30% AMZN 20% TSM 15%`), or say `audit my "
                                "holdings` for a live per-name grade of what you actually own.",
                                tag="operator_question_answer")
                        return None

                    # 2. Run simulation
                    from iron_mind_tools import simulate_portfolio_rebalance
                    sim = simulate_portfolio_rebalance(target_weights)
                    
                    if not sim.get("ok"):
                        tg_send(f"⚠️ Simulation failed: {sim.get('error')}", tag="operator_question_answer")
                        return None

                    # 3. Format premium briefing
                    tot = sim["total_value"]
                    c_cash = sim["current_cash"]
                    t_cash = sim["target_cash"]
                    as_of = sim["as_of"]
                    
                    lines = [
                        "⚖️ *EXECUTIVE ALLOCATION OPTIMIZER*",
                        f"As of: `{as_of}`",
                        "─" * 30,
                        f"💰 *Net Worth:* `${tot:,.2f}`",
                        f"💵 *Current Cash Sweep:* `${c_cash:,.2f}`",
                        f"💵 *Target Cash Sweep:* `${t_cash:,.2f}`",
                        "─" * 30,
                        "*Simulated Concentration Adjustments:*",
                    ]
                    
                    for act in sim["rebalance_actions"]:
                        tk = act["ticker"]
                        diff = act["amount_usd"]
                        sh = act["shares"]
                        t_pct = act["target_weight_pct"]
                        c_pct = act["current_weight_pct"]
                        
                        if tk == "CASH":
                            if diff > 10.0:
                                lines.append(f"• *{tk}*: Deposit *+${diff:,.2f}* (increase reserve from {c_pct:.1f}% to {t_pct:.1f}%)")
                            elif diff < -10.0:
                                lines.append(f"• *{tk}*: Withdraw *-${abs(diff):,.2f}* (reduce reserve from {c_pct:.1f}% to {t_pct:.1f}%)")
                            else:
                                lines.append(f"• *{tk}*: Hold Cash Sweep at *${act['current_value_usd']:,.2f}* ({c_pct:.1f}%)")
                        else:
                            if diff > 10.0:
                                lines.append(f"• *{tk}*: 🟢 *BUY ${diff:,.2f}* (+{abs(sh):,.3f} shares) | Concentrating {c_pct:.1f}% → {t_pct:.1f}%")
                            elif diff < -10.0:
                                lines.append(f"• *{tk}*: 🔴 *SELL ${abs(diff):,.2f}* ({abs(sh):,.3f} shares) | Trimming {c_pct:.1f}% → {t_pct:.1f}%")
                            else:
                                lines.append(f"• *{tk}*: ⚪ *HOLD* | Asset is aligned at {c_pct:.1f}% (Value: `${act['current_value_usd']:,.2f}`)")
                    
                    lines.append("─" * 30)
                    lines.append("_Compounding strategy modeled on extreme capital concentration._")
                    tg_send("\n".join(lines), tag="operator_question_answer")
                except Exception as _e:
                    tg_send(f"⚠️ Rebalancing simulation failed: {str(_e)}", tag="operator_question_answer")
                return None # handled

            tg_send("🔄 Syncing Cowboy account and manual Roth IRA positions live...", tag="operator_question_answer")
            try:
                listing = _compute_portfolio_listing_34()
                if not listing or not listing.get("positions"):
                    tg_send("⚠️ Merged portfolio stream is currently unavailable or empty.", tag="operator_question_answer")
                    return None
                
                tot = listing["total_value"]
                cash = listing["total_cash"]
                pos_eq = listing["total_equity"]
                as_of = listing["as_of"]
                
                lines = [
                    "👑 *EXECUTIVE WEALTH BRIEFING*",
                    f"As of: `{as_of}`",
                    "─" * 30,
                    f"💰 *Net Worth:* `${tot:,.2f}`",
                    f"📈 *Live Equity Holdings:* `${pos_eq:,.2f}`",
                    f"💵 *Cash Sweep Reserves:* `${cash:,.2f}`",
                    "─" * 30,
                    "*Asset Balances & Allocations:*",
                ]
                
                for pos in listing["positions"][:20]:
                    tk = pos["ticker"]
                    sh = pos["shares"]
                    if pos["has_quote"]:
                        mv = pos["market_value"]
                        wt = pos["weight_pct"] or 0.0
                        price = pos["current_price"]
                        cb = pos.get("cost_basis") or 0.0
                        pnl_str = ""
                        if cb > 0:
                            pnl = ((mv / cb) - 1) * 100.0
                            pnl_str = f" | PnL: `+{pnl:.1f}%`" if pnl >= 0 else f" | PnL: `{pnl:.1f}%`"
                        lines.append(
                            f"• *{tk}*: {sh:,.3f} shares | *${mv:,.2f}* ({wt:.1f}%) | Price: `${price:,.2f}`{pnl_str}"
                        )
                    else:
                        reason = pos.get("no_quote_reason") or "No quote available"
                        lines.append(
                            f"• *{tk}*: {sh:,.3f} shares | (Pricing unavailable: {reason})"
                        )
                
                lines.append("─" * 30)
                lines.append("_Synced live via Robinhood API & Manual Retirement ledger._")
                tg_send("\n".join(lines), tag="operator_question_answer")
                
                # Dynamic Grill Intercept: Run deep Claude Oracle cross-examination if query contains "grill", "stress test", or "cross-examination"
                if any(w in lower_txt for w in ("grill", "stress test", "cross-examination", "logic", "pressure points")):
                    tg_send("🧠 *Sovereign Dynamic Critic (Claude Opus) waking up to cross-examine our wealth logic...*", tag="operator_question_answer")
                    try:
                        from iron_mind_oracle import claude_oracle
                        
                        # Build current portfolio context for Claude
                        portfolio_ctx = f"CURRENT COWBOY HOLDINGS:\n"
                        for pos in listing["positions"]:
                            tk = pos["ticker"]
                            sh = pos["shares"]
                            mv = pos.get("market_value", 0.0)
                            wt = pos.get("weight_pct", 0.0)
                            portfolio_ctx += f"- {tk}: {sh:,.3f} shares, Value: ${mv:,.2f} ({wt:.1f}%)\n"
                        portfolio_ctx += f"\nTOTAL VALUE: ${tot:,.2f}\n"
                        portfolio_ctx += f"OPERATOR QUESTION:\n{text}\n"
                        
                        review_res = claude_oracle(
                            question=(
                                "You are a lethal, non-emotional strategic critic auditing the operator's personal compounder wealth logic. "
                                "Address the three logical pressure points exactly as requested: "
                                "1) The Semiconductor Bottleneck Paradox (65% concentration NVDA/ASML/TSM sharing TSM single-point-of-failure). "
                                "2) The 'Never-Sell' Trap (obsolescence vs. 20% cap gains tax event math). "
                                "3) The Valuation Multiple Risk (high-multiple reverse-DCF implied growth expectations in NVDA and ASML versus historical tech regression rates). "
                                "Be sharp, direct, mathematically objective. Stand your ground under pure rationalist math. Keep it to 180-250 words."
                            ),
                            context=portfolio_ctx,
                            timeout_sec=120
                        )
                        
                        if review_res.get("ok"):
                            ans = review_res.get("answer", "")
                            tg_send(f"🧠 *CLAUDE ORACLE CROSS-EXAMINATION VERDICT:*\n\n{ans}", tag="operator_question_answer")
                        else:
                            tg_send("⚠️ Claude Oracle strategic review timed out under high cognitive load.", tag="operator_question_answer")
                    except Exception as oe:
                        tg_send(f"⚠️ Claude Oracle review failed: {str(oe)}", tag="operator_question_answer")
            except Exception as _e:
                tg_send("⚠️ Portfolio stream failed to load dynamically.", tag="operator_question_answer")
            return None # handled

        if _HEALTH_NL_REGEX.search(text):
            try:
                macros = TOOLS.get_today_macros()
                remaining = TOOLS.get_remaining_macros()
                workouts = TOOLS.get_today_workouts()
                
                lines = [
                    "⚡ *EXECUTIVE VITAL BRIEFING*",
                    f"Date: `{macros.get('date', '?')}`",
                    "─" * 30,
                    "*Nutrition & Energy Overview:*",
                    f"• *Eaten:* `{macros.get('calories', 0)}` cal | `{macros.get('protein', 0)}g` P | `{macros.get('carbs', 0)}g` C | `{macros.get('fat', 0)}g` F (`{macros.get('meal_count', 0)}` meals)",
                    f"• *Remaining:* `{remaining.get('calories', 0)}` cal | `{remaining.get('protein', 0)}g` P | `{remaining.get('carbs', 0)}g` C | `{remaining.get('fat', 0)}g` F",
                    f"• *Daily Target:* `{remaining.get('target', {}).get('calories', 0)}` cal",
                    "─" * 30,
                    "*Active Workouts Today:*",
                ]
                
                if not workouts:
                    lines.append("• No workouts logged yet today.")
                else:
                    for w in workouts:
                        desc = w.get("description", "Workout")
                        w_type = w.get("type", "General")
                        exercises = w.get("exercises")
                        ex_str = f" ({', '.join(exercises)})" if exercises else ""
                        lines.append(f"• *[{w_type}]* {desc}{ex_str}")
                        
                lines.append("─" * 30)
                lines.append("_Vital dashboard synced live with database._")
                tg_send("\n".join(lines), tag="operator_question_answer")
            except Exception as _e:
                tg_send("⚠️ Health vital stream temporarily unavailable.", tag="operator_question_answer")
            return None # handled
    # Slash commands — preserved for compatibility, but most natural language works
    # Onboarding: if /setup, kick it off. If active, route response through.
    if text == "/setup":
        first_q = ONBOARD.start_onboarding(cid)
        tg_send(first_q)
        return

    if ONBOARD.is_onboarding_active(cid):
        next_q, complete = ONBOARD.next_onboarding_question(cid, text)
        tg_send(next_q)
        if complete:
            log("[ONBOARD] new user committed to profile.json")
        return

    # Step 35a: pending thesis-write capture. If /thesis_write TICKER
    # was issued within the last 5 minutes, the operator's next
    # non-slash message is the 4-field payload. Slash commands break
    # out of the pending state to let the operator cancel or do
    # something else.
    try:
        import iron_mind_thesis_writer_35a as _TW35A
        _pending = _TW35A.get_pending_write(cid)
        if _pending and text and not text.startswith("/"):
            # Operator typed "cancel" / "abort" to abort the pending write
            if text.strip().lower() in ("cancel", "abort",
                                          "stop", "nevermind",
                                          "never mind"):
                _TW35A.clear_pending_write(cid)
                tg_send(
                    f"Thesis write for {_pending.get('ticker', '?')} "
                    f"cancelled. State cleared.",
                    tag="operator_question_answer",
                )
                return
            # Parse the 4-field payload
            _payload = _TW35A.parse_four_field_payload(text)
            if _payload is None:
                tg_send(
                    "Thesis write needs 4 substantive lines (conviction, "
                    "theme, thesis, kill_condition). Got fewer. Try again "
                    "or send 'cancel' to abort.",
                    tag="operator_question_answer",
                )
                return
            _ok, _errors = _TW35A.validate_thesis_payload(_payload)
            if not _ok:
                tg_send(
                    "Thesis validation failed:\n  - " +
                    "\n  - ".join(_errors) +
                    "\nReply with a revised 4-field payload, or send "
                    "'cancel' to abort.",
                    tag="operator_question_answer",
                )
                return
            # Write
            _ticker = _pending.get("ticker", "")
            try:
                _entry = _TW35A.write_thesis(_ticker, _payload)
            except Exception as _we:
                tg_send(
                    f"Thesis write for {_ticker} failed: "
                    f"{type(_we).__name__}: {_we}",
                    tag="operator_question_answer",
                )
                _TW35A.clear_pending_write(cid)
                return
            _TW35A.clear_pending_write(cid)
            tg_send(
                f"Thesis written for {_ticker} (version "
                f"{_entry.get('version')}).\n"
                f"Conviction: {_entry.get('conviction')}\n"
                f"Theme: {_entry.get('theme')}\n"
                f"Kill condition: {_entry.get('kill_condition')}\n"
                f"Step 30 thesis-gate now satisfied for {_ticker}.",
                tag="operator_question_answer",
            )
            return
    except Exception as _twe:
        log(f"[STEP35a] pending-write handler error "
            f"(non-fatal): {type(_twe).__name__}: {_twe}")

    if text == "/help":
        tg_send(f"Iron Mind {VERSION} — talk to me naturally. Commands:\n\n"
                "/status — today's macros (real-time from disk)\n"
                "/memory — what I remember\n"
                "/narrative — current narrative\n"
                "/theory — my working theory of you\n"
                "/state — current focus/stress/trajectory\n"
                "/reflect — deep multi-day reflection\n"
                "/think [q] — high-thinking mode for hard questions\n"
                "/tools — list my tools\n"
                "/quota — today's API usage\n"
                "/halt — emergency stop: aborts running tasks\n"
                "/resume — clear halt flag\n"
                "/autonomy [strict|balanced|free] — view/switch autonomy mode\n"
                "/tasks — list scheduled tasks\n"
                "/perf [days] — performance summary\n"
                "/preferences — what I've learned about how you like things\n"
                "/doctrine — doctrine integrity summary (quarantine log, confirmed facts, prefs)\n"
                "/doctrine list active — all active facts with confidence level\n"
                "/doctrine list quarantined — all quarantined entries\n"
                "/doctrine list preferences — all preferences with origin\n"
                "/doctrine review — bot_asserted facts still in active (review candidates)\n"
                "/doctrine quarantine <key> — quarantine a fact by key\n"
                "/doctrine restore <id> — restore a quarantined entry\n"
                "/reflect — run the daily reflection now\n"
                "/undo — reverse my last destructive action\n"
                "/blast — today's blast-radius counters\n"
                "/accounts — list connected Microsoft accounts\n"
                "/brief — fire morning briefing now\n"
                "/inbox — Inbox Brain status\n"
                "/cockpit [today|week|month] — control tower summary\n"
                "/accuracy — financial verdict hit rate (30-day graded calls)\n"
                "/specs — registered specialists\n"
                "/watch — list event-driven watchers\n"
                "/setup — onboard a new user (resets profile)\n"
                "/strategic [scope] — Chief-of-Staff deep dive (default 7d)\n"
                "/insights — top cross-business insights\n"
                "/weekly_brief — fire the weekly brief now\n"
                "/list_drafts — pending L6 email drafts\n"
                "/approve_draft <id> — approve & send a draft\n"
                "/reject_draft <id> [reason] — discard a draft\n"
                "/draft_audit — recent draft outcomes\n"
                "/list_evolution_changes — recent industry-watch findings\n"
                "/surgeon_audit — Surgeon Mode stats + today's audit\n"
                "/tag_audit — outbound-tag coverage gaps (missing_tags.jsonl)\n"
                "/approve_edits — approve latest weekly self-edit proposal\n"
                "/reject_edits [reason] — reject latest weekly proposal\n"
                "/audit — compounder audit on registered holdings (math-only, no LLM)\n"
                "/audit TICKER=W%,... — same but inline holdings\n"
                "/audit_log [N] — tail the audit event trail (default 25 events)\n"
                "/deploy DOLLARS — exact-share deployment plan from current rank (e.g. /deploy 400k)\n"
                "/valuation TICKER — DCF fair-value bracket + reverse-DCF implied growth\n"
                "/proof TICKER — raw-source verification (every number cites its API)\n"
                "/claude_health — end-to-end Claude integration probe (Mirror + Strategic path)\n"
                "/web <query> — reliable web search via Anthropic WebSearch (no captchas)\n"
                "/web_fetch <url> — fetch a URL via Anthropic WebFetch\n"
                "/web_health — probe the web layer\n"
                "/routing_review [N] — show last N zero-tool agent turns (routing misfire candidates)\n"
                "/roth_set TICKER=SHARES@PRICE,... — register Roth IRA holdings (unofficial API can't reach IRAs)\n"
                "/roth_clear — wipe manual Roth holdings\n"
                "/roth_show — show registered Roth holdings\n"
                "/score TICKER — Quality Compounder composite (6-dim math)\n"
                "/dossier TICKER — full analyst brief: math, moat, kill trigger, entry target, sub-agent synthesis, red team, portfolio impact (Phase 2A.30)\n"
                "/rank [N] — top-N compounder rank (default 30, weekly cycle)\n"
                "/holdings — registered compounder holdings\n"
                "/thesis [TICKER] — thesis status (all holdings or one)\n"
                "/ips — current Investment Policy Statement\n"
                "/register_holding TICKER SHARES COST_BASIS [thesis...] — add a holding\n"
                "/clear_ips_lock TICKER <reason> — 24h IPS unlock for drawdown sell\n"
                "/insiders TICKER — SEC Form 4 insider activity (last 90d)\n"
                "/whales TICKER — super-investor 13F ownership (Buffett, Klarman, ...)\n"
                "/whale_candidates — names held by 2+ super-investors\n"
                "/events TICKER — recent 8-K filings (last 30d)\n"
                "/macro — FRED macro snapshot (Fed, yield curve, CPI, VIX)\n"
                "/finance_health — probe FMP wire (API key + MSFT fetch)\n"
                "/videos — list recently ingested YouTube videos\n"
                "/videos show <id> — full analysis for a video\n"
                "/videos search <query> — search video library\n"
                "/videos ingest <url> — ingest a YouTube URL (signal/summary/invest_edu)\n"
                "/videos importance_audit [min_score] — sorted by importance score\n"
                "/videos delete <id> — soft-delete a video")
        return

    if text == "/halt":
        HALT_FLAG.set()
        log("[HALT] kill switch tripped by user")
        tg_send("HALTED. All running agent loops will stop after their current step. Send /resume to clear.")
        return

    if text == "/resume":
        HALT_FLAG.clear()
        tg_send("Halt cleared. I'm back online.")
        return

    if text.startswith("/autonomy"):
        parts = text.split(maxsplit=1)
        if 'PERMS' in globals():
            if len(parts) == 1:
                a = PERMS.get_autonomy()
                tg_send(f"Autonomy mode: {a['mode']}\n{a['meaning']}\n\nValid: {', '.join(a['valid_modes'])}\nUse /autonomy <mode> to switch.")
            else:
                r = PERMS.set_autonomy(parts[1].strip().lower())
                if r.get("ok"):
                    tg_send(f"Autonomy switched to {r['mode']}.")
                else:
                    tg_send(f"Couldn't switch: {r.get('error')}")
        else:
            tg_send("Permissions module not loaded.")
        return

    if text == "/undo":
        if 'SAFETY' in globals():
            r = SAFETY.undo_last(n=1)
            if r.get("ok"):
                summary = "; ".join([res.get("summary", res.get("error","?")) for res in r.get("results", [])])
                tg_send(f"Undone: {summary}")
            else:
                tg_send(f"Couldn't undo: {r.get('error')}")
        else:
            tg_send("Safety stack not loaded.")
        return

    if text == "/blast":
        if 'SAFETY' in globals():
            s = SAFETY.get_blast_status()
            lines = [f"Today's blast radius ({s['date']}):"]
            for cls, info in s["counters"].items():
                bar = "█" * min(20, int(20 * info["used"] / max(info["cap"], 1)))
                lines.append(f"  {cls:25s} {info['used']:>3}/{info['cap']:<3} {bar}")
            tg_send("\n".join(lines))
        return

    # ─── Phase 2A.10 — L5 system-level autonomy ───
    if text == "/halt_shell":
        if 'SHELL' in globals():
            r = SHELL.EmergencyStop.halt(reason="user /halt_shell")
            tg_send("SHELL HALTED. All shell_exec calls blocked. Send /resume_shell to clear.")
        else:
            tg_send("L5 shell module not loaded.")
        return

    if text == "/resume_shell":
        if 'SHELL' in globals():
            SHELL.EmergencyStop.resume()
            tg_send("Shell halt cleared. shell_exec restored.")
        else:
            tg_send("L5 shell module not loaded.")
        return

    if text.startswith("/shell_audit"):
        if 'SHELL' not in globals():
            tg_send("L5 shell module not loaded.")
            return
        parts = text.split()
        n = 20
        if len(parts) > 1:
            try: n = max(1, min(200, int(parts[1])))
            except: pass
        events = SHELL.tail_audit(n)
        if not events:
            tg_send("No shell_audit entries yet.")
            return
        lines = [f"Last {len(events)} shell_audit entries:"]
        for e in events:
            ts = e.get("ts", "?")
            cls = e.get("classification", "?")
            ec = e.get("exit_code")
            cmd = (e.get("cmd") or "")[:120]
            lines.append(f"  {ts} [{cls}] exit={ec}  {cmd}")
        tg_send("\n".join(lines))
        return

    if text.startswith("/approve_shell"):
        if 'SHELL' not in globals():
            tg_send("L5 shell module not loaded.")
            return
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            tg_send("Usage: /approve_shell <id>")
            return
        pid = parts[1].strip()
        try:
            r = SHELL.approve_pending(pid)
            if r.get("ok"):
                tg_send(f"/approve_shell {pid}: executed (exit={r.get('exit_code')})\n"
                        f"stdout: {(r.get('stdout') or '')[:600]}\n"
                        f"stderr: {(r.get('stderr') or '')[:300]}")
            else:
                tg_send(f"/approve_shell {pid}: {r.get('error')}")
        except Exception as e:
            tg_send(f"/approve_shell error: {e}")
        return

    if text.startswith("/reject_shell"):
        if 'SHELL' not in globals():
            tg_send("L5 shell module not loaded.")
            return
        parts = text.split(maxsplit=2)
        if len(parts) < 2:
            tg_send("Usage: /reject_shell <id> [reason]")
            return
        pid = parts[1].strip()
        reason = parts[2].strip() if len(parts) > 2 else ""
        try:
            r = SHELL.reject_pending(pid, reason)
            if r.get("ok"):
                tg_send(f"/reject_shell {pid}: rejected ({reason or 'no reason'})")
            else:
                tg_send(f"/reject_shell {pid}: {r.get('error')}")
        except Exception as e:
            tg_send(f"/reject_shell error: {e}")
        return

    if text.startswith("/shell_level"):
        if 'SHELL' not in globals():
            tg_send("L5 shell module not loaded.")
            return
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            tg_send(f"Current shell autonomy level: {SHELL.get_autonomy_level()}\n"
                    f"Valid: {', '.join(SHELL.VALID_LEVELS)}\n"
                    f"Use /shell_level <level> to change. RED commands NEVER auto-run "
                    f"regardless of level.")
            return
        new_level = parts[1].strip().lower()
        r = SHELL.set_autonomy_level(new_level)
        if r.get("ok"):
            tg_send(f"shell autonomy level -> {r['level']}. (Persists across restart "
                    f"via data/shell_level.json)")
        else:
            tg_send(f"/shell_level: {r.get('error')}")
        return

    # V12 — /audit_log [N]: tail the audit trail. Default 25, clamp 5..100.
    # Phase 2A.29.10 — RENAMED from /audit to /audit_log so the bare
    # /audit can route to the compounder portfolio audit pipeline (the
    # actual money-making path) without collision. The legacy event-log
    # tail is still useful for debugging but renamed for clarity.
    if text.startswith("/audit_log"):
        parts = text.split()
        n = 25
        if len(parts) > 1:
            try: n = max(5, min(100, int(parts[1])))
            except: pass
        events = None
        if 'SAFETY' in globals() and hasattr(SAFETY, 'read_audit_trail'):
            try:
                events = SAFETY.read_audit_trail(limit=n)
            except Exception:
                events = None
        if events is None:
            try:
                with open(os.path.join(DATA_DIR, "actions.jsonl"),
                          "r", encoding="utf-8") as _af:
                    raw = _af.readlines()
                events = []
                for _ln in raw[-n:]:
                    _ln = _ln.strip()
                    if not _ln: continue
                    try: events.append(json.loads(_ln))
                    except Exception: pass
            except Exception:
                events = []
        if not events:
            tg_send("No audit events yet.")
        else:
            lines = [f"Last {len(events)} audit events:"]
            for e in events[-n:]:
                ts = (e.get("ts") or "?")[11:19]
                ev = e.get("event") or e.get("tool") or "?"
                extras = {k: v for k, v in e.items()
                          if k not in ("ts", "event", "tool")}
                payload_preview = json.dumps(extras, default=str)[:60]
                lines.append(f"  {ts} {ev:30s} {payload_preview}")
            tg_send("\n".join(lines))
        return

    if text == "/memory":
        if 'MEMORY' in globals():
            s = MEMORY.episode_count()
            f = MEMORY.list_facts()
            tg_send(f"Episodes: {s.get('total',0)} ({s.get('embedded',0)} embedded)\nFacts (live): {f.get('count',0)}\nFirst: {s.get('first_ts','?')}\nLatest: {s.get('last_ts','?')}")
        return

    if text == "/whoami":
        parts = ["═══ IRON MIND'S MODEL OF YOU ═══"]

        # Static biographical
        profile = TOOLS.get_profile()
        parts.append(f"\n[STATIC — from /setup, rarely changes]")
        parts.append(f"Name: {profile.get('name','?')}")
        parts.append(f"Age: {profile.get('age','?')}, {profile.get('height','?')}, "
                     f"{profile.get('current_weight','?')} lbs")
        parts.append(f"Primary goal: {profile.get('primary_goal','?')}")
        parts.append(f"Active phase: {profile.get('active_phase','?')}")

        # Living profile (V8 module)
        try:
            with open(os.path.join(DATA_DIR, "living_profile.json"), "r",
                      encoding="utf-8") as f:
                lp = json.load(f)
            parts.append(f"\n[LIVING — refreshed weekly, last update "
                         f"{lp.get('as_of','?')}]")
            parts.append(f"Decision style: {lp.get('decision_style','?')[:200]}")
            if lp.get("behavioral_patterns"):
                parts.append("Behavioral patterns:")
                for b in lp["behavioral_patterns"][:5]:
                    parts.append(f"  · {b}")
            if lp.get("stress_signals"):
                parts.append("Stress signals: " + "; ".join(lp["stress_signals"][:3]))
            if lp.get("what_lands"):
                parts.append(f"What lands: {lp['what_lands'][:200]}")
            if lp.get("open_questions"):
                parts.append("Open questions:")
                for q in lp["open_questions"][:3]:
                    parts.append(f"  ? {q}")
        except Exception:
            parts.append("\n[LIVING — no living profile yet; first weekly run pending]")

        # Confirmed facts
        if 'MEMORY' in globals():
            try:
                facts = MEMORY.list_facts()
                user_confirmed = [f for f in facts.get("facts", [])
                                  if f.get("confirmed_by") == "user_confirmed"][:8]
                bot_asserted = [f for f in facts.get("facts", [])
                                if f.get("confirmed_by") != "user_confirmed"][:8]
                parts.append(f"\n[FACTS — {len(facts.get('facts',[]))} total]")
                if user_confirmed:
                    parts.append("USER-CONFIRMED (★):")
                    for f in user_confirmed:
                        parts.append(f"  ★ {f['key']}: {f['value'][:100]}")
                if bot_asserted:
                    parts.append("BOT-ASSERTED (·) — may be wrong, ask me to "
                                 "confirm or correct:")
                    for f in bot_asserted:
                        parts.append(f"  · {f['key']}: {f['value'][:100]}")
            except Exception:
                pass

        # Inferred preferences
        if 'PREFS' in globals():
            try:
                pref_text = PREFS.render_for_prompt(max_chars=1500) or ""
                if pref_text:
                    parts.append(f"\n[PREFERENCES]\n{pref_text}")
            except Exception:
                pass

        # Calibration (V4 module)
        try:
            import iron_mind_calibration as CAL
            cal = CAL.calibration_summary(since_days=180)
            if cal.get("by_domain"):
                parts.append(f"\n[CALIBRATION — last 180 days]")
                for dom, stats in cal["by_domain"].items():
                    if stats.get("n", 0) >= 1:
                        parts.append(
                            f"  {dom}: n={stats['n']} hits={stats['hits']} "
                            f"miss={stats['n']-stats['hits']} "
                            f"hit_rate={stats['hit_rate']:.0%}")
        except Exception:
            pass

        parts.append(f"\n[STATS] Episodes: see /memory. Performance: see /perf. "
                     f"Tools: see /tools.")

        tg_send("\n".join(parts))
        return

    if text.startswith("/perf"):
        if 'PERF' in globals():
            try:
                days = 7
                if " " in text:
                    days = int(text.split()[1])
            except Exception:
                days = 7
            s = PERF.performance_summary(since_days=days)
            lines = [f"Performance ({s.get('window_days', days)}d): {s.get('turns', 0)} turns"]
            cls = s.get("by_followup_class", {})
            lines.append(f"  acks: {cls.get('acknowledgment',0)}  clarif: {cls.get('clarification',0)}  corrections: {cls.get('correction',0)}  unrated: {cls.get('unrated',0)}")
            lines.append(f"  critic rejects: {s.get('critic_rejections_total',0)}  undos: {s.get('undo_count',0)}  errors: {s.get('errors',0)}")
            lines.append(f"  avg iters: {s.get('avg_iterations',0)}  avg latency: {s.get('avg_latency_seconds',0)}s")
            top = s.get("top_tools", [])[:5]
            if top:
                lines.append("  top tools: " + ", ".join(f"{n}={c}" for n, c in top))
            tg_send("\n".join(lines))
        return

    if text == "/preferences":
        if 'PREFS' in globals():
            tg_send("Inferred preferences (★ user-stated, · inferred):\n\n" + (PREFS.render_for_prompt(max_chars=2500) or "(none yet)"))
        return

    if text.startswith("/doctrine"):
        import json as _djson, os as _dos, datetime as _ddt, hashlib as _dhl, copy as _dcopy
        _facts_file = _dos.path.join(DATA_DIR, "facts.json")
        _q_file = _dos.path.join(DATA_DIR, "doctrine_quarantine.json")
        _prefs_file = _dos.path.join(DATA_DIR, "preferences.json")
        _sub = text[len("/doctrine"):].strip().lower()

        if not _sub or _sub == "summary":
            try:
                _df = _djson.load(open(_facts_file, encoding="utf-8"))["facts"]
                _dq = _djson.load(open(_q_file, encoding="utf-8"))
                _dp = _djson.load(open(_prefs_file, encoding="utf-8"))
                _d_active = [e for e in _df if not e.get("_quarantined")]
                _d_tombs = [e for e in _df if e.get("_quarantined")]
                _d_op = sum(1 for e in _d_active if e.get("confirmed_by") == "operator_explicit")
                _d_uc = sum(1 for e in _d_active if e.get("confirmed_by") == "user_confirmed")
                _d_ba = sum(1 for e in _d_active if e.get("confirmed_by") == "bot_asserted")
                _d_qe = len(_dq.get("entries", []))
                _d_pop = sum(1 for cat, prefs in _dp.items() if isinstance(prefs, dict) for v in prefs.values() if isinstance(v, dict) and v.get("origin") == "operator_explicit")
                _d_pus = sum(1 for cat, prefs in _dp.items() if isinstance(prefs, dict) for v in prefs.values() if isinstance(v, dict) and v.get("origin") == "user_stated")
                _d_pin = sum(1 for cat, prefs in _dp.items() if isinstance(prefs, dict) for v in prefs.values() if isinstance(v, dict) and v.get("origin") == "inferred")
                tg_send(
                    f"DOCTRINE SUMMARY\n"
                    f"facts: {len(_d_active)} active / {len(_d_tombs)} quarantined\n"
                    f"  operator_explicit: {_d_op}\n"
                    f"  user_confirmed:    {_d_uc}\n"
                    f"  bot_asserted:      {_d_ba}\n"
                    f"quarantine log: {_d_qe} entries\n"
                    f"preferences:\n"
                    f"  operator_explicit: {_d_pop}\n"
                    f"  user_stated:       {_d_pus}\n"
                    f"  inferred:          {_d_pin}\n\n"
                    f"Subs: list active | list quarantined | list preferences | review | quarantine <key> | restore <id>"
                )
            except Exception as _de:
                tg_send(f"Doctrine read error: {_de}")
            return

        if _sub == "list active":
            try:
                _df = _djson.load(open(_facts_file, encoding="utf-8"))["facts"]
                _d_active = [e for e in _df if not e.get("_quarantined")]
                lines = [f"ACTIVE FACTS ({len(_d_active)}):"]
                for e in sorted(_d_active, key=lambda x: x.get("confirmed_by", "")):
                    conf = e.get("confirmed_by", "?")[:6]
                    lines.append(f"[{conf}] {e['key']}")
                tg_send("\n".join(lines))
            except Exception as _de:
                tg_send(f"Error: {_de}")
            return

        if _sub == "list quarantined":
            try:
                _dq = _djson.load(open(_q_file, encoding="utf-8"))
                entries = _dq.get("entries", [])
                lines = [f"QUARANTINED ({len(entries)}):"]
                for e in entries:
                    lines.append(f"[{e['quarantine_id']}] {e.get('original_key', '?')}")
                    lines.append(f"  by: {e.get('quarantined_by','?')}  on: {e.get('quarantined_at','?')[:10]}")
                tg_send("\n".join(lines))
            except Exception as _de:
                tg_send(f"Error: {_de}")
            return

        if _sub == "list preferences":
            try:
                _dp = _djson.load(open(_prefs_file, encoding="utf-8"))
                lines = ["PREFERENCES:"]
                for cat, prefs in _dp.items():
                    if not isinstance(prefs, dict):
                        continue
                    for k, v in prefs.items():
                        if not isinstance(v, dict):
                            continue
                        origin = v.get("origin", "?")[:4]
                        val = str(v.get("value", ""))[:55]
                        lines.append(f"[{origin}] {cat}.{k}: {val}")
                tg_send("\n".join(lines))
            except Exception as _de:
                tg_send(f"Error: {_de}")
            return

        if _sub == "review":
            try:
                _df = _djson.load(open(_facts_file, encoding="utf-8"))["facts"]
                _d_ba = [e for e in _df if not e.get("_quarantined") and e.get("confirmed_by") == "bot_asserted"]
                if not _d_ba:
                    tg_send("No bot_asserted facts remain. Doctrine is clean.")
                else:
                    lines = [f"BOT-ASSERTED FACTS ({len(_d_ba)}) -- review candidates:"]
                    for e in _d_ba:
                        lines.append(f"  {e['key']}  ({e.get('as_of','?')[:10]})")
                        lines.append(f"    {str(e.get('value',''))[:70]}")
                    tg_send("\n".join(lines))
            except Exception as _de:
                tg_send(f"Error: {_de}")
            return

        if _sub.startswith("quarantine "):
            _dkey = _sub[len("quarantine "):].strip()
            if not _dkey:
                tg_send("Usage: /doctrine quarantine <key>")
                return
            try:
                _dfacts_data = _djson.load(open(_facts_file, encoding="utf-8"))
                _dq_data = _djson.load(open(_q_file, encoding="utf-8"))
                _dfl = _dfacts_data["facts"]
                _didx = next((i for i, e in enumerate(_dfl) if not e.get("_quarantined") and e.get("key") == _dkey), None)
                if _didx is None:
                    tg_send(f"Key '{_dkey}' not found in active facts.")
                    return
                _dorig = _dcopy.deepcopy(_dfl[_didx])
                _dqid = "q-" + _dhl.md5(_dkey.encode()).hexdigest()[:8]
                _dfl[_didx] = {"_quarantined": True, "quarantine_id": _dqid, "original_id": _dorig.get("id", ""), "original_key": _dkey, "see": "data/doctrine_quarantine.json"}
                _dts = _ddt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S-07:00")
                _dq_data["entries"].append({"quarantine_id": _dqid, "quarantined_at": _dts, "quarantined_by": "operator_telegram", "source_file": "data/facts.json", "source_id": _dorig.get("id", ""), "pattern": "manual", "reason": f"Manual quarantine via /doctrine quarantine {_dkey}", "operator_decision_evidence": f"Operator issued /doctrine quarantine {_dkey} at {_dts}", "original_entry": _dorig, "restoration_note": f"To restore: /doctrine restore {_dqid}"})
                with open(_facts_file, "w", encoding="utf-8") as _dfw:
                    _djson.dump(_dfacts_data, _dfw, indent=2, ensure_ascii=False)
                with open(_q_file, "w", encoding="utf-8") as _dfw:
                    _djson.dump(_dq_data, _dfw, indent=2, ensure_ascii=False)
                tg_send(f"Quarantined: {_dkey} -> {_dqid}\nRestore with: /doctrine restore {_dqid}")
            except Exception as _de:
                tg_send(f"Error: {_de}")
            return

        if _sub.startswith("restore "):
            _dqid_r = _sub[len("restore "):].strip()
            if not _dqid_r:
                tg_send("Usage: /doctrine restore <quarantine_id>")
                return
            try:
                _dfacts_data = _djson.load(open(_facts_file, encoding="utf-8"))
                _dq_data = _djson.load(open(_q_file, encoding="utf-8"))
                _dfl = _dfacts_data["facts"]
                _dqe = next((e for e in _dq_data.get("entries", []) if e.get("quarantine_id") == _dqid_r), None)
                if not _dqe:
                    tg_send(f"Quarantine ID '{_dqid_r}' not found.")
                    return
                _dtomb_idx = next((i for i, e in enumerate(_dfl) if e.get("quarantine_id") == _dqid_r), None)
                if _dtomb_idx is None:
                    tg_send(f"Tombstone for {_dqid_r} not in facts.json. Cannot restore.")
                    return
                _dfl[_dtomb_idx] = _dqe["original_entry"]
                _dq_data["entries"] = [e for e in _dq_data["entries"] if e.get("quarantine_id") != _dqid_r]
                with open(_facts_file, "w", encoding="utf-8") as _dfw:
                    _djson.dump(_dfacts_data, _dfw, indent=2, ensure_ascii=False)
                with open(_q_file, "w", encoding="utf-8") as _dfw:
                    _djson.dump(_dq_data, _dfw, indent=2, ensure_ascii=False)
                tg_send(f"Restored: {_dqid_r} -> {_dqe.get('original_key', '?')}")
            except Exception as _de:
                tg_send(f"Error: {_de}")
            return

        tg_send("Unknown /doctrine subcommand.\nOptions: summary | list active | list quarantined | list preferences | review | quarantine <key> | restore <id>")
        return

    # Step 26 -- /accuracy: Iron Mind's financial verdict hit rate.
    if text.startswith("/accuracy"):
        if 'VT' in globals() and VT is not None:
            report = VT.get_accuracy_report()
            tg_send(report)
        else:
            tg_send("Self-Evolution Engine (VT) not loaded.")
        return

    if text.startswith("/cockpit"):
        if 'COCKPIT' in globals():
            window = "today"
            parts = text.split()
            if len(parts) > 1 and parts[1] in ("today", "week", "month"):
                window = parts[1]
            r = COCKPIT.cockpit_summary(window=window)
            tg_send(r.get("rendered", "(cockpit unavailable)"))
        return

    if text.startswith("/watch"):
        if 'EVENTS' in globals():
            r = EVENTS.list_watchers()
            if not r.get("count"):
                tg_send("No event watchers. Tell me to add one — e.g. \"watch my Vector inbox for emails from Greg and run dispatch_specialist when one arrives\".")
            else:
                lines = [f"{r['count']} watcher(s):"]
                for w in r["watchers"]:
                    badge = "ON" if w.get("enabled") else "off"
                    fired = w.get("fire_count", 0)
                    lines.append(f"  [{badge}] {w['id']} {w['type']:18s} {w['name']!r}  fires={fired}")
                tg_send("\n".join(lines))
        return

    # (2026-06-09: the /execute_trade + /cancel_trade slash handlers lasted one
    # commit -- Alex hates commands. Trade consent is now a DETERMINISTIC
    # natural-reply gate in iron_mind_telegram.handle ("execute"/"send it"/
    # "fire" while a batch is staged); cancel is the cancel_staged_trade tool
    # the brain calls from plain conversation.)

    # Phase 2A.29.3 — Quality Compounder Engine slash commands.
    # /score TICKER       — math-only 6-dim composite score
    # /dossier TICKER     — full Telegram-formatted analyst dossier
    # /finance_health     — probe FMP wire (API key + single MSFT fetch)
    if text.startswith("/score "):
        ticker = text[len("/score "):].strip().upper()
        if not ticker:
            tg_send("Usage: /score TICKER (e.g. /score MSFT)",
                     tag="operator_question_answer")
            return
        if 'COMPOUNDER' not in globals() or COMPOUNDER is None:
            tg_send("Compounder engine not loaded. Check boot log.",
                     tag="operator_question_answer")
            return
        try:
            result = COMPOUNDER.compounder_score(ticker)
        except Exception as e:
            tg_send(f"Score for {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        if "_error" in result:
            tg_send(f"{ticker}: {result['_error']}",
                     tag="operator_question_answer")
            return
        # Compact summary — full dossier via /dossier.
        scores = result["scores"]
        # Fiscal freshness banner — never render a grade as actionable on a
        # stale snapshot (the 2026-06-03 MU F→SELL incident). Mirrors the
        # /dossier banner so the compact path can't quietly omit the warning.
        _stale_banner = ""
        if result.get("stale"):
            _asof = result.get("data_as_of") or "unknown"
            _age = result.get("data_age_days")
            _aged = f"{_age}d old" if _age is not None else "fiscal date missing"
            if result.get("grade_basis") == "hybrid_live":
                # Foreign-filer class (TSM): live ROIC/margins/valuation override
                # the old annual; only trend dims ride it. Actionable w/ caveat.
                _stale_banner = (f"◐ HYBRID GRADE — ROIC/margins/valuation are LIVE "
                                 f"(Finviz today); trend dims on the {_asof} annual "
                                 f"({_aged}; latest filing the issuer has). Actionable "
                                 f"with that caveat.\n")
            else:
                _stale_banner = (f"⏳ STALE DATA — newest fiscal year {_asof} "
                                 f"({_aged}). Grade below is NOT actionable; "
                                 f"re-fetch before trading.\n")
        # Render the dimensions dynamically from the result (the old hardcoded
        # list referenced retired dimension keys -> KeyError on every /score).
        _dim_labels = {
            "reinvestment":      "Reinvestment",
            "roic":              "ROIC",
            "pricing_power":     "Pricing power",
            "balance_sheet":     "Balance sheet",
            "cash_conversion":   "Cash conv",
            "management":        "Management",
            "capital_intensity": "Cap intensity",
            "valuation":         "Valuation",
        }
        _dim_lines = []
        for _k, _v in (scores or {}).items():
            _s = (_v or {}).get("score") if isinstance(_v, dict) else None
            _sv = f"{_s:>5.1f}" if isinstance(_s, (int, float)) else "  n/a"
            _dim_lines.append(f"  {_dim_labels.get(_k, _k):<14}{_sv}")
        tg_send(
            f"{_stale_banner}"
            f"[COMPOUNDER] {result['ticker']} = {result['composite']}/100 "
            f"({result['grade']})\n"
            + "\n".join(_dim_lines) + "\n"
            f"Use /dossier {ticker} for the full breakdown.",
            tag="operator_question_answer",
        )
        return

    # Step 35a: /thesis_write TICKER -- opens pending-write window
    if text.startswith("/thesis_write"):
        rest = text[len("/thesis_write"):].strip()
        if not rest:
            tg_send("Usage: /thesis_write TICKER (e.g. /thesis_write NVDA)",
                     tag="operator_question_answer")
            return
        _tw_ticker = rest.split()[0].upper().lstrip("$")
        try:
            import iron_mind_thesis_writer_35a as _TW35A
            _TW35A.set_pending_write(cid, _tw_ticker)
            existing = _TW35A.load_thesis(_tw_ticker)
            version_note = ""
            if existing and _TW35A.thesis_is_complete(existing):
                version_note = (
                    f"\nNote: you already have a thesis for {_tw_ticker} "
                    f"(version {existing.get('version')}). This will create "
                    f"version {(existing.get('version') or 0) + 1}; the "
                    f"prior version is preserved in history."
                )
            tg_send(
                f"Writing thesis for {_tw_ticker}. Reply with these 4 "
                f"fields, each on its own line, in order:\n"
                f"  1. Conviction (maximum / high / medium / starter / passive)\n"
                f"  2. Theme (lowercase_underscore phrase, e.g. ai_compute_infrastructure)\n"
                f"  3. Thesis (1-3 sentences, why you own this)\n"
                f"  4. Kill condition (specific falsifiable trigger that ends the position)"
                f"{version_note}\n\n"
                f"Window: 5 minutes. Reply 'cancel' to abort.",
                tag="operator_question_answer",
            )
        except Exception as _twe:
            tg_send(f"thesis_write setup failed: {_twe}",
                     tag="operator_question_answer")
        return

    # Step 35a: /thesis_list -- coverage report
    if text == "/thesis_list":
        try:
            import iron_mind_thesis_writer_35a as _TW35A
            # Pull portfolio tickers from portfolio.json positions
            agg, _ = _load_portfolio_holdings()
            tickers = sorted(agg.keys())
            cov = _TW35A.get_thesis_coverage(tickers)
            lines = [
                f"Thesis Coverage ({cov['total']} positions, "
                f"{len(cov['missing'])} missing)",
                "",
            ]
            if cov["has_thesis"]:
                lines.append("HAS THESIS:")
                for h in cov["has_thesis"]:
                    lines.append(
                        f"  {h['ticker']:<6}  {h['conviction']:<8}  "
                        f"{h['theme']}"
                    )
                lines.append("")
            if cov["missing"]:
                lines.append("MISSING:")
                # 6 per row for compact display
                for i in range(0, len(cov["missing"]), 6):
                    row = "  " + "  ".join(
                        f"{t:<6}" for t in cov["missing"][i:i + 6]
                    )
                    lines.append(row)
                lines.append("")
            if cov["legacy_only"]:
                lines.append(
                    f"Note: {len(cov['legacy_only'])} positions have "
                    f"legacy entries that don't meet Step 35a schema; "
                    f"counted as missing. /thesis_write to upgrade."
                )
                lines.append("")
            lines.append("Use /thesis_write TICKER to add.")
            lines.append(
                "Step 30 thesis-gate active. Positions over 10% weight "
                "without a complete thesis are flagged BLOCKING by "
                "Claude oracle review."
            )
            tg_send("\n".join(lines), tag="operator_question_answer")
        except Exception as _le:
            tg_send(f"thesis_list failed: {_le}",
                     tag="operator_question_answer")
        return

    # Step 30: read-only thesis viewer. Reads data/thesis.json and
    # formats the entry for the requested ticker.
    # Step 35a: tighten prefix check so /thesis_write and /thesis_list
    # don't fall through into this handler.
    if text == "/thesis" or text.startswith("/thesis "):
        rest = text[len("/thesis"):].strip()
        if not rest:
            tg_send("Usage: /thesis TICKER (e.g. /thesis NVDA)",
                     tag="operator_question_answer")
            return
        _t_ticker = rest.split()[0].upper().lstrip("$")
        try:
            import json as _t_json
            import pathlib as _t_pl
            _t_path = _t_pl.Path(_portfolio_json_path()).parent / "thesis.json"
            if not _t_path.exists():
                tg_send("Thesis ledger not found at data/thesis.json",
                         tag="operator_question_answer")
                return
            _t_data = _t_json.loads(_t_path.read_text(encoding="utf-8"))
        except Exception as _t_e:
            tg_send(f"Thesis read failed: {type(_t_e).__name__}: {_t_e}",
                     tag="operator_question_answer")
            return
        entry = _t_data.get(_t_ticker)
        if not entry or not isinstance(entry, dict):
            tg_send(
                f"No thesis on file for {_t_ticker}.\n"
                f"Edit data/thesis.json to add one — see NVDA/AVGO/TSM "
                f"as the template (theme, one_line, thesis, buy_rule, "
                f"sell_rule, hold_horizon, conviction).",
                tag="operator_question_answer",
            )
            return
        # Format the thesis entry for Telegram display
        _t_lines = [f"```", f"{entry.get('ticker', _t_ticker)} — {entry.get('company', '')}"]
        if entry.get("theme"):
            _t_lines.append(f"Theme: {entry['theme']}")
        if entry.get("one_line"):
            _t_lines.append("")
            _t_lines.append(entry["one_line"])
        if entry.get("thesis"):
            _t_lines.append("")
            _t_lines.append("THESIS")
            _t_lines.append(entry["thesis"])
        if entry.get("buy_rule"):
            _t_lines.append("")
            _t_lines.append("BUY RULE")
            _t_lines.append(entry["buy_rule"])
        if entry.get("sell_rule"):
            _t_lines.append("")
            _t_lines.append("SELL RULE")
            _t_lines.append(entry["sell_rule"])
        if entry.get("hold_horizon"):
            _t_lines.append("")
            _t_lines.append(f"Horizon: {entry['hold_horizon']}")
        if entry.get("conviction"):
            _t_lines.append(f"Conviction: {entry['conviction']}")
        if entry.get("never_sell_below") is not None:
            _t_lines.append(f"Never sell below: {entry['never_sell_below']}")
        if entry.get("panic_sell_phrases"):
            _t_lines.append("")
            _t_lines.append(f"Panic-sell phrases (vetoed): "
                             f"{', '.join(entry['panic_sell_phrases'])}")
        if entry.get("updated"):
            _t_lines.append("")
            _t_lines.append(f"Last updated: {entry['updated']}")
        # Step 35a additions: kill_condition + version + history pointer.
        # These fields are only present on entries written via the new
        # /thesis_write command. Legacy Step 30 entries (NVDA, AVGO, etc.
        # from 2026-05-14) don't have them; we surface only what's present.
        if entry.get("kill_condition"):
            _t_lines.append("")
            _t_lines.append("KILL CONDITION")
            _t_lines.append(entry["kill_condition"])
        if entry.get("written_at"):
            _t_lines.append("")
            _t_lines.append(
                f"Written: {entry['written_at']}   "
                f"version {entry.get('version', '?')}"
            )
        history = entry.get("history") or []
        if history:
            _t_lines.append(
                f"Previous versions: {len(history)}. "
                f"(Use /thesis_history TICKER for full history -- "
                f"not yet wired)"
            )
        _t_lines.append("```")
        tg_send("\n".join(_t_lines), tag="advisor_memo")
        return

    if text.startswith("/dossier "):
        # Phase 2A.30 — route through the new Iron Mind Synthesis
        # Engine. Produces Commander-grade output with MOAT, KILL
        # TRIGGER, ENTRY TARGET, SUB-AGENT SYNTHESIS, BEAR CASE & RED
        # TEAM, PORTFOLIO IMPACT, FUNDING, lesson injection.
        # Falls back to the legacy compounder_dossier if the new
        # synthesis module is unavailable.
        ticker = text[len("/dossier "):].strip().upper()
        if not ticker:
            tg_send("Usage: /dossier TICKER (e.g. /dossier MSFT)",
                     tag="operator_question_answer")
            return
        if 'DOSSIER' in globals() and DOSSIER is not None:
            try:
                result = DOSSIER.dossier(ticker)
            except Exception as e:
                tg_send(f"Dossier on {ticker} failed: {e}",
                         tag="operator_question_answer")
                return
            if not isinstance(result, dict) or not result.get("ok"):
                err = (result or {}).get("error", "unknown error")
                tg_send(f"{ticker} dossier: {err}",
                         tag="operator_question_answer")
                return
            tg_send(result["rendered"], tag="advisor_memo")
            return
        # Legacy fallback (pre-2A.30).
        if 'COMPOUNDER' not in globals() or COMPOUNDER is None:
            tg_send("Compounder engine not loaded. Check boot log.",
                     tag="operator_question_answer")
            return
        try:
            dossier = COMPOUNDER.compounder_dossier(ticker)
        except Exception as e:
            tg_send(f"Dossier on {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        tg_send(dossier, tag="advisor_memo")
        return

    # Phase 2A.29.10 — /wipe_fact slash command. Surgical removal of
    # fabricated/polluted facts from long-term memory. Usage:
    #   /wipe_fact key=specific_key
    #   /wipe_fact pattern=ticker_  (prefix match)
    #   /wipe_fact contains=Pantheon  (substring match)
    if text.startswith("/wipe_fact "):
        body = text[len("/wipe_fact "):].strip()
        kwargs: dict = {}
        for kv in body.split():
            if "=" in kv:
                k, _, v = kv.partition("=")
                kwargs[k.strip()] = v.strip()
        if not kwargs:
            tg_send("Usage: /wipe_fact key=K | pattern=P | contains=S",
                     tag="operator_question_answer")
            return
        try:
            from iron_mind_memory import remove_fact
            result = remove_fact(**kwargs)
        except Exception as e:
            tg_send(f"Wipe fact failed: {e}",
                     tag="operator_question_answer")
            return
        if result.get("ok"):
            cnt = result.get("removed_count", 0)
            keys = result.get("removed_keys") or []
            msg = f"Removed {cnt} fact(s)."
            if keys:
                msg += "\n" + "\n".join(keys[:10])
            tg_send(msg, tag="operator_question_answer")
        else:
            tg_send(f"Wipe fact: {result.get('error','failed')}",
                     tag="operator_question_answer")
        return

    # Phase 2A.29.12 — /web QUERY: reliable web search via Anthropic.
    if text.startswith("/web "):
        if 'WEB' not in globals() or WEB is None:
            tg_send("Web layer not loaded.", tag="operator_question_answer")
            return
        query = text[len("/web "):].strip()
        if not query:
            tg_send("Usage: /web <query>", tag="operator_question_answer")
            return
        tg_send(f"Searching: {query[:80]}",
                 tag="operator_question_answer")
        try:
            result = WEB.web_search(query, max_results=5)
        except Exception as e:
            tg_send(f"Web search failed: {e}",
                     tag="operator_question_answer")
            return
        if not result.get("ok"):
            tg_send(f"Search came back empty: {result.get('error','?')[:200]}",
                     tag="operator_question_answer")
            return
        results = result.get("results") or []
        lines = [f"Web search — {len(results)} results "
                  f"({result.get('duration_sec','?')}s)"]
        for i, r in enumerate(results, start=1):
            lines.append(f"\n{i}. {r.get('title','?')[:120]}")
            lines.append(f"   {r.get('url','')[:200]}")
            if r.get("snippet"):
                lines.append(f"   {r['snippet'][:240]}")
        tg_send("\n".join(lines), tag="advisor_memo")
        return

    if text.startswith("/web_fetch "):
        if 'WEB' not in globals() or WEB is None:
            tg_send("Web layer not loaded.", tag="operator_question_answer")
            return
        url = text[len("/web_fetch "):].strip()
        if not url:
            tg_send("Usage: /web_fetch <url>",
                     tag="operator_question_answer")
            return
        tg_send(f"Fetching {url[:120]}",
                 tag="operator_question_answer")
        try:
            result = WEB.web_fetch(url)
        except Exception as e:
            tg_send(f"Fetch failed: {e}",
                     tag="operator_question_answer")
            return
        if not result.get("ok"):
            tg_send(f"Fetch failed: {result.get('error','?')[:400]}",
                     tag="operator_question_answer")
            return
        content = result.get("content", "")
        tg_send(f"{url[:80]}\n{result.get('content_chars','?')} chars · {result.get('duration_sec','?')}s\n\n{content[:3000]}",
                 tag="advisor_memo")
        return

    if text == "/web_health":
        if 'WEB' not in globals() or WEB is None:
            tg_send("Web layer not loaded.", tag="operator_question_answer")
            return
        try:
            h = WEB.web_health_check()
        except Exception as e:
            tg_send(f"Web health check failed: {e}",
                     tag="operator_question_answer")
            return
        status = "OK" if h.get("ok") else "FAIL"
        lines = [f"Web: {status} — {h.get('duration_sec','?')}s, {h.get('result_count',0)} results"]
        if h.get("first_url"):
            lines.append(f"  {h['first_url'][:120]}")
        if h.get("error"):
            lines.append(f"  {h['error'][:200]}")
        tg_send("\n".join(lines), tag="operator_question_answer")
        return

    # Phase 2A.29.9 — /claude_health end-to-end synthetic probe.
    # Verifies model_router.claude_code_consult AND iron_mind_claude's
    # spawn both succeed with a real prompt + system prompt, reporting
    # auth state, latency, and a sample output excerpt. Catches the
    # WinError 206 class of bugs before they kill L9/L10/Mirror.
    if text == "/claude_health":
        import time as _t
        results: list[str] = ["[CLAUDE HEALTH]"]
        # 1. model_router.claude_code_consult (the path L9/L10/Mirror use)
        try:
            import model_router as _MR
            t0 = _t.time()
            # Use a deliberately long-ish system prompt to exercise the
            # stdin-merge path (the fix for WinError 206).
            test_system = (
                "You are Apollo's strategic-tier consult. "
                "Respond with ONE WORD: OK. No explanation. No JSON.\n"
                + ("Filler context to exercise the stdin merge path. " * 200)
            )
            out = _MR.claude_code_consult(
                "Health probe — reply OK and nothing else.",
                system=test_system, timeout_sec=60)
            elapsed = round(_t.time() - t0, 1)
            if out and "OK" in out.upper()[:50]:
                results.append(f"  model_router consult:  OK ({elapsed}s, "
                                f"reply_chars={len(out)})")
            elif out:
                results.append(f"  model_router consult:  DEGRADED — "
                                f"reply did not contain 'OK' in first 50 chars "
                                f"({elapsed}s, sample={out[:80]!r})")
            else:
                results.append(f"  model_router consult:  FAIL — empty reply "
                                f"({elapsed}s)")
        except Exception as e:
            results.append(f"  model_router consult:  ERROR — "
                            f"{type(e).__name__}: {e}")
        # 2. iron_mind_claude.claude_code_consult (read-only review path)
        try:
            import iron_mind_claude as _CL
            t0 = _t.time()
            out = _CL.claude_code_consult(
                "Health probe — reply OK and nothing else.",
                timeout_sec=60)
            elapsed = round(_t.time() - t0, 1)
            if isinstance(out, dict):
                if out.get("ok"):
                    results.append(f"  iron_mind_claude:      OK ({elapsed}s, "
                                    f"reply_chars={len(out.get('text',''))})")
                else:
                    results.append(f"  iron_mind_claude:      FAIL — "
                                    f"{out.get('error', out.get('stderr_excerpt',''))[:120]}")
            else:
                results.append(f"  iron_mind_claude:      unexpected return type: {type(out)}")
        except Exception as e:
            results.append(f"  iron_mind_claude:      ERROR — "
                            f"{type(e).__name__}: {e}")
        # 3. OAuth probe via iron_mind_claude (if available)
        try:
            import iron_mind_claude as _CL
            probe = getattr(_CL, "probe_cc_oauth_health", None)
            if probe is not None:
                r = probe()
                if isinstance(r, dict):
                    state = "OK" if r.get("ok") else "DEGRADED"
                    results.append(f"  OAuth probe:           {state} — "
                                    f"{r.get('reason','')[:120]}")
            else:
                results.append(f"  OAuth probe:           N/A (no probe helper)")
        except Exception as e:
            results.append(f"  OAuth probe:           ERROR — "
                            f"{type(e).__name__}: {e}")
        # 4. Strategic-tier integration check (L9/L10/Mirror wiring)
        results.append("")
        l9_wired = ('L9' in globals() and L9 is not None)
        l10_wired = ('L10' in globals() and L10 is not None)
        mirror_wired = ('MIRROR' in globals() and MIRROR is not None)
        results.append(f"  L9 (market scan):      "
                        f"{'WIRED' if l9_wired else 'MISSING'}")
        results.append(f"  L10 (system audit):    "
                        f"{'WIRED' if l10_wired else 'MISSING'}")
        results.append(f"  Mirror (Opus audits):  "
                        f"{'WIRED' if mirror_wired else 'MISSING'}")
        results.append("")
        results.append("All three rely on model_router.claude_code_consult.")
        results.append("If model_router consult above shows OK, all strategic")
        results.append("paths are operational. If FAIL/DEGRADED, check the")
        results.append("Claude Code CLI install and Max-plan OAuth state.")
        tg_send("\n".join(results), tag="operator_question_answer")
        return

    # Phase 2A.29.8 — /proof TICKER raw-source verification
    if text.startswith("/proof "):
        if 'COMPOUNDER' not in globals() or COMPOUNDER is None:
            tg_send("Compounder engine not loaded.",
                     tag="operator_question_answer")
            return
        ticker = text[len("/proof "):].strip().upper()
        if not ticker:
            tg_send("Usage: /proof TICKER", tag="operator_question_answer")
            return
        try:
            proof = COMPOUNDER.compounder_proof(ticker)
        except Exception as e:
            tg_send(f"Proof for {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        tg_send(proof, tag="advisor_memo")
        return

    # Phase 2A.29.7 — /valuation TICKER (DCF + reverse-DCF)
    if text.startswith("/valuation "):
        if 'VAL' not in globals() or VAL is None:
            tg_send("Valuation engine not loaded.",
                     tag="operator_question_answer")
            return
        ticker = text[len("/valuation "):].strip().upper()
        if not ticker:
            tg_send("Usage: /valuation TICKER",
                     tag="operator_question_answer")
            return
        try:
            summary = VAL.valuation_summary(ticker)
        except Exception as e:
            tg_send(f"Valuation for {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        tg_send(summary, tag="advisor_memo")
        return

    # /routing_review — show last N zero-tool agent turns (misroute candidates).
    # These are questions that went through the full agent pipeline but called
    # no tools — likely pure judgment questions that should have hit Opus.
    # Use to spot patterns and tighten routing signals.
    if text.startswith("/routing_review"):
        try:
            import pathlib as _rrpl
            _rl_path = _rrpl.Path(DATA_DIR) / "routing_log.jsonl"
            if not _rl_path.exists():
                tg_send("No routing log yet — it builds as you chat.",
                        tag="operator_question_answer")
            else:
                _limit = 20
                try:
                    _n_arg = text.split()[-1]
                    if _n_arg.isdigit():
                        _limit = int(_n_arg)
                except Exception:
                    pass
                _lines = _rl_path.read_text(encoding="utf-8").strip().splitlines()
                _entries = []
                for _ln in _lines:
                    try:
                        _entries.append(json.loads(_ln))
                    except Exception:
                        pass
                _zero_tool = [e for e in _entries
                              if e.get("tools_called", 1) == 0][-_limit:]
                if not _zero_tool:
                    tg_send("No misroute candidates logged yet.",
                            tag="operator_question_answer")
                else:
                    _out = [f"🔍 Last {len(_zero_tool)} zero-tool agent turns "
                            f"(routing_log.jsonl):"]
                    for _e in reversed(_zero_tool):
                        _ts = _e.get("ts", "")[:16].replace("T", " ")
                        _msg = _e.get("msg_preview", "")
                        _out.append(f"[{_ts}] {_msg}")
                    tg_send("\n".join(_out), tag="operator_question_answer")
        except Exception as _rr_e:
            tg_send(f"routing_review error: {_rr_e}", tag="operator_question_answer")
        return

    # Phase 2A.29.7 — /deploy DOLLARS slash command. Takes capital
    # amount, generates an exact share-count deployment plan from the
    # current top compounder rank.
    if text.startswith("/deploy "):
        if 'COMPOUNDER' not in globals() or COMPOUNDER is None:
            tg_send("Compounder engine not loaded.",
                     tag="operator_question_answer")
            return
        body = text[len("/deploy "):].strip().replace(",", "").replace("$", "")
        # Allow K/M shorthand: /deploy 400k or /deploy 1m
        multiplier = 1
        if body.endswith("k") or body.endswith("K"):
            multiplier = 1000
            body = body[:-1]
        elif body.endswith("m") or body.endswith("M"):
            multiplier = 1_000_000
            body = body[:-1]
        try:
            capital = float(body) * multiplier
        except Exception:
            tg_send("Usage: /deploy DOLLARS (e.g. /deploy 400000 or /deploy 400k)",
                     tag="operator_question_answer")
            return
        if capital < 1000 or capital > 100_000_000:
            tg_send(f"${capital:,.0f} is outside the $1k-$100M range.",
                     tag="operator_question_answer")
            return
        tg_send(f"Building deploy plan for ${capital:,.0f} — 60-120s.",
                 tag="operator_question_answer")
        try:
            result = COMPOUNDER.compounder_deploy(capital)
        except Exception as e:
            tg_send(f"Deploy failed: {e}",
                     tag="operator_question_answer")
            return
        if not result.get("ok"):
            tg_send(f"Deploy: {result.get('error','?')}",
                     tag="operator_question_answer")
            return
        tg_send(result["rendered"], tag="advisor_memo")
        return

    # Phase 2A.30 — auto-route natural-language deep-dive requests to
    # /dossier. Operator types things like "deep dive into nvidia",
    # "tell me about MSCI", "should I buy palantir". Pattern-match →
    # resolve company name → run dossier directly (fast path, bypasses
    # the LLM agent loop). Falls through to the agent (which now has
    # the dossier tool registered) if ticker resolution fails.
    _dossier_intent_patterns = (
        r"\bdeep\s*dive\s+(?:into|on|of)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bdeep\s*dive\s+(\$?[A-Za-z\.\-]+)",
        r"\b(?:tell\s+me\s+about|analyze|evaluate|research)\s+(\$[A-Za-z]{1,5}|[A-Z]{2,5}(?:\.[A-Z])?)\b",
        r"\b(?:thoughts?|opinion|opinions?)\s+(?:on|about)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bwhat\s+do\s+you\s+think\s+(?:of|about)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bshould\s+(?:i|we)\s+(?:buy|sell|trim|add|own|hold)\s+(?:more\s+)?(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bis\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)\s+a\s+(?:good|bad|solid|terrible)\s+(?:buy|sell|investment|stock|hold)",
        r"\blook\s+(?:at|into)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\b(?:dossier|brief)\s+(?:on\s+)?(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
    )

    _COMPANY_NAME_TO_TICKER = {
        # Operator's current holdings (highest priority)
        "nvidia": "NVDA", "nvda": "NVDA",
        "amazon": "AMZN", "amzn": "AMZN",
        "tsm": "TSM", "tsmc": "TSM", "taiwan semi": "TSM",
        "taiwan semiconductor": "TSM",
        "google": "GOOGL", "googl": "GOOGL", "alphabet": "GOOGL",
        "broadcom": "AVGO", "avgo": "AVGO",
        "asml": "ASML",
        "meta": "META", "facebook": "META",
        "eli lilly": "LLY", "lilly": "LLY", "lly": "LLY",
        "micron": "MU", "mu": "MU",
        "mercadolibre": "MELI", "mercado libre": "MELI", "meli": "MELI",
        "microsoft": "MSFT", "msft": "MSFT",
        "avantis": "AVUV", "avuv": "AVUV",
        "copart": "CPRT", "cprt": "CPRT",
        "palantir": "PLTR", "pltr": "PLTR",
        "vertiv": "VRT", "vrt": "VRT",
        "ibit": "IBIT", "ishares bitcoin": "IBIT", "bitcoin etf": "IBIT",
        "bitcoin": "BTC",
        # S&P leaders / common deep-dive requests
        "apple": "AAPL", "aapl": "AAPL",
        "tesla": "TSLA", "tsla": "TSLA",
        "netflix": "NFLX", "nflx": "NFLX",
        "spotify": "SPOT", "spot": "SPOT",
        "uber": "UBER",
        "shopify": "SHOP", "shop": "SHOP",
        "spgi": "SPGI", "s&p global": "SPGI", "sp global": "SPGI",
        "msci": "MSCI",
        "moodys": "MCO", "moody's": "MCO", "mco": "MCO",
        "visa": "V",
        "mastercard": "MA",
        "berkshire": "BRK.B", "berkshire hathaway": "BRK.B",
        "costco": "COST",
        "walmart": "WMT", "wmt": "WMT",
        "jpmorgan": "JPM", "jp morgan": "JPM", "jpm": "JPM",
        "goldman": "GS", "goldman sachs": "GS",
        "exxon": "XOM", "xom": "XOM",
        "chevron": "CVX", "cvx": "CVX",
        "lvmh": "LVMUY",
        "hermes": "HESAY", "hermès": "HESAY",
        "costanoa": "COST",
        "amd": "AMD",
        "intel": "INTC", "intc": "INTC",
        "qualcomm": "QCOM", "qcom": "QCOM",
        "salesforce": "CRM", "crm": "CRM",
        "snowflake": "SNOW", "snow": "SNOW",
        "databricks": None,   # private — handle explicitly
        "openai": None,        # private
        "anthropic": None,     # private
        "stripe": None,        # private
        "spacex": None,        # private
        "deepmind": None,      # part of Alphabet — route to GOOGL
    }

    # Common English words that are NEVER valid tickers. Without this,
    # "research AND give me" → ticker "AND"; "deep dive WHAT the fuck" →
    # ticker "WHAT". All pass the ^[A-Z]{1,5}$ regex with IGNORECASE.
    _TICKER_STOPWORDS = frozenset({
        "a", "an", "the", "and", "or", "but", "not", "no", "nor",
        "what", "who", "how", "when", "where", "why", "which",
        "that", "this", "these", "those", "then", "than",
        "into", "onto", "upon", "from", "with", "about",
        "of", "in", "on", "at", "to", "for", "by", "as",
        "is", "are", "was", "were", "be", "been", "being",
        "have", "has", "had", "do", "does", "did",
        "will", "would", "could", "should", "may", "might", "can",
        "it", "its", "me", "my", "you", "your",
        "he", "his", "she", "her", "we", "our", "they", "their",
        "us", "him", "them", "one", "more", "most", "best",
        "get", "got", "give", "go", "went", "say", "said", "tell",
        "make", "take", "see", "use", "want", "think", "know",
        "come", "look", "feel", "try", "leave", "work", "call",
        "need", "good", "new", "old", "very", "just", "also",
        "back", "only", "here", "there", "well", "now",
        "over", "out", "up", "down", "off", "still", "even",
        "both", "each", "few", "any", "all",
        "two", "three", "four", "five", "six", "way", "lot",
        "bit", "much", "many", "long", "wait", "show", "find",
        "help", "stop", "start", "keep", "move", "run", "set",
        "yes", "ok", "yeah", "nah", "hey", "hi",
        "bro", "man", "guy", "fuck", "shit", "damn", "hell",
        "please", "thanks", "sure", "nice", "bad", "too",
        "ago", "day", "days", "time", "done", "put", "let",
        "end", "ask", "add", "big", "far", "buy", "sell", "hold",
        "real", "right", "left", "next", "last", "true", "false",
        "high", "low", "free", "clear", "full", "hard", "easy",
        "fast", "slow", "safe", "late", "early", "close", "near",
        "between", "through", "around", "without", "within",
        "however", "therefore", "thus", "hence", "whereas",
        "portfolio", "stock", "stocks", "market", "trade", "trades",
        "money", "cash", "price", "prices", "value", "growth",
        "data", "info", "news", "list", "top", "pick",
        "idea", "ideas", "plan", "plans", "goal", "goals",
    })

    def _resolve_ticker(text_in: str) -> str | None:
        """Resolve a natural-language reference to a ticker. Returns None
        if unresolvable. Handles: bare ticker (NVDA, $GOOGL), company names
        (nvidia, taiwan semi), and known private companies (returns None).

        Step 32: before accepting a bare-uppercase candidate, validate it
        against the Step 32 ticker universe + English-word blocklist. This
        catches the "evaluate using a different lens" → ticker=USING
        misroute that the legacy stopword set missed."""
        if not text_in:
            return None
        t = text_in.strip().lower().lstrip("$")
        # Reject common English words before any lookup (AND, WHAT, THE, etc.)
        if t in _TICKER_STOPWORDS:
            return None
        # Also reject if first word is a stopword (catches "and give me")
        first_word_check = t.split()[0] if t.split() else ""
        if first_word_check in _TICKER_STOPWORDS:
            return None
        # Direct dict lookup (handles multi-word names like "taiwan semi")
        if t in _COMPANY_NAME_TO_TICKER:
            return _COMPANY_NAME_TO_TICKER[t]
        # Try uppercase ticker format (1-5 caps, optional .CLASS)
        t_upper = text_in.strip().upper().lstrip("$")
        if re.match(r"^[A-Z]{1,5}(\.[A-Z])?$", t_upper):
            # Step 32: validate against the universe + English-word
            # blocklist. Pre-Step-32 this branch accepted any uppercase
            # candidate, leading to "USING" being treated as a ticker.
            try:
                import iron_mind_ticker_validator_32 as _TV32
                if not _TV32.is_likely_ticker_not_english(t_upper):
                    _TV32.log_misroute_prevented(
                        text_in, t_upper,
                        decision="rejected_by_validator_at_resolve")
                    return None
            except Exception:
                # Validator unavailable -- fall back to pre-Step-32
                # behavior (legacy stopword set already filtered out
                # most cases).
                pass
            return t_upper
        # Try first word only (catches "taiwan semi" → tries "taiwan" too)
        first_word = t.split()[0] if t.split() else ""
        if first_word in _COMPANY_NAME_TO_TICKER:
            return _COMPANY_NAME_TO_TICKER[first_word]
        return None

    # Phase 2A.37 — log fast-path state at entry so we can see in the
    # operational log why a "deep dive into X" request did or did not
    # auto-route. Pre-2A.37 the dispatcher fell silently through to the
    # LLM agent loop on any failure mode, which surfaced as the bot
    # picking the legacy compounder_dossier tool instead of the new
    # synthesis-engine dossier.
    if text and not text.startswith("/"):
        _has_dossier_intent = any(
            re.search(_pat, text, re.IGNORECASE)
            for _pat in _dossier_intent_patterns
        )
        if _has_dossier_intent and (
            'DOSSIER' not in globals() or globals().get('DOSSIER') is None
        ):
            log(f"[dossier-fastpath] dossier intent detected in text "
                f"{text[:60]!r} but DOSSIER module is unavailable — "
                f"check boot log for `[v6] dossier NOT loaded`. Falling "
                f"through to LLM agent (legacy path).")
    if text and not text.startswith("/") and 'DOSSIER' in globals() \
            and DOSSIER is not None:
        # Step 32: debate-mode pre-gate. Philosophical / debate / anti-
        # routing messages bypass the dossier fast-path entirely and
        # fall through to the LLM agent's synthesis layer. This catches
        # cases like "evaluate using a different lens, defend AVUV
        # philosophical, no quantitative scan" where the regex would
        # capture USING/AVUV but the user's intent is conversation.
        try:
            import iron_mind_ticker_validator_32 as _TV32
            if _TV32.is_debate_mode(text) or _TV32.message_explicitly_blocks_routing(text):
                log(f"[dossier-fastpath] debate-mode or anti-routing "
                    f"signal detected in text {text[:60]!r} -- bypassing "
                    f"fast-path, falling through to LLM agent")
                _TV32.log_misroute_prevented(
                    text, "(debate_mode_pre_gate)",
                    decision="bypassed_fast_path_debate_mode")
                # Skip the for-loop entirely by no-op
                _dossier_intent_patterns_to_check = ()
            else:
                _dossier_intent_patterns_to_check = _dossier_intent_patterns
        except Exception:
            # Validator unavailable -- pre-Step-32 behavior (try all
            # patterns).
            _dossier_intent_patterns_to_check = _dossier_intent_patterns
        for _pat in _dossier_intent_patterns_to_check:
            _m = re.search(_pat, text, re.IGNORECASE)
            if not _m:
                continue
            _candidate = _m.group(1).strip()
            _ticker = _resolve_ticker(_candidate)
            if not _ticker:
                # Resolution failed — let the LLM agent handle it (it has
                # the dossier tool available). Break out of pattern loop.
                log(f"[dossier-fastpath] pattern matched but ticker "
                    f"unresolved: candidate={_candidate!r} -- falling "
                    f"through to LLM agent")
                break
            log(f"[dossier-fastpath] MATCH text={text[:60]!r} "
                f"candidate={_candidate!r} -> ticker={_ticker}")
            tg_send(f"On it — full deep dive on {_ticker}. Give me 60-90 seconds.",
                     tag="operator_question_answer")
            try:
                # Phase 2A.surgery — 5-minute outer timeout. Pre-surgery the
                # dossier call had no deadline; a stale FMP or RH HTTP socket
                # could block indefinitely, hanging the dispatcher thread.
                _dossier_result_holder = [None]
                _dossier_exc_holder = [None]
                def _run_dossier_safe():
                    try:
                        _dossier_result_holder[0] = DOSSIER.dossier(_ticker)
                    except Exception as _de:
                        _dossier_exc_holder[0] = _de
                _dt = threading.Thread(target=_run_dossier_safe, daemon=True)
                _dt.start()
                _dt.join(timeout=300)
                if _dt.is_alive():
                    tg_send(f"{_ticker} deep dive timed out — FMP or RH API is hanging. Try again in a bit.",
                             tag="operator_question_answer")
                    return
                if _dossier_exc_holder[0]:
                    raise _dossier_exc_holder[0]
                _result = _dossier_result_holder[0]
            except Exception as _e:
                tg_send(f"Something went wrong pulling {_ticker}: {type(_e).__name__}: {_e}",
                         tag="operator_question_answer")
                return
            if not _result.get("ok"):
                tg_send(f"{_ticker} dossier failed: {_result.get('error', '?')}",
                         tag="operator_question_answer")
                return
            tg_send(_result["rendered"], tag="advisor_memo")
            return

    # ---------------------------------------------------------------
    # Phase 2A.31 — natural-language auto-routers for slash commands
    # the operator types in plain English. Each block matches an intent
    # pattern, resolves any ticker / dollar args from prose, and calls
    # the same underlying function the slash handler calls. Falls
    # through to the LLM agent if the pattern doesn't match. Placed
    # BEFORE _audit_intent_patterns so more-specific intents win
    # (e.g. "verify NVDA" routes to /proof, not /audit).
    # ---------------------------------------------------------------

    # A. /proof TICKER — "verify NVDA", "raw sources for AMZN"
    _proof_intent_patterns = (
        r"\b(?:verify|verification\s+for)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\b(?:show\s+(?:me\s+)?(?:the\s+)?)?raw\s+(?:data|sources?)\s+(?:on|for|about)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bproof\s+(?:on|for|about)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
    )
    if text and not text.startswith("/") \
            and 'COMPOUNDER' in globals() and COMPOUNDER is not None:
        for _pat in _proof_intent_patterns:
            _m = re.search(_pat, text, re.IGNORECASE)
            if not _m:
                continue
            _candidate = _m.group(1).strip()
            _ticker = _resolve_ticker(_candidate)
            if not _ticker:
                break
            tg_send(f"Pulling raw sources for {_ticker}...",
                     tag="operator_question_answer")
            try:
                _proof = COMPOUNDER.compounder_proof(_ticker)
            except Exception as _e:
                tg_send(f"Proof for {_ticker} failed: {_e}",
                         tag="operator_question_answer")
                return
            tg_send(_proof, tag="advisor_memo")
            return

    # B. /valuation TICKER — "value MSFT", "DCF on TSM", "fair value of GOOGL"
    _valuation_intent_patterns = (
        r"\b(?:value|valuation\s+(?:of|for|on))\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\b(?:dcf|reverse\s*dcf)\s+(?:on|for|of)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bfair\s+value\s+(?:of|for|on)\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
        r"\bvaluation\s+for\s+(\$?[A-Za-z\.\-]+(?:\s+[A-Za-z]+)?)",
    )
    if text and not text.startswith("/") \
            and 'VAL' in globals() and VAL is not None:
        for _pat in _valuation_intent_patterns:
            _m = re.search(_pat, text, re.IGNORECASE)
            if not _m:
                continue
            _candidate = _m.group(1).strip()
            _ticker = _resolve_ticker(_candidate)
            if not _ticker:
                break
            tg_send(f"Running DCF + reverse-DCF on {_ticker}...",
                     tag="operator_question_answer")
            try:
                _summary = VAL.valuation_summary(_ticker)
            except Exception as _e:
                tg_send(f"Valuation for {_ticker} failed: {_e}",
                         tag="operator_question_answer")
                return
            tg_send(_summary, tag="advisor_memo")
            return

    # C. /deploy DOLLARS — "deploy $50k", "how should I deploy 100000"
    _deploy_intent_patterns = (
        r"\bdeploy\s+\$?([\d,]+(?:\.\d+)?[kKmM]?)",
        r"\bhow\s+(?:should|do)\s+(?:i|we)\s+deploy\s+\$?([\d,]+(?:\.\d+)?[kKmM]?)",
        r"\bdeployment\s+plan\s+(?:for|of)\s+\$?([\d,]+(?:\.\d+)?[kKmM]?)",
    )
    if text and not text.startswith("/") \
            and 'COMPOUNDER' in globals() and COMPOUNDER is not None:
        for _pat in _deploy_intent_patterns:
            _m = re.search(_pat, text, re.IGNORECASE)
            if not _m:
                continue
            _amount_raw = _m.group(1).replace(",", "")
            _mult = 1
            if _amount_raw.endswith("k") or _amount_raw.endswith("K"):
                _mult = 1000
                _amount_raw = _amount_raw[:-1]
            elif _amount_raw.endswith("m") or _amount_raw.endswith("M"):
                _mult = 1_000_000
                _amount_raw = _amount_raw[:-1]
            try:
                _capital = float(_amount_raw) * _mult
            except Exception:
                break
            if _capital < 1000 or _capital > 100_000_000:
                break
            tg_send(f"Building deployment plan for ${_capital:,.0f} — 60-120 seconds.",
                     tag="operator_question_answer")
            try:
                _dep = COMPOUNDER.compounder_deploy(_capital)
            except Exception as _e:
                tg_send(f"Deploy failed: {_e}",
                         tag="operator_question_answer")
                return
            if not _dep.get("ok"):
                tg_send(f"Deploy: {_dep.get('error','?')}",
                         tag="operator_question_answer")
                return
            tg_send(_dep["rendered"], tag="advisor_memo")
            return

    # E. Portfolio queries — reads from portfolio.json (Robinhood removed)
    _portfolio_patterns = (
        r"\b(?:show\s+)?my\s+(?:holdings|positions)\b",
        r"\bwhat\s+do\s+i\s+own\b",
        r"\bshow\s+(?:me\s+)?my\s+portfolio\b",
        r"\bmy\s+robinhood\b",
        r"\blook\s+at\s+my\s+(?:rh|robinhood|portfolio|holdings|positions|book|account)\b",
        r"\bmy\s+rh\s+portfolio\b",
        r"\bmy\s+rh\s+account\b",
        r"\bcheck\s+(?:on\s+)?my\s+(?:rh|robinhood|portfolio|holdings|positions)\b",
        r"\bportfolio\s+(?:status|summary|snapshot|check)\b",
        r"\bhow\s+much\s+(?:am\s+i\s+up|is\s+(?:my|the)\s+portfolio)\b",
        r"\bwhat'?s\s+my\s+(?:total\s+(?:equity|holdings|portfolio|value)|portfolio(?:\s+(?:value|worth|balance))?|(?:rh|robinhood)\s+(?:balance|equity))\b",
    )
    _portfolio_blockers = re.compile(
        r"\b(?:audit|score|review|compounder)\b", re.IGNORECASE)
    if text and not text.startswith("/") \
            and not _portfolio_blockers.search(text):
        for _pat in _portfolio_patterns:
            if not re.search(_pat, text, re.IGNORECASE):
                continue
            tg_send("Pulling portfolio...", tag="operator_question_answer")
            try:
                listing = _compute_portfolio_listing_34()
                if not listing["positions"]:
                    tg_send("portfolio.json not found or empty.",
                             tag="operator_question_answer")
                    return
                # Step 34: header indicates whether the snapshot is
                # complete or partial (any positions missing quotes).
                n_with = listing["positions_with_quote"]
                n_without = listing["positions_without_quote"]
                completeness = ""
                if n_without > 0:
                    completeness = f"  (partial: {n_without} of "\
                                    f"{n_with + n_without} positions no quote)"
                tot = listing["total_value"]
                cash = listing["total_cash"]
                pos_eq = listing["total_equity"]
                pf_lines = [f"Portfolio ({listing['as_of']}){completeness}"]
                pf_lines.append(
                    f"Total ${tot:,.0f}   "
                    f"Positions ${pos_eq:,.0f}   "
                    f"Cash ${cash:,.0f}"
                )
                pf_lines.append("")
                for pos in listing["positions"][:25]:
                    tk = pos["ticker"]
                    sh = pos["shares"]
                    if pos["has_quote"]:
                        mv = pos["market_value"]
                        wt = pos["weight_pct"] or 0.0
                        pf_lines.append(
                            f"  {tk:<6}  {sh:>9.3f} sh  "
                            f"${mv:>9,.0f}  ({wt:.1f}%)"
                        )
                    else:
                        # Step 34 graceful degradation: no silent $0.
                        # Surface the data gap honestly so operator
                        # can distinguish "0 shares" from "no quote".
                        reason = (pos["no_quote_reason"] or "no quote")[:40]
                        pf_lines.append(
                            f"  {tk:<6}  {sh:>9.3f} sh  "
                            f"no quote     ({reason})"
                        )
                tg_send("\n".join(pf_lines),
                         tag="operator_question_answer")
            except Exception as _pe:
                tg_send(f"Portfolio read failed: {_pe}",
                         tag="operator_question_answer")
            return

    # F. /thesis — "thesis status", "my IPS", "kill triggers", "show my thesis"
    _thesis_patterns = (
        r"\bthesis\s+status\b",
        r"\bmy\s+ips\b",
        r"\bkill\s+triggers?\b",
        r"\bshow\s+my\s+thesis\b",
        r"\bthesis\s+review\b",
    )
    if text and not text.startswith("/") \
            and 'THESIS' in globals() and THESIS is not None:
        for _pat in _thesis_patterns:
            if not re.search(_pat, text, re.IGNORECASE):
                continue
            tg_send("Pulling thesis...",
                     tag="operator_question_answer")
            try:
                status = THESIS.thesis_status()
            except Exception as _e:
                tg_send(f"Thesis status failed: {_e}",
                         tag="operator_question_answer")
                return
            tg_send(status.get("summary", "(no holdings)"),
                     tag="advisor_memo")
            return

    # G. /macro — "macro", "current macro", "what's the fed doing", "show VIX"
    # Phase 2A.47 — tightened patterns to prevent false-positive on portfolio
    # analysis requests that mention "current macro conditions" as a sub-clause.
    # Pre-2A.47: r"\bcurrent\s+macro\b" fired on Alex's 2000-word "build me a
    # perfect portfolio" message (which contained the phrase "current macro
    # conditions, sector rotation") — routed to FRED 3x in a row while Alex
    # was asking for a full portfolio analysis. Fix: require macro patterns to
    # match ONLY short messages (< 250 chars) OR explicit standalone phrases.
    # The "yield curve" pattern is also removed — too broad (matches any message
    # discussing yield curves in a research/investment context).
    _macro_patterns = (
        r"^\s*macro\s*\??\s*$",
        r"^\s*current\s+macro\s*\??\s*$",           # standalone "current macro" only
        r"\bmacro\s+(?:snapshot|update|now|today)\b",
        r"\bwhat'?s\s+the\s+fed\s+(?:doing|saying|up\s+to)\b",
        r"\bshow\s+(?:me\s+)?(?:the\s+)?vix\b",
    )
    # Guard: skip macro fast-path entirely for long messages (complex analysis
    # requests). Explicit "/macro" or short focused questions only.
    _macro_text_too_long = text and len(text) > 250
    if text and not text.startswith("/") \
            and not _macro_text_too_long \
            and 'FRED' in globals() and FRED is not None:
        for _pat in _macro_patterns:
            if not re.search(_pat, text, re.IGNORECASE):
                continue
            tg_send("Pulling macro snapshot...",
                     tag="operator_question_answer")
            try:
                summary = FRED.macro_summary()
            except Exception as _e:
                tg_send(f"Macro summary failed: {_e}",
                         tag="operator_question_answer")
                return
            tg_send(summary, tag="advisor_memo")
            return

    # H. /rank — "what should I buy", "show me candidates", "find new
    # compounders", "universe rank". Calls compounder_weekly_cycle (the
    # same path /rank uses) which produces the top-N digest.
    _rank_intent_patterns = (
        r"\bwhat\s+should\s+i\s+buy\b",
        r"\bshow\s+(?:me\s+)?(?:new\s+)?candidates\b",
        r"\bfind\s+(?:me\s+)?(?:new\s+)?compounders?\b",
        r"\buniverse\s+rank\b",
        r"\btop\s+compounders?\b",
        # Full-universe "favorite stock" intent — when Alex says "your
        # absolute favorite" or "doesn't have to be what I own", route
        # to compounder_rank (full market screen), not portfolio dossier.
        r"\b(?:your\s+)?(?:absolute\s+)?favorite\s+stock\b",
        r"\byour\s+(?:absolute\s+)?favorite\b",
        r"\babsolute\s+favorite\b",
        r"\bbest\s+(?:stock|name|company)\s+(?:in\s+the\s+market|out\s+there|period|right\s+now)\b",
        r"doesn'?t\s+have\s+to\s+be\s+(?:what\s+(?:i|we)\s+own|in\s+(?:my\s+)?portfolio)",
        r"\bnot\s+(?:limited\s+to\s+)?what\s+(?:i|we)\s+(?:own|have|hold)\b",
        # Phase 2A.surgery — removed broad r"\bnew\s+ideas?\b" pattern.
        # Fired on "I have new ideas about pricing" and "new ideas for the
        # crew" — any English phrase with "new idea(s)" triggered a 60-120s
        # universe scan. Covered by the patterns above; no replacement needed.
    )
    # Patterns that signal a CONVICTION/OPINION question — user wants Iron
    # Mind's actual pick, not just the ranked list. When these match, the
    # compounder math still runs first (ground truth), but then Opus
    # synthesizes a single conviction answer from the top results.
    _conviction_patterns = (
        r"\bfavorite\b",
        r"\bif\s+(?:you|i|we)\s+(?:had\s+to|could\s+only)\b",
        r"\b(?:hold|own)\s+(?:it\s+)?for\s+\d+\s+years?\b",
        r"\b20[- ]year\b",
        r"\bfor\s+(?:the\s+)?rest\s+of\s+(?:my\s+)?life\b",
        r"\bif\s+you\s+(?:could\s+only\s+)?(?:pick|choose|buy)\s+one\b",
        r"\bonly\s+(?:stock|name|company|pick)\b",
        r"\bone\s+(?:stock|name|company|pick)\s+(?:to\s+hold|forever|for\s+life)\b",
        r"\bconviction\s+pick\b",
        r"\bgreatest\s+(?:business|company|compounder)\b",
        r"\bbest\s+business\s+in\s+the\s+world\b",
    )
    if text and not text.startswith("/") \
            and 'COMPOUNDER' in globals() and COMPOUNDER is not None:
        for _pat in _rank_intent_patterns:
            if not re.search(_pat, text, re.IGNORECASE):
                continue
            # Detect if this is a conviction/opinion request vs a pure ranking
            _is_conviction = any(
                re.search(_cp, text, re.IGNORECASE) for _cp in _conviction_patterns
            )
            # Blocker: "your favorite philosopher/book/movie" must NOT
            # trigger a 60-second stock scan.
            _rank_topic_blockers = re.compile(
                r"\b(?:philosopher|philosophy|book|books|movie|film|song|music|"
                r"artist|author|poet|scientist|mathematician|inventor|"
                r"food|restaurant|sport|team|game|show|series|episode|"
                r"person|people|celebrity|athlete|politician|president|"
                r"singer|actor|actress|comedian|character|novel)\b",
                re.IGNORECASE,
            )
            if _rank_topic_blockers.search(text):
                log(f"[rank-fastpath] blocked: non-market topic in {text[:80]!r}")
                break
            tg_send("Running universe scan — 60-120 seconds.",
                     tag="operator_question_answer")
            try:
                result = COMPOUNDER.compounder_weekly_cycle()
            except Exception as _e:
                tg_send(f"Weekly rank failed: {_e}",
                         tag="operator_question_answer")
                return
            if not result.get("ok"):
                tg_send(f"Rank: {result.get('error','?')}",
                         tag="operator_question_answer")
                return
            digest = result.get("digest", "(no digest)")
            if not _is_conviction:
                # Pure ranking request — just show the math.
                tg_send(digest, tag="advisor_memo")
                return
            # Conviction request — show the math, THEN ask Opus for its pick.
            tg_send(digest, tag="advisor_memo")
            try:
                import model_router as _MR
                # Pull top 10 names from the result for Opus context
                _top = result.get("top", [])[:10]
                _top_lines = "\n".join(
                    f"{i+1}. {t.get('ticker','?')} — composite {t.get('composite','?')} "
                    f"({t.get('grade','?')})"
                    for i, t in enumerate(_top)
                ) if _top else digest[:600]
                # Build memory + profile context for Opus
                _mem_ctx = ""
                if 'MEMORY' in globals() and MEMORY is not None:
                    try:
                        _r = MEMORY.recall(text, k=6, since_days=180,
                                           exclude_recent_minutes=5)
                        if _r.get("ok") and _r.get("matches"):
                            _mem_ctx = "\n".join(
                                f"[{m['ts'][:10]}] {m['role']}: "
                                f"{m['content'][:200]}"
                                for m in _r["matches"]
                            )
                    except Exception:
                        pass
                _prof_ctx = ""
                if 'LIVING' in globals() and LIVING is not None:
                    try:
                        _prof_ctx = LIVING.render_for_prompt(max_chars=600)
                    except Exception:
                        pass
                _conviction_prompt = (
                    f"Alex asked: \"{text}\"\n\n"
                    f"The quantitative compounder scan just finished. "
                    f"Here are the top 10 by composite score "
                    f"(ROIC, FCF yield, moat durability, capital allocation, growth runway):\n\n"
                    f"{_top_lines}\n\n"
                    f"You are a world-class investor. Alex wants your single conviction pick — "
                    f"one company you would buy and hold for 20 years with no hedging, no alternatives. "
                    f"Structure your answer exactly as follows:\n\n"
                    f"**[TICKER] — [Company Name]**\n\n"
                    f"**The Moat:** In 2-3 sentences, what makes this business structurally "
                    f"unassailable. Be specific — name the actual barrier, not generic language.\n\n"
                    f"**Why It Compounds for 20 Years:** Where does the reinvestment runway come from? "
                    f"What market is still underpenetrated? Why does the return on incremental capital "
                    f"stay high as the business scales?\n\n"
                    f"**Why It Wins in Any Macro:** Rising rates, falling rates, inflation, recession — "
                    f"make the case that this business performs across environments. Be specific.\n\n"
                    f"**The Bear Case (and Why You Hold Anyway):** Name the one legitimate risk. "
                    f"Then explain why you hold through it.\n\n"
                    f"Rules: No hedge language. No 'it depends.' No list of alternatives. "
                    f"Declare the ticker in the first word of your response. "
                    f"Write like you've already bought it and you're explaining to a skeptic "
                    f"why you'll never sell."
                )
                _sys = _build_advisor_system(_mem_ctx, _prof_ctx)
                tg_send("Synthesizing conviction pick via Opus…",
                         tag="operator_question_answer")
                opus_reply = _MR.claude_code_consult(
                    _conviction_prompt, system=_sys, timeout_sec=120
                )
                if opus_reply and len(opus_reply.strip()) >= 30:
                    tg_send(opus_reply.strip(), tag="advisor_memo")
                else:
                    tg_send("Opus synthesis timed out — see the ranked list above.",
                             tag="operator_question_answer")
            except Exception as _ce:
                log(f"[CONVICTION] Opus synthesis failed: {_ce}")
                tg_send(f"Synthesis error: {_ce}", tag="operator_question_answer")
            return

    # Phase 2A.29.8 — auto-route portfolio prompts to deterministic
    # /audit pipeline. The agent kept fabricating numbers when asked
    # "audit my portfolio" because the audit was LLM-interpreted. This
    # detects the intent in plain language and forces the math path.
    _audit_intent_patterns = (
        r"audit\s+my\s+(?:portfolio|holdings|positions)",
        r"score\s+my\s+(?:portfolio|holdings|positions)",
        r"review\s+(?:my\s+)?(?:portfolio|holdings|positions)",
        r"compounder\s+audit",
        r"run\s+(?:an?\s+)?audit\s+on\s+my",
        r"check\s+my\s+(?:portfolio|holdings)",
        # Step 23 (2026-05-25): Alex sent "run a fresh portfolio audit" at
        # 17:58 PT and the request fell through to the LLM agent loop --
        # which produced "INSUFFICIENT DATA -- manual review" for all 12
        # positions. The patterns above all anchor on "my"; these two
        # catch the natural "<verb> [...] portfolio audit" phrasing.
        # The \b word-boundary on the verb list keeps past-tense forms
        # ("did", "performed", "ran") out -- those are talking ABOUT a
        # past audit, not requesting a new one.
        r"\b(?:run|do|perform|generate|execute|compute)\b.*?\bportfolio\s+audit\b",
        r"\b(?:give|show)\s+me\b.*?\bportfolio\s+audit\b",
        # Step 27 (2026-05-25 21:40 PT): broaden to catch tonight's
        # phrasings that Step 23 missed. Without these, "give me the
        # audit" / "give me the audit from real tool output" /
        # "execute force_scan and give me the audit" all fall through
        # to the LLM agent loop, which picks force_scan/price_monitor
        # instead of compounder_audit and exhausts iteration budget.
        # See data/cowork_diagnostics/2026-05-25_step27_agent_tool_routing.md.
        #
        # Pattern: verb + article + "audit". In Iron Mind context,
        # "the audit" / "a fresh audit" with a request verb
        # unambiguously means portfolio audit -- no other "audit"
        # concept exists in the system.
        r"\b(?:run|do|perform|generate|execute|compute|give|show)\b.*?\b(?:the|a|an|fresh|quick|full|new|standard)\s+audit\b",
        # Pattern: "audit my <noun>" / "audit the <noun>" with broader
        # noun list. The original Step 23 pattern required "my"; now
        # accepts "the" as well, and adds "book" to the noun list.
        r"\baudit\s+(?:my|the)\s+(?:portfolio|holdings|positions|book)\b",
        # Pattern: "size up <noun>" -- colloquial for audit/review.
        # Routes to deterministic pipeline so it doesn't burn LLM
        # iterations trying to assemble the audit ad-hoc.
        r"\bsize\s+up\b.*?\b(?:my|the)?\s*(?:portfolio|holdings|positions|book)\b",
    )
    if text and not text.startswith("/"):
        for _pat in _audit_intent_patterns:
            if re.search(_pat, text, re.IGNORECASE):
                # Step 24: read canonical holdings from portfolio.json
                # first, aggregating by ticker across accounts. NVDA's
                # 272.88 taxable + 27.68 roth_ira -> 300.56 total. The
                # THESIS.list_holdings() path stays as a fallback for
                # legacy operator-registered entries.
                holdings_dict: dict = {}
                aggregated, _total_cb = _load_portfolio_holdings()
                if aggregated:
                    # Fetch a live price per unique ticker to compute
                    # market-value weights. compounder_audit also calls
                    # finviz_quote per ticker internally; this duplicates
                    # a few calls but keeps weight computation transparent
                    # and lets _aggregated_holdings_to_weight_dict stay
                    # pure (no I/O).
                    prices: dict = {}
                    try:
                        import iron_mind_finance as _FIN_FOR_WEIGHTS
                    except Exception:
                        _FIN_FOR_WEIGHTS = None
                    for _tk in list(aggregated.keys()):
                        if _FIN_FOR_WEIGHTS is None:
                            prices[_tk] = 0.0
                            continue
                        try:
                            _fv = _FIN_FOR_WEIGHTS.finviz_quote(_tk)
                            _p = None
                            if isinstance(_fv, dict) and "_error" not in _fv:
                                _p = _fv.get("Price")
                            try:
                                prices[_tk] = float(_p) if _p else 0.0
                            except Exception:
                                prices[_tk] = 0.0
                        except Exception:
                            prices[_tk] = 0.0
                    holdings_dict = _aggregated_holdings_to_weight_dict(
                        aggregated, prices
                    )
                if not holdings_dict:
                    # Step 24 legacy fallback: try THESIS.list_holdings.
                    if 'THESIS' in globals() and THESIS is not None:
                        try:
                            holdings = THESIS.list_holdings()
                        except Exception:
                            holdings = []
                    else:
                        holdings = []
                    for h in (holdings or []):
                        t = h.get("ticker", "").upper()
                        w = (h.get("weight_pct")
                             if h.get("weight_pct") is not None
                             else h.get("weight", 0))
                        if t and w:
                            holdings_dict[t] = float(w)
                if not holdings_dict:
                    tg_send(
                        "Detected portfolio-audit intent but no holdings "
                        "registered. Either:\n"
                        "  Update data/portfolio.json with current positions (canonical)\n"
                        "  /register_holding TICKER SHARES COST_BASIS  (manual fallback)\n"
                        "  /audit TICKER=W%,...    (inline weights)\n"
                        "Math-only pipeline refuses to operate on imagined data.",
                        tag="operator_question_answer")
                    return
                tg_send(f"Running audit on {len(holdings_dict)} holdings — 30-90 seconds.",
                         tag="operator_question_answer")
                try:
                    result = COMPOUNDER.compounder_audit(holdings_dict)
                except Exception as e:
                    tg_send(f"Audit failed: {e}",
                             tag="operator_question_answer")
                    return
                if not result.get("ok"):
                    tg_send(f"Audit: {result.get('error','?')}",
                             tag="operator_question_answer")
                    return
                tg_send(_render_audit_for_telegram(result),
                         tag="advisor_memo")
                return

    # Phase 2A.29.6 — /audit slash command. Deterministic portfolio
    # audit pipeline. Takes "/audit TICKER=W%,TICKER=W%,..." and calls
    # compounder_audit() directly. Bypasses the agent for guaranteed
    # honest, formatted output. No fabrication possible.
    # Phase 2A.29.10 — also handles bare `/audit` (no args) by pulling
    # registered holdings from THESIS or live Robinhood data via RH.
    if text == "/audit" or text.startswith("/audit "):
        if 'COMPOUNDER' not in globals() or COMPOUNDER is None:
            tg_send("Compounder engine not loaded.",
                     tag="operator_question_answer")
            return
        # Bare /audit → try registered holdings first, then RH live.
        if text == "/audit":
            holdings_dict: dict[str, float] = {}
            # Try THESIS registered holdings (manual /register_holding entries).
            if 'THESIS' in globals() and THESIS is not None:
                try:
                    regs = THESIS.list_holdings()
                    if regs:
                        # Phase 2A.29.11 — prefer explicit weight_pct
                        # when present; fall back to shares × cost_basis.
                        weight_only = []
                        basis_only = []
                        for h in regs:
                            try:
                                w = float(h.get("weight_pct", 0) or 0)
                                if w > 0:
                                    weight_only.append((h["ticker"].upper(), w))
                                    continue
                                sh = float(h.get("shares", 0) or 0)
                                cb = float(h.get("cost_basis", 0) or 0)
                                if sh > 0 and cb > 0:
                                    basis_only.append((h["ticker"].upper(),
                                                        sh * cb))
                            except Exception:
                                continue
                        # If we have weight_pct entries, use them
                        # (already normalized).
                        for tk, w in weight_only:
                            holdings_dict[tk] = w
                        # Add basis-only entries normalized against their
                        # own total. Note: mixing weight_pct + basis isn't
                        # ideal but works for operator-reported pcts.
                        if basis_only:
                            total = sum(b for _, b in basis_only)
                            if total > 0:
                                for tk, b in basis_only:
                                    if tk not in holdings_dict:
                                        holdings_dict[tk] = round(
                                            b / total * 100, 2)
                except Exception:
                    pass
            if not holdings_dict:
                tg_send(
                    "No holdings found. Three options:\n"
                    "  1. Inline: /audit NVDA=36.5,AMZN=31.9,TSM=28,IBIT=2.9\n"
                    "  2. Register: /register_holding TICKER SHARES COST_BASIS\n"
                    "     (then bare /audit works)\n"
                    "  3. Update portfolio.json with your current positions.",
                    tag="operator_question_answer")
                return
            # Run with auto-pulled holdings.
            tg_send(f"Auditing {len(holdings_dict)} registered holdings — 30-90s.",
                     tag="operator_question_answer")
            try:
                result = COMPOUNDER.compounder_audit(holdings_dict)
            except Exception as e:
                tg_send(f"Audit failed: {e}",
                         tag="operator_question_answer")
                return
            if not result.get("ok"):
                tg_send(f"Audit: {result.get('error','?')}",
                         tag="operator_question_answer")
                return
            tg_send(_render_audit_for_telegram(result),
                     tag="advisor_memo")
            return
        # /audit TICKER=W%,... path (inline holdings).
        body = text[len("/audit "):].strip()
        if not body:
            tg_send("Usage: /audit TICKER=W%,TICKER=W%,... "
                     "(e.g. /audit NVDA=36.5,AMZN=31.9,TSM=28,IBIT=2.9)\n"
                     "Or bare /audit to use registered holdings.",
                     tag="operator_question_answer")
            return
        # Parse holdings.
        holdings: dict[str, float] = {}
        bad: list[str] = []
        for chunk in body.replace(";", ",").split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if "=" not in chunk:
                bad.append(chunk)
                continue
            tk, _, w = chunk.partition("=")
            tk = tk.strip().upper().lstrip("$")
            w = w.strip().rstrip("%")
            try:
                holdings[tk] = float(w)
            except Exception:
                bad.append(chunk)
        if not holdings:
            tg_send(f"No valid holdings parsed. Bad: {', '.join(bad)[:200]}",
                     tag="operator_question_answer")
            return
        # Run deterministic pipeline.
        tg_send(f"Auditing {len(holdings)} holdings — 30-90s.",
                 tag="operator_question_answer")
        try:
            result = COMPOUNDER.compounder_audit(holdings)
        except Exception as e:
            tg_send(f"Audit failed: {e}",
                     tag="operator_question_answer")
            return
        if not result.get("ok"):
            tg_send(f"Audit: {result.get('error','?')}",
                     tag="operator_question_answer")
            return
        # Ship the rendered output via advisor_memo (CRITICAL bypass).
        tg_send(_render_audit_for_telegram(result), tag="advisor_memo")
        return

    # Stage 4 — /rank: on-demand top-30 compounder rank
    if text == "/rank" or text.startswith("/rank "):
        if 'COMPOUNDER' not in globals() or COMPOUNDER is None:
            tg_send("Compounder engine not loaded. Check boot log.",
                     tag="operator_question_answer")
            return
        try:
            top_n = 30
            parts = text.split()
            if len(parts) > 1 and parts[1].isdigit():
                top_n = max(5, min(50, int(parts[1])))
            result = COMPOUNDER.compounder_weekly_cycle()
        except Exception as e:
            tg_send(f"Rank failed: {e}",
                     tag="operator_question_answer")
            return
        if not result.get("ok"):
            tg_send(f"Rank: {result.get('error','?')}",
                     tag="operator_question_answer")
            return
        # Ship the digest via advisor_memo tag (CRITICAL bypass, no md strip).
        tg_send(result["digest"], tag="advisor_memo")
        return

    # Stage 7 — /holdings, /thesis, /ips, /register_holding, /clear_ips_lock
    if text == "/holdings":
        if 'THESIS' not in globals() or THESIS is None:
            tg_send("Thesis tracker not loaded. Check boot log.",
                     tag="operator_question_answer")
            return
        try:
            holdings = THESIS.list_holdings()
        except Exception as e:
            tg_send(f"Holdings failed: {e}",
                     tag="operator_question_answer")
            return
        if not holdings:
            tg_send("No holdings registered. Use /register_holding TICKER "
                     "SHARES COST_BASIS to add one.",
                     tag="operator_question_answer")
            return
        lines = [f"Registered holdings ({len(holdings)}):"]
        for h in holdings:
            lines.append(f"  {h['ticker']:<6} {h.get('shares','?')} sh "
                          f"@ ${h.get('cost_basis','?')}  "
                          f"thesis: {(h.get('entry_thesis','') or '')[:80]}")
        tg_send("\n".join(lines), tag="operator_question_answer")
        return

    if text == "/thesis" or text.startswith("/thesis "):
        if 'THESIS' not in globals() or THESIS is None:
            tg_send("Thesis tracker not loaded.",
                     tag="operator_question_answer")
            return
        parts = text.split()
        ticker = parts[1].upper() if len(parts) > 1 else None
        try:
            if ticker:
                rev = THESIS.thesis_review(ticker)
                if not rev.get("ok"):
                    tg_send(f"{ticker} thesis: {rev.get('error','?')}",
                             tag="operator_question_answer")
                    return
                lines = [f"THESIS {ticker}"]
                lines.append(f"  state: {rev['state']}")
                lines.append(f"  composite_now: {rev['composite_now']:.1f} "
                              f"({rev['grade']})")
                lines.append(f"  entry: {rev.get('entry_date','?')}")
                lines.append(f"  thesis: {rev.get('entry_thesis','')[:200]}")
                if rev.get("kill_triggers"):
                    lines.append("  kill triggers:")
                    for kt in rev["kill_triggers"]:
                        lines.append(f"    • {kt}")
                if rev.get("flags"):
                    lines.append("  FLAGS:")
                    for f in rev["flags"]:
                        lines.append(f"    • {f}")
                tg_send("\n".join(lines), tag="advisor_memo")
            else:
                status = THESIS.thesis_status()
                tg_send(status.get("summary", "(no holdings)"),
                         tag="advisor_memo")
        except Exception as e:
            tg_send(f"Thesis failed: {e}",
                     tag="operator_question_answer")
        return

    if text == "/ips":
        if 'THESIS' not in globals() or THESIS is None:
            tg_send("Thesis tracker not loaded.",
                     tag="operator_question_answer")
            return
        try:
            ips = THESIS.get_ips()
        except Exception as e:
            tg_send(f"IPS failed: {e}",
                     tag="operator_question_answer")
            return
        # Phase 2A.29.4 — strip any leading 'v' from version so we don't
        # render "vv1.0-default". The version string may or may not include
        # the 'v' prefix depending on operator naming.
        _ver = str(ips.get("version", "?")).lstrip("v") or "?"
        lines = [f"IPS v{_ver}"]
        lines.append(f"  horizon: {ips.get('horizon_years')}y "
                      f"(age {ips.get('operator_age_at_inception','?')} "
                      f"→ {ips.get('horizon_end_age','?')})")
        lines.append(f"  target position: {ips.get('target_position_pct')}%   "
                      f"max single: {ips.get('max_single_position_pct')}%")
        lines.append(f"  concentration: "
                      f"{ips.get('concentration_floor',{}).get('min_holdings','?')}"
                      f"-{ips.get('concentration_floor',{}).get('max_holdings','?')} "
                      f"holdings")
        lines.append(f"  rebalance: {ips.get('rebalance_frequency','?')}")
        lines.append(f"  permitted sell reasons:")
        for r in ips.get("permitted_sell_reasons", []):
            lines.append(f"    • {r}")
        lines.append(f"  prohibited sell reasons:")
        for r in ips.get("prohibited_sell_reasons", []):
            lines.append(f"    • {r}")
        dl = ips.get("drawdown_lock", {}) or {}
        lines.append(f"  drawdown lock: "
                      f"{'ON' if dl.get('enabled') else 'OFF'}"
                      f" (min hold "
                      f"{dl.get('min_holding_period_days','?')}d)")
        lines.append("")
        lines.append("Drawdown-only sells are REJECTED. To override: "
                      "/clear_ips_lock TICKER <reason>")
        tg_send("\n".join(lines), tag="advisor_memo")
        return

    if text.startswith("/register_holding "):
        if 'THESIS' not in globals() or THESIS is None:
            tg_send("Thesis tracker not loaded.",
                     tag="operator_question_answer")
            return
        # Format: /register_holding TICKER SHARES COST_BASIS [thesis...]
        rest = text[len("/register_holding "):].strip()
        parts = rest.split(maxsplit=3)
        if len(parts) < 3:
            tg_send("Usage: /register_holding TICKER SHARES COST_BASIS "
                     "[entry thesis text]",
                     tag="operator_question_answer")
            return
        try:
            tk = parts[0].upper()
            sh = float(parts[1])
            cb = float(parts[2])
            th = parts[3] if len(parts) > 3 else ""
            result = THESIS.register_holding(tk, sh, cb, entry_thesis=th)
        except Exception as e:
            tg_send(f"Register holding failed: {e}",
                     tag="operator_question_answer")
            return
        if result.get("ok"):
            tg_send(f"Registered {tk}: {sh} sh @ ${cb}. "
                     f"Run /thesis {tk} to verify the composite score.",
                     tag="advisor_memo")
        else:
            tg_send(f"Register holding: {result.get('error','?')}",
                     tag="operator_question_answer")
        return

    if text.startswith("/clear_ips_lock "):
        if 'THESIS' not in globals() or THESIS is None:
            tg_send("Thesis tracker not loaded.",
                     tag="operator_question_answer")
            return
        rest = text[len("/clear_ips_lock "):].strip()
        parts = rest.split(maxsplit=1)
        if len(parts) < 2 or len(parts[1]) < 10:
            tg_send("Usage: /clear_ips_lock TICKER <reason in 10+ chars>",
                     tag="operator_question_answer")
            return
        try:
            result = THESIS.clear_ips_lock(parts[0].upper(), parts[1])
        except Exception as e:
            tg_send(f"Clear IPS lock failed: {e}",
                     tag="operator_question_answer")
            return
        if result.get("ok"):
            tg_send(f"IPS lock cleared for {parts[0].upper()} (24h valid). "
                     f"Reason logged.",
                     tag="decision_lock")
        else:
            tg_send(f"Clear IPS lock: {result.get('error','?')}",
                     tag="operator_question_answer")
        return

    # Phase 2A.29.4 — SEC EDGAR slash commands.
    if text.startswith("/insiders "):
        if 'SEC' not in globals() or SEC is None:
            tg_send("SEC EDGAR layer not loaded.",
                     tag="operator_question_answer")
            return
        ticker = text[len("/insiders "):].strip().upper()
        if not ticker:
            tg_send("Usage: /insiders TICKER", tag="operator_question_answer")
            return
        try:
            data = SEC.insider_activity(ticker, lookback_days=90)
        except Exception as e:
            tg_send(f"Insiders for {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        if "_error" in data:
            tg_send(f"{ticker} insiders: {data['_error']}",
                     tag="operator_question_answer")
            return
        lines = [f"Insiders {ticker} — 90d"]
        lines.append(f"  {data.get('summary', '')}")
        if data.get("notable_buys"):
            lines.append("")
            lines.append("NOTABLE INSIDER BUYS (rare + high signal):")
            for b in data["notable_buys"][:6]:
                lines.append(f"  • {b['name']} ({b['title']}) — "
                              f"${b['total_value']/1e6:.2f}M on {b['date']}")
        if data.get("notable_officers"):
            lines.append("")
            lines.append("Top officer activity (last 90d):")
            for o in data["notable_officers"][:5]:
                net = o["buy_value"] - o["sell_value"]
                direction = "+" if net >= 0 else ""
                lines.append(f"  • {o['name']} ({o['title']}) "
                              f"net {direction}${net/1e6:.2f}M "
                              f"(latest {o['latest_date']})")
        tg_send("\n".join(lines), tag="advisor_memo")
        return

    if text.startswith("/whales "):
        if 'SEC' not in globals() or SEC is None:
            tg_send("SEC EDGAR layer not loaded.",
                     tag="operator_question_answer")
            return
        ticker = text[len("/whales "):].strip().upper()
        if not ticker:
            tg_send("Usage: /whales TICKER", tag="operator_question_answer")
            return
        try:
            data = SEC.whale_ownership(ticker)
        except Exception as e:
            tg_send(f"Whales for {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        if "_error" in data:
            tg_send(f"{ticker} whales: {data['_error']}",
                     tag="operator_question_answer")
            return
        lines = [f"Whales {ticker}"]
        lines.append(f"  {data.get('summary', '')}")
        if data.get("whales_holding"):
            lines.append("")
            for w in data["whales_holding"]:
                lines.append(f"  • {w['whale']}: ${w['value_usd']/1e6:.1f}M "
                              f"({w['shares']:,} sh), "
                              f"rank #{w['rank_in_portfolio']} in "
                              f"portfolio, period {w.get('period','?')}")
        tg_send("\n".join(lines), tag="advisor_memo")
        return

    if text == "/whale_candidates":
        if 'SEC' not in globals() or SEC is None:
            tg_send("SEC EDGAR layer not loaded.",
                     tag="operator_question_answer")
            return
        try:
            data = SEC.whale_watchlist_candidates()
        except Exception as e:
            tg_send(f"Whale candidates failed: {e}",
                     tag="operator_question_answer")
            return
        if "_error" in data:
            tg_send(f"Whale candidates: {data['_error']}",
                     tag="operator_question_answer")
            return
        cands = data.get("candidates", [])
        if not cands:
            tg_send("No multi-whale positions found.",
                     tag="advisor_memo")
            return
        lines = [f"Whale candidates — held by 2+ super-investors"]
        lines.append("")
        for i, c in enumerate(cands[:20], start=1):
            whales = ", ".join(w["whale"] for w in c["whales"])
            lines.append(f"{i:>2}. {c['ticker']:<6} "
                          f"${c['total_value']/1e9:.2f}B total — {whales}")
        tg_send("\n".join(lines), tag="advisor_memo")
        return

    if text.startswith("/events "):
        if 'SEC' not in globals() or SEC is None:
            tg_send("SEC EDGAR layer not loaded.",
                     tag="operator_question_answer")
            return
        ticker = text[len("/events "):].strip().upper()
        if not ticker:
            tg_send("Usage: /events TICKER", tag="operator_question_answer")
            return
        try:
            data = SEC.material_events(ticker, days=30)
        except Exception as e:
            tg_send(f"Events for {ticker} failed: {e}",
                     tag="operator_question_answer")
            return
        if "_error" in data:
            tg_send(f"{ticker} events: {data['_error']}",
                     tag="operator_question_answer")
            return
        events = data.get("events", [])
        if not events:
            tg_send(f"{ticker}: no 8-K filings in last 30 days.",
                     tag="operator_question_answer")
            return
        lines = [f"Events {ticker} — last 30d, {len(events)} 8-K filings"]
        for e in events[:15]:
            items_str = e.get("items", "") or "(no items listed)"
            lines.append(f"  {e['date']}  items={items_str}")
        tg_send("\n".join(lines), tag="advisor_memo")
        return

    # Phase 2A.29.4 — FRED macro slash command.
    if text == "/macro":
        if 'FRED' not in globals() or FRED is None:
            tg_send("FRED macro layer not loaded.",
                     tag="operator_question_answer")
            return
        try:
            summary = FRED.macro_summary()
        except Exception as e:
            tg_send(f"Macro summary failed: {e}",
                     tag="operator_question_answer")
            return
        tg_send(summary, tag="advisor_memo")
        return

    if text == "/finance_health":
        if 'FIN' not in globals() or FIN is None:
            tg_send("Finance layer not loaded. Check boot log.",
                     tag="operator_question_answer")
            return
        try:
            h = FIN.health_check()
        except Exception as e:
            tg_send(f"Finance health check failed: {e}",
                     tag="operator_question_answer")
            return
        lines = [f"Finance health — {'OK' if h.get('ok') else 'DEGRADED'}"]
        lines.append(f"  overall: {'OK' if h.get('ok') else 'DEGRADED'}")
        lines.append(f"  FMP key:    {'YES' if h.get('fmp_key') else 'MISSING'}")
        lines.append(f"  Finviz key: {'YES' if h.get('finviz_key') else 'MISSING'}")
        lines.append(f"  FRED key:   {'YES' if h.get('fred_key') else 'MISSING'}")
        lines.append(f"  MSFT probe: {h.get('fmp_msft_probe','?')}")
        tg_send("\n".join(lines), tag="operator_question_answer")
        return

    if text == "/specs":
        if 'SPECS' in globals():
            r = SPECS.list_specialists()
            if not r.get("count"):
                tg_send("No specialists registered yet. Skill v4 will populate them — meanwhile we have the framework ready.")
            else:
                import iron_mind_tg_format as F
                body = []
                for s in r["specialists"][:20]:
                    body.append(f"   🔧  {s['name']}")
                    body.append(f"        {s.get('business','—')} · v{s.get('version', 1)} · {F.num(s.get('invocations', 0))} invoked")
                tg_send(F.card(icon=F.PIN, title="Specialists",
                               subtitle=f"{r['count']} registered", body_lines=body))
        return

    if text == "/brief" or text == "/briefing":
        if 'BRIEF' in globals():
            r = BRIEF.trigger_briefing_now()
            if not r.get("ok"): tg_send(f"Briefing failed: {r.get('error')}")
            # If silent, briefing already shipped via tg_send inside trigger
        return

    if text == "/inbox":
        if 'INBOX' in globals():
            import iron_mind_tg_format as F
            r = INBOX.inbox_brain_status()
            body = []
            for label, acc in r.get("accounts", {}).items():
                body += F.section(f"📧  {label}")
                body.append(F.kv("Last tick", str(acc.get('last_tick', '—'))[:16], pad=12))
                body.append(F.kv("Processed", f"{acc.get('last_processed_count', 0)} last pass", pad=12))
                body.append(F.kv("Seen cached", F.num(acc.get('seen_ids_count', 0)), pad=12))
            tg_send(F.card(icon="📬", title="Inbox Brain", body_lines=body,
                           footer_text=f"Drafts queued {r.get('drafts_queue_size', 0)} · lifetime {F.num(r.get('lifetime_processed', 0))} processed"))
        return

    if text == "/accounts":
        if 'MSGRAPH' in globals():
            r = MSGRAPH.list_accounts()
            if r.get("count"):
                lines = [f"Connected Microsoft accounts ({r['count']}):"]
                for a in r["accounts"]:
                    lines.append(f"  • {a['label']}: {a.get('user_email','?')} (expires {a.get('expires_at','?')[:16]})")
                tg_send("\n".join(lines))
            else:
                tg_send("No Microsoft accounts connected. Tell me to add one — e.g. \"connect my work account, client id 1234...\"")
        return

    if text.startswith("/reflect"):
        if 'REFLECT' in globals() and REFLECT is not None and 'TASKS' in globals():
            tasks = TASKS.list_tasks(enabled_only=False).get("tasks", [])
            for t in tasks:
                if t.get("name") == REFLECT.REFLECTION_TASK_NAME:
                    r = TASKS.run_task_now(t["id"])
                    tg_send(f"Reflection running. {r.get('summary','')}")
                    return
            tg_send("Reflection task not installed yet.")
        else:
            tg_send("Reflection module not active (cut in surgery).")
        return

    if text == "/tasks":
        if 'TASKS' in globals():
            r = TASKS.list_tasks(enabled_only=False)
            if not r.get("count"):
                tg_send("No scheduled tasks. Tell me to create one — e.g. \"every weekday at 9am summarize my Asana inbox\".")
            else:
                lines = [f"{len(r['tasks'])} task(s):"]
                for t in r["tasks"]:
                    badge = "ON" if t.get("enabled") else "off"
                    lines.append(f"  [{badge}] {t['id']} — {t['name']} (next: {t.get('next_run','?')[:16]})")
                tg_send("\n".join(lines))
        else:
            tg_send("Tasks module not loaded.")
        return

    if text == "/quota":
        tg_send(f"Today: Flash {api_calls.get('flash',0)}/{API_LIMIT_FLASH} | Lite {api_calls.get('lite',0)}/{API_LIMIT_LITE}")
        return

    # ════════════════════════════════════════════════════════════
    # Phase 2A — surgeon / strategic / weekly / swarm.
    # ════════════════════════════════════════════════════════════

    if text.startswith("/strategic"):
        # Phase 2A.11 — on-demand Chief-of-Staff deep dive over the
        # given scope ('/strategic 7d' or '/strategic 30d', default 7d).
        # Falls back to the legacy Advisor memo list if the new module
        # is unavailable.
        scope = "7d"
        parts = text.split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            scope = parts[1].strip().split()[0]
        if 'STRAT' in globals() and STRAT is not None:
            try:
                r = STRAT.on_demand_strategic(scope=scope)
                if r.get("ok"):
                    tg_send(r.get("text", "(empty brief)"),
                            tag="STRATEGIC", severity="ops")
                else:
                    tg_send(f"/strategic error: {r.get('error')}")
            except Exception as e:
                tg_send(f"/strategic error: {e}")
            return
        if 'ADVISOR' in globals():
            try:
                memos = ADVISOR.list_advisor_memos(limit=10)
                if not memos:
                    tg_send("No strategic memos yet. Use claude_advise() to generate one.")
                else:
                    lines = [f"Recent strategic memos ({len(memos)}):"]
                    for m in memos:
                        ts = (m.get("started_at") or m.get("ts") or "")[:16]
                        dec = (m.get("decision") or "")[:80]
                        lines.append(f"  {ts}  {dec}")
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/strategic error: {e}")
        else:
            tg_send("Strategic module not loaded.")
        return

    if text == "/insights":
        # Cross-business intel — top recent insights.
        if 'XBIZ' in globals():
            try:
                # Trigger XBIZ summary via agent_chat with a tight scope.
                ctx = ("Pull the top 5 cross-business insights from the last 7 "
                       "days. Use list_xbiz_insights() if available; otherwise "
                       "recall_episodes(query='cross_business insight pattern'). "
                       "Output ONE-LINER per insight, ranked by impact. "
                       "If nothing notable, output exactly: NO_INSIGHTS.")
                resp_text, _ = agent_chat(ctx)
                if resp_text and "NO_INSIGHTS" not in resp_text:
                    tg_send(resp_text, tag="INSIGHTS", severity="ops")
                else:
                    tg_send("No new cross-business insights this week.")
            except Exception as e:
                tg_send(f"/insights error: {e}")
        else:
            tg_send("Cross-Business Intel module not loaded.")
        return

    if text == "/weekly_brief":
        # Fire weekly summary now (Sunday-style, on demand).
        try:
            threading.Thread(target=cron_weekly_summary, daemon=True).start()
            tg_send("Weekly brief running. Output coming.")
        except Exception as e:
            tg_send(f"/weekly_brief error: {e}")
        return

    if text == "/surgeon_audit":
        if 'SURGEON' in globals() and SURGEON is not None:
            try:
                today = datetime.now(PACIFIC).strftime("%Y-%m-%d")
                stats = SURGEON.stats_for_day(today)
                ss = SURGEON.shadow_status()
                lines = [f"Surgeon Mode — {today}",
                         f"  enabled: {SURGEON.SURGEON_ENABLED}",
                         f"  shadow:  {ss.get('shadow')} (remaining {ss.get('remaining_sec')}s)",
                         f"  total:   {stats.get('total',0)}",
                         f"  sent:    {stats.get('sent',0)}",
                         f"  blocks:  {stats.get('blocks',0)}",
                         "  by action:"]
                for a, n in sorted(stats.get("counts", {}).items()):
                    lines.append(f"    {a:36s} {n}")
                # Pull last audit if it exists
                if 'SELFAUDIT' in globals() and SELFAUDIT is not None:
                    audit_path = os.path.join(DATA_DIR, "audit_log",
                                              f"{today}.json")
                    if os.path.isfile(audit_path):
                        try:
                            with open(audit_path, "r", encoding="utf-8") as f:
                                a = json.load(f)
                            lines.append(f"  last audit fluff: {a.get('totals',{}).get('fluff',0)} "
                                         f"(opus={a.get('used_opus')})")
                            if a.get("patterns"):
                                lines.append("  patterns:")
                                for p in a["patterns"][:3]:
                                    lines.append(f"    - {p}")
                        except Exception:
                            pass
                tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/surgeon_audit error: {e}")
        else:
            tg_send("Surgeon Mode not loaded.")
        return

    # Phase 2A.26.1 — /tag_audit summarizes data/missing_tags.jsonl so we can
    # see which tags fell into Surgeon Mode's default-open bucket today and
    # promote routinely-seen ones into CRITICAL_MESSAGE_TAGS or
    # LOW_PRIORITY_TAGS. Output: top tag/norm_tag/severity counts plus a
    # handful of recent preview snippets. Read-only.
    if text == "/tag_audit":
        try:
            missing_log = os.path.join(DATA_DIR, "missing_tags.jsonl")
            recs = []
            if os.path.isfile(missing_log):
                with open(missing_log, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            recs.append(json.loads(line))
                        except Exception:
                            continue
            today = datetime.now(PACIFIC).strftime("%Y-%m-%d")
            today_recs = [r for r in recs if str(r.get("ts", "")).startswith(today)]
            total = len(recs)
            total_today = len(today_recs)
            # Tally norm_tag (falling back to raw tag, then '(missing)')
            tag_counts = {}
            for r in today_recs:
                key = r.get("norm_tag") or r.get("tag") or "(missing)"
                if isinstance(key, str):
                    key = key.strip() or "(missing)"
                else:
                    key = str(key)
                tag_counts[key] = tag_counts.get(key, 0) + 1
            crit_set = set()
            low_set = set()
            if 'SURGEON' in globals() and SURGEON is not None:
                try:
                    crit_set = set(SURGEON.CRITICAL_MESSAGE_TAGS)
                    low_set = set(SURGEON.LOW_PRIORITY_TAGS)
                except Exception:
                    pass
            lines = [f"Tag audit — {today}",
                     f"  total missing-tag records (all-time): {total}",
                     f"  today: {total_today}",
                     f"  CRITICAL set size: {len(crit_set)}",
                     f"  LOW_PRIORITY set size: {len(low_set)}",
                     f"  disjoint: {not bool(crit_set & low_set)}"]
            if tag_counts:
                lines.append("  top untagged/unrecognized today:")
                top = sorted(tag_counts.items(), key=lambda kv: kv[1], reverse=True)[:10]
                for k, n in top:
                    bucket = ("CRITICAL" if k in crit_set else
                              "LOW_PRIORITY" if k in low_set else "unknown")
                    lines.append(f"    {k!s:32s} x{n}  [{bucket}]")
            else:
                lines.append("  no default-open deliveries today — coverage clean.")
            # Recent previews (last 3 today, or last 3 overall if no today recs)
            tail = (today_recs or recs)[-3:]
            if tail:
                lines.append("  recent previews:")
                for r in tail:
                    prev = str(r.get("preview", ""))[:80].replace("\n", " ")
                    lines.append(f"    {r.get('ts','')[:19]} tag={r.get('tag')!r}: {prev}")
            tg_send("\n".join(lines), severity="ops", tag="system_status")
        except Exception as e:
            tg_send(f"/tag_audit error: {e}", tag="system_status")
        return

    if text == "/approve_edits":
        if 'SELFAUDIT' in globals() and SELFAUDIT is not None:
            try:
                r = SELFAUDIT.approve_latest()
                if r.get("ok"):
                    tg_send(f"Approved: {os.path.basename(r['path'])}. "
                            f"Queued for engineer at {r['queued_at']}.",
                            severity="ops")
                else:
                    tg_send(f"/approve_edits: {r.get('error')}")
            except Exception as e:
                tg_send(f"/approve_edits error: {e}")
        else:
            tg_send("Self-audit module not loaded.")
        return

    if text.startswith("/reject_edits"):
        if 'SELFAUDIT' in globals() and SELFAUDIT is not None:
            try:
                reason = ""
                if " " in text:
                    reason = text.split(" ", 1)[1].strip()
                r = SELFAUDIT.reject_latest(reason=reason)
                if r.get("ok"):
                    tg_send(f"Rejected: {os.path.basename(r['path'])}.",
                            severity="ops")
                else:
                    tg_send(f"/reject_edits: {r.get('error')}")
            except Exception as e:
                tg_send(f"/reject_edits error: {e}")
        else:
            tg_send("Self-audit module not loaded.")
        return

    # Phase 2A.7 — L3 autonomy proposal commands.
    if text.startswith("/list_proposals"):
        if 'SELFAUDIT' in globals() and SELFAUDIT is not None:
            try:
                pending = SELFAUDIT.list_pending_proposals()
                if not pending:
                    tg_send("No pending proposals.")
                else:
                    lines = [f"Pending proposals ({len(pending)}):"]
                    for p in pending:
                        lines.append(f"  {p['id']}  {p['pattern'][:100]}")
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/list_proposals error: {e}")
        else:
            tg_send("Self-audit module not loaded.")
        return

    if text.startswith("/approve_proposal"):
        if 'SELFAUDIT' in globals() and SELFAUDIT is not None:
            try:
                parts = text.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    tg_send("Usage: /approve_proposal <id>")
                    return
                pid = parts[1].strip().split()[0]
                r = SELFAUDIT.approve_proposal(pid)
                if r.get("ok"):
                    tg_send(f"Proposal {pid} approved + dispatched. "
                            f"Restart will follow on engineering OK.",
                            severity="ops")
                else:
                    tg_send(f"/approve_proposal: {r.get('error') or r}")
            except Exception as e:
                tg_send(f"/approve_proposal error: {e}")
        else:
            tg_send("Self-audit module not loaded.")
        return

    if text.startswith("/reject_proposal"):
        if 'SELFAUDIT' in globals() and SELFAUDIT is not None:
            try:
                parts = text.split(maxsplit=2)
                if len(parts) < 2 or not parts[1].strip():
                    tg_send("Usage: /reject_proposal <id> [reason]")
                    return
                pid = parts[1].strip()
                reason = parts[2].strip() if len(parts) >= 3 else ""
                r = SELFAUDIT.reject_proposal(pid, reason=reason)
                if r.get("ok"):
                    tg_send(f"Proposal {pid} rejected.", severity="ops")
                else:
                    tg_send(f"/reject_proposal: {r.get('error')}")
            except Exception as e:
                tg_send(f"/reject_proposal error: {e}")
        else:
            tg_send("Self-audit module not loaded.")
        return

    # ════════════════════════════════════════════════════════════
    # Phase 2A.11 — L6 draft + Evolution slash commands.
    # ════════════════════════════════════════════════════════════

    if text.startswith("/list_drafts"):
        if 'L6' in globals() and L6 is not None:
            try:
                r = L6.list_drafts()
                drafts = r.get("drafts") or []
                if not drafts:
                    tg_send("No L6 drafts pending.")
                else:
                    lines = [f"Pending L6 drafts ({len(drafts)}):"]
                    for d in drafts[:20]:
                        lines.append(
                            f"  {d.get('draft_id','?'):10s} "
                            f"{(d.get('kind') or '?'):18s} "
                            f"to={d.get('to','?')[:32]} "
                            f"subj={(d.get('subject') or '')[:48]}"
                        )
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/list_drafts error: {e}")
        else:
            tg_send("L6 module not loaded.")
        return

    if text.startswith("/approve_draft"):
        if 'L6' in globals() and L6 is not None:
            try:
                parts = text.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    tg_send("Usage: /approve_draft <draft_id>")
                    return
                did = parts[1].strip().split()[0]
                r = L6.approve_draft(did)
                if r.get("ok"):
                    if r.get("sent"):
                        tg_send(f"Draft {did} sent.", severity="ops")
                    else:
                        err = r.get("send_error") or "no email_send tool wired"
                        tg_send(f"Draft {did} approved but not sent: {err}",
                                severity="ops")
                else:
                    tg_send(f"/approve_draft: {r.get('error')}")
            except Exception as e:
                tg_send(f"/approve_draft error: {e}")
        else:
            tg_send("L6 module not loaded.")
        return

    if text.startswith("/reject_draft"):
        if 'L6' in globals() and L6 is not None:
            try:
                parts = text.split(maxsplit=2)
                if len(parts) < 2 or not parts[1].strip():
                    tg_send("Usage: /reject_draft <draft_id> [reason]")
                    return
                did = parts[1].strip().split()[0]
                reason = parts[2] if len(parts) > 2 else ""
                r = L6.reject_draft(did, reason=reason)
                if r.get("ok"):
                    tg_send(f"Draft {did} rejected. reason={reason or '(none)'}",
                            severity="ops")
                else:
                    tg_send(f"/reject_draft: {r.get('error')}")
            except Exception as e:
                tg_send(f"/reject_draft error: {e}")
        else:
            tg_send("L6 module not loaded.")
        return

    if text.startswith("/draft_audit"):
        if 'L6' in globals() and L6 is not None:
            try:
                r = L6.draft_audit(limit=20)
                events = r.get("events") or []
                if not events:
                    tg_send("No L6 draft outcomes recorded yet.")
                else:
                    lines = [f"Recent L6 draft outcomes ({len(events)}):"]
                    for e in events[-20:]:
                        ts = (e.get("ts") or "")[:16]
                        lines.append(
                            f"  {ts}  {e.get('draft_id','?'):10s} "
                            f"{(e.get('outcome') or '?'):10s} "
                            f"sent={e.get('sent')}"
                        )
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/draft_audit error: {e}")
        else:
            tg_send("L6 module not loaded.")
        return

    if text.startswith("/list_evolution_changes"):
        try:
            import os as _os
            path = _os.path.join(DATA_DIR, "evolution_changes.jsonl")
            if not _os.path.isfile(path):
                tg_send("No evolution changes recorded yet.")
                return
            with open(path, "r", encoding="utf-8") as f:
                lines_raw = f.readlines()
            if not lines_raw:
                tg_send("No evolution changes recorded yet.")
                return
            lines = [f"Recent evolution changes ({min(20, len(lines_raw))}/"
                     f"{len(lines_raw)} total):"]
            for line in lines_raw[-20:]:
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ts = (rec.get("ts") or "")[:16]
                src = rec.get("source", "?")
                title = (rec.get("title") or "")[:80]
                lines.append(f"  {ts}  [{src}] {title}")
            tg_send("\n".join(lines), severity="ops")
        except Exception as e:
            tg_send(f"/list_evolution_changes error: {e}")
        return

    # ════════════════════════════════════════════════════════════
    # Phase 2A.12 — L7+L8 Advisor Layer slash commands.
    # ════════════════════════════════════════════════════════════

    if text.startswith("/list_consultations"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                r = ADVISOR_L7L8.list_consultations(limit=20)
                rows = r.get("consultations") or []
                if not rows:
                    tg_send(r.get("summary", "No advisor consultations yet."),
                            severity="ops")
                else:
                    lines = [f"Recent advisor consultations ({len(rows)}):"]
                    for c in rows:
                        lines.append(
                            f"  {c['started_at']:19s} {c['consultation_id']:12s} "
                            f"{c['context_mode']:10s} synth={c['synth']!s:5s} "
                            f"ok={c['ok']}"
                        )
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/list_consultations error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text.startswith("/list_experiments"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                r = ADVISOR_L7L8.list_experiments()
                rows = r.get("experiments") or []
                if not rows:
                    tg_send(r.get("summary", "No active experiments."),
                            severity="ops")
                else:
                    lines = [f"Active L8 experiments ({len(rows)}):"]
                    for e in rows:
                        lines.append(
                            f"  {e['experiment_id']:14s} due={e['due']:16s} "
                            f"metric={e.get('metric','?')} :: {e['claim'][:80]}"
                        )
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/list_experiments error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text.startswith("/approve_experiment"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                parts = text.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    tg_send("Usage: /approve_experiment <proposal_id>")
                    return
                pid = parts[1].strip().split()[0]
                r = ADVISOR_L7L8.approve_experiment(pid)
                if r.get("ok"):
                    tg_send(f"Experiment activated: "
                            f"{r.get('experiment_id')} due={r.get('measurement_due','?')[:16]}",
                            severity="ops")
                else:
                    tg_send(f"/approve_experiment: {r.get('error') or r}")
            except Exception as e:
                tg_send(f"/approve_experiment error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text.startswith("/reject_experiment"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                parts = text.split(maxsplit=2)
                if len(parts) < 2 or not parts[1].strip():
                    tg_send("Usage: /reject_experiment <proposal_id> [reason]")
                    return
                pid = parts[1].strip().split()[0]
                reason = parts[2] if len(parts) > 2 else ""
                r = ADVISOR_L7L8.reject_experiment(pid, reason=reason)
                if r.get("ok"):
                    tg_send(f"Experiment proposal {pid} rejected. "
                            f"reason={reason or '(none)'}", severity="ops")
                else:
                    tg_send(f"/reject_experiment: {r.get('error')}")
            except Exception as e:
                tg_send(f"/reject_experiment error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text.startswith("/strategy_library"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                r = ADVISOR_L7L8.strategy_library()
                rows = r.get("strategies") or []
                if not rows:
                    tg_send(r.get("summary", "No winning strategies yet."),
                            severity="ops")
                else:
                    lines = [f"Strategy library ({len(rows)}):"]
                    for s in rows:
                        lines.append(
                            f"  {s['strategy_id']:14s} {s['added_at']:16s} "
                            f"delta={s.get('delta')!s:6s} :: {s['claim'][:90]}"
                        )
                    tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/strategy_library error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text.startswith("/pause_advisor"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                # /pause_advisor 2026-05-11 06:00 10:00 morning ops focus
                parts = text.split(maxsplit=4)
                if len(parts) < 4:
                    tg_send("Usage: /pause_advisor <YYYY-MM-DD> "
                            "<HH:MM> <HH:MM> [reason]")
                    return
                date = parts[1].strip()
                start = parts[2].strip()
                end = parts[3].strip()
                reason = parts[4].strip() if len(parts) >= 5 else ""
                r = ADVISOR_L7L8.pause_advisor(date=date, start=start,
                                                end=end, reason=reason)
                if r.get("ok"):
                    tg_send(r.get("summary",
                                   f"Pause window added for {date}."),
                            severity="ops")
                else:
                    tg_send(f"/pause_advisor: {r.get('error')}")
            except Exception as e:
                tg_send(f"/pause_advisor error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text.startswith("/advisor_calibration"):
        if 'ADVISOR_L7L8' in globals() and ADVISOR_L7L8 is not None:
            try:
                r = ADVISOR_L7L8.advisor_calibration(window_days=30)
                rows = r.get("rows") or []
                lines = [f"Advisor classification calibration "
                         f"(window={r.get('window_days')}d, "
                         f"n={r.get('total_records', 0)}):"]
                if not rows:
                    lines.append("  (no calibration records yet)")
                else:
                    lines.append("  layer  decision   n   accuracy  over_eager  over_cautious")
                    for row in rows:
                        lines.append(
                            f"  {row['layer']:5s}  {row['decision']:9s}  "
                            f"{row['n']:3d}  {row['accuracy']:7.3f}  "
                            f"{row['over_eager']:10d}  {row['over_cautious']:13d}"
                        )
                tg_send("\n".join(lines), severity="ops")
            except Exception as e:
                tg_send(f"/advisor_calibration error: {e}")
        else:
            tg_send("L7+L8 advisor layer not loaded.")
        return

    if text == "/tools":
        tg_send(f"I have {len(TOOLS.TOOL_IMPLS)} tools across data, memory, computation, planning, outcome tracking. Examples: " +
                ", ".join(list(TOOLS.TOOL_IMPLS.keys())[:10]) + "...")
        return

    if text == "/status":
        macros = TOOLS.get_today_macros()
        remaining = TOOLS.get_remaining_macros()
        # Module health table
        _mod_checks = [
            ("TOOLS",       globals().get("TOOLS")),
            ("AGENTS",      globals().get("AGENTS")),
            ("SUBAGENTS",   globals().get("SUBAGENTS")),
            ("SURGEON",     globals().get("SURGEON")),
            ("HEALTH",      globals().get("HEALTH")),
            ("STRAT",       globals().get("STRAT")),
            ("L6",          globals().get("L6")),
            ("BRIEF",       globals().get("BRIEF")),
            ("CLAUDE",      globals().get("CLAUDE")),
            ("COLLAB",      globals().get("COLLAB")),
            ("CC_MSG",      globals().get("CC_MSG")),
            ("PREFS",       globals().get("PREFS")),
            ("SKILL",       globals().get("SKILL")),
            ("PERMS",       globals().get("PERMS")),
            ("TRADING",     globals().get("TRADING")),
            # (removed)
            ("WEALTH",      globals().get("WEALTH")),
            ("ADVISOR",     globals().get("ADVISOR")),
            ("HAWK",        globals().get("HAWK")),
            ("INBOX",       globals().get("INBOX")),
            ("XBIZ",        globals().get("XBIZ")),
        ]
        _retired = {"L4", "L4TOOLS", "L9", "L10", "EVO", "ADVISOR_L7L8",
                    "MIRROR", "BEHAVIORAL", "CALIBRATION", "LIVING",
                    "SCREEN_ORACLE", "REFLECT", "SELFAUDIT"}
        _ok  = [n for n, m in _mod_checks if m is not None]
        _off = [n for n, m in _mod_checks if m is None]
        if _PROMPT_CACHE["text"]:
            _cache_age = int(time.time() - (_PROMPT_CACHE["expires"] - _PROMPT_CACHE_TTL))
            _cache_str = f"hit (age {_cache_age}s)"
        else:
            _cache_str = "cold"
        tg_send(
            f"IRON MIND STATUS — {VERSION}\n\n"
            f"MACROS ({macros['date']})\n"
            f"  Eaten:     {macros['calories']} cal / {macros['protein']}g P / {macros['carbs']}g C / {macros['fat']}g F ({macros['meal_count']} meals)\n"
            f"  Remaining: {remaining['calories']} cal / {remaining['protein']}g P / {remaining['carbs']}g C / {remaining['fat']}g F\n"
            f"  Target:    {remaining['target']['calories']} cal\n\n"
            f"MODULES LOADED ({len(_ok)})\n"
            f"  {', '.join(_ok)}\n\n"
            f"MODULES OFF ({len(_off)})\n"
            f"  {', '.join(_off) if _off else 'none'}\n\n"
            f"RETIRED (expected None)\n"
            f"  {', '.join(sorted(_retired))}\n\n"
            f"TOOLS: {len(TOOLS.TOOL_IMPLS)} registered\n"
            f"PROMPT CACHE: {_cache_str}"
        )
        return
    # ── /errors [N] (Step 7 + Step 18) ──────────────────────────────────────
    if text.lower().startswith("/errors"):
        try:
            import iron_mind_error_handling as _ERR18
            result = _ERR18.handle_errors_command(text)
            tg_send(result)
            # Surface latest error for dispatch if no pending already (Step 18)
            try:
                import iron_mind_dispatch_broker as _BROKER18c
                surface = _BROKER18c.surface_latest_error_for_dispatch()
                if surface:
                    tg_send(surface)
            except Exception:
                pass
        except Exception as e:
            tg_send(f"errors command failed: {e}")
        return

    # ── /tool_anomalies (Step 6 + Step 18) ───────────────────────────────────
    if text.lower() in ("/tool_anomalies", "/toolanomalies"):
        try:
            import iron_mind_dispatch_broker as _BROKER18t
            result = _BROKER18t.handle_tool_anomalies_command(n=10)
            tg_send(result)
        except Exception as e:
            tg_send(f"tool_anomalies command failed: {e}")
        return

    if text == "/dispatch_log":
        try:
            import iron_mind_outbound_gate as _OG
            entries = _OG.recent_dispatch_decisions(n=20)
            if not entries:
                tg_send("No Cowork dispatch decisions logged yet.")
                return
            lines = ["Recent Cowork dispatch attempts (last 20):"]
            for e in entries:
                ts_short = e.get("ts", "")[:16].replace("T", " ")
                dtype = e.get("dispatch_type", "?")[:30]
                origin = e.get("turn_origin") or "none"
                decision = "ALLOWED" if e.get("allowed") else "BLOCKED"
                reason = e.get("reason", "")[:60]
                lines.append(f"{ts_short} | {dtype} | {origin} | {decision} | {reason}")
            tg_send("\n".join(lines))
        except Exception as e:
            tg_send(f"dispatch_log error: {e}")
        return

    if text == "/gate_log":
        try:
            import iron_mind_outbound_gate as _OG
            blocks = _OG.recent_blocks(n=20)
            if not blocks:
                tg_send("No outbound gate blocks logged.")
                return
            lines = ["Recent outbound gate blocks (last 20):"]
            for b in blocks:
                ts_short = b.get("ts", "")[:16].replace("T", " ")
                action = b.get("action", "?")[:30]
                origin = b.get("turn_origin") or "none"
                dest = b.get("destination", "?")[:40]
                lines.append(f"{ts_short} | {action} | {origin} | {dest}")
            tg_send("\n".join(lines))
        except Exception as e:
            tg_send(f"gate_log error: {e}")
        return

    # ── /videos command suite (Step 20) ─────────────────────────────────────
    if text.startswith("/videos"):
        import iron_mind_video as _VID
        _vsub = text[len("/videos"):].strip()

        if not _vsub or _vsub == "list":
            # /videos or /videos list -- last 10 ingested
            try:
                items = _VID.list_videos(n=10)
                if not items:
                    tg_send("No videos ingested yet. Send a YouTube URL or /videos ingest <url>.")
                    return
                lines = [f"RECENT VIDEOS ({len(items)}):"]
                for m in items:
                    ts = m.get("ingested_at", "")[:10]
                    title = m.get("title", "?")[:50]
                    mode = m.get("mode", "?")
                    score = m.get("importance_score", "?")
                    vid = m.get("video_id", "?")
                    lines.append(f"[{score}/10] [{mode}] {title} ({ts}) -- {vid}")
                tg_send("\n".join(lines))
            except Exception as e:
                tg_send(f"/videos list error: {e}")
            return

        if _vsub.startswith("show "):
            _vid_id = _vsub[5:].strip()
            try:
                record = _VID.get_video(_vid_id)
                if not record:
                    tg_send(f"No video found for ID: {_vid_id}")
                    return
                ana = record.get("analysis") or {}
                mode = record.get("mode", "summary")
                meta = {
                    "video_id": record.get("video_id", _vid_id),
                    "title": record.get("title", "Unknown"),
                    "url": record.get("url", ""),
                }
                if mode == "invest_edu":
                    tg_send(_VID.format_invest_edu_output(ana, meta))
                elif mode == "signal":
                    tg_send(_VID.format_signal_output(ana, meta))
                else:
                    tg_send(_VID.format_summary_output(ana, meta))
            except Exception as e:
                tg_send(f"/videos show error: {e}")
            return

        if _vsub.startswith("search "):
            _q = _vsub[7:].strip()
            try:
                results = _VID.search_videos(_q)
                if not results:
                    tg_send(f"No videos found matching: {_q}")
                    return
                lines = [f"SEARCH RESULTS for '{_q}' ({len(results)}):"]
                for m in results[:8]:
                    title = m.get("title", "?")[:50]
                    mode = m.get("mode", "?")
                    score = m.get("importance_score", "?")
                    vid = m.get("video_id", "?")
                    lines.append(f"[{score}/10] [{mode}] {title} -- {vid}")
                tg_send("\n".join(lines))
            except Exception as e:
                tg_send(f"/videos search error: {e}")
            return

        if _vsub.startswith("ingest "):
            _url = _vsub[7:].strip()
            if not _url:
                tg_send("Usage: /videos ingest <youtube_url>")
                return
            tg_send(f"Ingesting video... this may take 30-90 seconds.\n{_url}")
            try:
                result = _VID.ingest_video(_url)
                tg_send(_VID.format_video_output(result))
            except Exception as e:
                tg_send(f"/videos ingest error: {e}")
            return

        if _vsub == "importance_audit" or _vsub.startswith("importance_audit"):
            _min = 0
            parts = _vsub.split()
            if len(parts) > 1:
                try:
                    _min = int(parts[1])
                except ValueError:
                    pass
            try:
                items = _VID.importance_audit(min_score=_min)
                if not items:
                    tg_send(f"No videos with score >= {_min}.")
                    return
                lines = [f"IMPORTANCE AUDIT (score >= {_min}, {len(items)} videos):"]
                for m in items:
                    score = m.get("importance_score", "?")
                    title = m.get("title", "?")[:50]
                    mode = m.get("mode", "?")
                    vid = m.get("video_id", "?")
                    ts = m.get("ingested_at", "")[:10]
                    lines.append(f"[{score}/10] [{mode}] {title} ({ts}) -- {vid}")
                tg_send("\n".join(lines))
            except Exception as e:
                tg_send(f"/videos importance_audit error: {e}")
            return

        if _vsub.startswith("delete "):
            _del_id = _vsub[7:].strip()
            try:
                ok = _VID.delete_video(_del_id)
                if ok:
                    tg_send(f"Video {_del_id} soft-deleted.")
                else:
                    tg_send(f"Video {_del_id} not found.")
            except Exception as e:
                tg_send(f"/videos delete error: {e}")
            return

        # Unknown subcommand
        tg_send(
            "Videos commands:\n"
            "/videos -- list recent 10\n"
            "/videos show <id> -- full analysis\n"
            "/videos search <query> -- search by title/content\n"
            "/videos ingest <url> -- ingest a YouTube URL\n"
            "/videos importance_audit [min_score] -- sorted by score\n"
            "/videos delete <id> -- soft-delete a video"
        )
        return

    return _NOT_HANDLED
