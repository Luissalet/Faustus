"""The tests the harness runs after a turn, when the interpreter picked first
has no test runner: another one on the machine that has it is used, and a
verdict that could not be reached names the executable that was tried."""
from __future__ import annotations

import pytest

from src import project_interpreter, project_tests as pt

MISSING = {"ran": True, "ok": False, "inconclusive": True, "summary": pt._NO_RUNNER,
           "failures": [], "duration_s": 0.2, "exit_code": 1, "runner_missing": True}
PASSED = {"ran": True, "ok": True, "inconclusive": False, "summary": "3 passed",
          "failures": [], "duration_s": 1.0, "exit_code": 0}


def _spec(python="/usr/bin/python3"):
    return {"kind": "pytest", "python": python, "note": "host python", "label": "pytest -x -q",
            "argv": [python, "-m", "pytest", "-x", "-q"]}


def _runs(monkeypatch, by_python):
    seen = []

    def once(workspace, spec, **kw):
        seen.append(spec["argv"][0])
        return dict(by_python[spec["argv"][0]])
    monkeypatch.setattr(pt, "_run_tests_once", once)
    return seen


def test_an_interpreter_with_the_runner_is_used_when_the_first_has_none(monkeypatch, tmp_path):
    seen = _runs(monkeypatch, {"/usr/bin/python3": MISSING, "/opt/envs/work/bin/python": PASSED})
    monkeypatch.setattr(project_interpreter, "on_disk", lambda module, folders=(): "/opt/envs/work/bin/python")
    res = pt.run_tests(str(tmp_path), _spec())
    assert seen == ["/usr/bin/python3", "/opt/envs/work/bin/python"]
    assert res["ok"] is True and not res["inconclusive"] and res["interpreter"] == "/opt/envs/work/bin/python"
    assert pt.compact(res)["interpreter"] == "/opt/envs/work/bin/python"


def test_the_verdict_names_the_interpreter_when_none_has_the_runner(monkeypatch, tmp_path):
    seen = _runs(monkeypatch, {"/usr/bin/python3": MISSING})
    monkeypatch.setattr(project_interpreter, "on_disk", lambda *a, **k: None)
    res = pt.run_tests(str(tmp_path), _spec())
    assert seen == ["/usr/bin/python3"]
    assert res["inconclusive"] and "/usr/bin/python3" in res["summary"]


def test_the_same_interpreter_is_not_tried_twice(monkeypatch, tmp_path):
    seen = _runs(monkeypatch, {"/usr/bin/python3": MISSING})
    monkeypatch.setattr(project_interpreter, "on_disk", lambda *a, **k: "/usr/bin/python3")
    res = pt.run_tests(str(tmp_path), _spec())
    assert seen == ["/usr/bin/python3"] and res["inconclusive"]


def test_a_run_that_reached_the_runner_is_left_alone(monkeypatch, tmp_path):
    failed = dict(PASSED, ok=False, summary="1 failed", failures=["tests/test_a.py::test_x"])
    seen = _runs(monkeypatch, {"/usr/bin/python3": failed})
    monkeypatch.setattr(project_interpreter, "on_disk",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no lookup is due")))
    res = pt.run_tests(str(tmp_path), _spec())
    assert seen == ["/usr/bin/python3"] and res["ok"] is False and "interpreter" not in res


def test_a_custom_command_is_never_rerun_elsewhere(monkeypatch, tmp_path):
    calls = []

    def once(workspace, spec, **kw):
        calls.append(spec)
        return dict(MISSING)
    monkeypatch.setattr(pt, "_run_tests_once", once)
    monkeypatch.setattr(project_interpreter, "on_disk", lambda *a, **k: "/opt/envs/work/bin/python")
    pt.run_tests(str(tmp_path), {"kind": "custom", "shell": "make check", "label": "make check"})
    assert len(calls) == 1


# -- from the raw text a run printed ---------------------------------------------------------

def test_the_interpreters_own_message_is_an_absent_runner():
    parsed = pt.parse_output("pytest", 1, "/usr/bin/python3: No module named pytest\n")
    assert parsed.get("runner_missing") and parsed["inconclusive"] and parsed["failures"] == []


def test_a_failing_test_that_prints_those_words_keeps_its_failure():
    out = ("FAILED tests/test_a.py::test_check - AssertionError: No module named pytest\n"
           "========================= 1 failed in 0.26s =========================\n")
    parsed = pt.parse_output("pytest", 1, out)
    assert not parsed.get("runner_missing") and parsed["ok"] is False and not parsed["inconclusive"]
    assert parsed["failures"] and "tests/test_a.py::test_check" in parsed["failures"][0]


def test_a_passing_run_that_prints_those_words_is_a_passing_run():
    out = "log: helper said: No module named pytest\n========================= 1 passed in 0.10s =========================\n"
    parsed = pt.parse_output("pytest", 0, out)
    assert not parsed.get("runner_missing") and parsed["ok"] is True


def test_the_traceback_of_starting_the_runner_is_an_absent_runner_too():
    out = ("Traceback (most recent call last):\n  File \"<frozen runpy>\", line 189, in _run_module_as_main\n"
           "ModuleNotFoundError: No module named 'pytest'\n")
    assert pt.parse_output("pytest", 1, out).get("runner_missing")


def test_those_words_at_the_end_of_a_run_that_did_start_are_part_of_that_run():
    out = ("============================= test session starts =============================\n"
           "collected 1 item\n\ntests/test_a.py F\n\n"
           "E   ModuleNotFoundError: No module named 'pytest'\n")
    assert not pt.parse_output("pytest", 1, out).get("runner_missing")
    assert not pt.runner_absent("FAILED tests/test_a.py::test_check - AssertionError: No module named pytest\n")


def test_run_tests_decides_on_what_the_first_run_printed(monkeypatch, tmp_path):
    import subprocess
    launched = []

    class _Proc:
        returncode = 1

        def __init__(self, argv, out):
            self._out = out

        def communicate(self, timeout=None):
            return self._out, ""

    def popen(argv, **kw):
        launched.append(argv[0])
        return _Proc(argv, "FAILED tests/test_a.py::test_check - AssertionError: No module named pytest\n"
                           "========================= 1 failed in 0.26s =========================\n")
    monkeypatch.setattr(pt, "popen_hidden", popen)
    monkeypatch.setattr(project_interpreter, "on_disk",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no lookup is due")))
    res = pt.run_tests(str(tmp_path), _spec(), scope="all")
    assert launched == ["/usr/bin/python3"] and res["ok"] is False and res["failures"]


# -- which interpreter ----------------------------------------------------------------------

def test_the_interpreter_a_request_ran_its_tests_with_is_read_from_the_command(tmp_path):
    env = tmp_path / "envs" / "work" / "bin"
    env.mkdir(parents=True)
    python = env / "python"
    python.write_text("")
    (env / "pytest").write_text("")
    assert pt.interpreter_in(f"cd src && {python} -m pytest tests/test_a.py -q") == str(python)
    assert pt.interpreter_in(f"{env / 'pytest'} tests/test_a.py") == str(python)
    assert pt.interpreter_in("python -m pytest tests/test_a.py") is None          # no full path: whichever comes first
    assert pt.interpreter_in(f"{tmp_path / 'gone' / 'python'} -m pytest") is None   # not there
    assert pt.interpreter_in(f"{python} script.py") is None                       # not a test run


def test_that_interpreter_is_used_when_the_project_holds_no_environment(tmp_path, monkeypatch):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    used = tmp_path / "python-used"
    used.write_text("")
    spec = pt.detect_test_command(str(tmp_path), preferred_python=str(used))
    assert spec["python"] == str(used) and spec["argv"][0] == str(used)
    venv = tmp_path / ".venv" / ("Scripts" if pt.os.name == "nt" else "bin")
    venv.mkdir(parents=True)
    own = venv / ("python.exe" if pt.os.name == "nt" else "python")
    own.write_text("")
    assert pt.detect_test_command(str(tmp_path), preferred_python=str(used))["python"] == str(own)


def test_a_module_is_found_from_the_files_of_an_environment(tmp_path, monkeypatch):
    env = tmp_path / "envs" / "work"
    (env / "bin").mkdir(parents=True)
    (env / "bin" / "python").write_text("")
    bare = tmp_path / "envs" / "bare"
    (bare / "bin").mkdir(parents=True)
    (bare / "bin" / "python").write_text("")
    site = env / "lib" / "python3.11" / "site-packages" / "pytest"
    site.mkdir(parents=True)
    (site / "__init__.py").write_text("")
    assert project_interpreter.has_module_on_disk(str(env / "bin" / "python"), "pytest")
    assert not project_interpreter.has_module_on_disk(str(bare / "bin" / "python"), "pytest")
    monkeypatch.setattr(project_interpreter, "candidates",
                        lambda folders=(): [str(bare / "bin" / "python"), str(env / "bin" / "python")])
    assert project_interpreter.on_disk("pytest") == str(env / "bin" / "python")


@pytest.mark.parametrize("out", [
    "Warning: dependency log: No module named pytest\n",
    "Traceback (most recent call last):\n  File \"app.py\", line 3, in <module>\nAssertionError: No module named pytest\n",
    "Traceback (most recent call last):\n  File \"app.py\", line 3, in <module>\nModuleNotFoundError: No module named 'pytest'\n",
    "helper: No module named pytest\n",
])
def test_the_words_alone_are_not_evidence_that_the_runner_never_started(out):
    assert not pt.runner_absent(out)
    assert not pt.parse_output("pytest", 1, out).get("runner_missing")


@pytest.mark.parametrize("out", [
    "/usr/bin/python3: No module named pytest\n",
    "C:\\proj\\.venv\\Scripts\\python.exe: No module named pytest\n",
    "/opt/envs/work/bin/python3.11: No module named pytest\n",
    "Traceback (most recent call last):\n  File \"<frozen runpy>\", line 189, in _run_module_as_main\n"
    "ModuleNotFoundError: No module named 'pytest'\n",
])
def test_what_an_interpreter_prints_when_it_cannot_start_the_runner_is(out):
    assert pt.runner_absent(out)
