"""Which lines of a test command's output are its verdict (src/suite_outcome.py):
a runner's own label, line numbers the command itself added, a summary printed
inside the run, and a command that ended without reporting anything."""
from src import suite_outcome as so


def _run(runs, command, output, exit_code=0, round_num=1):
    so.observe(runs, command, {"output": output, "exit_code": exit_code}, round_num)
    return runs


def test_a_runner_may_label_its_summary_after_the_rule():
    assert so.read("===== tests finished: 11 passed, in 0.22 seconds =====\n")[0] is False
    failed, line, _ = so.read("=== tests finished: 80 passed, 1 exceptions, in 1.25 seconds ===\n")
    assert failed is True and "1 exceptions" in line
    assert so.read("suite: ==== 4 passed in 0.30s ====\n")[0] is False
    assert so.read("the docs say 4 passed, which is nice\n")[0] is None              # no duration: not a summary


def test_line_numbers_the_command_added_to_its_own_output_are_not_part_of_the_line():
    own_file = 'python -m pytest tests > out.log 2>&1; echo EXIT:$?; grep -nE "passed|failed" out.log'
    assert so.numbers_own_output(own_file)
    runs = _run({}, own_file, "EXIT:1\n12:=== 1 failed, 3 passed in 0.50s ===\n")
    assert len(runs) == 1 and next(iter(runs.values()))["asserted"] is True
    _run(runs, own_file, "EXIT:0\n9:=== 4 passed in 0.40s ===\n", round_num=2)
    assert runs == {}                                                               # the same run, green: cleared
    assert so.numbers_own_output("python -m pytest tests 2>&1 | grep -n passed")
    assert so.numbers_own_output("python -m pytest tests 2>&1 | cat -n")
    # numbered lines of a file this command did not write are another run's output
    other = 'python -m pytest tests -q; grep -n failed last-week.log'
    assert not so.numbers_own_output(other)
    assert not so.numbers_own_output("python -m pytest tests || grep -n failed notes.txt")
    runs = _run({}, other, "3 passed in 0.10s\n7:=== 2 failed in 1.00s ===\n")
    assert runs == {}
    assert so.read("7:=== 2 failed in 1.00s ===\n")[0] is None
    assert so.read("7:=== 2 failed in 1.00s ===\n", numbered=True)[0] is True


def test_a_summary_printed_inside_a_single_run_is_not_its_verdict():
    inside = ("tests/test_runner.py .\n----- Captured stdout call -----\n=== 1 failed in 0.10s ===\n"
              "===== 5 passed in 2.00s =====\n")
    assert _run({}, "python -m pytest tests", inside) == {}
    # the other way round, the last word is the failure
    runs = _run({}, "python -m pytest tests", "=== 2 passed in 0.10s ===\n===== 1 failed, 4 passed in 2.00s =====\n", 1)
    assert len(runs) == 1
    # two runs in one command: either part failing is a failure of the command
    both = "python -m pytest tests/a; python -m pytest tests/b"
    runs = _run({}, both, "=== 1 failed in 0.10s ===\n=== 5 passed in 2.00s ===\n")
    assert len(runs) == 1 and next(iter(runs)).startswith("compound|")
    # runners that report part by part have no closing line to wait for
    assert so.read("FAIL\tshop/cart\t0.01s\nok  \tshop/stock\t0.02s\n", single=True)[0] is True
    assert so.read("test result: FAILED. 1 passed; 1 failed\ntest result: ok. 3 passed; 0 failed\n", single=True)[0] is True


def test_passes_followed_by_an_error_clear_nothing_and_assert_nothing():
    runs = _run({}, "python -m pytest tests", "=== 1 failed, 3 passed in 0.50s ===\n", exit_code=1)
    before = dict(runs)
    _run(runs, "python -m pytest tests", "=== 4 passed in 0.50s ===\nTraceback (most recent call last):\nOSError\n",
         exit_code=1, round_num=2)
    assert runs == before


def test_a_command_that_ended_without_a_result_is_kept_apart_from_a_failing_test():
    runs = _run({}, "cd missing && python -m pytest tests/test_cart.py", "sh: cd: missing: No such file\n", exit_code=1)
    run = next(iter(runs.values()))
    assert run["incomplete"] is True and run["asserted"] is False
    assert so.edit_note(runs, "tests/test_cart.py") == ""                # no check is known to have failed
    closing = so.audit_addendum(runs)
    assert "ended without reporting a result" in closing and "Failures remain unexplained" not in closing
    # cut short by a filter: nothing is known either way, and nothing is kept
    assert _run({}, "python -m pytest tests 2>&1 | tail -3", "tests/test_a.py ....\ntests/test_b.py ..\n", 0) == {}
    assert _run({}, "python -m pytest tests 2>&1 | tail -3", "tests/test_a.py ....\n", 1) == {}
    # both kinds, each under its own heading
    _run(runs, "python -m pytest tests/test_stock.py", "FAILED tests/test_stock.py::test_low - assert 1 == 2\n"
         "=== 1 failed in 0.10s ===\n", exit_code=1, round_num=2)
    closing = so.audit_addendum(runs)
    assert "Failures remain unexplained" in closing and "ended without reporting a result" in closing
    assert closing.index("test_stock") < closing.index("ended without reporting")
    # the same command completing green clears the unfinished one
    _run(runs, "cd missing && python -m pytest tests/test_cart.py", "=== 2 passed in 0.10s ===\n", 0, 3)
    assert all(not r.get("incomplete") for r in runs.values()) and len(runs) == 1


def test_the_last_summary_wins_only_when_the_run_is_the_only_thing_that_prints():
    runs = _run({}, "python -m pytest tests", "=== 1 failed in 1.25s ===\n", exit_code=1)
    assert len(runs) == 1
    # the run fails again, and a listing of an older log prints a green summary after it
    _run(runs, "python -m pytest tests; cat last.log", "=== 1 failed in 1.25s ===\n=== 3 passed in 1.00s ===\n", 0, 2)
    run = next(iter(runs.values()))
    assert len(runs) == 1 and run["asserted"] is True and run["round"] == 2     # not cleared: recorded again
    # only the run printing, through a filter that only reads: its last summary is its verdict
    _run(runs, "python -m pytest tests | tail -5", "=== 1 failed in 0.10s ===\n=== 5 passed in 2.00s ===\n", 0, 3)
    assert runs == {}


def test_a_proven_failure_is_not_replaced_by_a_run_that_did_not_finish():
    runs = _run({}, "python -m pytest tests/test_cart.py",
                "FAILED tests/test_cart.py::test_total - assert 3 == 4\n=== 1 failed in 0.10s ===\n", exit_code=1)
    _run(runs, "python -m pytest tests/test_cart.py", "Killed\n", exit_code=137, round_num=2)
    run = next(iter(runs.values()))
    assert run["asserted"] is True and not run.get("incomplete") and run["unfinished_since"] == 2
    assert run["names"] == ["tests/test_cart.py::test_total"]
    assert so.edit_note(runs, "tests/test_cart.py")                          # the failing check is still known
    closing = so.audit_addendum(runs)
    assert "Failures remain unexplained" in closing and "without reaching a result" in closing
    _run(runs, "python -m pytest tests/test_cart.py", "=== 1 passed in 0.10s ===\n", 0, 3)
    assert runs == {}


def test_numbered_listings_and_quoted_patterns():
    listing = "python -m pytest tests > run.log 2>&1; cat -n run.log"
    assert so.numbers_own_output(listing)
    runs = _run({}, listing, "     1\ttests/test_a.py F\n     2\t=== 1 failed in 0.10s ===\n")
    assert len(runs) == 1
    assert so.read("     7\tOK\n", numbered=True)[0] is False and so.read("     7\tOK\n")[0] is None
    assert so.numbers_own_output("python -m pytest tests 2>&1 | grep -n 'passed in'")
    assert not so.numbers_own_output("python -m pytest tests 2>&1 | grep -n 'passed in' old.log")
    assert not so.numbers_own_output("python -m pytest tests; grep -n 'passed in' old.log")


def test_a_pass_that_another_step_may_have_printed_clears_nothing():
    failing = "FAILED tests/test_cart.py::test_total - assert 3 == 4\n=== 1 failed in 0.10s ===\n"
    foreign = "ImportError: package unavailable\n=== 3 passed in 1.00s ===\n"
    for command in ("python -m pytest tests; cat last.log",
                    "python -m pytest tests > out.txt; cat last.log",
                    "python -m pytest tests; cat last.log | grep -n passed",
                    "python -m pytest tests; python tools/report.py"):
        runs = _run({}, "python -m pytest tests", failing, exit_code=1)
        _run(runs, command, foreign, 0, 2)
        assert len(runs) == 1 and next(iter(runs.values()))["asserted"], command
        assert not so.own_output_only(command), command
    # the run's own stream, or the file it has just written, is its own word
    for command, out in (("python -m pytest tests", "=== 3 passed in 1.00s ===\n"),
                         ("cd shop && python -m pytest tests 2>&1 | tail -5", "=== 3 passed in 1.00s ===\n"),
                         ("python -m pytest tests > out.txt 2>&1; echo EXIT:$?; tail -3 out.txt", "EXIT:0\n=== 3 passed in 1.00s ===\n"),
                         ("python -m pytest tests > out.txt 2>&1; grep -n passed out.txt", "4:=== 3 passed in 1.00s ===\n")):
        assert so.own_output_only(command), command
        runs = _run({}, command, failing, exit_code=0)
        assert len(runs) == 1, command
        _run(runs, command, out, 0, 2)
        assert runs == {}, command


def test_a_file_is_the_runs_own_only_when_replaced_and_read_where_it_was_written():
    failing = "FAILED tests/test_cart.py::test_total - assert 3 == 4\n=== 1 failed in 0.10s ===\n"
    green = "=== 3 passed in 1.00s ===\n"
    for command in ("python -m pytest tests > out.txt 2>&1; cd archive; cat out.txt",       # another directory's out.txt
                    "python -m pytest tests >> out.txt 2>&1; cat out.txt",                    # appended: may hold an earlier verdict
                    "python -m pytest tests > out.txt 2>&1; echo '3 passed in 1.00s'",        # the echo prints a summary
                    "python -m pytest tests > out.txt 2>&1; echo done | cat"):
        assert not so.own_output_only(command), command
        runs = _run({}, "python -m pytest tests", failing, exit_code=1)
        _run(runs, command, green, 0, 2)
        assert len(runs) == 1, command
    for command in ("python -m pytest tests > out.txt 2>&1; cat out.txt",
                    "cd shop && python -m pytest tests > out.txt 2>&1; echo EXIT:$?; tail -3 out.txt",
                    "python -m pytest tests > /tmp/out.txt 2>&1; cd /; cat /tmp/out.txt"):      # a full path stays the same file
        assert so.own_output_only(command), command
        runs = _run({}, command, failing, exit_code=0)
        _run(runs, command, green, 0, 2)
        assert runs == {}, command
