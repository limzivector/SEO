"""
tests/test_step24_holdings_reconciliation.py -- Step 24 regression suite.

2026-06-09 rewrite: the original tests pinned live data/portfolio.json to a
frozen May 2026 Robinhood screenshot (19 positions, exact cost bases). The
live book drifts, so those tests broke by design. They now test the LOGIC
against a SEEDED tempdir portfolio.json injected via the `path=` seam on
iron_mind_commands._load_portfolio_holdings (same pattern as
tests/test_step34_portfolio_value_compute.py).

Locks in:
  - _load_portfolio_holdings aggregates per-ticker across accounts
    (shares and cost_basis sum; accounts list shows both)
  - total cost basis = sum of shares * avg_cost over all seeded rows
  - 19 seeded rows (16 taxable + 3 roth) collapse to 17 unique tickers
  - compounder_audit renders one row per unique ticker
  - live-data invariants kept: FICO never held; BTC/IBIT tail-hedge
    markers + scoreable=False short-circuit

Tests (8):
  1. test_seeded_holdings_aggregate_to_unique_tickers
  2. test_tickers_present
  3. test_no_fico_in_holdings              (live portfolio.json)
  4. test_nvda_aggregates_across_accounts
  5. test_amzn_aggregates_across_accounts
  6. test_total_cost_basis_sums_rows
  7. test_audit_renders_real_position_count
  8. test_btc_ibit_marked_tail_hedge       (live portfolio.json)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_commands as CMD
import iron_mind_compounder as CMP


# ── seeded fixture ────────────────────────────────────────────────────────────
# Synthetic 19-row book mirroring the May 2026 shape: 16 taxable + 3 roth,
# NVDA and AMZN held in BOTH accounts. Numbers are fixture data, not live.

_SEED_POSITIONS = [
    # taxable (16)
    {"ticker": "BTC",   "shares": 0.2230988, "avg_cost": 59479.86, "account": "taxable", "notes": "tail hedge"},
    {"ticker": "NVDA",  "shares": 272.88,    "avg_cost": 169.18,   "account": "taxable"},
    {"ticker": "AMZN",  "shares": 188.25,    "avg_cost": 181.38,   "account": "taxable"},
    {"ticker": "TSM",   "shares": 109.78,    "avg_cost": 187.49,   "account": "taxable"},
    {"ticker": "AVGO",  "shares": 95.44,     "avg_cost": 172.33,   "account": "taxable"},
    {"ticker": "GOOGL", "shares": 80.0,      "avg_cost": 165.50,   "account": "taxable"},
    {"ticker": "ASML",  "shares": 12.5,      "avg_cost": 710.25,   "account": "taxable"},
    {"ticker": "META",  "shares": 20.0,      "avg_cost": 480.10,   "account": "taxable"},
    {"ticker": "LLY",   "shares": 10.0,      "avg_cost": 760.00,   "account": "taxable"},
    {"ticker": "MU",    "shares": 60.0,      "avg_cost": 102.40,   "account": "taxable"},
    {"ticker": "MELI",  "shares": 4.0,       "avg_cost": 1650.00,  "account": "taxable"},
    {"ticker": "MSFT",  "shares": 25.0,      "avg_cost": 410.75,   "account": "taxable"},
    {"ticker": "AVUV",  "shares": 50.0,      "avg_cost": 92.10,    "account": "taxable"},
    {"ticker": "CPRT",  "shares": 100.0,     "avg_cost": 55.30,    "account": "taxable"},
    {"ticker": "PLTR",  "shares": 120.0,     "avg_cost": 21.85,    "account": "taxable"},
    {"ticker": "VRT",   "shares": 45.0,      "avg_cost": 88.60,    "account": "taxable"},
    # roth (3)
    {"ticker": "NVDA",  "shares": 27.68,     "avg_cost": 188.29,   "account": "roth_ira"},
    {"ticker": "AMZN",  "shares": 22.20,     "avg_cost": 248.46,   "account": "roth_ira"},
    {"ticker": "IBIT",  "shares": 30.0,      "avg_cost": 38.20,    "account": "roth_ira", "notes": "tail hedge"},
]

_UNIQUE_TICKERS = {
    "BTC", "NVDA", "AMZN", "TSM", "AVGO", "GOOGL", "ASML", "META",
    "LLY", "MU", "MELI", "MSFT", "AVUV", "CPRT", "PLTR", "VRT", "IBIT",
}


def _seed_portfolio_file(positions=None):
    """Write a portfolio.json-shaped fixture into a tempdir; return its path."""
    tmpdir = tempfile.mkdtemp(prefix="step24_seed_")
    path = os.path.join(tmpdir, "portfolio.json")
    data = {
        "_meta": {"last_updated": "2026-06-09", "note": "seeded test fixture"},
        "positions": positions if positions is not None else _SEED_POSITIONS,
        "trade_history": [],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return path


def _seed_total_cb(positions=None):
    rows = positions if positions is not None else _SEED_POSITIONS
    return sum(p["shares"] * p["avg_cost"] for p in rows)


# ── helpers ───────────────────────────────────────────────────────────────────

def _load_portfolio_raw():
    """Load the raw positions list from data/portfolio.json (no aggregation)."""
    path = CMD._portfolio_json_path()
    with open(path, encoding="utf-8") as f:
        return json.loads(f.read())


def _isolate_persistence():
    """Redirect compounder's two history files to tempfiles."""
    tmp1 = tempfile.mktemp(suffix=".jsonl")
    tmp2 = tempfile.mktemp(suffix=".jsonl")
    orig1 = CMP._HISTORY_PATH
    orig2 = CMP._AUDIT_HISTORY_PATH
    CMP._HISTORY_PATH = tmp1
    CMP._AUDIT_HISTORY_PATH = tmp2

    def restore():
        CMP._HISTORY_PATH = orig1
        CMP._AUDIT_HISTORY_PATH = orig2
        for p in (tmp1, tmp2):
            if os.path.exists(p):
                os.unlink(p)
    return restore


def _dim(score, value=10.0, evidence="stub"):
    return {"score": float(score), "value": float(value), "evidence": evidence}


def _stub_score(ticker):
    """compounder_score stub mirroring the real shape (see _score_roic
    at iron_mind_compounder.py:350). Returns scoreable composite for
    every equity ticker; the audit's own crypto/ETF short-circuit at
    compounder.py:1134 handles BTC/IBIT separately."""
    return {
        "ticker": ticker,
        "composite": 75.0,
        "grade": "B",
        "scores": {
            "roic":              _dim(8),
            "pricing_power":     _dim(7),
            "cash_conversion":   _dim(8),
            "capital_intensity": _dim(8),
            "reinvestment":      _dim(7),
            "management":        _dim(8),
            "balance_sheet":     _dim(8),
            "valuation":         _dim(6),
        },
        "integrity": {},
        "weights": {},
        "insights": [],
        "data_source": "stub",
        "fetched_at": "2026-05-25 18:00:00",
    }


def _patch_score(stub):
    orig = CMP.compounder_score
    CMP.compounder_score = stub
    def restore():
        CMP.compounder_score = orig
    return restore


# ═════════════════════════════════════════════════════════════════════════════
# TEST 1: 19 seeded rows (16 taxable + 3 roth) aggregate to 17 unique tickers.
# ═════════════════════════════════════════════════════════════════════════════

def test_seeded_holdings_aggregate_to_unique_tickers():
    path = _seed_portfolio_file()
    aggregated, _total = CMD._load_portfolio_holdings(path=path)
    assert len(aggregated) == 17, (
        f"Expected 17 unique tickers from 19 seeded rows, got "
        f"{len(aggregated)}: {sorted(aggregated)}"
    )
    print("PASS test_seeded_holdings_aggregate_to_unique_tickers")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 2: Exact ticker set + per-account membership from the seed.
# ═════════════════════════════════════════════════════════════════════════════

def test_tickers_present():
    path = _seed_portfolio_file()
    aggregated, _total = CMD._load_portfolio_holdings(path=path)
    got = set(aggregated)
    assert got == _UNIQUE_TICKERS, (
        f"Ticker mismatch.\n  Expected: {sorted(_UNIQUE_TICKERS)}\n"
        f"  Got:      {sorted(got)}\n"
        f"  Missing:  {sorted(_UNIQUE_TICKERS - got)}\n"
        f"  Extra:    {sorted(got - _UNIQUE_TICKERS)}"
    )
    # Cross-account tickers list both accounts; single-account tickers one.
    for tk in ("NVDA", "AMZN"):
        accounts = set(aggregated[tk]["accounts"])
        assert accounts == {"taxable", "roth_ira"}, (
            f"{tk} accounts: expected both, got {accounts}"
        )
    assert set(aggregated["IBIT"]["accounts"]) == {"roth_ira"}
    assert set(aggregated["MSFT"]["accounts"]) == {"taxable"}
    print("PASS test_tickers_present")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 3: FICO is not in any held position (live portfolio invariant).
# ═════════════════════════════════════════════════════════════════════════════

def test_no_fico_in_holdings():
    data = _load_portfolio_raw()
    positions = data.get("positions") or []
    held_tickers = {p.get("ticker", "").upper() for p in positions}
    assert "FICO" not in held_tickers, (
        f"FICO appeared in held positions; it should only ever surface as "
        f"an ADD CANDIDATE, not a holding. Holdings: {sorted(held_tickers)}"
    )
    print("PASS test_no_fico_in_holdings")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 4: NVDA aggregates 272.88 (taxable) + 27.68 (roth) shares and
#         272.88*169.18 + 27.68*188.29 cost basis from the seed.
# ═════════════════════════════════════════════════════════════════════════════

def test_nvda_aggregates_across_accounts():
    path = _seed_portfolio_file()
    aggregated, _total = CMD._load_portfolio_holdings(path=path)
    assert "NVDA" in aggregated, "NVDA missing from aggregated holdings"
    nvda = aggregated["NVDA"]
    expected_shares = 272.88 + 27.68
    assert abs(nvda["shares"] - expected_shares) < 0.001, (
        f"NVDA shares: expected {expected_shares}, got {nvda['shares']}"
    )
    expected_cb = 272.88 * 169.18 + 27.68 * 188.29
    assert abs(nvda["cost_basis"] - expected_cb) < 0.01, (
        f"NVDA cost_basis: expected {expected_cb}, got {nvda['cost_basis']}"
    )
    # Aggregation must show both accounts
    assert "taxable" in nvda["accounts"]
    assert "roth_ira" in nvda["accounts"]
    print("PASS test_nvda_aggregates_across_accounts")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 5: AMZN aggregates 188.25 + 22.20 = 210.45 shares from the seed.
# ═════════════════════════════════════════════════════════════════════════════

def test_amzn_aggregates_across_accounts():
    path = _seed_portfolio_file()
    aggregated, _total = CMD._load_portfolio_holdings(path=path)
    assert "AMZN" in aggregated, "AMZN missing from aggregated holdings"
    amzn = aggregated["AMZN"]
    expected_shares = 188.25 + 22.20
    assert abs(amzn["shares"] - expected_shares) < 0.001, (
        f"AMZN shares: expected {expected_shares}, got {amzn['shares']}"
    )
    expected_cb = 188.25 * 181.38 + 22.20 * 248.46
    assert abs(amzn["cost_basis"] - expected_cb) < 0.01, (
        f"AMZN cost_basis: expected {expected_cb}, got {amzn['cost_basis']}"
    )
    assert "taxable" in amzn["accounts"]
    assert "roth_ira" in amzn["accounts"]
    print("PASS test_amzn_aggregates_across_accounts")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 6: Total cost basis = sum of shares * avg_cost over all seeded rows.
# ═════════════════════════════════════════════════════════════════════════════

def test_total_cost_basis_sums_rows():
    path = _seed_portfolio_file()
    _aggregated, total_cb = CMD._load_portfolio_holdings(path=path)
    expected = _seed_total_cb()
    assert abs(total_cb - expected) < 0.01, (
        f"Total cost basis: expected ${expected:,.2f}, got "
        f"${total_cb:,.2f} (diff ${total_cb - expected:,.2f})"
    )
    print(f"PASS test_total_cost_basis_sums_rows "
          f"(${total_cb:,.2f} vs seed ${expected:,.2f})")


# ═════════════════════════════════════════════════════════════════════════════
# TEST 7: compounder_audit produces a row per unique ticker (17),
#         confirming aggregation collapses NVDA and AMZN.
# ═════════════════════════════════════════════════════════════════════════════

def test_audit_renders_real_position_count():
    restore_persist = _isolate_persistence()
    restore_score = _patch_score(_stub_score)
    try:
        path = _seed_portfolio_file()
        aggregated, _ = CMD._load_portfolio_holdings(path=path)
        # Use stub prices = 100 for all -- weight calc still works, and
        # the test only cares about row count, not weight values.
        prices = {tk: 100.0 for tk in aggregated}
        holdings_dict = CMD._aggregated_holdings_to_weight_dict(
            aggregated, prices
        )
        assert len(holdings_dict) == 17, (
            f"Expected 17 unique-ticker holdings, got {len(holdings_dict)}: "
            f"{sorted(holdings_dict)}"
        )
        result = CMP.compounder_audit(
            holdings_dict,
            include_add_candidates=False,
            include_macro=False,
        )
        raw_positions = (result.get("raw") or {}).get("positions") or []
        assert len(raw_positions) == 17, (
            f"Expected 17 audit rows (16 taxable tickers + IBIT, NVDA and "
            f"AMZN aggregated), got {len(raw_positions)}"
        )
        result_tickers = {p.get("ticker") for p in raw_positions}
        for tk in sorted(_UNIQUE_TICKERS):
            assert tk in result_tickers, (
                f"Ticker {tk} missing from audit output rows"
            )
        # FICO must NOT appear in held positions (24.5 invariant)
        assert "FICO" not in result_tickers, (
            "FICO appeared in audit POSITIONS rows -- it is not held"
        )
        print("PASS test_audit_renders_real_position_count")
    finally:
        restore_score()
        restore_persist()


# ═════════════════════════════════════════════════════════════════════════════
# TEST 8: BTC and IBIT have the tail-hedge notes marker (live portfolio).
# ═════════════════════════════════════════════════════════════════════════════

def test_btc_ibit_marked_tail_hedge():
    data = _load_portfolio_raw()
    positions = data.get("positions") or []
    by_ticker = {p["ticker"]: p for p in positions if p.get("ticker") in ("BTC", "IBIT")}
    assert "BTC" in by_ticker, "BTC missing from portfolio.json"
    assert "IBIT" in by_ticker, "IBIT missing from portfolio.json"

    for tk in ("BTC", "IBIT"):
        notes = (by_ticker[tk].get("notes") or "").lower()
        assert "tail hedge" in notes, (
            f"{tk} missing 'tail hedge' marker in notes: {by_ticker[tk].get('notes')!r}"
        )

    # Also verify compounder_score's crypto/ETF short-circuit catches both
    # (defense in depth -- the notes are documentation; the runtime
    # protection is in compounder.py:1134's _CRYPTO_NATIVE_TICKERS check).
    btc_score = CMP.compounder_score("BTC")
    assert btc_score.get("scoreable") is False, (
        f"compounder_score('BTC') should return scoreable=False; got "
        f"{btc_score.get('scoreable')!r}"
    )
    ibit_score = CMP.compounder_score("IBIT")
    assert ibit_score.get("scoreable") is False, (
        f"compounder_score('IBIT') should return scoreable=False; got "
        f"{ibit_score.get('scoreable')!r}"
    )
    print("PASS test_btc_ibit_marked_tail_hedge")


# ═════════════════════════════════════════════════════════════════════════════
# Runner
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    tests = [
        test_seeded_holdings_aggregate_to_unique_tickers,
        test_tickers_present,
        test_no_fico_in_holdings,
        test_nvda_aggregates_across_accounts,
        test_amzn_aggregates_across_accounts,
        test_total_cost_basis_sums_rows,
        test_audit_renders_real_position_count,
        test_btc_ibit_marked_tail_hedge,
    ]
    passed = 0
    failed = 0
    for t in tests:
        try:
            t()
            passed += 1
        except Exception as e:
            import traceback as _tb
            print(f"FAIL {t.__name__}: {e}")
            _tb.print_exc()
            failed += 1
    print(f"\nResults: {passed} passed, {failed} failed")
    sys.exit(0 if failed == 0 else 1)
