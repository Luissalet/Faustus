import pytest

from src.suite_outcome import audit_addendum, last_outcome, read

UNITTEST_FAIL = """test_load (pkg.LoaderTests) ... ok
======================================================================
FAIL: test_load_empty_dir (pkg.LoaderTests)
----------------------------------------------------------------------
AssertionError: 'x' not found in {'y'}
----------------------------------------------------------------------
Ran 24 tests in 0.225s

FAILED (failures=1)
Destroying test database for alias 'default'...
"""
UNITTEST_OK = "Ran 24 tests in 0.2s\n\nOK (skipped=2)\n"


@pytest.mark.parametrize("text,failed,name", [
    (UNITTEST_FAIL, True, "test_load_empty_dir (pkg.LoaderTests)"),
    (UNITTEST_OK, False, None),
    ("FAILED tests/test_a.py::test_x - AssertionError: 1 != 2\n===== 1 failed, 12 passed in 0.41s =====\n", True, "tests/test_a.py::test_x"),
    ("============ 13 passed, 1 skipped in 2.10s ============\n", False, None),
    ("1 failed, 3 passed in 0.12s\n", True, None),
    ("Tests:       2 failed, 40 passed, 42 total\n", True, None),
    ("Tests:       42 passed, 42 total\n", False, None),
    ("  12 passing (40ms)\n  1 failing\n", True, None),
    ("--- FAIL: TestParse (0.00s)\nFAIL\texample.com/pkg\t0.003s\n", True, "TestParse"),
    ("ok  \texample.com/pkg\t0.003s\n", False, None),
    ("test parse::empty ... FAILED\n\ntest result: FAILED. 3 passed; 1 failed; 0 ignored\n", True, "parse::empty"),
    ("test result: ok. 4 passed; 0 failed; 0 ignored\n", False, None),
])
def test_runner_summaries_are_read(text, failed, name):
    outcome = read(text)
    assert outcome is not None and outcome.failed is failed
    if name:
        assert name in outcome.names


@pytest.mark.parametrize("text", [
    "", "total 12\ndrwxr-xr-x 2 root root 4096 a.py\n", "The build FAILED earlier today, see the log.",
    "grep: 3 failed logins found in auth.log", "def test_ok(): assert parse('1 failed') == 1\n",
])
def test_output_without_a_test_summary_reports_nothing(text):
    assert read(text) is None


def _tool(text, round_num=1):
    return {"role": "tool", "content": text, "_tool_round": round_num}


def test_only_the_last_run_of_the_current_request_counts():
    earlier = [{"role": "user", "content": "First task."}, _tool(UNITTEST_FAIL)]
    now = [{"role": "user", "content": "Second task."}]
    assert last_outcome(earlier + now) is None
    assert last_outcome(earlier + now + [_tool(UNITTEST_FAIL), _tool("ls output"), _tool(UNITTEST_OK)]).failed is False
    assert audit_addendum(last_outcome(earlier + now + [_tool(UNITTEST_OK), _tool(UNITTEST_FAIL), _tool("git diff")])) != ""


def test_the_note_names_the_tests_and_presumes_no_cause():
    note = audit_addendum(read(UNITTEST_FAIL))
    assert "FAILED (failures=1)" in note and "`test_load_empty_dir (pkg.LoaderTests)`" in note
    assert read(UNITTEST_FAIL).names == ["test_load_empty_dir (pkg.LoaderTests)"]
    assert "Run it on the unchanged tree" in note and "the request and that test both hold" in note
    assert audit_addendum(read(UNITTEST_OK)) == "" and audit_addendum(None) == ""
