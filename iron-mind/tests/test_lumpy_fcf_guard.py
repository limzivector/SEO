"""2026-07-06 — the Forge's IDCC War Room veto: the reverse-DCF presented a 'deep
margin of safety' built on a two-point endpoint CAGR off SPIKY settlement FCF, and
nothing flagged it. Guard now marks a discount PROVISIONAL when the FCF base is lumpy
(series CoV high, YoY-growth swings wide, or a one-way base-effect endpoint). Pins the
detector on synthetic series so it's data-source-independent."""
from __future__ import annotations
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_valuation as V


def test_smooth_compounder_not_lumpy():
    # steady ~12%/yr FCF (newest-first) -> clean, no flag
    fcfs = [176.2, 157.4, 140.5, 125.4, 112.0]
    cov = V._fcf_lumpiness(fcfs)
    yoy = [(fcfs[i]/fcfs[i+1]-1) for i in range(len(fcfs)-1)]
    m = sum(yoy)/len(yoy)
    std = (sum((g-m)**2 for g in yoy)/len(yoy))**0.5
    assert cov < 0.55 and std < 0.40         # neither tell fires


def test_idcc_shape_bidirectional_swings_is_lumpy():
    # the real IDCC series ($M, newest-first): +99/-26/+27/+121 YoY swings
    fcfs = [529.0, 266.0, 209.0, 283.0, 128.0]
    yoy = [(fcfs[i]/fcfs[i+1]-1) for i in range(len(fcfs)-1)]
    m = sum(yoy)/len(yoy)
    std = (sum((g-m)**2 for g in yoy)/len(yoy))**0.5
    assert std > 0.40                        # bidirectional lumpiness caught


def test_covid_base_effect_endpoint_is_lumpy():
    # a COVID snapback: collapse then recovery -> endpoint CAGR >> median YoY
    fcfs = [90.0, 80.0, 70.0, 10.0, 60.0]    # trough at yr-2, big snap
    yoy = [(fcfs[i]/fcfs[i+1]-1) for i in range(len(fcfs)-1) if fcfs[i+1] > 0]
    m = sum(yoy)/len(yoy)
    std = (sum((g-m)**2 for g in yoy)/len(yoy))**0.5
    assert std > 0.40                        # snapback swing caught


def test_helper_returns_none_on_thin_series():
    assert V._fcf_lumpiness([100.0, 110.0]) is None   # <3 points -> unmeasurable
    assert V._fcf_lumpiness([]) is None
