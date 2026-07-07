"""Anti-wedge: a build/mutating turn must NOT trigger the fab-guard re-spawn retries.

_turn_did_build() is the gate. It must be True for file edits / engineer dispatch /
git mutations (so the retries are skipped -> no 900s->1500s wedge, no double-build)
and False for read-only/grade/price turns (so normal fab-guard retries still run).
"""
from __future__ import annotations
import iron_mind_telegram as TG


def test_build_tools_detected():
    assert TG._turn_did_build([{"name": "Edit", "args": {}}])
    assert TG._turn_did_build([{"name": "Write"}])
    assert TG._turn_did_build([{"name": "MultiEdit"}])
    assert TG._turn_did_build([{"name": "self_fix"}])
    assert TG._turn_did_build([{"name": "claude_engineer"}])


def test_git_mutation_via_bash_detected():
    for cmd in ("git commit -m x", "git push origin main", "gh pr merge 17",
                "git rebase origin/main", "git reset --hard HEAD"):
        assert TG._turn_did_build([{"name": "Bash", "args": {"command": cmd}}]), cmd


def test_readonly_turns_not_flagged():
    assert not TG._turn_did_build([{"name": "Bash", "args": {"command": "ls -la"}}])
    assert not TG._turn_did_build([{"name": "Bash", "args": {"command": "git status"}}])
    assert not TG._turn_did_build([{"name": "mcp__ironmind__compounder_score", "args": {}}])
    assert not TG._turn_did_build([{"name": "mcp__ironmind__get_household"}])
    assert not TG._turn_did_build([])
    assert not TG._turn_did_build(None)


def test_failsafe_on_malformed_toolcall():
    # a non-dict tool-call entry -> .get raises -> treat as build (skip retries),
    # never risk a re-spawn on garbage.
    assert TG._turn_did_build([42]) is True
