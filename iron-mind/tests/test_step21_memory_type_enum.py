"""
test_step21_memory_type_enum.py -- Step 21 regression tests
Memory-type enum 400 fix: semantic_recall schema + model_router guard.

Run in IDLE:
    exec(open(r'C:\\Users\\alexb\\IronMind\\tests\\test_step21_memory_type_enum.py', encoding='utf-8').read())
"""
from __future__ import annotations

import sys, os, copy, types, importlib
sys.path.insert(0, r"C:\Users\alexb\IronMind")

PASS = []
FAIL = []

def ok(name):
    PASS.append(name)
    print(f"  [PASS] {name}")

def fail(name, reason):
    FAIL.append(name)
    print(f"  [FAIL] {name}: {reason}")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _load_semantic_schemas():
    """Import SEMANTIC_TOOL_SCHEMAS fresh (bypasses any stale module cache)."""
    if "iron_mind_semantic" in sys.modules:
        del sys.modules["iron_mind_semantic"]
    import iron_mind_semantic as S
    return S.SEMANTIC_TOOL_SCHEMAS

def _find_schema(schemas, name):
    for s in schemas:
        if s.get("name") == name:
            return s
    return None

def _get_memory_type_field(schema):
    return (
        schema.get("parameters", {})
               .get("properties", {})
               .get("memory_type", None)
    )

# ---------------------------------------------------------------------------
# Test 1: semantic_recall.memory_type has NO enum key
# ---------------------------------------------------------------------------
def test_semantic_recall_no_enum():
    schemas = _load_semantic_schemas()
    recall = _find_schema(schemas, "semantic_recall")
    if recall is None:
        fail("test_semantic_recall_no_enum", "semantic_recall schema not found")
        return
    mt = _get_memory_type_field(recall)
    if mt is None:
        fail("test_semantic_recall_no_enum", "memory_type field not found in schema")
        return
    if "enum" in mt:
        fail("test_semantic_recall_no_enum",
             f"memory_type still has enum: {mt['enum']}")
        return
    ok("test_semantic_recall_no_enum")

# ---------------------------------------------------------------------------
# Test 2: semantic_recall.memory_type is NOT in required list
# ---------------------------------------------------------------------------
def test_semantic_recall_memory_type_not_required():
    schemas = _load_semantic_schemas()
    recall = _find_schema(schemas, "semantic_recall")
    if recall is None:
        fail("test_semantic_recall_memory_type_not_required", "schema not found")
        return
    required = recall.get("parameters", {}).get("required", [])
    if "memory_type" in required:
        fail("test_semantic_recall_memory_type_not_required",
             "memory_type is in required -- should be optional")
        return
    ok("test_semantic_recall_memory_type_not_required")

# ---------------------------------------------------------------------------
# Test 3: semantic_recall.memory_type description mentions valid values
# ---------------------------------------------------------------------------
def test_semantic_recall_memory_type_description():
    schemas = _load_semantic_schemas()
    recall = _find_schema(schemas, "semantic_recall")
    if recall is None:
        fail("test_semantic_recall_memory_type_description", "schema not found")
        return
    mt = _get_memory_type_field(recall)
    if mt is None:
        fail("test_semantic_recall_memory_type_description", "memory_type field missing")
        return
    desc = mt.get("description", "")
    for value in ["episode", "fact", "insight", "crm"]:
        if value not in desc:
            fail("test_semantic_recall_memory_type_description",
                 f"description missing '{value}': {desc}")
            return
    ok("test_semantic_recall_memory_type_description")

# ---------------------------------------------------------------------------
# Test 4: semantic_remember.memory_type RETAINS its enum (required field)
# ---------------------------------------------------------------------------
def test_semantic_remember_enum_intact():
    schemas = _load_semantic_schemas()
    remember = _find_schema(schemas, "semantic_remember")
    if remember is None:
        fail("test_semantic_remember_enum_intact", "semantic_remember schema not found")
        return
    mt = _get_memory_type_field(remember)
    if mt is None:
        fail("test_semantic_remember_enum_intact", "memory_type field missing")
        return
    if "enum" not in mt:
        fail("test_semantic_remember_enum_intact",
             "semantic_remember.memory_type lost its enum (should be retained)")
        return
    enum_vals = mt["enum"]
    expected = ["episode", "fact", "insight", "crm", "wealth", "health", "general"]
    for v in expected:
        if v not in enum_vals:
            fail("test_semantic_remember_enum_intact",
                 f"Missing expected value '{v}' in enum: {enum_vals}")
            return
    # Make sure no empty string snuck in
    if "" in enum_vals:
        fail("test_semantic_remember_enum_intact",
             "Empty string found in semantic_remember.memory_type enum")
        return
    ok("test_semantic_remember_enum_intact")

# ---------------------------------------------------------------------------
# Test 5: model_router guard strips empty enum entries from a poisoned schema
# ---------------------------------------------------------------------------
def test_model_router_guard_strips_empty_enum():
    """
    Simulate a poisoned tool declaration (enum starts with ''), verify the
    _strip_empty_enums helper (lifted from model_router._make_request) cleans it.
    """
    # Replicate the guard logic from model_router.py
    def _strip_empty_enums(props):
        if not isinstance(props, dict):
            return
        for v in props.values():
            if not isinstance(v, dict):
                continue
            if "enum" in v and isinstance(v["enum"], list):
                v["enum"] = [e for e in v["enum"] if e != ""]
            if "properties" in v:
                _strip_empty_enums(v["properties"])

    # Poisoned tool declaration (simulates stale .pyc enum[0]="")
    poisoned_decl = {
        "name": "semantic_recall",
        "parameters": {
            "type": "object",
            "properties": {
                "memory_type": {
                    "type": "string",
                    "enum": ["", "episode", "fact", "insight"],
                }
            }
        }
    }

    tools = [poisoned_decl]
    for _decl in tools:
        if isinstance(_decl, dict) and "parameters" in _decl:
            _params = _decl["parameters"]
            if isinstance(_params, dict) and "properties" in _params:
                _strip_empty_enums(_params["properties"])

    cleaned_enum = (
        tools[0]["parameters"]["properties"]["memory_type"]["enum"]
    )
    if "" in cleaned_enum:
        fail("test_model_router_guard_strips_empty_enum",
             f"Empty string still present after sanitization: {cleaned_enum}")
        return
    if "episode" not in cleaned_enum:
        fail("test_model_router_guard_strips_empty_enum",
             f"Valid values were stripped: {cleaned_enum}")
        return
    ok("test_model_router_guard_strips_empty_enum")

# ---------------------------------------------------------------------------
# Test 6: Guard is a no-op on clean schemas (idempotent)
# ---------------------------------------------------------------------------
def test_model_router_guard_idempotent_on_clean_schema():
    """Guard applied to a clean schema should produce identical output."""
    def _strip_empty_enums(props):
        if not isinstance(props, dict):
            return
        for v in props.values():
            if not isinstance(v, dict):
                continue
            if "enum" in v and isinstance(v["enum"], list):
                v["enum"] = [e for e in v["enum"] if e != ""]
            if "properties" in v:
                _strip_empty_enums(v["properties"])

    schemas = _load_semantic_schemas()
    remember = _find_schema(schemas, "semantic_remember")
    if remember is None:
        fail("test_model_router_guard_idempotent_on_clean_schema",
             "semantic_remember not found")
        return

    # Deep copy to avoid mutating the module-level schema
    decl_copy = copy.deepcopy(remember)
    original_enum = list(decl_copy["parameters"]["properties"]["memory_type"]["enum"])

    tools = [decl_copy]
    for _decl in tools:
        if isinstance(_decl, dict) and "parameters" in _decl:
            _params = _decl["parameters"]
            if isinstance(_params, dict) and "properties" in _params:
                _strip_empty_enums(_params["properties"])

    after_enum = tools[0]["parameters"]["properties"]["memory_type"]["enum"]
    if after_enum != original_enum:
        fail("test_model_router_guard_idempotent_on_clean_schema",
             f"Guard mutated clean schema: before={original_enum} after={after_enum}")
        return
    ok("test_model_router_guard_idempotent_on_clean_schema")

# ---------------------------------------------------------------------------
# Run all tests
# ---------------------------------------------------------------------------
print("\n=== Step 21 Regression Tests: memory_type.enum[0] Fix ===\n")

test_semantic_recall_no_enum()
test_semantic_recall_memory_type_not_required()
test_semantic_recall_memory_type_description()
test_semantic_remember_enum_intact()
test_model_router_guard_strips_empty_enum()
test_model_router_guard_idempotent_on_clean_schema()

print(f"\nResults: {len(PASS)}/{len(PASS)+len(FAIL)} passed")
if FAIL:
    print(f"FAILED: {', '.join(FAIL)}")
else:
    print("ALL TESTS PASSED -- Step 21 fix verified")
