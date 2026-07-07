"""
iron_mind_compounder_principles.py — Phase 2A.25

Codified toolkit, frameworks, and playbooks for LEGENDARY COMPOUNDER MODE.

Identity: Alex's wealth identity is a legendary compounder. The pantheon is
Buffett, Munger, Lynch, Marks, Greenblatt, Klarman, Bogle, Druckenmiller,
Burry, Kirby. The horizon is 20+ years. The goal is not trading P&L — the
goal is generational compounding.

This file is the SINGLE SOURCE OF TRUTH for:

  * IMMUTABLE_PRINCIPLES   — the 12 rules that govern every position
  * PANTHEON               — the 10 named investors + their dominant frame
  * RATIO_TOOLKIT          — quantitative ratios used to vet a thesis
  * POSITION_SIZING        — concentration tiers + sizing math
  * TAX_FRAMEWORK          — long-term holds = tax-advantaged compounding
  * CRISIS_PLAYBOOK        — the SPY-drawdown response ladder (used by
                             iron_mind_l9.AntifragileCrisisMode)
  * SELL_DISCIPLINE        — thesis-break vs trim vs sell logic
                             (used by iron_mind_l9.SellDisciplineFilter)
  * BEHAVIORAL_SAFEGUARDS  — the wait-period and price-check rules

Public surface:
  get_principle(slug)                — return one immutable principle
  get_pantheon_frame(name)           — return one investor's framing
  get_ratio(name)                    — return one ratio + thresholds
  get_position_sizing_tier(label)    — return tier rules
  get_crisis_response(spy_drawdown)  — map -10/-20/-30% to a response dict
  evaluate_sell_signal(thesis_break, price_drop_pct, valuation_stretch_pct)
                                     — return the discipline verdict
  format_for_prompt(section)         — return a string suitable for splicing
                                       into a system prompt
  COMPOUNDER_PROMPT_BLOCK            — pre-rendered, drop-in for v6
  __all__                            — the public API list

This module is pure-Python + stdlib. Safe to import at boot. No I/O on import.
"""
from __future__ import annotations



# ════════════════════════════════════════════════════════════════
# 1. IMMUTABLE PRINCIPLES — the 12 rules
# ════════════════════════════════════════════════════════════════

IMMUTABLE_PRINCIPLES: tuple[dict, ...] = (
    {"slug": "not_selling_is_the_edge",
     "title": "NOT SELLING IS THE EDGE",
     "body": ("The compounder's structural advantage is refusing to sell. "
              "Most market participants churn; you do not. Compounding only "
              "happens to capital that stays invested.")},
    {"slug": "thesis_based_sells_only",
     "title": "THESIS-BASED SELLS ONLY",
     "body": ("Sell only when the thesis breaks, not because price moved. "
              "Capital gains tax + reinvestment risk make every sale "
              "expensive. The default is HOLD; the burden is on the sell.")},
    {"slug": "trim_is_not_sell",
     "title": "TRIM != SELL",
     "body": ("Trimming a position back to its target weight is "
              "portfolio hygiene, not a sell. A full exit requires a thesis "
              "break or a documented permanent loss risk.")},
    {"slug": "patient_capital",
     "title": "PATIENT CAPITAL",
     "body": ("Time horizon is 20+ years. Quarterly noise is irrelevant. "
              "Real moats compound over decades, not earnings cycles.")},
    {"slug": "concentration_in_conviction",
     "title": "CONCENTRATION IN CONVICTION",
     "body": ("Top 5-10 ideas should dominate. Diversification beyond "
              "conviction dilutes returns. Munger: 'A handful of "
              "no-brainers is enough.'")},
    {"slug": "margin_of_safety",
     "title": "MARGIN OF SAFETY",
     "body": ("Klarman/Graham — never pay full price. The thesis must "
              "survive a wide range of futures, not just the optimistic "
              "one. Reject anything priced for perfection.")},
    {"slug": "circle_of_competence",
     "title": "CIRCLE OF COMPETENCE",
     "body": ("Only invest where you can confidently explain unit economics "
              "and competitive position. Outside-the-circle bets are "
              "speculation, not compounding.")},
    {"slug": "counter_cyclical",
     "title": "COUNTER-CYCLICAL",
     "body": ("Buy when others are forced to sell; trim when others are "
              "forced to buy. Marks: 'You can't do the same thing as "
              "everyone else and outperform.'")},
    {"slug": "permanent_loss_vs_volatility",
     "title": "PERMANENT LOSS != VOLATILITY",
     "body": ("Drawdowns are not losses unless the thesis is broken. "
              "Permanent loss happens when capital is destroyed (fraud, "
              "obsolescence, leverage wipeout) — not when the quote falls.")},
    {"slug": "twenty_year_test",
     "title": "THE 20-YEAR TEST",
     "body": ("Before buying: 'Would I still want to own this if the market "
              "closed for 20 years?' If the answer is no, the answer is no.")},
    {"slug": "spy_is_the_floor",
     "title": "SPY IS THE FLOOR",
     "body": ("Bogle — every active selection must clear the SPY benchmark "
              "across a meaningful window (18mo+). If not, default to SPY "
              "and stop pretending to add alpha.")},
    {"slug": "munger_inversion_required",
     "title": "MUNGER INVERSION REQUIRED",
     "body": ("Every thesis must complete the inversion: 'What would have "
              "to be true for me to lose money on this?' If you cannot "
              "name the killers, you do not understand the bet.")},
)

PRINCIPLES_BY_SLUG = {p["slug"]: p for p in IMMUTABLE_PRINCIPLES}


def get_principle(slug: str) -> dict | None:
    return PRINCIPLES_BY_SLUG.get((slug or "").strip().lower())


# ════════════════════════════════════════════════════════════════
# 2. PANTHEON — 10 named investors + dominant frame
# ════════════════════════════════════════════════════════════════

PANTHEON: tuple[dict, ...] = (
    {"name": "Buffett",       "dominant_frame": "Wonderful business at a fair price; owner-CEO; permanent capital.",
     "key_signals": ["durable moat", "shareholder-friendly capital allocator",
                     "high ROIC", "predictable cash flows"]},
    {"name": "Munger",        "dominant_frame": "Inversion; latticework of mental models; concentrate on no-brainers.",
     "key_signals": ["psychological-bias check", "concentration", "quality > diversification"]},
    {"name": "Lynch",         "dominant_frame": "Buy what you understand; spot 10-baggers in plain sight; growth at reasonable price.",
     "key_signals": ["PEG <= 1", "category-leader in everyday life", "underfollowed growers"]},
    {"name": "Marks",         "dominant_frame": "Second-level thinking; cycles; price vs value; risk = permanent loss not volatility.",
     "key_signals": ["sentiment extreme", "credit cycle position", "asymmetric setup"]},
    {"name": "Greenblatt",    "dominant_frame": "Magic Formula — high earnings yield + high ROIC; spinoffs.",
     "key_signals": ["earnings yield > 10%", "ROIC > 20%", "spinoff/special situation"]},
    {"name": "Klarman",       "dominant_frame": "Margin of safety; absolute returns; cash as option; deep value.",
     "key_signals": ["price << conservative intrinsic value", "downside floor identified"]},
    {"name": "Bogle",         "dominant_frame": "Index funds win; costs matter; SPY is the floor.",
     "key_signals": ["benchmark vs SPY", "expense ratio", "long-run mean reversion"]},
    {"name": "Druckenmiller", "dominant_frame": "Concentration + macro + asymmetric bets; size when right.",
     "key_signals": ["macro tailwind", "liquidity regime", "high conviction concentration"]},
    {"name": "Burry",         "dominant_frame": "Deep contrarian value; second-order risk; explicit short setups.",
     "key_signals": ["consensus blind spot", "fragile balance sheet (short)",
                     "structural mispricing"]},
    {"name": "Kirby",         "dominant_frame": "Coffee-can portfolio — buy quality, lock in a coffee can for 10 years.",
     "key_signals": ["never sell", "let winners run", "tolerate intermediate drawdowns"]},
)

PANTHEON_BY_NAME = {p["name"].lower(): p for p in PANTHEON}


def get_pantheon_frame(name: str) -> dict | None:
    return PANTHEON_BY_NAME.get((name or "").strip().lower())


# ════════════════════════════════════════════════════════════════
# 3. RATIO TOOLKIT — quantitative ratios + thresholds
# ════════════════════════════════════════════════════════════════
# Each ratio carries a (compounder-grade) threshold. L4 ratio self-evolution
# proposes adjustments to these thresholds every Sunday 19:00 PT and they
# must pass a 2-year backtest with >=60% win rate before adoption.

RATIO_TOOLKIT: tuple[dict, ...] = (
    {"name": "fcf_yield",       "compute": "free_cash_flow / market_cap",
     "threshold": 0.05,         "direction": ">=",  "frame": "Buffett/Klarman",
     "rationale": "FCF yield of 5%+ implies SPY-equivalent cash return without any growth."},
    {"name": "earnings_yield",  "compute": "EBIT / enterprise_value",
     "threshold": 0.10,         "direction": ">=",  "frame": "Greenblatt",
     "rationale": "Magic Formula leg #1; high earnings yield = cheap on operating profit."},
    {"name": "roic",            "compute": "EBIT(1-tax) / invested_capital",
     "threshold": 0.20,         "direction": ">=",  "frame": "Greenblatt/Munger",
     "rationale": "Magic Formula leg #2; ROIC above 20% indicates durable competitive advantage."},
    {"name": "debt_to_ebitda",  "compute": "total_debt / EBITDA",
     "threshold": 3.0,          "direction": "<=",  "frame": "Klarman",
     "rationale": "Permanent loss guard — leverage above 3x EBITDA is fragility, not optionality."},
    {"name": "peg_ratio",       "compute": "PE / (EPS_growth_pct)",
     "threshold": 1.0,          "direction": "<=",  "frame": "Lynch",
     "rationale": "Growth at reasonable price; PEG <= 1 means you are not paying for the growth."},
    {"name": "interest_coverage","compute": "EBIT / interest_expense",
     "threshold": 5.0,          "direction": ">=",  "frame": "Klarman",
     "rationale": "5x coverage gives the business room to survive a cycle without restructuring."},
    {"name": "gross_margin",    "compute": "gross_profit / revenue",
     "threshold": 0.40,         "direction": ">=",  "frame": "Buffett",
     "rationale": "40%+ gross margin indicates pricing power and a real moat."},
    {"name": "share_count_delta_5y", "compute": "shares_outstanding now / shares 5y ago",
     "threshold": 1.00,         "direction": "<=",  "frame": "Buffett",
     "rationale": "A real compounder does not dilute shareholders — flat or declining share count."},
    {"name": "free_cash_flow_growth_5y", "compute": "FCF 5y CAGR",
     "threshold": 0.07,         "direction": ">=",  "frame": "Buffett/Lynch",
     "rationale": "Long-run FCF growth of >=7% supports compound returns above SPY."},
    {"name": "margin_of_safety","compute": "(intrinsic_value - price) / intrinsic_value",
     "threshold": 0.25,         "direction": ">=",  "frame": "Klarman/Graham",
     "rationale": "Pay no more than 75 cents of intrinsic value; 25%+ MoS absorbs estimation error."},
)

RATIOS_BY_NAME = {r["name"]: r for r in RATIO_TOOLKIT}


def get_ratio(name: str) -> dict | None:
    return RATIOS_BY_NAME.get((name or "").strip().lower())


# ════════════════════════════════════════════════════════════════
# 4. POSITION SIZING — concentration tiers
# ════════════════════════════════════════════════════════════════
# These are TARGET weights for the PERSONAL pool. BUSINESS pool is
# narrower by default (see iron_mind_l9 risk profile notes).

POSITION_SIZING_TIERS: tuple[dict, ...] = (
    {"label": "core",       "target_pct_min": 8.0,  "target_pct_max": 15.0,
     "criteria": "20-year thesis + Pantheon-grade moat + completed Munger inversion + all 10 ratio checks pass."},
    {"label": "satellite",  "target_pct_min": 3.0,  "target_pct_max": 7.0,
     "criteria": "Strong thesis but with a single open risk; 7+ of 10 ratios pass."},
    {"label": "starter",    "target_pct_min": 1.0,  "target_pct_max": 3.0,
     "criteria": "New idea under study; sized small while the thesis seasons."},
    {"label": "tactical",   "target_pct_min": 0.5,  "target_pct_max": 2.5,
     "criteria": "Counter-cyclical or special situation; explicit kill condition required."},
    {"label": "watch_only", "target_pct_min": 0.0,  "target_pct_max": 0.0,
     "criteria": "On the watchlist but no capital deployed. Re-evaluate weekly."},
)

POSITION_SIZING_BY_LABEL = {t["label"]: t for t in POSITION_SIZING_TIERS}

MAX_SINGLE_POSITION_PCT_PERSONAL = 15.0
MAX_TOP_5_CONCENTRATION_PCT_PERSONAL = 60.0
MAX_SINGLE_POSITION_PCT_BUSINESS = 8.0


def get_position_sizing_tier(label: str) -> dict | None:
    return POSITION_SIZING_BY_LABEL.get((label or "").strip().lower())


# ════════════════════════════════════════════════════════════════
# 5. TAX FRAMEWORK — long-term holding bias
# ════════════════════════════════════════════════════════════════

TAX_FRAMEWORK = {
    "lt_capital_gains_threshold_days": 366,
    "default_holding_target_years": 5,
    "preferred_holding_target_years": 20,
    "rules": [
        "Hold >12 months by default — short-term gains tax is a 40%+ haircut on returns.",
        "Tax-advantaged accounts (Roth IRA) absorb the highest-turnover ideas first.",
        "Loss harvesting only when thesis is broken — never sell a winner to lock in a loss.",
        "Capital gains tax is reinvestment friction; every sale must clear (gain_pct * (1 - LTCG_rate)) > best_alternative_expected_return.",
        "Step-up basis at death is a long-run compounder feature; positions held to the grave compound tax-free for heirs.",
    ],
    "preferred_account_routing": {
        "high_turnover_ideas": "roth_ira",
        "highest_growth_ideas": "roth_ira",
        "yield_or_dividend_heavy": "taxable",
        "core_compounders": "taxable_long_term",
    },
}


# ════════════════════════════════════════════════════════════════
# 6. CRISIS PLAYBOOK — SPY-drawdown response ladder
# ════════════════════════════════════════════════════════════════
# Used by iron_mind_l9.AntifragileCrisisMode. Each tier defines:
#  * trigger (SPY drawdown from local peak)
#  * sell_halt (boolean — refuse sell proposals during this window)
#  * cash_deploy_pct (% of available cash to deploy in counter-cyclical buys)
#  * position_cap_modifier (multiplier on MAX_SINGLE_POSITION_PCT_PERSONAL)
#  * action_log_note

CRISIS_PLAYBOOK: tuple[dict, ...] = (
    {"label": "tier_1_minor_drawdown",
     "spy_drawdown_pct": -10.0,
     "sell_halt": True,
     "cash_deploy_pct": 25.0,
     "position_cap_modifier": 1.0,
     "expand_caps": False,
     "action_log_note": (
         "SPY -10% from local peak. Halt all sells (thesis-break exceptions only). "
         "Deploy 25% of available cash into highest-conviction positions on the watchlist. "
         "Pantheon frame: Marks — bargain-hunting in fear.")},
    {"label": "tier_2_moderate_drawdown",
     "spy_drawdown_pct": -20.0,
     "sell_halt": True,
     "cash_deploy_pct": 50.0,
     "position_cap_modifier": 1.0,
     "expand_caps": False,
     "action_log_note": (
         "SPY -20% from local peak. Bear market territory. Continue sell-halt. "
         "Deploy 50% of available cash. Pantheon frame: Buffett — be greedy when others are fearful.")},
    {"label": "tier_3_crisis_drawdown",
     "spy_drawdown_pct": -30.0,
     "sell_halt": True,
     "cash_deploy_pct": 75.0,
     "position_cap_modifier": 1.5,
     "expand_caps": True,
     "action_log_note": (
         "SPY -30% from local peak. Crisis. Sell-halt remains. Deploy 75% of available cash. "
         "EXPAND single-position cap from 15% -> 22.5% to allow conviction-sizing. "
         "Pantheon frame: Druckenmiller — size up when the setup is asymmetric.")},
)


def get_crisis_response(spy_drawdown_pct: float) -> dict:
    """Return the strongest crisis tier whose trigger is met. SPY drawdown
    is expected as a NEGATIVE number (e.g. -0.12 for -12%). Returns a dict
    with sell_halt=False/cash_deploy_pct=0 if no tier is triggered."""
    try:
        dd = float(spy_drawdown_pct)
    except (TypeError, ValueError):
        dd = 0.0
    # Normalize: if caller passed -12 instead of -0.12, convert.
    if dd <= -1.0:
        dd = dd / 100.0
    pct = dd * 100.0
    triggered = [t for t in CRISIS_PLAYBOOK if pct <= t["spy_drawdown_pct"]]
    if not triggered:
        return {"label": "no_crisis", "spy_drawdown_pct": round(pct, 2),
                "sell_halt": False, "cash_deploy_pct": 0.0,
                "position_cap_modifier": 1.0, "expand_caps": False,
                "action_log_note": "No crisis tier triggered."}
    # Pick the tier with the deepest (most negative) trigger
    tier = min(triggered, key=lambda t: t["spy_drawdown_pct"])
    out = dict(tier)
    out["spy_drawdown_observed_pct"] = round(pct, 2)
    return out


# ════════════════════════════════════════════════════════════════
# 7. SELL DISCIPLINE — thesis-break vs trim vs sell
# ════════════════════════════════════════════════════════════════

SELL_DISCIPLINE = {
    "allowed_reasons": [
        "thesis_broken",
        "permanent_loss_risk_identified",
        "concentration_exceeds_cap",
        "tax_loss_harvest_inside_loss",
        "rebalance_back_to_target_weight",  # trim, not sell
    ],
    "disallowed_reasons": [
        "price_dropped_short_term",
        "macro_fear",
        "headline_volatility",
        "fomo_into_other_idea",
        "boredom",
        "wanting_to_lock_in_gains_without_thesis_break",
    ],
    "thesis_break_definition": (
        "A thesis break is a documented permanent change in the underlying "
        "business or industry that invalidates the original purchase memo: "
        "moat erosion, capital allocator change, accounting fraud, "
        "obsolescence, regulatory destruction, leverage wipeout. Price "
        "movement alone is NEVER a thesis break."
    ),
    "single_day_drop_rule": (
        "Never sell into a -10% single-day drop. Wait 24h. The compounder's "
        "edge is refusing to be a forced seller."
    ),
    "trim_vs_sell": {
        "trim": "Reducing a position back to its target weight after appreciation. NOT a thesis break.",
        "sell": "Closing a position to zero requires an explicit thesis break or permanent loss risk.",
    },
}


def evaluate_sell_signal(thesis_broken: bool,
                          price_drop_pct_today: float = 0.0,
                          valuation_stretch_pct: float = 0.0,
                          current_weight_pct: float = 0.0,
                          target_weight_pct: float = 0.0) -> dict:
    """Return the discipline verdict for a proposed sell.

    Returns dict:
      verdict: 'allow_sell' | 'allow_trim' | 'deny'
      reason:  one-line explanation
      pantheon_frame: which immutable principle is enforced
    """
    try:
        drop = float(price_drop_pct_today or 0.0)
        stretch = float(valuation_stretch_pct or 0.0)
        cur_w = float(current_weight_pct or 0.0)
        tgt_w = float(target_weight_pct or 0.0)
    except (TypeError, ValueError):
        drop = stretch = cur_w = tgt_w = 0.0

    # Normalize: percent vs decimal
    if -1.0 < drop < 0.0:
        drop = drop * 100.0

    if drop <= -10.0:
        return {"verdict": "deny",
                "reason": (f"Single-day drop {drop:.1f}% <= -10%. "
                           "Never sell into a same-day -10% capitulation."),
                "pantheon_frame": "thesis_based_sells_only"}

    if cur_w > 0 and tgt_w > 0 and cur_w > tgt_w * 1.10:
        return {"verdict": "allow_trim",
                "reason": (f"Position at {cur_w:.1f}% of NAV vs target "
                           f"{tgt_w:.1f}% — trim back to target, not exit."),
                "pantheon_frame": "trim_is_not_sell"}

    if thesis_broken:
        return {"verdict": "allow_sell",
                "reason": "Thesis is broken — sell is justified.",
                "pantheon_frame": "thesis_based_sells_only"}

    return {"verdict": "deny",
            "reason": ("No thesis break documented. NOT SELLING IS THE EDGE."),
            "pantheon_frame": "not_selling_is_the_edge"}


# ════════════════════════════════════════════════════════════════
# 8. BEHAVIORAL SAFEGUARDS
# ════════════════════════════════════════════════════════════════

BEHAVIORAL_SAFEGUARDS = {
    "thesis_to_trade_wait_hours": 24,
    "no_price_checking_during_market_hours": True,
    "no_sells_during_single_day_drops_pct": -10.0,
    "force_live_cooling_days": 7,
    "force_live_cooling_required_confirmation": "I CONFIRM LIVE COMPOUNDER MODE AFTER 7 DAYS",
    "weekly_review_day_pt": "Sunday",
    "weekly_review_hour_pt": 19,
    "rules": [
        "Thesis must be written ≥24 hours before the trade fires. Same-day theses are bans.",
        "No price checking during market hours unless an alert fires — the goal is patient capital.",
        "No selling during -10%+ single-day index drops. Buyers in panics make the next decade's wealth.",
        "/force_live starts a 7-day cooling-off with daily reminders. Day 7 requires the literal confirmation phrase.",
        "Weekly review every Sunday 19:00 PT: revisit thesis on each position, rate conviction 1-5, log changes.",
    ],
}


# ════════════════════════════════════════════════════════════════
# 9. PROMPT BLOCK — pre-rendered string for splicing into v6
# ════════════════════════════════════════════════════════════════

def format_for_prompt(section: str = "all") -> str:
    """Render a section of the compounder principles as a prompt block.
    `section` in: all | principles | pantheon | ratios | sizing | tax |
                  crisis | sell | behavioral"""
    sec = (section or "all").lower()
    lines: list[str] = []
    if sec in ("all", "principles"):
        lines.append("IMMUTABLE PRINCIPLES (compounder, non-negotiable):")
        for i, p in enumerate(IMMUTABLE_PRINCIPLES, 1):
            lines.append(f"  {i}. {p['title']} — {p['body']}")
    if sec in ("all", "pantheon"):
        lines.append("THE PANTHEON (consult by name in every thesis):")
        for p in PANTHEON:
            lines.append(f"  - {p['name']}: {p['dominant_frame']}")
    if sec in ("all", "behavioral"):
        lines.append("BEHAVIORAL SAFEGUARDS:")
        for r in BEHAVIORAL_SAFEGUARDS["rules"]:
            lines.append(f"  - {r}")
    if sec in ("all", "sizing"):
        lines.append("POSITION SIZING (PERSONAL pool):")
        lines.append(f"  - max single position: {MAX_SINGLE_POSITION_PCT_PERSONAL}%")
        lines.append(f"  - max top-5 concentration: {MAX_TOP_5_CONCENTRATION_PCT_PERSONAL}%")
        for t in POSITION_SIZING_TIERS:
            lines.append(f"  - {t['label']}: {t['target_pct_min']}-{t['target_pct_max']}% — {t['criteria']}")
    if sec in ("all", "crisis"):
        lines.append("CRISIS PLAYBOOK (SPY drawdown ladder):")
        for tier in CRISIS_PLAYBOOK:
            lines.append(f"  - {tier['spy_drawdown_pct']}% : deploy {tier['cash_deploy_pct']}% cash, "
                         f"sell_halt={tier['sell_halt']}, expand_caps={tier['expand_caps']}")
    if sec in ("all", "sell"):
        lines.append("SELL DISCIPLINE:")
        lines.append(f"  - allowed: {', '.join(SELL_DISCIPLINE['allowed_reasons'])}")
        lines.append(f"  - disallowed: {', '.join(SELL_DISCIPLINE['disallowed_reasons'])}")
        lines.append(f"  - {SELL_DISCIPLINE['single_day_drop_rule']}")
    return "\n".join(lines)


COMPOUNDER_PROMPT_BLOCK = (
    "LEGENDARY COMPOUNDER MODE — 20-YEAR HORIZON, FRESH EYES, ENTIRE MARKET.\n"
    "Alex's wealth identity: legendary compounder. Buffett / Munger / Lynch / "
    "Marks / Greenblatt / Klarman / Bogle / Druckenmiller / Burry / Kirby tier. "
    "20+ years. Goal is not trading P&L; goal is generational compounding.\n"
    "\n"
    "THE PANTHEON: Buffett, Munger, Lynch, Marks, Greenblatt, Klarman, Bogle, "
    "Druckenmiller, Burry, Kirby.\n"
    "\n"
    "IMMUTABLE PRINCIPLES:\n"
    " 1. NOT SELLING IS THE EDGE.\n"
    " 2. THESIS-BASED SELLS ONLY.\n"
    " 3. TRIM != SELL.\n"
    " 4. PATIENT CAPITAL.\n"
    " 5. CONCENTRATION IN CONVICTION.\n"
    " 6. MARGIN OF SAFETY.\n"
    " 7. CIRCLE OF COMPETENCE.\n"
    " 8. COUNTER-CYCLICAL.\n"
    " 9. PERMANENT LOSS != VOLATILITY.\n"
    "10. THE 20-YEAR TEST.\n"
    "11. SPY IS THE FLOOR.\n"
    "12. MUNGER INVERSION REQUIRED.\n"
    "\n"
    "BEHAVIORAL SAFEGUARDS:\n"
    " - 24h wait between written thesis and any trade fire.\n"
    " - No price-checking during market hours (alerts only).\n"
    " - No selling during -10% single-day drops.\n"
    " - /force_live starts a 7-day cooling-off; Day 7 requires the literal "
    "confirmation phrase \"I CONFIRM LIVE COMPOUNDER MODE AFTER 7 DAYS\".\n"
    " - Weekly review Sunday 19:00 PT: thesis revisit + conviction rating 1-5."
)


# ════════════════════════════════════════════════════════════════
# Convenience accessors used by other Iron Mind modules
# ════════════════════════════════════════════════════════════════

def list_principles() -> list[dict]:
    return [dict(p) for p in IMMUTABLE_PRINCIPLES]


def list_pantheon() -> list[dict]:
    return [dict(p) for p in PANTHEON]


def list_ratios() -> list[dict]:
    return [dict(r) for r in RATIO_TOOLKIT]


def list_sizing_tiers() -> list[dict]:
    return [dict(t) for t in POSITION_SIZING_TIERS]


def list_crisis_tiers() -> list[dict]:
    return [dict(t) for t in CRISIS_PLAYBOOK]


def summary() -> dict:
    """Boot-time sanity dump."""
    return {
        "phase": "2A.25",
        "principles": len(IMMUTABLE_PRINCIPLES),
        "pantheon": len(PANTHEON),
        "ratios": len(RATIO_TOOLKIT),
        "sizing_tiers": len(POSITION_SIZING_TIERS),
        "crisis_tiers": len(CRISIS_PLAYBOOK),
        "behavioral_rules": len(BEHAVIORAL_SAFEGUARDS["rules"]),
    }


__all__ = [
    "IMMUTABLE_PRINCIPLES",
    "PANTHEON",
    "RATIO_TOOLKIT",
    "POSITION_SIZING_TIERS",
    "TAX_FRAMEWORK",
    "CRISIS_PLAYBOOK",
    "SELL_DISCIPLINE",
    "BEHAVIORAL_SAFEGUARDS",
    "COMPOUNDER_PROMPT_BLOCK",
    "MAX_SINGLE_POSITION_PCT_PERSONAL",
    "MAX_TOP_5_CONCENTRATION_PCT_PERSONAL",
    "MAX_SINGLE_POSITION_PCT_BUSINESS",
    "get_principle",
    "get_pantheon_frame",
    "get_ratio",
    "get_position_sizing_tier",
    "get_crisis_response",
    "evaluate_sell_signal",
    "format_for_prompt",
    "list_principles",
    "list_pantheon",
    "list_ratios",
    "list_sizing_tiers",
    "list_crisis_tiers",
    "summary",
]


if __name__ == "__main__":
    import json
    print(json.dumps(summary(), indent=2))
    print()
    print(format_for_prompt("principles"))
    print()
    print("crisis @ -12%:", get_crisis_response(-12)["label"])
    print("crisis @ -22%:", get_crisis_response(-22)["label"])
    print("crisis @ -35%:", get_crisis_response(-35)["label"])
    print("crisis @  -5%:", get_crisis_response(-5)["label"])
    print()
    print("sell signal (thesis_broken=False, drop=-12%):",
          evaluate_sell_signal(False, price_drop_pct_today=-12)["verdict"])
    print("sell signal (thesis_broken=True):",
          evaluate_sell_signal(True)["verdict"])
    print("sell signal (overweight 18% vs target 10%):",
          evaluate_sell_signal(False, current_weight_pct=18,
                                target_weight_pct=10)["verdict"])
