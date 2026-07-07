"""iron_mind_tg_format — the shared Telegram aesthetic toolkit. Locks the primitives so every
agent message renders through one consistent, plain-text, never-crashing look."""
from __future__ import annotations
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import iron_mind_tg_format as F


def test_money_pct_num_never_crash_on_garbage():
    assert F.money(4450) == "$4,450" and F.money(4450.7) == "$4,451"
    assert F.money(None) == "—" and F.money("x") == "—"
    assert F.pct(11.7) == "11.7%" and F.pct(11.0) == "11%" and F.pct(None) == "—"
    assert F.num(1234567) == "1,234,567" and F.num(None) == "—"


def test_bar_scales_and_clamps():
    assert F.bar(5, 10, 10) == "▓▓▓▓▓░░░░░"
    assert F.bar(10, 10, 10) == "▓" * 10
    assert F.bar(0, 10, 10) == "░" * 10
    assert F.bar(3, 0, 8) == "░" * 8          # zero max -> empty, no divide-by-zero
    assert F.bar("x", 10, 8) == "░" * 8       # garbage -> empty, no crash


def test_kv_aligns_into_a_column():
    a, b = F.kv("Conversion", "11.7%"), F.kv("Median quote", "$4,450")
    # both values start at the same column (label left-padded to the same width)
    assert a.index("11.7%") == b.index("$4,450")


def test_card_assembles_header_body_footer_plain_text():
    out = F.card(icon=F.UP, title="Weekly Brief", subtitle="last 180d",
                 body_lines=[F.kv("Conversion", "11.7%")], footer_text="do the thing")
    assert "📈  WEEKLY BRIEF" in out and "last 180d" in out
    assert "Conversion" in out and "💡  do the thing" in out
    assert F.RULE_CH in out
    assert "*" not in out and "_" not in out and "{" not in out   # plain text, no markdown, no dict dump


def test_brand_head_and_trend():
    assert "VECTOR" in F.brand_head("vector") and "BMG" in F.brand_head("bmg")
    assert F.trend(5) == F.UP and F.trend(-2) == F.DOWN and F.trend(0) == F.FLAT and F.trend("x") == F.FLAT
