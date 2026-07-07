"""2026-07-02 — the 'sovereign allocator' fabrication kill.

The old calculate_optimal_allocation() returned a HARDCODED rotation (sell IBIT/MELI/
CPRT/MSFT, buy NVDA/ASML at frozen prices, a frozen -$542 loss) dressed as a live audit,
and fed that fiction to the oracle so the 'verdict' rubber-stamped trades nothing analyzed.
It is deleted. The honest replacement (_sovereign_live_audit) grades the ACTUAL live book
and invents NOTHING. These tests lock that:
  1. It emits NO BUY/SELL order text — ever.
  2. Ungradeable names are stated honestly, never given a fabricated grade.
  3. Stale-fundamental names are flagged, not shown as a clean verdict.
  4. An unreadable/empty book refuses to audit — no fabricated plan.
"""
from __future__ import annotations
import iron_mind_commands as C
import iron_mind_compounder as CMP


def _wire(monkeypatch, listing, grades):
    monkeypatch.setattr(C, "_compute_portfolio_listing_34", lambda *a, **k: listing)
    monkeypatch.setattr(CMP, "compounder_score_batch",
                        lambda tickers, fresh=True: {"ok": True, "grades": grades})


def _listing(*tickers):
    return {"as_of": "2026-07-01", "total_value": 250000.0,
            "positions": [{"ticker": t, "weight_pct": 10.0} for t in tickers]}


def test_never_emits_buy_sell_orders(monkeypatch):
    _wire(monkeypatch, _listing("NVDA", "AMZN"),
          [{"ticker": "NVDA", "grade": "A", "composite": 88.0},
           {"ticker": "AMZN", "grade": "A-", "composite": 82.0}])
    out = C._sovereign_live_audit()
    low = out.lower()
    # No execution-order language and no fabricated dollar orders.
    assert "buy $" not in low and "sell $" not in low
    assert "orders to execute" not in low
    assert "no orders emitted" in low and "not an execution plan" in low.replace("*", "")


def test_ungraded_named_honestly_not_invented(monkeypatch):
    _wire(monkeypatch, _listing("NVDA", "BTC"),
          [{"ticker": "NVDA", "grade": "A", "composite": 88.0},
           {"ticker": "BTC", "grade": None, "composite": None, "error": "no fundamentals"}])
    out = C._sovereign_live_audit()
    assert "BTC" in out and "no fundamentals" in out
    assert "Not graded" in out


def test_stale_name_flagged(monkeypatch):
    _wire(monkeypatch, _listing("MU"),
          [{"ticker": "MU", "grade": "B", "composite": 60.0, "stale": True}])
    out = C._sovereign_live_audit()
    assert "STALE" in out and "MU" in out
    assert "refresh" in out.lower()


def test_veto_flags_surface(monkeypatch):
    _wire(monkeypatch, _listing("XYZ"),
          [{"ticker": "XYZ", "grade": "C", "composite": 50.0,
            "veto_flags": ["VETO_THESIS_BREAK"]}])
    out = C._sovereign_live_audit()
    assert "VETO_THESIS_BREAK" in out


def test_empty_book_refuses_no_fabrication(monkeypatch):
    monkeypatch.setattr(C, "_compute_portfolio_listing_34", lambda *a, **k: {"positions": []})
    out = C._sovereign_live_audit()
    assert "refus" in out.lower() and "unavailable or empty" in out.lower()


def test_retired_tool_is_gone():
    import iron_mind_tools as T
    assert "calculate_optimal_allocation" not in T.TOOL_IMPLS
    assert not any(s.get("name") == "calculate_optimal_allocation" for s in T.TOOL_SCHEMAS)


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
