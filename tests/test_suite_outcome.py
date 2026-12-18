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
    (RUN, "runtests.py|cd=/w/tests pkg.test_loader via=/opt/env/bin/python"),    # the interpreter it names is part of what ran
    ("cd /w/tests && python runtests.py pkg.test_loader -v 1 | grep -E '^(Ran|OK|FAILED)'", "runtests.py|cd=/w/tests pkg.test_loader"),
    ("python -m pytest -q tests/test_a.py", "pytest|tests/test_a.py"),
    ("timeout 300 pytest tests/test_a.py -x -q 2>&1 | tail -5", "pytest|tests/test_a.py"),
    ("uv run pytest", "pytest|"),
    ("go test ./... -run TestParse", "go test|-run=TestParse ./..."),
    ("pytest -k loader -n 4 tests/", "pytest|-k=loader tests/"),
    ("npm run test:unit", "npm test:unit|"),
    ("cargo test --release", "cargo test|--release"),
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
    assert [k for k, _ in pending(runs)] == ["runtests.py|cd=/w/tests pkg.test_loader via=/opt/env/bin/python"]
    _ran(runs, "cd /w/tests && python runtests.py pkg.test_other", UNITTEST_OK, rnd=2)   # a different test going green
    _ran(runs, "git status --short", "OK\n", rnd=3)                       # another tool saying OK
    _ran(runs, "cat notes.txt", "Tests: 12 passed\n", rnd=4)              # text that was only read
    assert len(pending(runs)) == 1
    _ran(runs, "python runtests.py pkg -v 1 | grep -E '^(Ran|OK)'", UNITTEST_OK, rnd=5)   # elsewhere: clears nothing
    assert len(pending(runs)) == 1
    _ran(runs, "cd /w/tests && /opt/env/bin/python runtests.py pkg -v 1 | grep -E '^(Ran|OK)'", UNITTEST_OK, rnd=6)   # the wider suite, started the same way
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
    assert ("`runtests.py pkg.test_loader (in /w/tests) (started with /opt/env/bin/python)` ended with "
            "`FAILED (failures=1) [tests run: 24]`") in note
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


RED = {"output": "1 failed, 2 passed in 0.3s", "exit_code": 1}
GREEN = {"output": "3 passed in 0.3s", "exit_code": 0}


@pytest.mark.parametrize("failing,later,result", [
    ("cd red && pytest", "cd blue && pytest", GREEN),                     # another directory
    ("cargo test -p alpha", "cargo test -p beta", {"output": "test result: ok. 3 passed", "exit_code": 0}),
    ("pytest pkg", "pytest pkg --ignore=pkg/a", GREEN),                   # the later run left part out
    ("pytest pkg --runxfail", "pytest pkg", GREEN),                       # an argument of unknown effect
    ("pytest pkg", "pytest pkg", {"output": "2 passed in 1.2s", "exit_code": 2}),   # passes, but it did not end well
])
def test_a_later_run_that_does_not_demonstrably_cover_the_failure_clears_nothing(failing, later, result):
    runs = {}
    red = dict(RED, output="test result: FAILED. 1 failed") if failing.startswith("cargo") else RED
    observe(runs, failing, red, 1)
    observe(runs, later, result, 2)
    assert len(pending(runs)) == 1, runs


@pytest.mark.parametrize("failing,later", [
    ("pytest pkg", "pytest -q pkg"),
    ("pytest pkg -x", "python -m pytest pkg --tb=short"),
    ("cd app && pytest tests/test_io.py", "cd app && pytest tests"),
    ("pytest pkg -k slow", "pytest pkg"),
])
def test_the_same_scope_shown_or_scheduled_differently_clears_it(failing, later):
    runs = {}
    observe(runs, failing, RED, 1)
    observe(runs, later, GREEN, 2)
    assert not pending(runs), runs


def test_the_directory_a_command_ran_in_is_part_of_its_scope():
    runs = {}
    observe(runs, "pytest", RED, 1, cwd="/srv/red")
    observe(runs, "pytest", GREEN, 2, cwd="/srv/blue")
    assert len(pending(runs)) == 1
    assert "(in /srv/red)" in audit_addendum(runs)
    observe(runs, "pytest", GREEN, 3, cwd="/srv/red")
    assert not pending(runs)


@pytest.mark.parametrize("failing,later,result", [
    ("pytest api.v2", "pytest api", GREEN),                      # a sibling folder, not a module under a package
    ("pytest checks/special.py", "pytest", GREEN),               # what a bare run discovers is not shown to include it
    ('cd "site red" && pytest', 'cd "site blue" && pytest', GREEN),
    ("pytest pkg", "pytest pkg | tee output.log", {"output": "3 passed in 0.3s", "exit_code": 2}),
])
def test_scope_that_is_not_shown_to_be_covered_stays_open(failing, later, result):
    runs = {}
    observe(runs, failing, RED, 1)
    observe(runs, later, result, 2)
    assert len(pending(runs)) == 1, runs


def test_a_named_test_is_covered_by_its_file_and_a_module_by_its_package():
    runs = {}
    observe(runs, "pytest tests/render.py::test_green", RED, 1)
    observe(runs, "pytest tests/render.py", GREEN, 2)
    assert not pending(runs)
    observe(runs, "python -m unittest pkg.test_io", {"output": "FAILED (failures=1)", "exit_code": 1}, 3)
    observe(runs, "python -m unittest pkg", {"output": "OK", "exit_code": 0}, 4)
    assert not pending(runs)


def test_several_runs_in_one_command_are_evidence_about_that_command_only():
    runs = {}
    both = {"output": "2 passed in 0.1s\n1 failed in 0.1s", "exit_code": 1}
    observe(runs, "pytest a && pytest b", both, 1)
    observe(runs, "pytest a", GREEN, 2)                       # one of them alone settles nothing
    assert len(pending(runs)) == 1
    observe(runs, "pytest b", GREEN, 3)
    assert len(pending(runs)) == 1
    observe(runs, "pytest a && pytest b", {"output": "2 passed in 0.1s\n1 passed in 0.1s", "exit_code": 0}, 4)
    assert not pending(runs)


def test_editing_a_check_that_failed_says_what_a_later_green_run_will_and_will_not_show():
    from src.suite_outcome import edit_note
    runs = {}
    out = "FAIL: test_load_empty (pkg.test_loader.LoaderTests)\nFAILED (failures=1)"
    observe(runs, "python runtests.py pkg.test_loader", {"output": out, "exit_code": 1}, 3)
    note = edit_note(runs, "tests/pkg/test_loader.py")
    assert "`tests/pkg/test_loader.py`" in note and "stays a separate fact" in note
    assert "whether some implementation satisfies both the request and the check as it stood" in note
    for order in ("revert", "restore", "undo", "do not edit"):
        assert order not in note.lower()
    assert edit_note(runs, "tests/pkg/test_other.py") == ""            # another file's checks did not fail
    assert edit_note(runs, "pkg/loader.py") == ""
    observe(runs, "python runtests.py pkg.test_loader", {"output": "OK", "exit_code": 0}, 4)
    assert edit_note(runs, "tests/pkg/test_loader.py") == ""           # nothing stands uncleared


def test_a_run_that_could_not_start_its_checks_says_nothing_about_what_they_assert():
    from src.suite_outcome import edit_note
    runs = {}
    out = "ERROR: pkg.test_loader (unittest.loader._FailedTest)\nFAILED (errors=1)"
    observe(runs, "python runtests.py pkg.test_loader", {"output": out, "exit_code": 1}, 3)
    assert len(pending(runs)) == 1 and edit_note(runs, "tests/pkg/test_loader.py") == ""


def test_a_run_started_from_inline_code_is_a_run_and_only_the_same_command_clears_it():
    runs = {}
    inline = "cd /w && python -c \"import pytest; pytest.main(['a.py', 'b.py', '-q'])\" 2>&1 | tail -5"
    observe(runs, inline, {"output": "1 error in 0.4s", "exit_code": 0}, 1)
    assert len(pending(runs)) == 1
    observe(runs, "cd /w && python -c \"import pytest; pytest.main(['a.py', '-q'])\" 2>&1 | tail -5", GREEN, 2)
    assert len(pending(runs)) == 1                                # a part of it going green settles nothing
    observe(runs, inline, GREEN, 3)
    assert not pending(runs)
    assert scope("grep -n 'pytest.main(' run.py") is None          # text about a run is not a run
    assert scope("echo \"python -c pytest.main()\"") is None


def test_exceptions_counted_in_a_summary_are_failures():
    runs = {}
    out = "tests finished: 9 passed, 2 exceptions, in 3.21 seconds"
    observe(runs, "bin/test pkg/core/tests/test_shape.py", {"output": out, "exit_code": 1}, 1)
    assert len(pending(runs)) == 1


def test_the_count_a_run_gave_above_its_closing_line_stays_with_it_as_the_total():
    from src.suite_outcome import read
    block = "test_a (pkg.T) ... ok\n" + "-" * 70 + "\nRan 127 tests in 0.512s\n\nOK (skipped=1)\n"
    failed, line, _ = read(block)
    # both figures, each as the run gave it
    assert failed is False and line == "OK (skipped=1) [tests run: 127]"
    assert read("Ran 1 test in 0.001s\r\n\r\nOK\r\n")[1] == "OK [tests run: 1]"
    failed, line, _ = read("Ran 12 tests in 3.2s\n\nFAILED (failures=2, skipped=1)\n")
    assert failed is True and line == "FAILED (failures=2, skipped=1) [tests run: 12]"
    # how one relates to the other is not said: a test with parts of its own is one in the count and
    # several in the brackets, and a failure before any test ran has a count of none
    assert read("Ran 1 test in 0.002s\n\nOK (skipped=2)\n")[1] == "OK (skipped=2) [tests run: 1]"
    assert read("Ran 1 test in 0.002s\n\nFAILED (failures=2)\n")[1] == "FAILED (failures=2) [tests run: 1]"
    assert read("Ran 0 tests in 0.000s\n\nFAILED (errors=1)\n")[1] == "FAILED (errors=1) [tests run: 0]"
    for said in (line, read("Ran 1 test in 0.002s\n\nOK (skipped=2)\n")[1]):
        assert "passed" not in said and "includes" not in said and "in all" not in said
    # a count is a plain number of a size a run can have; anything else leaves the closing line as it is
    assert read("Ran " + "9" * 12 + " tests in 0.1s\n\nOK\n")[1] == "OK [tests run: " + "9" * 12 + "]"
    for odd in ("9" * 13, "9" * 130, "9" * 4500, "\u0661\u0662", "1e3", "-1"):
        assert read("Ran " + odd + " tests in 0.1s\n\nOK\n")[1].strip() == "OK"
    # only the count of the same block: not one with other output between, nor one that is not there
    assert read("Ran 5 tests in 1s\nsomething else\n\nOK\n")[1].strip() == "OK"
    assert read("OK\n")[1].strip() == "OK" and read("Ran 5 tests\n\nOK\n")[1].strip() == "OK"
    assert read("Ran 3 tests in 0.1s\n\n==== 3 passed in 0.1s ====\n")[1] == "3 passed in 0.1s"
    # two blocks: the closing line of the last one goes with its own count
    two = "Ran 4 tests in 0.1s\n\nOK\n\nRan 9 tests in 0.2s\n\nOK (expected failures=1)\n"
    assert read(two)[1] == "OK (expected failures=1) [tests run: 9]"
    # the lines of the output numbered by the command itself
    assert read("1:Ran 2 tests in 0.1s\n2:\n3:OK\n", numbered=True)[1] == "OK [tests run: 2]"
    assert len(read("Ran 7 tests in 0.1s\n\nOK (" + "x" * 300 + ")\n")[1]) <= 160
