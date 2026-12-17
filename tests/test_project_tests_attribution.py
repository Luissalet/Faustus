"""A failing closing run the runtime cannot attribute to the turn: what it
says about it, and how often."""
from src import project_tests as pt
from src.agent_harness import TurnLedger

FAILED = {"ran": True, "ok": False, "kind": "pytest", "label": "pytest -x -q", "summary": "1 failed, 6 passed",
          "failures": ["tests/test_a.py::test_old — DeprecationWarning: gone soon"],
          "related_files": ["tests/test_a.py"], "output_tail": "......F"}


def test_without_an_earlier_state_the_runtime_does_not_say_the_change_caused_it():
    res = pt.compare_with_baseline("/nowhere", None, {"kind": "pytest"}, dict(FAILED))
    assert res["attribution"] == "unknown"
    message = pt.failure_message(res)
    assert "after your changes" not in message and "FAILED after" not in message
    assert "does not know whether your change caused this" in message
    assert "as it was before your change" in message and "leave it and the test as they are" in message
    assert "Do NOT delete, skip or weaken tests" in message
    assert pt.compact(res)["attribution"] == "unknown"


def test_a_result_compared_with_the_earlier_state_keeps_the_direct_wording():
    res = dict(FAILED, attribution="compared", new_failures=list(FAILED["failures"]), pre_existing=[])
    assert "FAILED after your changes" in pt.failure_message(res)
    assert "FAILED after your changes" in pt.failure_message(dict(FAILED))      # results from before the field existed


def test_the_same_unattributed_failures_are_asked_about_once(tmp_path):
    ledger = TurnLedger(str(tmp_path))
    res = dict(FAILED, attribution="unknown")
    assert pt.repeats_unattributed(ledger, res) is False          # first time: ask
    assert pt.repeats_unattributed(ledger, res) is True           # the same again: do not push
    other = dict(res, failures=["tests/test_a.py::test_new — AssertionError"])
    assert pt.repeats_unattributed(ledger, other) is False        # another failure is another question
    compared = dict(FAILED, attribution="compared")
    assert pt.repeats_unattributed(ledger, compared) is False and pt.repeats_unattributed(ledger, compared) is False


def test_a_check_the_person_declared_is_the_turns_to_pass_every_time(tmp_path):
    custom = dict(FAILED, kind="custom", label="python checker.py")
    res = pt.compare_with_baseline("/nowhere", None, {"kind": "custom", "shell": "python checker.py"}, custom)
    assert res["attribution"] == "declared"
    assert "FAILED after your changes" in pt.failure_message(res)
    ledger = TurnLedger(str(tmp_path))
    assert pt.repeats_unattributed(ledger, res) is False and pt.repeats_unattributed(ledger, res) is False


def test_a_run_stopped_at_its_first_failure_fixes_only_what_it_ran_before_stopping(tmp_path, monkeypatch):
    from src import workspace_checkpoints as wc
    monkeypatch.setattr(wc, "export_tree", lambda workspace, sha, tmp: True)
    early, here, same, later = ("tests/test_a.py::test_early — AssertionError", "tests/test_b.py::test_here — AssertionError",
                                "tests/test_b.py::test_same_file — AssertionError", "tests/test_c.py::test_later — AssertionError")
    base = {"ran": True, "ok": False, "inconclusive": False, "failures": [early, here, same, later]}
    monkeypatch.setattr(pt, "run_tests", lambda *a, **k: dict(base))
    current = dict(FAILED, failures=[here], related_files=["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"])
    stopping = {"kind": "pytest", "argv": ["python", "-m", "pytest", "-x"]}
    stopped = pt.compare_with_baseline(str(tmp_path), "abc123", stopping, dict(current))
    assert stopped["fixed"] == [early]                         # its file ran whole before the stop: it passed
    assert stopped["not_reached"] == [same, later]             # same file or after: nothing says they ran
    assert stopped["pre_existing"] == [here] and stopped["attribution"] == "compared"
    whole = pt.compare_with_baseline(str(tmp_path), "abc123", {"kind": "pytest", "argv": ["python", "-m", "pytest"]},
                                     dict(current))
    assert whole["fixed"] == [early, same, later] and "not_reached" not in whole
    unordered = pt.compare_with_baseline(str(tmp_path), "abc123", stopping, dict(current, related_files=[]))
    assert unordered["fixed"] == []                            # no order known: nothing is claimed
