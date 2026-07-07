"""2026-07-01 — Close the calibration->sizing loop in the AUTONOMOUS cycle.

position_sizing_guidance (grade x calibration verdict x velocity x household
weight -> target-weight range, refusing on stale/degraded grades) plus
portfolio_plan/portfolio_stress were exposed to the CHAT brain on 7/1 but the
trader cycle — the brain that actually places orders — could not call them:
it sized on conviction language alone. Pins:
  - the three sizing tools are in the trader's IRONMIND_ANALYSIS allowlist,
  - they resolve to mcp__ironmind__* names in IRONMIND_TOOLS,
  - they are actually exposed by the ironmind MCP (WEALTH_TOOL_NAMES), so the
    allowlist never points at a tool the server doesn't serve (stranded-tool
    class, see forge_warroom 6/21),
  - the cycle prompt directs the brain to size within the guidance range,
  - the trade-deny wall is untouched (no order tool leaked in).
"""
from __future__ import annotations
import os
import re
import sys

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_trader as TR

SIZING = ["position_sizing_guidance", "portfolio_plan", "portfolio_stress"]


def test_sizing_tools_in_trader_allowlist():
    for t in SIZING:
        assert t in TR.IRONMIND_ANALYSIS, f"{t} missing from trader IRONMIND_ANALYSIS"
        assert f"mcp__ironmind__{t}" in TR.IRONMIND_TOOLS


def test_sizing_tools_served_by_ironmind_mcp():
    # The MCP server's CURATED list = OPS + WEALTH names from iron_mind_telegram.
    # Parse the source instead of importing it (importing boots the whole brain).
    src = open(os.path.join(BASE_DIR, "iron_mind_telegram.py"), encoding="utf-8").read()
    m = re.search(r"WEALTH_TOOL_NAMES\s*=\s*\[(.*?)\n\]", src, re.S)
    assert m, "WEALTH_TOOL_NAMES not found"
    for t in SIZING:
        assert f'"{t}"' in m.group(1), f"{t} allowlisted in trader but not served by the MCP"


def test_cycle_prompt_directs_measured_sizing():
    src = open(os.path.join(BASE_DIR, "iron_mind_trader.py"), encoding="utf-8").read()
    assert "position_sizing_guidance(ticker)" in src, "cycle prompt lost the sizing directive"
    assert "SIZE OFF THE MEASURED RECORD" in src


def test_trade_deny_wall_untouched():
    assert "mcp__robinhood-trading__place_equity_order" in TR.RH_TRADE_DENY
    for t in TR.IRONMIND_ANALYSIS:
        assert "order" not in t and "execute" not in t


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
