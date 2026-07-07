from __future__ import annotations
# tests/test_step19_doctrine_resolution.py
# Step 19 regression tests -- doctrine resolution, preferences, /doctrine command logic
import json, os, copy, hashlib, sys, datetime
import pytest

BASE = os.path.join(os.path.dirname(os.path.abspath(globals().get("__file__", r"C:\Users\alexb\IronMind\tests\placeholder"))), "..", "data")
if not os.path.isdir(BASE):
    BASE = r"C:\Users\alexb\IronMind\data"
FACTS_FILE = os.path.join(BASE, "facts.json")
QUARANTINE_FILE = os.path.join(BASE, "doctrine_quarantine.json")
PREFS_FILE = os.path.join(BASE, "preferences.json")
EVOL_FILE = os.path.join(BASE, "evolution_changes.jsonl")


def load_facts():
    with open(FACTS_FILE, encoding="utf-8") as f:
        return json.load(f)["facts"]


def load_quarantine():
    with open(QUARANTINE_FILE, encoding="utf-8") as f:
        return json.load(f)


def load_prefs():
    with open(PREFS_FILE, encoding="utf-8") as f:
        return json.load(f)


# -- TEST 1: 7 new tombstones exist in facts.json --------------------------------
def test_seven_new_tombstones_present():
    facts = load_facts()
    expected_quarantine_ids = {
        "q-a1b2c3d4", "q-b2c3d4e5", "q-c3d4e5f6", "q-d4e5f6a7",
        "q-e5f6a7b8", "q-f6a7b8c9", "q-a7b8c9d0"
    }
    found = {e.get("quarantine_id") for e in facts if e.get("_quarantined")}
    missing = expected_quarantine_ids - found
    assert not missing, f"Missing tombstones: {missing}"


# -- TEST 2: 7 step-19 entries in doctrine_quarantine.json -----------------------
def test_seven_step19_entries_in_quarantine_log():
    q = load_quarantine()
    step19_entries = [e for e in q["entries"] if e.get("quarantined_by") == "cowork_step19"]
    assert len(step19_entries) == 7, f"Expected 7 step19 entries, got {len(step19_entries)}"


# -- TEST 3: Quarantine entries contain original_entry ---------------------------
def test_quarantine_entries_have_original_entry():
    q = load_quarantine()
    for entry in q["entries"]:
        assert "original_entry" in entry, f"Missing original_entry in {entry.get('quarantine_id')}"
        assert "id" in entry["original_entry"], f"original_entry missing id in {entry.get('quarantine_id')}"


# -- TEST 4: 6 facts upgraded to operator_explicit ------------------------------
def test_six_facts_upgraded_to_operator_explicit():
    facts = load_facts()
    op_facts = [e for e in facts if not e.get("_quarantined") and e.get("confirmed_by") == "operator_explicit"]
    assert len(op_facts) >= 6, f"Expected >=6 operator_explicit facts, got {len(op_facts)}"


# -- TEST 5: direct_answer_protocol_preference has correct rewritten value ------
def test_direct_answer_protocol_rewritten():
    facts = load_facts()
    entry = next((e for e in facts if not e.get("_quarantined") and e.get("key") == "direct_answer_protocol_preference"), None)
    assert entry is not None, "direct_answer_protocol_preference not found"
    assert entry["confirmed_by"] == "operator_explicit", "Not operator_explicit"
    assert "Lead with the answer" in entry["value"], f"Wrong value: {entry['value']}"
    assert "section headers" in entry["value"], "Missing section headers clause"


# -- TEST 6: compounder_portfolio_audit_protocol scoped to slash commands -------
def test_compounder_audit_protocol_rewritten():
    facts = load_facts()
    entry = next((e for e in facts if not e.get("_quarantined") and e.get("key") == "compounder_portfolio_audit_protocol"), None)
    assert entry is not None, "compounder_portfolio_audit_protocol not found"
    assert entry["confirmed_by"] == "operator_explicit"
    assert "/audit" in entry["value"] or "slash" in entry["value"].lower(), f"Value not scoped: {entry['value']}"


# -- TEST 7: tone.warmth preference updated to 'truthful and direct' ------------
def test_tone_warmth_updated():
    prefs = load_prefs()
    warmth = prefs["tone"]["warmth"]
    assert warmth["value"] == "truthful and direct", f"Wrong warmth value: {warmth['value']}"
    assert warmth["origin"] == "operator_explicit", f"Wrong origin: {warmth['origin']}"
    assert warmth["confidence"] == 1.0


# -- TEST 8: format.list_vs_prose preference rewritten --------------------------
def test_list_vs_prose_rewritten():
    prefs = load_prefs()
    lvp = prefs["format"]["list_vs_prose"]
    assert "Format follows the question" in lvp["value"], f"Wrong value: {lvp['value']}"
    assert lvp["origin"] == "operator_explicit"


# -- TEST 9: 5 preferences upgraded to operator_explicit -----------------------
def test_five_prefs_upgraded():
    prefs = load_prefs()
    op_prefs = []
    for cat, section in prefs.items():
        if not isinstance(section, dict):
            continue
        for k, v in section.items():
            if isinstance(v, dict) and v.get("origin") == "operator_explicit":
                op_prefs.append(f"{cat}.{k}")
    assert len(op_prefs) >= 5, f"Expected >=5 operator_explicit prefs, got {len(op_prefs)}: {op_prefs}"


# -- TEST 10: evolution_changes.jsonl sanitized ---------------------------------
def test_evolution_log_sanitized():
    if not os.path.exists(EVOL_FILE):
        pytest.skip("evolution_changes.jsonl not found")
    with open(EVOL_FILE, encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]
    for line in lines:
        entry = json.loads(line)
        assert entry.get("applied") != "internal_heuristics_updated", (
            f"Unsanitized entry still present: {entry.get('title','?')}"
        )
    # At least some should be news_observation_logged
    news_logged = sum(1 for l in lines if json.loads(l).get("applied") == "news_observation_logged")
    assert news_logged > 0, "No entries were sanitized to news_observation_logged"


if __name__ == "__main__":
    results = []
    tests = [
        test_seven_new_tombstones_present,
        test_seven_step19_entries_in_quarantine_log,
        test_quarantine_entries_have_original_entry,
        test_six_facts_upgraded_to_operator_explicit,
        test_direct_answer_protocol_rewritten,
        test_compounder_audit_protocol_rewritten,
        test_tone_warmth_updated,
        test_list_vs_prose_rewritten,
        test_five_prefs_upgraded,
        test_evolution_log_sanitized,
    ]
    passed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS  {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"  FAIL  {t.__name__}: {e}")
    print(f"\n{passed}/{len(tests)} passed")
    if passed < len(tests):
        sys.exit(1)
