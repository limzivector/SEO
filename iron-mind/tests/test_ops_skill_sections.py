"""2026-06-15 -- the ops skill loader must actually serve every section its
specialists ask for.

The bug: _SPECIALISTS referenced sections (6.1, 6.4, 6.5, 8.1, 7.2) that were
not in the loader's SECTIONS map, and _build_prompt silently skips missing keys
(`if skey in sections`). So the invoice + estimate specialists booted WITHOUT
the payment flow / payment-received / Stripe architecture / sign-off pipeline /
email-content-rules context they were written to include -- a silent quality
hole. The doc also had a DUPLICATE '### 6.4' so the key was ambiguous.

These pins lock the loader and its referenced manual together so neither can
drift without a red test.
"""
from __future__ import annotations
import os
import re
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_skill_loader as L


def test_every_specialist_section_resolves():
    secs = L.get_sections(force_refresh=True)
    missing = {}
    for sp in L._SPECIALISTS:
        miss = [s for s in sp["sections"] if s not in secs]
        if miss:
            missing[sp["name"]] = miss
    assert not missing, f"specialists reference sections the loader cannot serve: {missing}"
    print("PASS test_every_specialist_section_resolves")


def test_no_duplicate_section_headers_in_manual():
    txt = open(L.SKILL_FILE, encoding="utf-8").read()
    heads = re.findall(r"^###\s+(\d+(?:\.\d+)+)\s", txt, re.MULTILINE)
    dupes = sorted({h for h in heads if heads.count(h) > 1})
    assert not dupes, f"duplicate subsection headers make get_skill_section ambiguous: {dupes}"
    print("PASS test_no_duplicate_section_headers_in_manual")


def test_referenced_section_keys_in_prose_exist():
    # any "(§N.N)" cross-reference in the manual should point at a real header.
    txt = open(L.SKILL_FILE, encoding="utf-8").read()
    have = set(re.findall(r"^#{2,3}\s+§?(\d+(?:\.\d+)*)\s", txt, re.MULTILINE))
    refs = set(re.findall(r"§(\d+\.\d+)\b", txt))
    # only check refs that look like real subsection cites; allow a small ignore
    broken = sorted(r for r in refs if r not in have)
    assert not broken, f"prose cites sections that don't exist as headers: {broken}"
    print("PASS test_referenced_section_keys_in_prose_exist")


def test_invoice_specialist_has_payment_and_signoff_context():
    secs = L.get_sections(force_refresh=True)
    inv = next(s for s in L._SPECIALISTS if s["name"] == "invoice_specialist")
    prompt = L._build_prompt(inv, secs)
    # the exact context that was silently missing before the fix
    assert "Sign-off pipeline" in prompt or "sign-off" in prompt.lower(), "invoice specialist needs the sign-off pipeline (8.1)"
    assert "Stripe" in prompt, "invoice specialist needs the Stripe payment architecture (6.5)"
    print("PASS test_invoice_specialist_has_payment_and_signoff_context")


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-q"]))
