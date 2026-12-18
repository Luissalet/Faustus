"""The closing audit of an unattended run names the failures its own last test run left."""
import pytest

import src.agent_loop as al
from tests.test_agent_loop_contract_criteria import _text, _tool, loop  # noqa: F401 - `loop` is a fixture

FAILING = (
    "test_loads (pkg.Tests) ... ok\n"
    "======================================================================\n"
    "FAIL: test_keeps_empty (pkg.Tests)\n"
    "----------------------------------------------------------------------\n"
    "AssertionError: 'a' not found in {'b'}\n\n"
    "----------------------------------------------------------------------\n"
    "Ran 3 tests in 0.010s\n\nFAILED (failures=1)\n"
)
PASSING = "Ran 3 tests in 0.010s\n\nOK\n"


def _exec(output):
    async def run(block, *a, **k):
        return block.tool_type, {"output": output, "exit_code": 0}
    return run


def _audit(loop, monkeypatch, command, output):
    monkeypatch.setattr(al, "execute_tool_block", _exec(output), raising=False)
    seen, _events = loop([_tool("bash", command), _text("Done."), _text("Checked.")],
                         user="Change the loader in app.py so that it accepts folders without a marker file.")
    return seen[2][-1]["content"]


def test_a_change_followed_by_a_failing_run_is_named_at_the_audit(loop, monkeypatch):
    audit = _audit(loop, monkeypatch, "echo fixed > app.py && python -m unittest 2>&1 | tail -20", FAILING)
    assert "Failures remain unexplained in the checks this task ran" in audit
    assert "`unittest` ended with `FAILED (failures=1) [tests run: 3]`" in audit
    assert "`test_keeps_empty (pkg.Tests)`" in audit


@pytest.mark.parametrize("command,output", [
    ("echo fixed > app.py && python -m unittest 2>&1 | tail -20", PASSING),   # the run ended green
    ("python -m unittest 2>&1 | tail -20", FAILING),                          # nothing was changed
])
def test_no_note_without_a_change_or_without_failures(loop, monkeypatch, command, output):
    assert "Failures remain unexplained" not in _audit(loop, monkeypatch, command, output)
