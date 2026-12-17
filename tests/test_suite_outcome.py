import pytest

from src.agent_harness import TurnLedger
from src.suite_outcome import audit_addendum, observe, pending, read, scope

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
RUN = "cd /w/tests && PYTHONPATH=/w /opt/env/bin/python runtests.py pkg.test_loader -v 2 2>&1 | tail -60"


@pytest.mark.parametrize("text,failed,name", [
    (UNITTEST_FAIL, True, "test_load_empty_dir (pkg.LoaderTests)"),
    (UNITTEST_OK, False, None),
    ("FAILED tests/test_a.py::test_x - AssertionError: 1 != 2\n===== 1 failed, 12 passed in 0.41s =====\n", True, "tests/test_a.py::test_x"),
    ("============ 13 passed, 1 skipped in 2.10s ============\n", False, None),
    ("1 failed, 3 passed in 0.12s\n", True, None),
    ("Tests:       2 failed, 40 passed, 42 total\n", True, None),
    ("Tests:       0 failed, 12 passed\n", False, None),
    ("  12 passing (40ms)\n  1 failing\n", True, None),
    ("  12 passing (40ms)\n  0 failing\n", False, None),
    ("--- FAIL: TestParse (0.00s)\nFAIL\tmod/a\t0.1s\nok  \tmod/b\t0.1s\nFAIL\n", True, "TestParse"),
    ("ok  \texample.com/pkg\t0.003s\n", False, None),
    ("test parse::empty ... FAILED\n\ntest result: FAILED. 3 passed; 1 failed; 0 ignored\n", True, "parse::empty"),
    ("test result: ok. 4 passed; 0 failed; 0 ignored\n", False, None),
    ("total 12\n-rw-r--r-- 1 root root 40 a.py\n", None, None),
])
def test_what_a_run_reports(text, failed, name):
    got, _line, names = read(text)
    assert got is failed
    if name:
        assert name in names


@pytest.mark.parametrize("command,expected", [
    (RUN, "runtests.py|pkg.test_loader"),
    ("cd /w/tests && python runtests.py pkg.test_loader -v 1 | grep -E '^(Ran|OK|FAILED)'", "runtests.py|pkg.test_loader"),
    ("python -m pytest -q tests/test_a.py", "pytest|tests/test_a.py"),
    ("timeout 300 pytest tests/test_a.py -x -q 2>&1 | tail -5", "pytest|tests/test_a.py"),
    ("uv run pytest", "pytest|"),
    ("go test ./... -run TestParse", "go test|-run=TestParse ./..."),
    ("pytest -k loader -n 4 tests/", "pytest|-k=loader tests/"),
    ("npm run test:unit", "npm test:unit|"),
    ("cargo test --release", "cargo test|"),
    ("./run_tests.sh fast", "run_tests.sh|fast"),
    ("cat old_run.log", None), ("grep -rn 'failed' logs/", None), ("echo '1 failed login in 2 s'", None),
    ("test -f result.txt && echo yes", None), ("python build.py", None), ("ls tests/", None),
])
def test_only_a_test_command_has_a_scope(command, expected):
    assert scope(command) == expected


def _ran(runs, command, output, exit_code=0, rnd=1):
    observe(runs, command, {"output": output, "exit_code": exit_code}, rnd)


def test_a_failure_stands_until_the_same_or_a_wider_run_is_green():
    runs = {}
    _ran(runs, RUN, UNITTEST_FAIL)                     # exit 0 behind a pipe: the text is the evidence
    assert [k for k, _ in pending(runs)] == ["runtests.py|pkg.test_loader"]
    _ran(runs, "python runtests.py pkg.test_other", UNITTEST_OK, rnd=2)   # a different test going green
    _ran(runs, "git status --short", "OK\n", rnd=3)                       # another tool saying OK
    _ran(runs, "cat notes.txt", "Tests: 12 passed\n", rnd=4)              # text that was only read
    assert len(pending(runs)) == 1
    _ran(runs, "python runtests.py pkg -v 1 | grep -E '^(Ran|OK)'", UNITTEST_OK, rnd=5)   # the wider suite, green
    assert pending(runs) == [] and audit_addendum(runs) == ""


def test_the_same_run_repeated_green_clears_it_and_a_later_failure_returns():
    runs = {}
    _ran(runs, RUN, UNITTEST_FAIL)
    _ran(runs, RUN.replace("-v 2", "-v 1"), UNITTEST_OK, rnd=2)
    assert pending(runs) == []
    _ran(runs, RUN, UNITTEST_FAIL, rnd=3)
    assert len(pending(runs)) == 1


def test_a_narrower_selection_going_green_does_not_clear_the_whole_suite():
    runs = {}
    _ran(runs, "pytest", "1 failed, 30 passed in 1.00s\n")
    _ran(runs, "pytest -k loader", "3 passed in 0.10s\n", rnd=2)
    assert len(pending(runs)) == 1
    _ran(runs, "pytest -q", "31 passed in 1.00s\n", rnd=3)
    assert pending(runs) == []


def test_text_that_is_not_an_executed_test_run_records_nothing():
    runs = {}
    _ran(runs, "cat old_transcript.txt", "1 failed in 0.3s\n")
    _ran(runs, "grep -c fail auth.log", "1 failed login in 2 s\n")
    _ran(runs, "npm test", "Tests:       0 failed, 12 passed\n")
    assert runs == {}


def test_a_run_that_did_not_complete_counts_only_when_no_pipe_hid_its_status():
    runs = {}
    _ran(runs, "pytest tests/test_a.py", "ImportError while loading conftest\n", exit_code=2)
    assert "exit code 2" in pending(runs)[0][1]["line"]
    runs = {}
    _ran(runs, "pytest tests/test_a.py | tail -3", "\n", exit_code=0)
    assert runs == {}


def test_the_note_orders_nothing_be_moved_and_presumes_no_cause():
    runs = {}
    _ran(runs, RUN, UNITTEST_FAIL)
    note = audit_addendum(runs)
    assert "`runtests.py pkg.test_loader` ended with `FAILED (failures=1)`" in note
    assert "`test_load_empty_dir (pkg.LoaderTests)`" in note
    assert "without altering the existing work" in note and "state what was left unverified" in note
    for word in ("stash", "regression of that change", "must pass"):
        assert word not in note


def test_the_ledger_records_runs_as_they_are_executed(tmp_path):
    ledger = TurnLedger(str(tmp_path), "Change the loader.")
    ledger.record("read_file", '{"path": "old.log"}', {"output": "1 failed in 0.3s", "exit_code": 0}, 1)
    assert ledger.test_runs == {}
    ledger.record("bash", '{"command": "python -m pytest tests/test_a.py | tail -3"}',
                  {"output": "1 failed, 3 passed in 0.12s\n", "exit_code": 0}, 2)
    assert list(ledger.test_runs) == ["pytest|tests/test_a.py"]
    ledger.record("bash", '{"command": "python -m pytest tests/ -q"}', {"output": "4 passed in 0.10s\n", "exit_code": 0}, 3)
    assert ledger.test_runs == {}


@pytest.mark.parametrize("demand", [
    "run it again", "rerun", "re-run", "until it passes", "until they pass", "must pass",
    "make them pass", "make it pass", "delete the test", "remove the test", "skip the test",
])
def test_the_note_demands_neither_another_run_nor_a_green_result(demand):
    # Holds when rerunning is not allowed, when a failing check is itself what was asked
    # for, and when the failures belong to work that was there before.
    runs = {}
    observe(runs, "pytest tests", {"output": "2 failed, 3 passed in 0.4s", "exit_code": 1}, 3)
    note = audit_addendum(runs).lower()
    assert note and demand not in note
    assert "if it is allowed and needed" in note and "state what was left unverified" in note


def test_a_check_that_fails_once_and_passes_on_the_same_run_leaves_nothing_pending():
    runs = {}
    observe(runs, "pytest tests/test_io.py", {"output": "1 failed, 4 passed in 0.2s", "exit_code": 1}, 2)
    observe(runs, "pytest tests/test_io.py", {"output": "5 passed in 0.2s", "exit_code": 0}, 3)
    assert not pending(runs) and audit_addendum(runs) == ""
