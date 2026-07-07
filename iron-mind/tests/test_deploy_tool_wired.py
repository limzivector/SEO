"""2026-06-14 -- the whole-portfolio builder must be callable by the brain.

The 6/13 21:47 timeout ("you decide the final portfolio" -> 720s deadline-kill,
no answer) had a concrete root cause: compounder_deploy -- the ONE deterministic,
bounded call that builds an entire book (warm rank + Kelly sizing + shares + kill
triggers) -- was registered in the IMPLS dict but had NO schema and was NOT in the
wealth toolset. So the brain could not call it and instead free-styled 15+
sequential SEC/Finviz grades, blowing the 600s subprocess wall.

These pins lock the wiring in: schema present, in the wealth toolset, in the
schema index, and the doctrine routes portfolio-build requests to it.
"""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)


def test_compounder_deploy_has_schema_and_impl():
    import iron_mind_compounder as C
    names = [s.get("name") for s in C.COMPOUNDER_TOOL_SCHEMAS]
    assert "compounder_deploy" in names, "deploy must have a callable schema"
    assert "compounder_deploy" in C.COMPOUNDER_TOOL_IMPLS
    # schema must require capital_usd and expose n_positions
    sch = next(s for s in C.COMPOUNDER_TOOL_SCHEMAS if s["name"] == "compounder_deploy")
    props = sch["parameters"]["properties"]
    assert "capital_usd" in props and "capital_usd" in sch["parameters"]["required"]
    assert "n_positions" in props
    print("PASS test_compounder_deploy_has_schema_and_impl")


def test_compounder_deploy_in_wealth_toolset_and_index():
    import iron_mind_telegram as TG
    assert "compounder_deploy" in TG.WEALTH_TOOL_NAMES
    assert "compounder_deploy" in TG.SCHEMA_IDX, \
        "if it's not in SCHEMA_IDX the brain can't actually call it"
    print("PASS test_compounder_deploy_in_wealth_toolset_and_index")


def test_doctrine_routes_portfolio_build_to_one_call():
    import iron_mind_telegram as TG
    sysmsg = TG.IM_SYSTEM
    assert "BUILD/DECIDE THE WHOLE PORTFOLIO" in sysmsg
    assert "compounder_deploy" in sysmsg
    # it must explicitly forbid the 15-grade free-style that blew the wall
    assert "one-by-one" in sysmsg or "hand-grad" in sysmsg
    print("PASS test_doctrine_routes_portfolio_build_to_one_call")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
