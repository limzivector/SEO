"""The weekly self-tuning brief must render as a CLEAN Telegram message — never a raw JSON dump
(Alex 2026-07-04: "aesthetically beautiful ... this looks like shit"). Locks the deterministic
formatter + the no-brain fallback so the loop can never go ugly again."""
from __future__ import annotations
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iron_mind_self_tuning as ST

_M = {
    "vector": {"direct_n": 103, "won_n": 12, "conv_pct": 11.7, "median_total": 4450,
               "median_days_to_sign": 3.9, "signed_by_day": {"<=2": 4, "3-7": 2, "8-14": 0, ">14": 3},
               "viewed_conv_pct": 10.3, "dealer_excluded": 269},
    "bmg": {"direct_n": 77, "won_n": 13, "conv_pct": 16.9, "median_total": 6350,
            "median_days_to_sign": 0.2, "signed_by_day": {"<=2": 6, "3-7": 0, "8-14": 1, ">14": 3},
            "viewed_conv_pct": 14.5, "dealer_excluded": 0},
}


def test_brief_is_clean_never_raw_json():
    out = ST._format_brief(_M, ST._fallback_insight(_M))
    assert "{" not in out and "}" not in out and "json" not in out.lower()   # no JSON dump ever
    assert "WEEKLY SELF-TUNING BRIEF" in out
    assert "VECTOR" in out and "BMG" in out
    assert "11.7%" in out and "$4,450" in out and "$6,350" in out            # money formatted with commas
    assert "▓" in out or "░" in out                                          # the sign-timing bars render
    assert "269 dealer quotes excluded" in out
    assert "*" not in out and "_" not in out                                 # no literal markdown (send() is plaintext)


def test_bars_scale_to_the_brand_max():
    # ≤2 days is the max bucket for BMG (6) -> full bar; a 0 bucket -> empty bar.
    out = ST._format_brief({"bmg": _M["bmg"]}, "")
    lines = [l for l in out.splitlines() if "≤2 days" in l or "3–7 days" in l]
    assert "▓▓▓▓▓▓▓▓▓▓" in lines[0]        # 6/6 -> full
    assert lines[1].rstrip().endswith("0") and "▓" not in lines[1]   # 0/6 -> empty


def test_handles_missing_and_none_fields_gracefully():
    thin = {"vector": {"direct_n": 5, "won_n": 0, "conv_pct": 0.0, "median_total": 0,
                       "median_days_to_sign": None, "signed_by_day": {}, "viewed_conv_pct": None,
                       "dealer_excluded": 0}}
    out = ST._format_brief(thin, "")
    assert "Median close   —" in out                 # None close shows a dash, not "None days"
    assert "When they sign" not in out               # empty distribution -> section omitted, no crash
    assert "{" not in out


def test_fallback_insight_is_a_sentence_not_json():
    ins = ST._fallback_insight(_M)
    assert "{" not in ins and "converting" in ins and "apply" in ins.lower()
