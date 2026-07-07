"""
tests/test_invoke_specialist_dict_input.py -- Regression for slice-on-dict bug.

Locks in the 2026-05-31 fix in iron_mind_specialists.invoke_specialist:
passing a non-string task_input (e.g. dict) must NOT raise
'KeyError: slice(None, 300, None)' when the perf logger slices
task_input_preview / summary.

Root cause: dict[:300] raises KeyError because dicts treat the slice
object as a key lookup. The fix coerces task_input to a JSON string up
front and wraps the downstream preview/summary/chain_input slices in
str(...).
"""
from __future__ import annotations

import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import iron_mind_specialists as ims


def _stub_agent_fn(_prompt):
    return ("stub-reply-from-test", [])


def test_dict_task_input_does_not_raise_keyerror():
    ims._AGENT_FN = _stub_agent_fn
    reg = ims._load_registry()
    names = list((reg.get("specialists") or {}).keys())
    assert names, "no specialists registered — registry empty"
    name = next((n for n in names if n not in ("dispatch_specialist", "invoice_draft_specialist")), names[0])

    payload = {"goal": "draft estimate", "client": "ACME", "items": [1, 2, 3]}
    result = ims.invoke_specialist(name, task_input=payload)

    assert isinstance(result, dict), f"expected dict result, got {type(result).__name__}"
    assert "error" in result
    assert "KeyError" not in (result.get("error") or ""), (
        f"slice-on-dict regression: {result.get('error')!r}"
    )


def test_list_task_input_does_not_raise_keyerror():
    ims._AGENT_FN = _stub_agent_fn
    reg = ims._load_registry()
    names = list((reg.get("specialists") or {}).keys())
    assert names, "no specialists registered — registry empty"
    name = next((n for n in names if n not in ("dispatch_specialist", "invoice_draft_specialist")), names[0])

    payload = ["one", "two", {"three": 3}]
    result = ims.invoke_specialist(name, task_input=payload)

    assert isinstance(result, dict)
    assert "KeyError" not in (result.get("error") or "")


if __name__ == "__main__":
    test_dict_task_input_does_not_raise_keyerror()
    test_list_task_input_does_not_raise_keyerror()
    print("OK — invoke_specialist tolerates non-string task_input")
