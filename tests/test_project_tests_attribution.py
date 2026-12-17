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


def test_an_earlier_failure_is_fixed_only_when_the_run_names_it_as_passed(tmp_path, monkeypatch):
    from src import workspace_checkpoints as wc
    monkeypatch.setattr(wc, "export_tree", lambda workspace, sha, tmp: True)
    a, b, c = ("tests/test_a.py::test_a — AssertionError", "tests/test_a.py::test_b — AssertionError",
               "tests/test_a.py::test_c — AssertionError")
    base = {"ran": True, "ok": False, "inconclusive": False, "failures": [a, b, c]}
    monkeypatch.setattr(pt, "run_tests", lambda *a_, **k: dict(base))
    spec = {"kind": "pytest", "argv": ["python", "-m", "pytest", "-x"]}
    # now: test_a passes (the run says so), test_b fails, test_c was never reached or was skipped
    current = dict(FAILED, failures=[b], passed_ids=["tests/test_a.py::test_a"])
    res = pt.compare_with_baseline(str(tmp_path), "abc123", spec, dict(current))
    assert res["fixed"] == [a] and res["unconfirmed"] == [c] and res["pre_existing"] == [b]
    assert pt.compact(res)["unconfirmed"] == [c]
    # with no pass seen at all, nothing is called fixed, with or without options that stop the run
    for argv in (["python", "-m", "pytest"], ["python", "-m", "pytest", "-qx"], ["python", "-m", "pytest", "--maxfail=3"]):
        blind = pt.compare_with_baseline(str(tmp_path), "abc123", {"kind": "pytest", "argv": argv}, dict(FAILED, failures=[b]))
        assert blind["fixed"] == [] and blind["unconfirmed"] == [a, c]


def test_the_passes_a_run_names_are_read_and_kept_out_of_the_tail(tmp_path, monkeypatch):
    class _Proc:
        returncode = 1

        def communicate(self, timeout=None):
            out = ("F.\n=========================== short test summary info ===========================\n"
                   "PASSED tests/test_a.py::test_a\nFAILED tests/test_a.py::test_b - AssertionError: boom\n"
                   "========================= 1 failed, 1 passed in 0.10s =========================\n")
            return out, ""
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc())
    res = pt.run_tests(str(tmp_path), {"kind": "pytest", "python": "/usr/bin/python3", "label": "pytest -x -q",
                                       "argv": ["/usr/bin/python3", "-m", "pytest", "-x", "-q", "-rfEp"]}, scope="all")
    assert res["passed_ids"] == ["tests/test_a.py::test_a"] and res["passed_ids_complete"] is True
    assert "PASSED" not in res["output_tail"] and "FAILED tests/test_a.py::test_b" in res["output_tail"]
    assert res["ok"] is False and res["failures"] and "1 failed, 1 passed" in res["summary"]


def test_the_runner_is_asked_to_name_failures_errors_and_passes(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    argv = pt.detect_test_command(str(tmp_path))["argv"]
    assert "-rfEp" in argv and "-x" in argv


def test_a_spec_made_elsewhere_is_still_asked_to_name_its_passes(tmp_path, monkeypatch):
    launched = []

    class _Proc:
        returncode = 0

        def communicate(self, timeout=None):
            return ("=========================== short test summary info ===========================\n"
                    "PASSED tests/test_a.py::test_a\n1 passed in 0.01s\n"), ""

    def popen(argv, **kw):
        launched.append(list(argv))
        return _Proc()
    monkeypatch.setattr(pt, "popen_hidden", popen)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    spec = {"kind": "pytest", "python": "py", "label": "pytest", "argv": ["py", "-m", "pytest", "-q"]}
    res = pt.run_tests(str(tmp_path), spec, test_files=["tests/test_a.py"])
    assert launched[0] == ["py", "-m", "pytest", "-q", "-rfEp", "--", "tests/test_a.py"]
    assert res["passed_ids"] == ["tests/test_a.py::test_a"]
    pt.run_tests(str(tmp_path), dict(spec, argv=["py", "-m", "pytest", "-rA"]), scope="all")
    assert launched[1] == ["py", "-m", "pytest", "-rA"]              # already names them: left as given


def test_a_pass_is_read_from_the_runners_summary_not_from_what_a_test_printed(tmp_path, monkeypatch):
    printed = ("F\n=================================== FAILURES ===================================\n"
               "----------------------------- Captured stdout call -----------------------------\n"
               "PASSED tests/test_a.py::test_a\n"
               "=========================== short test summary info ===========================\n"
               "FAILED tests/test_a.py::test_b - AssertionError: boom\n"
               "========================= 1 failed, 1 skipped in 0.10s =========================\n")

    class _Proc:
        returncode = 1

        def __init__(self, out):
            self._out = out

        def communicate(self, timeout=None):
            return self._out, ""
    spec = {"kind": "pytest", "python": "py", "label": "pytest", "argv": ["py", "-m", "pytest", "-q", "-rfEp"]}
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc(printed))
    res = pt.run_tests(str(tmp_path), spec, scope="all")
    assert "passed_ids" not in res                                   # a test printed those words: nobody passed
    assert "PASSED tests/test_a.py::test_a" in res["output_tail"]    # and its output is left as it was
    real = (printed.replace("FAILED tests/test_a.py::test_b", "PASSED tests/test_a.py::test_c\nFAILED tests/test_a.py::test_b")
            .replace("1 failed, 1 skipped in", "1 failed, 1 passed in")
            .replace("========================= 1 failed", "!!!!!!!!!!!!!!!!!!!!!!!!!! stopping after 1 failures !!!!!!!!!!!!!!!!!!!!!!!!!!\n========================= 1 failed"))
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc(real))
    assert pt.run_tests(str(tmp_path), spec, scope="all")["passed_ids"] == ["tests/test_a.py::test_c"]
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc("PASSED tests/test_a.py::test_a\n1 failed in 0.1s\n"))
    assert "passed_ids" not in pt.run_tests(str(tmp_path), spec, scope="all")     # no summary block: nothing is read
    head = "=========================== short test summary info ===========================\n"
    # the closing line counts fewer passes than the block names: not the runner's block
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc(
        head + "PASSED tests/test_a.py::test_a\nPASSED tests/test_a.py::test_b\n1 passed, 1 failed in 0.1s\n"))
    assert "passed_ids" not in pt.run_tests(str(tmp_path), spec, scope="all")
    # a failure reported over several lines does not hide the passes named after it
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc(
        head + "FAILED tests/test_a.py::test_b - assert 2 == 99\n +  where 2 = add(1, 1)\nPASSED tests/test_a.py::test_a\n1 failed, 1 passed in 0.1s\n"))
    assert pt.run_tests(str(tmp_path), spec, scope="all")["passed_ids"] == ["tests/test_a.py::test_a"]
    # a block that no closing line follows is not one either
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Proc(head + "PASSED tests/test_a.py::test_a\nsomething else\n"))
    assert "passed_ids" not in pt.run_tests(str(tmp_path), spec, scope="all")

    class _Err(_Proc):
        def communicate(self, timeout=None):
            return "1 failed in 0.1s\n", head + "PASSED tests/test_a.py::test_a\n1 passed in 0.1s\n"
    monkeypatch.setattr(pt, "popen_hidden", lambda argv, **kw: _Err(""))
    assert "passed_ids" not in pt.run_tests(str(tmp_path), spec, scope="all")     # the error stream is not the verdict
