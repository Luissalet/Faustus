from src.chain_failure_hint import hint

MIXED = {
    "output": "Traceback (most recent call last):\n  File \"check.py\", line 3\nAssertionError: empty range\n....\n4 passed in 0.02s",
    "exit_code": 0,
}


def test_failed_step_inside_a_successful_chain_is_named():
    note = hint("bash", '{"command": "python check.py; pytest -q"}', MIXED)
    assert note and "AssertionError: empty range" in note


def test_no_note_when_the_chain_failed_or_output_is_clean():
    assert hint("bash", {"command": "python check.py; pytest -q"}, {**MIXED, "exit_code": 1}) is None
    assert hint("bash", {"command": "python check.py && pytest -q"}, {"output": "4 passed", "exit_code": 0}) is None


def test_reading_a_log_with_an_old_traceback_is_not_a_failure():
    assert hint("bash", {"command": "cat app.log | tail -50"}, MIXED) is None
    assert hint("bash", {"command": "cd /app && grep -n Error run.log"}, MIXED) is None


def test_single_command_and_other_tools_get_no_note():
    assert hint("bash", {"command": "python check.py"}, MIXED) is None
    assert hint("read_file", {"path": "x"}, MIXED) is None

def test_missing_status_is_not_a_successful_chain():
    assert hint("bash", "check; finish", {"output": MIXED["output"]}) is None
