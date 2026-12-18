"""A case one of the request's own runs reported as passed, reported as failed by a later one, is stated as that."""
import json

import pytest

from src import case_verdicts as cv

PY = "/opt/env/bin/python"
CASE = "tests/test_cart.py::test_total"


def _run(book, command, output, rnd, epoch=0, code=1, cwd=""):
    return cv.observe(book, command, {"output": output, "exit_code": code}, rnd, epoch, cwd)


def _verbose(**verdicts):
    lines = [f"tests/test_cart.py::{name} {word}" for name, word in verdicts.items()]
    failed = sum(1 for w in verdicts.values() if w != "PASSED")
    tail = f"=== {failed} failed, {len(verdicts) - failed} passed in 0.1s ===" if failed else f"=== {len(verdicts)} passed in 0.1s ==="
    return "\n".join(lines + [tail]) + "\n"


def test_only_what_the_runner_says_about_a_case_is_a_verdict_about_it():
    out = (
        "tests/test_cart.py::test_total PASSED                                   [ 25%]\n"
        "tests/test_cart.py::TestCart::test_empty FAILED                         [ 50%]\n"
        "tests/test_cart.py::test_rate[eur-0.2] PASSED                           [ 75%]\n"
        "tests/test_cart.py::test_rate[usd 0.1] ERROR                            [100%]\n"
        "tests/test_cart.py::test_later SKIPPED (no network)\n"
        "tests/test_cart.py::test_known XFAIL\n"
        "ERROR tests/test_broken.py - ImportError: no module named shop\n"          # a file that did not load: no case
        "ERROR tests/test_broken.py\n"
        "FAILED tests/test_cart.py::TestCart::test_empty - assert 0 == 1\n"       # the same case again, in the summary
        "[gw1] [ 60%] PASSED tests/test_cart.py::test_split\n"
        "=== 2 failed, 3 passed, 1 skipped, 1 xfailed, 1 error in 0.3s ===\n"
    )
    assert cv.cases(out) == {
        "tests/test_cart.py::test_total": "passed", "tests/test_cart.py::TestCart::test_empty": "failed",
        "tests/test_cart.py::test_rate[eur-0.2]": "passed", "tests/test_cart.py::test_rate[usd 0.1]": "failed",
        "tests/test_cart.py::test_split": "passed"}
    assert cv.cases("=== 5 passed in 0.1s ===\n") == {} and cv.cases("tests/test_cart.py .....   [100%]\n") == {}
    assert cv.cases("collected 3 items\ntests/test_cart.py::test_total\n") == {}                 # named, with no verdict
    assert cv.cases("") == {} and cv.cases(None) == {}
    # one case, its call passed and its teardown failed: failed
    assert cv.cases(f"{CASE} PASSED\n{CASE} ERROR\n") == {CASE: "failed"}
    assert cv.cases(f"{CASE} ERROR\n{CASE} PASSED\n") == {CASE: "failed"}


def test_the_other_detailed_format_with_descriptions_reports_and_load_errors():
    out = (
        "test_total (shop.tests.CartTests) ... ok\n"
        "test_empty (shop.tests.CartTests)\n"
        "An empty cart costs nothing. ... FAIL\n"
        "test_new_style (shop.tests.CartTests.test_new_style) ... ok\n"
        "test_printing (shop.tests.CartTests) ... hello\nok\n"                    # output in between: no verdict read
        "test_skipped (shop.tests.CartTests) ... skipped 'no network'\n"
        "test_known (shop.tests.CartTests) ... expected failure\n"
        "test_views (unittest.loader._FailedTest) ... ERROR\n"                    # a file that did not load
        "setUpClass (shop.tests.SlowTests) ... ERROR\n"                           # not a case
        "\n======================================================================\n"
        "FAIL: test_empty (shop.tests.CartTests)\n"                               # the same case again, in its report
        "An empty cart costs nothing.\n"
        "ERROR: test_late (shop.tests.CartTests) (rate='eur')\n"                  # a part of a case: the case failed
        "ERROR: test_views (unittest.loader._FailedTest)\n"
        "ERROR: setUpClass (shop.tests.SlowTests)\n"
        "Ran 6 tests in 0.01s\n\nFAILED (failures=1, errors=3)\n"
    )
    assert cv.cases(out) == {
        "test_total (shop.tests.CartTests)": "passed", "test_empty (shop.tests.CartTests)": "failed",
        "test_new_style (shop.tests.CartTests.test_new_style)": "passed", "test_late (shop.tests.CartTests)": "failed"}
    # two cases' lines are not one case and its description
    assert cv.cases("test_a (m.C)\ntest_b (m.C) ... ok\n") == {"test_b (m.C)": "passed"}
    # a line number in front is taken off only when the command numbered its own output
    numbered = "3:test_total (shop.tests.CartTests) ... FAIL\n"
    assert cv.cases(numbered) == {} and cv.cases(numbered, numbered=True) == {"test_total (shop.tests.CartTests)": "failed"}


def test_passed_then_failed_is_stated_once_with_what_the_two_commands_shared():
    book = {}
    assert _run(book, f"cd shop && {PY} -m pytest tests/test_cart.py -v", _verbose(test_total="PASSED", test_empty="FAILED"), 3, epoch=1) == ""
    note = _run(book, f"cd shop && {PY} -m pytest tests/test_cart.py::test_total -v", _verbose(test_total="FAILED"), 6, epoch=2)
    assert note == (
        "\n[Harness note] On record from this task's own runs: `tests/test_cart.py::test_total` was reported as passed "
        "in round 3 and is reported as failed by this run (round 6) (both commands started it as "
        "`/opt/env/bin/python -m pytest`, in the directory `shop`; files were edited between the two).")
    for word in ("same environment", "regression", "you broke", "must", "fix", "revert", "because"):
        assert word not in note, word                                       # a fact of the record: no cause, no order
    # stated once: failing again adds no note, and a case that never passed gives none at all
    assert _run(book, f"cd shop && {PY} -m pytest tests/test_cart.py -v", _verbose(test_total="FAILED", test_empty="FAILED"), 7, epoch=2) == ""
    assert [t["case"] for t in cv.pending(book)] == [CASE] and cv.pending(book)[0]["last_failed_round"] == 7
    audit = cv.audit_addendum(book)
    assert ("`tests/test_cart.py::test_total` was reported as passed in round 3 and as failed in round 6 (and again in "
            "round 7) (both commands started it as `/opt/env/bin/python -m pytest`, in the directory `shop`; files "
            "were edited between the two)") in audit
    assert audit.startswith("\n- On record from this task's own runs: ") and "test_empty" not in audit
    assert "what explains the change, or that it was not established" in audit
    assert cv.audit_addendum({}) == "" and cv.audit_addendum(None) == "" and cv.pending("x") == []


def test_the_two_readings_may_have_selected_differently_and_one_run_may_be_red_for_another_reason():
    book = {}
    red_for_another_reason = (
        "test_total (shop.tests.CartTests) ... ok\ntest_views (unittest.loader._FailedTest) ... ERROR\n\n"
        "ERROR: test_views (unittest.loader._FailedTest)\nRan 2 tests in 0.01s\n\nFAILED (errors=1)\n")
    assert _run(book, "cd /w/tests && ./runtests.py shop -v 2", red_for_another_reason, 2, epoch=0) == ""
    later = "3:test_total (shop.tests.CartTests) ... FAIL\n9:FAILED (failures=1)\n"
    note = _run(book, "cd /w/tests && ./runtests.py shop.tests.CartTests.test_total -v 2 2>&1 | grep -n -E 'FAIL|ok$'", later, 5, epoch=3)
    assert "`test_total (shop.tests.CartTests)` was reported as passed in round 2 and is reported as failed by this run (round 5)" in note
    assert "both commands started it as `./runtests.py`, in the directory `/w/tests`" in note


def test_a_green_summary_is_not_a_pass_of_any_case_and_withdraws_nothing():
    book = {}
    summary = "=== 5 passed in 0.1s ===\n"
    assert _run(book, "python -m pytest tests/test_cart.py", summary, 1, code=0) == ""           # the whole file green: no case named
    assert _run(book, "python -m pytest", summary, 2, code=0) == ""                              # nor the whole suite
    assert _run(book, "python -m pytest tests/test_cart.py -v", _verbose(test_total="FAILED"), 3, epoch=1) == ""
    assert cv.pending(book) == [] and book.get("ways") and len(book["history"]) == 1             # failed, with no pass on record
    book = {}
    _run(book, "python -m pytest tests/test_cart.py -v", _verbose(test_total="PASSED"), 1, code=0)
    assert _run(book, "python -m pytest tests/test_cart.py -v", _verbose(test_total="FAILED"), 2, epoch=1)
    assert _run(book, "python -m pytest tests/test_cart.py", summary, 3, epoch=1, code=0) == ""
    assert len(cv.pending(book)) == 1                                                            # still standing
    assert "no verdict of its own since, in later runs made that way" in cv.audit_addendum(book)
    # the same case named as passed again, run that way: withdrawn; and its absence from a run decided nothing
    _run(book, "python -m pytest tests/test_cart.py -v", _verbose(test_other="PASSED"), 4, epoch=1, code=0)
    assert len(cv.pending(book)) == 1
    _run(book, "python -m pytest tests/test_cart.py -k total -v", _verbose(test_total="PASSED"), 5, epoch=2, code=0)
    assert cv.pending(book) == [] and cv.audit_addendum(book) == ""


def test_without_an_edit_on_record_it_says_exactly_that():
    book = {}
    _run(book, "python -m pytest tests -v", _verbose(test_total="PASSED"), 1, epoch=4, code=0)
    note = _run(book, "python -m pytest tests -v", _verbose(test_total="FAILED"), 2, epoch=4)
    assert "no edit is on record between the two, which does not show that nothing changed" in note
    assert "both commands started it as `python -m pytest`, with no directory given" in note
    for claim in ("flaky", "unstable", "same state", "identical", "edited between"):
        assert claim not in note, claim


@pytest.mark.parametrize("first, second", [
    ("/opt/a/python -m pytest tests -v", "/opt/b/python -m pytest tests -v"),          # another launcher
    ("python3.11 -m pytest tests -v", "python3.12 -m pytest tests -v"),
    ("python -m pytest tests -v", "/opt/a/python -m pytest tests -v"),                 # one names it, one does not
    ("cd a && python -m pytest tests -v", "cd b && python -m pytest tests -v"),        # another directory
    ("python -m pytest tests -v", "python -m unittest -v tests"),                      # another runner
    ("python a/runtests.py -v 2", "python b/runtests.py -v 2"),                        # two scripts of the same name
    ("a/runtests.py shop", "b/runtests.py shop"),
    ("./runtests.py shop", "python runtests.py shop"),                                 # called directly, or through an interpreter
    ("python -m pytest tests -v", "pytest tests -v"),                                  # three ways of starting one runner
    ("pytest tests -v", "uv run pytest tests -v"),
    ("python -m pytest tests -v", "uv run python -m pytest tests -v"),
    ("npm test", "yarn test"),
])
def test_readings_of_commands_that_differ_in_runner_launcher_or_directory_are_not_compared(first, second):
    book = {}
    _run(book, first, _verbose(test_total="PASSED"), 1, code=0)
    assert _run(book, second, _verbose(test_total="FAILED"), 2, epoch=1) == "" and cv.pending(book) == []
    assert _run(book, first, _verbose(test_total="FAILED"), 3, epoch=1) != ""          # the same way: compared
    _run(book, second, _verbose(test_total="PASSED"), 4, epoch=1, code=0)
    assert len(cv.pending(book)) == 1                                                  # green elsewhere withdraws nothing


@pytest.mark.parametrize("command", [
    "python -m pytest tests -v; cat last_run.log",                 # another step prints too
    "python -m pytest tests -v && python -m pytest other -v",      # two runs in one command
    "cat results.txt",                                             # not a test run
    "echo 'tests/test_cart.py::test_total FAILED'",
])
def test_output_that_is_not_one_run_s_alone_is_not_read(command):
    book = {}
    _run(book, "python -m pytest tests -v", _verbose(test_total="PASSED"), 1, code=0)
    assert _run(book, command, _verbose(test_total="FAILED"), 2, epoch=1) == "" and cv.pending(book) == []
    assert cv.observe(book, "python -m pytest tests -v", "not a result", 3) == "" and cv.observe(None, "pytest", {}, 1) == ""


def test_what_a_run_is_pointed_at_and_what_is_set_in_front_of_it_are_not_part_of_how_it_was_started():
    assert cv._started_as("API_KEY=tok-DEMO_MARKER timeout 60 uv run --frozen pytest tests/test_cart.py -k total") == "uv run pytest"
    assert cv._started_as("cd shop && /opt/env/bin/python -m pytest -x tests | tail -5") == "/opt/env/bin/python -m pytest"
    assert cv._started_as("python tools\\runtests.py shop --settings=fast") == "python tools/runtests.py"
    assert cv._started_as("python manage.py test shop") == "python manage.py test" and cv._started_as("go test ./...") == "go test"
    assert cv._started_as("pytest a && pytest b") == "" and cv._started_as("ls tests") == "" and cv._started_as("") == ""
    book = {}
    _run(book, "API_KEY=tok-DEMO_MARKER python -m pytest tests/test_cart.py -v", _verbose(test_total="PASSED"), 1, code=0)
    note = _run(book, "API_KEY=tok-OTHER_VALUE python -m pytest tests -k total -v 2>&1 | tail -20", _verbose(test_total="FAILED"), 2, epoch=1)
    assert "both commands started it as `python -m pytest`, with no directory given" in note      # compared: the same start
    for text in (note, cv.audit_addendum(book), json.dumps(book)):
        assert "DEMO_MARKER" not in text and "OTHER_VALUE" not in text and "tests/test_cart.py -v" not in text


def test_parameters_tell_cases_apart_and_are_neither_shown_nor_kept():
    book = {}
    secret, other = "tok-DEMO_MARKER", "tok-OTHER_VALUE"
    first = f"tests/test_api.py::test_call[{secret}] PASSED\ntests/test_api.py::test_call[{other}] PASSED\n=== 2 passed in 0.1s ===\n"
    second = f"tests/test_api.py::test_call[{secret}] FAILED\ntests/test_api.py::test_call[{other}] PASSED\n=== 1 failed, 1 passed in 0.1s ===\n"
    _run(book, "python -m pytest tests/test_api.py -v", first, 1, code=0)
    note = _run(book, "python -m pytest tests/test_api.py -v", second, 2, epoch=1)
    assert len(cv.pending(book)) == 1                                                   # one of the two, not both
    mark = cv.shown(f"tests/test_api.py::test_call[{secret}]")
    assert mark != cv.shown(f"tests/test_api.py::test_call[{other}]") and mark.startswith("tests/test_api.py::test_call[#")
    assert f"`{mark}`" in note
    for text in (note, cv.audit_addendum(book), json.dumps(book), repr(book)):
        assert "DEMO_MARKER" not in text and "OTHER_VALUE" not in text and "tok-" not in text
    assert cv.shown(CASE) == CASE


def test_the_record_is_bounded_in_cases_readings_and_ways(monkeypatch):
    monkeypatch.setattr(cv, "MAX_CASES", 2)
    book = {}
    for n in range(10):
        _run(book, f"/opt/env{n}/python -m pytest tests -v", _verbose(**{f"test_{n}": "PASSED"}), n, code=0)
    assert len(book["history"]) == 2 and len(book["ways"]) == 2                         # ways go with the cases kept
    monkeypatch.setattr(cv, "MAX_CASES", 3)
    book = {}
    _run(book, "python -m pytest tests -v", _verbose(test_kept="PASSED"), 1, code=0)
    assert _run(book, "python -m pytest tests -v", _verbose(test_kept="FAILED"), 2, epoch=1)
    for n in range(3, 12):
        _run(book, "python -m pytest tests -v", _verbose(**{f"test_{n}": "PASSED"}), n, epoch=1, code=0)
    assert len(book["history"]) == 3 and len(cv.pending(book)) == 1                     # a change that stands is not dropped
    book = {}
    for n in range(1, 9):
        _run(book, "python -m pytest tests -v", _verbose(test_total="FAILED"), n)
    assert [len(v) for v in book["history"].values()] == [cv.MAX_READINGS]
    # many at once: a few named, the rest counted
    monkeypatch.undo()
    book = {}
    many = {f"test_{n}": "PASSED" for n in range(6)}
    _run(book, "python -m pytest tests -v", _verbose(**many), 1, code=0)
    note = _run(book, "python -m pytest tests -v", _verbose(**{k: "FAILED" for k in many}), 2, epoch=1)
    assert note.count("was reported as passed") == cv.MAX_SHOWN and "and 3 more case(s) in the same situation" in note


def test_the_ledger_keeps_the_book_and_hands_the_note_to_the_command_that_showed_it(tmp_path):
    from src.agent_harness import TurnLedger
    ledger = TurnLedger(workspace=str(tmp_path), user_text="Change how the total is rounded.")
    ledger.record("bash", "python -m pytest tests/test_cart.py -v", {"output": _verbose(test_total="PASSED"), "exit_code": 0}, 1)
    assert ledger.case_note == "" and len(ledger.case_book["history"]) == 1
    ledger.mutation_epoch += 1
    ledger.record("bash", "python -m pytest tests/test_cart.py -v", {"output": _verbose(test_total="FAILED"), "exit_code": 1}, 2)
    assert "is reported as failed by this run (round 2)" in ledger.case_note and "files were edited between the two" in ledger.case_note
    ledger.record("bash", "ls", {"output": "tests\n", "exit_code": 0}, 3)
    assert ledger.case_note == ""                                                      # the note belongs to one command
    assert "reported as passed in round 1 and as failed in round 2" in cv.audit_addendum(ledger.case_book)


def test_every_note_about_the_same_run_hides_the_parameters_and_marks_them_alike(tmp_path):
    """The summary of what failed, the record of what was run and the note
    about one case are put together for the same reader: none of them shows
    the values a case was run with, and all use the same mark for them."""
    from src import suite_outcome as so
    from src.agent_harness import TurnLedger
    case = "tests/test_api.py::test_call[tok-DEMO_MARKER]"
    mark = so.without_parameters(case)
    assert mark == cv.shown(case) and mark.startswith("tests/test_api.py::test_call[#") and "DEMO" not in mark
    assert so.without_parameters("tests/test_api.py::test_call[tok-OTHER]") != mark
    for plain in ("tests/test_api.py::test_call", "test_total (shop.tests.CartTests)", "tests/[v2]/test_api.py", "lib[x]/y.py"):
        assert so.without_parameters(plain) == plain                                  # only what ends a name
    ledger = TurnLedger(workspace=str(tmp_path), user_text="Change how a call is retried.")
    command = f"python -m pytest '{case}' -v"
    passed = {"output": f"{case} PASSED\n=== 1 passed in 0.1s ===\n", "exit_code": 0}
    failed = {"output": f"{case} FAILED\n\nFAILED {case} - assert 500 == 200\n=== 1 failed in 0.1s ===\n", "exit_code": 1}
    ledger.record("bash", command, passed, 1)
    ledger.mutation_epoch += 1
    ledger.record("bash", command, failed, 2)
    rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
    together = (so.audit_addendum(ledger.test_runs) + cv.audit_addendum(ledger.case_book) + ledger.case_note
                + so.observed_note(rows, None) + " ".join(str(row["run"]) for row in rows))
    assert "DEMO_MARKER" not in together and "tok-" not in together
    assert together.count(f"`{mark}`") >= 3                                           # the failing name, the case that turned, twice
    assert f"pytest {mark}" in together                                               # what the run was pointed at
    assert "DEMO_MARKER" in failed["output"] and failed["output"].count("\n") == 4   # the command's own output is left as it was
    assert so.edit_note(ledger.test_runs, "tests/test_api.py") != ""                  # comparing still uses the name as printed
    # a summary line cut inside the values: nothing from the bracket on is shown, and no mark is made from a piece
    cut = "tests/test_items.py::test_order[DEMO_MARKER - old]"
    for command in ("python -m pytest tests/test_items.py", f"python -m pytest '{cut}'"):
        ledger = TurnLedger(workspace=str(tmp_path), user_text="Change how an order is sorted.")
        red = {"output": f"FAILED {cut} - AssertionError: 1 != 2\n=== 1 failed in 0.1s ===\n", "exit_code": 1}
        ledger.record("bash", command, red, 1)
        rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
        together = (so.audit_addendum(ledger.test_runs) + cv.audit_addendum(ledger.case_book) + ledger.case_note
                    + so.observed_note(rows, None) + " ".join(str(row["run"]) for row in rows))
        assert "DEMO_MARKER" not in together and "- old" not in together, (command, together)
        assert "`tests/test_items.py::test_order[...]`" in together                   # the name read from the cut line
    assert so.without_parameters("tests/test_items.py::test_order[DEMO_MARKER") == "tests/test_items.py::test_order[...]"
    assert so.without_parameters("tests/test_items.py::test_order[a[b] - c") == "tests/test_items.py::test_order[...]"
    assert so.without_parameters("tests/[v2/test_items.py") == "tests/[v2/test_items.py"       # a path, not a parameter
    assert cv.shown("tests/test_items.py::test_order[DEMO_MARKER") == "tests/test_items.py::test_order[...]"
    # brackets in the path are the path's: the parameter is looked for in the case, after the file
    nested = "tests/[v2]/test_x.py::test_x[DEMO_MARKER - old]"
    assert so.without_parameters(nested).startswith("tests/[v2]/test_x.py::test_x[#") and "DEMO" not in so.without_parameters(nested)
    assert so.without_parameters("tests/[v2]/test_x.py::test_x[DEMO_MARKER") == "tests/[v2]/test_x.py::test_x[...]"
    assert so.without_parameters("tests/[v2]/test_x.py::TestC::test_x") == "tests/[v2]/test_x.py::TestC::test_x"
    assert so.without_parameters("tests/[v2]/test_x.py") == "tests/[v2]/test_x.py" and so.without_parameters("lib[x]") == "lib[x]"
    for command in ("python -m pytest 'tests/[v2]/test_x.py'", f"python -m pytest '{nested}'"):
        ledger = TurnLedger(workspace=str(tmp_path), user_text="Change how an order is sorted.")
        red = {"output": f"{nested} FAILED\n\nFAILED {nested} - AssertionError: 1 != 2\n=== 1 failed in 0.1s ===\n", "exit_code": 1}
        ledger.record("bash", command, red, 1)
        rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
        together = (so.audit_addendum(ledger.test_runs) + cv.audit_addendum(ledger.case_book) + ledger.case_note
                    + so.observed_note(rows, None) + " ".join(str(row["run"]) for row in rows))
        assert "DEMO_MARKER" not in together and "- old" not in together, (command, together)
        assert "tests/[v2]/test_x.py" in together                                       # the path is shown whole
