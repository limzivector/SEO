# Compounder Grade Engine — Point-in-Time Backtest (2026-06-09)

**Question:** do the composite grades PREDICT forward returns, or just describe quality?
**Method:** S&P 500 (current constituents), fundamentals rebuilt exactly as knowable at each
cutoff (SEC XBRL filtered to `filed <= cutoff`), scored with the live scorers + live
reweighting/grade bands. Forward returns = Yahoo ADJUSTED closes (dividends + splits in).
Raw data: `grade_backtest_20260609_151341.json`.

## Results

**Window 1 — graded as of 2021-07-01, held 3y (SPY +32.4%, n=445)**

| Grade | n | Median fwd | Mean fwd |
|---|---|---|---|
| A+ | 6 | **+56.1%** | +85.9% |
| A | 3 | +35.8% | +45.6% |
| B+ | 25 | +29.7% | +81.3% |
| B | 44 | +20.2% | +86.6% |
| C | 92 | +9.8% | +21.8% |
| D | 113 | +8.5% | +18.7% |
| F | 162 | +12.6% | +27.3% |

Spearman rho (composite vs return, all 445): **0.049** — no cross-sectional ranking power.
The 2021 elite basket (A/A+, n=9: QCOM, DELL, VRTX, FTNT, META, AAPL, PGR, FISV, LULU):
equal-weight **≈ +66% vs SPY +32%**; 8/9 positive, 6/9 beat SPY, worst -17% (LULU).

**Window 2 — graded as of 2023-07-03, held ~2.9y (SPY +72.5%, n=447)**

Rho **-0.02**; top-quintile median +39.1% vs bottom +39.0% — zero separation. Even A+
(n=12, median +26.1%) lagged. The cap-weighted index (+72%) crushed the median member
(+35%) — a narrow mega-cap AI regime where fundamental quality ordering did not pay.

## Verdict

1. **The composite is NOT a ranking signal.** Across the full S&P 500, composite order
   carries ~zero information about forward returns. This *empirically confirms* what
   Law 12 already concedes from the literature: screening large-cap quality off public
   data has no edge.
2. **The signal lives only at the extreme top.** The >=85 bands (A/A+ — the "Akre
   compounder / Druckenmiller don't-sell" cut) meaningfully beat the index in the 2021
   window, with high consistency. Small n (9), one window — supportive, not proof.
3. **The middle is noise.** B vs C vs D ordering predicted nothing. A composite of 72
   vs 61 is NOT an alpha statement and must never be treated as one.
4. **The F-floor is a risk gate, not alpha.** S&P-500 F-names aren't the KBR garbage
   class (index inclusion is itself a quality floor + survivorship). The F-block's value
   is in the open-universe small-cap corner where true value traps live — untestable
   here precisely because those names die out of the index.

## What changes

- Playbook gains an empirical note: grades = QUALITY FLOOR + ELITE DETECTOR (>=85),
  never a mid-band ranking signal. Conviction sizing differences between two B-grade
  names must come from thesis/asymmetry, not composite deltas.
- `compounder_deploy`'s composite^1.5 weighting still selects from the top band
  (min_composite 65) — acceptable — but composite-weight precision within the band is
  pseudo-precision; documented as such.
- Regime humility: 2023-window shows even elite quality can lag a narrow beta melt-up
  for years. The scorecard vs SPY remains the only verdict that counts.

## Caveats (all bias the measured spread DOWN or add noise)

Current-constituent survivorship (2021's true losers are missing — spread is a lower
bound); XBRL-only composite (live-Finviz dims + valuation insufficient; engine reweights
as designed, median 6/8 dims available); pre-2019 FYs carry ASC-606 comparability noise;
equal-weight buckets vs cap-weighted SPY benchmark.
