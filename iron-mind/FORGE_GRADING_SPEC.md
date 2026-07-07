# Iron Mind Compounder Grade — Canonical Spec for The Forge

Source of truth: `iron_mind_compounder.py` + `iron_mind_sec.py` + `iron_mind_valuation.py`
as of 2026-06-20. This document is extracted verbatim from that code. If the Forge's
`stock_analyst.py` and this file ever disagree, the code wins and this file is stale —
re-extract.

---

## 0. The one thing to get right first

**The grade is a QUALITY / DURABILITY score, not a valuation score.** It answers
"is this a 20-year compounder?" — not "is it cheap today?" Valuation is only a **2%
light touch** inside the composite (it just flags priced-for-perfection extremes).
Absolute fair value is a **separate** DCF overlay (Section 6), never folded into the
letter grade. If you build the Forge to let a cheap multiple lift the grade, you have
built a different engine than mine. Don't.

**What the engine uses:** ROIC, gross-margin level + trend, FCF/NI cash conversion,
CapEx/OCF intensity, revenue-per-share CAGR, capital-allocation discipline, balance-
sheet leverage, FCF-yield valuation.

**What the engine deliberately does NOT use** (so align to the real rubric, not the
question's framing): **ROE** (I use ROIC, not ROE — return on *invested capital*, debt
included, cash netted), **Piotroski F-score**, **Altman Z-score**, P/E, PEG, RSI,
analyst targets, or price momentum. None of those are in the grade. If the Forge
currently scores on Piotroski/Altman, that is the #1 source of divergence from me.

---

## 1. Dimension weights (sum = 1.0)

```python
WEIGHTS = {
    "reinvestment":      0.30,  # revenue-per-share CAGR — the highest weight, duration is the edge
    "roic":              0.22,  # 5y average ROIC — MANDATORY, ungradeable without it
    "pricing_power":     0.15,  # gross-margin level (60%) + 5y slope (40%)
    "management":        0.10,  # M&A discipline (50%) + insider own (30%) + shareholder return (20%)
    "balance_sheet":     0.08,  # Debt/Equity fortress
    "cash_conversion":   0.08,  # 5y aggregate FCF / Net Income
    "capital_intensity": 0.05,  # 5y aggregate CapEx / OCF
    "valuation":         0.02,  # current FCF yield — light touch, flags extremes only
}
```

These are tuned for a 33-year-old, 20-year horizon, growth-tilted: reinvestment runway
dominates, valuation is nearly silent, capital-heavy quality (TSMC/ASML class) is **not**
penalized. This is not generic Buffett-defensive weighting.

---

## 2. Underlying metric formulas (computed from SEC XBRL, newest-first 5y series)

All per-year inputs come from XBRL annual filings. Key definitions:

```
FCF            = OperatingCashFlow − CapEx                 # capex stored positive
NOPAT          = OperatingIncome × (1 − effectiveTaxRate)  # effTax clamped [0, 0.45], default 0.21
InvestedCapital= TotalDebt + Equity − (Cash + ST investments)
ROIC           = NOPAT / InvestedCapital × 100             # PRIMARY (capital-employed)
GrossMargin%   = GrossProfit / Revenue × 100               # clamped to [0,100], else unusable
ShareholderRet = Buybacks + Dividends
TotalDebt      = LTdebt_noncurrent + current_debt  (fallback: all-in LongTermDebt tag)
```

**ROIC fallback chain (never fabricate):**
1. Capital-employed ROIC `NOPAT / InvestedCapital` — used only if invested capital passes
   the sanity check `0.10·TotalAssets ≤ InvestedCapital ≤ TotalAssets`.
2. else book ROIC `NetIncome / Equity` — if `Equity ≥ 0.10·TotalAssets`.
3. else ROA `NetIncome / TotalAssets`.
4. else `None` → ROIC unscoreable → **whole grade refused** (ROIC is mandatory).

**Aggregate ratios use sum/sum across the 5y window, never the average of yearly ratios**
(one near-zero-denominator trough year explodes a ratio average — the memory-cycle trap):
```
CashConversion = Σ(5y FCF) / Σ(5y NetIncome) × 100      # requires Σ NetIncome > 0
CapitalIntensity = Σ(5y |CapEx|) / Σ(5y OCF) × 100      # requires Σ OCF > 0
```

---

## 3. The 8 dimension scorers (exact bands)

Every scorer returns `{score: 0-100 | None, value, evidence}`. `None` =
INSUFFICIENT_DATA → the dimension is **dropped** and its weight redistributed (Section 4).
Never score a missing input as 0 — absent ≠ zero.

### 3.1 Reinvestment runway (0.30)
Metric: **revenue-per-share CAGR** = revenue CAGR + buyback yield (share-count reduction).
This captures BOTH compounding engines — organic growth and buyback-driven per-share
growth (AutoZone compounds via share retirement on flat revenue). Dilution shows up as
per-share CAGR < revenue CAGR.

```
> 25%      -> 100      (NVDA / AMZN class)
15 – 25%   ->  85
12 – 15%   ->  70
10 – 12%   ->  55
 5 – 10%   ->  30
 0 –  5%   ->  10
 < 0%      ->   0
Bonus: +10 if accelerating — last-2y CAGR exceeds prior-2y CAGR by ≥ 5pp
       (non-overlapping windows: revs[0]/revs[2] vs revs[2]/revs[4])
```
Per-share adjustment applied only with 3+ rows. **Split guard:** if implied annual
share-count change > 18% (`_BUYBACK_SANITY_PCT`), it's a stock split / artifact — ignore
the share adjustment, use plain revenue CAGR (NVDA's 10:1 split looked like 72%/yr dilution).

### 3.2 ROIC excellence (0.22) — MANDATORY
Metric: average of the present ROIC years in the 5y window (skip missing years, don't zero them).
```
> 30%      -> 100      (true Buffett-class)
20 – 30%   ->  85
15 – 20%   ->  60
10 – 15%   ->  30
 < 10%     ->   0
Penalty: −25 if ROIC declined 5+ consecutive years (moat lost). No variance penalty (cyclicals OK).
```
Sanity: each year's ROIC must be in `[−50%, +1000%]` or the dimension is INSUFFICIENT.
Values above 200% are **clamped to 200** (they still score 100) — elite buyback machines
with a near-zero equity base post genuine 200%+ ROIC; that is not an error.

### 3.3 Pricing power (0.15)
Blend: **60% current gross margin (live Finviz) + 40% 5y GM slope (XBRL regression)**,
re-weighted by availability.
```
Current GM:   > 60% -> 100 |  40–60% -> 70 |  25–40% -> 40 |  < 25% -> 0
5y slope:     > +1.0pp/yr -> 100 | flat (−0.5..+0.5) -> 50 | < −1.0pp/yr -> 0  (linear between)
HARD CAP: if cumulative GM fell > 10pp over the 5y window, cap this dimension at 30.
```

### 3.4 Management & capital allocation (0.10)
Sub-blend, rescaled over whichever sub-metrics have real data:
```
M&A discipline (50%):
  M&A spend < 20% of 5y FCF                 -> 100  (organic)
  20–50% of FCF AND revenue CAGR > 12%      ->  80  (accretive)
  > 50% of FCF AND revenue CAGR < 10%       ->   0  (empire-building)
  otherwise                                 ->  50
Insider ownership (30%, Finviz):
  > 10% -> 100 | 5–10% -> 70 | 2–5% -> 40 | < 2% -> 10
Shareholder return as % of 5y FCF (20%):
  40–70% -> 100 (sweet spot) | 20–40% -> 80 | 70–90% -> 70 | <20% or >90% -> 50
Flat modifier (not weighted) from Finviz "Insider Transactions" (net % of float):
  ≥ +5% -> +6 | ≥ +2% -> +3 | ≤ −5% -> −6 | ≤ −2% -> −3
```
Any sub-metric with no data is **excluded** from the blend, never scored 50.

### 3.5 Balance sheet fortress (0.08)
Primary: Finviz Debt/Equity.
```
D/E ≤ 0   -> 100 (net cash) | ≤ 0.5 -> 90 | ≤ 1.0 -> 70 | ≤ 1.5 -> 45
       ≤ 2.0 -> 25 | ≤ 2.5 -> 10 | > 2.5 -> 0
Bonus: +5 if Quick Ratio ≥ 2.0
```
**Negative-equity / unusable D/E fallback** (buyback machines: BKNG/AZO/MCD with negative
book equity make D/E meaningless): switch to **net debt / FCF = years to repay**:
```
net cash -> 100 | ≤1y -> 90 | ≤2y -> 70 | ≤3y -> 45 | ≤4y -> 25 | ≤5y -> 10 | >5y -> 0
```

### 3.6 Cash conversion (0.08)
Metric: 5y aggregate FCF / Net Income (Section 2).
```
> 100% -> 100 | ≥ 90% -> 90 | ≥ 80% -> 70 | ≥ 65% -> 45 | ≥ 50% -> 20 | < 50% -> 0
```
(Bands smoothed deliberately — SBC and growth working-capital build legitimately depress
FCF/NI; 82% is good quality-of-earnings, not a GAAP fantasy.)

### 3.7 Capital intensity (0.05)
Metric: 5y aggregate CapEx / OCF (Section 2). Soft bands — capital-heavy quality is fine.
```
< 20% -> 100 | < 40% -> 70 | < 60% -> 50 | < 80% -> 30 | ≥ 80% -> 10
```

### 3.8 Valuation (0.02) — light touch
Metric: current FCF yield (Finviz TTM → FMP TTM → XBRL FCF / market cap cascade).
```
> 3% -> 100 | ≥ 2% -> 80 | ≥ 1% -> 60 | ≥ 0.5% -> 30 | < 0.5% -> 0  (priced for perfection)
```
Negative FCF yield = heavy-reinvestment phase (Amazon class) → INSUFFICIENT, **not** 0.
Sanity: FCF yield must be in `[−10%, +50%]`.

---

## 4. Composite + coverage gates

```python
# 1. Drop every dimension whose score is None / NaN / insufficient.
# 2. ROIC is MANDATORY — if ROIC is insufficient, REFUSE the whole grade (return None).
# 3. covered_weight = sum(WEIGHTS[k] for surviving dims)
#    if covered_weight < 0.80  -> REFUSE (too thin to grade, return None)
# 4. composite = sum(score[k] * WEIGHTS[k] / covered_weight for surviving dims)   # renormalized
# 5. if covered_weight < 0.90 and composite > 89.0  -> cap composite at 89.0      # no A+ on partial data
# 6. MIN-HISTORY CAP: a "proven" year = FCF > 0 AND ROIC not ≤ 0.
#    if composite >= 80 and proven_years < 5  -> cap composite at 79.0 (unproven)
```

The renormalization is the subtle part: a missing weak dimension must not let a name
out-grade one with complete-but-mediocre data. The covered-weight gate + the no-A+-on-
partial cap are what stop that.

---

## 5. Letter grade bands

```
composite >= 90  -> A+     (buy and don't sell)
          >= 85  -> A      (compounder)
          >= 75  -> B+     (growth at reasonable price)
          >= 65  -> B      (acceptable, monitor)
          >= 55  -> C      (mediocre, find better)
          >= 40  -> D      (avoid / trim)
          <  40  -> F      (exit)
composite is None or NaN  -> "?"   (UNSCOREABLE — never F; a data gap is not a sell signal)
```

The elite band is **≥ 85 (A / A+)**. The backtest is explicit: the composite does NOT
rank inside the elite band (a 95 and a 90 are the same verdict). Use the grade as a
*gate*, not a fine-grained ranker.

---

## 6. Vetoes (separate from the composite — they force HOLD/SELL regardless of grade)

The composite stays clean (it reflects business quality). Vetoes are conditions a quality
investor won't tolerate even at a great price. Surface them alongside the grade.

```
VETO_THESIS_BREAK   ROIC declined 5+ consecutive years AND gross margin fell >10pp over
                    the same 5y window (BOTH required — moat structurally collapsed).
VETO_INSIDER_EXIT   discretionary open-market insider SELLS > 0.5% of market cap in 90d
                    (fallback: > $300M absolute if market cap is unavailable/untrustworthy).
VETO_LEVERAGE       Debt/Equity > 2.5 AND not serviceable (recent FCF not solidly positive).
                    A high D/E buyback machine with strong FCF is NOT vetoed.
```

Removed and not to be re-added: VETO_REGULATORY (false-positive prone), VETO_CYCLICAL,
VETO_DECLINING_QUALITY.

---

## 7. Cyclical override (allowlist only — the cyclical trap fix)

Deep cyclicals look bankrupt on trailing trough data (FY2023 was a brutal memory trough).
For a **hard allowlist only** (`MU`, `WDC`, `STX`), when LIVE quality is strong AND forward
NTM EPS confirms an upswing (≥ +20%), re-grade the trough-distorted dimensions on live +
through-cycle truth. Guardrails: allowlist-only (never auto-rescue an arbitrary falling
knife), and a forward-confirmation gate (a tagged cyclical with forward EPS falling ≤ −10%
keeps its trailing grade and gets a peak-risk caution). Do NOT generalize this to linear
compounders — for a linear compounder a margin drop IS the moat cracking.

---

## 8. Freshness gate (don't grade on stale fundamentals)

If the newest fiscal year-end is older than ~15 months (a full annual filing is missing),
the grade is still computed for transparency but flagged `stale=True` and the verdict
routes to STALE_DATA, not BUY/SELL/TRIM. For foreign annual filers (TSM/ASML) the multi-
year XBRL series goes stale between filings; override ROIC/margins/growth with live Finviz
(`grade_basis = "hybrid_live"`) rather than acting on a 12-month-old annual.

---

## 9. Valuation overlay — DCF (separate tool, NOT part of the grade)

This is the absolute fair-value check you run *after* the quality grade, to answer "is it
cheap?" Defaults from `iron_mind_valuation.py`:

```
Forward DCF (dcf_fair_value):
  growth_yrs        = 10
  terminal_growth   = 2.5%   (long-run GDP; WACC must exceed this or Gordon model diverges)
  WACC              = 8.5%    (mid equity-premium discount rate)
  growth assumption = 5y historical FCF CAGR, CLAMPED to [−5%, +25%]  (caps fantasy growth)
  projection        = FCF compounded growth_yrs years, each discounted at WACC
  terminal value    = FCF_yearN × (1 + g) / (WACC − g), discounted back
  per-share fair    = enterprise value / diluted shares
  bracket           = mid (baseline), low (−2pp growth), high (+2pp growth)
  margin of safety  = discount_pct = (fair_mid / price − 1) × 100

Reverse DCF (reverse_dcf): bisection-solve the FCF growth the current price implies.
  implied > historical + 5pp  -> PRICED FOR PERFECTION
  within ±5pp                 -> FAIRLY PRICED
  implied < historical − 5pp  -> MARKET DOUBTS
```
Currency guard: DCF refuses non-USD filers (FCF in TWD/EUR vs a USD price = fake discount).

---

## 10. Reference implementation (drop-in scorers)

```python
import math

WEIGHTS = {
    "reinvestment": 0.30, "roic": 0.22, "pricing_power": 0.15, "management": 0.10,
    "balance_sheet": 0.08, "cash_conversion": 0.08, "capital_intensity": 0.05, "valuation": 0.02,
}
MIN_GRADE_WEIGHT = 0.80
FULL_COVERAGE_WEIGHT = 0.90
COVERAGE_CAP = 89.0

def score_roic(roic_years):                       # list newest-first, %; skip None
    vals = [v for v in roic_years[:5] if isinstance(v, (int, float))]
    if not vals: return None
    if any(v < -50 or v > 1000 for v in vals): return None
    vals = [min(v, 200.0) for v in vals]
    avg = sum(vals) / len(vals)
    base = 100 if avg > 30 else 85 if avg >= 20 else 60 if avg >= 15 else 30 if avg >= 10 else 0
    ordv = list(reversed(vals)); run = 1
    for i in range(len(ordv) - 1, 0, -1):
        if ordv[i] < ordv[i-1]: run += 1
        else: break
    if run >= 5: base -= 25
    return max(0.0, min(100.0, base))

def score_reinvestment(per_share_cagr, accelerating=False):
    c = per_share_cagr
    base = 100 if c > 25 else 85 if c >= 15 else 70 if c >= 12 else 55 if c >= 10 else 30 if c >= 5 else 10 if c >= 0 else 0
    return max(0.0, min(100.0, base + (10 if accelerating else 0)))

def score_pricing_power(gm_current, gm_slope_pp, cum_gm_change_pp):
    parts = []
    if gm_current is not None:
        parts.append((100 if gm_current > 60 else 70 if gm_current >= 40 else 40 if gm_current >= 25 else 0, 0.60))
    if gm_slope_pp is not None:
        s = gm_slope_pp
        sc = 100 if s > 1.0 else 0 if s <= -1.0 else (50 + (s-0.5)/0.5*50 if s > 0.5 else 50 if s >= -0.5 else (s+1.0)/0.5*50)
        parts.append((sc, 0.40))
    if not parts: return None
    tw = sum(w for _, w in parts); score = sum(v*(w/tw) for v, w in parts)
    if cum_gm_change_pp is not None and cum_gm_change_pp < -10.0:   # >10pp decline
        score = min(score, 30.0)
    return round(score, 1)

def score_cash_conversion(agg_fcf_ni_pct):
    a = agg_fcf_ni_pct
    return 100 if a > 100 else 90 if a >= 90 else 70 if a >= 80 else 45 if a >= 65 else 20 if a >= 50 else 0

def score_capital_intensity(agg_capex_ocf_pct):
    a = agg_capex_ocf_pct
    return 100 if a < 20 else 70 if a < 40 else 50 if a < 60 else 30 if a < 80 else 10

def score_balance_sheet(de, quick_ratio=None):
    s = 100 if de <= 0 else 90 if de <= 0.5 else 70 if de <= 1.0 else 45 if de <= 1.5 else 25 if de <= 2.0 else 10 if de <= 2.5 else 0
    if quick_ratio is not None and quick_ratio >= 2.0: s = min(100, s + 5)
    return s

def score_valuation(fcf_yield_pct):
    if fcf_yield_pct is None or fcf_yield_pct < 0: return None    # negative = reinvestment phase, not a signal
    y = fcf_yield_pct
    return 100 if y > 3 else 80 if y >= 2 else 60 if y >= 1 else 30 if y >= 0.5 else 0

def composite(scores, proven_years):
    avail = {k: float(v) for k, v in scores.items()
             if v is not None and math.isfinite(float(v))}
    if "roic" not in avail: return None, "?"           # ROIC mandatory
    tw = sum(WEIGHTS[k] for k in avail)
    if tw < MIN_GRADE_WEIGHT: return None, "?"          # too thin
    comp = round(sum(avail[k] * (WEIGHTS[k]/tw) for k in avail), 1)
    if tw < FULL_COVERAGE_WEIGHT and comp > COVERAGE_CAP: comp = COVERAGE_CAP
    if comp >= 80 and proven_years < 5: comp = min(comp, 79.0)   # unproven cap
    g = ("A+" if comp >= 90 else "A" if comp >= 85 else "B+" if comp >= 75 else
         "B" if comp >= 65 else "C" if comp >= 55 else "D" if comp >= 40 else "F")
    return comp, g
```

This reference mirrors the production scorers' band logic exactly. The one thing it
abstracts away is *data acquisition* — the production engine's hard-won robustness is in
how it parses XBRL, cascades price/mcap sources, sanity-checks units, and re-normalizes on
missing data. If the Forge and I diverge on a real name, it will almost always be a **data**
difference (which gross-margin source, stale annual vs live Finviz, currency), not a band
difference. Diff the inputs first.
