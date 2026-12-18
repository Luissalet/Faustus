"""What the request's own test commands showed is kept and shown at a close
whose independent check could not decide. It is a record, not a verdict."""
from src import outcome_verification as ov
from src import project_tests as pt
from src import suite_outcome as so
from src.agent_harness import TurnLedger


def _edit(ledger, n=1):
    ledger.record("edit_file", '{"path": "cart.py", "old_string": "a", "new_string": "b"}',
                  {"output": "Edited cart.py", "exit_code": 0}, n)


def test_each_test_command_leaves_what_it_showed():
    ledger = TurnLedger(workspace=None, user_text="")
    _edit(ledger)
    ledger.record("bash", "cd shop && python tools/runtests.py cart -k total", {"output": "Ran 3 tests in 0.1s\n\nOK\n", "exit_code": 0}, 2)
    ledger.record("bash", "python -m pytest tests/test_stock.py", {"output": "=== 1 failed, 2 passed in 0.2s ===\n", "exit_code": 1}, 3)
    ledger.record("bash", "git status", {"output": "", "exit_code": 0}, 3)
    ledger.record("bash", "python -m pytest tests/test_stock.py", {"output": "=== 3 passed in 0.2s ===\n", "exit_code": 0}, 4)
    rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
    assert [(r["verdict"], r["round"], r["edited_since"]) for r in rows] == [("passed", 2, False), ("passed", 4, False)]
    assert rows[0]["run"] == "runtests.py cart (in shop) [some cases selected]"      # what ran, and that it was filtered
    assert rows[1]["line"] == "3 passed in 0.2s"                       # the last reading of that scope, not the failed one
    _edit(ledger, 5)                                                   # files change after those runs
    rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
    assert all(r["edited_since"] for r in rows)


def test_only_a_reliable_reading_is_shown_and_later_unclear_attempts_are_counted_beside_it():
    # nothing reliable at all: a summary another step may have printed, a command that ended badly, a cut output
    ledger = TurnLedger(workspace=None, user_text="")
    ledger.record("bash", "python -m pytest tests; cat last.log", {"output": "=== 3 passed in 1.0s ===\n", "exit_code": 0}, 1)
    ledger.record("bash", "python -m pytest tests", {"output": "=== 3 passed in 1.0s ===\nTraceback\n", "exit_code": 1, "error": "exit code 1"}, 2)
    ledger.record("bash", "python -m pytest tests | tail -2", {"output": "collecting...\n", "exit_code": 0}, 3)
    assert so.observed_summary(ledger.test_evidence, ledger.mutation_epoch) == []
    # its own failure, then a green summary that may be an old log's: the failure is what is on record
    ledger = TurnLedger(workspace=None, user_text="")
    ledger.record("bash", "python -m pytest tests", {"output": "=== 1 failed in 1.0s ===\n", "exit_code": 1, "error": "exit code 1"}, 1)
    ledger.record("bash", "python -m pytest tests; cat last.log", {"output": "=== 3 passed in 1.0s ===\n", "exit_code": 0}, 2)
    rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
    assert [(r["verdict"], r["round"], r["later_unclear"]) for r in rows] == [("failed", 1, 1)]
    assert len(ledger.test_runs) == 1
    # its own pass, then the same run ending badly after a green summary: the pass stays, marked
    ledger = TurnLedger(workspace=None, user_text="")
    ledger.record("bash", "python -m pytest tests", {"output": "=== 3 passed in 1.0s ===\n", "exit_code": 0}, 1)
    ledger.record("bash", "python -m pytest tests", {"output": "=== 3 passed in 1.0s ===\nboom\n", "exit_code": 1, "error": "exit code 1"}, 2)
    rows = so.observed_summary(ledger.test_evidence, ledger.mutation_epoch)
    assert [(r["verdict"], r["round"], r["later_unclear"]) for r in rows] == [("passed", 1, 1)]


def test_a_reported_failure_is_settled_only_by_a_run_started_the_same_way():
    failing = {"output": "FAILED tests/test_cart.py::test_total - assert 3 == 4\n=== 1 failed in 0.1s ===\n", "exit_code": 1}
    green = {"output": "=== 4 passed in 0.1s ===\n", "exit_code": 0}
    runs = {}
    so.observe(runs, "/opt/a/python -m pytest tests", failing, 1)
    so.observe(runs, "/opt/b/python -m pytest tests", failing, 2)
    so.observe(runs, "python -m pytest tests", green, 3)                     # a bare name is not every named one
    assert len(runs) == 2 and all(r["asserted"] for r in runs.values())
    so.observe(runs, "/opt/b/python -m pytest tests", green, 4)
    assert len(runs) == 1 and "via=/opt/a/python" in next(iter(runs))        # each is settled by its own
    so.observe(runs, "/opt/a/python -m pytest tests", green, 5)
    assert runs == {}
    # a version in the name is a different launcher too
    so.observe(runs, "python3.11 -m pytest tests", failing, 6)
    so.observe(runs, "python3.12 -m pytest tests", green, 7)
    assert len(runs) == 1
    so.observe(runs, "python3.11 -m pytest tests", green, 8)
    assert runs == {}
    # a run that never reported: green from another launcher is kept beside it, and does not settle it
    so.observe(runs, "/usr/bin/python -m pytest tests", {"output": "/usr/bin/python: No module named pytest\n", "exit_code": 1}, 9)
    so.observe(runs, "/opt/env/bin/python -m pytest tests", green, 10)
    run = next(iter(runs.values()))
    assert len(runs) == 1 and run["incomplete"] is True and run["green_elsewhere"] == 10
    assert "completed green when started another way" in so.audit_addendum(runs)
    assert so.targets("/opt/env/bin/python -m pytest tests/test_cart.py") == ["tests/test_cart.py"]


def _both_channels(command, verdict_output, exit_code):
    """What the two texts a reader gets say about one command: the audit's and the record's."""
    runs, history = {}, []
    seen = so.observe(runs, command, {"output": verdict_output, "exit_code": exit_code}, 1)
    history.append(dict(seen, epoch=0))
    rows = so.observed_summary(history, 0)
    return so.audit_addendum(runs), (rows[0]["run"] if rows else ""), so.observed_note(rows, None), next(iter(runs), "")


def test_a_scope_is_shown_without_the_values_its_command_carried():
    secret = "DEMO_MARKER"
    red, green = "=== 1 failed in 0.1s ===\n", "=== 1 passed in 0.1s ===\n"
    carried = (
        f"python -m pytest tests --api-key={secret}",
        f"python -m pytest tests/a.py --api-key {secret}",
        f"python -m pytest tests/a.py --token abcd/{secret}",                    # shaped like a path
        f"python -m pytest tests/a.py --endpoint https://{secret}.invalid/path",
        f"python -m pytest tests/a.py --pair first {secret}",                    # an option with two values
        f"python -m pytest tests/a.py --token=\"abc {secret}\"",
        f"python -m pytest tests/a.py -k \"foo or {secret}\"",
        f"python -m pytest tests/a.py -k {secret}",
        f"python -m pytest tests/a.py --deselect tests/a.py::{secret}",
        f"python -m pytest tests/a.py -p {secret}",                              # a known one-value option: still not shown
        f"python -m pytest tests/a.py --note \"abc {secret}",                    # quotes that do not pair up
    )
    for command in carried:
        for output, code in ((red, 1), (green, 0)):
            audit, run, note, key = _both_channels(command, output, code)
            for text in (audit, run, note, so.present(so.scope(command)), so.label(command)):
                assert secret not in text and " or " not in text.split("[")[0], (command, text)
            if code:
                assert secret in key and audit                                   # the identity keeps it, to tell runs apart
    # what the command plainly ran is still shown, in the order given, on both channels
    audit, run, note, _ = _both_channels("cd shop && /opt/env/bin/python -m pytest tests/test_cart.py tests/test_pay.py -k total", red, 1)
    assert run == "pytest tests/test_cart.py tests/test_pay.py (in shop) (started with /opt/env/bin/python) [some cases selected]"
    assert f"`{run}` ended with" in audit
    _, run, note, _ = _both_channels("python -m pytest tests/test_cart.py --token abcd/x other", green, 0)
    assert run == "pytest tests/test_cart.py [1 other option(s); 2 argument(s) not shown]" and f"`{run}`: passed" in note
    # an argument before the unknown option is one; the value of an option known to take one hides nothing after it
    assert so.label("pytest -p no:cacheprovider tests/a.py --settings=fast") == "pytest tests/a.py [2 other option(s)]"
    assert so.label("pytest --frobnicate tests/a.py") == "pytest [1 other option(s); 1 argument(s) not shown]"
    assert so.label("python -m pytest tests --ignore tests/slow") == "pytest tests [something left out]"
    assert so.label("echo hello") == "" and so.label("pytest a && pytest b") == "several test runs in one command"
    # with only the identity at hand, an unknown option means no argument is shown at all
    assert so.present(so.scope("cd shop && /opt/env/bin/python -m pytest tests/test_cart.py -k total")) == (
        "pytest tests/test_cart.py (in shop) (started with /opt/env/bin/python) [some cases selected]")
    assert so.present(so.scope("python -m pytest tests/test_cart.py --api-key x")) == "pytest [1 other option(s); 2 argument(s) not shown]"
    # a filter with spaces is one unit of the identity: two different filters are two runs
    assert so.scope('pytest tests -k "a or b"') != so.scope('pytest tests -k "a or c"') and len(so.scope('pytest tests -k "a or b"').split()) == 2


def test_the_line_for_the_audit_is_a_record_without_commands_or_output():
    rows = [{"run": "pytest tests (in shop)", "verdict": "passed", "line": "4 passed in 0.1s", "round": 3,
             "edited_since": True, "own_output": True, "later_unclear": 1},
            {"run": "pytest tests/test_stock.py", "verdict": "failed", "line": "1 failed", "round": 2,
             "edited_since": False, "own_output": True, "later_unclear": 0}]
    text = so.observed_note(rows, pending_runs={"pytest|tests/test_stock.py": {"line": "1 failed"}})
    assert "did not decide" in text and "a record, not a verdict" in text
    assert "`pytest tests (in shop)`: passed (round 3, files were edited after it, a later attempt gave no clear result)" in text
    assert "test_stock" not in text and "4 passed in 0.1s" not in text       # the audit already lists the failure; no raw output
    assert so.observed_note([], None) == "" and so.observed_note(rows[1:], {"x": {}}) == ""
    # with room for two, the one whose later attempt settled nothing comes first, then the most recent
    three = [dict(rows[0], run=f"pytest {name}", round=n, later_unclear=unclear)
             for name, n, unclear in (("a", 1, 0), ("b", 2, 0), ("c", 3, 1))]
    text = so.observed_note(three, None)
    assert "`pytest c`" in text and "`pytest b`" in text and "`pytest a`" not in text and text.index("pytest c") < text.index("pytest b")


def test_shown_beside_an_undecided_close_and_never_counted_as_a_pass():
    seen = [{"run": "runtests.py cart", "verdict": "passed", "line": "OK", "round": 2, "edited_since": False, "own_output": True}]
    undecided = {"ran": False, "inconclusive": True, "summary": "pytest is not installed", "observed_runs": seen}
    assert pt.compact(undecided)["observed_runs"] == seen
    ran_fine = [{"tool": "bash", "exit_code": 0, "ok": True}]
    with_seen = ov.verify_outcome(tool_results=ran_fine, tests=undecided)
    without = ov.verify_outcome(tool_results=ran_fine, tests={"ran": False, "inconclusive": True, "summary": "pytest is not installed"})
    assert with_seen["outcome"] == without["outcome"]
    assert [p["kind"] for p in with_seen["positive"]] == [p["kind"] for p in without["positive"]]
    assert not any(p["kind"] == "tests_passed" for p in with_seen["positive"])
