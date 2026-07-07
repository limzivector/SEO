"""2026-06-19 — Capex/R&D Bloodhound (leading indicator of a bleeding moat).

Catches capital efficiency deteriorating BEFORE the trailing-average grade rolls over:
capex intensity rising + ROIC/cash-return falling. Pins the verdict tiers and, most
importantly, the discrimination that asset-light high-return names and healthy growth
capex are NOT false-flagged.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_bloodhound as B


def _sec(rows):
    return type("S", (), {"xbrl_capital_allocation": staticmethod(lambda t, years=6: {"years": rows})})


def _yr(fy, rev, capex, ocf, roic, rd=0):
    return {"fiscal_year": fy, "revenue": rev, "capex": capex,
            "operating_cash_flow": ocf, "roic": roic, "rd_expense": rd}


def test_rd_leg_triggers_what_capex_only_misses(monkeypatch):
    # Asset-LIGHT capex (~2% of rev, NOT rising) but R&D ballooning 15%->32% of rev
    # while ROIC falls. Capex-only would call this STABLE; the innovation (capex+R&D)
    # leg must catch it -> WARNING. This is the META/software failure mode.
    rows = [_yr(2021, 100, 2, 40, 50, rd=15), _yr(2022, 120, 3, 42, 44, rd=24),
            _yr(2023, 140, 3, 40, 36, rd=36), _yr(2024, 160, 4, 38, 30, rd=48),
            _yr(2025, 180, 4, 36, 28, rd=58)]  # rd/rev 15%->32%, roic 50->28, growth ~13%
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("SOFT")
    # capex intensity barely moved (2%->2.2%); innovation intensity jumped ~17%->34%
    assert r["capex_intensity_pct"][-1] < 4
    assert r["innovation_intensity_pct"][-1] > 30
    assert r["verdict"] in ("CAPITAL_INTENSITY_WARNING", "BLEEDING_MOAT")
    assert r["leading_flag"] is True


def test_capital_intensity_warning_msft_shape(monkeypatch):
    # capex intensity doubles, ROIC halves, revenue still growing -> WARNING
    rows = [_yr(2020, 143, 15, 60, 98), _yr(2021, 168, 21, 77, 86), _yr(2022, 198, 24, 89, 65),
            _yr(2023, 212, 28, 88, 50), _yr(2024, 245, 44, 118, 38), _yr(2025, 282, 65, 136, 36)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("MSFT")
    assert r["verdict"] == "CAPITAL_INTENSITY_WARNING"
    assert r["leading_flag"] is True
    assert r["intensity_rise_pp"] > 3 and r["roic_fall_pp"] > 10


def test_bleeding_moat_when_stalling(monkeypatch):
    # capex up, ROIC down, AND revenue stalling/decelerating -> BLEEDING
    rows = [_yr(2020, 100, 8, 30, 40), _yr(2021, 120, 12, 32, 34), _yr(2022, 130, 16, 30, 28),
            _yr(2023, 134, 20, 28, 22), _yr(2024, 136, 24, 27, 16)]  # growth decel to ~1.5%
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("X")
    assert r["verdict"] == "BLEEDING_MOAT" and r["leading_flag"] is True


def test_building_not_flagged_growth_capex(monkeypatch):
    # capex intensity rising but ROIC holding + revenue accelerating -> BUILDING (not a bleed)
    rows = [_yr(2020, 100, 10, 40, 45), _yr(2021, 140, 16, 55, 46), _yr(2022, 200, 26, 80, 47),
            _yr(2023, 300, 42, 120, 48), _yr(2024, 440, 64, 180, 49)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("GROW")
    assert r["verdict"] == "BUILDING" and r["leading_flag"] is False


def test_asset_light_high_return_stable(monkeypatch):
    # tiny capex intensity, ROIC rising -> STABLE, never flagged (the NVDA case)
    rows = [_yr(2020, 100, 1, 50, 60), _yr(2021, 160, 2, 80, 75), _yr(2022, 270, 4, 140, 90),
            _yr(2023, 400, 8, 210, 95)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("NVDA")
    assert r["verdict"] == "STABLE" and r["leading_flag"] is False


def test_leading_missing_rd_years_trimmed(monkeypatch):
    # AMZN shape: R&D parsed only from recent 10-Ks, so the 2 oldest years read rd=0
    # while later years are huge. Those 0s are MISSING (untagged), not true zeros --
    # they must be trimmed so the innovation-intensity slope isn't inflated.
    rows = [_yr(2020, 386, 40, 66, 30, rd=0), _yr(2021, 470, 61, 46, 25, rd=0),
            _yr(2022, 514, 64, 47, 20, rd=73), _yr(2023, 575, 53, 85, 18, rd=86),
            _yr(2024, 638, 83, 116, 18, rd=89), _yr(2025, 717, 132, 115, 18, rd=109)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("AMZN")
    assert r["years"][0] == 2022 and 2020 not in r["years"]   # leading rd=0 years dropped
    assert all(x > 0 for x in r["rd_intensity_pct"])          # every retained year has R&D
    assert r["innovation_intensity_pct"][-1] > 30             # the ~34% furnace is visible


def test_genuine_zero_rd_not_trimmed(monkeypatch):
    # A truly no-R&D company (e.g. a REIT/utility) reads rd=0 in ALL years -> nothing
    # to trim; the full window is kept and it's read as capex-only.
    rows = [_yr(2020, 100, 30, 40, 12, rd=0), _yr(2021, 105, 32, 41, 11, rd=0),
            _yr(2022, 110, 34, 42, 11, rd=0), _yr(2023, 115, 36, 43, 10, rd=0)]
    monkeypatch.setattr(B, "SEC", _sec(rows))
    r = B.capex_bloodhound("REIT")
    assert len(r["years"]) == 4 and r["years"][0] == 2020   # full window kept
    assert all(x == 0 for x in r["rd_intensity_pct"])


def test_insufficient_data(monkeypatch):
    monkeypatch.setattr(B, "SEC", _sec([_yr(2024, 100, 10, 40, 30), _yr(2025, 110, 11, 44, 28)]))
    assert B.capex_bloodhound("X")["verdict"] == "insufficient_data"


def test_handles_sec_error(monkeypatch):
    monkeypatch.setattr(B, "SEC", type("S", (), {
        "xbrl_capital_allocation": staticmethod(lambda t, years=6: {"_error": "XBRL incomplete"})}))
    r = B.capex_bloodhound("X")
    assert r["ok"] is False


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
